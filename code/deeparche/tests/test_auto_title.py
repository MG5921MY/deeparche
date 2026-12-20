#!/usr/bin/env python3
"""批 S2 会话自动命名测试（通道 C `title` Spec——2026-09-23）。

覆盖（S0 硬门禁 + 本批要求）：
1. 首条用户消息后 name 写入（Mock JSON `{"title": …}`）+ invoke **恰好一次**
2. 第二条消息 **不再** invoke（计数不变）
3. 已有 name（含 /name 手动）→ 不自动覆盖（零 invoke）
4. 恢复/重放不重复：已命名会话 skip；checkpoint 标记 skip
5. `[model_calls.title] enabled=false` → 永不自动命名
6. JSON 失败 → 保持原 id/名（fallback=""——零改名）
7. 会话列表投影显示生成名（`command_args.resolve_args("sessions")` 候选 label 非纯 id）

运行：python tests/test_auto_title.py
"""

import contextlib
import json
import os
import sys
import tempfile
import time
import warnings
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._config_fixture import write_config
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402,F401

import deeparche.orch.providers as providers_mod  # noqa: E402
from deeparche.core.types import Usage  # noqa: E402
from deeparche.product.orch.auto_title import (  # noqa: E402
    maybe_schedule_title,
    normalize_title,
    should_attempt,
)

_TOML = """\
[agent]
provider = "fake"
model = "fake-model"

# Wave2：自动命名测试不测 git 快照；关闭 baseline 子进程成本。
[snapshot]
enabled = false

[providers.fake]
name = "Fake"
base_url = "https://fake.local"
api_key = "${AT_FAKE_KEY}"
protocol = "compatible"
models = ["fake-model", "title-model"]
default_model = "fake-model"

[model_calls.title]
provider = "fake"
model = "title-model"
"""


class _ChatAdapter:
    """主回合假适配器（普通文本）。"""

    def __init__(self, model="fake-model"):
        self.model = model
        self.base_url = "https://fake.local/v1"
        self.api_key = "k"
        self.thinking = None
        self.timeout = 120.0
        self.max_retries = 3
        self.append_suffix = True
        self.headers: dict = {}
        self.prompt_cache = None
        self._client = None

    def chat(self, messages, tools=None, capabilities=None, format=None):
        return "主回合回答。", None, None, None, "stop"

    def chat_stream(self, messages, tools=None, capabilities=None, format=None,
                    **kwargs):
        # R2 后主循环走流式；测试适配器提供最小流（不改变断言意图）。
        yield {"type": "text", "delta": "主回合回答。"}
        yield {"type": "done"}


class _TitleAdapter:
    """title Spec 假适配器（JSON——spy 计数）。"""

    def __init__(self, text: str = '{"title": "主题评审"}', calls=None):
        self.model = "title-model"
        self.base_url = "https://fake.local/v1"
        self.api_key = "k"
        self.thinking = None
        self.timeout = 120.0
        self.max_retries = 3
        self.append_suffix = True
        self.headers: dict = {}
        self.prompt_cache = None
        self._client = None
        self._text = text
        self._calls = calls if calls is not None else []

    def chat(self, messages, tools=None, capabilities=None, format=None):
        self._calls.append(messages)
        return self._text, None, None, None, "stop"

    def chat_stream(self, messages, tools=None, capabilities=None, format=None,
                    **kwargs):
        """0.44.4 CMP-2B：侧调用走流式（同一假 JSON）。"""
        self._calls.append(messages)
        if self._text:
            yield {"type": "text", "delta": self._text}
        yield {"type": "done", "usage": None, "finish_reason": "stop"}


@contextlib.contextmanager
def _isolated_user_config():
    """单源：`_test_bootstrap.scoped_user_config`（前缀仅诊断）。"""
    from deeparche.tests._test_bootstrap import scoped_user_config
    with scoped_user_config(prefix="at_home_"):
        yield


