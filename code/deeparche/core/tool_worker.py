"""P6.1 process worker：module:func + UTF-8 JSON Lines 字节协议。

进程入口由 ToolHost 以 `python -m deeparche.core.tool_worker module:func`
启动。工具函数只能接收一个 JSON 对象参数，返回
`{"text": str, "error_code"?: str, "outcome"?: applied|not_applied|unknown}`。
stdin/stdout 只走 `sys.stdin.buffer` / `sys.stdout.buffer`；入口内 print/
第三方输出会污染协议，Host 将报结构化错误。stderr 是 UTF-8 诊断通道。
"""

from __future__ import annotations

import importlib
import sys
import traceback

from deeparche.core.tool_ipc import decode_message, encode_message


def _fail(text: str, code: str = "TOOL_CRASH") -> dict:
    return {"text": text, "error_code": code, "outcome": "unknown"}


def _write_payload(payload: dict) -> None:
    """协议输出只走 stdout 字节流（UTF-8 JSON Lines）。"""
    sys.stdout.buffer.write(encode_message(payload))
    sys.stdout.buffer.flush()


def _write_stderr(text: str) -> None:
    """诊断输出固定 UTF-8 字节；不参与协议。"""
    try:
        sys.stderr.buffer.write(text.encode("utf-8"))
        sys.stderr.buffer.flush()
    except Exception:  # noqa: BLE001
        pass


def main() -> int:
    if len(sys.argv) != 2:
        _write_payload(_fail("worker 缺少 module:func 入口"))
        return 0
    module_name, sep, attr = str(sys.argv[1]).partition(":")
    if not sep:
        _write_payload(_fail("worker 入口格式非法"))
        return 0
    try:
        raw = sys.stdin.buffer.readline()
        args = decode_message(raw)
        fn = getattr(importlib.import_module(module_name), attr)
        result = fn(args)
        if not isinstance(result, dict):
            raise ValueError("process_entry 必须返回 dict")
        text = result.get("text")
        if not isinstance(text, str):
            raise ValueError("process_entry 返回值缺少 text 字符串")
        payload = {"text": text}
        if result.get("error_code") is not None:
            payload["error_code"] = str(result["error_code"])
        if result.get("outcome") is not None:
            payload["outcome"] = str(result["outcome"])
        _write_payload(payload)
        return 0
    except Exception as exc:  # noqa: BLE001
        _write_stderr(traceback.format_exc())
        _write_payload(_fail(f"process_entry 失败（{exc}）"))
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
