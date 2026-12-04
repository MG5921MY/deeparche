"""
微基准（B2 2026-09-12——底座性能回归基线）。

目标：给关键路径一个可重复的数值基线（非精确 benchmark——防灾难性
回退；阈值宽松，见 tests/test_perf_smoke.py）。

路径：
1. context_build   —— 200 轮上下文的 build_messages（每轮 LLM 调用前必过）
2. tool_lookup     —— 50 工具注册表 get/list_schemas（工具解析热路径）
3. resume_rebuild  —— 200 消息的 rebuild_core（续接加载）
4. session_roundtrip —— FileSessionStore save+load（落盘/恢复）

运行：
    python code/deeparche/scripts/benchmark.py
"""

from __future__ import annotations

import sys
import tempfile
try:
    from deeparche.scripts.scratch import scratch_dir
except ImportError:  # 直接以脚本路径运行时（无 PYTHONPATH）
    import sys as _sys
    from pathlib import Path as _Path
    _sys.path.insert(0, str(_Path(__file__).resolve().parent.parent.parent))
    from deeparche.scripts.scratch import scratch_dir

import time
from pathlib import Path

code_dir = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(code_dir))


def _mock_llm():
    """最小 LLM 替身（rebuild 不触网）。"""
    class _M:
        def stream(self, *a, **k):
            yield None

        def complete(self, *a, **k):
            return ("", None, None, None, None)
    return _M()


def bench_context_build(turns: int = 200, iters: int = 100) -> float:
    """每次 build_messages 的平均毫秒。"""
    from deeparche.core.context import ContextManager
    from deeparche.core.types import Part, Turn

    ctx = ContextManager(system_message="sys")
    for i in range(turns):
        ctx.add_user(f"问题 {i}")
        ctx.add_assistant(Turn(role="assistant", parts=[
            Part(type="text", text=f"回答 {i}")]))
    t0 = time.perf_counter()
    for _ in range(iters):
        ctx.build_messages()
    return (time.perf_counter() - t0) / iters * 1000


def bench_tool_lookup(tools: int = 50, iters: int = 2000) -> float:
    """每次 get + list_schemas 的平均毫秒。"""
    from deeparche.core.tools import ToolRegistry

    reg = ToolRegistry()
    for i in range(tools):
        reg.add(name=f"t{i}", description="d",
                parameters={"type": "object", "properties": {}},
                fn=lambda: "ok")
    t0 = time.perf_counter()
    for _ in range(iters):
        reg.get(f"t{_ % tools}")
        reg.list_schemas()
    return (time.perf_counter() - t0) / iters * 1000


def _loaded(messages: int = 200) -> tuple[dict, list]:
    from deeparche.core.context import ContextManager
    from deeparche.core.types import Part, Turn
    msgs = []
    turns = []
    for i in range(messages // 2):
        msgs.append({"role": "user", "content": f"u{i}"})
        msgs.append({"role": "assistant", "content": f"a{i}"})
        turns.append(Turn(role="user", parts=[Part(type="text", text=f"u{i}")]))
        turns.append(Turn(role="assistant", parts=[Part(type="text", text=f"a{i}")]))
    c = ContextManager("sys")
    c.reset_with_turns(turns)
    return ({"system_prompt": "sys", "messages": msgs,
             "cost_data": {}, "events": [e.to_dict() for e in c.events],
             "checkpoint": {}}, msgs)


def bench_resume_rebuild(messages: int = 200, iters: int = 20) -> float:
    """每次 rebuild_core 的平均毫秒。"""
    from deeparche.core.context import ContextManager
    from deeparche.core.tools import ToolRegistry
    from deeparche.core.loop import AgentLoop
    from deeparche.orch.resume import rebuild_core

    loop = AgentLoop(llm=_mock_llm(),
                     context=ContextManager(system_message="sys"),
                     tools=ToolRegistry())
    loaded, msgs = _loaded(messages)
    t0 = time.perf_counter()
    for _ in range(iters):
        rebuild_core(loaded, list(msgs), len(msgs),
                     loop=loop, tools=loop.tools)
    return (time.perf_counter() - t0) / iters * 1000


def bench_session_roundtrip(messages: int = 200, iters: int = 20) -> float:
    """每次 events 写 + load 的平均毫秒（P4：事件真源）。"""
    import json as _json

    from deeparche.orch.session import FileSessionStore

    store = FileSessionStore(sessions_dir=Path(tempfile.mkdtemp(dir=str(scratch_dir()))) / "s")
    loaded, msgs = _loaded(messages)
    evs = loaded["events"]
    t0 = time.perf_counter()
    for i in range(iters):
        sid = f"bench-{i}"
        d = store.sessions_dir / sid
        d.mkdir(parents=True, exist_ok=True)
        (d / "events.jsonl").write_text(
            "\n".join(_json.dumps(e, ensure_ascii=False) for e in evs) + "\n",
            encoding="utf-8")
        store.save_index(sid, system_prompt="sys", message_count=len(msgs),
                         count_is_estimate=False)
        store.load_window(sid)
    return (time.perf_counter() - t0) / iters * 1000


def run_benchmarks() -> list[tuple[str, float]]:
    """全部微基准 → [(名称, 毫秒/次), ...]。"""
    return [
        ("context_build(200轮×100)", bench_context_build()),
        ("tool_lookup(50工具×2000)", bench_tool_lookup()),
        ("resume_rebuild(200消息×20)", bench_resume_rebuild()),
        ("session_roundtrip(200消息×20)", bench_session_roundtrip()),
    ]


def main() -> None:
    print("=" * 56)
    print("DeepArche 微基准（ms/次——越低越好）")
    print("=" * 56)
    for name, ms in run_benchmarks():
        print(f"  {name:36s} {ms:8.3f} ms")
    print("=" * 56)


if __name__ == "__main__":
    main()
