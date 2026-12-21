"""Private, short-lived stdio connection to the local Codex app server."""
import json
import os
from pathlib import Path
import select
import subprocess
import time


class ServerError(RuntimeError):
    pass


class RequestRejected(ServerError):
    pass


def desktop_cli():
    for base in (Path('/Applications'), Path.home() / 'Applications'):
        for rel in ('ChatGPT.app/Contents/Resources/codex-cli/bin/codex',
                    'Codex.app/Contents/Resources/codex-cli/bin/codex',
                    'Codex.app/Contents/Resources/codex'):
            exe = base / rel
            if exe.is_file() and os.access(exe, os.X_OK):
                return exe
    raise ServerError('找不到桌面端配套的 Codex 程序，已停止写入。')


class AppServer:
    def __init__(self, home, stopped=None):
        self.home = home.resolve()
        self.stopped = stopped
        self.process = None
        self.buffer = b''
        self.serial = 0

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    def close(self):
        p, self.process = self.process, None
        self.buffer = b''
        if p is None:
            return
        try:
            p.stdin.close()
            try:
                p.wait(timeout=1.5)
            except subprocess.TimeoutExpired:
                p.terminate()
                try:
                    p.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    p.kill()
                    p.wait()
        finally:
            p.stdout.close()

    def _start(self):
        if self.stopped and self.stopped():
            raise RequestRejected('本机联动已结束。')
        if self.process is not None:
            return
        env = dict(HOME=str(Path.home()), CODEX_HOME=str(self.home),
                   LANG='en_US.UTF-8', PATH='/usr/bin:/bin:/usr/sbin:/sbin')
        self.process = subprocess.Popen(
            [str(desktop_cli()), 'app-server', '--stdio'], stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, cwd=Path.home(),
            bufsize=0, env=env, start_new_session=True)
        try:
            hello = self._request('initialize', {
                'clientInfo': {'name': 'parallel_board', 'title': 'Parallel 会话编号',
                               'version': '1.8.0'}, 'capabilities': {}})
            if not hello.get('codexHome') or Path(hello['codexHome']).resolve() != self.home:
                raise ServerError('Codex 数据目录不匹配，已停止写入。')
            self._send({'method': 'initialized', 'params': {}})
        except RequestRejected as error:
            self.close()
            raise ServerError('Codex 服务未能初始化。') from error
        except BaseException:
            self.close()
            raise

    def _send(self, obj):
        raw = (json.dumps(obj, ensure_ascii=False) + '\n').encode()
        if self.process.stdin.write(raw) != len(raw):
            raise ServerError('发送给 Codex 的请求不完整。')

    def _request(self, method, params):
        if self.stopped and self.stopped():
            raise RequestRejected('本机联动已结束。')
        self.serial += 1
        self._send({'id': self.serial, 'method': method, 'params': params})
        until = time.monotonic() + 12
        while time.monotonic() < until:
            if b'\n' not in self.buffer:
                remaining = max(0, until - time.monotonic())
                if not select.select([self.process.stdout], [], [], remaining)[0]:
                    break
                chunk = os.read(self.process.stdout.fileno(), 65536)
                if not chunk or len(self.buffer) + len(chunk) > 8_388_608:
                    raise ServerError('Codex 连接中断或响应过大。')
                self.buffer += chunk
                continue
            line, self.buffer = self.buffer.split(b'\n', 1)
            msg = json.loads(line)
            if 'method' in msg or msg.get('id') != self.serial:
                continue
            if 'error' in msg:
                raise RequestRejected('Codex 拒绝请求 ' + method)
            if not isinstance(msg.get('result'), dict):
                raise ServerError('Codex 返回未知结果。')
            return msg['result']
        raise ServerError('Codex 响应超时。')

    def name(self, thread):
        self._start()
        data = self._request('thread/read', {
            'threadId': thread.id, 'includeTurns': False}).get('thread') or {}
        if (data.get('id') != thread.id or data.get('parentThreadId') or
                data.get('ephemeral') or data.get('createdAt') != thread.created_ms // 1000):
            raise RequestRejected('会话身份或创建时间不一致，已跳过。')
        return data.get('name')

    def rename(self, thread, title):
        self._start()
        self._request('thread/name/set', {'threadId': thread.id, 'name': title})
