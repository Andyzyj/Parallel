"""Exercise numbering over authenticated loopback using isolated Codex data."""
from contextlib import closing, contextmanager
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import MagicMock, patch
from uuid import uuid4

from test_catalog import sql
from test_work_api import bridge, request


class NumberAPI(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        env = patch.dict(os.environ, CODEX_HOME=str(self.home))
        env.start()
        self.addCleanup(env.stop)

        self.project, self.other, self.empty = (str(uuid4()) for _ in range(3))
        settings = self.home / '.codex-global-state.sqlite'
        sql(settings, 'CREATE TABLE settings(scope,key PRIMARY KEY,value)')
        projects = {self.project: {'name': '主项目'}, self.other: {'name': '其他项目'},
                    self.empty: {'name': '空项目'}}
        sql(settings, "INSERT INTO settings VALUES('global','local-projects',?)", json.dumps(projects))
        self.catalog = self.home / 'sqlite' / 'codex.db'
        self.catalog.parent.mkdir()
        sql(self.catalog, 'CREATE TABLE local_thread_catalog(thread_id,host_id,missing_candidate)')
        sql(self.catalog, 'CREATE TABLE local_thread_catalog_scan_entries(thread_id,host_id,removed)')
        self.state = self.home / 'state_5.sqlite'
        # Model Codex's live WAL while the fixture writes concurrently with the watcher.
        for db in (self.state, self.catalog):
            writer = sqlite3.connect(db)
            self.addCleanup(writer.close)
            writer.execute('PRAGMA journal_mode=WAL')
        sql(self.state, '''CREATE TABLE threads(id PRIMARY KEY,name,project_id,source,thread_source,
            agent_role,archived,archived_at,attached_thread_parent_id,created_at_ms INTEGER)''')
        sql(self.state, 'CREATE TABLE thread_spawn_edges(child_thread_id)')

        self.remote = MagicMock()
        self.remote.__enter__.return_value = self.remote
        self.remote.name.side_effect = lambda thread: self.title(thread.id)
        self.remote.rename.side_effect = lambda thread, title: self.set_title(thread.id, title)
        for fake in (patch('number_service.AppServer', side_effect=self.fake_appserver),
                     patch('number_service.desktop_cli', return_value=self.home / 'fake-codex', create=True),
                     patch('appserver.desktop_cli', side_effect=AssertionError('real Codex lookup in test'))):
            fake.start()
            self.addCleanup(fake.stop)

    def fake_appserver(self, home, stopped=None):
        self.assertEqual(Path(home).resolve(), self.home)
        return self.remote

    @contextmanager
    def open_board(self):
        app = None
        try:
            with bridge() as app:
                yield app
        finally:
            watcher = app.numbers.watcher if app is not None else None
            if watcher is not None:
                watcher.join(timeout=3)
                self.assertFalse(watcher.is_alive())

    def add_thread(self, project, title, created):
        tid = str(uuid4())
        sql(self.state, "INSERT INTO threads VALUES(?,?,?,'vscode',NULL,NULL,0,NULL,NULL,?)",
            tid, title, project, created)
        sql(self.catalog, "INSERT INTO local_thread_catalog VALUES(?,'local',0)", tid)
        return tid

    def set_title(self, tid, title):
        sql(self.state, 'UPDATE threads SET name=? WHERE id=?', title, tid)

    def title(self, tid):
        with closing(sqlite3.connect(self.state)) as db:
            return db.execute('SELECT name FROM threads WHERE id=?', (tid,)).fetchone()[0]

    def post(self, app, project, op, expected=200, **fields):
        status, _, payload = request(app, 'POST', '/api/numbering', dict(projectId=project, op=op, **fields))
        self.assertEqual(status, expected, payload)
        return payload

    def test_numbering_requires_auth_and_rejects_caller_supplied_titles(self):
        tid = self.add_thread(self.project, '原始标题', 1_700_000_000_123)
        with self.open_board() as app:
            body = {'projectId': self.project, 'op': 'backfill'}
            for headers in ({'X-Board-Key': 'invalid'}, {'Origin': 'http://127.0.0.1:1'},
                            {'Host': 'localhost'}):
                with self.subTest(headers=headers):
                    self.assertEqual(request(app, 'POST', '/api/numbering', body, **headers)[0], 403)
            self.post(app, self.project, 'backfill', 400, changes=[{'id': tid, 'after': '外部指定标题'}])
            self.post(app, self.project, 'rename', 400)
            self.post(app, str(uuid4()), 'enable', 400)
            self.assertEqual(request(app, 'GET', '/api/board')[2]['numbering'], {'active': [], 'failed': []})
        self.assertEqual(self.title(tid), '原始标题')
        self.remote.rename.assert_not_called()

    def test_backfill_is_project_scoped_and_confirmation_can_only_be_used_once(self):
        created = 1_700_000_000_123
        tid = self.add_thread(self.project, '准备展览', created)
        foreign = self.add_thread(self.other, '其他标题', created - 10)
        with self.open_board() as app:
            empty = self.post(app, self.empty, 'backfill')
            self.assertEqual((empty['changes'], empty['skipped'], empty['enabled']), ([], 0, False))
            self.assertFalse(empty.get('token'))
            preview = self.post(app, self.project, 'backfill')
            self.assertEqual(preview['changes'], [dict(id=tid, before='准备展览', after='01 准备展览',
                                                     createdAt=created)])
            self.assertEqual((preview['skipped'], preview['enabled']), (0, False))
            self.assertTrue(preview['token'])
            self.assertEqual(self.title(tid), '准备展览')
            self.remote.rename.assert_not_called()

            self.post(app, self.other, 'backfill', 409, token=preview['token'])
            preview = self.post(app, self.project, 'backfill')
            result = self.post(app, self.project, 'backfill', token=preview['token'])
            self.assertEqual(result, {'enabled': False, 'applied': 1, 'failed': 0})
            self.post(app, self.project, 'backfill', 409, token=preview['token'])
            board = request(app, 'GET', '/api/board')[2]
            self.assertEqual(board['numbering'], {'active': [], 'failed': []})
            self.assertEqual({item['id']: item['title'] for item in board['threads']},
                             {tid: '01 准备展览', foreign: '其他标题'})
        self.remote.rename.assert_called_once()

    def test_expired_or_outdated_preview_does_not_overwrite_a_title(self):
        tid = self.add_thread(self.project, '旧标题', 1_700_000_000_123)
        with self.open_board() as app:
            expired = self.post(app, self.project, 'backfill')['token']
            with patch('number_service.PREVIEW_TTL', 0):
                self.post(app, self.project, 'backfill', 409, token=expired)
            preview = self.post(app, self.project, 'backfill')
            self.set_title(tid, '用户最新标题')
            self.post(app, self.project, 'backfill', 409, token=preview['token'])
            refreshed = self.post(app, self.project, 'backfill')
            self.assertEqual(refreshed['changes'][0]['before'], '用户最新标题')
        self.assertEqual(self.title(tid), '用户最新标题')
        self.remote.rename.assert_not_called()

    def test_restore_preserves_manual_titles_and_disables_only_its_project(self):
        created = 1_700_000_000_123
        original = self.add_thread(self.project, '准备展览', created)
        edited = self.add_thread(self.project, '准备物料', created + 1)
        prefixed = self.add_thread(self.project, '07 原有编号', created + 2)
        with self.open_board() as app:
            self.assertTrue(self.post(app, self.project, 'enable')['enabled'])
            self.assertTrue(self.post(app, self.other, 'enable')['enabled'])
            backfill = self.post(app, self.project, 'backfill')
            result = self.post(app, self.project, 'backfill', token=backfill['token'])
            self.assertEqual(result, {'enabled': True, 'applied': 2, 'failed': 0})

            self.set_title(edited, '02 手动修改物料')
            restore = self.post(app, self.project, 'restore')
            self.assertEqual(restore['changes'], [dict(id=original, before='01 准备展览', after='准备展览',
                                                     createdAt=created)])
            self.assertTrue(restore['enabled'])
            self.assertEqual(self.title(original), '01 准备展览')
            self.assertEqual(set(request(app, 'GET', '/api/board')[2]['numbering']['active']),
                             {self.project, self.other})

            result = self.post(app, self.project, 'restore', token=restore['token'])
            self.assertEqual(result, {'enabled': False, 'applied': 1, 'failed': 0})
            self.assertEqual(request(app, 'GET', '/api/board')[2]['numbering']['active'], [self.other])
            self.assertEqual(self.post(app, self.project, 'restore')['changes'], [])
        self.assertEqual([self.title(tid) for tid in (original, edited, prefixed)],
                         ['准备展览', '02 手动修改物料', '07 原有编号'])

    @patch('number_service.POLL_SECONDS', 0.1)
    @patch('numbering.SETTLE_MS', 50)
    def test_automatic_numbers_new_threads_after_restart_until_disabled(self):
        old = self.add_thread(self.project, '开启前的会话', 1_700_000_000_123)
        with self.open_board() as app:
            _, etag, _ = request(app, 'GET', '/api/board')
            self.assertTrue(self.post(app, self.project, 'enable')['enabled'])
            status, changed, board = request(app, 'GET', '/api/board', **{'If-None-Match': etag})
            self.assertEqual(status, 200, board)
            self.assertNotEqual(changed, etag)
            self.assertEqual(board['numbering'], {'active': [self.project], 'failed': []})

        with self.open_board() as restarted:
            self.assertEqual(request(restarted, 'GET', '/api/board')[2]['numbering']['active'], [self.project])
            created = time.time_ns() // 1_000_000 + 1
            new = self.add_thread(self.project, '开启后的会话', created)
            foreign = self.add_thread(self.other, '未开启项目的会话', created)
            deadline = time.monotonic() + 10
            while self.title(new) == '开启后的会话' and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertEqual(self.title(new), '01 开启后的会话')
            self.assertEqual(self.title(old), '开启前的会话')
            self.assertEqual(self.title(foreign), '未开启项目的会话')
            self.assertFalse(self.post(restarted, self.project, 'disable')['enabled'])

        with self.open_board() as restarted:
            self.assertEqual(request(restarted, 'GET', '/api/board')[2]['numbering'], {'active': [], 'failed': []})


if __name__ == '__main__':
    unittest.main()
