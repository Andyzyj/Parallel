"""Publish confirmed replies, recovering missing hints from exact final items only."""

import fcntl
from functools import lru_cache
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shlex
import sqlite3
import stat
import tempfile
import time

from codex_meta import _rows, _valid_id, snapshot
from desktop_seen import covered_turns

DAY = 86_400_000
# Host completion times are whole seconds. Give the asynchronous Stop hook
# its two-second execution window plus rounding before using metadata alone.
STOP_GRACE_MS = 3000
HOOKS = ('UserPromptSubmit', 'PermissionRequest', 'Stop', 'Interrupt')
SKILL = 'skills/parallel-board'
ERRORS = (ValueError, TypeError, sqlite3.Error, OSError, KeyError, RecursionError, AttributeError)
TURN_ID = re.compile(r'[a-fA-F0-9]{8}-[a-fA-F0-9]{4}-[1-8][a-fA-F0-9]{3}-[89abAB][a-fA-F0-9]{3}-[a-fA-F0-9]{12}')
KEY = re.compile(r'[0-9a-f]{64}')
GENERIC = ('本轮已有回复，请到原会话查看', '原会话有新回复')
HINT_REVISION = 3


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


def _history_db(home):
    states = [path for path in home.glob('thread_history_*.sqlite')
              if re.fullmatch(r'thread_history_[0-9]+\.sqlite', path.name)]
    if not states:
        raise FileNotFoundError
    return max(states, key=lambda p: int(p.stem.rsplit('_', 1)[1]))


def _read_turns(home, visible, start):
    db = _history_db(home)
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


