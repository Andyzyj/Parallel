"""Local, advisory Codex hook. No output or permission decisions."""

import sys

if __name__ == "__main__" and not (sys.flags.isolated and sys.flags.no_site and sys.flags.dont_write_bytecode):
    raise SystemExit(0)

import fcntl
import hashlib
import json
import os
from pathlib import Path
import pwd
import re
import signal
import sqlite3
import stat
import time
from contextlib import closing, contextmanager


MAX_INPUT = 2 * 1024 * 1024
MAX_SCRIPT = 128 * 1024
MAX_DB_FILE = 64 * 1024 * 1024
MAX_EVENTS = 10_000
MAX_BACKLOG = 128
MAX_ROW = 8192
ROW_NAME = re.compile(r"[0-9a-f]{64}\.json")
RETENTION_MS = 90 * 86_400_000
UUID = re.compile(r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}", re.I)
KINDS = {
    "UserPromptSubmit": "start",
    "PermissionRequest": "approval",
    "Stop": "result",
    "Interrupt": "interrupt",
}
PHASE = {"start": 0, "approval": 1, "result": 2, "interrupt": 2}
DEFAULT = {
    "start": ("本轮已开始", "", ""),
    "approval": ("Codex 发起了权限请求", "回到原会话查看当前审批状态。", "是否批准这次操作？请在 Codex 中核对。"),
    "result": ("本轮暂无可用摘要", "回到原会话查看详情。", ""),
    "interrupt": ("本轮已中断", "回到原会话查看是否需要继续。", ""),
}


def check(path, *, directory=False, private=False):
    info = os.fstat(path) if isinstance(path, int) else path.lstat()
    if info.st_uid != os.getuid() or info.st_mode & 0o022:
        raise PermissionError
    if private and stat.S_IMODE(info.st_mode) != (0o700 if directory else 0o600):
        raise PermissionError
    if directory:
        if not stat.S_ISDIR(info.st_mode):
            raise PermissionError
    elif (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
          or info.st_size > (MAX_DB_FILE if private else MAX_SCRIPT)):
        raise PermissionError


def installation():
    script = Path(__file__)
    home = script.parents[3]
    if script != home / "skills/parallel-board/scripts/capture.py":
        raise PermissionError
    if home != Path(pwd.getpwuid(os.getuid()).pw_dir) / ".codex":
        # Isolated installation tests use only OS temporary roots, never TMPDIR.
        roots = [Path("/tmp")]
        if sys.platform == "darwin":
            roots.append(Path(os.confstr(65537)))  # _CS_DARWIN_USER_TEMP_DIR
        roots += [root.resolve() for root in roots]
        if not any(home.is_relative_to(root) and home.resolve() == root.resolve() / home.relative_to(root)
                   for root in roots):
            raise PermissionError
    for parent in (home, script.parents[2], script.parents[1], script.parent):
        check(parent, directory=True)
    check(script)
    return home


def result(message):
    if isinstance(message, str) and message:
        try:
            path = Path(__file__).with_name("digest.py")
            check(path)
            # Load only this source file, bypassing import search and cached bytecode.
            digest = {}
            exec(compile(path.read_bytes(), str(path), "exec"), digest)
            parts = digest["summarize"](message)
            if (isinstance(parts, tuple) and len(parts) == 3
                    and all(isinstance(s, str) and len(s) <= 240 for s in parts) and parts[0]):
                return parts
        except Exception:
            pass
    return DEFAULT["result"]


def event(data):
    if not isinstance(data, dict) or any(data.get(key) is not None for key in ("agent_id", "agent_type")):
        return
    kind = KINDS.get(data.get("hook_event_name"))
    thread, turn = data.get("session_id"), data.get("turn_id")
    if not kind or not isinstance(thread, str) or not UUID.fullmatch(thread):
        return
    if not isinstance(turn, str) or not 1 <= len(turn) <= 128 or not turn.strip():
        return
    thread = thread.lower()
    turn = turn.lower() if UUID.fullmatch(turn) else "t-" + hashlib.sha256(turn.encode()).hexdigest()
    now = time.time_ns() // 1_000_000
    if is_v7(turn):
        started = int(turn[:13].replace("-", ""), 16)
        if not now - RETENTION_MS <= started <= now + 86_400_000:
            return
    key = event_id(thread, turn, kind)
    text = result(data.get("last_assistant_message")) if kind == "result" else DEFAULT[kind]
    return key, thread, turn, kind, now, *text


