"""
Quickstart：无头前端（非 CLI——ProductRuntime 服务面）——2026-09-12（B3）

定位：**CLI 不是产品的唯一展示层**。任何前端（WebUI/服务/批处理/机器人）
都经 `product.api.ProductRuntime` 驱动产品——本示例用一个"纯回调前端"
（零 ANSI、零 prompt_toolkit、零 cli 导入）演示完整链路：

    装配 → 回合（emit 反馈 / on_approval 审批）→ 成本 → 命令 → 落盘/续接

运行：
    python code/deeparche/examples/dev/product/quickstart_headless.py
    （无 API Key 时自动用 MockLLM + 临时配置演示，链路与真实一致）

生产用法（服务端）：
    rt = ProductRuntime(work_dir="/srv/app")
    result = rt.run(task, on_approval=approval_service, emit=logger.info)
    render(result.final_content, rt.stream("继续"))
"""

import os
import sys
import tempfile
from pathlib import Path

try:
    sys.stdout.reconfigure(errors="replace")
    sys.stderr.reconfigure(errors="replace")
except (AttributeError, ValueError):
    pass

from deeparche.core.types import StreamEvent as SE, Usage
from deeparche.product.api import ProductRuntime

_FAKE_TOML = """\
[providers.mock]
name = "Mock"
base_url = "https://mock.local"
api_key = "${MOCK_KEY}"
protocol = "compatible"
models = ["mock-model"]
default_model = "mock-model"

# 演示路径不触发自动标题的额外模型调用（零 API/零网络）。
[model_calls.title]
enabled = false
"""


class MockLLM:
    """演示替身（无 Key 路径——事件与真实一致）。"""

    def stream(self, messages, tools=None, capabilities=None):
        yield SE(type="text", delta="（无头前端演示）ProductRuntime 驱动完成。")
        yield SE(type="done", usage=Usage(input_tokens=50, output_tokens=12))

    def complete(self, messages, tools=None, capabilities=None):
        return ("（无头前端演示）", None, None, None, None)


def main() -> None:
    has_key = bool(os.environ.get("API_KEY"))
    work = Path.cwd() if has_key else Path(tempfile.mkdtemp(prefix="headless_"))
    if not has_key:
        # 配置来源（2026-10-03 两级）：本地级 = ./.deeparche/deeparche.toml
        (work / ".deeparche").mkdir(parents=True, exist_ok=True)
        (work / ".deeparche" / "deeparche.toml").write_text(
            _FAKE_TOML, encoding="utf-8")
        os.environ.setdefault("MOCK_KEY", "mock")

    def emit(text: str, level: str = "info") -> None:
        """前端反馈通道（任意：日志/SSE/WebSocket——此处打印）。"""
        print(f"  [{level}] {text}")

    kwargs = dict(work_dir=str(work), load_env=False)
    if not has_key:
        kwargs.update(provider="mock", llm=MockLLM())

    # ---------- 装配（无终端依赖） ----------
    rt = ProductRuntime(**kwargs)
    print("[1] 运行时装配完成（零 cli 依赖——纯回调前端）")

    # ---------- 回合（审批回调 = 前端策略） ----------
    result = rt.run("介绍一下这个运行时的能力",
                    on_approval=lambda info: "approve", emit=emit)
    print(f"[2] 回合完成: {result.final_content}")
    report = rt.cost_report()
    print(f"[3] 成本: {rt.cost_summary()} | "
          f"structured_entries={len(report.entries)}")

    # ---------- 命令面（公开 attachment 契约；业务命令经同一注册表） ----------
    att = rt.attach("controller")
    try:
        rt.execute_command(att.attachment_id, "/sessions", emit=emit)
        rt.execute_command(att.attachment_id, "/max-turns 8", emit=emit)
    finally:
        rt.detach(att.attachment_id)

    # ---------- 流式事件（增量渲染通道） ----------
    if has_key:
        print("[4] 流式：", end="")
        for ev in rt.stream("用一句话总结"):
            if getattr(ev, "type", "") == "text":
                print(ev.delta or "", end="", flush=True)
        print()
    else:
        events = list(rt.stream("用一句话总结"))
        types = [getattr(e, "type", "") for e in events]
        print(f"[4] 流式事件类型: {types}")

    # ---------- 落盘/续接（服务多进程/多请求） ----------
    sid = rt.session_id
    rt.close()
    rt2 = ProductRuntime(session_id=sid, **kwargs)
    print(f"[5] 续接 {sid}（历史 {len(rt2.messages_log)} 条）")
    rr = rt2.run("继续：给一个服务端集成建议",
                 on_approval=lambda info: "approve", emit=emit)
    print(f"[6] 续接回合: {rr.final_content}")
    rt2.close()
    print("结论：无头前端仅依赖 product.api——CLI/WebUI/服务同构复用")


if __name__ == "__main__":
    main()
