"""Names from the Codex desktop app's cached list of paired environments."""
import ctypes
import json
import os
import re
import stat
import struct
import zlib


_KEY = re.compile(
    rb'(?:\d+/\d+/(?:_dk_https://chatgpt\.com https://chatgpt\.com )?)?'
    rb'https://chatgpt\.com/backend-api/(?:codex|wham)/remote/control/clients/'
    rb'cli_[A-Za-z0-9_-]{1,100}/environments(?:\?limit=\d+)?')
_HEADER = bytes.fromhex('305c72a71b6dfbfc05000000')
_EOF = struct.Struct('<QIII4x')
_LIMIT = 512 * 1024


def _decode(body):
    if body.lstrip().startswith(b'{'):
        return json.loads(body)
    if body.startswith(b'\x1f\x8b'):
        reader = zlib.decompressobj(31)
        value = reader.decompress(body, _LIMIT)
        if reader.eof:
            return json.loads(value)
        return None
    # Codex normally caches this response as Brotli. macOS provides the decoder.
    decode = ctypes.CDLL('/usr/lib/libcompression.dylib').compression_decode_buffer
    decode.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_void_p,
                       ctypes.c_size_t, ctypes.c_void_p, ctypes.c_int]
    decode.restype = ctypes.c_size_t
    buf = ctypes.create_string_buffer(_LIMIT)
    length = decode(buf, len(buf), body, len(body), None, 0xB02)
    if 0 < length < len(buf):
        return json.loads(buf.raw[:length])


def _footer(fd, pos):
    if pos < 0:
        raise ValueError
    magic, flags, checksum, length = _EOF.unpack(os.pread(fd, _EOF.size, pos))
    if magic != 0xf4fa6f45970d41d8 or flags & ~3:
        raise ValueError
    return flags, checksum, length


def _directory(path):
    # Chromium Simple Cache v5 stores the body before the response metadata.
    # Only read the body after matching the exact device-list key.
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or not 160 <= info.st_size <= 2 * _LIMIT):
            return None
        header = os.pread(fd, 24, 0)
        if not header.startswith(_HEADER):
            return None
        size, = struct.unpack_from('<I', header, 12)
        if not 80 <= size <= 320 or not _KEY.fullmatch(os.pread(fd, size, 24)):
            return None
        flags, _, length = _footer(fd, info.st_size - _EOF.size)
        start = 24 + size
        end = info.st_size - 2 * _EOF.size - length - (32 if flags & 2 else 0)
        if not 0 < end - start <= _LIMIT:
            return None
        flags, checksum, _ = _footer(fd, end)
        body = os.pread(fd, end - start, start)
        if (len(body) != end - start or (flags & 1 and zlib.crc32(body) != checksum)
                or os.fstat(fd).st_mtime_ns != info.st_mtime_ns):
            return None
        data = _decode(body)
        if isinstance(data, dict) and isinstance(data.get('items'), list):
            return info.st_mtime_ns, data['items']
    finally:
        os.close(fd)


def _name(value):
    if isinstance(value, str) and value.isprintable() and len(value) <= 128:
        return value.strip()
    return ''


class DeviceNames:
    def __init__(self, root):
        self.root = root
        self.files = set()
        self.known = {}
        self.next_scan = 0

    def _candidates(self, now):
        if now >= self.next_scan:
            self.next_scan = now + (300000 if self.files else 30000)
            with os.scandir(self.root) as entries:
                for entry in entries:
                    if re.fullmatch('[a-f0-9]{16}_0', entry.name) and entry.is_file(follow_symlinks=False):
                        yield entry.path
        else:
            yield from tuple(self.files)

    def read(self, now, hosts):
        if self.root is None:
            return {}
        try:
            for path in self._candidates(now):
                try:
                    record = _directory(path)
                except (OSError, ValueError, RecursionError, struct.error, zlib.error, AttributeError):
                    record = None
                if not record:
                    if path in self.files:
                        self.files.remove(path)
                        self.next_scan = min(self.next_scan, now + 30000)
                    continue
                self.files.add(path)
                modified, items = record
                for row in items:
                    if not isinstance(row, dict) or not isinstance(row.get('env_id'), str):
                        continue
                    host = 'remote-control:' + row['env_id']
                    if host not in hosts or modified < self.known.get(host, (0,))[0]:
                        continue
                    alias = _name(row.get('display_name')) or _name(row.get('name'))
                    name = _name(row.get('host_name')) or alias
                    if name:
                        self.known[host] = (modified, name, alias if alias != name else '')
        except OSError:
            pass
        self.known = {host: value for host, value in self.known.items() if host in hosts}
        return {host: value[1:] for host, value in self.known.items()}
