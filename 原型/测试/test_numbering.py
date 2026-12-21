from concurrent.futures import ThreadPoolExecutor
import json
from threading import Event
from dataclasses import replace
from pathlib import Path
import sys
import tempfile
import unittest
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / '本机联动'))
from appserver import RequestRejected, ServerError
from codex_meta import NumberThread
from numbering import Ledger, StalePreview, read_active


class FakeDesktop:
    def __init__(self):
        self.pid = str(uuid4())
        self.rows, self.writes = {}, []
        self.reject, self.lose_reply = set(), set()

    def add(self, name, ms, pid=None):
        t = NumberThread(str(uuid4()), pid or self.pid, ms, name)
        self.rows[t.id] = t
        return t.id

    def edit(self, tid, **values):
        self.rows[tid] = replace(self.rows[tid], **values)

    def scan(self, home, pid, *, since_ms=0, ids=None, prefixes=False):
        return [t for t in self.rows.values() if t.project_id == pid
                and t.created_ms >= since_ms and (ids is None or t.id in ids)]

    def name(self, t):
        return self.rows[t.id].name

    def close(self):
        pass

    def rename(self, t, name):
        if t.id in self.reject:
            raise RequestRejected('rejected')
        self.writes.append((t.id, name))
        self.edit(t.id, name=name)
        if t.id in self.lose_reply:
            raise OSError('lost reply')


