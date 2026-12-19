#!/bin/zsh

script_dir=${0:A:h}
export PATH="$PATH:/opt/homebrew/bin:/usr/local/bin"
if ! python3 -B -c 'import sys; sys.exit(sys.version_info < (3, 9))' 2>/dev/null; then
  print -u2 '本机看板需要 Python 3.9 或更新版本。'
  exit 1
fi
exec python3 -B "$script_dir/本机联动/server.py" "$@"