def event_id(thread, turn, kind):
    return hashlib.sha256(f"{thread}/{turn}/{kind}".encode()).hexdigest()


def is_v7(turn):
    return UUID.fullmatch(turn) and turn[14] == "7"


def database(home):
    folder = home / "parallel-board"
    folder.mkdir(mode=0o700, exist_ok=True)
    check(folder, directory=True, private=True)
    path = folder / "progress.sqlite3"
    for suffix in ("", "-journal", "-wal", "-shm"):
        try:
            check(folder / (path.name + suffix), private=True)
        except FileNotFoundError:
            pass
    return sqlite3.connect(str(path), timeout=0.25)


def read_pending(fd, name):
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(name, flags, dir_fd=fd), "rb") as handle:
        check(handle.fileno(), private=True)
        raw = handle.read(MAX_ROW + 1)
    if len(raw) > MAX_ROW:
        return
    try:
        row = json.loads(raw.decode("utf-8"))
        key, thread, turn, kind, at, summary, step, question = row
        if (isinstance(row, list) and name in (".pending", key + ".json") and UUID.fullmatch(thread)
                and (UUID.fullmatch(turn) or re.fullmatch(r"t-[a-f0-9]{64}", turn))
                and kind in PHASE and key == event_id(thread, turn, kind)
                and type(at) is int and 0 < at <= time.time_ns() // 1_000_000 + 60_000
                and all(isinstance(s, str) and len(s) <= 240 and s.isprintable()
                        for s in (summary, step, question))):
            return row
    except (TypeError, ValueError, RecursionError):
        pass


def publish(fd, names, name):
    if len(names) == MAX_BACKLOG:
        oldest = min(names, key=lambda n: os.stat(n, dir_fd=fd, follow_symlinks=False).st_mtime_ns)
        info = os.stat(oldest, dir_fd=fd, follow_symlinks=False)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid():
            raise PermissionError
        os.unlink(oldest, dir_fd=fd)
        names.remove(oldest)
    os.replace(".pending", name, src_dir_fd=fd, dst_dir_fd=fd)
    names.append(name)


@contextmanager
def backlog(folder, create=False):
    if create:
        folder.mkdir(mode=0o700, exist_ok=True)
    fd = None
    try:
        try:
            fd = os.open(folder, os.O_DIRECTORY | os.O_NOFOLLOW)
            check(fd, directory=True, private=True)
            fcntl.flock(fd, fcntl.LOCK_EX | (0 if create else fcntl.LOCK_NB))
            names, staged = [], False
            with os.scandir(fd) as entries:
                for index, entry in enumerate(entries):
                    if index >= MAX_BACKLOG + 8:
                        raise OSError
                    if entry.name == ".pending":
                        staged = True
                    elif ROW_NAME.fullmatch(entry.name):
                        names.append(entry.name)
            if len(names) > MAX_BACKLOG:
                raise OSError
            # An interrupted writer may have synced a full row but not yet renamed it.
            if staged:
                row = read_pending(fd, ".pending")
                if row and row[0] + ".json" not in names:
                    publish(fd, names, row[0] + ".json")
                else:
                    os.unlink(".pending", dir_fd=fd)
        except OSError:
            if create:
                raise
            yield None, []
        else:
            yield fd, names
    finally:
        if fd is not None:
            os.close(fd)


def defer(folder, row):
    name = row[0] + ".json"
    raw = json.dumps(row, ensure_ascii=False, separators=(",", ":")).encode()
    if len(raw) > MAX_ROW:
        return
    with backlog(folder, create=True) as (fd, names):
        if name in names:
            return
        flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW
        with os.fdopen(os.open(".pending", flags, 0o600, dir_fd=fd), "wb") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        publish(fd, names, name)


