"""Observe host connections and explicit turn events from the desktop's diagnostics."""
from datetime import datetime, timedelta, timezone
import os
import re
import stat


# Connection events are transitions, not a heartbeat. An old open connection
# is no stronger evidence of current reachability than an old disconnect.
CONNECTION_TTL = 5 * 60_000
ACTIVE_TTL = 120_000
_MAX_LOG = 10 * 1024 * 1024
_EDGE = b'info [electron-message-handler] remote_connections.connection_state_changed '
_RESUME = b'info [host-app-server-manager] maybe_resume_success '
_NOTICE = b'info [desktop-notifications] show notification '
_CONNECTION = re.compile(rb' hostId=(remote-control:[\w.-]+) progress=[^ ]+ (?:\w+=[^ ]+ )*state=(connected|connecting|disconnected|error)$')
_TURN = re.compile(rb' latestTurnStatus=(completed|interrupted|failed|inProgress) .*?\bthreadId=([0-9a-f-]{36}) .*\bvmEvent=thread_resumed\b')
_NOTIFICATION = re.compile(rb' kind=(turn-complete|question|approval) notificationId=[\w-]+\["[^"]*","[^"]*","(remote-control:[\w.-]+)","([0-9a-f-]{36})",')
_STATES = {'completed':'completed', 'interrupted':'interrupted', 'failed':'error', 'inProgress':'running',
           'turn-complete':'completed', 'question':'waiting', 'approval':'waiting'}


class Signals:
    def __init__(self, root):
        self.root = root
        self.membership = None
        self.offsets = {}
        self.connections = {}
        self.last_connected = {}
        self.events = {}

    def _recent(self, now):
        if self.root is None:
            return []
        utc = datetime.fromtimestamp(now/1000, timezone.utc)
        files = []
        for when in (utc, utc - timedelta(days=1)):
            directory = self.root / when.strftime('%Y/%m/%d')
            daily = []
            for path in directory.glob('codex-desktop-*-t0-*.log'):
                try:
                    info = path.lstat()
                except OSError:
                    continue
                if info.st_uid == os.getuid() and stat.S_ISREG(info.st_mode) and info.st_size:
                    daily.append((info.st_mtime_ns, path))
            # Logs rotate independently for the desktop and its renderer.
            # Reserve space for the previous day across the UTC boundary.
            files.extend(path for _, path in sorted(daily, reverse=True)[:4])
        return files

    def _read(self, path, now, hosts, unique):
        with open(path, 'rb', opener=lambda p, flags: os.open(p, flags | os.O_NOFOLLOW | os.O_NONBLOCK)) as stream:
            st = os.fstat(stream.fileno())
            if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
                return
            key = st.st_dev, st.st_ino
            offset = self.offsets.get(key, 0)
            if st.st_size < offset:
                offset = 0
            stream.seek(max(offset, st.st_size - _MAX_LOG))
            chunk = stream.read(st.st_size - stream.tell())
            end = chunk.rfind(b'\n') + 1
            self.offsets[key] = stream.tell() - len(chunk) + end
            for line in chunk[:end].splitlines():
                if len(line) > 8192 or not line.startswith((_EDGE, _RESUME, _NOTICE), 25):
                    continue
                try:
                    timestamp = int(datetime.strptime(line[:24].decode('ascii'),
                                    '%Y-%m-%dT%H:%M:%S.%fZ').replace(tzinfo=timezone.utc).timestamp()*1000)
                except ValueError:
                    continue
                if timestamp > now+2000 or timestamp < now-86_400_000:
                    continue
                if line.startswith(_EDGE, 25):
                    edge = _CONNECTION.search(line)
                    if not edge:
                        continue
                    host, state = (v.decode('ascii') for v in edge.groups())
                    if host not in hosts:
                        continue
                    if state == 'connected':
                        self.last_connected[host] = max(timestamp, self.last_connected.get(host, 0))
                    if timestamp >= self.connections.get(host, (0,))[0]:
                        self.connections[host] = timestamp, state
                    continue
                if line.startswith(_RESUME, 25):
                    match = _TURN.search(line)
                    if not match:
                        continue
                    kind, tid = (v.decode('ascii') for v in match.groups())
                    host = unique.get(tid)
                    if not host:
                        continue
                else:
                    match = _NOTIFICATION.search(line)
                    if not match:
                        continue
                    kind, host, tid = (v.decode('ascii') for v in match.groups())
                    if tid not in hosts.get(host, ()):
                        continue
                if timestamp >= self.events.get((host, tid), (0,))[0]:
                    self.events[host, tid] = timestamp, _STATES[kind]
            return key

    def poll(self, now, hosts, unique):
        # Notifications can precede catalog inserts, and an unqualified
        # thread ID may stop being unique as another host comes online.
        membership = ({host: frozenset(rows) for host, rows in hosts.items()}, unique)
        if membership != self.membership:
            self.membership = membership
            self.offsets.clear()
            self.events.clear()
        if not hosts:
            self.last_connected.clear()
            self.connections.clear()
            return
        active = set()
        for path in self._recent(now):
            try:
                active.add(self._read(path, now, hosts, unique))
            except OSError:
                continue
        self.offsets = {key: pos for key, pos in self.offsets.items() if key in active}
        self.events = {key: event for key, event in self.events.items()
                       if key[1] in hosts.get(key[0], ()) and event[0] >= now-86_400_000}
        for table in (self.last_connected, self.connections):
            for host in table.keys() - hosts.keys():
                del table[host]

    def connection(self, host, now):
        when, state = self.connections.get(host, (0, ''))
        if not when or now - when > CONNECTION_TTL:
            return 'cached'
        return 'live' if state == 'connected' else 'offline'
