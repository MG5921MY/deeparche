"""P6.1 测试用 process_entry 模块（模块级、无闭包）。"""

from __future__ import annotations

import os
import subprocess
import sys
import time


def echo(args):
    return {"text": "echo:" + str(args.get("value", "")),
            "outcome": "applied"}


def echo_cn(args):
    return {"text": "协议中文: " + str(args.get("value", "")),
            "outcome": "applied"}


def noop(args):
    return {"text": "noop", "outcome": "not_applied"}


def fail(args):
    return {"text": "expected failure", "error_code": "TOOL_CRASH",
            "outcome": "unknown"}


def noisy(args):
    print("stdout-pollution")
    return {"text": "should-not-be-used"}


def direct_stdout(args):
    os.write(1, b"direct-pollution\n")
    return {"text": "should-not-be-used"}


def hang(args):
    time.sleep(30)
    return {"text": "late"}


def spawn_child(args):
    pidfile = str(args.get("pidfile") or "")
    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL)
    if pidfile:
        with open(pidfile, "w", encoding="utf-8") as fh:
            fh.write(str(proc.pid))
    return {"text": "child-spawned", "outcome": "applied"}
