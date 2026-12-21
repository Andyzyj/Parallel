"""Personal work belongs to the board, even when Codex sources disappear."""
from concurrent.futures import ProcessPoolExecutor
import json
import multiprocessing
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from uuid import UUID, uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / '本机联动'))
from work import Conflict, read_work, update_work


def task(**changes):
    return dict(op='task', title='校对字幕', status='todo', due='', notes='', entry='',
                projectId='', codexProjectId='', threadIds=[]) | changes


def competing_save(name):
    try:
        return update_work(dict(op='project', name=name, threadIds=[], revision=0),
                           dict(threads=[], projects=[]))['id']
    except Conflict:
        return None


class Work(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        env = patch.dict(os.environ, CODEX_HOME=str(self.home))
        env.start()
        self.addCleanup(env.stop)
        self.folder = self.home / 'parallel-board'
        self.path = self.folder / 'work.json'
        self.codex, self.a, self.b = [str(uuid4()) for _ in range(3)]
        self.board = dict(projects=[dict(id=self.codex, name='不复制源名称'), dict(id='unassigned')],
                          threads=[dict(id=self.a, projectId=self.codex, title='不复制会话内容'),
                                   dict(id=self.b, projectId='unassigned')])
        self.revision = 0

    def save(self, **fields):
        result = update_work(dict(revision=self.revision, **fields), self.board)
        self.revision += 1
        self.assertEqual(result['work']['revision'], self.revision)
        self.assertEqual(result['work'], read_work())
        self.assertEqual(str(UUID(result['id'])), result['id'])
        if 'id' in fields:
            self.assertEqual(result['id'], fields['id'])
        return result['id']

    def test_empty_read_and_private_storage(self):
        self.assertEqual(read_work(), dict(revision=0, tasks=[], projects=[]))
        self.assertFalse(self.folder.exists())
        self.board = dict(projects=[], threads=[])
        tid = self.save(**task())
        self.assertEqual(self.folder.stat().st_mode & 0o777, 0o700)
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(read_work()['tasks'][0]['log'], [])
        self.save(op='deleteTask', id=tid)
        self.assertEqual(read_work(), dict(revision=2, tasks=[], projects=[]))

    def test_personal_project_and_codex_task_have_independent_links(self):
        before = json.dumps(self.board)
        pid = self.save(op='project', name='  剪辑  ', threadIds=[self.a, self.b])
        self.assertEqual(read_work()['projects'], [dict(id=pid, name='剪辑', threadIds=[self.a, self.b])])
        fields = task(codexProjectId=self.codex, threadIds=[self.b], entry='初剪',
                      notes='备注\n第二行', due='2028-02-29')
        with patch('time.time_ns', return_value=1_800_000_000_123_000_000):
            tid = self.save(**fields)
        self.save(op='project', id=pid, name='短片', threadIds=[self.a], codexProjectIds=[self.codex])
        fields.update(id=tid, projectId=pid, status='doing', entry='已核对')
        self.save(**fields)
        self.save(**dict(fields, status='waiting', entry=''))
        row = read_work()['tasks'][0]
        self.assertEqual(row['createdAt'], 1_800_000_000_123)
        self.assertGreaterEqual(row['updatedAt'], row['createdAt'])
        self.assertEqual(row['status'], 'waiting')
        self.assertEqual((row['title'], row['due'], row['notes']), ('校对字幕', '2028-02-29', '备注\n第二行'))
        self.assertEqual(row['projectId'], pid)
        self.assertEqual([e['text'] for e in row['log']], ['初剪', '已核对'])
        self.assertEqual(row['log'][0]['at'], row['createdAt'])
        self.assertLessEqual(row['log'][1]['at'], row['updatedAt'])
        self.save(op='deleteProject', id=pid)
        saved = read_work()
        self.assertEqual(saved['projects'], [])
        self.assertEqual(saved['tasks'], [dict(row, projectId='', updatedAt=saved['tasks'][0]['updatedAt'])])
        self.assertEqual(saved['tasks'][0]['threadIds'], [self.b])
        self.assertEqual(saved['tasks'][0]['codexProjectId'], self.codex)
        self.assertEqual(json.dumps(self.board), before)
        self.assertNotIn('不复制', json.dumps(saved, ensure_ascii=False))

    def test_legacy_project_and_older_edits_preserve_independent_links(self):
        pid, empty = str(uuid4()), str(uuid4())
        self.board['projects'].append(dict(id=empty, name='无会话'))
        project = dict(id=pid, name='剪辑', threadIds=[self.b])
        original = dict(revision=7, projects=[project], tasks=[])
        raw = json.dumps(original, ensure_ascii=False, separators=(',', ':')).encode()
        self.folder.mkdir(mode=0o700)
        self.path.write_bytes(raw)
        self.path.chmod(0o600)
        self.assertEqual(read_work(), original)
        self.assertEqual(self.path.read_bytes(), raw)

        self.revision = 7
        sources = [empty, self.codex]
        self.save(op='project', **project, codexProjectIds=sources)
        self.assertEqual(read_work()['projects'], [dict(project, codexProjectIds=sources)])
        self.save(op='project', id=pid, name='新名称', threadIds=[self.b, self.a])
        self.assertEqual(read_work()['projects'][0]['codexProjectIds'], sources)
        self.save(op='project', **project, codexProjectIds=[])
        self.assertEqual(read_work()['projects'], [project])

    def test_missing_sources_can_only_be_retained_or_unlinked_by_their_owner(self):
        project = dict(op='project', name='剪辑', threadIds=[self.a], codexProjectIds=[self.codex])
        fields = task(codexProjectId=self.codex, threadIds=[self.b])
        project['id'] = self.save(**project)
        fields['id'] = self.save(**fields)
        self.board = dict(projects=[], threads=[])
        self.save(**dict(project, name='成片'))
        self.save(**dict(fields, status='done'))
        self.assertEqual(read_work()['projects'][0]['codexProjectIds'], [self.codex])
        for bad in (dict(project, threadIds=[self.b]), dict(fields, threadIds=[self.a]),
                    dict(op='project', name='新项目', threadIds=[], codexProjectIds=[self.codex]),
                    task(codexProjectId=self.codex), task(threadIds=[self.b])):
            with self.assertRaises(ValueError):
                self.save(**bad)
        self.save(**dict(project, threadIds=[], codexProjectIds=[]))
        self.save(**dict(fields, threadIds=[], codexProjectId=''))
        for bad in (dict(project, threadIds=[]), dict(project, codexProjectIds=[]), fields):
            with self.assertRaises(ValueError):
                self.save(**bad)

    def test_create_project_inside_followup_is_one_change(self):
        fields = task(newProjectName='  动画交付 ', threadIds=[self.a], codexProjectId=self.codex)
        self.save(**fields)
        saved = read_work()
        self.assertEqual(saved['revision'], 1)
        self.assertEqual(saved['projects'], [
            dict(id=saved['tasks'][0]['projectId'], name='动画交付', threadIds=[])])
        for bad in (fields, task(newProjectName=' '),
                    task(newProjectName='其他', projectId=saved['projects'][0]['id']),
                    task(newProjectName='其他', codexProjectId=str(uuid4()))):
            with self.assertRaises(ValueError):
                self.save(**bad)
            self.assertEqual(read_work(), saved)

    def test_followup_can_also_link_the_new_project_to_the_whole_source(self):
        fields = task(codexProjectId=self.codex, newProjectName='剪辑', linkNewProject=True)
        tid = self.save(**fields)
        saved = read_work()
        self.assertEqual(saved['revision'], 1)
        self.assertEqual(saved['projects'], [dict(id=saved['tasks'][0]['projectId'],
                                                 name='剪辑', threadIds=[], codexProjectIds=[self.codex])])
        self.assertEqual(saved['tasks'][0]['codexProjectId'], self.codex)
        self.assertEqual(saved['tasks'][0]['threadIds'], [])
        for bad in (task(linkNewProject=True, codexProjectId=self.codex),
                    task(linkNewProject=True, newProjectName='另一个'),
                    dict(fields, newProjectName='另一个', linkNewProject=1)):
            with self.assertRaises(ValueError):
                self.save(**bad)
        self.board['projects'] = []
        with self.assertRaises(ValueError):
            self.save(**dict(fields, id=tid, newProjectName='已不可见'))
        self.assertEqual(read_work(), saved)

    def test_stale_edits_cannot_duplicate_progress_or_undo_deletes(self):
        fields = task(entry='完成')
        tid = self.save(**fields)
        with self.assertRaises(Conflict):
            update_work(dict(fields, revision=0, id=tid), self.board)
        self.assertEqual(len(read_work()['tasks'][0]['log']), 1)
        self.save(op='deleteTask', id=tid)
        with self.assertRaises(Conflict):
            update_work(dict(fields, revision=1, id=tid), self.board)
        with self.assertRaises(ValueError):
            self.save(**dict(fields, id=tid))
        self.assertEqual(read_work()['tasks'], [])

    def test_two_processes_cannot_both_save_the_same_revision(self):
        ctx = multiprocessing.get_context('spawn')
        with ProcessPoolExecutor(2, mp_context=ctx, initializer=ctx.Barrier(2).wait, initargs=(10,)) as pool:
            results = list(pool.map(competing_save, ('音乐', '展品')))
        saved = read_work()
        self.assertEqual(saved['revision'], 1)
        self.assertEqual(len(saved['projects']), 1)
        self.assertCountEqual(results, [None, saved['projects'][0]['id']])

    def test_validation_is_strict_and_does_not_mutate_saved_work(self):
        project = dict(op='project', name='Demo', threadIds=[])
        pid = self.save(**project)
        other = self.save(**dict(project, name='其他'))
        ids = [str(uuid4()) for _ in range(101)]
        self.board['threads'].extend(dict(id=t) for t in ids)
        self.save(**task(title='字' * 160, notes='字' * 4000, entry='字' * 2000, threadIds=ids[:100]))
        before = self.path.read_bytes()
        bad = [
            None, [], {}, dict(op=[], revision=3), dict(op='unknown'),
            dict(project, name='  '), dict(project, name='字' * 81), dict(project, name=' demo '),
            dict(project, id=other), dict(project, id=None), dict(project, threadIds=[self.a, self.a]),
            dict(op='deleteProject'), dict(op='deleteTask', id=pid), dict(op='deleteProject', id=pid, log=[]),
            task(revision=True), task(revision=3.0), task(title='\t'), task(title='字' * 161),
            task(title='\ud800'), task(notes='\0'), task(notes='字' * 4001), task(notes=False),
            task(entry='字' * 2001), task(entry={}), task(log=[]), task(status='active'), task(status=[]),
            task(due='2025-02-29'), task(due='20281231'), task(due='2028-W05-3'), task(due='隐私内容'),
            task(due=0), task(codexProjectId='unassigned'), task(codexProjectId=str(uuid4())),
            task(projectId=self.codex), task(threadIds=ids), task(threadIds=[[self.a]]),
            task(threadIds=[self.a, self.a]), task(threadIds=[str(uuid4())]), task(threadIds=None),
            task(codexProjectIds=[]), dict(op='deleteProject', id=pid, codexProjectIds=[]),
        ]
        for sources in (None, False, self.codex, {}, [None], [[self.codex]], ['unassigned'],
                        [self.codex, self.codex], [self.codex, self.codex.upper()], [self.codex, pid]):
            bad.append(dict(project, id=pid, codexProjectIds=sources))
        bad.extend({k: v for k, v in task().items() if k != key} for key in task())
        for fields in bad:
            with self.subTest(request=str(fields)[:80]):
                body = dict(revision=self.revision) | fields if isinstance(fields, dict) else fields
                with self.assertRaises(ValueError) as exc:
                    update_work(body, self.board)
                self.assertNotIn('隐私内容', str(exc.exception))
        self.assertEqual(self.path.read_bytes(), before)

    def test_damaged_records_are_not_reset_or_overwritten(self):
        self.save(**task(entry='旧记录'))
        saved = read_work()
        row = saved['tasks'][0]
        corrupt = [b'{', b'\xff', b'{"revision":1,"revision":1,"projects":[],"tasks":[]}',
                   json.dumps(dict(saved, revision=True)).encode(),
                   json.dumps(dict(saved, extra=1)).encode(),
                   json.dumps(dict(saved, tasks=[row, row])).encode()]
        for changes in [dict(log=None), dict(log=[dict(at=0, text='x')]),
                        dict(projectId=str(uuid4())), dict(status=''), dict(notes='\udfff')]:
            corrupt.append(json.dumps(dict(saved, tasks=[row | changes])).encode())
        for sources in (None, ['unassigned'], [self.codex, self.codex.upper()]):
            project = dict(id=str(uuid4()), name='剪辑', threadIds=[], codexProjectIds=sources)
            corrupt.append(json.dumps(dict(saved, projects=[project])).encode())
        for raw in corrupt:
            self.path.write_bytes(raw)
            with self.assertRaises(OSError):
                read_work()
            with self.assertRaises(OSError):
                self.save(**task())
            self.assertEqual(self.path.read_bytes(), raw)

    def test_unsafe_files_and_links_are_not_followed_or_replaced(self):
        self.save(**task())
        before = self.path.read_bytes()
        for path, mode in ((self.path, 0o600), (self.folder, 0o700)):
            path.chmod(mode | 0o044)
            with self.assertRaises(PermissionError):
                read_work()
            with self.assertRaises(PermissionError):
                self.save(**task())
            path.chmod(mode)
        sibling = self.home / 'other'
        self.path.rename(sibling)
        for link in (self.path.symlink_to, lambda src: os.link(src, self.path)):
            link(sibling)
            with self.assertRaises(PermissionError):
                read_work()
            with self.assertRaises(PermissionError):
                self.save(**task())
            self.path.unlink()
        self.assertEqual(sibling.read_bytes(), before)
        sibling.rename(self.path)
        lock = self.folder / 'work.lock'
        lock.unlink()
        os.mkfifo(lock, 0o600)
        with self.assertRaises(PermissionError):
            self.save(**task())

    def test_failed_atomic_write_preserves_previous_revision(self):
        self.save(**task())
        before = self.path.read_bytes()
        files = set(self.folder.iterdir())
        with patch('os.replace', side_effect=OSError), self.assertRaises(OSError):
            self.save(**task(entry='无法保存'))
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(set(self.folder.iterdir()), files)
        self.save(**task(entry='重试'))


if __name__ == '__main__':
    unittest.main()
