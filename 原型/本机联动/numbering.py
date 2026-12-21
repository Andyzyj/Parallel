"""Project-local thread numbers and recovery of verified title changes."""
import fcntl
from contextlib import closing
import json
import os
from pathlib import Path
import re
import sqlite3
import time

from appserver import RequestRejected, ServerError
from codex_meta import scan_number_threads
from progress import _safe


SETTLE_MS = 2500
PREFIX = re.compile(r'^([0-9]{2,9})\s')
SCHEMA = """
CREATE TABLE IF NOT EXISTS location (id INTEGER PRIMARY KEY CHECK(id=1), home TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS projects (
    pid TEXT PRIMARY KEY, since INTEGER NOT NULL, enabled INTEGER NOT NULL CHECK(enabled IN (0,1))
);
CREATE TABLE IF NOT EXISTS numbers (
    tid TEXT PRIMARY KEY, pid TEXT NOT NULL, created INTEGER NOT NULL, num INTEGER NOT NULL,
    phase TEXT NOT NULL CHECK(phase IN ('waiting','writing','numbered','restoring','restored','changed')),
    original TEXT, observed INTEGER, UNIQUE(pid,num)
);
"""


class StalePreview(Exception):
    pass


def now_ms():
    return time.time_ns() // 1_000_000


def read_active(root: Path, home: Path):
    """Keep board reads independent of the lock held during desktop requests."""
    path = root / 'numbers.sqlite'
    try:
        _safe(root, directory=True)
        _safe(path)
    except FileNotFoundError:
        return []
    # On macOS mixing read-only and writable handles to our rollback-mode ledger
    # in one process can fail SQLITE_IOERR_LOCK. Never create the file here.
    with closing(sqlite3.connect(path.as_uri() + '?mode=rw', uri=True, timeout=0.5)) as db:
        db.execute('PRAGMA query_only=ON')
        db.execute('PRAGMA trusted_schema=OFF')
        rows = db.execute("""
            SELECT l.home, p.pid FROM location l LEFT JOIN projects p ON p.enabled=1
            WHERE l.id=1 ORDER BY p.pid
        """).fetchall()
    if not rows or rows[0][0] != str(home.resolve()):
        raise ValueError('编号记录与 Codex 数据目录不匹配。')
    return [pid for _, pid in rows if pid is not None]


def _valid_name(name):
    return bool(name and name == name.strip() and not PREFIX.match(name)
                and not re.search(r'[\x00-\x1f\x7f-\x9f\u2028\u2029]', name))


def _prefixes(rows):
    return {int(match[1]) for t in rows if (match := PREFIX.match(t.name or ''))}


def _numbered(num, original):
    return f'{num:02d} {original}'


