"""Personal projects and tasks. Codex supplies visible IDs, never mutable records."""
from datetime import date
import fcntl
import json
import os
from pathlib import Path
import re
import tempfile
import time
from uuid import uuid4

from codex_meta import _valid_id
from progress import _home, _safe


PROJECT = {'name', 'threadIds'}
TASK = {'title', 'projectId', 'codexProjectId', 'threadIds', 'status', 'due', 'notes'}
LINKS = {'projects': ('rp', '所选 Codex 项目'), 'threads': ('rt', '所选会话')}
REMOTE_ID = r'[0-9a-f]{20}'
MAX_BYTES = 32 * 1024 * 1024


class Conflict(Exception):
    pass


def _text(value, label, limit, required=False):
    if not isinstance(value, str) or len(value) > limit or re.search(r'[\0\ud800-\udfff]', value):
        raise ValueError(f'{label}含无效字符或超过 {limit} 字。')
    if required and not value.strip():
        raise ValueError(f'请填写{label}。')


def _valid_link(value, kind):
    if _valid_id(value):
        return True
    prefix, _ = LINKS[kind]
    return isinstance(value, str) and re.fullmatch(rf'{prefix}:{REMOTE_ID}:{REMOTE_ID}', value) is not None


def _valid_links(ids, kind, limit=None):
    return (isinstance(ids, list) and (limit is None or len(ids) <= limit)
            and all(_valid_link(i, kind) for i in ids) and len({i.lower() for i in ids}) == len(ids))


def _check_fields(row, project):
    if not _valid_links(row['threadIds'], 'threads', 100):
        raise ValueError('会话列表无效，最多可关联 100 个不同的会话。')
    if project:
        _text(row['name'], '项目名称', 80, required=True)
        if not _valid_links(row.get('codexProjectIds', []), 'projects'):
            raise ValueError('请选择有效且不重复的 Codex 项目。')
        return
    _text(row['title'], '任务标题', 160, required=True)
    _text(row['notes'], '备注', 4000)
    if row['status'] not in ('todo', 'doing', 'waiting', 'done'):
        raise ValueError('请选择有效的任务状态。')
    if ((row['projectId'] != '' and not _valid_id(row['projectId']))
            or (row['codexProjectId'] != '' and not _valid_link(row['codexProjectId'], 'projects'))):
        raise ValueError('请选择有效的项目。')
    due = row['due']
    try:
        if due != '' and (not isinstance(due, str) or date.fromisoformat(due).isoformat() != due):
            raise ValueError
    except ValueError:
        raise ValueError('请填写有效的截止日期，格式为 YYYY-MM-DD。') from None


def _check_request(body):
    if (not isinstance(body, dict) or type(body.get('revision')) is not int or body['revision'] < 0
            or body.get('op') not in ('task', 'project', 'deleteProject', 'deleteTask')):
        raise ValueError('请求无效，请刷新后重试。')
    op = body['op']
    keys = {'revision', 'op'}
    if 'id' in body or op.startswith('delete'):
        keys.add('id')
        if not _valid_id(body.get('id')):
            raise ValueError('项目或任务标识无效。')
    if op == 'task':
        keys.update(TASK, {'entry'})
        if 'newProjectName' in body and body.get('projectId') == '':
            keys.add('newProjectName')
            _text(body['newProjectName'], '项目名称', 80, required=True)
            if body.get('linkNewProject') is True and body.get('codexProjectId'):
                keys.add('linkNewProject')
    elif op == 'project':
        keys.update(PROJECT)
        if 'codexProjectIds' in body:
            keys.add('codexProjectIds')
    if body.keys() != keys:
        raise ValueError('请求字段无效，请刷新后重试。')
    if op in ('task', 'project'):
        _check_fields(body, op == 'project')
    if op == 'task':
        _text(body['entry'], '进展', 2000)


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError
    return obj


def _check_stored(data):
    if (not isinstance(data, dict) or data.keys() != {'revision', 'projects', 'tasks'}
            or type(data['revision']) is not int or data['revision'] < 0
            or not isinstance(data['projects'], list) or not isinstance(data['tasks'], list)):
        raise ValueError
    projects, names, tasks = set(), set(), set()
    for row in data['projects']:
        if (not isinstance(row, dict) or row.keys() - {'codexProjectIds'} != PROJECT | {'id'}
                or not _valid_id(row['id']) or row['id'] in projects):
            raise ValueError
        _check_fields(row, True)
        name = row['name'].strip().casefold()
        if name in names:
            raise ValueError
        projects.add(row['id'])
        names.add(name)
    for row in data['tasks']:
        if (not isinstance(row, dict) or row.keys() != TASK | {'id', 'createdAt', 'updatedAt', 'log'}
                or not _valid_id(row['id']) or row['id'] in tasks or row['id'] in projects):
            raise ValueError
        _check_fields(row, False)
        if row['projectId'] and row['projectId'] not in projects:
            raise ValueError
        tasks.add(row['id'])
        start, end = row['createdAt'], row['updatedAt']
        if (type(start) is not int or type(end) is not int or not 0 < start <= end
                or not isinstance(row['log'], list)):
            raise ValueError
        for item in row['log']:
            if (not isinstance(item, dict) or item.keys() != {'at', 'text'}
                    or type(item['at']) is not int or not start <= item['at'] <= end):
                raise ValueError
            _text(item['text'], '进展', 2000, required=True)
            start = item['at']