def prepare(db):
    db.execute("PRAGMA trusted_schema=OFF")
    db.execute("PRAGMA secure_delete=ON")
    db.execute("PRAGMA temp_store=MEMORY")
    db.execute("BEGIN IMMEDIATE")
    db.execute("""CREATE TABLE IF NOT EXISTS events(
        event_id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, turn_id TEXT NOT NULL,
        kind TEXT NOT NULL, at_ms INTEGER NOT NULL, summary TEXT NOT NULL,
        next_text TEXT NOT NULL, question TEXT NOT NULL)""")
    db.execute("CREATE INDEX IF NOT EXISTS by_thread ON events(thread_id, at_ms)")
    db.execute("CREATE INDEX IF NOT EXISTS by_time ON events(at_ms)")
    cutoff = time.time_ns() // 1_000_000 - RETENTION_MS
    db.execute("DELETE FROM events WHERE at_ms < ?", (cutoff,))
    return cutoff


def record(db, item):
    key, thread, turn, kind, now, summary, next_text, question = item
    last = db.execute("""SELECT turn_id,kind,at_ms FROM events
                         WHERE thread_id=? ORDER BY at_ms DESC LIMIT 1""", (thread,)).fetchone()
    if last:
        previous, previous_kind, previous_ms = last
        if turn == previous:
            if PHASE[kind] <= PHASE[previous_kind]:
                return
        else:
            # Codex generates UUIDv7 turn IDs. Late callbacks must not reopen an older turn.
            if is_v7(turn) and is_v7(previous):
                if turn < previous:
                    return
            elif now < previous_ms:
                return
            if db.execute("SELECT 1 FROM events WHERE thread_id=? AND turn_id=? LIMIT 1", (thread, turn)).fetchone():
                return
        now = max(now, previous_ms + 1)
    db.execute("INSERT OR IGNORE INTO events VALUES(?,?,?,?,?,?,?,?)",
               (key, thread, turn, kind, now, summary, next_text, question))


def save(home, item):
    folder = home / "parallel-board/backlog"
    try:
        with closing(database(home)) as db:
            cutoff = prepare(db)
            with backlog(folder) as (fd, names):
                queued = []
                for name in names:
                    try:
                        row = read_pending(fd, name)
                    except OSError:
                        continue
                    if row:
                        queued.append(row)
                with db:
                    for row in sorted(queued + [item], key=lambda r: (r[4], r[2], PHASE[r[3]])):
                        if row[4] >= cutoff:
                            record(db, row)
                    db.execute("""DELETE FROM events WHERE rowid IN
                                  (SELECT rowid FROM events ORDER BY at_ms DESC,rowid DESC LIMIT -1 OFFSET ?)""",
                               (MAX_EVENTS,))
                # A crash after commit is safe: replay is keyed by the same event ID.
                for row in queued:
                    os.unlink(row[0] + ".json", dir_fd=fd)
    except sqlite3.OperationalError as exc:
        # Python 3.9 on macOS does not expose sqlite_errorcode.
        if (getattr(exc, "sqlite_errorcode", 0) & 255 in (5, 6)
                or str(exc).partition(":")[0] in ("database is locked", "database table is locked", "database schema is locked")):
            defer(folder, item)


def main():
    os.umask(0o077)
    signal.signal(signal.SIGALRM, lambda *_: os._exit(0))
    signal.setitimer(signal.ITIMER_REAL, 0.75)
    home = installation()
    raw = sys.stdin.buffer.read(MAX_INPUT + 1)
    if len(raw) > MAX_INPUT:
        return
    item = event(json.loads(raw.decode("utf-8"), parse_int=lambda _: 0))
    del raw
    if item:
        save(home, item)


if __name__ == "__main__":
    try:
        with open(os.devnull, "w") as sink:
            sys.stdout = sys.stderr = sink
            main()
    except (Exception, KeyboardInterrupt, SystemExit):
        pass
