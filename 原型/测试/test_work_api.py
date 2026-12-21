"""Exercise local work through authenticated loopback HTTP requests."""
from contextlib import closing, contextmanager
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
from threading import Thread
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / '本机联动'))
from server import BoardServer


EMPTY = {'revision': 0, 'projects': [], 'tasks': []}
CODEX_PROJECT = '7850c689-b472-4cde-b114-4f9579c75c14'
THREAD = '76a82a25-e005-4766-8805-2543013b20fd'


def codex_catalog():
    return {'projects': [{'id': CODEX_PROJECT, 'name': '原有项目'}],
            'threads': [{'id': THREAD, 'projectId': CODEX_PROJECT,
                         'title': '原有会话', 'updatedAt': 0}], 'warnings': []}


@contextmanager
def bridge():
    with BoardServer() as app:
        thread = Thread(target=app.serve_forever, daemon=True)
        thread.start()
        try:
            yield app
        finally:
            app.shutdown()
            thread.join()


def request(app, method, path, payload=None, **headers):
    headers = {'X-Board-Key': app.token, 'Origin': app.origin,
               'Content-Type': 'application/json', **headers}
    if isinstance(payload, dict):
        payload = json.dumps(payload, ensure_ascii=False).encode()
    conn = HTTPConnection('127.0.0.1', app.server_port, timeout=3)
    try:
        conn.request(method, path, payload, headers)
        response = conn.getresponse()
        raw = response.read()
        return response.status, response.getheader('ETag'), json.loads(raw) if raw else None
    finally:
        conn.close()