@contextlib.contextmanager
def _fake_adapters(title_text: str = '{"title": "主题评审"}', *, calls=None):
    real = providers_mod.build_adapter
    calls = calls if calls is not None else []
    providers_mod.build_adapter = (
        lambda **k: _TitleAdapter(title_text, calls)
        if k.get("model") == "title-model" else _ChatAdapter())
    os.environ["AT_FAKE_KEY"] = "k"
    try:
        yield calls
    finally:
        providers_mod.build_adapter = real
        os.environ.pop("AT_FAKE_KEY", None)


def _workdir(extra: str = "") -> Path:
    work = Path(tempfile.mkdtemp(prefix="at_")).resolve()
    write_config(work, "deeparche.toml", _TOML + extra, encoding="utf-8")
    return work


def _runtime(work: Path):
    from deeparche.product.api import ProductRuntime
    return ProductRuntime(provider="fake", api_key="k", work_dir=str(work),
                          sandbox_mode="passthrough", load_env=False)


def _wait(pred, timeout: float = 20.0, interval: float = 0.1) -> bool:
    """等待条件成立（**自适应退避**——2026-10-18 测试提速）。

    原为固定 `sleep(interval)`（0.1s）；实测本文件 `thread.lock.acquire` 累计
    **9.99s**（轮询等后台命名线程）⇒ 多数条件其实**立刻**满足。自适应：首轮 1ms、
    未满足指数放大并以 `interval` 封顶（慢条件不烧 CPU；超时与异常容忍语义不变）。

    ⚠ 本文件另有 `time.sleep(1.0)` 若干处——那是**负断言的有界宽限**
    （如"第二条消息不应再 invoke"）：**无法瞬时证明"什么都没发生"** ⇒ 属**必要**
    成本，不属本改造范围（见 `.tasks/DOING/测试耗时登记与维护要求-20261018.md`）。
    """
    deadline = time.time() + timeout
    delay = 0.001
    while True:
        try:
            if pred():
                return True
        except Exception:                      # noqa: BLE001 —— 容错：条件未就绪
            pass
        if time.time() >= deadline:
            return False
        time.sleep(delay)
        delay = min(delay * 2, interval)


def _name_of(rt) -> str:
    data = rt.session_mgr.load_window(rt.session_id) or {}
    meta = data.get("meta") if isinstance(data, dict) else None
    return str(getattr(meta, "name", "") or "")


def _should(rt):
    """判定门禁（显式参数——2026-10-13 起 `should_attempt` 不再吃 duck-typed runtime）。"""
    return should_attempt(session=rt.session, session_mgr=rt.session_mgr,
                          session_id=rt.session_id, messages_log=rt.messages_log)


def _schedule(rt, model_calls=None):
    return maybe_schedule_title(
        session=rt.session, session_mgr=rt.session_mgr,
        session_id=rt.session_id, messages_log=rt.messages_log,
        model_calls=model_calls if model_calls is not None else rt.model_calls)


def test_first_message_names_once():
    """首条后写入 name + invoke 恰好一次；第二条不再 invoke。"""
    work = _workdir()
    with _isolated_user_config(), _fake_adapters() as calls:
        rt = _runtime(work)
        try:
            rt.run("帮我评审一下 WebUI 主题")
            assert _wait(lambda: _name_of(rt) == "主题评审"), _name_of(rt)
            assert len(calls) == 1, len(calls)
            # M1.1：side call 也有 request intent + result usage 事件
            _evs = rt.components.context.events
            _req = [e for e in _evs if e.kind == "sys_request"
                    and e.payload.get("model") == "title-model"]
            _res = [e for e in _evs if e.kind == "sys_model_result"
                    and e.payload.get("name") == "title"]
            assert _req and _res, ([_e.kind for _e in _evs],
                                       getattr(rt.model_calls, "_event_context", None),
                                       getattr(rt.model_calls, "_cost_lines", {}))
            assert _res[-1].payload.get("request_id") == _req[-1].payload.get("call_id")
            assert "usage" in _res[-1].payload
            # PLAN-000455 T2：title sidecall 的 request/result 携带
            # background 标记；主回合 sys_request 不标记。
            assert _req[-1].payload.get("background_sidecall") is True, _req[-1].payload
            assert _req[-1].payload.get("background_owner") == "model_calls.title", \
                _req[-1].payload
            assert _res[-1].payload.get("background_sidecall") is True, _res[-1].payload
            assert _res[-1].payload.get("background_owner") == "model_calls.title", \
                _res[-1].payload
            _main_req = [e for e in _evs if e.kind == "sys_request"
                         and e.payload.get("model") == "fake-model"]
            assert _main_req, [e.kind for e in _evs]
            assert all(e.payload.get("background_sidecall") is None
                       for e in _main_req), [e.payload for e in _main_req]
            # 成本独立行（通道 C——不并入主会话成本串，结果事件是事实源）
            lines = rt.model_calls.cost_lines()
            assert lines["title"]["calls"] >= 1, lines
            assert lines["title"]["policy"] == "independent_line", lines
            sid = rt.session_id
            rt.run("第二条消息（不应再命名）")
            time.sleep(1.0)
            assert len(calls) == 1, f"第二条不应再 invoke: {len(calls)}"
            assert _name_of(rt) == "主题评审"
            assert rt.session_id == sid
        finally:
            rt.close()
    print("✅ 首条命名一次（name 写入 + invoke 计数 1；第二条不再 invoke）")


