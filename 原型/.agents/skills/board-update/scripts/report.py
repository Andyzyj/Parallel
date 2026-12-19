#!/usr/bin/env python3
import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import stat
import sys
import unicodedata


ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
TIMESTAMP = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
    r"(?:\.\d{1,3})?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])"
)
# Match the browser's trimming at the import boundary, which includes a BOM.
TEXT_EDGES = re.compile(r"^[\s\ufeff]+|[\s\ufeff]+$")
TEXT_LIMITS = {
    "project": 40,
    "task": 80,
    "session": 80,
    "summary": 240,
    "next": 240,
    "question": 240,
}
INBOX_LIMIT = 1024 * 1024


def alias(value):
    if not ID.fullmatch(value):
        raise argparse.ArgumentTypeError("别名须以英文字母或数字开头，最多 64 位，可含 . _ -")
    return value


def utc_timestamp(value):
    try:
        if TIMESTAMP.fullmatch(value):
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            utc = parsed.astimezone(timezone.utc)
            return utc.isoformat(timespec="milliseconds" if utc.microsecond else "seconds").replace("+00:00", "Z")
    except (ValueError, OverflowError):
        pass
    raise argparse.ArgumentTypeError("请输入精确到秒或毫秒且带时区的 ISO 8601 时间")


def append_to_inbox(directory, line):
    try:
        import fcntl
    except ImportError:
        raise OSError("当前系统不支持安全追加") from None

    required_flags = ("O_NOFOLLOW", "O_DIRECTORY", "O_NONBLOCK", "O_NOCTTY")
    if os.open not in os.supports_dir_fd or not all(hasattr(os, flag) for flag in required_flags):
        raise OSError("当前系统不支持安全追加")
    if not directory:
        raise OSError("请指定现有的本地目录")

    directory_fd = os.open(Path(directory), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOCTTY
        file_fd = os.open("board-updates.jsonl", flags, 0o600, dir_fd=directory_fd)
        try:
            fcntl.flock(file_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            file_info = os.fstat(file_fd)
            if not stat.S_ISREG(file_info.st_mode) or file_info.st_nlink != 1:
                raise OSError("收件箱须为没有额外硬链接的常规文件")
            if file_info.st_size + len(line) > INBOX_LIMIT:
                raise OSError("收件箱追加后将超过 1 MiB")
            if os.write(file_fd, line) != len(line):
                raise OSError("收件箱只写入了部分更新")
        finally:
            os.close(file_fd)
    finally:
        os.close(directory_fd)


def main():
    parser = argparse.ArgumentParser(description="生成一条本地看板更新 JSON", allow_abbrev=False)
    parser.add_argument("--kind", choices=("update", "session_end"), default="update")
    parser.add_argument("--at", type=utc_timestamp, default=datetime.now(timezone.utc).isoformat(timespec="milliseconds"))
    parser.add_argument("--inbox", metavar="DIR", help="追加到现有本地目录中的 board-updates.jsonl")
    for field in ("event-id", "project-id", "task-id", "session-id"):
        parser.add_argument("--" + field, type=alias, required=True)
    for field in TEXT_LIMITS:
        parser.add_argument("--" + field, required=field == "summary")
    parser.add_argument("--status", choices=("todo", "doing", "done"))
    args = parser.parse_args()

    event = {
        "v": 1,
        "kind": args.kind,
        "eventId": args.event_id,
        "at": args.at,
        "projectId": args.project_id,
        "taskId": args.task_id,
        "sessionId": args.session_id,
    }
    for field, limit in TEXT_LIMITS.items():
        raw = getattr(args, field)
        if raw is None:
            continue
        value = TEXT_EDGES.sub("", raw)
        if not value or len(value) > limit or any(
            char in "\u2028\u2029" or unicodedata.category(char) in {"Cc", "Cs"} for char in raw
        ):
            parser.error(f"--{field} 须填写 1 至 {limit} 个字符的单行文字，不含控制字符")
        event[field] = value
    if args.status is not None:
        event["status"] = args.status

    if args.kind == "session_end":
        extra_fields = event.keys() & {"project", "task", "session", "status", "next", "question"}
        if extra_fields:
            parser.error("session_end 不能包含 " + ", ".join(f"--{field}" for field in sorted(extra_fields)))
    else:
        required = ["project", "task", "session", "status"]
        if args.status != "done":
            required.append("next")
        missing_fields = [f"--{field}" for field in required if field not in event]
        if missing_fields:
            parser.error("update 缺少 " + ", ".join(missing_fields))
        if args.status == "done" and "question" in event:
            parser.error("done 状态不能包含 --question")

    output = (json.dumps(event, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
    if args.inbox is not None:
        try:
            append_to_inbox(args.inbox, output)
        except OSError as error:
            parser.exit(1, f"收件箱写入失败。{error.strerror or error}\n")
    sys.stdout.buffer.write(output)


if __name__ == "__main__":
    main()
