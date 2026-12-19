"""Exercise the board's publication boundary against an isolated local catalogue."""
from contextlib import closing
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / '本机联动'))
from server import BoardServer
from progress import mark_seen


def uid():
    return str(uuid4())


def sql(file, statement, *params):
    with closing(sqlite3.connect(file)) as db, db:
        db.execute(statement, params)


class Results(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        env = patch.dict(os.environ, CODEX_HOME=str(self.home))
        env.start()
        self.addCleanup(env.stop)
        self.clock = int(time.time())
        self.folder = self.home / 'parallel-board'
        subprocess.run([sys.executable, '-I', '-S', '-B', str(ROOT / '自动同步/manage.py'),
                        'install', '--home', str(self.home)], check=True, stdout=subprocess.DEVNULL)
        manifest = self.folder / 'install.json'
        data = json.loads(manifest.read_bytes())
        data['installedAtMs'] = (self.clock - 500) * 1000
        manifest.write_text(json.dumps(data))
        self.p, self.q, self.a, self.b, self.old, self.turn = [uid() for _ in range(6)]
        self.history = self.home / 'thread_history_1.sqlite'
        self.catalog = self.home / 'sqlite/codex.db'
        self.catalog.parent.mkdir()
        self.state = self.home / 'state_5.sqlite'
        settings = self.home / '.codex-global-state.sqlite'
        sql(settings, 'CREATE TABLE settings(scope,key,value)')
        sql(settings, "INSERT INTO settings VALUES ('global','local-projects',?)",
            json.dumps({self.p: {'name': '展览'}, self.q: {'name': '音乐'}}))
        sql(self.catalog, 'CREATE TABLE local_thread_catalog(thread_id,host_id,missing_candidate)')
        sql(self.catalog, 'CREATE TABLE active_chat_turns(thread_id,observed_at_ms)')
        sql(self.state, '''CREATE TABLE threads(id,name,project_id,updated_at_ms,updated_at,archived,
            archived_at,attached_thread_parent_id,source,thread_source)''')
        sql(self.state, 'CREATE TABLE thread_spawn_edges(child_thread_id)')
        sql(self.history, '''CREATE TABLE thread_turns(thread_id,turn_id,rollout_ordinal INTEGER PRIMARY KEY,
            status,started_at,completed_at,first_user_item_id,final_agent_item_id,root_turn_id)''')
        self.events = self.folder / 'progress.sqlite3'
        sql(self.events, '''CREATE TABLE events(event_id PRIMARY KEY,thread_id,turn_id,kind,
            at_ms,summary,next_text,question)''')
        self.events.chmod(0o600)
        self.thread(self.a, self.p, '展品准备')
        self.thread(self.b, self.q, '录制配乐')
        self.phase(self.a, self.old, 'completed', -300)
        self.hook(self.a, self.old, 'result', -300, '已生成预览', '保留封面吗？')
        self.phase(self.b, uid(), 'completed', -220)
        self.restart()

    def restart(self):
        if hasattr(self, 'server'):
            self.server.server_close()
        self.server = BoardServer()
        self.addCleanup(self.server.server_close)

    def thread(self, t, project, title):
        sql(self.catalog, "INSERT INTO local_thread_catalog VALUES (?,'local',0)", t)
        sql(self.state, "INSERT INTO threads VALUES (?,?,?,?,0,0,NULL,NULL,'vscode','user')",
            t, title, project, (self.clock - 320)*1000)

    def phase(self, t, turn, status, offset, final=True, user=True):
        end = self.clock + offset
        sql(self.history, '''INSERT OR REPLACE INTO thread_turns VALUES(?,?,
            (SELECT rollout_ordinal FROM thread_turns WHERE thread_id=? AND turn_id=?),?,?,?,?,?,?)''',
            t, turn, t, turn, status, end-10, None if status == 'inProgress' else end,
            uid() if user else None, uid() if final and status == 'completed' else None, turn)

    def hook(self, t, turn, kind, offset, summary='中间信息', question=''):
        key = sha256(f'{t}/{turn}/{kind}'.encode()).hexdigest()
        sql(self.events, 'INSERT OR IGNORE INTO events VALUES(?,?,?,?,?,?,?,?)',
            key, t, turn, kind, (self.clock+offset)*1000+10, summary, '', question)

    def board(self):
        data = json.loads(self.server.read_board()[0])
        self.assertFalse(data['warnings'] or data['automatic']['issues'])
        return data

    def start(self):
        self.phase(self.a, self.turn, 'inProgress', -60)
        self.hook(self.a, self.turn, 'start', -70)
        sql(self.catalog, 'INSERT INTO active_chat_turns VALUES(?,?)', self.a, self.clock*1000)
        sql(self.state, 'UPDATE threads SET updated_at_ms=? WHERE id=?', self.clock*1000, self.a)

    def test_only_a_final_reply_changes_the_board(self):
        events = self.board()['automatic']['events']
        mark_seen([e['id'] for e in events], events)
        before = self.board()
        self.start()
        self.assertEqual(before, self.board())
        self.hook(self.a, self.turn, 'approval', -50, question='允许吗？')
        self.assertEqual(before, self.board())
        self.hook(self.a, self.turn, 'result', -30, '新展品已就绪')
        self.restart()
        self.assertEqual(before, self.board())
        self.phase(self.a, self.turn, 'completed', -30)
        after = self.board()
        self.assertNotEqual(before, after)
        new = [e for e in after['automatic']['events'] if not e['read']]
        self.assertEqual([e['summary'] for e in new], ['新展品已就绪'])
        self.restart()
        self.assertEqual(after, self.board())


if __name__ == '__main__':
    unittest.main()