def test_existing_name_and_marker_skip():
    """已有 name（含手动）→ 零 invoke；checkpoint 标记 → 零 invoke。"""
    # 1) 已有名（模拟 /name 手动——会话先落盘再恢复）→ 首条消息也不自动命名
    work = _workdir()
    with _isolated_user_config(), _fake_adapters() as calls:
        rt0 = _runtime(work)
        sid = rt0.session_id
        # P2：主路径续接只读 events.jsonl；用事件夹具模拟已有命名会话。
        from deeparche.tests.support.context_fixture import write_event_session
        write_event_session(rt0.session_mgr, sid, "sys", [], name="手动命名")
        rt0.close()
        from deeparche.product.api import ProductRuntime
        rt = ProductRuntime(provider="fake", api_key="k", work_dir=str(work),
                            sandbox_mode="passthrough", load_env=False,
                            session_id=sid)
        try:
            rt.run("首条消息")
            time.sleep(1.0)
            assert len(calls) == 0, f"已有名不应 invoke: {len(calls)}"
            assert _name_of(rt) == "手动命名", "手动命名不得被覆盖"
            ok, reason = _should(rt)
            assert ok is False and reason in ("already_named",
                                              "already_attempted"), (ok, reason)
        finally:
            rt.close()
    # 2) 标记（模拟重放/恢复）→ 跳过
    work2 = _workdir()
    with _isolated_user_config(), _fake_adapters() as calls:
        rt2 = _runtime(work2)
        try:
            rt2.session.checkpoint["title_attempted"] = True
            rt2.run("首条消息")
            time.sleep(1.0)
            assert len(calls) == 0, f"标记后不应 invoke: {len(calls)}"
            assert _name_of(rt2) == ""
        finally:
            rt2.close()
    print("✅ 已有名（手动优先）+ checkpoint 标记 → 零 invoke（重放/恢复安全）")


def test_resume_does_not_rename():
    """恢复会话（已有历史）不重复命名（用户消息数 ≠ 1 → 跳过）。"""
    work = _workdir()
    with _isolated_user_config(), _fake_adapters() as calls:
        rt = _runtime(work)
        try:
            rt.run("第一条")
            assert _wait(lambda: _name_of(rt) == "主题评审")
            sid = rt.session_id
        finally:
            rt.close()
        calls.clear()
        # 恢复同一会话（历史 ≥2 条用户消息）
        from deeparche.product.api import ProductRuntime
        rt2 = ProductRuntime(provider="fake", api_key="k", work_dir=str(work),
                             sandbox_mode="passthrough", load_env=False,
                             session_id=sid)
        try:
            rt2.run("恢复后的消息")
            time.sleep(1.0)
            assert len(calls) == 0, f"恢复会话不应再命名: {len(calls)}"
            assert _name_of(rt2) == "主题评审", _name_of(rt2)
        finally:
            rt2.close()
    print("✅ 恢复会话不重复命名（历史存在 → 非首条；名保持）")