class Numbering(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.root = self.home / 'thread-numbers'
        self.fake = FakeDesktop()
        self.p, self.q = self.fake.pid, str(uuid4())

    def db(self):
        return Ledger(self.root, self.home, self.fake.scan)

    def tick(self, now, pid=None):
        with self.db() as ledger:
            return ledger.process(pid or self.p, self.fake, now=now)

    def confirm(self, op, pid=None):
        pid = pid or self.p
        with self.db() as ledger:
            preview = json.loads(json.dumps(ledger.preview(pid, op)))
        with self.db() as ledger:
            return ledger.apply(pid, op, preview, self.fake)

    def test_status_never_creates_or_takes_the_writer_lock(self):
        self.assertEqual(read_active(self.root, self.home), [])
        self.assertFalse(self.root.exists())
        with self.db() as ledger:
            self.assertEqual(ledger.active(), [])
            ledger.enable(self.q, 100)
            self.assertEqual(read_active(self.root, self.home), [self.q])
            self.assertIs(ledger.status()[0]['enabled'], True)
            ledger.disable(self.q)
            self.assertEqual(read_active(self.root, self.home), [])
            self.assertIs(ledger.status()[0]['enabled'], False)
        db = self.root / 'numbers.sqlite'
        self.assertEqual(self.root.stat().st_mode & 0o777, 0o700)
        self.assertEqual(db.stat().st_mode & 0o777, 0o600)
        with self.assertRaises(ValueError):
            read_active(self.root, self.home / 'other')
        with self.assertRaises(ValueError), Ledger(self.root, self.home / 'other'):
            pass
        db.chmod(0o644)
        with self.assertRaises(PermissionError):
            read_active(self.root, self.home)
        with self.assertRaises(PermissionError), self.db():
            pass

    def test_board_status_reads_can_overlap_project_switches(self):
        with self.db() as ledger:
            ledger.enable(self.p, 1)
        done = Event()

        def poll():
            while not done.is_set():
                self.assertIn(read_active(self.root, self.home), ([], [self.p]))

        with ThreadPoolExecutor(1) as pool:
            reader = pool.submit(poll)
            try:
                for i in range(100):
                    with self.db() as ledger:
                        ledger.disable(self.p)
                        ledger.enable(self.p, i)
            finally:
                done.set()
                reader.result(timeout=3)
        self.assertEqual(read_active(self.root, self.home), [self.p])

    def test_default_off_future_cutoff_disable_and_independent_projects(self):
        self.fake.add('之前', 99)
        self.fake.add('同时', 100)
        first = self.fake.add('之后', 101)
        other = self.fake.add('另一项目', 101, self.q)
        self.assertEqual(self.tick(200), [])
        with self.db() as ledger:
            ledger.enable(self.p, 100)
            ledger.enable(self.p, 200)
        self.assertEqual([r['id'] for r in self.tick(300)], [first])
        self.assertEqual([r['action'] for r in self.tick(2799)], ['waiting'])
        self.assertEqual(self.fake.writes, [])
        self.assertEqual(self.tick(3000, self.q), [])
        self.tick(2800)
        with self.db() as ledger:
            ledger.disable(self.p)
            ledger.enable(self.q, 100)
        del self.fake.rows[first]
        self.fake.add('暂停中', 2801)
        self.tick(4000)
        self.tick(4000, self.q)
        with self.db() as ledger:
            ledger.enable(self.p, 5000)
        again = self.fake.add('再次开启', 5001)
        self.tick(6000)
        self.tick(6500, self.q)
        self.tick(8500)
        self.assertEqual(self.fake.writes, [(first, '01 之后'), (other, '01 另一项目'), (again, '02 再次开启')])

    def test_late_discovery_and_late_name_keep_creation_order(self):
        with self.db() as ledger:
            ledger.enable(self.p, 100)
        later = self.fake.add('后', 102)
        self.tick(200)
        early = self.fake.add(None, 101)
        self.tick(2700)
        self.fake.edit(early, name='先')
        self.tick(3000)
        self.tick(5500)
        self.assertEqual(self.fake.writes, [(later, '02 后'), (early, '01 先')])

    def test_auto_keeps_manual_rename_and_skips_external_prefix_collision(self):
        self.fake.add('01 原有', 90)
        old = self.fake.add('手动', 99)
        with self.db() as ledger:
            ledger.enable(self.p, 100)
        first = self.fake.add('待处理', 101)
        edited = self.fake.add('会被手改', 102)
        self.tick(500)
        self.fake.edit(old, name='02 手动')
        self.fake.edit(edited, name='自己改了')
        result = self.tick(3000)
        self.assertEqual([r['action'] for r in result], ['numbered', 'changed'])
        self.assertEqual(self.fake.writes, [(first, '03 待处理')])
        self.fake.edit(first, name='待处理')
        self.tick(6000)
        self.assertEqual(self.confirm('backfill'), [])
        self.assertEqual(self.confirm('restore'), [])
        self.assertEqual(len(self.fake.writes), 1)

    def test_history_preview_is_read_only_and_preserves_explicit_names(self):
        self.fake.add('另一项目', 20, self.q)
        later = self.fake.add('后', 40)
        first = self.fake.add('草图 · 修订版', 30)
        for name in [None, '01 用户编号', ' 前导空格', '换\n行']:
            self.fake.add(name, 10)
        with self.db() as ledger:
            self.assertEqual(ledger.preview(self.p, 'backfill'), dict(
                changes=[dict(id=first, before='草图 · 修订版', after='02 草图 · 修订版', createdAt=30),
                         dict(id=later, before='后', after='03 后', createdAt=40)],
                skipped=4, enabled=False))
            self.assertEqual(ledger.status(), [])
        self.assertEqual(self.fake.writes, [])
        self.assertEqual([r['action'] for r in self.confirm('backfill')], ['numbered', 'numbered'])
        self.assertEqual(self.confirm('backfill'), [])
        self.assertEqual(read_active(self.root, self.home), [])
        self.assertEqual(self.fake.writes, [(first, '02 草图 · 修订版'), (later, '03 后')])

    def test_backfill_preserves_enable_time_and_restore_stops_only_one_project(self):
        old = self.fake.add('旧', 10)
        other = self.fake.add('其他项目', 10, self.q)
        with self.db() as ledger:
            ledger.enable(self.p, 100)
            ledger.enable(self.q, 100)
        self.confirm('backfill')
        self.confirm('backfill', self.q)
        self.fake.add('迟到的历史', 90)
        new = self.fake.add('新', 105)
        self.tick(150)
        self.tick(2650)
        self.assertEqual(self.fake.writes, [(old, '01 旧'), (other, '01 其他项目'), (new, '02 新')])
        self.fake.edit(new, name='自己改名')
        self.assertEqual([r['id'] for r in self.confirm('restore')], [old])
        self.assertEqual(read_active(self.root, self.home), [self.q])
        self.assertEqual(self.confirm('restore'), [])
        self.assertEqual(self.fake.rows[new].name, '自己改名')
        self.assertEqual(self.fake.rows[other].name, '01 其他项目')
        self.assertEqual(self.fake.rows[old].name, '旧')
        self.assertEqual(self.tick(6000), [])
        self.confirm('backfill')
        self.assertEqual(self.fake.rows[old].name, '01 旧')
        self.assertEqual(self.fake.rows[new].name, '自己改名')
        self.assertEqual(read_active(self.root, self.home), [self.q])

    def test_stale_or_edited_previews_never_write_or_disable(self):
        tid = self.fake.add('原名', 10)
        with self.db() as ledger:
            original = ledger.preview(self.p, 'backfill')
            for invalid in [dict(original, enabled=0), dict(original, skipped=2),
                            dict(original, changes=[]), dict(original, extra=True),
                            dict(original, changes=[dict(original['changes'][0], after='伪造')])]:
                with self.assertRaises(StalePreview):
                    ledger.apply(self.p, 'backfill', invalid, self.fake)
            self.fake.edit(tid, name='手改')
            with self.assertRaises(StalePreview):
                ledger.apply(self.p, 'backfill', original, self.fake)
            self.assertEqual(ledger.status(), [])
            ledger.enable(self.p, 100)
        self.assertEqual(self.fake.writes, [])
        self.confirm('backfill')
        with self.db() as ledger:
            preview = ledger.preview(self.p, 'restore')
            self.fake.edit(tid, project_id=self.q)
            with self.assertRaises(StalePreview):
                ledger.apply(self.p, 'restore', preview, self.fake)
            self.assertEqual(ledger.active(), [self.p])
            self.assertEqual(ledger.preview(self.p, 'restore')['changes'], [])
        self.assertEqual(self.fake.writes, [(tid, '01 手改')])

    def test_membership_and_name_are_rechecked_just_before_each_write(self):
        moved = self.fake.add('移走', 10)
        edited = self.fake.add('改名', 11)
        last = self.fake.add('正常', 12)

        def read(t):
            if t.id == moved:
                self.fake.edit(t.id, project_id=self.q)
            if t.id == edited:
                self.fake.edit(t.id, name='新标题')
            return t.name if t.id != last else self.fake.rows[t.id].name

        self.fake.name = read
        self.confirm('backfill')
        self.assertEqual(self.fake.writes, [(last, '03 正常')])
        self.assertEqual(self.fake.rows[edited].name, '新标题')
        self.assertEqual(self.confirm('backfill', self.q), [])

    def test_rejected_call_retries_same_number_and_lost_reply_does_not_duplicate(self):
        first = self.fake.add('甲', 10)
        second = self.fake.add('乙', 11)
        self.fake.reject.add(first)
        self.fake.lose_reply.add(second)
        self.assertEqual([r['action'] for r in self.confirm('backfill')], ['unconfirmed', 'unconfirmed'])
        self.fake.reject.clear()
        self.fake.lose_reply.clear()
        self.confirm('backfill')
        self.assertEqual(self.fake.writes, [(second, '02 乙'), (first, '01 甲')])
        self.confirm('restore')
        self.assertEqual(self.fake.writes[2:], [(first, '甲'), (second, '乙')])

    def test_automatic_reconciliation_and_partial_restore(self):
        with self.db() as ledger:
            ledger.enable(self.p, 1)
        first = self.fake.add('甲', 10)
        second = self.fake.add('乙', 11)
        self.tick(100)
        self.fake.lose_reply.add(first)
        self.assertEqual([r['action'] for r in self.tick(2600)], ['unconfirmed', 'numbered'])
        self.assertEqual([r['action'] for r in self.tick(2700)], ['numbered'])
        self.fake.lose_reply.clear()
        self.fake.reject.add(first)
        self.assertEqual([r['action'] for r in self.confirm('restore')], ['unconfirmed', 'restored'])
        self.fake.reject.clear()
        self.assertEqual([r['id'] for r in self.confirm('restore')], [first])
        self.assertEqual(self.fake.writes, [(first, '01 甲'), (second, '02 乙'), (second, '乙'), (first, '甲')])

    def test_delayed_writes_do_not_repeat_or_block_new_threads(self):
        with self.db() as ledger:
            ledger.enable(self.p, 1)
        first = self.fake.add('甲', 10)
        second = self.fake.add('乙', 11)
        self.tick(100)
        self.fake.rename = lambda t, name: self.fake.writes.append((t.id, name))
        self.assertEqual([r['action'] for r in self.tick(2600)], ['unconfirmed', 'unconfirmed'])
        del self.fake.rename
        third = self.fake.add('丙', 2601)
        self.tick(2700)
        self.tick(5200)
        self.assertEqual(self.fake.writes, [(first, '01 甲'), (second, '02 乙'), (third, '03 丙')])
        self.fake.edit(first, name='01 甲')
        self.fake.edit(second, name='决定自己命名')
        self.assertEqual([r['action'] for r in self.tick(5300)], ['numbered', 'changed'])
        self.assertEqual([r['id'] for r in self.confirm('restore')], [first, third])
        self.assertEqual(self.fake.rows[second].name, '决定自己命名')

    def test_lost_restore_reply_can_be_followed_by_explicit_backfill(self):
        tid = self.fake.add('甲', 10)
        self.confirm('backfill')
        self.fake.lose_reply.add(tid)
        self.assertEqual([r['action'] for r in self.confirm('restore')], ['unconfirmed'])
        self.fake.lose_reply.clear()
        self.assertEqual(self.confirm('restore'), [])
        self.assertEqual([r['action'] for r in self.confirm('backfill')], ['numbered'])
        self.assertEqual(self.fake.writes, [(tid, '01 甲'), (tid, '甲'), (tid, '01 甲')])

    def test_unknown_outcome_needs_a_new_confirmation_before_retrying_original_name(self):
        with self.db() as ledger:
            ledger.enable(self.p, 1)
        tid = self.fake.add('仍为原名', 11)
        edited = self.fake.add('动笔前', 12)
        self.tick(100)

        def disconnected(t, name):
            raise OSError('no receipt')

        self.fake.rename = disconnected
        self.assertEqual([r['action'] for r in self.tick(2600)], ['unconfirmed'] * 2)
        del self.fake.rename
        self.fake.edit(edited, name='已自行改名')
        self.tick(5200)
        self.assertFalse(self.fake.writes)
        with self.db() as ledger:
            preview = ledger.preview(self.p, 'backfill')
            self.assertEqual([item['id'] for item in preview['changes']], [tid])
            self.assertFalse(self.fake.writes)
            ledger.apply(self.p, 'backfill', preview, self.fake)
        self.assertEqual(self.fake.writes, [(tid, '01 仍为原名')])

    def test_per_thread_rejections_and_name_mismatches_do_not_block_later_threads(self):
        with self.db() as ledger:
            ledger.enable(self.p, 1)
        ids = [self.fake.add(title, index) for index, title in enumerate('甲乙丙丁戊', 10)]
        self.fake.reject.update(ids[:2])
        self.fake.name = lambda t: '暂未同步' if t.id in ids[2:4] else self.fake.rows[t.id].name
        self.fake.close = lambda: self.fail('a rejected thread should not restart the server')
        self.tick(100)
        self.assertEqual([r['action'] for r in self.tick(2600)], ['unconfirmed'] * 4 + ['numbered'])
        self.assertEqual(self.fake.writes, [(ids[-1], '05 戊')])
        self.fake.reject.clear()
        del self.fake.name
        self.tick(2700)
        self.assertEqual(self.fake.writes[1:], list(zip(ids, ['01 甲', '02 乙', '03 丙', '04 丁'])))

    def test_connection_errors_are_bounded_and_untried_rows_can_be_retried(self):
        ids = [self.fake.add('同名', 1) for _ in range(8)]
        reads = []

        def unavailable(t):
            reads.append(t.id)
            raise ServerError('offline')

        self.fake.name = unavailable
        self.assertEqual([r['action'] for r in self.confirm('backfill')], ['unconfirmed'] * len(ids))
        self.assertEqual(reads, sorted(ids)[:2])
        del self.fake.name
        self.confirm('backfill')
        self.assertEqual(self.fake.writes, [(tid, f'{n:02d} 同名') for n, tid in enumerate(sorted(ids), 1)])
