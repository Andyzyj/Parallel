"""Read the paired computers' catalog without joining it to the Mac's thread store."""
from collections import Counter
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path, PurePath, PurePosixPath, PureWindowsPath
import re
import sqlite3
from typing import Optional

from codex_meta import _rows, _valid_id
from remote_names import DeviceNames
from remote_signals import ACTIVE_TTL, Signals


@dataclass(frozen=True)
class Entry:
    title: str
    path: Optional[PurePath]
    project: Optional[str]
    updated: int


@dataclass(frozen=True)
class Summary:
    at: int = 0
    status: str = 'unknown'
    workspace: Optional[str] = None
    project: Optional[str] = None
    name: Optional[str] = None


EMPTY = Summary()


def _id(*parts):
    return hashlib.sha256('\0'.join(parts).encode()).hexdigest()[:20]


def _catalog(path):
    try:
        return _rows(path, """
            SELECT h.host_id, c.thread_id, c.display_title, c.cwd, c.project_id, c.source_updated_at,
                   (SELECT count(*)=1 FROM local_thread_catalog x WHERE x.thread_id=c.thread_id AND x.missing_candidate=0)
            FROM local_thread_catalog_hosts h
            LEFT JOIN local_thread_catalog c ON c.host_id=h.host_id AND c.missing_candidate=0
                AND c.source_kind IN ('cli','vscode','appServer','app_server')
                AND (c.thread_source IS NULL OR c.thread_source IN ('user','voice_chat','agent_created_thread'))
                AND NOT EXISTS (SELECT 1 FROM local_thread_catalog_scan_entries s
                    WHERE s.host_id=h.host_id AND s.thread_id=c.thread_id AND s.removed IS NOT 0)
            WHERE h.host_kind='remote-control' AND h.host_id GLOB 'remote-control:?*'
            ORDER BY h.host_id, c.source_updated_at DESC, c.thread_id
        """)
    except sqlite3.OperationalError as exc:
        if str(exc) == 'no such table: local_thread_catalog_hosts':
            return []
        raise


def _summaries(home, hosts):
    data = {}
    prefix = 'remote-thread-summaries-v3:'
    keys = json.dumps([prefix + h for h in hosts])
    try:
        rows = _rows(home/'.codex-global-state.sqlite', """
            SELECT s.key, json_extract(j.value,'$.hostId'), json_extract(j.value,'$.conversationId'),
                   json_extract(j.value,'$.updatedAt'), json_extract(j.value,'$.threadRuntimeStatus.type'),
                   json_extract(j.value,'$.threadRuntimeStatus.activeFlags'),
                   json_extract(j.value,'$.workspaceKind'), json_extract(j.value,'$.projectId'),
                   json_extract(j.value,'$.projectName')
            FROM settings s, json_each(s.value) j
            WHERE s.key IN (SELECT value FROM json_each(?)) AND j.type='object'
        """, (keys,))
    except (OSError, sqlite3.Error):
        return data
    for key, host, tid, at, kind, flags, workspace, pid, name in rows:
        if host not in hosts or key != prefix + host or tid not in hosts[host] or type(at) is not int:
            continue
        status = {'active':'running', 'idle':'idle', 'systemError':'error'}.get(kind, 'unknown')
        if status == 'running' and isinstance(flags, str):
            try:
                values = json.loads(flags)
            except ValueError:
                values = []
            if isinstance(values, list) and any(x in ('waitingOnApproval','waitingOnUserInput') for x in values):
                status = 'waiting'
        if at > data.get((host, tid), EMPTY).at:
            data[host, tid] = Summary(at, status, workspace, pid, name)
    return data


def _directory(cwd):
    if not isinstance(cwd, str) or not cwd or '\0' in cwd:
        return None
    win = PureWindowsPath(cwd)
    path = win if win.is_absolute() else PurePosixPath(cwd)
    if not path.is_absolute() or not path.name or '..' in path.parts:
        return None
    tail = [p.lower() for p in path.parts[1:]]
    if (tail[0] in ('users', 'home') and len(tail) <= 2 or 'appdata' in tail
            or any(p in tail for p in ('.codex', '.worktrees'))
            or len(tail) >= 5 and tail[2:4] == ['documents', 'codex']
            and re.fullmatch(r'\d{4}-\d{2}-\d{2}', tail[4])):
        return None
    return path


def _name(value, fallback):
    if not isinstance(value, str):
        return fallback
    return ' '.join(value.split())[:160] or fallback