def test_disabled_never_names():
    """`[model_calls.title] enabled=false` → 永不自动命名（零 invoke）。"""
    # 基座 _TOML 已含 [model_calls.title]——此处替换其 enabled 行（避免重复节）
    work = Path(tempfile.mkdtemp(prefix="at_")).resolve()
    write_config(work, "deeparche.toml",
        _TOML.replace("[model_calls.title]\n",
                      "[model_calls.title]\nenabled = false\n"),
        encoding="utf-8")
    with _isolated_user_config(), _fake_adapters() as calls:
        rt = _runtime(work)
        try:
            rt.run("首条消息")
            time.sleep(1.0)
            assert len(calls) == 0, f"enabled=false 不应 invoke: {len(calls)}"
            assert _name_of(rt) == ""
            ok, reason = _should(rt)
            assert ok is False, (ok, reason)
        finally:
            rt.close()
    print("✅ enabled=false → 永不自动命名（零 invoke；名保持空）")


def test_json_failure_keeps_id_and_name():
    """JSON 失败 → fallback 空 → 保持原 id/名（不写库）。"""
    work = _workdir()
    with _isolated_user_config(), _fake_adapters("乱码不是 JSON") as calls, \
            warnings.catch_warnings(record=True):
        warnings.simplefilter("always")
        rt = _runtime(work)
        try:
            sid = rt.session_id
            rt.run("首条消息")
            assert _wait(lambda: len(calls) >= 1), len(calls)
            time.sleep(1.0)
            assert len(calls) == 1, len(calls)
            assert _name_of(rt) == "", "JSON 失败不应改名"
            assert rt.session_id == sid
        finally:
            rt.close()
    print("✅ JSON 失败 → fallback 空（保持原 id/名——不重试风暴）")


def test_replay_and_session_list_name():
    """重放（重复调度）不重复 invoke + 会话列表投影显示生成名（非纯 id）。

    2026-10-01：原用例尾段用已归档的 WebUI `create_session().snapshot()` 断言
    「侧栏显示生成名」。展示层归档后改用**保留的服务面单源**
    `command_args.resolve_args("sessions", …)`——那是 CLI `/sessions resume` 候选与
    当年侧栏**共用的同一取数实现**（路径单一），断言的不变量完全一致。
    """
    from deeparche.product.orch.command_args import resolve_args
    work = _workdir()
    with _isolated_user_config(), _fake_adapters() as calls:
        rt = _runtime(work)
        try:
            rt.run("首条消息")
            assert _wait(lambda: _name_of(rt) == "主题评审")
            # 重放：再次调度（同会话同状态）→ 标记拦截（零新增 invoke）
            assert _schedule(rt) is False
            time.sleep(0.5)
            assert len(calls) == 1, len(calls)
            # 会话列表投影：候选 label 以生成名开头（非纯 id）
            candidates = resolve_args("sessions", session_mgr=rt.session_mgr)
            item = next(c for c in candidates if c[0] == rt.session_id)
            assert item[1].startswith("主题评审"), item
            assert not item[1].startswith("会话 "), item
        finally:
            rt.close()
    # normalize_title 边界
    assert normalize_title({"title": "  “多行\n标题”  "}) == "多行 标题"
    assert normalize_title({"title": "x" * 80}) == "x" * 48
    assert normalize_title({}) == "" and normalize_title(None) == ""
    print("✅ 重放零新增 invoke + 会话列表显示生成名（非纯 id）+ 规范化边界")


