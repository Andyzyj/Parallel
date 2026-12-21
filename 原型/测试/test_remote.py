"""Remote catalogues share no writable identity with the local board."""
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4
import zlib

from test_catalog import sql
from test_work_api import bridge, request, codex_catalog

A, B = 'remote-control:env_a', 'remote-control:env_b'
NOW = 1770000000000
KEY = (b'1/0/_dk_https://chatgpt.com https://chatgpt.com '
       b'https://chatgpt.com/backend-api/codex/remote/control/clients/cli_test/environments?limit=100')


def directory_entry(rows, key=KEY, digest=True):
    def footer(data, flags, length):
        return struct.pack('<QIII4x', 0xf4fa6f45970d41d8, flags, zlib.crc32(data), length)

    header = struct.pack('<QII8x', 0xfcfb6d1ba7725c30, 5, len(key))
    body = json.dumps({'items': rows}).encode()
    meta = b'other response metadata'
    return (header + key + body + footer(body, 1, 0) + meta + (bytes(32) if digest else b'')
            + footer(meta, 3 if digest else 1, len(meta)))


class RemoteTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name).resolve()
        env = patch.dict(os.environ, CODEX_HOME=str(self.home))
        env.start()
        self.addCleanup(env.stop)
        self.db = self.home / 'sqlite/codex.db'
        self.db.parent.mkdir()
        self.settings = self.home / '.codex-global-state.sqlite'
        sql(self.settings, 'CREATE TABLE settings(scope,key PRIMARY KEY,value)')
        sql(self.db, 'CREATE TABLE local_thread_catalog_hosts(host_id PRIMARY KEY,host_kind)')
        sql(self.db, '''CREATE TABLE local_thread_catalog(host_id,thread_id,display_title,cwd,
            source_updated_at,missing_candidate,project_id,source_kind,thread_source, PRIMARY KEY(host_id,thread_id))''')
        sql(self.db, 'CREATE TABLE local_thread_catalog_scan_entries(host_id,thread_id,removed)')
        sql(self.db, 'CREATE TABLE active_chat_turns(thread_id,observed_at_ms)')
        for host, kind in [(A, 'remote-control'), (B, 'remote-control'), ('other', 'chatgpt'), ('local', 'local')]:
            sql(self.db, 'INSERT INTO local_thread_catalog_hosts VALUES(?,?)', host, kind)
        self.a = self.add(A)
        self.b = self.add(B)
        self.logs = self.home/'logs'
        self.file = self.logs/'2026/02/02/codex-desktop-test-1-t0-i1-000000-0.log'
        self.file.parent.mkdir(parents=True)

    def add(self, host, path=r'F:\private\项目', title='远程', stamp=NOW, tid=None, pid=None):
        key = tid or str(uuid4())
        sql(self.db, "INSERT INTO local_thread_catalog VALUES(?,?,?,?,?,0,?,'vscode',NULL)",
            host, key, title, path, stamp/1000, pid)
        return key

    def signal(self, message, when=NOW):
        dt = datetime.fromtimestamp(when / 1000, timezone.utc).isoformat(timespec='milliseconds')
        with self.file.open('a') as log:
            log.write(dt[:-6]+'Z info '+message+'\n')

    def edge(self, host, state, when=NOW):
        self.signal('[electron-message-handler] remote_connections.connection_state_changed '
                    f'appServerVersion=undefined error=null hostId={host} progress=null state={state}', when)

    def read(self, now=NOW):
        from remote import RemoteCatalog
        if not hasattr(self, 'source'):
            self.source = RemoteCatalog(self.home, log_root=self.logs)
        result = self.source.read(now)
        self.assertFalse(result['warning'])
        return result['devices']

    def test_isolated_nonlocal_rows_removed_missing_sources_and_privacy(self):
        self.add('other')
        self.add('local')
        self.add(A, tid=self.b)
        hidden = self.add(A)
        sql(self.db, 'INSERT INTO local_thread_catalog_scan_entries VALUES(?,?,1)', A, hidden)
        for column, value in [('missing_candidate', 1), ('source_kind', 'exec'), ('thread_source', 'subAgent')]:
            sql(self.db, f'UPDATE local_thread_catalog SET {column}=? WHERE thread_id=?', value, self.add(B))
        devices = self.read()
        self.assertEqual([len(d['threads']) for d in devices], [2, 1])
        self.assertNotEqual(devices[0]['id'], devices[1]['id'])
        self.assertNotEqual(devices[0]['projects'][0]['id'], devices[1]['projects'][0]['id'])
        self.assertEqual({t['status'] for d in devices for t in d['threads']}, {'unknown'})
        self.assertEqual(devices[0]['threads'][0]['updatedAt'], NOW)
        for value in ['private', A, B, 'cwd', 'hostId']:
            self.assertNotIn(value, json.dumps(devices))

    def test_windows_directory_identity_and_explicit_projects(self):
        self.add(A, r'f:/PRIVATE/项目/', '同一目录')
        self.add(A, r'E:\private\项目', '另一目录')
        pid = str(uuid4())
        self.add(A, pid=pid)
        self.add(A, 'E:\\other\\目录', pid=pid)
        self.add(A, path=None)
        self.add(A, path='C:\\Users\\someone')
        self.add(A, path='F:\\')
        self.add(A, path='C:\\Users\\someone\\Documents\\Codex\\2026-02-02\\auto-chat')
        first, second = self.read()
        self.assertEqual(sorted(g['source'] for g in first['projects']),
                         ['directory', 'directory', 'project', 'unassigned'])
        self.assertEqual(len(set(g['name'] for g in first['projects'])), 4)
        self.assertNotIn('someone', json.dumps(first))
        self.assertEqual(len(second['projects']), 1)
        self.assertEqual(len(first['threads']), 9)

    def test_computer_names_follow_device_not_order_or_drive(self):
        from remote import RemoteCatalog
        self.source = RemoteCatalog(self.home, cache_root=self.home)
        cache = self.home/'123456789abcdef0_0'
        rows = [dict(env_id='env_b', host_name='Studio', display_name='Office', online=True),
                dict(env_id='unpaired', host_name='Hidden'),
                dict(env_id='env_a', host_name=' Studio ', display_name='Studio')]
        cache.write_bytes(directory_entry(rows))
        first = self.read()
        self.assertNotEqual(first[0]['name'], first[1]['name'])
        self.assertTrue(all(d['name'].startswith('Studio · ') for d in first))
        self.assertEqual([d['alias'] for d in first], ['', 'Office'])
        self.assertEqual(first[1]['connection'], 'cached')
        self.assertNotIn('Hidden', json.dumps(first))
        rows[0]['host_name'] = 'Lab'
        cache.write_bytes(directory_entry(rows[::-1], digest=False))
        renamed = self.read(NOW + 6000)
        self.assertEqual([d['name'] for d in renamed], ['Studio', 'Lab'])
        for old, new in zip(first, renamed):
            self.assertEqual(dict(old, name=new['name']), new)
            self.assertNotIn('env_', json.dumps(new))
        cache.write_bytes(b'partial')
        self.assertEqual(self.read(NOW + 12000), renamed)
        cache.unlink()
        self.assertEqual(self.read(NOW + 60000), renamed)

    def test_missing_or_invalid_device_list_is_nonfatal(self):
        from remote import RemoteCatalog
        self.source = RemoteCatalog(self.home, cache_root=self.home)
        rows = [dict(env_id='env_a', host_name='Wrong')]
        (self.home/'1111111111111111_0').write_bytes(directory_entry(rows, KEY.replace(b'chatgpt.com', b'example.org')))
        (self.home/'2222222222222222_0').write_bytes(directory_entry(rows).replace(b'Wrong', b'Other'))
        (self.home/'other').write_bytes(directory_entry(rows))
        (self.home/'3333333333333333_0').symlink_to(self.home/'other')
        with patch('remote_names._decode', side_effect=AssertionError):
            a, b = self.read()
        self.assertTrue(a['name'].startswith('远端设备 · '))
        self.assertNotEqual(a['name'], b['name'])
        (self.home/'4444444444444444_0').write_bytes(directory_entry([
            dict(env_id='env_b', host_name='Bad\nName', display_name='Office')]))
        devices = self.read(NOW + 35000)
        self.assertEqual(devices[0], a)
        self.assertEqual(devices[1]['name'], 'Office')

    def test_status_updates_expiry_disconnect_and_refresh(self):
        self.edge(A, 'connected')
        self.edge(B, 'error')
        sql(self.db, 'INSERT INTO active_chat_turns VALUES(?,?)', self.a, NOW)
        first, second = self.read()
        self.assertEqual((first['connection'], first['threads'][0]['status']), ('live','running'))
        self.assertEqual(second['connection'], 'offline')
        self.assertIsNone(second['syncedAt'])
        self.edge(A, 'disconnected', NOW+1000)
        first = self.read(NOW+1001)[0]
        self.assertEqual(first['connection'], 'offline')
        self.assertEqual(first['threads'][0]['status'], 'unknown')
        self.assertEqual(first['syncedAt'], NOW)
        self.edge(A, 'connected', NOW+2000)
        self.assertEqual(self.read(NOW+3000)[0]['threads'][0]['status'], 'unknown')
        self.assertEqual(self.read(NOW+600000)[0]['connection'], 'cached')

    def test_no_cross_host_status_and_no_stale_activity(self):
        self.edge(A, 'connected')
        self.edge(B, 'connected')
        self.add(B, tid=self.a)
        sql(self.db, 'INSERT INTO active_chat_turns VALUES(?,?)', self.a, NOW)
        sql(self.db, 'INSERT INTO active_chat_turns VALUES(?,?)', self.b, NOW-300000)
        for device in self.read():
            self.assertTrue(all(t['status']=='unknown' for t in device['threads']))

    def test_summary_is_host_qualified_and_not_a_heartbeat(self):
        self.edge(A, 'connected', NOW-5000)
        def replace(host, stamp, runtime):
            entry = dict(conversationId=self.a, hostId=host, updatedAt=stamp, threadRuntimeStatus=runtime)
            sql(self.settings, "INSERT OR REPLACE INTO settings VALUES('profile',?,?)",
                'remote-thread-summaries-v3:'+A, json.dumps([entry]))
            return self.read()[0]['threads'][0]['status']
        self.assertEqual(replace(B, NOW, {'type':'idle'}), 'unknown')
        self.assertEqual(replace(A, NOW-500000, {'type':'active'}), 'unknown')
        self.assertEqual(replace(A, NOW, {'type':'active','activeFlags':['waitingOnApproval']}), 'waiting')
        sql(self.db, 'INSERT INTO active_chat_turns VALUES(?,?)', self.a, NOW+1000)
        self.assertEqual(self.read(NOW+1000)[0]['threads'][0]['status'], 'waiting')
        self.assertEqual(replace(A, NOW, {'type':'idle'}), 'idle')
        self.assertEqual(replace(A, NOW, {'type':'notLoaded'}), 'unknown')

    def test_latest_project_rename_beats_stale_alias_and_directory(self):
        pid = str(uuid4())
        older = self.add(A, stamp=NOW-2000, pid=pid)
        self.add(A, path='E:/another/path', pid=pid)
        entries = [dict(conversationId=tid, hostId=A, updatedAt=at, projectId=pid, projectName=label)
                   for tid, at, label in [(self.a, NOW, '新名称'), (older, NOW-2000, '旧名称')]]
        sql(self.settings, "INSERT INTO settings VALUES('profile',?,?)",
            'remote-thread-summaries-v3:'+A, json.dumps(entries))
        first, _ = self.read()
        self.assertEqual([p['name'] for p in first['projects']], ['新名称'])

    def test_new_turn_preserves_explicit_project_without_reusing_old_status(self):
        pid = str(uuid4())
        entry = dict(conversationId=self.a, hostId=A, updatedAt=NOW, projectId=pid,
                     projectName='共享项目', threadRuntimeStatus=dict(type='idle'))
        sql(self.settings, "INSERT INTO settings VALUES('profile',?,?)",
            'remote-thread-summaries-v3:'+A, json.dumps([entry]))
        original = self.read()[0]
        self.assertEqual(original['threads'][0]['status'], 'idle')
        sql(self.db, 'UPDATE local_thread_catalog SET source_updated_at=? WHERE thread_id=?',
            NOW/1000 + 10, self.a)
        updated = self.read(NOW + 10000)[0]
        self.assertEqual(updated['threads'][0]['status'], 'unknown')
        self.assertEqual(updated['projects'], original['projects'])
        sql(self.db, 'UPDATE local_thread_catalog SET project_id=? WHERE thread_id=?', str(uuid4()), self.a)
        moved = self.read(NOW + 11000)[0]
        self.assertNotEqual(moved['projects'][0]['id'], original['projects'][0]['id'])

    def test_event_before_catalog_and_late_identity_collision(self):
        tid = str(uuid4())
        ident = json.dumps(['a', 'b', A, tid, str(uuid4())], separators=(',', ':'))
        self.signal('[desktop-notifications] show notification actionCount=0 kind=turn-complete notificationId=turn-'+ident)
        self.signal('[host-app-server-manager] maybe_resume_success latestTurnStatus=interrupted '
                    f'threadId={self.a} vmEvent=thread_resumed')
        self.assertEqual(self.read()[0]['threads'][0]['status'], 'interrupted')
        self.add(A, tid=tid)
        self.add(B, tid=self.a)
        first, second = self.read(NOW+1000)
        self.assertEqual(sorted(t['status'] for t in first['threads']), ['completed','unknown'])
        self.assertTrue(all(t['status']=='unknown' for t in second['threads']))

    def test_terminal_state_overrides_notification_and_newer_work_invalidates_it(self):
        ident = json.dumps(['a', 'b', A, self.a, str(uuid4())], separators=(',', ':'))
        self.signal('[desktop-notifications] show notification actionCount=0 kind=turn-complete notificationId=turn-'+ident)
        self.assertEqual(self.read()[0]['threads'][0]['status'], 'completed')
        self.signal('[host-app-server-manager] maybe_resume_success latestTurnStatus=interrupted '
                    f'threadId={self.a} vmEvent=thread_resumed', NOW+3000)
        self.assertEqual(self.read(NOW+4000)[0]['threads'][0]['status'], 'interrupted')
        sql(self.db, 'UPDATE local_thread_catalog SET source_updated_at=? WHERE thread_id=?',
            NOW/1000+30, self.a)
        self.assertEqual(self.read(NOW+30000)[0]['threads'][0]['status'], 'unknown')

    def test_failure_retains_only_cached_readonly_rows(self):
        self.edge(A, 'connected')
        self.read()
        self.db.write_bytes(b'bad')
        data = self.source.read(NOW+1000)
        self.assertTrue(data['warning'])
        self.assertEqual([d['connection'] for d in data['devices']], ['cached','cached'])
        self.db.unlink()
        self.assertEqual(self.source.read(NOW+2000)['devices'], [])

    @patch('server.snapshot', side_effect=codex_catalog)
    @patch('server.subprocess.run')
    def test_http_remote_data_and_local_write_isolation(self, run, snapshot):
        with bridge() as app:
            code, tag, board = request(app, 'GET', '/api/board')
            self.assertEqual(code, 200)
            self.assertEqual(board['threads'], codex_catalog()['threads'])
            self.assertEqual(len(board['remote']['devices']), 2)
            self.assertEqual(request(app, 'GET', '/api/board', **{'If-None-Match':tag})[0], 304)
            sql(self.db, "UPDATE local_thread_catalog SET display_title='新标题' WHERE thread_id=?", self.a)
            code, _, newer = request(app, 'GET', '/api/board', **{'If-None-Match':tag})
            self.assertEqual(code, 200)
            dev = newer['remote']['devices'][0]
            self.assertEqual(dev['threads'][0]['title'], '新标题')
            self.assertEqual(request(app, 'POST', '/api/open', {'id':self.a})[0], 404)
            self.assertEqual(request(app, 'POST', '/api/preferences', {'id':self.a,'note':'x'})[0], 400)
            self.assertEqual(request(app, 'POST', '/api/numbering', dict(op='enable',projectId=dev['projects'][0]['id']))[0], 400)
            self.assertEqual(request(app, 'POST', '/api/connections', {'url':'other'})[0], 400)
            self.assertEqual(request(app, 'POST', '/api/connections', {}, **{'X-Board-Key':'bad'})[0], 403)
            run.assert_not_called()
            with patch('server.sys.platform','darwin'):
                self.assertEqual(request(app, 'POST', '/api/connections', {})[0], 200)
            self.assertEqual(run.call_args.args[0], ['/usr/bin/open','codex://settings/connections/devices'])
