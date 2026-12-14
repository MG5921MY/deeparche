#!/usr/bin/env python3
"""R6 first-turn compaction 真实回合契约（OUT-000633）。

锁定（旧 CLI `e6a2b5ee` 同配置实证：`last_compaction={}`、无压缩提示）：
1. 配置 `context_window=1M`、首轮真实 usage=24K（2.4%）时，真实
   `HarnessService.turn.stream` 完整回合**不得实际压缩**；
2. 启动台 `capabilities.compaction` / `startup.context_window` 与配置/运行时
   真源一致（max_tokens=1M、soft/hard/force、tail 同源）；
3. CLI `consume_turn` 只在 typed `summary` 存在时声明“上下文已压缩”——
   首轮压缩**检查**事件（start/end 成对、summary=None）不得误报。

运行：python tests/test_migration_cli_first_turn.py
"""

from __future__ import annotations

import contextlib
import io
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._config_fixture import write_config  # noqa: E402
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402,F401

import deeparche.orch.providers as providers_mod  # noqa: E402
from deeparche.core.types import Usage  # noqa: E402
from deeparche.product.cli.consume import consume_turn  # noqa: E402
from deeparche.product.cli.history import OutputHistory  # noqa: E402

_TOML = """\
[agent]
provider = "first_fake"
model = "first-fake-model"

[snapshot]
enabled = false

[providers.first_fake]
name = "First Fake"
base_url = "https://fake.invalid/v1"
api_key = "${FIRST_TURN_FAKE_KEY}"
protocol = "compatible"
models = ["first-fake-model"]
default_model = "first-fake-model"

[models."first-fake-model"]
context_window = 1000000

[model_calls.title]
enabled = false
"""


class _FirstTurnAdapter:
    """真实 usage 路径：done 携带 24K 非估算 input（与用户实测同量级）。"""

    model = "first-fake-model"
    base_url = "https://fake.invalid/v1"
    api_key = "k"
    timeout = 120.0
    max_retries = 3
    thinking = None
    append_suffix = False
    headers: dict = {}
    prompt_cache = None
    _client = None

    def stream(self, messages, tools=None, capabilities=None, **kwargs):
        yield {"type": "text", "delta": "first-ok"}
        yield {"type": "done", "usage": Usage(
            input_tokens=24000, output_tokens=5,
            cache_read_tokens=23000, cache_miss_tokens=1000)}

    def chat_stream(self, messages, tools=None, capabilities=None,
                    format=None, **kwargs):
        yield from self.stream(messages, tools, capabilities)

    def complete(self, messages):
        return "ok", None, None, None


@contextlib.contextmanager
def _fake_adapters():
    real = providers_mod.build_adapter
    providers_mod.build_adapter = lambda **kwargs: _FirstTurnAdapter()
    os.environ["FIRST_TURN_FAKE_KEY"] = "k"
    try:
        yield
    finally:
        providers_mod.build_adapter = real
        os.environ.pop("FIRST_TURN_FAKE_KEY", None)


def _workdir() -> Path:
    work = Path(tempfile.mkdtemp(prefix="r6_first_turn_")).resolve()
    write_config(work, "deeparche.toml", _TOML, encoding="utf-8")
    return work


def _event(kind: str, *, delta: str = "", extra=None, **kwargs):
    return SimpleNamespace(type=kind, delta=delta, extra=extra, **kwargs)


