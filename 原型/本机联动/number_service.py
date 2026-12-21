"""Project-scoped commands and a watcher whose lifetime is the board server's."""
import secrets
import threading
import time

from appserver import AppServer, ServerError, desktop_cli
from codex_meta import _valid_id, scan_number_threads
from numbering import Ledger, StalePreview, now_ms, read_active
from progress import ERRORS, _safe


POLL_SECONDS = 3
PREVIEW_TTL = 300


class NumberService:
    def __init__(self, home):
        self.home = home
        self.root = home / 'parallel-board' / 'thread-numbers'
        self.previews = {}
        self.lock = threading.Lock()
        self.failed = ()
        self.watching = ()
        self.changed = threading.Event()
        self.stopped = False
        self.watcher = None

    def close(self):
        with self.lock:
            self.stopped = True
            self.changed.set()
            self.previews.clear()
        if self.watcher:
            self.watcher.join(timeout=0.25)

    def _active(self):
        if not (self.root / 'numbers.sqlite').exists():
            return []
        _safe(self.home, directory=True, private=False)
        _safe(self.root.parent, directory=True)
        return read_active(self.root, self.home)

    def status(self):
        try:
            active = sorted(self._active())
        except ERRORS:
            return dict(active=[], failed=[], unavailable=True)
        with self.lock:
            if active and not self.stopped and self.watcher is None:
                self.watcher = threading.Thread(target=self._watch, daemon=True)
                self.watcher.start()
            elif tuple(active) != self.watching:
                self.changed.set()
        return dict(active=active, failed=[pid for pid in self.failed if pid in active])

    def _remember(self, pid, op, preview):
        key = secrets.token_urlsafe(24)
        now = time.monotonic()
        with self.lock:
            while self.previews:
                oldest = next(iter(self.previews))
                if len(self.previews) < 12 and now - self.previews[oldest][0] < PREVIEW_TTL:
                    break
                self.previews.pop(oldest)
            self.previews[key] = now, pid, op, preview
        return key

    def _take(self, pid, op, key):
        with self.lock:
            item = self.previews.pop(key, None)
        if not item or item[1:3] != (pid, op) or time.monotonic() - item[0] >= PREVIEW_TTL:
            raise StalePreview()
        return item[3]

    def command(self, body):
        pid, op = body.get('projectId'), body.get('op')
        batch = op in ('backfill', 'restore')
        keys = {'op', 'projectId'}
        if batch and isinstance(body.get('token'), str):
            keys.add('token')
        if not _valid_id(pid) or not (batch or op in ('enable', 'disable')) or body.keys() != keys:
            raise ValueError
        plan = self._take(pid, op, body['token']) if 'token' in body else None
        _safe(self.home, directory=True, private=False)
        if op != 'disable':
            scan_number_threads(self.home, pid, ids=set())
        self.root.parent.mkdir(mode=0o700, exist_ok=True)
        _safe(self.root.parent, directory=True)
        with Ledger(self.root, self.home) as ledger:
            if op == 'enable':
                desktop_cli()
                ledger.enable(pid, now_ms())
            elif op == 'disable':
                ledger.disable(pid)
            elif plan is None:
                preview = ledger.preview(pid, op)
                token = self._remember(pid, op, preview) if preview['changes'] else ''
                return dict(preview, token=token)
            else:
                desktop_cli()
                with AppServer(self.home, stopped=lambda: self.stopped) as server:
                    results = ledger.apply(pid, op, plan, server)
            response = dict(enabled=pid in ledger.active())
        if plan is not None:
            expected = 'restored' if op == 'restore' else 'numbered'
            applied = sum(item['action'] == expected for item in results)
            response.update(applied=applied, failed=len(plan['changes']) - applied)
        self.changed.set()
        self.status()
        return response

    def _watch(self):
        previous = None
        retry_at = 0
        while True:
            self.changed.clear()
            if self.stopped:
                return
            delay = POLL_SECONDS
            try:
                stamp = self._stamp()
                if stamp != previous or (self.failed and time.monotonic() >= retry_at):
                    self.watching = tuple(self._active())
                    if not self.watching:
                        previous, delay, self.failed = None, None, ()
                    else:
                        retry = self._run(self.watching)
                        previous = None if retry else stamp
                        retry_at = time.monotonic() + 30
            except ERRORS:
                previous, delay = None, 30
            self.changed.wait(delay)

    def _stamp(self):
        dbs = [self.home / '.codex-global-state.sqlite', self.home / 'sqlite' / 'codex.db',
               self.root / 'numbers.sqlite', *self.home.glob('state_*.sqlite')]
        stamp = []
        for db in dbs:
            for path in (db, db.with_name(db.name + '-wal')):
                try:
                    info = path.stat()
                    stamp.append((path, info.st_ino, info.st_mtime_ns, info.st_size))
                except FileNotFoundError:
                    pass
        return stamp

    def _run(self, active):
        failed = []
        retry = False
        for pid in active:
            if self.stopped:
                break
            try:
                with Ledger(self.root, self.home) as ledger, AppServer(self.home, stopped=lambda: self.stopped) as server:
                    changes = ledger.process(pid, server, now=now_ms())
                if any(item['action'] == 'unconfirmed' for item in changes):
                    failed.append(pid)
                if any(item['action'] == 'waiting' for item in changes):
                    retry = True
            except ERRORS + (ServerError,):
                failed.append(pid)
        self.failed = tuple(sorted(failed))
        return retry
