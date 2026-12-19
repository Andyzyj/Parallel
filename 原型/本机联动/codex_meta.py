"""Read the local Codex desktop project's metadata without opening rollouts."""

from collections import Counter
from contextlib import closing
import json
import os
from pathlib import Path
import re
import sqlite3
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
            SELECT json_group_object(p.key, json_extract(p.value, '$.name'))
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


def _threads(home, data, names):
    # The desktop catalog excludes drafts and hidden runs. The state DB has
    # fresher timestamps. Only name is an explicit title, title may be a prompt.
    catalog = _rows(home / "sqlite" / "codex.db", """
        SELECT thread_id FROM local_thread_catalog
        WHERE host_id = 'local' AND missing_candidate = 0
    """)
    hosts = data["thread-project-membership-host-ids"]
    visible = [tid for tid, in catalog if _valid_id(tid) and hosts.get(tid, "local") == "local"]
    states = [p for p in home.glob("state_*.sqlite") if re.fullmatch(r"state_[0-9]+\.sqlite", p.name)]
    state = max(states, key=lambda p: int(p.stem[6:]))
    rows = _rows(state, """
        SELECT id, name, project_id, COALESCE(updated_at_ms, updated_at * 1000)
        FROM threads
        WHERE id IN (SELECT value FROM json_each(?))
          AND archived = 0 AND archived_at IS NULL
          AND attached_thread_parent_id IS NULL
          AND source IN ('vscode', 'cli', 'appServer', 'app_server')
          AND (thread_source IS NULL OR thread_source IN
               ('user', 'agent_created_thread', 'voice_chat', 'cloud_threads.create'))
          AND NOT EXISTS (SELECT 1 FROM thread_spawn_edges WHERE child_thread_id = threads.id)
        ORDER BY 4 DESC, id
    """, (json.dumps(visible),))
    unassigned = set(data["projectless-thread-ids"])
    assignments = data["thread-project-assignments"]
    result = []
    for tid, title, pid, updated in rows:
        if type(updated) is not int or not 0 < updated <= 8640000000000000:
            continue
        # Desktop membership follows stable IDs, even for renamed projects,
        # worktrees and threads whose working directory is outside the project.
        if tid in assignments:
            link = assignments[tid]
            pid = link.get("projectId") if isinstance(link, dict) and link.get("projectKind") == "local" else None
        if tid in unassigned or not isinstance(pid, str) or pid not in names:
            pid = _UNASSIGNED
        result.append({
            "id": tid, "projectId": pid,
            "title": title.strip() if isinstance(title, str) and title.strip() else "未命名会话",
            "updatedAt": updated, "state": "unknown",
        })
    return result


def snapshot():
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser().absolute()
    warnings = []
    try:
        data = _settings(home)
        projects = data["local-projects"]
        names = {}
        for pid in [*data["project-order"], *projects]:
            if not _valid_id(pid) or pid not in projects:
                continue
            name = projects[pid]
            names[pid] = name.strip() if isinstance(name, str) and name.strip() else "未命名项目"
    except _READ_ERRORS:
        return {"projects": [], "threads": [], "warnings": ["无法读取本机项目，请打开 Codex 后刷新。"]}

    try:
        threads = _threads(home, data, names)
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
