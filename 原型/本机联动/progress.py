"""Join local event summaries with visible Codex threads, never with message bodies."""

import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import sqlite3
import stat
import tempfile
import time

from codex_meta import _rows, _valid_id

DAY = 86_400_000
KINDS = ('start', 'approval', 'result', 'interrupt')
HISTORY = {
    'inProgress': ('start', '本轮已开始'),
    'interrupted': ('interrupt', '本轮已中断'),
    'failed': ('failure', '本轮运行失败，请到原会话查看'),
    'completed': ('result', '本轮已结束，结果请到原会话查看'),
}
HOOKS = ('UserPromptSubmit', 'PermissionRequest', 'Stop', 'Interrupt')
SKILL = 'skills/parallel-board'
ERRORS = (ValueError, TypeError, sqlite3.Error, OSError, KeyError, RecursionError, AttributeError)
TURN_ID = re.compile(r'[a-fA-F0-9]{8}-[a-fA-F0-9]{4}-[1-8][a-fA-F0-9]{3}-[89abAB][a-fA-F0-9]{3}-[a-fA-F0-9]{12}')
KEY = re.compile(r'[0-9a-f]{64}')


def _home():
    home = Path(os.environ.get('CODEX_HOME') or Path.home()/'.codex').expanduser().absolute()
    return home.parent.resolve() / home.name


def _safe(path, directory=False, private=True):
    info = path.lstat()
    ok = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode) and info.st_nlink == 1
    if not ok or info.st_uid != os.getuid() or info.st_mode & (0o077 if private else 0o022):
        raise PermissionError


def _config(home, folder):
    _safe(folder, True)
    manifest = folder/'install.json'
    _safe(manifest)
    installed = json.loads(manifest.read_bytes())
    since = installed['installedAtMs']
    if type(since) is not int or since <= 0:
        raise ValueError
    command = '/usr/bin/python3 -I -S -B ' + shlex.quote(str(home/SKILL/'scripts/capture.py'))
    _safe(home/'hooks.json', private=False)
    groups = json.loads((home/'hooks.json').read_bytes())['hooks']
    native = installed.get('mode') == 'native'
    receiver = shlex.quote(str(home/SKILL/'scripts/receive'))
    for event in HOOKS:
        target = receiver if native and event != 'Stop' else command
        registered = {'type': 'command', 'command': target, 'timeout': 2, 'async': True}
        if not any(g == {'hooks': [registered]} for g in groups.get(event, [])):
            raise ValueError
    files = ['scripts/capture.py', 'scripts/digest.py', 'SKILL.md']
    if native:
        if stat.S_IMODE((home/SKILL/'scripts/receive').lstat().st_mode) != 0o700:
            raise PermissionError
        files.append('scripts/receive')
    for name in files:
        path = home/SKILL/name
        _safe(path)
        if hashlib.sha256(path.read_bytes()).hexdigest() not in installed['files'][name]:
            raise ValueError
    return since


def _read_events(folder, start):
    path = folder/'progress.sqlite3'
    if not path.exists():
        return []
    _safe(path)
    return _rows(path, """
        SELECT event_id,thread_id,turn_id,kind,at_ms,summary,next_text,question
        FROM events WHERE at_ms>=? ORDER BY at_ms DESC,rowid DESC LIMIT 10000
    """, (start,))


def _read_turns(home, start, visible):
    states = [path for path in home.glob('thread_history_*.sqlite')
              if re.fullmatch(r'thread_history_[0-9]+\.sqlite', path.name)]
    if not states:
        raise FileNotFoundError
    db = max(states, key=lambda p: int(p.stem.rsplit('_', 1)[1]))
    # Only lifecycle fields. No prompts, tool I/O, error text or transcript offsets.
    return _rows(db, """
        SELECT thread_id,turn_id,status,started_at,completed_at
        FROM thread_turns
        WHERE thread_id IN (SELECT value FROM json_each(?))
          AND COALESCE(completed_at,started_at)*1000>=?
        ORDER BY COALESCE(completed_at,started_at) DESC, turn_id DESC LIMIT 10000
    """, (json.dumps(sorted(visible)), start))


def _event_id(thread, turn, kind):
    return hashlib.sha256(f'{thread}/{turn}/{kind}'.encode()).hexdigest()