class Ledger:
    def __init__(self, root: Path, home: Path, scan=scan_number_threads):
        self.root, self.home, self.scan = root, home.resolve(), scan
        self.db = self.lock = None

    def __enter__(self):
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        _safe(self.root, directory=True)
        path = self.root / 'numbers.sqlite'
        try:
            lock_path = self.root / 'numbers.lock'
            if self.home == (Path.home() / '.codex').resolve():
                # The standalone numbering tool can also rename threads in this desktop.
                lock_path = Path('/private/tmp') / f'.codex-thread-numbers-{os.getuid()}.lock'
            flags = os.O_RDWR | os.O_NOFOLLOW | os.O_CREAT | os.O_NONBLOCK
            self.lock = os.open(lock_path, flags, 0o600)
            _safe(lock_path)
            fcntl.flock(self.lock, fcntl.LOCK_EX)
            if not os.path.samestat(os.fstat(self.lock), lock_path.lstat()):
                raise PermissionError('编号锁发生变化，已停止写入。')
            try:
                os.close(os.open(path, flags | os.O_EXCL, 0o600))
            except FileExistsError:
                pass
            _safe(path)
            self.db = sqlite3.connect(path, isolation_level=None)
            self.db.row_factory = sqlite3.Row
            self.db.execute('PRAGMA trusted_schema=OFF')
            self.db.executescript(SCHEMA)
            self.db.execute('INSERT OR IGNORE INTO location VALUES(1,?)', (str(self.home),))
            if self.db.execute('SELECT home FROM location WHERE id=1').fetchone()[0] != str(self.home):
                raise ValueError('编号记录与 Codex 数据目录不匹配。')
            return self
        except BaseException:
            self.__exit__()
            raise

    def __exit__(self, *args):
        try:
            if self.db is not None:
                self.db.close()
        finally:
            if self.lock is not None:
                os.close(self.lock)

    def _config(self, pid):
        return self.db.execute('SELECT * FROM projects WHERE pid=?', (pid,)).fetchone()

    def active(self):
        return [r[0] for r in self.db.execute('SELECT pid FROM projects WHERE enabled=1 ORDER BY pid')]

    def status(self):
        return [dict(row, enabled=bool(row['enabled'])) for row in self.db.execute("""
            SELECT p.*, COUNT(n.tid) AS reserved, COALESCE(SUM(n.phase='numbered'),0) AS numbered,
              COALESCE(SUM(n.phase IN ('writing','restoring')),0) AS pending,
              COALESCE(SUM(n.phase='changed'),0) AS changed,
              COALESCE(SUM(n.phase='restored'),0) AS restored
            FROM projects p LEFT JOIN numbers n USING(pid) GROUP BY p.pid ORDER BY p.pid
        """)]

    def enable(self, pid, now):
        self.db.execute("""
            INSERT INTO projects VALUES(?,?,1)
            ON CONFLICT(pid) DO UPDATE SET enabled=1, since=excluded.since WHERE projects.enabled=0
        """, (pid, now + 1))

    def disable(self, pid):
        self.db.execute('UPDATE projects SET enabled=0 WHERE pid=?', (pid,))

    def _mark(self, tid, phase):
        self.db.execute('UPDATE numbers SET phase=? WHERE tid=?', (phase, tid))

    def _threads(self, pid, since=0, ids=None):
        selected = self.scan(self.home, pid, since_ms=since, ids=ids)
        return sorted((t for t in selected if t.project_id == pid and t.created_ms >= since
                       and (ids is None or t.id in ids)), key=lambda t: (t.created_ms, t.id))

    def _occupied(self, pid):
        return _prefixes(self.scan(self.home, pid, prefixes=True))

    def _assign(self, pid, rows, *, automatic):
        if not rows:
            return []
        # A moved conversation remains owned by its original ledger entry.
        existing = {r['tid']: r for r in self.db.execute("""
            SELECT * FROM numbers WHERE pid=? OR tid IN (SELECT value FROM json_each(?))
        """, (pid, json.dumps([t.id for t in rows])))}
        pending = []
        for t in rows:
            r = existing.get(t.id)
            if r and (r['pid'] != pid or r['created'] != t.created_ms):
                continue
            if automatic:
                if (not r or r['phase'] == 'waiting') and not PREFIX.match(t.name or ''):
                    pending.append(t)
            elif _valid_name(t.name) and (not r or (
                    r['phase'] in ('waiting', 'writing', 'restored', 'restoring')
                    and r['original'] in (None, t.name))):
                pending.append(t)
        if not pending:
            return []
        # Only the uncommitted tail can move when an earlier creation arrives late.
        movable = {t.id for t in pending if t.id not in existing or existing[t.id]['phase'] == 'waiting'}
        fixed_high = max((r['num'] for k, r in existing.items()
                          if r['pid'] == pid and k not in movable), default=0)
        high = fixed_high
        occupied = self._occupied(pid) if automatic else _prefixes(rows)
        steps = []
        for t in pending:
            prev = existing.get(t.id)
            if prev and prev['num'] <= fixed_high and prev['num'] not in occupied:
                num = prev['num']
            else:
                high += 1
                while high in occupied:
                    high += 1
                num = high
            if not automatic or not prev or prev['num'] != num:
                steps.append((t, num))
        return steps

    def _reserve(self, pid, steps, *, confirmed=False):
        if not steps:
            return
        observed = now_ms() if confirmed else None
        with self.db:
            self.db.execute('BEGIN IMMEDIATE')
            self.db.execute('INSERT OR IGNORE INTO projects VALUES(?,0,0)', (pid,))
            # Negative numbers avoid uniqueness conflicts during a swap.
            self.db.executemany("UPDATE numbers SET num=-num WHERE tid=? AND pid=?",
                                [(t.id, pid) for t, _ in steps])
            self.db.executemany("""
                INSERT INTO numbers VALUES(?,?,?,?,'waiting',?,?)
                ON CONFLICT(tid) DO UPDATE SET num=excluded.num, phase='waiting',
                  original=COALESCE(numbers.original, excluded.original),
                  observed=COALESCE(numbers.observed, excluded.observed)
            """, [(t.id, pid, t.created_ms, num, t.name if confirmed else None, observed)
                  for t, num in steps])

    def _plan(self, pid, op):
        config = self._config(pid)
        if op == 'backfill':
            rows = self._threads(pid)
            steps = self._assign(pid, rows, automatic=False)
            total = len(rows)
            changes = [dict(id=t.id, before=t.name, after=_numbered(num, t.name), createdAt=t.created_ms)
                       for t, num in steps]
        elif op == 'restore':
            records = {r['tid']: r for r in self.db.execute("""
                SELECT * FROM numbers WHERE pid=? AND phase IN ('writing','numbered','restoring')
            """, (pid,))}
            total = len(records)
            steps, changes = [], []
            for t in self._threads(pid, ids=set(records)):
                r = records[t.id]
                if t.created_ms == r['created'] and t.name == _numbered(r['num'], r['original']):
                    steps.append((t, r['num']))
                    changes.append(dict(id=t.id, before=t.name, after=r['original'], createdAt=t.created_ms))
        else:
            raise ValueError('未知编号操作。')
        return dict(changes=changes, skipped=total - len(changes),
                    enabled=bool(config and config['enabled'])), steps

    def preview(self, pid, op):
        return self._plan(pid, op)[0]

    def apply(self, pid, op, preview, server):
        expected, steps = self._plan(pid, op)
        if json.dumps(expected, sort_keys=True) != json.dumps(preview, sort_keys=True):
            raise StalePreview()
        if op == 'restore':
            self.disable(pid)
        else:
            self._reserve(pid, steps, confirmed=True)
        return self._run(pid, [t for t, _ in steps], server, op=op)

    def process(self, pid, server, *, now):
        config = self._config(pid)
        if not config or not config['enabled']:
            return []
        rows = self._threads(pid, config['since'])
        self._reserve(pid, self._assign(pid, rows, automatic=True))
        return self._run(pid, rows, server, now=now)

    def _run(self, pid, rows, server, *, now=None, op=None):
        result = []
        failures = 0
        for t in rows:
            row = self.db.execute('SELECT * FROM numbers WHERE tid=? AND pid=? AND created=?',
                                  (t.id, pid, t.created_ms)).fetchone()
            if row is None or (not op and row['phase'] not in ('waiting', 'writing')):
                continue
            try:
                action = 'unconfirmed' if failures >= 2 else self._advance(row, t, now, server, op)
            except RequestRejected:
                # The connection is healthy even when a particular thread is rejected.
                action = 'unconfirmed'
                failures = 0
            except (ServerError, OSError, json.JSONDecodeError):
                server.close()
                action = 'unconfirmed'
                failures += 1
            if action:
                result.append(dict(id=t.id, number=row['num'], action=action))
                if action in ('numbered', 'restored'):
                    failures = 0
        return result

    def _advance(self, row, t, now, server, op):
        phase, original = row['phase'], row['original']
        if phase == 'waiting':
            if not t.name and original is None:
                return
            if not _valid_name(t.name) or (original is not None and t.name != original):
                self._mark(t.id, 'changed')
                return 'changed'
            if original is None:
                self.db.execute('UPDATE numbers SET original=?, observed=? WHERE tid=?', (t.name, now, t.id))
                return 'waiting'
            if not op and now - row['observed'] < SETTLE_MS:
                return 'waiting'
        restore = op == 'restore'
        written = _numbered(row['num'], original)
        expected, target = (written, original) if restore else (original, written)
        final = 'restored' if restore else 'numbered'
        if phase == 'writing' and not restore:
            if t.name == written and server.name(t) == written:
                self._mark(t.id, final)
                return final
            # An interrupted request and a manual undo may both leave the original title.
            if t.name in (written, original):
                return 'unconfirmed'
        if t.name != expected:
            self._mark(t.id, 'changed')
            return 'changed'
        if server.name(t) != expected:
            return 'unconfirmed'
        if not restore and row['num'] in self._occupied(t.project_id):
            return 'unconfirmed'
        # The desktop API has no conditional rename. Keep the last membership check adjacent.
        current = self._threads(t.project_id, ids={t.id})
        if not current or current[0].created_ms != t.created_ms:
            return 'unavailable'
        if current != [t]:
            self._mark(t.id, 'changed')
            return 'changed'
        self._mark(t.id, 'restoring' if restore else 'writing')
        try:
            server.rename(t, target)
        except RequestRejected:
            self._mark(t.id, phase)
            raise
        if server.name(t) != target:
            return 'unconfirmed'
        self._mark(t.id, final)
        return final
