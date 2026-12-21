"""Exercise desktop and app-server membership using synthetic local databases."""
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / '本机联动'))
from codex_meta import scan_number_threads, snapshot


def sql(file, statement, *params):
    with closing(sqlite3.connect(file)) as db, db:
        db.execute(statement, params)


class Catalog(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name).resolve()
        env = patch.dict(os.environ, CODEX_HOME=str(home))
        env.start()
        self.addCleanup(env.stop)
        self.settings = home / '.codex-global-state.sqlite'
        self.catalog = home / 'sqlite/codex.db'
        self.catalog.parent.mkdir()
        self.state = home / 'state_5.sqlite'
        self.a, self.b, self.server, self.t = (str(uuid4()) for _ in range(4))
        self.projects = {
            self.a: {'name': '同名', 'rootPaths': ['/展览/原图', '/展览/输出']},
            self.b: {'name': '同名', 'rootPaths': ['/展览']},
        }
        sql(self.settings, 'CREATE TABLE settings(scope,key PRIMARY KEY,value)')
        self.setting('local-projects', self.projects)
        sql(self.catalog, 'CREATE TABLE local_thread_catalog(thread_id,host_id,missing_candidate)')
        sql(self.catalog, 'CREATE TABLE local_thread_catalog_scan_entries(thread_id,host_id,removed)')
        sql(self.state, 'CREATE TABLE projects(id PRIMARY KEY,name)')
        sql(self.state, 'CREATE TABLE project_roots(project_id,position,path)')
        sql(self.state, 'INSERT INTO projects VALUES(?,?)', self.server, '旧名称')
        for i, root in enumerate(reversed(self.projects[self.a]['rootPaths'])):
            sql(self.state, 'INSERT INTO project_roots VALUES(?,?,?)', self.server, i, root)
        sql(self.state, '''CREATE TABLE threads(id PRIMARY KEY,name,project_id,source,thread_source,
            agent_role,archived,archived_at,attached_thread_parent_id,has_user_event)''')
        sql(self.state, 'CREATE TABLE thread_spawn_edges(child_thread_id)')
        sql(self.state, "INSERT INTO threads VALUES (?,?,?,'vscode',NULL,NULL,0,NULL,NULL,0)",
            self.t, '展览导出', self.server)

    def setting(self, key, value):
        sql(self.settings, "INSERT OR REPLACE INTO settings VALUES('global',?,?)", key, json.dumps(value))

    def register(self):
        sql(self.catalog, "INSERT INTO local_thread_catalog VALUES (?,'local',0)", self.t)

    def test_numbering_uses_exact_title_time_and_current_desktop_project(self):
        home = self.state.parent
        sql(self.state, 'ALTER TABLE threads ADD COLUMN created_at INTEGER DEFAULT 1234')
        sql(self.state, 'ALTER TABLE threads ADD COLUMN created_at_ms INTEGER DEFAULT 1234567')
        self.assertFalse(scan_number_threads(home, self.a))
        self.register()
        thread, = scan_number_threads(home, self.a)
        self.assertEqual((thread.id, thread.project_id, thread.created_ms, thread.name),
                         (self.t, self.a, 1234567, '展览导出'))
        self.assertFalse(scan_number_threads(home, self.a, since_ms=1234568))
        self.assertFalse(scan_number_threads(home, self.a, ids={self.b}))
        self.assertFalse(scan_number_threads(home, self.a, prefixes=True))
        sql(self.state, "UPDATE threads SET created_at_ms=NULL, name='  待稳定  ', project_id=?", self.b)
        self.assertFalse(scan_number_threads(home, self.a))
        thread, = scan_number_threads(home, self.b)
        self.assertEqual((thread.created_ms, thread.name), (1234000, '  待稳定  '))
        self.setting('thread-project-assignments', {self.t: {'projectKind': 'local', 'projectId': self.a}})
        self.assertFalse(scan_number_threads(home, self.b))
        sql(self.state, "UPDATE threads SET name='01 展览导出'")
        self.assertEqual(scan_number_threads(home, self.a, prefixes=True)[0].name, '01 展览导出')
        sql(self.state, "UPDATE threads SET name=NULL")
        self.assertIsNone(scan_number_threads(home, self.a)[0].name)
        self.assertEqual(snapshot()['threads'][0]['title'], '未命名会话')

    def test_numbering_excludes_ambiguous_catalog_and_remote_threads(self):
        home = self.state.parent
        sql(self.state, 'ALTER TABLE threads ADD COLUMN created_at INTEGER DEFAULT 1234')
        self.register()
        for column, value in [('archived', 1), ('agent_role', 'worker'),
                              ('thread_source', 'cloud_threads.create'), ('created_at', 0)]:
            sql(self.state, f'UPDATE threads SET {column}=?', value)
            self.assertFalse(scan_number_threads(home, self.a))
            sql(self.state, 'UPDATE threads SET agent_role=NULL, archived=0, thread_source=NULL, created_at=1234')
        self.register()
        self.assertFalse(scan_number_threads(home, self.a))
        sql(self.catalog, 'DELETE FROM local_thread_catalog')
        self.register()
        for host, removed in [('local', 1), ('other', 0)]:
            sql(self.catalog, 'INSERT INTO local_thread_catalog_scan_entries VALUES(?,?,?)', self.t, host, removed)
            self.assertFalse(scan_number_threads(home, self.a))
            sql(self.catalog, 'DELETE FROM local_thread_catalog_scan_entries')
        self.setting('projectless-thread-ids', [self.t])
        self.assertFalse(scan_number_threads(home, self.a))
        with self.assertRaises(ValueError):
            scan_number_threads(home, 'unassigned')

    def test_unique_roots_resolve_between_project_namespaces(self):
        self.register()
        board = snapshot()
        self.assertFalse(board['warnings'])
        self.assertEqual(board['threads'], [
            dict(id=self.t, projectId=self.a, title='展览导出', updatedAt=0)])
        self.assertNotIn('/展览', json.dumps(board, ensure_ascii=False))
        self.setting('thread-project-assignments', {self.t: {'projectId': self.b, 'projectKind': 'local'}})
        self.assertEqual(snapshot()['threads'][0]['projectId'], self.b)
        self.setting('projectless-thread-ids', [self.t])
        self.assertEqual(snapshot()['threads'][0]['projectId'], 'unassigned')

    def test_ambiguous_or_partial_roots_do_not_assign(self):
        duplicate = str(uuid4())
        sql(self.state, 'INSERT INTO projects VALUES(?,?)', duplicate, '同根')
        sql(self.state, 'INSERT INTO project_roots SELECT ?,position,path FROM project_roots', duplicate)
        self.assertFalse(snapshot(extra=[self.t])['threads'])
        self.register()
        self.assertEqual(snapshot()['threads'][0]['projectId'], 'unassigned')
        sql(self.state, 'DELETE FROM projects WHERE id=?', duplicate)
        self.projects[self.b]['rootPaths'] = self.projects[self.a]['rootPaths']
        self.setting('local-projects', self.projects)
        self.assertEqual(snapshot()['threads'][0]['projectId'], 'unassigned')
        self.projects[self.b]['rootPaths'] = ['/展览']
        for roots in (['/展览/原图'], ['/展览/原图', '/展览/输出', '/另一个'], []):
            self.projects[self.a]['rootPaths'] = roots
            self.setting('local-projects', self.projects)
            self.assertEqual(snapshot()['threads'][0]['projectId'], 'unassigned')

    def test_confirmed_candidate_bridges_desktop_lag_once(self):
        self.assertFalse(snapshot()['threads'])
        board = snapshot(extra=[self.t, self.t, 'invalid'])
        self.assertEqual(board['threads'], [
            dict(id=self.t, projectId=self.a, title='展览导出', updatedAt=0)])
        self.register()
        self.assertEqual(snapshot(extra=[self.t]), board)
        self.assertEqual(snapshot(), board)

    def test_direct_desktop_membership_does_not_require_a_root_guess(self):
        sql(self.state, 'UPDATE threads SET project_id=?', self.a)
        self.assertEqual(snapshot(extra=[self.t])['threads'][0]['projectId'], self.a)
        sql(self.state, 'UPDATE threads SET project_id=NULL')
        self.setting('thread-project-assignments', {self.t: {'projectId': self.b, 'projectKind': 'local'}})
        self.assertEqual(snapshot(extra=[self.t])['threads'][0]['projectId'], self.b)

    def test_registered_agents_and_removed_threads_are_also_hidden(self):
        self.register()
        sql(self.state, "UPDATE threads SET agent_role='explorer'")
        self.assertFalse(snapshot()['threads'])
        sql(self.state, 'UPDATE threads SET agent_role=NULL')
        sql(self.catalog, "INSERT INTO local_thread_catalog_scan_entries VALUES(?,'local',1)", self.t)
        self.assertFalse(snapshot(extra=[self.t])['threads'])

    def test_supplement_excludes_hidden_archived_or_delegated_threads(self):
        for column, value in [('source', 'unknown'), ('agent_role', 'explorer'), ('name', ' '),
                              ('thread_source', 'agent_created_thread'), ('project_id', None),
                              ('archived', 1), ('archived_at', 100), ('attached_thread_parent_id', self.b)]:
            with self.subTest(column=column):
                with closing(sqlite3.connect(self.state)) as db:
                    old = db.execute(f'SELECT {column} FROM threads').fetchone()[0]
                sql(self.state, f'UPDATE threads SET {column}=?', value)
                self.assertEqual(snapshot(extra=[self.t])['threads'], [])
                sql(self.state, f'UPDATE threads SET {column}=?', old)
        sql(self.state, 'INSERT INTO thread_spawn_edges VALUES(?)', self.t)
        self.assertEqual(snapshot(extra=[self.t])['threads'], [])

    def test_supplement_respects_desktop_exclusions(self):
        for table, host, flag in [('local_thread_catalog', 'other', 0), ('local_thread_catalog', 'local', 1),
                                  ('local_thread_catalog_scan_entries', 'local', 1)]:
            sql(self.catalog, f'INSERT INTO {table} VALUES(?,?,?)', self.t, host, flag)
            self.assertFalse(snapshot(extra=[self.t])['threads'])
            sql(self.catalog, f'DELETE FROM {table}')
        self.setting('thread-project-membership-host-ids', {self.t: 'other'})
        self.assertFalse(snapshot(extra=[self.t])['threads'])
        self.setting('thread-project-membership-host-ids', {})
        self.setting('projectless-thread-ids', [self.t])
        self.assertFalse(snapshot(extra=[self.t])['threads'])

    def test_older_schema_preserves_the_desktop_list(self):
        sql(self.state, 'ALTER TABLE threads RENAME COLUMN agent_role TO legacy_role')
        self.assertFalse(snapshot(extra=[self.t])['threads'])
        sql(self.catalog, 'DROP TABLE local_thread_catalog_scan_entries')
        sql(self.state, 'DROP TABLE projects')
        self.assertFalse(snapshot(extra=[self.t])['threads'])
        self.register()
        board = snapshot(extra=[self.t])
        self.assertFalse(board['warnings'])
        self.assertEqual(board['threads'][0]['projectId'], 'unassigned')


if __name__ == '__main__':
    unittest.main()
