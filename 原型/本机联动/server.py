"""Temporary loopback bridge for the local Codex board."""

import argparse
import hashlib
import json
import os
import threading
import time
import selectors
import socket
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import re
import secrets
import subprocess
import sys

from codex_meta import snapshot
from remote import RemoteCatalog
from appserver import ServerError
from number_service import NumberService
from numbering import StalePreview
from progress import (progress, mark_seen, _home, preferences, save_preference,
                      ERRORS)
from work import Conflict, read_work, update_work


BOARD_FILE = Path(__file__).resolve().parent.parent / "任务看板.html"
THREAD_ID = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
    re.IGNORECASE | re.ASCII,
)
MAX_BODY_BYTES = 1024
MAX_WORK_BYTES = 64 * 1024


def json_bytes(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def unique_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate JSON member")
    return result


def open_codex(url):
    subprocess.run(
        ["/usr/bin/open", url],
        check=True,
        timeout=5,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def dispatch_thread(thread_id):
    open_codex(f"codex://threads/{thread_id}")


def signature():
    home = _home()
    folder = home/'parallel-board'
    dbs = [home/'.codex-global-state.sqlite', home/'sqlite/codex.db', folder/'progress.sqlite3',
           folder/'thread-numbers/numbers.sqlite']
    dbs.extend(home.glob('state_*.sqlite'))
    dbs.extend(home.glob('thread_history_*.sqlite'))
    paths = [home/'hooks.json', folder, folder/'install.json', folder/'seen.json',
             folder/'preferences.json', folder/'work.json', folder/'published.json', folder/'backlog',
             home/'skills/parallel-board/SKILL.md',
             home/'skills/parallel-board/scripts/capture.py', home/'skills/parallel-board/scripts/digest.py',
             home/'skills/parallel-board/scripts/receive']
    for db in sorted(dbs):
        paths.extend((db, db.with_name(db.name+'-wal')))
    stamp = []
    for path in paths:
        try:
            st = path.lstat()
            stamp.append((path, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns))
        except FileNotFoundError:
            pass
    return stamp


class BoardServer(ThreadingHTTPServer):
    def __init__(self):
        super().__init__(("127.0.0.1", 0), BoardHandler)
        self.authority = f"127.0.0.1:{self.server_port}"
        self.origin = f"http://{self.authority}"
        self.token = secrets.token_urlsafe(32)
        self.native = False
        self.lock = threading.Lock()
        self.cache = self.stamp = None
        self.detach = None
        self.clients = 0
        self.done = threading.Event()
        self.wake, self.notify = socket.socketpair()
        self.numbers = NumberService(_home())
        self.remote = RemoteCatalog(_home())
        self.last_remote = None
        self.remote_due = 0

    def serve_forever(self, poll_interval=None):
        self.numbers.status()
        # An explicit wakeup avoids the HTTPServer's timer when the app is idle.
        with selectors.DefaultSelector() as sel:
            sel.register(self, selectors.EVENT_READ)
            sel.register(self.wake, selectors.EVENT_READ)
            while not self.done.is_set():
                for key, _ in sel.select():
                    if key.fileobj is self.wake or self.done.is_set():
                        return
                    self._handle_request_noblock()

    def shutdown(self):
        self.done.set()
        self.numbers.close()
        try:
            self.notify.send(b'x')
        except OSError:
            pass

    def server_close(self):
        if hasattr(self, 'numbers'):
            self.numbers.close()
        if getattr(self, 'detach', None):
            self.detach.cancel()
        if hasattr(self, 'wake'):
            self.wake.close()
            self.notify.close()
        super().server_close()

    def session(self, detach=False, delta=0):
        if self.native:
            return
        with self.lock:
            if delta > 0 and self.clients >= 8:
                return False
            self.clients += delta
            if self.detach:
                self.detach.cancel()
                self.detach = None
            if detach and not self.clients:
                self.detach = threading.Timer(15, self.shutdown)
                self.detach.daemon = True
                self.detach.start()
            return True

    def read_board(self):
        with self.lock:
            stamp = signature(), self.numbers.failed
            now = time.monotonic()
            unchanged = self.cache and self.stamp == stamp and now < self.expires
            if unchanged and now < self.remote_due:
                return self.cache
            remote = self.remote.read(int(time.time() * 1000))
            self.remote_due = now + 2
            if unchanged and remote == self.last_remote:
                return self.cache
            retry = []
            try:
                board = snapshot()
                board["automatic"] = progress(board["threads"], retry, board)
            except ERRORS:
                board = {"projects": [], "threads": [], "warnings": ["暂时无法读取本机 Codex。"],
                         "automatic": {"status": "error", "issues": [], "events": []}}
            try:
                board["work"] = read_work()
            except ERRORS:
                board["work"] = None
                board["workError"] = "无法读取个人任务，请检查本机数据文件和权限。"
            board["numbering"] = self.numbers.status()
            board["remote"] = remote
            try:
                board["preferences"] = preferences()
            except ERRORS:
                board["automatic"]["issues"].append("无法读取本机标记或偏好。")
            body = json_bytes(board)
            etag = f'"{hashlib.sha256(body).hexdigest()}"'
            retry_soon = (board["warnings"] or board["automatic"]["issues"] or "workError" in board
                          or board["numbering"].get("unavailable"))
            self.expires = now + (2 if retry_soon else 120)
            if retry:
                self.expires = min(self.expires, now + max(0, min(retry) / 1000 - time.time()))
            self.stamp = stamp if stamp == (signature(), self.numbers.failed) else None
            self.cache = body, etag
            self.last_remote = remote
            return self.cache

    def handle_error(self, request, client_address):
        # Disconnects and malformed requests should never print request details.
        pass


class BoardHandler(BaseHTTPRequestHandler):
    timeout = 5

    def log_message(self, format, *args):
        pass

    def send_error(self, code, message=None, explain=None):
        self.issue(code, "请求无效或操作不受支持。")

    def reply(self, code, body=b"", content_type="application/json; charset=utf-8", etag=None):
        self.close_connection = True
        self.send_response_only(code)
        self.send_header("Connection", "close")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy", "frame-ancestors 'none'")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        if etag is not None:
            self.send_header("ETag", etag)
            if not self.server.native:
                self.send_header("X-Board-Lifetime", "tab")
        if code != 304:
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD" and body:
            self.wfile.write(body)

    def issue(self, code, message):
        self.reply(code, json_bytes({"error": message}))

    def allowed(self, *, api, write=False):
        if self.headers.get_all("Host") != [self.server.authority]:
            self.issue(403, "只能从本机联动地址访问。")
            return False
        origins = self.headers.get_all("Origin", [])
        if (write or origins) and origins != [self.server.origin]:
            self.issue(403, "只允许当前看板发起请求。")
            return False
        sites = self.headers.get_all("Sec-Fetch-Site", [])
        if sites and sites not in (["same-origin"], ["none"]):
            self.issue(403, "只允许当前看板发起请求。")
            return False
        if api:
            keys = self.headers.get_all("X-Board-Key", [])
            if len(keys) != 1 or not secrets.compare_digest(keys[0].encode(), self.server.token.encode()):
                self.issue(403, "本机联动凭证无效，请使用启动链接。")
                return False
        return True

    def do_GET(self):
        if not self.allowed(api=self.path != "/"):
            return
        if self.path == "/":
            try:
                body = BOARD_FILE.read_bytes()
            except OSError:
                self.issue(503, "看板页面缺失，请重新打开完整的应用。")
                return
            self.reply(200, body, "text/html; charset=utf-8")
            return
        if self.path == "/api/window" and not self.server.native:
            if not self.server.session(delta=1):
                self.issue(429, "打开的窗口过多。")
                return
            try:
                # This connection stays silent until the browser releases it.
                # A killed browser cannot be relied on to deliver pagehide.
                self.close_connection = True
                self.send_response_only(200)
                self.send_header("Connection", "close")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Cross-Origin-Resource-Policy", "same-origin")
                self.end_headers()
                self.wfile.write(b"1")
                self.connection.settimeout(None)
                self.connection.recv(1)
            finally:
                self.server.session(True, -1)
            return
        if self.path != "/api/board":
            self.issue(404, "没有此接口。")
            return
        try:
            body, etag = self.server.read_board()
        except Exception:
            self.issue(503, "暂时无法读取本机 Codex，请稍后重试。")
            return
        labels = {
            part.strip().removeprefix("W/")
            for value in self.headers.get_all("If-None-Match", [])
            for part in value.split(",")
        }
        if etag in labels or "*" in labels:
            self.reply(304, etag=etag)
        else:
            self.reply(200, body, etag=etag)

    def read_object(self):
        types = self.headers.get_all("Content-Type", [])
        if len(types) != 1 or types[0].split(";", 1)[0].strip().lower() != "application/json":
            self.issue(415, "请发送 JSON 对象。")
            return None
        if self.headers.get_all("Transfer-Encoding"):
            self.issue(400, "请求正文格式无效。")
            return None
        lengths = self.headers.get_all("Content-Length", [])
        if not lengths:
            self.issue(411, "请求缺少正文长度。")
            return None
        if len(lengths) != 1 or not re.fullmatch(r"[0-9]+", lengths[0]):
            self.issue(400, "请求正文长度无效。")
            return None
        limit = MAX_WORK_BYTES if self.path == "/api/work" else MAX_BODY_BYTES
        if len(lengths[0]) > len(str(limit)) or int(lengths[0]) > limit:
            self.issue(413, "请求正文过长。")
            return None
        try:
            length = int(lengths[0])
            raw = self.rfile.read(length)
            body = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_object)
            if len(raw) == length and isinstance(body, dict):
                return body
        except (ValueError, RecursionError, TimeoutError):
            pass
        self.issue(400, "请求正文格式无效。")
        return None

    def do_POST(self):
        if not self.allowed(api=True, write=True):
            return
        if self.path not in ("/api/open", "/api/connections", "/api/stop", "/api/seen", "/api/preferences",
                             "/api/work", "/api/numbering", "/api/detach"):
            self.issue(404, "没有此接口。")
            return
        body = self.read_object()
        if body is None:
            return
        if self.path == "/api/connections":
            if body:
                self.issue(400, "连接设置不接受额外参数。")
                return
            if sys.platform != "darwin":
                self.issue(501, "请在 Codex 设置中打开连接。")
                return
            try:
                open_codex("codex://settings/connections/devices")
            except (OSError, subprocess.SubprocessError):
                self.issue(502, "无法打开 Codex，请在桌面端设置中检查连接。")
            else:
                self.reply(200, json_bytes({"ok": True}))
            return
        if self.path == "/api/numbering":
            try:
                saved = self.server.numbers.command(body)
            except StalePreview:
                self.issue(409, "会话或编号状态已变化，请重新预览。")
            except ValueError:
                self.issue(400, "请刷新并选择有效的本机 Codex 项目。")
            except ServerError:
                self.issue(503, "无法连接 Codex，请检查桌面版是否可用。")
            except Exception:
                self.issue(503, "无法核对会话编号，请检查本机目录和权限后重试。")
            else:
                self.reply(200, json_bytes(saved))
            return
        if self.path == "/api/work":
            try:
                catalog = (json.loads(self.server.read_board()[0])
                           if body.get("codexProjectId") or body.get("codexProjectIds") or body.get("threadIds")
                           else {"projects": [], "threads": []})
                saved = update_work(body, catalog)
            except Conflict:
                self.issue(409, "个人任务已在其他窗口更改，请重新打开后再保存。")
            except ValueError as exc:
                self.issue(400, str(exc))
            except Exception:
                self.issue(503, "无法保存个人任务，请检查本机数据文件和权限。")
            else:
                self.reply(200, json_bytes(saved))
            return
        if self.path == "/api/preferences":
            try:
                saved = save_preference(body, json.loads(self.server.read_board()[0])["threads"] if "id" in body else [])
            except ValueError:
                self.issue(400, "无法保存，请检查标记内容或重新选择会话。")
                return
            except Exception:
                self.issue(503, "无法保存本机标记或偏好。")
                return
            self.reply(200, json_bytes(saved))
            return
        if self.path == "/api/detach":
            if body:
                self.issue(400, "参数无效。")
                return
            self.server.session(True)
            self.reply(200, json_bytes({"ok": True}))
            return
        if self.path == "/api/stop":
            if body:
                self.issue(400, "关闭请求需使用空对象。")
                return
            try:
                self.reply(200, json_bytes({"ok": True}))
            finally:
                self.server.shutdown()
            return
        if self.path == "/api/seen":
            if body.keys() != {"ids"}:
                self.issue(400, "请指定已查看的记录。")
                return
            try:
                mark_seen(body["ids"], json.loads(self.server.read_board()[0])["automatic"]["events"])
            except ValueError:
                self.issue(400, "记录已改变，请刷新看板。")
                return
            except Exception:
                self.issue(503, "无法保存本机已读记录。")
                return
            self.reply(200, json_bytes({"ok": True}))
            return
        thread_id = body.get("id")
        if body.keys() != {"id"} or not isinstance(thread_id, str) or not THREAD_ID.fullmatch(thread_id):
            self.issue(400, "会话标识无效。")
            return
        try:
            current = json.loads(self.server.read_board()[0])
            visible = any(thread["id"] == thread_id for thread in current["threads"])
        except Exception:
            self.issue(503, "暂时无法读取本机 Codex，请稍后重试。")
            return
        if not visible:
            self.issue(404, "当前找不到该本机会话，请刷新看板。")
            return
        if sys.platform != "darwin":
            self.issue(501, "当前系统不支持打开 Codex 会话。")
            return
        try:
            dispatch_thread(thread_id)
        except (OSError, subprocess.SubprocessError):
            self.issue(502, "系统无法打开 Codex 会话。")
            return
        self.reply(200, json_bytes({"ok": True}))


def main():
    parser = argparse.ArgumentParser(description="启动本机 Codex 看板。")
    parser.add_argument("--watch-stdin", action="store_true", help="随启动器退出")
    parser.add_argument("--no-browser", action="store_true", help="只显示链接，不自动打开浏览器")
    args = parser.parse_args()
    with BoardServer() as server:
        url = f"{server.origin}/#{server.token}"
        server.native = args.watch_stdin
        if args.watch_stdin:
            def watch_parent():
                try:
                    while os.read(0, 1):
                        pass
                finally:
                    server.shutdown()
            threading.Thread(target=watch_parent, daemon=True).start()
        print(f"在浏览器打开 {url}", flush=True)
        print("按 Ctrl+C 或使用页面的关闭按钮结束本机联动。", flush=True)
        try:
            if not args.no_browser:
                try:
                    subprocess.run(
                        ["/usr/bin/open", url],
                        check=True,
                        timeout=5,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                    server.session(True)
                except (OSError, subprocess.SubprocessError):
                    print("请手动打开上面的链接。", flush=True)
            server.serve_forever()
        except KeyboardInterrupt:
            pass
    print("本机联动已关闭。", flush=True)


if __name__ == "__main__":
    main()
