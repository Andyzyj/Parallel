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

    def answers(self):
        sql(self.history, '''CREATE TABLE thread_items(
            thread_id,turn_id,item_id,item_type,item_json,PRIMARY KEY(thread_id,turn_id,item_id))''')

    def answer(self, thread, turn, text, phase='final_answer', kind='agentMessage', mismatch=False):
        with closing(sqlite3.connect(self.history)) as db:
            key = db.execute('SELECT final_agent_item_id FROM thread_turns WHERE thread_id=? AND turn_id=?',
                             (thread, turn)).fetchone()[0]
        sql(self.history, 'INSERT INTO thread_items VALUES(?,?,?,?,?)', thread, turn, key, kind,
            json.dumps(dict(type=kind, id=uid() if mismatch else key, phase=phase, text=text)))

    def test_targeted_answer_without_hook(self):
        self.answers()
        self.phase(self.a, self.turn, 'completed', -30)
        self.answer(self.a, self.turn, '3 项检查全部通过。请确认是否保留旧入口？\n密码 PRIVATE_SENTINEL')
        self.answer(self.a, self.old, '不应替换已接收摘要。')
        results = self.board()['automatic']['events']
        head = next(e for e in results if e['threadId'] == self.a and e['current'])
        self.assertEqual((head['origin'], head['summary'], head['question']),
                         ('answer', '3 项检查通过', '旧入口要保留吗？'))
        self.assertFalse(head['read'])
        self.assertNotIn('PRIVATE_SENTINEL', json.dumps(results))
        self.assertNotIn(b'PRIVATE_SENTINEL', (self.folder/'published.json').read_bytes())
        self.hook(self.a, self.turn, 'result', -12, '迟到的回调')
        self.restart()
        self.assertEqual(results, self.board()['automatic']['events'])

    def test_upgrade_preserves_identity_and_seen_during_active_turn(self):
        before = self.board()['automatic']['events']
        b = next(e for e in before if e['threadId'] == self.b)
        mark_seen([b['id']], before)
        with closing(sqlite3.connect(self.history)) as db:
            bturn = db.execute('SELECT turn_id FROM thread_turns WHERE thread_id=?', (self.b,)).fetchone()[0]
        self.answers()
        self.answer(self.b, bturn, '本机测试已通过。请确认是否保留旧版入口？')
        self.phase(self.b, self.turn, 'inProgress', -40)
        self.restart()
        during = self.board()['automatic']['events']
        self.assertEqual(next(e for e in during if e['threadId'] == self.b), dict(b, read=True))
        self.phase(self.b, self.turn, 'interrupted', -30)
        after = self.board()['automatic']['events']
        enriched = next(e for e in after if e['threadId'] == self.b)
        self.assertEqual((enriched['id'], enriched['at'], enriched['read']), (b['id'], b['at'], True))
        self.assertEqual(enriched['summary'], '本机测试已通过')
        self.assertFalse(enriched['question'])
        self.restart()
        self.assertEqual(after, self.board()['automatic']['events'])

    def test_non_answers_never_replace_prior_result(self):
        self.answers()
        original = self.board()['automatic']['events']
        for i, props in enumerate([{'phase': 'commentary'}, {'kind': 'reasoning'},
                                   {'mismatch': True}, {'text': '  '}, {'kind': 'userMessage'},
                                   {'text': '测试已通过。\ud800'}, {'text': '请确认是否继续？\x00无需确认'}]):
            turn = uid()
            self.phase(self.a, turn, 'completed', -80+i)
            self.answer(self.a, turn, **{'text': '8 项测试通过。请确认是否继续？', **props})
            self.assertEqual(original, self.board()['automatic']['events'])

    def test_old_placeholder_prefers_an_existing_stop_and_does_not_open_text(self):
        with closing(sqlite3.connect(self.history)) as db:
            turn = db.execute('SELECT turn_id FROM thread_turns WHERE thread_id=?', (self.b,)).fetchone()[0]
        self.answers()
        self.answer(self.b, turn, '不应读取的条目')
        key = sha256(f'{self.b}/{turn}/result'.encode()).hexdigest()
        path = self.folder/'published.json'
        path.write_text(json.dumps({key: [(self.clock-220)*1000, 'turn']}))
        path.chmod(0o600)
        self.hook(self.b, turn, 'result', -219, '已确认的本机提示')
        with patch('progress._digest', side_effect=AssertionError):
            e = next(e for e in self.board()['automatic']['events'] if e['threadId'] == self.b)
        self.assertEqual((e['summary'], e['origin']), ('已确认的本机提示', 'hook'))

    def test_restore_generic_stop_only_once(self):
        self.answers()
        self.phase(self.a, self.turn, 'completed', -20)
        self.hook(self.a, self.turn, 'result', -20, '本轮已有回复，请到原会话查看')
        self.answer(self.a, self.turn, '预览已导出。封面背景色用红色还是紫色？')
        before = self.board()['automatic']['events']
        self.assertEqual((before[0]['summary'], before[0]['question']),
                         ('预览导出完成', '封面背景色选哪种？红色 / 紫色'))
        self.restart()
        with patch('progress._digest', side_effect=AssertionError):
            self.assertEqual(before, self.board()['automatic']['events'])

    def test_hold_old_hints_until_new_turn_settles_even_before_first_user_item(self):
        before = self.board()
        with closing(sqlite3.connect(self.history)) as db:
            turn = db.execute('SELECT turn_id FROM thread_turns WHERE thread_id=?', (self.b,)).fetchone()[0]
        self.answers()
        self.answer(self.b, turn, '本机测试已通过。请确认是否保留旧入口？')
        sql(self.catalog, 'INSERT INTO active_chat_turns VALUES(?,?)', self.b, self.clock*1000)
        self.hook(self.b, self.turn, 'start', -15)
        with patch('progress._digest', side_effect=AssertionError):
            self.assertEqual(before, self.board())
            sql(self.catalog, 'DELETE FROM active_chat_turns')
            self.phase(self.b, self.turn, 'inProgress', -12, user=False)
            self.assertEqual(before, self.board())
        self.phase(self.b, self.turn, 'completed', -10)
        self.answer(self.b, self.turn, '新预览已生成。无需再确认。')
        current = self.board()['automatic']['events'][0]
        self.assertFalse(current['question'])
        self.assertEqual(current['summary'], '预览生成完成')

    def test_ambiguous_answer_cannot_supply_payload(self):
        self.answers()
        before = self.board()
        self.phase(self.a, self.turn, 'completed', -20)
        self.answer(self.a, self.turn, '测试通过。')
        sql(self.history, """UPDATE thread_items SET item_json=replace(item_json,'{',
            '{"type":"agentMessage","type":"userMessage",') WHERE turn_id=?""", self.turn)
        with patch('progress._digest', side_effect=AssertionError):
            self.assertEqual(before, self.board())

    def test_early_catalog_requires_a_confirmed_matching_result(self):
        sql(self.catalog, 'CREATE TABLE local_thread_catalog_scan_entries(thread_id,host_id,removed)')
        sql(self.state, 'ALTER TABLE threads ADD COLUMN agent_role')
        pending = uid()
        sql(self.state, "INSERT INTO threads VALUES (?,?,?,0,0,0,NULL,NULL,'vscode',NULL,NULL)",
            pending, '新会话', self.p)
        before = self.board()
        self.phase(pending, self.turn, 'inProgress', -30)
        self.hook(pending, self.turn, 'result', -20, '本机检查通过')
        self.assertEqual(before, self.board())
        self.phase(pending, self.turn, 'completed', -20)
        data = self.board()
        self.assertEqual(len([e for e in data['threads'] if e['id']==pending]), 1)
        self.assertEqual(data['automatic']['events'][0]['threadId'], pending)
        sql(self.catalog, "INSERT INTO local_thread_catalog VALUES (?,'local',0)", pending)
        self.assertEqual(data, self.board())

    def test_negative_hint_upgrade_preserves_history_and_read_flags(self):
        self.answers()
        self.phase(self.a, self.turn, 'completed', -30)
        self.answer(self.a, self.turn, '预览已导出。封面选蓝色还是白色？')
        self.hook(self.a, self.turn, 'result', -30, '本轮已有回复，请到原会话查看')
        with closing(sqlite3.connect(self.history)) as db:
            bturn = db.execute('SELECT turn_id FROM thread_turns WHERE thread_id=?', (self.b,)).fetchone()[0]
        self.answer(self.b, bturn, '下一步需要确认草稿。')
        key = sha256(f'{self.a}/{self.turn}/result'.encode()).hexdigest()
        peer = sha256(f'{self.b}/{bturn}/result'.encode()).hexdigest()
        before = {key: [(self.clock-30)*1000, 'checked', '本轮已有回复，请到原会话查看', '', ''],
                  peer: [(self.clock-220)*1000, 'metadata']}
        path = self.folder/'published.json'
        path.write_text(json.dumps(before))
        path.chmod(0o600)
        mark_seen([key], [{'id': key}])
        sql(self.catalog, 'INSERT INTO active_chat_turns VALUES(?,?)', self.a, self.clock*1000)
        busy = self.board()['automatic']['events']
        self.assertEqual(busy[0]['summary'], before[key][2])
        self.assertTrue(busy[0]['read'])
        self.assertFalse(next(e for e in busy if e['id'] == peer)['next'])
        sql(self.catalog, 'DELETE FROM active_chat_turns')
        after = self.board()['automatic']['events']
        self.assertEqual([(x['id'],x['at'],x['read']) for x in busy],
                         [(x['id'],x['at'],x['read']) for x in after])
        self.assertEqual(after[0]['summary'], '预览导出完成')
        self.assertFalse(after[0]['question'])
        self.assertEqual(next(e for e in busy if e['id']==peer),next(e for e in after if e['id']==peer))
        self.restart()
        with patch('progress._Recovery.lookup', side_effect=AssertionError):
            self.assertEqual(after, self.board()['automatic']['events'])
            self.turn = uid()
            self.start()
            self.assertEqual(after, self.board()['automatic']['events'])

    def test_unclassified_receipt_stays_pinned_when_filter_cannot_improve_it(self):
        self.answers()
        with closing(sqlite3.connect(self.history)) as db:
            bturn = db.execute('SELECT turn_id FROM thread_turns WHERE thread_id=?', (self.b,)).fetchone()[0]
        self.answer(self.b, bturn, '无可分类的答复。')
        self.phase(self.a, self.turn, 'completed', -20)
        self.answer(self.a, self.turn, '无可分类的答复。')
        self.hook(self.a, self.turn, 'result', -20, '本轮已有回复，请到原会话查看')
        result = self.board()
        self.assertEqual(result['automatic']['events'][0]['origin'], 'hook')
        self.restart()
        with patch('progress._Recovery.lookup', side_effect=AssertionError):
            self.assertEqual(result, self.board())


if __name__ == '__main__':
    unittest.main()