def _merge(raw, lifecycle, visible, read, now, since=None):
    rows, pending, newest = {}, set(), 0
    final = {(tid, turn) for tid, turn, status, _, _ in lifecycle if status in ('failed', 'interrupted')}
    for key, tid, turn, kind, ts, summary, step, question in raw:
        if not ((tid in visible or _valid_id(tid)) and kind in KINDS and key == _event_id(tid, turn, kind)
                and type(ts) is int and ts <= now + 60_000
                and all(isinstance(s, str) and len(s) <= 240 for s in (summary, step, question))):
            raise ValueError
        newest = max(ts, newest)
        if tid not in visible:
            pending.add(tid)
            continue
        if kind == 'result' and (tid, turn) in final:
            continue
        rows[(tid, turn, kind)] = (key, ts, summary, step, question, 'hook')
    for tid, turn, status, began, ended in lifecycle:
        if status not in HISTORY or not isinstance(turn, str) or not TURN_ID.fullmatch(turn) or tid not in visible:
            continue
        kind, summary = HISTORY[status]
        if (since is not None and kind != 'start' and began * 1000 >= since
                and began * 1000 <= now + 60_000 and (tid, turn, 'start') not in rows):
            rows[(tid, turn, 'start')] = (_event_id(tid, turn, 'start'), began * 1000,
                                           HISTORY['inProgress'][1], '', '', 'turn')
        ts = (ended or began) * 1000
        if ts > now + 60_000:
            continue
        if (tid, turn, kind) in rows or (kind == 'result' and (tid, turn, 'interrupt') in rows):
            continue
        if kind == 'start' and any((tid, turn, k) in rows for k in KINDS):
            continue
        if kind != 'start':
            # Turn timestamps use whole seconds. Never let a preceding approval
            # remain the latest state merely because its hook has finer precision.
            for k in ('start', 'approval'):
                if (tid, turn, k) in rows:
                    ts = max(ts, rows[(tid, turn, k)][1] + 1)
            if kind in ('failure', 'interrupt'):
                rows.pop((tid, turn, 'result'), None)
        version = 'turn-result' if kind == 'result' else kind
        rows[(tid, turn, kind)] = (_event_id(tid, turn, version), ts, summary, '', '', 'turn')
    # Wall times mix asynchronous callbacks in milliseconds and history in whole
    # seconds. Within one thread prefer the actual turn order, then the terminal event.
    result = []
    by_thread = {}
    phases = {'start': 0, 'approval': 1, 'result': 2, 'interrupt': 3, 'failure': 4}
    for (tid, turn, kind), row in rows.items():
        by_thread.setdefault(tid, []).append((turn, kind, row))
    for tid, items in by_thread.items():
        first = {}
        for turn, kind, row in items:
            first[turn] = min(first.get(turn, row[1]), row[1])
        versioned = all(len(turn) == 36 and turn[14] == '7' for turn in first)
        items.sort(key=lambda r: (r[0] if versioned else first[r[0]], phases[r[1]], r[2][1]), reverse=True)
        for i, (_, kind, row) in enumerate(items[:18]):
            key, ts, summary, step, question, origin = row
            result.append(dict(id=key, threadId=tid, kind=kind, at=ts, summary=summary, next=step,
                               question=question, origin=origin, read=key in read, current=i == 0))
    result.sort(key=lambda e: (e['current'],e['at']), reverse=True)
    return result, len(pending), newest


def _with_backlog(raw, retry):
    # Apply the same ordering as the writer even while its SQLite lock is busy.
    phase = {'start': 0, 'approval': 1, 'result': 2, 'interrupt': 2}
    latest, seen = {}, set()
    for _, tid, turn, kind, ts, *_ in raw:
        latest.setdefault(tid, (turn, kind, ts))
        seen.add((tid, turn))
    for row in sorted(retry, key=lambda r: (r[4], r[2], phase[r[3]])):
        key, tid, turn, kind, ts, *parts = row
        if (not _valid_id(tid) or not isinstance(turn, str)
                or not (TURN_ID.fullmatch(turn) or re.fullmatch('t-[0-9a-f]{64}', turn))
                or key != _event_id(tid, turn, kind) or ts > time.time_ns() // 1000000 + 60000
                or not all(isinstance(x, str) and len(x) <= 240 for x in parts)):
            raise ValueError
        if tid in latest:
            last_turn, previous, at = latest[tid]
            if turn == last_turn:
                if phase[kind] <= phase[previous]:
                    continue
            elif ((tid, turn) in seen or
                    (turn < last_turn if len(turn) == len(last_turn) == 36 and turn[14] == last_turn[14] == '7'
                     else ts < at)):
                continue
            ts = max(ts, at + 1)
        latest[tid] = turn, kind, ts
        seen.add((tid, turn))
        raw.append((key, tid, turn, kind, ts, *parts))
    return raw


def _seen(folder):
    path = folder/'seen.json'
    if not path.exists():
        return {}
    _safe(path)
    data = json.loads(path.read_bytes())
    if not isinstance(data, dict) or not all(KEY.fullmatch(k) and type(v) is int for k, v in data.items()):
        raise ValueError
    return data


