#!/bin/zsh
set -euo pipefail
refresh=0
if [[ "${1:-}" == --refresh ]]; then
  refresh=1
  shift
fi
target="${1:-${0:A:h:h}}/Parallel.app"
target=${target:a}
if [[ "$refresh" = 1 ]]; then
  [[ $# = 0 && -d "$target" && ! -L "$target" && ! -L "$target/Contents" ]]
  /usr/bin/codesign --verify --deep -R='identifier "local.parallel.codexboard"' "$target"
elif [[ -e "$target" || -L "$target" ]]; then
  print -u2 '已存在 Parallel.app，请选择空的输出目录。'
  exit 1
fi
cd -- "${0:A:h}"
work=$(/usr/bin/mktemp -d /tmp/parallel-build.XXXXXXXX)
trap '/bin/rm -rf -- "$work"' EXIT
export TMPDIR=$work
app=$work/Parallel.app
mkdir -p "$app/Contents/MacOS" "$app/Contents/Resources" "$work/Parallel.iconset"
flags=(-swift-version 6 -target "$(/usr/bin/uname -m)-apple-macos13.0" -module-cache-path "$work/cache" -O)
/usr/bin/swiftc "${flags[@]}" Parallel.swift main.swift -o "$app/Contents/MacOS/Parallel"
/usr/bin/swiftc "${flags[@]}" Icon.swift -o "$work/draw"
"$work/draw" "$work/Parallel.iconset"
/usr/bin/iconutil -c icns "$work/Parallel.iconset" -o "$app/Contents/Resources/Parallel.icns"
/bin/cp -X Info.plist "$app/Contents/Info.plist"
/bin/cp -X ../任务看板.html "$app/Contents/Resources/"
/bin/mkdir "$app/Contents/Resources/本机联动"
/bin/cp -X ../本机联动/{server,codex_meta,desktop_seen,progress,work,appserver,numbering,number_service,remote,remote_names,remote_signals}.py "$app/Contents/Resources/本机联动/"
/bin/mkdir -p "$app/Contents/Resources/自动同步/parallel-board/scripts"
/bin/cp -X ../自动同步/parallel-board/scripts/digest.py "$app/Contents/Resources/自动同步/parallel-board/scripts/"
/usr/bin/plutil -lint "$app/Contents/Info.plist"
/usr/bin/codesign --force --sign - --options runtime --timestamp=none "$app"
/usr/bin/codesign --verify --deep --strict "$app"
/usr/bin/python3 -I -B -S - "$app" "$target" "$refresh" <<'PY'
import ctypes, fcntl, os, sys
source, dest, refresh = sys.argv[1:]
if refresh == '1':
    binary = os.open(dest + '/Contents/MacOS/Parallel', os.O_RDONLY)
    try:
        fcntl.flock(binary, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        sys.exit("请先退出 Parallel，再更新应用。")
# RENAME_SWAP 保证应用整体切换，RENAME_EXCL 保证新建时不覆盖同名文件。
if ctypes.CDLL(None, use_errno=True).renamex_np(os.fsencode(source), os.fsencode(dest),
                                               2 if refresh == '1' else 4):
    sys.exit(os.strerror(ctypes.get_errno()))
PY
/usr/bin/codesign --verify --deep "$target"
print -r -- "$target"
