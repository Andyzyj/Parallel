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
# Host completion times are whole seconds. Give the asynchronous Stop hook
# its two-second execution window plus rounding before using metadata alone.
STOP_GRACE_MS = 3000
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
        FROM events WHERE kind='result' AND at_ms>=? ORDER BY at_ms DESC,rowid DESC LIMIT 10000
    """, (start,))


def _read_turns(home, visible, start):
    states = [path for path in home.glob('thread_history_*.sqlite')
              if re.fullmatch(r'thread_history_[0-9]+\.sqlite', path.name)]
    if not states:
        raise FileNotFoundError
    db = max(states, key=lambda p: int(p.stem.rsplit('_', 1)[1]))
    # A final item can exist while streaming, and Stop can fire on commentary
    # alone. A delegated turn can also finish before the user's own answer.
    # Keep a single pre-sync baseline. Cap the timeline after empty replies
    # are removed, or they can push the last real answer out of the window.
    return _rows(db, """
        SELECT thread_id,turn_id,completed_at FROM (
            SELECT thread_id,turn_id,completed_at,rollout_ordinal,
                sum(completed_at < ?) OVER (
                    PARTITION BY thread_id ORDER BY rollout_ordinal DESC ROWS UNBOUNDED PRECEDING
                ) AS historical
            FROM thread_turns
            WHERE thread_id IN (SELECT value FROM json_each(?))
              AND status='completed' AND completed_at IS NOT NULL
              AND started_at <= completed_at
              AND length(trim(first_user_item_id)) > 0
              AND length(trim(final_agent_item_id)) > 0
              AND (root_turn_id IS NULL OR root_turn_id=turn_id)
        ) WHERE historical <= 1 ORDER BY thread_id, rollout_ordinal DESC
    """, (start // 1000, json.dumps(sorted(visible))))


def _event_id(thread, turn, kind):
    return hashlib.sha256(f'{thread}/{turn}/{kind}'.encode()).hexdigest()


def _timestamps(path):
    if not path.exists():
        return {}
    _safe(path)
    if path.stat().st_size > 1024*1024:
        raise ValueError
    data = json.loads(path.read_bytes())
    if not isinstance(data, dict) or not all(KEY.fullmatch(k) and type(v) is int for k, v in data.items()):
        raise ValueError
    return data


def _save(path, values):
    fd, tmp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as handle:
            json.dump(values, handle, ensure_ascii=False)
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


def _published(path):
    if not path.exists():
        return {}
    _safe(path)
    if path.stat().st_size > 32*1024*1024:
        raise ValueError
    data = json.loads(path.read_bytes())
    if not isinstance(data, dict) or len(data) > 10000:
        raise ValueError
    for key, value in data.items():
        if not (KEY.fullmatch(key) and isinstance(value, list) and len(value) >= 2
                and type(value[0]) is int and (value[1:] in (['empty'], ['turn'])
                or value[1] == 'hook' and len(value) == 5
                and all(isinstance(s, str) and len(s) <= 240 for s in value[2:]))):
            raise ValueError
    return data


def _remember(folder, previous, decisions):
    # Only cache a thread's current sanitized hint. A new start can evict
    # that exact Stop from the bounded inbox before there is a new answer.
    if len(decisions) > 10000:
        decisions = dict(sorted(decisions.items(), key=lambda item: item[1][0])[-10000:])
    if decisions == previous:
        return
    path = folder/'published.json'
    with os.fdopen(os.open(folder/'published.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW |
                          os.O_NONBLOCK, 0o600), 'r+b') as lock:
        _safe(folder/'published.lock')
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if _published(path) != previous:
            raise OSError
        _save(path, decisions)


def _publish(threads, turns, raw, read, folder, start, now, retry):
    summaries = {}
    for key, tid, turn, kind, ts, summary, step, question in raw:
        if kind != 'result':
            continue
        if (not _valid_id(tid) or not isinstance(turn, str) or key != _event_id(tid, turn, kind)
                or type(ts) is not int or ts > now + 60_000
                or not all(isinstance(s, str) and len(s) <= 240 for s in (summary, step, question))):
            raise ValueError
        if not summary.strip() or summary == '本轮暂无可用摘要':
            summaries.setdefault(key, ['empty'])
        else:
            summaries.setdefault(key, ['hook', summary, step, question])
    catalog = {t['id']: t for t in threads}
    previous = _published(folder/'published.json')
    decisions, counts, events = {}, {}, []
    for tid, turn, ended in turns:
        if (tid not in catalog or not isinstance(turn, str) or not TURN_ID.fullmatch(turn)
                or type(ended) is not int or not 0 < ended * 1000 <= now + 60000):
            continue
        count = counts.get(tid, 0)
        if count >= 18:
            continue
        at = ended * 1000
        key = _event_id(tid, turn, 'result')
        # A matching receipt proves the reply crossed the activation boundary,
        # even if the host rounded its completion time down to the same second.
        if at < start and (at + 999 < start or key not in summaries and key not in previous):
            if not count:
                catalog[tid]['updatedAt'] = at
            counts[tid] = 18
            continue
        if key in previous:
            decision = previous[key]
        elif key in summaries:
            decision = [at, *summaries[key]]
        elif now < at + STOP_GRACE_MS:
            retry.append(at + STOP_GRACE_MS)
            continue
        else:
            decision = [at, 'turn']
        at, origin = decision[:2]
        if origin != 'hook' or not count:
            decisions[key] = decision
        if origin == 'empty':
            continue
        if not count:
            catalog[tid]['updatedAt'] = at
        counts[tid] = count + 1
        summary, step, question = decision[2:] if origin == 'hook' else ('原会话有新回复', '', '')
        # Older builds assigned a second key to the same metadata-only answer.
        seen = key in read or _event_id(tid, turn, 'turn-result') in read
        events.append(dict(id=key, threadId=tid, kind='result', at=at, summary=summary,
                           next=step, question=question, origin=origin, read=seen, current=count == 0))
    _remember(folder, previous, decisions)
    events.sort(key=lambda e: (e['current'], e['at']), reverse=True)
    return events


def _seen(folder):
    return _timestamps(folder/'seen.json')


def progress(threads, retry=None):
    home = _home()
    folder = home/'parallel-board'
    state = dict(status='off', issues=[], events=[], pending=0, latest=0)
    now = time.time_ns()//1_000_000
    try:
        since = _config(home, folder) if (folder/'install.json').exists() else None
    except ERRORS:
        state.update(status='error', issues=['自动同步配置不完整或安装文件已改变。'])
        return state
    start = max(now-90*DAY, since) if since else now
    if not threads:
        if since:
            state.update(status='waiting', since=since)
        return state
    try:
        turns = _read_turns(home, {t['id'] for t in threads}, start)
    except ERRORS:
        state.update(status='error', issues=['无法确认最终答复，请检查本机 Codex 的轮次记录。'])
        return state
    if not since:
        latest = {}
        for tid, _, ended in turns:
            if type(ended) is int and 0 < ended * 1000 <= now:
                latest.setdefault(tid, ended * 1000)
        for t in threads:
            t['updatedAt'] = latest.get(t['id'], 0)
        return state
    try:
        raw = _read_events(folder, start)
    except ERRORS:
        state.update(status='error', issues=['本地进展库暂时不可读。'])
        return state
    try:
        fallback = folder/'backlog'
        if fallback.exists():
            _safe(fallback, True)
            for i, path in enumerate(fallback.glob('*.json')):
                if i >= 128:
                    raise ValueError
                _safe(path)
                if not KEY.fullmatch(path.stem) or path.stat().st_size > 8192:
                    raise ValueError
                record = json.loads(path.read_bytes())
                if not isinstance(record, list) or len(record) != 8 or record[0] != path.stem:
                    raise ValueError
                if record[3] == 'result' and type(record[4]) is int and record[4] >= start:
                    raw.append(record)
    except ERRORS:
        state.update(status='error', issues=['暂存进展无法读取。'])
        return state
    try:
        read = _seen(folder)
        events = _publish(threads, turns, raw, read, folder, start, now, retry if retry is not None else [])
    except ERRORS:
        state.update(status='error', issues=['无法确认本机结果或已读标记，请检查本地进展库。'])
        return state
    newest = max((e['at'] for e in events), default=0)
    state.update(status='received' if events else 'waiting', events=events, latest=newest, since=since)
    if any(e['origin'] == 'hook' for e in events) and not (folder/'progress.sqlite3').exists():
        state.update(status='partial', issues=['本地进展库暂时不可用，已保留确认过的摘要。'])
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
            seen = dict(sorted(seen.items(), key=lambda item: item[1])[-10000:])
        _save(folder/'seen.json', seen)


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