def _group(host, entry, meta, projects):
    directory = entry.path
    if _valid_id(entry.project) or _valid_id(meta.project):
        key = entry.project if _valid_id(entry.project) else meta.project
        label = _name(meta.name, '') if key == meta.project else ''
        source = 'project'
    elif directory and meta.workspace != 'projectless':
        key = str(directory)
        if isinstance(directory, PureWindowsPath):
            key = key.lower()
        source, label = 'directory', ''
    else:
        key, source, label = '', 'unassigned', '未归类'
    group = _id(host, source, key)
    if group not in projects or (label and meta.at > projects[group]['namedAt']):
        fallback = _name(directory.name, '未命名项目') if directory else '未命名项目'
        projects[group] = dict(id=group, name=label or fallback, source=source, namedAt=meta.at if label else 0)
    return group


def _distinct(projects):
    totals = Counter(p['name'] for p in projects.values())
    seen = Counter()
    for key in sorted(projects):
        group = projects[key]
        del group['namedAt']
        name = group['name']
        if totals[name] > 1:
            seen[name] += 1
            group['name'] = f'{name} · {seen[name]}'
    return list(projects.values())


def _active(db, now):
    try:
        return dict(_rows(db, """SELECT thread_id, max(observed_at_ms) FROM active_chat_turns
            WHERE observed_at_ms BETWEEN ? AND ? GROUP BY thread_id""", (now-ACTIVE_TTL, now)))
    except (OSError, sqlite3.Error):
        return {}


def _status(now, connection, connected, updated, meta, event, active):
    when, status = meta.at, meta.status
    if event and event[0] >= when:
        when, status = event
    # A pending approval is still an active turn. Its heartbeat is not an
    # approval decision, and can't establish that work has resumed.
    if active > when and not (status == 'waiting' and when >= updated
                              and when >= (connected or 0) and now-when <= ACTIVE_TTL):
        when, status = active, 'running'
    if status == 'unknown' or not updated <= when <= now:
        return 'unknown', None
    if status in ('running', 'waiting') and (connection != 'live'
            or when < (connected or 0) or now-when > ACTIVE_TTL):
        return 'unknown', None
    return status, when


class RemoteCatalog:
    def __init__(self, home, *, log_root=None, cache_root=None):
        self.home = home
        if log_root is None and home == Path.home()/'.codex':
            log_root = Path.home()/'Library/Logs/com.openai.codex'
        if cache_root is None and home == Path.home()/'.codex':
            cache_root = Path.home()/'Library/Caches/Codex/Default/Cache/Cache_Data'
        self.names = DeviceNames(cache_root)
        self.signals = Signals(log_root)
        self.previous = []

    def _devices(self, now):
        db = self.home/'sqlite/codex.db'
        hosts = {}
        unique = {}
        if db.is_file():
            for host, tid, title, cwd, pid, updated, only in _catalog(db):
                items = hosts.setdefault(host, {})
                if not _valid_id(tid):
                    continue
                if only:
                    unique[tid] = host
                at = int(updated*1000) if type(updated) in (int,float) and 0 < updated < 253402300800 else 0
                items[tid] = Entry(_name(title, '未命名会话'), _directory(cwd), pid, at)
        self.signals.poll(now, hosts, unique)
        if not hosts:
            return []
        summaries = _summaries(self.home, hosts)
        active = _active(db, now)
        names = self.names.read(now, hosts)
        counts = Counter(name.casefold() for name, _ in names.values())
        devices = []
        for host, items in hosts.items():
            device_id = _id(host)
            label, alias = names.get(host, ('', ''))
            if not label or counts[label.casefold()] > 1:
                label = f'{label or "远端设备"} · {device_id[:6]}'
            connection = self.signals.connection(host, now)
            connected = self.signals.last_connected.get(host)
            projects, threads = {}, []
            for tid, entry in items.items():
                meta = summaries.get((host, tid), EMPTY)
                # A new turn invalidates old activity, but is not a project move.
                # Keep the last explicit membership until Codex supplies a replacement.
                if meta.at > now or (meta.at < entry.updated and not _valid_id(meta.project)):
                    meta = EMPTY
                project = _group(host, entry, meta, projects)
                status, when = _status(now, connection, connected, entry.updated, meta,
                                       self.signals.events.get((host, tid)),
                                       active.get(tid, 0) if unique.get(tid) == host else 0)
                threads.append(dict(id=_id(host, tid), projectId=project, title=entry.title,
                                    updatedAt=entry.updated, status=status, statusAt=when))
            devices.append(dict(id=device_id, name=label, alias=alias,
                                connection=connection, syncedAt=connected, projects=_distinct(projects), threads=threads))
        return devices

    def read(self, now):
        try:
            devices = self._devices(now)
        except (sqlite3.Error, OSError, ValueError, TypeError, OverflowError, RecursionError):
            stale = [dict(d, connection='cached', threads=[
                dict(t, status='unknown', statusAt=None) if t['status'] in ('running','waiting') else t
                for t in d['threads']]) for d in self.previous]
            return dict(devices=stale, warning='远端目录暂不可用。' + ('已保留上次读取的会话。' if stale else ''))
        self.previous = devices
        return dict(devices=devices, warning='')
