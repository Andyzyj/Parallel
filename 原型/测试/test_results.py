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

    def test_only_final_user_answers_can_publish(self):
        before = self.board()
        for status in ('failed', 'interrupted', 'inProgress', 'completed'):
            turn = uid()
            self.phase(self.a, turn, status, -60, final=False)
            self.hook(self.a, turn, 'result', -60)
            # The host may already know the final item even if interrupted.
            if status != 'completed':
                sql(self.history, 'UPDATE thread_turns SET final_agent_item_id=? WHERE turn_id=?',
                    uid(), turn)
            self.assertEqual(before, self.board(), status)
        for field, value in [('completed_at', None), ('first_user_item_id', None),
                             ('root_turn_id', uid()), ('final_agent_item_id', '  ')]:
            turn = uid()
            self.phase(self.a, turn, 'completed', -50)
            sql(self.history, f'UPDATE thread_turns SET {field}=? WHERE turn_id=?', value, turn)
            self.hook(self.a, turn, 'result', -50)
            self.assertEqual(before, self.board(), field)

    def test_completion_first_and_other_thread_independent(self):
        before = self.board()
        self.phase(self.a, self.turn, 'completed', 0)
        self.assertEqual(before, self.board())
        bturn = uid()
        self.phase(self.b, bturn, 'completed', -10)
        self.hook(self.b, bturn, 'result', -10, '音乐已导出')
        other = self.board()
        self.assertEqual(len(other['automatic']['events']), 3)
        self.assertEqual(other['automatic']['events'][0]['summary'], '音乐已导出')
        self.hook(self.a, self.turn, 'result', 0, '展品已就绪')
        self.assertEqual(self.board()['automatic']['events'][0]['summary'], '展品已就绪')

    def test_missing_stop_and_replay_after_restart(self):
        before = self.board()
        self.phase(self.a, self.turn, 'completed', 0)
        self.assertEqual(before, self.board())
        with patch('time.time_ns', return_value=(self.clock+4)*10**9), patch('time.monotonic', return_value=self.server.expires+1):
            event = self.board()['automatic']['events'][0]
        self.assertEqual((event['origin'], event['threadId']), ('turn', self.a))
        mark_seen([event['id']], [event])
        with patch('time.time_ns', return_value=(self.clock+6)*10**9):
            published = self.board()
            self.assertTrue(published['automatic']['events'][0]['read'])
            self.hook(self.a, self.turn, 'result', 0, '重放不应改动原卡片', '重新决策吗？')
            self.restart()
            self.assertEqual(published, self.board())

    def test_new_thread_without_a_reply_is_only_in_the_catalogue(self):
        before = self.board()
        t, turn = uid(), uid()
        self.thread(t, self.p, '录制预告')
        self.phase(t, turn, 'inProgress', -40)
        self.hook(t, turn, 'start', -50)
        pending = self.board()
        self.assertEqual(before['automatic'], pending['automatic'])
        self.assertEqual(next(x['updatedAt'] for x in pending['threads'] if x['id'] == t), 0)
        self.hook(t, turn, 'result', -30)
        self.assertEqual(pending, self.board())
        self.phase(t, turn, 'completed', -30)
        self.assertEqual(next(x['updatedAt'] for x in self.board()['threads'] if x['id'] == t),
                         (self.clock-30)*1000)

    def test_preserve_legacy_reads_and_late_old_event(self):
        legacy_key = sha256(f'{self.a}/{self.old}/turn-result'.encode()).hexdigest()
        seen = self.folder / 'seen.json'
        seen.write_text(json.dumps({legacy_key: self.clock*1000}))
        seen.chmod(0o600)
        old = next(e for e in self.board()['automatic']['events'] if e['threadId'] == self.a)
        self.assertTrue(old['read'])
        self.phase(self.a, self.turn, 'completed', -30)
        self.hook(self.a, self.turn, 'result', -30, '新结果')
        before = self.board()
        self.hook(self.a, uid(), 'result', -1)
        self.hook(self.a, self.old, 'approval', -1, question='批准吗？')
        self.assertEqual(before, self.board())

    def test_confirmed_empty_stop_never_becomes_reply(self):
        before = self.board()
        self.phase(self.a, self.turn, 'completed', -20)
        self.hook(self.a, self.turn, 'result', -20, '本轮暂无可用摘要')
        self.assertEqual(before, self.board())
        self.restart()
        self.assertEqual(before, self.board())

    def test_eviction_cannot_clear_a_published_question(self):
        before = self.board()
        self.start()
        sql(self.events, "DELETE FROM events WHERE kind='result'")
        self.restart()
        self.assertEqual(before, self.board())

    def test_temporarily_missing_inbox_does_not_replace_a_summary(self):
        before = self.board()
        self.events.rename(self.folder/'disconnected')
        offline = json.loads(self.server.read_board()[0])['automatic']
        self.assertEqual('partial', offline['status'])
        self.assertEqual(before['automatic']['events'], offline['events'])
        (self.folder/'disconnected').rename(self.events)
        self.restart()
        self.assertEqual(before, self.board())

    def test_empty_answers_do_not_push_the_last_result_out_of_history(self):
        before = self.board()
        for i in range(21):
            turn = uid()
            self.phase(self.a, turn, 'completed', -100+i)
            self.hook(self.a, turn, 'result', -100+i, '本轮暂无可用摘要')
        self.assertEqual(before, self.board())
        self.restart()
        self.assertEqual(before, self.board())

    def test_response_during_installation_second(self):
        manifest = self.folder / 'install.json'
        data = json.loads(manifest.read_bytes())
        data['installedAtMs'] = (self.clock - 60)*1000 + 5
        manifest.write_text(json.dumps(data))
        self.phase(self.a, self.turn, 'completed', -60)
        self.hook(self.a, self.turn, 'result', -60, '首轮检查已通过')
        new = self.board()['automatic']['events']
        self.assertEqual([e['summary'] for e in new], ['首轮检查已通过'])


if __name__ == '__main__':
    unittest.main()
