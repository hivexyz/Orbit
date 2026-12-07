"""可信启动器先等待父进程完成 Job 绑定，再启动实际命令。"""

import subprocess
import sys


def main() -> int:
    if sys.stdin.buffer.read(1) != b"G" or len(sys.argv) < 2:
        return 125
    try:
        process = subprocess.Popen(sys.argv[1:], stdin=subprocess.DEVNULL)
    except OSError:
        print("工具进程无法启动", file=sys.stderr)
        return 127
    return process.wait()


if __name__ == "__main__":
    sys.exit(main())