@lru_cache(maxsize=1)
def _digest():
    path = Path(__file__).resolve().parents[1]/'自动同步/parallel-board/scripts/digest.py'
    spec = importlib.util.spec_from_file_location('board_digest', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.summarize


def _in_flight(home, db, now, tids):
    # A desktop start can precede the first turn item. A stale catalogue
    # flag can only delay migration briefly, never create a result.
    try:
        active = {tid for tid, in _rows(home/'sqlite/codex.db', """
            SELECT thread_id FROM active_chat_turns WHERE observed_at_ms BETWEEN ? AND ?
        """, (now-120000, now+60000))}
    except sqlite3.OperationalError as exc:
        if not str(exc).startswith(('no such table:', 'no such column:')):
            raise
        active = set()
    active.update(tid for tid, in _rows(db, """
        SELECT t.thread_id FROM thread_turns t
        WHERE t.thread_id IN (SELECT value FROM json_each(?))
          AND t.status='inProgress' AND (t.root_turn_id IS NULL OR t.root_turn_id=t.turn_id)
          AND NOT EXISTS (SELECT 1 FROM thread_turns n WHERE n.thread_id=t.thread_id
              AND n.rollout_ordinal>t.rollout_ordinal
              AND (n.root_turn_id IS NULL OR n.root_turn_id=n.turn_id))
    """, (json.dumps(sorted(tids)),)))
    return active


def _generic(decision):
    return (decision[1] in ('hook', 'checked') and decision[2] in GENERIC
            and not any(decision[3:5]))


def _weak(decision):
    return (decision[1] in ('hook', 'answer', 'checked')
            and (decision[2] in GENERIC or decision[2].startswith('回复涉及')))


def _needs_hint(decision):
    # A new filter gets one attempt at a previous generic hint, without
    # republishing the receipt or reconsidering already useful summaries.
    if decision[1] in ('turn', 'deferred'):
        return True
    return (decision[1] == 'metadata' or _weak(decision)) and decision[-1] != HINT_REVISION


class _Recovery:
    def __init__(self, home, now, catalog):
        self.home, self.now, self.catalog = home, now, catalog
        self.db = _history_db(home)
        self.active = None
        self.unsupported = False

    def recover(self, tid, turn, ended, decision, existing, seen, current, receipt):
        if existing:
            if self.active is None:
                self.active = _in_flight(self.home, self.db, self.now, self.catalog)
            if tid in self.active:
                return decision
        at = decision[0]
        if decision[1] == 'turn' and existing and receipt and receipt[0] == 'hook':
            candidate = [at, *receipt]
            if not _generic(candidate):
                if not current or seen:
                    candidate[4] = ''
                return candidate
        # Version 1.1 used 'turn' for every missing digest. Distinguish a new
        # provisional hint so a late receipt cannot change its publication.
        if decision[1] == 'turn':
            decision = [at, 'deferred']
        if self.unsupported:
            return decision
        try:
            rows = self.lookup(tid, turn, ended, existing)
        except sqlite3.OperationalError as exc:
            if not str(exc).startswith(('no such table:', 'no such column:')):
                raise
            self.unsupported = True
            return decision
        if len(rows) != 1:
            raise ValueError
        later, found, text = rows[0]
        if existing and later == 'inProgress':
            return decision
        if not found:
            if not existing:
                # History may commit the final item in a later transaction.
                # Do not publish this new result until the item actually exists.
                return None
            if existing and self.now - at > 60_000:
                return self.checked(decision)
            return decision
        if text:
            try:
                text = text.decode('utf-8')
            except UnicodeDecodeError:
                text = None
        if not text or not text.strip():
            if not existing:
                return [at, 'empty']
            return self.checked(decision)
        summary, step, question = _digest()(text)
        if decision[1] in ('metadata', 'checked') or existing and _weak(decision):
            if summary in GENERIC or summary.startswith('回复涉及'):
                return self.checked(decision)
            step = question = ''
            if len(decision) >= 5:
                step, question = decision[3:5]
        elif not current or later or (existing and seen):
            question = ''
        if summary in GENERIC and not step and not question:
            return self.checked(decision)
        hint = [at, 'answer', summary, step, question]
        return self.checked(hint) if _weak(hint) else hint

    @staticmethod
    def checked(decision):
        if decision[1] in ('hook', 'answer') and not _generic(decision):
            return [*decision[:5], HINT_REVISION]
        if decision[1] in ('hook', 'checked'):
            return [decision[0], 'checked', *decision[2:5], HINT_REVISION]
        return [decision[0], 'metadata', HINT_REVISION]

    def lookup(self, tid, turn, ended, existing):
        # Only the identified public final text crosses the SQL boundary.
        # Reject duplicate keys: different JSON readers can disagree on them.
        return _rows(self.db, """
            WITH turn AS (
                SELECT t.thread_id,t.turn_id,t.final_agent_item_id,
                    (SELECT status FROM thread_turns n WHERE n.thread_id=t.thread_id
                    AND n.rollout_ordinal>t.rollout_ordinal
                    AND (n.root_turn_id IS NULL OR n.root_turn_id=n.turn_id)
                    ORDER BY n.rollout_ordinal DESC LIMIT 1) AS later
                FROM thread_turns t
                WHERE t.thread_id=? AND t.turn_id=? AND t.completed_at=?
                    AND t.status='completed' AND t.started_at<=t.completed_at
                    AND length(trim(t.first_user_item_id))>0 AND length(trim(t.final_agent_item_id))>0
                    AND (t.root_turn_id IS NULL OR t.root_turn_id=t.turn_id)
            )
            SELECT t.later, i.item_id IS NOT NULL, CASE
                WHEN ? AND t.later='inProgress' THEN NULL
                WHEN i.item_type IS NOT 'agentMessage' OR NOT json_valid(i.item_json) THEN NULL
                WHEN json_extract(i.item_json, '$.type')='agentMessage'
                  AND json_extract(i.item_json, '$.id')=i.item_id
                  AND json_extract(i.item_json, '$.phase')='final_answer'
                  AND json_type(i.item_json, '$.text')='text'
                  AND instr(i.item_json,char(92)||'u0000')=0
                  AND (SELECT count(*) FROM json_each(i.item_json) WHERE key IN ('type','id','phase','text'))=4
                THEN CAST(substr(json_extract(i.item_json, '$.text'),1,32769) AS BLOB) END
            FROM turn t LEFT JOIN thread_items i ON i.thread_id=t.thread_id
                AND i.turn_id=t.turn_id AND i.item_id=t.final_agent_item_id
        """, (tid, turn, ended, existing))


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
        if not (KEY.fullmatch(key) and isinstance(value, list) and len(value) >= 2 and type(value[0]) is int):
            raise ValueError
        if value[1] in ('checked', 'metadata', 'hook', 'answer') and type(value[-1]) is int:
            if not 1 <= value[-1] <= HINT_REVISION:
                raise ValueError
            value = value[:-1]
        if not (value[1:] in (['empty'], ['turn'], ['metadata'], ['deferred'])
                or value[1] in ('hook', 'checked', 'answer') and len(value) == 5
                and all(isinstance(s, str) and len(s) <= 240 for s in value[2:])):
            raise ValueError
    return data


def _remember(folder, previous, decisions):
    # Cache sanitized hints and negative decisions to avoid rereading answers
    # after the next change or a restart, even if the inbox evicts a Stop.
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


def _summaries(raw, now):
    summaries = {}
    candidates = set()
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
            if TURN_ID.fullmatch(turn):
                candidates.add((tid, turn))
    return summaries, candidates


def _publish(threads, turns, summaries, read, folder, start, now, retry):
    catalog = {t['id']: t for t in threads}
    previous = _published(folder/'published.json')
    decisions, counts, events = {}, {}, []
    recovery = None
    unread = {}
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
        # Older builds assigned a second key to the same metadata-only answer.
        seen = key in read or _event_id(tid, turn, 'turn-result') in read
        if key not in previous and _weak(decision) and not _generic(decision):
            # Preserve a live Stop's decision and next step. Revisit only
            # older cached topics on an explicit filter upgrade.
            decision = _Recovery.checked(decision)
        elif _needs_hint(decision):
            recovery = recovery or _Recovery(folder.parent, now, catalog)
            decision = recovery.recover(tid, turn, ended, decision, key in previous, seen,
                                        not count, summaries.get(key))
            if decision is None:
                continue
        decisions[key] = decision
        at, origin = decision[:2]
        origin = {'metadata': 'turn', 'checked': 'hook', 'deferred': 'turn'}.get(origin, origin)
        if origin == 'empty':
            continue
        if not count:
            catalog[tid]['updatedAt'] = at
        counts[tid] = count + 1
        summary, step, question = decision[2:5] if origin != 'turn' else (GENERIC[1], '', '')
        events.append(dict(id=key, threadId=tid, kind='result', at=at, summary=summary,
                           next=step, question=question, origin=origin, read=seen, current=count == 0))
        if not seen:
            unread[tid, turn] = (ended, events[-1])
    _remember(folder, previous, decisions)
    if unread:
        covered = covered_turns(folder.parent, _history_db(folder.parent),
                                [(t, u, v[0]) for (t, u), v in unread.items()])
        if covered:
            matched = [unread[key][1] for key in covered]
            _persist_seen(folder, [e['id'] for e in matched])
            for event in matched:
                event['read'] = True
    events.sort(key=lambda e: (e['current'], e['at']), reverse=True)
    return events


def _seen(folder):
    return _timestamps(folder/'seen.json')


def progress(threads, retry=None, board=None):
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
    if not threads and (not since or board is None or board['warnings']):
        if since:
            state.update(status='waiting', since=since)
        return state
    visible = {t['id'] for t in threads}
    if not since:
        try:
            turns = _read_turns(home, visible, start)
        except ERRORS:
            state.update(status='error', issues=['无法确认最终答复，请检查本机 Codex 的轮次记录。'])
            return state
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
        summaries, candidates = _summaries(raw, now)
        pending = {tid for tid, _ in candidates} - visible if board is not None else set()
        turns = _read_turns(home, visible | pending, start)
        if pending:
            confirmed = {tid for tid, turn, ended in turns
                         if tid in pending and (tid, turn) in candidates and type(ended) is int
                         and start - 999 <= ended * 1000 <= now + 60000}
            if confirmed:
                updated = snapshot(extra=confirmed)
                if updated['warnings']:
                    raise ValueError
                board.update(updated)
                threads = board['threads']
    except ERRORS:
        state.update(status='error', issues=['无法确认最终答复，请检查本机 Codex 的轮次记录。'])
        return state
    if not threads:
        state.update(status='waiting', since=since)
        return state
    try:
        read = _seen(folder)
        events = _publish(threads, turns, summaries, read, folder, start, now, retry if retry is not None else [])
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
    _persist_seen(_home()/'parallel-board', ids)


def _persist_seen(folder, ids):
    _safe(folder, True)
    with os.fdopen(os.open(folder/'seen.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600), 'r+b') as lock:
        _safe(folder/'seen.lock')
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        now = time.time_ns()//1_000_000
        seen = {k: ts for k, ts in _seen(folder).items() if ts > now-90*DAY}
        for key in ids:
            seen.setdefault(key, now)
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