def test_after_turn_wiring_covers_every_face():
    """**接线锁**（2026-10-13——本功能在 CLI 失效的根因正是"只有服务面调它"）。

    为什么必须有这条：本文件其余用例测的都是**判定逻辑**（该不该命名/命名一次/
    手动优先……），而 2026-10-13 的失效**不在判定**——是 **CLI 面根本没人调用**。
    ⇒ 判定测试全绿、功能照样全废。本条锁的是**接线**（三条机械断言）：

    1. **装配注入**：`assemble_session` 产出的 `components.after_turn` 可调用
       ⇒ 凡经装配的面（CLI 交互 / `--task` / `--exec` / 服务面）**结构上**都拿到它；
    2. **平台真调用**：`run_turn` 在回合收尾后**确实**调用它（真实回合 + 探针回调，
       断言四个具名实参齐备）——覆盖"注入了但没人调"这一半；
    3. **无第二接线点**（防回潮）：产品侧不得再出现"某一面自己调
       `maybe_schedule_title`"（`product/api/runtime.py` 内不得有该调用）。
    """
    from pathlib import Path as _P

    work = _workdir()
    with _isolated_user_config(), _fake_adapters():
        rt = _runtime(work)
        try:
            # ① 装配注入
            assert callable(getattr(rt.components, "after_turn", None)), \
                "assemble_session 未把 after_turn 注入 components ⇒ 各面拿不到自动命名"
            # ② 平台真调用（探针替换后跑一轮**真实**回合）
            seen: list[dict] = []
            rt.components.after_turn = lambda **kw: seen.append(kw)
            rt.run("接线探针")
            assert seen, "run_turn 未调用 components.after_turn（后置语义被漏掉）"
            assert set(seen[0]) == {"session", "messages_log", "session_id",
                                    "session_mgr", "context"}, seen[0]
            assert seen[0]["session_id"] == rt.session_id, seen[0]["session_id"]
        finally:
            rt.close()
    # ③ 无第二接线点（防回潮）
    src = (_P(__file__).parent.parent / "product" / "api"
           / "runtime.py").read_text(encoding="utf-8")
    assert "maybe_schedule_title" not in src, (
        "服务面又出现了自己的自动命名调用 ⇒ 接线漂移回潮"
        "（应只经 `run_turn` 的 `after_turn`——见 auto_title 模块 docstring）")
    print("✅ 接线锁：装配注入 + run_turn 真调用 + 无第二接线点")


def test_flush_pending_survives_keyboard_interrupt():
    """退出钩子**不得因 Ctrl+C 而崩**（2026-10-17 实测报障）。

    现象（用户实测）：**退出阶段再按 Ctrl+C** ⇒ `t.join()` 内部
    `lock.acquire()` 抛 `KeyboardInterrupt`（`BaseException`——不被
    `except Exception` 拦）⇒ CPython 打印
    `Exception ignored in atexit callback: <function _flush_pending_titles …>`
    加一段 traceback（噪音），且**后续待命名线程不再被等待**（标题更可能丢）。

    修法：`join` 包 `except BaseException`（中断即放弃等待——有界语义不变）。
    本用例用"join 抛 KeyboardInterrupt 的假线程"钉住它。
    """
    from deeparche.product.orch import auto_title as at

    class _BoomThread:
        def is_alive(self):
            return True

        def join(self, timeout=None):
            raise KeyboardInterrupt          # 模拟退出期 Ctrl+C

    orig = list(at._PENDING)
    at._PENDING[:] = [_BoomThread()]
    try:
        at._flush_pending_titles()           # 不得抛
    finally:
        at._PENDING[:] = orig
    print("✅ 退出钩子抗 Ctrl+C（不再打 'Exception ignored in atexit callback'）")


if __name__ == "__main__":
    tests = [
        test_first_message_names_once,
        test_existing_name_and_marker_skip,
        test_resume_does_not_rename,
        test_disabled_never_names,
        test_json_failure_keeps_id_and_name,
        test_replay_and_session_list_name,
        test_after_turn_wiring_covers_every_face,
        test_flush_pending_survives_keyboard_interrupt,
    ]
    failed = 0
    for fn in tests:
        try:
            fn()
        except Exception as exc:
            failed += 1
            import traceback
            print(f"❌ {fn.__name__} 失败: {exc}")
            traceback.print_exc()
    if failed:
        print(f"\nauto_title 测试: {len(tests) - failed}/{len(tests)} 通过")
        sys.exit(1)
    print(f"\nauto_title 测试全部通过 ✅（{len(tests)} 项）")
