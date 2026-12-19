#!/usr/bin/env python3
import argparse
import errno
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shlex
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from typing import NamedTuple


EVENTS = ('UserPromptSubmit', 'PermissionRequest', 'Stop', 'Interrupt')
FILES = ('scripts/digest.py', 'scripts/capture.py', 'SKILL.md')
RECEIVER = 'scripts/receive'
POLICY = 'agents/openai.yaml'
POLICY_CONTENT = b'policy:\n  allow_implicit_invocation: false\n'
MODES = ('python', 'native')
SOURCE = Path(__file__).resolve().parent / 'parallel-board'
UID = os.getuid()


class Conflict(Exception):
    pass


class Snapshot(NamedTuple):
    data: bytes
    stamp: tuple


def stamp(info):
    return (info.st_dev, info.st_ino, info.st_size, info.st_mode,
            info.st_mtime_ns, info.st_ctime_ns)


def directory(path, create=False, private=False):
    if create:
        path.mkdir(mode=0o700, exist_ok=True)
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != UID or info.st_mode & 0o022
            or private and stat.S_IMODE(info.st_mode) != 0o700):
        raise Conflict(f'目录不是当前用户控制的安全目录：{path}')
    return True


def read_file(path):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, 'rb') as handle:
        info = os.fstat(handle.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or info.st_uid != UID or info.st_mode & 0o022):
            raise Conflict(f'文件不是当前用户控制的安全文件：{path}')
        data = handle.read()
        if stamp(path.lstat()) != stamp(info):
            raise Conflict(f'读取期间文件发生变化，请重试：{path}')
        return Snapshot(data, stamp(info))


def current_matches(path, expected):
    if read_file(path) != expected:
        raise Conflict(f'文件正在由其他程序修改，请重试：{path}')


