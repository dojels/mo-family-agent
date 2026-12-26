"""统一的本地/CI 质量入口。

用法:
    python scripts/check_quality.py          # 编译检查 + 架构基线 + 全量测试
    python scripts/check_quality.py --fast   # 只做编译检查和架构基线
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def main(argv: list[str]) -> int:
    fast = "--fast" in argv
    commands = [
        [sys.executable, "-m", "compileall", "-q", "la", "tests", "scripts"],
        [sys.executable, "-m", "unittest", "tests.test_architecture", "-q"],
    ]
    if not fast:
        commands.append([
            sys.executable, "-m", "unittest", "discover", "-s", "tests", "-t", ".", "-q",
        ])
    for command in commands:
        print("+ " + " ".join(command), flush=True)
        result = subprocess.run(command, cwd=ROOT)
        if result.returncode != 0:
            print("质量检查失败，退出码 " + str(result.returncode), file=sys.stderr)
            return int(result.returncode)
    print("质量检查通过。", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
