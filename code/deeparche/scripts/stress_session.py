#!/usr/bin/env python3
"""
长会话压测脚本（2026-08-14 生产就绪——一次性测量，记录不设阈值）。

模拟 50 轮会话（mock LLM——每轮递增回复），测量：
- Python 内存增长（tracemalloc 峰值 + 当前快照）
- 快照仓库增长（.deeparche/snapshot/——git 快照随轮累积）
- 会话文件大小（JSON 会话文件随轮增长）

设计：测量记录（输出曲线摘要）——不要求通过阈值（真实数字是后续
决策的输入）；mock LLM 零网络。

用法：
  python scripts/stress_session.py            # 默认 50 轮
  python scripts/stress_session.py --turns 100
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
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
import tracemalloc
from pathlib import Path

code_dir = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(code_dir))

from deeparche.core.context import ContextManager
from deeparche.core.tools import ToolRegistry
from deeparche.core.types import StreamEvent, Usage


class EchoLLM:
    """mock LLM：回复递增文本（模拟真实多轮对话的内容累积）。"""

    def __init__(self):
        self.calls = 0

    def stream(self, messages, tools=None, capabilities=None):
        self.calls += 1
        yield StreamEvent(type="text", delta=f"第 {self.calls} 轮回复：")
        yield StreamEvent(type="text", delta="这里有一些内容。" * 20)
        yield StreamEvent(type="done",
                          content=f"第 {self.calls} 轮回复：" + "这里有一些内容。" * 20,
                          usage=Usage(input_tokens=100, output_tokens=60),
                          finish_reason="stop")

    def complete(self, messages, tools=None, capabilities=None):
        return ("", [], Usage(), "", "stop")


def _dir_size(path: Path) -> int:
    """目录总字节（快照仓库增长测量）。"""
    total = 0
    if not path.exists():
        return 0
    for p in path.rglob("*"):
        if p.is_file():
            try:
                total += p.stat().st_size
            except OSError:
                pass
    return total


def main() -> int:
    parser = argparse.ArgumentParser(description="DeepArche 长会话压测（mock LLM）")
    parser.add_argument("--turns", type=int, default=50, help="模拟轮数（默认 50）")
    args = parser.parse_args()

    from deeparche.product.orch.checkpoint import SnapshotRepo
    from deeparche.orch.session import FileSessionStore

    work = Path(tempfile.mkdtemp(prefix="stress_", dir=str(scratch_dir())))
    # 快照仓库自带 git init（SnapshotRepo 自动）——此处无需用户 git
    # （快照依赖系统 git CLI，不依赖用户项目是 git 仓库）

    context = ContextManager(system_message="压测系统消息")
    loop = __import__("deeparche.core.loop", fromlist=["AgentLoop"]).AgentLoop(
        llm=EchoLLM(), context=context, tools=ToolRegistry())
    snapshot = SnapshotRepo(work_dir=str(work),
                            data_dir=str(work / ".deeparche" / "snapshot"))
    snapshot.baseline()
    session_mgr = FileSessionStore(sessions_dir=work / ".deeparche" / "sessions")
    # P4 复核：manifest 已退役——事件真源（attach journal + 每轮索引）
    from deeparche.orch.event_journal import EventJournal
    _journal = EventJournal(session_mgr.sessions_dir, "s1")
    context.attach_event_journal(_journal)

    tracemalloc.start()
    samples = []
    for i in range(args.turns):
        # 每轮：跑流（loop.run_stream 内部添加用户轮——勿手动 add_user，
        # 否则 turns 出现重复 user 消息）→ 会话保存 + 检查点
        from deeparche.orch.service.stream import StreamSession
        for _ in StreamSession(loop, f"问题 {i + 1}"):
            pass
        context.flush_event_journal()
        session_mgr.save_index(
            "s1", system_prompt=context.system_message, cost_data={},
            checkpoint={}, message_count=len(loop.context.turns),
            count_is_estimate=False)
        _sp = work / ".deeparche" / "sessions" / "s1" / "session.json"
        snapshot.checkpoint(f"cp{i + 1}")
        if (i + 1) % 10 == 0 or (i + 1) == args.turns:
            current, peak = tracemalloc.get_traced_memory()
            samples.append({
                "turn": i + 1,
                "mem_current_mb": round(current / 1024 / 1024, 2),
                "mem_peak_mb": round(peak / 1024 / 1024, 2),
                "snapshot_bytes": _dir_size(work / ".deeparche" / "snapshot"),
                "session_bytes": (_sp.stat().st_size if _sp.exists() else 0),
            })
            print(f"  轮 {samples[-1]['turn']:>3}: 内存 {samples[-1]['mem_current_mb']}MB "
                  f"(峰值 {samples[-1]['mem_peak_mb']}MB) | "
                  f"快照仓库 {samples[-1]['snapshot_bytes'] // 1024}KB | "
                  f"会话文件 {samples[-1]['session_bytes']}B")
    tracemalloc.stop()
    try:
        _journal.close()
    except Exception:
        pass

    print()
    print(f"压测完成（{args.turns} 轮）——测量摘要：")
    if not samples:
        print("  样本不足（轮数 < 采样周期）——无摘要")
        return 0
    first, last = samples[0], samples[-1]
    print(f"  内存: {first['mem_current_mb']}MB → {last['mem_current_mb']}MB "
          f"(峰值 {last['mem_peak_mb']}MB)")
    print(f"  快照仓库: {first['snapshot_bytes'] // 1024}KB → {last['snapshot_bytes'] // 1024}KB")
    print(f"  会话文件: {first['session_bytes']}B → {last['session_bytes']}B")
    print(f"  单轮平均耗时: 未精确计时（mock 立即完成——真实耗时见 smoke_api）")
    print(f"  LLM 调用次数: {loop.llm.calls}（每轮 1 次）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