def progress(threads):
    home = _home()
    folder = home/'parallel-board'
    state = dict(status='off', issues=[], events=[], pending=0, latest=0)
    if not (folder/'install.json').exists():
        return state
    now = time.time_ns()//1_000_000
    try:
        since = _config(home, folder)
    except ERRORS:
        state.update(status='error', issues=['自动同步配置不完整或安装文件已改变。'])
        return state
    start = max(now-90*DAY, since)
    visible = {t['id'] for t in threads}
    issues = state['issues']
    try:
        raw = _read_events(folder, start)
    except ERRORS:
        raw = []
        issues.append('本地进展库暂时不可读。')
    try:
        fallback = folder/'backlog'
        if fallback.exists():
            _safe(fallback, True)
            retry = []
            for i, path in enumerate(fallback.glob('*.json')):
                if i >= 128:
                    raise ValueError
                _safe(path)
                if not KEY.fullmatch(path.stem) or path.stat().st_size > 8192:
                    raise ValueError
                record = json.loads(path.read_bytes())
                if not isinstance(record, list) or len(record) != 8 or record[0] != path.stem:
                    raise ValueError
                if type(record[4]) is int and record[4] >= start:
                    retry.append(record)
            if retry:
                raw = _with_backlog(raw.copy(), retry)
                issues.append('有进展暂存在本机，已合并显示。')
    except ERRORS:
        issues.append('暂存进展无法读取。')
    try:
        lifecycle = _read_turns(home, start, visible)
    except ERRORS:
        lifecycle = []
        issues.append('轮次状态暂时不可读，仅显示已接收的事件。')
    try:
        read = _seen(folder)
    except ERRORS:
        read = {}
        issues.append('本机已读标记无法读取。')
    try:
        events, pending, newest = _merge(raw, lifecycle, visible, read, now, start)
    except ERRORS:
        state.update(status='error', issues=['进展记录格式异常，请检查本地进展库。'])
        return state
    state.update(status='partial' if issues else 'received' if newest else 'waiting',
                 events=events, pending=pending, latest=newest, since=since)
    return state


def mark_seen(ids, events):
    allowed = {e['id'] for e in events}
    if (not isinstance(ids, list) or not 1 <= len(ids) <= 12
            or not all(isinstance(k, str) and k in allowed for k in ids)):
        raise ValueError
    folder = _home()/'parallel-board'
    _safe(folder, True)
    with os.fdopen(os.open(folder/'seen.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600), 'r+b') as lock:
        _safe(folder/'seen.lock')
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        now = time.time_ns()//1_000_000
        seen = {k: ts for k, ts in _seen(folder).items() if ts > now-90*DAY}
        seen.update(dict.fromkeys(ids, now))
        if len(seen) > 10000:
            seen = dict(sorted(seen.items(), key=lambda pair: pair[1])[-10000:])
        fd, tmp = tempfile.mkstemp(dir=folder)
        try:
            with os.fdopen(fd, 'w') as handle:
                json.dump(seen, handle)
            os.replace(tmp, folder/'seen.json')
        finally:
            Path(tmp).unlink(missing_ok=True)


def annotate_running(threads):
    # Require the desktop's active list AND an unfinished turn. Old interrupted
    # launches can leave an inProgress row in the history indefinitely.
    home = _home()
    try:
        visible = {t['id'] for t in threads}
        rows = _rows(home/'sqlite/codex.db',
                     'SELECT thread_id,observed_at_ms FROM active_chat_turns')
        now = time.time_ns()//1_000_000
        active = {tid for tid, at in rows if tid in visible and type(at) is int and now-8*3600000 < at <= now+60000}
        if not active:
            return
        turns = _read_turns(home, now-DAY, active)
        latest = {}
        for tid, _, status, _, end in turns:
            latest.setdefault(tid, status == 'inProgress' and end is None)
        for t in threads:
            if latest.get(t['id']):
                t['state'] = 'running'
    except ERRORS:
        pass


def preferences():
    folder = _home()/'parallel-board'
    path = folder/'preferences.json'
    if not path.exists():
        return {'marks': {}, 'sort': 'new', 'fold': False}
    _safe(folder, True)
    _safe(path)
    if path.stat().st_size > 4*1024*1024:
        raise ValueError
    value = json.loads(path.read_bytes())
    if (not isinstance(value.get('marks'), dict) or value.get('sort') not in ('new', 'old')
            or type(value.get('fold')) is not bool
            or any(not _valid_id(k) or not isinstance(v, str) or len(v) > 240
                   for k,v in value['marks'].items())):
        raise ValueError
    return value


def save_preference(body, threads):
    if body.keys() == {'id', 'note'}:
        note = body['note']
        if not any(t['id'] == body['id'] for t in threads) or (note is not None and (
                not isinstance(note, str) or len(note) > 240 or '\0' in note)):
            raise ValueError
    elif body.keys() == {'sort'} and body['sort'] in ('new', 'old'):
        pass
    elif body.keys() == {'fold'} and type(body['fold']) is bool:
        pass
    else:
        raise ValueError
    folder = _home()/'parallel-board'
    folder.mkdir(mode=0o700, exist_ok=True)
    _safe(folder, True)
    with os.fdopen(os.open(folder/'preferences.lock', os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW|os.O_NONBLOCK, 0o600), 'r+b') as lock:
        _safe(folder/'preferences.lock')
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        prefs = preferences()
        if 'id' in body:
            if note is None:
                prefs['marks'].pop(body['id'], None)
            else:
                prefs['marks'][body['id']] = note
        else:
            prefs.update(body)
        data = json.dumps(prefs, ensure_ascii=False).encode()
        if len(data)>4*1024*1024:
            raise OSError
        fd, tmp = tempfile.mkstemp(dir=folder)
        try:
            with os.fdopen(fd, 'wb') as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, folder/'preferences.json')
        finally:
            Path(tmp).unlink(missing_ok=True)
    return prefs
