"""Build the metadata-only receiver. Rattle runs at build time, without any hook input."""
import argparse
import ast
import json
import os
from pathlib import Path
import subprocess
import tempfile

SOURCE = Path(__file__).resolve().parent
SCRIPTS = SOURCE.parent / "parallel-board/scripts"
STATES = ("", "start", "approval", "result", "interrupt")


def derive():
    tree = ast.parse((SCRIPTS / "capture.py").read_bytes())
    spec = {n.targets[0].id: ast.literal_eval(n.value) for n in tree.body
            if isinstance(n, ast.Assign) and isinstance(n.targets[0], ast.Name)
            and n.targets[0].id in ("KINDS", "PHASE", "DEFAULT")}
    phase, names, labels = spec["PHASE"], spec["KINDS"], spec["DEFAULT"]
    if set(phase) != set(STATES[1:]) or set(phase) != set(labels) or len(names) != 4:
        raise ValueError("采集规则已经改变，请同时检查 policy.rt 和 receive.m")
    reverse = {kind: name for name, kind in names.items()}
    expected = "".join("1" if relation == 0 or
                       (relation == 1 and old and phase[new] > phase[old]) else "0"
                       for relation in range(4) for old in STATES for new in STATES[1:])
    columns = [[""] + [reverse[k] for k in STATES[1:]], STATES]
    columns.extend([""] + [labels[k][i] if k != "result" else "" for k in STATES[1:]] for i in range(3))
    arrays = []
    for name, column in zip(("names", "kinds", "labels", "steps", "questions"), columns):
        entries = ", ".join("@" + json.dumps(s, ensure_ascii=False) for s in column)
        arrays.append(f"static NSString *const {name}[] = {{{entries}}};")
    return expected + "\n", "\n".join(arrays)


def build(rattle, check):
    expected, arrays = derive()
    table = SOURCE / "transitions.txt"
    with tempfile.TemporaryDirectory(prefix="parallel-build-") as d:
        temp = Path(d)
        if rattle:
            if not rattle.is_absolute():
                raise ValueError("请提供本机 Rattle-Mac 启动器的绝对路径")
            policy = temp / "policy"
            subprocess.run([rattle, "build", SOURCE / "policy.rt", "-o", policy],
                           stdin=subprocess.DEVNULL, check=True)
            subprocess.run(["/usr/bin/codesign", "--verify", "--strict", policy], check=True)
            bits = subprocess.check_output([policy], cwd=temp, stdin=subprocess.DEVNULL,
                                           env={"HOME": d, "TMPDIR": d + "/"}, timeout=5).decode("ascii")
        else:
            bits = table.read_bytes().decode("ascii")
        if bits != expected:
            raise ValueError("Rattle 的状态转移表与 Python 规则不一致")
        if check and table.read_bytes() != bits.encode("ascii"):
            raise ValueError("请更新 transitions.txt")
        header = 'static const char transitions[] = "' + bits.strip() + '";\n' + arrays + "\n"
        (temp / "rules.h").write_text(header, encoding="utf-8")
        out = temp / "receive"
        subprocess.run(["/usr/bin/clang", "-arch", "arm64", "-fobjc-arc", "-Os", "-Wall",
                        "-Wextra", "-Werror", "-framework", "Foundation", "-lsqlite3",
                        "-I", temp, SOURCE / "receive.m", "-o", out], check=True)
        subprocess.run(["/usr/bin/codesign", "--verify", "--strict", out], check=True)
        dest = SCRIPTS / "receive"
        if check:
            if dest.is_symlink() or dest.read_bytes() != out.read_bytes():
                raise ValueError("receive 与本机重新编译的版本不一致")
        else:
            if rattle:
                (temp / "transitions.txt").write_bytes(bits.encode("ascii"))
                os.replace(temp / "transitions.txt", table)
            out.chmod(0o700)
            os.replace(out, dest)


if __name__ == "__main__":
    os.umask(0o077)
    p = argparse.ArgumentParser()
    p.add_argument("--rattle", type=Path, help="用指定的 Rattle-Mac 启动器重新生成状态表")
    p.add_argument("--check", action="store_true", help="重新编译并比较，不覆盖文件")
    args = p.parse_args()
    build(args.rattle, args.check)