def sync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def change_file(path, expected, data, mode=0o600):
    if data is None:
        if expected is not None:
            current_matches(path, expected)
            path.unlink()
            sync_directory(path.parent)
        return
    if (expected is not None and expected.data == data
            and stat.S_IMODE(expected.stamp[3]) == mode):
        current_matches(path, expected)
        return
    fd, name = tempfile.mkstemp(prefix=f'.parallel-board-{path.name}.', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as handle:
            os.fchmod(handle.fileno(), mode)
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        current_matches(path, expected)
        os.replace(name, path)
        sync_directory(path.parent)
    finally:
        Path(name).unlink(missing_ok=True)


def unique_object(pairs):
    values = dict(pairs)
    if len(values) != len(pairs):
        raise ValueError('重复键')
    return values


def invalid_constant(_value):
    raise ValueError('无效数值')


def finite_float(value):
    result = float(value)
    if not math.isfinite(result):
        raise ValueError('无效数值')
    return result


def parse_object(snapshot, name):
    if snapshot is None:
        return {}
    try:
        value = json.loads(snapshot.data, object_pairs_hook=unique_object,
                           parse_constant=invalid_constant, parse_float=finite_float)
    except (ValueError, RecursionError):
        raise Conflict(f'{name} 无法作为 JSON 配置读取') from None
    if not isinstance(value, dict):
        raise Conflict(f'{name} 必须是 JSON 对象')
    return value


def encode(value):
    return (json.dumps(value, ensure_ascii=False, indent=2) + '\n').encode('utf-8', 'backslashreplace')


def fingerprint(data):
    return hashlib.sha256(data).hexdigest()



def validated_receiver(receiver):
    expected_header = b'\xcf\xfa\xed\xfe\x0c\x00\x00\x01'
    executable = b'\x02\x00\x00\x00'
    if (receiver is None or stat.S_IMODE(receiver.stamp[3]) != 0o700
            or len(receiver.data) < 32 or not receiver.data.startswith(expected_header)
            or receiver.data[12:16] != executable):
        raise Conflict('原生安装源须为权限 0700 的 ARM64 Mach-O 可执行文件')
    # Verify the snapshot itself so a concurrent source edit cannot change the installed bytes.
    with tempfile.TemporaryDirectory(prefix='parallel-board-verify-') as folder:
        executable_path = Path(folder) / 'receive'
        executable_path.write_bytes(receiver.data)
        executable_path.chmod(0o700)
        try:
            result = subprocess.run(['/usr/bin/codesign', '--verify', '--strict', str(executable_path)],
                                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL, timeout=5, check=False)
        except subprocess.TimeoutExpired:
            raise Conflict('原生接收器签名验证超时') from None
        if result.returncode != 0:
            raise Conflict('原生接收器签名无法通过校验')
    return receiver


class Installation:
    def __init__(self, home):
        home = Path(os.path.abspath(home.expanduser()))
        self.home = home.parent.resolve() / home.name
        self.data_dir = self.home / 'parallel-board'
        self.hooks_path = self.home / 'hooks.json'
        self.manifest_path = self.data_dir / 'install.json'
        self.skill_parent = self.home / 'skills'
        self.skill_path = self.skill_parent / 'parallel-board'
        self.command = '/usr/bin/python3 -I -S -B ' + shlex.quote(
            str(self.skill_path / 'scripts/capture.py'))
        self.native_command = shlex.quote(str(self.skill_path / RECEIVER))
        self.group = self.command_group(self.command)
        self.native_group = self.command_group(self.native_command)

    @staticmethod
    def command_group(command):
        return {'hooks': [{'type': 'command', 'command': command, 'async': True, 'timeout': 2}]}

    def groups_for(self, mode):
        return {event: (self.native_group if mode == 'native' and event != 'Stop' else self.group)
                for event in EVENTS}

    def prepare(self, create):
        if not directory(self.home, create):
            return False
        return directory(self.data_dir, create, private=True)

    def lock(self):
        fd = os.open(self.data_dir / 'install.lock',
                     os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        handle = os.fdopen(fd, 'rb+')
        try:
            info = os.fstat(handle.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                    or info.st_uid != UID or stat.S_IMODE(info.st_mode) != 0o600):
                raise Conflict('安装锁文件的所有者或权限不安全')
            fcntl.flock(handle, fcntl.LOCK_EX)
        except BaseException:
            handle.close()
            raise
        return handle

    def hook_maps(self, snapshot, modes=()):
        document = parse_object(snapshot, 'hooks.json')
        hooks = document.get('hooks', {})
        if not isinstance(hooks, dict):
            raise Conflict('hooks.json 的 hooks 字段必须是对象')
        registered = {}
        commands = (self.command, self.native_command)
        for event in EVENTS:
            allowed = [self.groups_for(mode)[event] for mode in modes]
            groups = hooks.get(event, [])
            if not isinstance(groups, list):
                raise Conflict(f'{event} 的钩子组必须是数组')
            for index, group in enumerate(groups):
                if (not isinstance(group, dict) or not isinstance(group.get('hooks'), list)
                        or any(not isinstance(item, dict) for item in group['hooks'])):
                    raise Conflict(f'{event} 含无法安全合并的钩子组')
                if any(item.get('command') in commands for item in group['hooks']):
                    if (event in registered or not any(json.dumps(group, sort_keys=True)
                            == json.dumps(candidate, sort_keys=True) for candidate in allowed)):
                        raise Conflict(f'{event} 已有同名或人工修改的看板钩子，请先核对配置')
                    registered[event] = index, group
        return document, hooks, registered

    def read_manifest(self):
        snapshot = read_file(self.manifest_path)
        manifest = parse_object(snapshot, '安装清单')
        if snapshot is None:
            return snapshot, manifest, None
        hashes = manifest.get('files')
        backup = manifest.get('backup')
        installed_at = manifest.get('installedAtMs')
        version = manifest.get('version')
        if (version not in (1, 2) or manifest.get('command') != self.command
                or type(installed_at) is not int or installed_at <= 0
                or not isinstance(hashes, dict) or not set(FILES) <= set(hashes)
                or set(hashes) - set(FILES) - ({POLICY, RECEIVER} if version == 2 else {POLICY})
                or POLICY in hashes and hashes[POLICY] != [fingerprint(POLICY_CONTENT)]
                or any(not isinstance(items, list) or not 1 <= len(items) <= 2
                       or any(not isinstance(item, str) or not re.fullmatch(r'[0-9a-f]{64}', item)
                              for item in items) for items in hashes.values())
                or backup is not None and (not isinstance(backup, str)
                                           or not re.fullmatch(r'hooks-before-[0-9a-f]{32}\.json', backup))):
            raise Conflict('安装清单损坏或来自其他安装位置')
        if version == 2:
            mode = manifest.get('mode')
            modes = manifest.get('hookModes')
            if (manifest.get('nativeCommand') != self.native_command or mode not in MODES
                    or not isinstance(modes, list) or not 1 <= len(modes) <= 2
                    or any(item not in MODES for item in modes) or mode not in modes
                    or mode == 'native' and RECEIVER not in hashes
                    or len(modes) == 2 and modes[0] == modes[1]):
                raise Conflict('接收器安装清单损坏')
        original = read_file(self.data_dir / backup) if backup is not None else None
        if (None if original is None else fingerprint(original.data)) != manifest.get('originalHash'):
            raise Conflict('原始钩子配置备份缺失或已改变')
        if backup is not None and original is None:
            raise Conflict('原始钩子配置备份缺失')
        return snapshot, manifest, original

    @staticmethod
    def hook_modes(manifest):
        return tuple(manifest.get('hookModes', ('python',))) if manifest else ()

    def installed_files(self, manifest, include_receiver=False, include_policy=False):
        directory(self.skill_parent)
        present = directory(self.skill_path, private=True)
        if present and not manifest:
            raise Conflict('已有同名技能目录，自动安装不会接管该目录')
        directory(self.skill_path / 'scripts', private=True)
        hashes = manifest.get('files', {})
        names = list(FILES)
        if RECEIVER in hashes or include_receiver:
            names.append(RECEIVER)
        if POLICY in hashes or include_policy:
            directory(self.skill_path / 'agents', private=True)
            names.append(POLICY)
        copies = {name: read_file(self.skill_path / name) for name in names}
        for name, copy in copies.items():
            if copy is not None and fingerprint(copy.data) not in hashes.get(name, []):
                raise Conflict(f'已安装文件发生更改，请先核对：{name}')
        return copies

    def install(self, requested_mode=None):
        manifest_file, manifest, _original = self.read_manifest()
        mode = requested_mode or manifest.get('mode', 'python')
        prior_modes = self.hook_modes(manifest)
        modes = list(dict.fromkeys([mode, *prior_modes]))
        current = read_file(self.hooks_path)
        document, hooks, registered = self.hook_maps(current, prior_modes)
        directory(SOURCE)
        directory(SOURCE / 'scripts')
        directory(SOURCE / 'agents')
        policy_source = read_file(SOURCE / POLICY)
        if policy_source is not None and policy_source.data != POLICY_CONTENT:
            raise Conflict('技能的 agents/openai.yaml 只允许配置关闭隐式调用')
        install_policy = policy_source is not None or POLICY in manifest.get('files', {})
        copies = self.installed_files(manifest, include_receiver=(mode == 'native'),
                                      include_policy=install_policy)
        source = {name: read_file(SOURCE / name) for name in FILES}
        if any(copy is None or not copy.data for copy in source.values()):
            raise Conflict('安装源缺少技能文件')
        if mode == 'native':
            receiver = copies[RECEIVER] if requested_mode is None else None
            if receiver is None:
                receiver = read_file(SOURCE / RECEIVER)
                if (requested_mode is None and (receiver is None or fingerprint(receiver.data)
                        not in manifest['files'].get(RECEIVER, []))):
                    raise Conflict('上次待安装的接收器无法恢复，请检查安装源并显式选择 --native')
            source[RECEIVER] = validated_receiver(receiver)

        next_hooks = current.data if current is not None else None
        for event, group in self.groups_for(mode).items():
            if event not in registered:
                hooks.setdefault(event, []).append(group)
            else:
                index, _previous = registered[event]
                hooks[event][index] = group
        if (len(registered) < len(EVENTS)
                or any(hooks[event][index] != previous
                       for event, (index, previous) in registered.items())):
            document['hooks'] = hooks
            next_hooks = encode(document)

        if not manifest:
            backup = None
            if current is not None:
                backup = f'hooks-before-{uuid.uuid4().hex}.json'
                change_file(self.data_dir / backup, None, current.data)
            manifest = {'version': 1, 'command': self.command, 'backup': backup,
                        'installedAtMs': time.time_ns() // 1_000_000,
                        'originalHash': None if current is None else fingerprint(current.data)}
        wanted = {name: [fingerprint(copy.data)] for name, copy in source.items()}
        if install_policy:
            wanted[POLICY] = [fingerprint(POLICY_CONTENT)]
        if 'native' in modes:
            manifest.update(version=2, mode=mode, hookModes=modes, nativeCommand=self.native_command)
        # Keep both command sets and file versions recoverable until publication finishes.
        manifest['files'] = {name: list(dict.fromkeys(
            wanted.get(name, []) + ([fingerprint(copy.data)] if copy is not None else [])))
            for name, copy in copies.items() if name in wanted or copy is not None}
        change_file(self.manifest_path, manifest_file, encode(manifest))
        manifest_file = read_file(self.manifest_path)
        directory(self.skill_parent, create=True)
        directory(self.skill_path, create=True, private=True)
        directory(self.skill_path / 'scripts', create=True, private=True)
        for name in FILES:
            change_file(self.skill_path / name, copies[name], source[name].data)
        if install_policy:
            directory(self.skill_path / 'agents', create=True, private=True)
            change_file(self.skill_path / POLICY, copies[POLICY], POLICY_CONTENT)
        if mode == 'native':
            change_file(self.skill_path / RECEIVER, copies[RECEIVER], source[RECEIVER].data, mode=0o700)
        change_file(self.hooks_path, current, next_hooks)
        if mode == 'python':
            if RECEIVER in copies:
                change_file(self.skill_path / RECEIVER, copies[RECEIVER], None)
            manifest.update(version=1)
            for key in ('mode', 'hookModes', 'nativeCommand'):
                manifest.pop(key, None)
        else:
            manifest['hookModes'] = [mode]
        manifest['files'] = wanted
        change_file(self.manifest_path, manifest_file, encode(manifest))

    def uninstall(self):
        manifest_file, manifest, original = self.read_manifest()
        if not manifest:
            return
        current = read_file(self.hooks_path)
        document, hooks, registered = self.hook_maps(current, self.hook_modes(manifest))
        copies = self.installed_files(manifest)
        baseline, baseline_hooks, _registered = self.hook_maps(original)
        if registered:
            expected = parse_object(original, '原始钩子配置')
            expected_hooks = expected.setdefault('hooks', {})
            for event, (_index, group) in registered.items():
                expected_hooks.setdefault(event, []).append(group)
            if len(registered) == len(EVENTS) and current.data == encode(expected):
                data = None if original is None else original.data
            else:
                for event, (index, _group) in registered.items():
                    del hooks[event][index]
                    if not hooks[event] and event not in baseline_hooks:
                        del hooks[event]
                if not hooks and 'hooks' not in baseline:
                    del document['hooks']
                data = encode(document)
            change_file(self.hooks_path, current, data)
        else:
            current_matches(self.hooks_path, current)
        for name, copy in copies.items():
            change_file(self.skill_path / name, copy, None)
        folders = [self.skill_path / 'scripts', self.skill_path]
        if POLICY in copies:
            folders.insert(0, self.skill_path / 'agents')
        for path in folders:
            try:
                path.rmdir()
            except OSError as exc:
                if exc.errno not in (errno.ENOENT, errno.ENOTEMPTY, errno.EEXIST):
                    raise
        change_file(self.manifest_path, manifest_file, None)

    def status(self):
        _snapshot, manifest, _original = self.read_manifest()
        if not manifest:
            return 'not-installed', [], None
        _document, _hooks, registered = self.hook_maps(
            read_file(self.hooks_path), self.hook_modes(manifest))
        mode = manifest.get('mode', 'python')
        wanted = self.groups_for(mode)
        copies = self.installed_files(manifest)
        complete = (self.hook_modes(manifest) == (mode,) and len(registered) == len(EVENTS)
                    and all(copies.values())
                    and (POLICY not in copies or stat.S_IMODE(copies[POLICY].stamp[3]) == 0o600)
                    and all(group == wanted[event] for event, (_index, group) in registered.items())
                    and (mode == 'python' or stat.S_IMODE(copies[RECEIVER].stamp[3]) == 0o700))
        return ('installed' if complete else 'incomplete'), list(registered), mode


def main():
    parser = argparse.ArgumentParser(description='管理本机 Codex 任务看板自动同步')
    parser.add_argument('action', choices=('install', 'uninstall', 'status'))
    parser.add_argument('--home', type=Path, default=Path.home() / '.codex')
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--native', dest='mode', action='store_const', const='native')
    mode.add_argument('--python', dest='mode', action='store_const', const='python')
    args = parser.parse_args()
    if args.mode and args.action != 'install':
        parser.error('--native 和 --python 仅用于 install')
    installation = Installation(args.home)
    try:
        prepared = installation.prepare(create=args.action == 'install')
        if args.action == 'status':
            state, events, selected_mode = installation.status() if prepared else ('not-installed', [], None)
            print(json.dumps({'state': state, 'configuredEvents': events,
                              'expectedEvents': EVENTS, 'mode': selected_mode}, ensure_ascii=False))
        elif prepared:
            with installation.lock():
                if args.action == 'install':
                    installation.install(args.mode)
                else:
                    installation.uninstall()
            print('已写入任务看板技能与钩子配置' if args.action == 'install' else '已撤回任务看板技能与钩子配置')
    except (OSError, Conflict) as exc:
        print(f'任务看板配置未能完成：{exc}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