def _folder(create=False):
    home = _home()
    folder = home / 'parallel-board'
    if create:
        home.mkdir(mode=0o700, exist_ok=True)
    _safe(home, directory=True, private=False)
    if create:
        folder.mkdir(mode=0o700, exist_ok=True)
    _safe(folder, directory=True)
    return folder


def read_work():
    try:
        path = _folder() / 'work.json'
        _safe(path)
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return dict(revision=0, projects=[], tasks=[])
    with os.fdopen(fd, 'rb') as source:
        size = os.fstat(fd).st_size
        if size > MAX_BYTES:
            raise OSError
        raw = source.read(size + 1)
    if len(raw) != size:
        raise OSError
    try:
        data = json.loads(raw.decode('utf-8'), object_pairs_hook=_unique)
        _check_stored(data)
    except (ValueError, RecursionError):
        # A damaged store is never a validation error from the current request.
        raise OSError from None
    return data


def _project_name(projects, name, current=None):
    name = name.strip()
    if any(p is not current and p['name'].strip().casefold() == name.casefold() for p in projects):
        raise ValueError('已有同名项目，请换一个名称。')
    return name


def _remote_keys(board, kind):
    remote = board.get('remote', {})
    # After a read failure the board shows the previous catalog for reference.
    if remote.get('warning'):
        return
    for device in remote.get('devices', []):
        for item in device.get(kind, []):
            if kind == 'threads' or item.get('source') in ('project', 'directory'):
                yield device['id'], item['id']


def _check_new_links(added, board, kind):
    if not added:
        return
    local = {value for value in added if ':' not in value}
    remote = {tuple(value.split(':')[1:]) for value in added - local}
    if ((local and local.difference(item['id'] for item in board[kind]))
            or (remote and remote.difference(_remote_keys(board, kind)))):
        _, label = LINKS[kind]
        raise ValueError(f'{label}已不可用，请刷新后重新选择。')


def _apply(data, body, board):
    op = body['op']
    rows = data['projects' if op in ('project', 'deleteProject') else 'tasks']
    now = time.time_ns() // 1_000_000
    if 'id' in body:
        row = next((item for item in rows if item['id'] == body['id']), None)
        if row is None:
            raise ValueError('找不到该项目或任务，请刷新后重试。')
    else:
        row = dict(id=str(uuid4()))
        rows.append(row)
    if op.startswith('delete'):
        rows.remove(row)
        if op == 'deleteProject':
            for task in data['tasks']:
                if task['projectId'] == row['id']:
                    task.update(projectId='', updatedAt=max(now, task['updatedAt']))
        return row['id']

    # A missing source can survive edits to the record that already links to it.
    added = set(body['threadIds']).difference(row.get('threadIds', []))
    _check_new_links(added, board, 'threads')
    if op == 'project':
        if 'codexProjectIds' in body:
            sources = body['codexProjectIds']
            added = set(sources).difference(row.get('codexProjectIds', []))
            _check_new_links(added, board, 'projects')
            if sources:
                row['codexProjectIds'] = sources
            else:
                row.pop('codexProjectIds', None)
        row.update(name=_project_name(rows, body['name'], row), threadIds=body['threadIds'])
    else:
        pid, source = body['projectId'], body['codexProjectId']
        if pid and not any(p['id'] == pid for p in data['projects']):
            raise ValueError('找不到所选个人项目，请重新选择。')
        if source and (source != row.get('codexProjectId') or body.get('linkNewProject')):
            _check_new_links({source}, board, 'projects')
        if 'newProjectName' in body:
            name = _project_name(data['projects'], body['newProjectName'])
            pid = str(uuid4())
            project = dict(id=pid, name=name, threadIds=[])
            if body.get('linkNewProject'):
                project['codexProjectIds'] = [source]
            data['projects'].append(project)
        now = max(now, row.get('updatedAt', 0))
        row.update(title=body['title'].strip(), projectId=pid, codexProjectId=source,
                   threadIds=body['threadIds'], status=body['status'], due=body['due'],
                   notes=body['notes'], updatedAt=now)
        row.setdefault('createdAt', now)
        log = row.setdefault('log', [])
        entry = body['entry'].strip()
        if entry:
            log.append(dict(at=now, text=entry))
    return row['id']


def update_work(body, board):
    _check_request(body)
    folder = _folder(create=True)
    path = folder / 'work.lock'
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    with os.fdopen(fd, 'r+b', buffering=0) as lock:
        _safe(path)
        fcntl.flock(lock, fcntl.LOCK_EX)
        data = read_work()
        if data['revision'] != body['revision']:
            raise Conflict('任务或项目已在其他窗口更改，请刷新后重试。')
        changed = _apply(data, body, board)
        data['revision'] += 1
        raw = json.dumps(data, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
        if len(raw) > MAX_BYTES:
            raise OSError
        fd, tmp = tempfile.mkstemp(dir=folder)
        try:
            with os.fdopen(fd, 'wb') as handle:
                handle.write(raw)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, folder / 'work.json')
        finally:
            Path(tmp).unlink(missing_ok=True)
    return dict(work=data, id=changed)