class WorkAPI(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.home = Path(home.name)
        env = patch.dict(os.environ, CODEX_HOME=str(self.home))
        env.start()
        self.addCleanup(env.stop)

    def board(self, app, **headers):
        return request(app, 'GET', '/api/board', **headers)

    def mutate(self, app, revision, op, **fields):
        status, _, payload = request(app, 'POST', '/api/work', dict(revision=revision, op=op, **fields))
        self.assertEqual(status, 200, payload)
        self.assertEqual(payload['work']['revision'], revision + 1)
        return payload

    def remote_catalog(self):
        catalog = self.home / 'sqlite' / 'codex.db'
        catalog.parent.mkdir()
        with closing(sqlite3.connect(catalog)) as db, db:
            db.executescript('''
                CREATE TABLE local_thread_catalog_hosts(host_id PRIMARY KEY, host_kind);
                CREATE TABLE local_thread_catalog(host_id, thread_id, display_title, cwd, source_updated_at,
                    missing_candidate, project_id, source_kind, thread_source, PRIMARY KEY(host_id, thread_id));
                CREATE TABLE local_thread_catalog_scan_entries(host_id, thread_id, removed);
                INSERT INTO local_thread_catalog_hosts VALUES
                    ('remote-control:a', 'remote-control'), ('remote-control:b', 'remote-control');
            ''')
            db.executemany('''INSERT INTO local_thread_catalog VALUES
                (?, ?, '同名会话', ?, 1, 0, ?, 'vscode', NULL)''', [
                ('remote-control:a', THREAD, '/Projects/同名项目', None),
                ('remote-control:b', THREAD, '/Projects/同名项目', None),
                ('remote-control:a', 'b3360303-799a-4175-907d-41fccf206da4', '/Projects/显式项目', CODEX_PROJECT),
                ('remote-control:a', '89113ffc-e586-46a2-a609-bc3b9bc09b1e', None, None),
            ])
        return catalog

    @patch('server.snapshot', side_effect=codex_catalog)
    def test_remote_links_round_trip_and_survive_catalog_failure(self, _snapshot):
        catalog = self.remote_catalog()
        with bridge() as app:
            remote = self.board(app)[2]['remote']
            self.assertFalse(remote['warning'])
            first, second = remote['devices']
            first_dir = next(p for p in first['projects'] if p['source'] == 'directory')
            second_dir, = second['projects']
            self.assertEqual(first_dir['name'], second_dir['name'])
            self.assertNotEqual(first_dir['id'], second_dir['id'])
            remote_project = next(p for p in first['projects'] if p['source'] == 'project')
            first_thread = next(t for t in first['threads'] if t['projectId'] == first_dir['id'])
            second_thread, = second['threads']
            self.assertNotEqual(first_thread['id'], second_thread['id'])
            first_ref = f"rp:{first['id']}:{first_dir['id']}"
            second_ref = f"rp:{second['id']}:{second_dir['id']}"
            sources = [CODEX_PROJECT, first_ref, second_ref, f"rp:{first['id']}:{remote_project['id']}"]
            sessions = [THREAD, f"rt:{first['id']}:{first_thread['id']}", f"rt:{second['id']}:{second_thread['id']}"]

            project = dict(name='交付', codexProjectIds=sources, threadIds=sessions)
            created = self.mutate(app, 0, 'project', **project)
            self.assertEqual(created['work']['projects'], [dict(project, id=created['id'])])
            task = dict(title='确认交付', projectId='', codexProjectId=second_ref, threadIds=sessions,
                        status='todo', due='', notes='注记', entry='已提交')
            followup = self.mutate(app, 1, 'task', **task, newProjectName='跟进', linkNewProject=True)
            saved_task, = followup['work']['tasks']
            inline = dict(id=saved_task['projectId'], name='跟进', codexProjectIds=[second_ref], threadIds=[])
            self.assertIn(inline, followup['work']['projects'])
            self.assertEqual(saved_task['threadIds'], sessions)
            self.assertEqual(saved_task['codexProjectId'], second_ref)
            self.assertEqual([entry['text'] for entry in saved_task['log']], ['已提交'])
            self.assertEqual(self.board(app)[2]['work'], followup['work'])

        with bridge() as restarted:
            self.assertEqual(self.board(restarted)[2]['work'], followup['work'])
            catalog.write_bytes(b'unreadable')
            stale = self.board(restarted)[2]['remote']
            self.assertTrue(stale['warning'])
            self.assertEqual([d['id'] for d in stale['devices']], [first['id'], second['id']])
            renamed = dict(project, id=created['id'], name='新名称')
            result = self.mutate(restarted, 2, 'project', **renamed)
            self.assertEqual(result['work']['projects'], [renamed, inline])
            task.update(id=followup['id'], projectId=inline['id'], status='doing', entry='')
            changed = self.mutate(restarted, 3, 'task', **task)
            self.assertEqual(changed['work']['tasks'], [dict(saved_task, status='doing',
                                                            updatedAt=changed['work']['tasks'][0]['updatedAt'])])
            for fields in (dict(op='project', name='不能复制', codexProjectIds=[first_ref], threadIds=[]),
                           dict(task, op='task', id=followup['id'], projectId='',
                                newProjectName='不能内联复制', linkNewProject=True),
                           dict(task, op='task', threadIds=sessions, id=followup['id'], codexProjectId=first_ref),
                           dict(op='project', name='不能复制会话', threadIds=sessions)):
                with self.subTest(fields=fields):
                    self.assertEqual(request(restarted, 'POST', '/api/work', dict(fields, revision=4))[0], 400)
            self.assertEqual(self.board(restarted)[2]['work'], changed['work'])

            catalog.unlink()
            self.assertEqual(self.board(restarted)[2]['remote']['devices'], [])
            detached = dict(renamed, codexProjectIds=[CODEX_PROJECT], threadIds=[THREAD])
            self.mutate(restarted, 4, 'project', **detached)
            changed = self.mutate(restarted, 5, 'deleteProject', id=inline['id'])
            self.assertEqual(changed['work']['projects'], [detached])
            self.assertEqual(changed['work']['tasks'][0]['projectId'], '')
            self.assertEqual(changed['work']['tasks'][0]['codexProjectId'], second_ref)
            changed = self.mutate(restarted, 6, 'task', **dict(task, projectId='', codexProjectId='', threadIds=[]))
            self.assertEqual(changed['work']['tasks'][0]['threadIds'], [])
            self.assertEqual(changed['work']['tasks'][0]['codexProjectId'], '')
            self.assertEqual(self.board(restarted)[2]['work'], changed['work'])

    @patch('server.snapshot', side_effect=codex_catalog)
    def test_remote_links_reject_mixed_types_and_cross_device_ids(self, _snapshot):
        self.remote_catalog()
        with bridge() as app:
            first, second = self.board(app)[2]['remote']['devices']
            directory = next(p for p in first['projects'] if p['source'] == 'directory')['id']
            unassigned = next(p for p in first['projects'] if p['source'] == 'unassigned')['id']
            thread = next(t for t in first['threads'] if t['projectId'] == directory)['id']
            device = first['id']
            project_ref = f'rp:{device}:{directory}'
            thread_ref = f'rt:{device}:{thread}'
            project = dict(op='project', name='交付', codexProjectIds=[], threadIds=[])
            task = dict(op='task', title='跟进', projectId='', codexProjectId='', threadIds=[],
                        status='todo', due='', notes='', entry='')
            for fields in (
                dict(project, codexProjectIds=[thread_ref]), dict(project, threadIds=[project_ref]),
                dict(task, codexProjectId=thread_ref), dict(task, threadIds=[project_ref]),
                dict(project, id=project_ref), dict(task, projectId=project_ref),
                dict(task, codexProjectId=f'rp:{device}:{unassigned}'),
                dict(project, codexProjectIds=[f'rp:{device}:{unassigned}']),
                dict(project, codexProjectIds=[f"rp:{second['id']}:{directory}"]),
                dict(task, threadIds=[f"rt:{second['id']}:{thread}"]),
                dict(project, codexProjectIds=[f'rp:{device}:{CODEX_PROJECT}']),
                dict(task, threadIds=[f'rt:{device}:{THREAD}']),
                dict(project, codexProjectIds=[project_ref, project_ref]),
                dict(task, threadIds=[thread_ref, thread_ref]),
                dict(project, codexProjectIds=[directory]), dict(task, threadIds=[thread]),
                dict(task, threadIds=[thread_ref+'\n']), dict(task, threadIds=[thread_ref.upper()]),
                dict(task, threadIds=[f'rt:{device}:{"0" * 20}']),
            ):
                with self.subTest(fields=fields):
                    self.assertEqual(request(app, 'POST', '/api/work', dict(fields, revision=0))[0], 400)
            self.assertEqual(self.board(app)[2]['work'], EMPTY)

    def test_work_without_codex_survives_restart_and_invalidates_other_bridge(self):
        with bridge() as app, bridge() as other:
            status, etag, initial = self.board(app)
            self.assertEqual(status, 200)
            self.assertEqual(initial['work'], EMPTY)
            self.assertEqual(initial['threads'], [])
            self.assertEqual(self.board(other, **{'If-None-Match': etag})[0], 304)

            created = self.mutate(app, 0, 'project', name='自建项目', threadIds=[])
            status, changed, board = self.board(other, **{'If-None-Match': etag})
            self.assertEqual(status, 200)
            self.assertNotEqual(changed, etag)
            self.assertEqual(board['work'], created['work'])
            self.assertEqual(self.board(app, **{'If-None-Match': etag})[2]['work'], created['work'])
            stale = {'revision': 0, 'op': 'project', 'name': '冲突', 'threadIds': []}
            self.assertEqual(request(other, 'POST', '/api/work', stale)[0], 409)

            notes = '待补充' * 400
            updated = self.mutate(other, 1, 'task', title='准备预览', projectId=created['id'],
                                  codexProjectId='', threadIds=[], status='todo',
                                  due='', notes=notes, entry='')
            self.assertEqual(updated['work']['projects'], created['work']['projects'])
            self.assertEqual(updated['work']['tasks'][0]['notes'], notes)

        with bridge() as restarted:
            self.assertEqual(self.board(restarted)[2]['work'], updated['work'])

    @patch('server.snapshot', side_effect=codex_catalog)
    def test_links_work_projects_and_followups_to_codex(self, _snapshot):
        with bridge() as app:
            created = self.mutate(app, 0, 'project', name='交付', threadIds=[THREAD])
            self.assertEqual(created['work']['projects'][0]['threadIds'], [THREAD])
            followup = self.mutate(app, 1, 'task', title='确认交付', projectId='',
                                   codexProjectId=CODEX_PROJECT, threadIds=[THREAD],
                                   status='doing', due='2026-12-22', notes='', entry='已提交')
            board = self.board(app)[2]
            self.assertEqual(board['work'], followup['work'])
            self.assertEqual(board['projects'], codex_catalog()['projects'])
            task = board['work']['tasks'][0]
            self.assertEqual((task['codexProjectId'], task['threadIds']), (CODEX_PROJECT, [THREAD]))
            self.assertEqual([entry['text'] for entry in task['log']], ['已提交'])

    def test_project_only_links_follow_current_catalog_and_reject_stale_writes(self):
        settings = self.home / '.codex-global-state.sqlite'
        projects = {CODEX_PROJECT: {'name': '无会话项目'}}
        with closing(sqlite3.connect(settings)) as db, db:
            db.execute('CREATE TABLE settings(scope, key PRIMARY KEY, value)')
            db.execute("INSERT INTO settings VALUES('global', 'local-projects', ?)", (json.dumps(projects),))
        fields = dict(name='交付', threadIds=[], codexProjectIds=[CODEX_PROJECT])
        with bridge() as app:
            created = self.mutate(app, 0, 'project', **fields)
            pid = created['id']
            self.assertEqual(created['work']['projects'], [dict(id=pid, **fields)])
            stale = dict(op='project', revision=0, id=pid, name='旧窗口', threadIds=[], codexProjectIds=[])
            self.assertEqual(request(app, 'POST', '/api/work', stale)[0], 409)
            settings.unlink()
            bad = dict(op='project', revision=1, **dict(fields, name='另一个项目'))
            self.assertEqual(request(app, 'POST', '/api/work', bad)[0], 400)
            self.assertEqual(self.board(app)[2]['work'], created['work'])
            self.mutate(app, 1, 'project', id=pid, **fields)
            self.mutate(app, 2, 'project', id=pid, name='交付', threadIds=[], codexProjectIds=[])
            self.assertEqual(self.board(app)[2]['work']['projects'], [dict(id=pid, name='交付', threadIds=[])])

    def test_authentication_validation_and_endpoint_limits(self):
        new_project = {'revision': 0, 'op': 'project', 'name': '交付', 'threadIds': []}
        with bridge() as app:
            for headers in ({'X-Board-Key': 'invalid'}, {'Origin': 'http://127.0.0.1:1'},
                            {'Host': 'localhost'}):
                with self.subTest(headers=headers):
                    self.assertEqual(request(app, 'POST', '/api/work', new_project, **headers)[0], 403)
            self.assertEqual(request(app, 'POST', '/api/work', dict(new_project, name=''))[0], 400)
            self.assertEqual(request(app, 'POST', '/api/work', **{'Content-Length': '65537'})[0], 413)
            self.assertEqual(request(app, 'POST', '/api/preferences', {'x': 'x' * 1024})[0], 413)
            self.assertEqual(self.board(app)[2]['work'], EMPTY)
            padded = json.dumps(new_project).encode().ljust(64 * 1024, b' ')
            self.assertEqual(request(app, 'POST', '/api/work', padded)[0], 200)

    @patch('server.snapshot', side_effect=codex_catalog)
    def test_corrupt_work_does_not_hide_codex(self, _snapshot):
        with bridge() as app:
            self.mutate(app, 0, 'project', name='交付', threadIds=[])
            _, etag, before = self.board(app)
            (self.home / 'parallel-board' / 'work.json').write_text('{', encoding='utf-8')
            status, changed, board = self.board(app, **{'If-None-Match': etag})
            self.assertEqual(status, 200)
            self.assertNotEqual(changed, etag)
            self.assertIsNone(board['work'])
            self.assertIsInstance(board['workError'], str)
            self.assertTrue(board['workError'])
            for field in ('projects', 'threads', 'automatic'):
                self.assertEqual(board[field], before[field])


if __name__ == '__main__':
    unittest.main()
