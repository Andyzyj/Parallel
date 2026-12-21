"""Read the local Codex desktop project's metadata without opening rollouts."""

from collections import Counter
from contextlib import closing
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import sqlite3
from typing import Optional
from uuid import UUID


_READ_ERRORS = (OSError, sqlite3.Error, ValueError, KeyError, TypeError, RecursionError)
_UNASSIGNED = "unassigned"


def _rows(path, query, params=()):
    # Opening a closed WAL database normally can create -wal and -shm files.
    # Immutable mode is only safe for our short read when no live WAL exists.
    wal = path.with_name(path.name + "-wal")
    active = wal.is_file() and wal.stat().st_size > 0
    if not path.is_file() or (active and not path.with_name(path.name + "-shm").is_file()):
        raise OSError
    uri = path.as_uri() + "?mode=ro"
    if not active:
        with path.open("rb") as file:
            if file.read(20)[18:20] == b"\x02\x02":
                uri += "&immutable=1"
    with closing(sqlite3.connect(uri, uri=True, timeout=0.5)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA trusted_schema=OFF")
        return db.execute(query, params).fetchall()


def _valid_id(value):
    if not isinstance(value, str) or len(value) != 36:
        return False
    try:
        uid = UUID(value)
    except ValueError:
        return False
    return uid.version in range(1, 9) and str(uid) == value.lower()


def _settings(home):
    rows = _rows(home / ".codex-global-state.sqlite", """
        SELECT key, CASE WHEN key = 'local-projects' THEN (
            SELECT json_group_object(p.key, json_object(
                'name', json_extract(p.value, '$.name'),
                'rootPaths', json_extract(p.value, '$.rootPaths')
            ))
            FROM json_each(settings.value) AS p
        ) ELSE value END
        FROM settings WHERE scope = 'global' AND key IN (
            'local-projects', 'project-order', 'thread-project-assignments',
            'thread-project-membership-host-ids', 'projectless-thread-ids'
        )
    """)
    data = {key: json.loads(value) for key, value in rows}
    if not isinstance(data.get("local-projects"), dict):
        raise ValueError
    for key in ("thread-project-assignments", "thread-project-membership-host-ids"):
        if not isinstance(data.setdefault(key, {}), dict):
            raise ValueError
    for key in ("project-order", "projectless-thread-ids"):
        if not isinstance(data.setdefault(key, []), list):
            raise ValueError
    return data


def _unique_roots(projects):
    index = {}
    for pid, paths in projects:
        if not (_valid_id(pid) and isinstance(paths, list) and paths
                and all(isinstance(p, str) and p.startswith('/') and '\0' not in p for p in paths)):
            continue
        roots = frozenset(paths)
        index[roots] = pid if roots not in index else None
    return index


def _project_map(state, projects):
    # Desktop and app-server IDs can differ. Only a one-to-one match of the
    # entire root set identifies a project across the two namespaces.
    desktop = _unique_roots((pid, item['rootPaths']) for pid, item in projects.items())
    if not desktop:
        return {}
    try:
        rows = _rows(state, """
            SELECT p.id, json_group_array(r.path)
            FROM projects p JOIN project_roots r ON r.project_id = p.id GROUP BY p.id
        """)
    except sqlite3.OperationalError as exc:
        if not str(exc).startswith(('no such table:', 'no such column:')):
            raise
        return {}
    server = _unique_roots((pid, json.loads(paths)) for pid, paths in rows)
    return {pid: desktop[roots] for roots, pid in server.items() if pid and desktop.get(roots)}


def _catalog(path, extra):
    base = """
        SELECT thread_id, 0 AS pending FROM local_thread_catalog
        WHERE host_id = 'local' AND missing_candidate = 0
    """
    # A confirmed reply can precede the desktop scan. Never revive a thread
    # already marked missing or removed, even if its result is still cached.
    try:
        return _rows(path, f"""
            {base}
            AND thread_id NOT IN (
                SELECT thread_id FROM local_thread_catalog_scan_entries
                WHERE host_id = 'local' AND removed IS NOT 0 AND thread_id IS NOT NULL
            )
            UNION ALL
            SELECT value, 1 FROM json_each(?) WHERE value NOT IN (
                SELECT thread_id FROM local_thread_catalog WHERE thread_id IS NOT NULL
                UNION ALL
                SELECT thread_id FROM local_thread_catalog_scan_entries
                WHERE thread_id IS NOT NULL AND (host_id IS NOT 'local' OR removed IS NOT 0)
            )
        """, (json.dumps(list(extra)),))
    except sqlite3.OperationalError as exc:
        if 'no such table: local_thread_catalog_scan_entries' not in str(exc):
            raise
        return _rows(path, base)


@dataclass(frozen=True)
class NumberThread:
    id: str
    project_id: str
    created_ms: int
    name: Optional[str]


def _number_catalog(path, ids):
    # Display can bridge a delayed scan. Renaming requires one confirmed local record.
    selected = None if ids is None else json.dumps(list(ids))
    return _rows(path, """
        SELECT thread_id, 0 FROM local_thread_catalog
        WHERE (? IS NULL OR thread_id IN (SELECT value FROM json_each(?)))
          AND thread_id NOT IN (
            SELECT thread_id FROM local_thread_catalog_scan_entries
            WHERE thread_id IS NOT NULL AND (host_id IS NOT 'local' OR removed IS NOT 0)
          )
        GROUP BY thread_id
        HAVING COUNT(*)=1 AND SUM(host_id='local' AND missing_candidate=0)=1
    """, (selected, selected))


def _creation_time(state):
    columns = {row[1] for row in _rows(state, "PRAGMA table_info(threads)")}
    ms = "t.created_at_ms" if "created_at_ms" in columns else "NULL"
    sec = "t.created_at" if "created_at" in columns else "NULL"
    if ms == sec == "NULL":
        raise ValueError("Missing thread creation time")
    return f"""CASE WHEN typeof({ms})='integer' AND {ms}>0 THEN {ms}
        WHEN ({ms} IS NULL OR {ms}=0) AND typeof({sec})='integer'
             AND {sec} BETWEEN 1 AND 9223372036854775 THEN {sec}*1000 END"""


def _members(home, data, names, catalog, *, numbering=False, prefixes=False):
    hosts = data["thread-project-membership-host-ids"]
    visible = json.dumps({tid: pending for tid, pending in catalog
                          if _valid_id(tid) and hosts.get(tid, "local") == "local"})
    states = [p for p in home.glob("state_*.sqlite") if re.fullmatch(r"state_[0-9]+\.sqlite", p.name)]
    state = max(states, key=lambda p: int(p.stem[6:]))
    # Only name is an explicit title. The title column may contain a user prompt.
    created = _creation_time(state) if numbering else "NULL"
    title = "substr(t.name,1,10)" if prefixes else "t.name"
    query = f"""
        SELECT t.id, {title}, t.project_id, c.value, {created}
        FROM json_each(?) c JOIN threads t ON t.id = c.key
        WHERE archived = 0 AND archived_at IS NULL
          AND attached_thread_parent_id IS NULL
          AND source IN ('vscode', 'cli', 'appServer', 'app_server')
          AND (thread_source IS NULL OR thread_source IN
               ('user', 'agent_created_thread', 'voice_chat', 'cloud_threads.create'))
          AND NOT EXISTS (SELECT 1 FROM thread_spawn_edges WHERE child_thread_id = t.id)
    """
    if numbering:
        query += " AND thread_source IS NOT 'cloud_threads.create'"
    if prefixes:
        query += " AND t.name GLOB '[0-9][0-9]*'"
    try:
        rows = _rows(state, query + """
            AND agent_role IS NULL
            AND (c.value = 0 OR thread_source IS NULL OR thread_source = 'user')
            ORDER BY t.id
        """, (visible,))
    except sqlite3.OperationalError as exc:
        if numbering or 'no such column: agent_role' not in str(exc):
            raise
        rows = _rows(state, query + " AND c.value = 0 ORDER BY t.id", (visible,))
    unassigned = set(data["projectless-thread-ids"])
    assignments = data["thread-project-assignments"]
    needs_map = any(pid and pid not in names and tid not in assignments and tid not in unassigned
                    for tid, _, pid, _, _ in rows)
    mapping = _project_map(state, data["local-projects"]) if needs_map else {}
    for tid, title, pid, pending, created in rows:
        # Desktop membership follows stable IDs, even for renamed projects,
        # worktrees and threads whose working directory is outside the project.
        if tid in assignments:
            link = assignments[tid]
            pid = link.get("projectId") if isinstance(link, dict) and link.get("projectKind") == "local" else None
        elif pid not in names:
            pid = mapping.get(pid)
        if tid in unassigned or not isinstance(pid, str) or pid not in names:
            if pending:
                continue
            pid = _UNASSIGNED
        yield tid, title, pid, pending, created


def scan_number_threads(home, pid, *, since_ms=0, ids=None, prefixes=False):
    data = _settings(home)
    projects = data["local-projects"]
    if not _valid_id(pid) or pid not in projects:
        raise ValueError("Unknown project")
    catalog = _number_catalog(home / "sqlite" / "codex.db", ids)
    result = []
    for tid, title, project, _, created in _members(
            home, data, projects, catalog, numbering=True, prefixes=prefixes):
        if project == pid and created and created >= since_ms:
            if title is not None and not isinstance(title, str):
                raise ValueError("Invalid thread name")
            result.append(NumberThread(tid, pid, created, title or None))
    return sorted(result, key=lambda t: (t.created_ms, t.id))


def _threads(home, data, names, extra=()):
    catalog = _catalog(home / "sqlite" / "codex.db", {tid for tid in extra if _valid_id(tid)})
    result = []
    for tid, title, pid, pending, _ in _members(home, data, names, catalog):
        title = title.strip() if isinstance(title, str) else ""
        if pending and not title:
            continue
        result.append({
            "id": tid, "projectId": pid,
            "title": title or "未命名会话",
            "updatedAt": 0,
        })
    return result


def snapshot(extra=()):
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser().absolute()
    warnings = []
    try:
        data = _settings(home)
        projects = data["local-projects"]
        names = {}
        for pid in [*data["project-order"], *projects]:
            if not _valid_id(pid) or pid not in projects:
                continue
            name = projects[pid]["name"]
            names[pid] = name.strip() if isinstance(name, str) and name.strip() else "未命名项目"
    except _READ_ERRORS:
        return {"projects": [], "threads": [], "warnings": ["无法读取本机项目，请打开 Codex 后刷新。"]}

    try:
        threads = _threads(home, data, names, extra)
    except _READ_ERRORS:
        threads = []
        warnings.append("无法读取本机会话目录，请打开 Codex 后刷新。")
    if any(t["projectId"] == _UNASSIGNED for t in threads):
        names[_UNASSIGNED] = "未归类"

    totals = Counter(names.values())
    seen = Counter()
    for pid in sorted(names):
        name = names[pid]
        if totals[name] > 1:
            seen[name] += 1
            names[pid] = f"{name} · {seen[name]}"
    projects = [{"id": pid, "name": name} for pid, name in names.items()]
    return {"projects": projects, "threads": threads, "warnings": warnings}
