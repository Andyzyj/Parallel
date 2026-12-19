"""Codex acknowledges a position in one conversation, never a wall-clock time."""

from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

TESTS = Path(__file__).resolve().parent
sys.path[:0] = [str(TESTS.parent / '本机联动'), str(TESTS)]
import desktop_seen
import test_results
from test_results import sql


RECEIPTS = """CREATE TABLE thread_read_receipts(
    thread_id TEXT PRIMARY KEY, first_unread_turn TEXT, revision TEXT, last_published_turn TEXT)"""


def receipt(state, thread, last, first=None, revision='opaque'):
    sql(state, 'INSERT OR REPLACE INTO thread_read_receipts VALUES(?,?,?,?)',
        thread, first, revision, last)


class Receipts(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.state = self.home / 'state_5.sqlite'
        self.history = self.home / 'thread_history_1.sqlite'
        sql(self.state, RECEIPTS)
        sql(self.history, '''CREATE TABLE thread_turns(thread_id,turn_id,rollout_ordinal,rollout_end_ordinal,
            status,started_at,completed_at,first_user_item_id,final_agent_item_id,root_turn_id,
            PRIMARY KEY(thread_id,turn_id))''')
        self.a, self.b, self.old, self.now, self.new = [str(uuid4()) for _ in range(5)]
        self.turns = [(self.a, self.old, 40), (self.a, self.now, 40), (self.a, self.new, 40),
                      (self.b, self.new, 40)]
        for i, (thread, turn, end) in enumerate(self.turns):
            sql(self.history, """INSERT INTO thread_turns
                VALUES(?,?,?,?,'completed',39,?,'user','final',NULL)""", thread, turn, i*3, i*3 + 2, end)

    def covered(self, turns=None):
        return desktop_seen.covered_turns(self.home, self.history, self.turns if turns is None else turns)

    def test_exact_cursor_same_second_and_independent_threads(self):
        receipt(self.state, self.a, self.now)
        old = {(self.a, self.old)}
        self.assertEqual(self.covered(), old | {(self.a, self.now)})
        receipt(self.state, self.a, self.new, self.now)
        self.assertEqual(self.covered(), old)
        receipt(self.state, self.b, self.new)
        self.assertEqual(self.covered([self.turns[0], self.turns[-1]]), old | {(self.b, self.new)})
        receipt(self.state, self.a, self.new, '')
        self.assertEqual(self.covered(), {(self.b, self.new)})
        self.assertEqual(self.covered([(self.b, self.new, 39)]), set())

    def test_missing_or_contradictory_receipt_cannot_acknowledge(self):
        for first, last in [(None, None), (None, ''), (None, str(uuid4())),
                            (self.new, self.now), (str(uuid4()), self.now), ('threadStart', self.new)]:
            with self.subTest(first=first, last=last):
                receipt(self.state, self.a, last, first)
                self.assertEqual(self.covered(), set())
        receipt(self.state, self.b, self.old)
        receipt(self.state, self.a, self.new, revision='')
        self.assertEqual(self.covered(), set())

    def test_no_acknowledgement_past_an_unconfirmed_boundary(self):
        receipt(self.state, self.a, self.new)
        for col, value in [('status', 'inProgress'), ('status', 'interrupted'), ('status', 'failed'),
                           ('final_agent_item_id', None), ('completed_at', None)]:
            with self.subTest(col=col):
                sql(self.history, f'UPDATE thread_turns SET {col}=? WHERE thread_id=? AND turn_id=?',
                    value, self.a, self.new)
                self.assertEqual(self.covered(), set())
                sql(self.history, """UPDATE thread_turns SET status='completed', first_user_item_id='user',
                    final_agent_item_id='final', root_turn_id=turn_id, completed_at=40""")
        sql(self.history, "UPDATE thread_turns SET status='inProgress' WHERE turn_id=?", self.now)
        self.assertEqual(self.covered(), {(self.a, self.old), (self.a, self.new)})

    def test_delegated_boundary_can_cover_only_earlier_finished_user_replies(self):
        receipt(self.state, self.a, self.new)
        sql(self.history, 'UPDATE thread_turns SET root_turn_id=? WHERE turn_id=?', self.old, self.new)
        self.assertEqual(self.covered(), {(self.a, self.old), (self.a, self.now)})
        sql(self.history, 'UPDATE thread_turns SET rollout_end_ordinal=10 WHERE turn_id=?', self.now)
        self.assertEqual(self.covered(), {(self.a, self.old)})
        sql(self.history, 'UPDATE thread_turns SET root_turn_id=NULL,first_user_item_id=NULL WHERE turn_id=?',
            self.new)
        self.assertEqual(self.covered(), {(self.a, self.old)})

    def test_conflicting_positions_fail_closed_for_that_thread_only(self):
        receipt(self.state, self.a, self.new)
        receipt(self.state, self.b, self.new)
        for col, value in [('rollout_ordinal', 0), ('rollout_end_ordinal', 8),
                           ('rollout_end_ordinal', None), ('rollout_end_ordinal', 1)]:
            with self.subTest(col=col):
                sql(self.history, f'UPDATE thread_turns SET {col}=? WHERE turn_id=?', value, self.now)
                self.assertEqual(self.covered(), {(self.b, self.new)})
                sql(self.history, 'UPDATE thread_turns SET rollout_ordinal=3,rollout_end_ordinal=5 WHERE turn_id=?',
                    self.now)
        sql(self.state, 'ALTER TABLE thread_read_receipts RENAME TO old')
        sql(self.state, 'CREATE TABLE thread_read_receipts AS SELECT * FROM old')
        receipt(self.state, self.a, self.old)
        self.assertEqual(self.covered(), {(self.b, self.new)})

    def test_missing_or_unavailable_source_fails_closed(self):
        receipt(self.state, self.a, self.new)
        with patch.object(desktop_seen, '_rows', side_effect=sqlite3.OperationalError('locked')):
            self.assertEqual(self.covered(), set())
        new_state = self.home / 'state_10.sqlite'
        sql(new_state, 'CREATE TABLE older_schema(thread_id)')
        self.assertEqual(self.covered(), set())
        new_state.unlink()
        self.history.unlink()
        self.assertEqual(self.covered(), set())
        self.state.unlink()
        self.assertEqual(self.covered(), set())

    def test_batched_reads_and_no_work_for_empty_input(self):
        receipt(self.state, self.a, self.new)
        receipt(self.state, self.b, self.new)
        with patch.object(desktop_seen, '_rows', wraps=desktop_seen._rows) as reads:
            self.assertEqual(self.covered([]), set())
            self.assertEqual(reads.call_count, 0)
            self.assertEqual(len(self.covered()), 4)
            self.assertEqual(reads.call_count, 2)


class BoardReadThrough(unittest.TestCase):
    def test_read_only_change_and_restart_preserve_question_and_future_unread(self):
        board = test_results.Results()
        self.addCleanup(board.doCleanups)
        board.setUp()
        writer = sqlite3.connect(board.state)
        self.addCleanup(writer.close)
        writer.execute('PRAGMA journal_mode=WAL')
        writer.execute(RECEIPTS)
        receipt(board.state, board.a, board.old, '')
        before = board.board()
        question = next(e for e in before['automatic']['events'] if e['threadId'] == board.a)
        self.assertFalse(question['read'])
        self.assertTrue(question['question'])
        self.assertEqual(board.board(), before)
        with patch.object(desktop_seen, '_rows', side_effect=AssertionError):
            self.assertEqual(board.board(), before)
        original = board.state.stat().st_mtime_ns
        with writer:
            writer.execute("UPDATE thread_read_receipts SET first_unread_turn=NULL,revision='changed'")
        self.assertEqual(board.state.stat().st_mtime_ns, original)
        question['read'] = True
        self.assertEqual(board.board(), before)
        sql(board.state, 'DELETE FROM thread_read_receipts')
        board.restart()
        self.assertEqual(board.board(), before)
        board.phase(board.a, board.turn, 'completed', -300)
        board.hook(board.a, board.turn, 'result', -300, '新的答复')
        receipt(board.state, board.a, board.old)
        new = next(e for e in board.board()['automatic']['events']
                   if e['threadId'] == board.a and e['current'])
        self.assertEqual((new['summary'], new['read']), ('新的答复', False))
        receipt(board.state, board.a, board.turn)
        board.restart()
        self.assertTrue(next(e for e in board.board()['automatic']['events']
                            if e['id'] == new['id'])['read'])


if __name__ == '__main__':
    unittest.main()