def test_first_turn_real_runtime_no_compaction() -> None:
    """真实 HarnessService 首轮：24K/1M 不压缩；caps/startup 单源一致。"""
    from deeparche.product.harness.service import HarnessService

    work = _workdir()
    with _fake_adapters():
        service = HarnessService(work)
        handle = service.session.create(work)
        try:
            caps = service.capabilities(handle)
            startup = service.startup(handle)
            comp = caps.compaction
            # 启动台/能力面与配置、运行时策略同源（A6.2）。
            assert comp.max_tokens == 1000000, comp
            assert startup.context_window == 1000000, startup.context_window
            assert (comp.soft, comp.hard, comp.force) == (0.5, 0.8, 0.9), comp
            assert (comp.tail_tokens, comp.tail_turns) == (0, 2), comp

            events: list = []

            def _tee(stream):
                for item in stream:
                    events.append(item)
                    yield item

            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                consume_turn(
                    _tee(service.turn.stream(handle, "first ping")),
                    "first ping", verbose=False, history=OutputHistory(),
                    display_mode="normal")

            done = [ev for ev in events
                    if str(getattr(ev, "type", "")) == "done"]
            assert done, [getattr(ev, "type", "") for ev in events]
            usage = getattr(done[-1], "usage", None)
            assert usage is not None, "done 事件必须携带真实 usage"
            assert usage.input_tokens == 24000, usage
            assert usage.is_real(), "fixture 必须是真实 usage（非估算）"

            comp_events = [ev for ev in events
                           if str(getattr(ev, "type", "")) == "compaction"]
            assert [str(getattr(ev, "delta", "")) for ev in comp_events] == [
                "start", "end"], comp_events
            extra = getattr(comp_events[-1], "extra", None) or {}
            assert extra.get("summary") is None, extra
            assert extra.get("max_tokens") == 1000000, extra
            # 首个压缩检查发生在首个 LLM 调用之前：无实计不决策
            # （api_input=None / input_source=none）——不是压缩依据。
            assert extra.get("api_input") is None, extra
            assert extra.get("input_source") == "none", extra

            runtime = service._runtime(handle)
            policy = runtime.assembly.compaction
            # 启动台投影 == 装配会话配置 == 运行时策略（同一真源）。
            session_cfg = runtime.assembly.session_config
            assert (session_cfg.compact_soft, session_cfg.compact_hard,
                    session_cfg.compact_force) == (0.5, 0.8, 0.9), session_cfg
            assert (session_cfg.compact_tail,
                    session_cfg.compact_tail_turns) == (0, 2), session_cfg
            assert policy.max_tokens == comp.max_tokens == \
                startup.context_window == 1000000, policy
            assert (policy.soft_ratio, policy.hard_ratio,
                    policy.force_ratio) == (comp.soft, comp.hard, comp.force)
            assert (policy.tail_tokens, policy.tail_turns) == (
                comp.tail_tokens, comp.tail_turns)
            assert policy.last_compaction == {}, policy.last_compaction
            assert policy.api_input == 24000, policy.api_input
            assert not any(str(getattr(item, "kind", "")) == "sys_compaction"
                           for item in runtime.components.context.events), \
                "首轮不得写入压缩事件（实际压缩的唯一证据）"

            # 用户实测口径：24K / 1.0M（2.4%）——低于 soft，不得声称已压缩。
            cost = service.cost.summary(handle, context_window=1000000)
            assert "24K / 1.0M" in cost, cost
            assert "2.4%" in cost, cost
            assert "上下文已压缩" not in buf.getvalue(), buf.getvalue()
        finally:
            service.session.close(handle)
    print("✅ 真实首轮 24K/1M 不压缩；caps/startup 与配置同源；CLI 不误报")


def test_consume_compaction_notice_requires_summary() -> None:
    """旧契约：compaction end 只有在 typed summary 存在时才声明“已压缩”。"""
    history = OutputHistory()
    no_summary = [
        _event("compaction", delta="start"),
        _event("compaction", delta="end", extra={
            "summary": None, "source": "unknown", "index": 0,
            "tail_count": 0, "pinned_msgs": [], "max_tokens": 1000000,
            "api_input": 24000, "input_source": "live"}),
        _event("done", content="ok", extra={}),
    ]
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        consume_turn(iter(no_summary), "ping", verbose=False,
                     history=history, display_mode="normal")
    assert "上下文已压缩" not in buf.getvalue(), buf.getvalue()

    with_summary = [
        _event("compaction", delta="start"),
        _event("compaction", delta="end", extra={
            "summary": "已折叠摘要", "source": "model", "index": 1,
            "tail_count": 2, "pinned_msgs": [], "max_tokens": 1000000,
            "api_input": 900000, "input_source": "live"}),
        _event("done", content="ok", extra={}),
    ]
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        consume_turn(iter(with_summary), "ping", verbose=False,
                     history=history, display_mode="normal")
    assert "上下文已压缩" in buf.getvalue(), buf.getvalue()
    print("✅ consume 仅在 typed summary 存在时声明已压缩（检查事件不误报）")


def main() -> None:
    setup_stdout()
    tests = [
        test_first_turn_real_runtime_no_compaction,
        test_consume_compaction_notice_requires_summary,
    ]
    failed = 0
    for fn in tests:
        try:
            fn()
        except Exception as exc:                       # noqa: BLE001
            failed += 1
            import traceback
            print(f"❌ {fn.__name__} 失败: {exc}")
            traceback.print_exc()
    if failed:
        print(f"\nR6 first-turn compaction 校验失败 ❌（"
              f"{len(tests) - failed}/{len(tests)} 通过）")
        sys.exit(1)
    print(f"\nR6 first-turn compaction 校验全部通过 ✅（{len(tests)} 项）")


if __name__ == "__main__":
    main()
