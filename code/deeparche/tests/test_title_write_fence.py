#!/usr/bin/env python3
"""title/sidecall 接入会话写栅栏（PLAN-000455 T2 / OUT-000746）。

覆盖（契约 CONTRACT「会话写栅栏与后台操作 token 契约」§7/§8）：

- 正常 title：sys_request/sys_model_result/sys_internal title 全部携带
  `background_sidecall=true` / `background_owner="model_calls.title"`；
  主回合 sys_request 不带标记；
- D2：token 失效（fence 推进 generation）⇒ title sidecall 丢弃：
  不发送、不写旧 timeline、不 set_name、不 queue、不重试；
  `title_attempted` 保持 true；
- fence 落在 request→result 之间：result 被拒绝，title 丢弃（无半套事件）；
- D3：set_name 前校验 token；stale ⇒ 不 set_name/不 append/不 queue；
- `maybe_schedule_title` 在 active fence 下取不到 token ⇒ 不启动线程。

运行：python tests/test_title_write_fence.py
"""

from __future__ import annotations

import contextlib
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._config_fixture import write_config  # noqa: E402
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402,F401

from deeparche.core.context import ContextManager  # noqa: E402
from deeparche.product.orch.auto_title import (  # noqa: E402
    _generate_title_bg,
    maybe_schedule_title,
)
from deeparche.product.orch.internal_events import drain  # noqa: E402
from deeparche.product.orch.model_calls import (  # noqa: E402
    SystemModelCallService,
)

_TITLE_TOML = """\
[agent]
provider = "fake"
model = "fake-model"

[snapshot]
enabled = false

[providers.fake]
name = "Fake"
base_url = "https://fake.local"
api_key = "${TWF_FAKE_KEY}"
protocol = "compatible"
models = ["fake-model", "title-model"]
default_model = "fake-model"

[model_calls.title]
provider = "fake"
model = "title-model"
"""

_OWNER = "model_calls.title"


class _TitleAdapter:
    """title Spec 假适配器（流式；记录请求；可在流中注入 hook）。"""

    def __init__(self, text: str = '{"title": "主题评审"}',
                 calls: list | None = None, hook=None):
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
        self._hook = hook

    def chat(self, messages, tools=None, capabilities=None, format=None):
        raise AssertionError("侧调用走流式（chat 不应被调用）")

    def chat_stream(self, messages, tools=None, capabilities=None, format=None,
                    **kwargs):
        self._calls.append(messages)
        if self._hook is not None:
            self._hook()
        if self._text:
            yield {"type": "text", "delta": self._text}
        yield {"type": "done", "usage": None, "finish_reason": "stop"}


@contextlib.contextmanager
def _fake_title_adapter(text: str = '{"title": "主题评审"}', *, hook=None):
    import deeparche.orch.providers as providers_mod
    real = providers_mod.build_adapter
    calls: list = []
    providers_mod.build_adapter = (
        lambda **k: _TitleAdapter(text, calls, hook))
    os.environ["TWF_FAKE_KEY"] = "k"
    try:
        yield calls
    finally:
        providers_mod.build_adapter = real
        os.environ.pop("TWF_FAKE_KEY", None)


@contextlib.contextmanager
def _isolated_user_config():
    from deeparche.tests._test_bootstrap import scoped_user_config
    with scoped_user_config(prefix="twf_home_"):
        yield


def _workdir() -> Path:
    work = Path(tempfile.mkdtemp(prefix="twf_")).resolve()
    write_config(work, "deeparche.toml", _TITLE_TOML, encoding="utf-8")
    return work


def _service(ctx: ContextManager) -> SystemModelCallService:
    return SystemModelCallService(
        str(_workdir()), event_context=lambda: ctx,
        fallback_provider="fake", fallback_model="fake-model")


class _Mgr:
    """最小 SessionStore 夹具（名称读写 + 记录 set_name）。"""

    def __init__(self, name: str = ""):
        self._name = name
        self.set_calls: list[tuple[str, str]] = []

    def load_window(self, sid):
        return {"meta": SimpleNamespace(name=self._name)}

    def set_name(self, sid, name):
        self.set_calls.append((str(sid), str(name)))
        self._name = str(name)
        return True


class _Session:
    def __init__(self):
        self.checkpoint: dict = {}
        self.name = ""


def _events(ctx: ContextManager, kind: str) -> list:
    return [ev for ev in ctx.events if ev.kind == kind]


def _title_events(ctx: ContextManager) -> list:
    return [ev for ev in ctx.events if ev.kind == "sys_internal"
            and (ev.payload or {}).get("kind") == "title"]


def test_title_sidecall_marks_request_and_result():
    """正常 title sidecall：request/result 带 background 标记；主请求不带。"""
    ctx = ContextManager("SYS")
    ctx.ensure_epoch("SYS", [])
    token = ctx.acquire_background_token(_OWNER)
    with _isolated_user_config(), _fake_title_adapter() as calls:
        svc = _service(ctx)
        value = svc.invoke("title", first_user_message="hi",
                           assistant_summary="", background_token=token)
    assert value == {"title": "主题评审"}, value
    assert len(calls) == 1, calls

    req = _events(ctx, "sys_request")
    res = _events(ctx, "sys_model_result")
    assert len(req) == 1 and len(res) == 1, [e.kind for e in ctx.events]
    assert req[0].payload.get("background_sidecall") is True, req[0].payload
    assert req[0].payload.get("background_owner") == _OWNER, req[0].payload
    assert res[0].payload.get("background_sidecall") is True, res[0].payload
    assert res[0].payload.get("background_owner") == _OWNER, res[0].payload
    assert res[0].payload.get("request_id") == req[0].payload.get("call_id")

    # 主回合请求路径（不传 token）逐字保持：不带 background 标记。
    ctx.append_request_intent([{"role": "user", "content": "main"}], None,
                              model="fake-model")
    main_req = _events(ctx, "sys_request")[-1]
    assert "background_sidecall" not in (main_req.payload or {}), \
        main_req.payload
    assert "background_owner" not in (main_req.payload or {}), main_req.payload
    print("✅ 正常 title：request/result 带 background 标记；主请求无标记")


def test_stale_token_request_discarded_without_send():
    """D2：token 已被 fence 失效 ⇒ title 不发送、不写事件、不记成本。"""
    ctx = ContextManager("SYS")
    ctx.ensure_epoch("SYS", [])
    token = ctx.acquire_background_token(_OWNER)
    fence = ctx.begin_session_mutation("session_branch.fork")
    before = ctx.event_version
    try:
        with _isolated_user_config(), _fake_title_adapter() as calls:
            svc = _service(ctx)
            res = svc.invoke_detailed("title", first_user_message="hi",
                                      assistant_summary="",
                                      background_token=token)
        assert res.ok is False and res.fallback_used, res
        assert res.value == "", res.value
        assert "会话已变更" in res.error, res.error
        assert calls == [], "stale token 不得发送请求"
        assert "title" not in svc.cost_lines(), svc.cost_lines()
    finally:
        fence.release()
    assert ctx.event_version == before, "stale token 不得写事件/推进 seq"
    print("✅ D2：stale token ⇒ 请求前丢弃（零发送/零事件/零成本）")


def test_fence_between_request_and_result_discards_result():
    """fence 落在 request→result 之间：result 被拒、title 丢弃（无半套）。"""
    ctx = ContextManager("SYS")
    ctx.ensure_epoch("SYS", [])
    token = ctx.acquire_background_token(_OWNER)
    holder: list = []

    def _fence_mid_stream():
        holder.append(ctx.begin_session_mutation("session_branch.revert"))

    with _isolated_user_config(), _fake_title_adapter(
            hook=_fence_mid_stream):
        svc = _service(ctx)
        res = svc.invoke_detailed("title", first_user_message="hi",
                                  assistant_summary="",
                                  background_token=token)
        try:
            assert res.ok is False and res.fallback_used, res
            assert res.value == "", res.value
            assert "会话已变更" in res.error, res.error
            req = _events(ctx, "sys_request")
            assert len(req) == 1, [e.kind for e in ctx.events]
            assert req[0].payload.get("background_sidecall") is True, req[0].payload
            assert _events(ctx, "sys_model_result") == [], \
                "fence 后不得写结果事实"
            # 模型确实被调用过 ⇒ 成本行如实保留（不伪造“没花钱”）。
            assert svc.cost_lines()["title"]["calls"] == 1, svc.cost_lines()
        finally:
            for fence in holder:
                fence.release()
    print("✅ fence 落在 request→result：result 拒绝、title 丢弃")


def test_title_bg_fenced_after_invoke_skips_set_name_and_queue():
    """D3：invoke 期间 generation 推进 ⇒ 不 set_name/不 append/不 queue。"""
    ctx = ContextManager("SYS")
    ctx.ensure_epoch("SYS", [])
    token = ctx.acquire_background_token(_OWNER)
    holder: list = []

    class _FencingMC:
        def is_enabled(self, spec):
            return True

        def invoke(self, spec, **kwargs):
            assert kwargs.get("background_token") is token
            holder.append(ctx.begin_session_mutation("session_branch.fork"))
            return {"title": "越过栅栏的标题"}

    mgr = _Mgr()
    drain()
    try:
        _generate_title_bg(_FencingMC(), mgr, "s1", "u", "a", ctx,
                           background_token=token)
        assert mgr.set_calls == [], "D3：stale token 不得 set_name"
        assert _title_events(ctx) == [], "stale token 不得 append title 事件"
        assert drain() == [], "stale token 不得 queue title"
    finally:
        for fence in holder:
            fence.release()
    print("✅ D3：invoke 后 fence ⇒ 不 set_name/不 append/不 queue")


def test_title_bg_fenced_before_invoke_skips_everything():
    """token 在后台线程开始前已失效：pre-check 即拒绝（invoke 仍可发生）。"""
    ctx = ContextManager("SYS")
    ctx.ensure_epoch("SYS", [])
    token = ctx.acquire_background_token(_OWNER)
    fence = ctx.begin_session_mutation("session_branch.undo")
    calls: list = []

    class _MC:
        def is_enabled(self, spec):
            return True

        def invoke(self, spec, **kwargs):
            calls.append(kwargs)
            return {"title": "不应落地的标题"}

    mgr = _Mgr()
    drain()
    try:
        _generate_title_bg(_MC(), mgr, "s1", "u", "a", ctx,
                           background_token=token)
        assert len(calls) == 1, "invoke 本身不是写入路径（在 fence 前发生）"
        assert mgr.set_calls == [], "D3：stale token 不得 set_name"
        assert _title_events(ctx) == [], "stale token 不得 append title 事件"
        assert drain() == [], "stale token 不得 queue title"
    finally:
        fence.release()
    print("✅ D3：set_name 前校验 token（fence 期间无名称/事件/队列）")


def test_title_bg_normal_marks_event_and_queues():
    """正常后台 title：set_name + sys_internal title（带标记）+ 队列。"""
    ctx = ContextManager("SYS")
    ctx.ensure_epoch("SYS", [])
    token = ctx.acquire_background_token(_OWNER)
    calls: list = []

    class _MC:
        def is_enabled(self, spec):
            return True

        def invoke(self, spec, **kwargs):
            calls.append(kwargs)
            return {"title": "正常标题"}

    mgr = _Mgr()
    drain()
    _generate_title_bg(_MC(), mgr, "s1", "u", "a", ctx,
                       background_token=token)
    assert calls and calls[0].get("background_token") is token, calls
    assert mgr.set_calls == [("s1", "正常标题")], mgr.set_calls
    titles = _title_events(ctx)
    assert len(titles) == 1, [e.kind for e in ctx.events]
    payload = titles[0].payload
    assert payload.get("title") == "正常标题", payload
    assert payload.get("background_sidecall") is True, payload
    assert payload.get("background_owner") == _OWNER, payload
    queued = drain()
    assert [q["kind"] for q in queued] == ["title"], queued
    assert queued[0].get("title") == "正常标题", queued
    assert queued[0].get("persisted") is True, queued
    print("✅ 正常 title：set_name + 标记事件 + 队列（用户可见/模型不可见不变）")


def test_maybe_schedule_title_fence_discards_without_thread():
    """active fence 下取不到 token ⇒ 丢弃、标记保留、不重试、不 queue。"""
    ctx = ContextManager("SYS")
    ctx.ensure_epoch("SYS", [])
    fence = ctx.begin_session_mutation("session_branch.fork")
    session = _Session()
    mgr = _Mgr()
    messages_log = [{"role": "user", "content": "hi"},
                    {"role": "assistant", "content": "yo"}]
    calls: list = []

    class _MC:
        def is_enabled(self, spec):
            return True

        def invoke(self, spec, **kwargs):
            calls.append(kwargs)
            return {"title": "不应发生"}

    drain()
    try:
        scheduled = maybe_schedule_title(
            session=session, session_mgr=mgr, session_id="s1",
            messages_log=messages_log, model_calls=_MC(), context=ctx)
        assert scheduled is False, "active fence 下不得排入 title"
        assert session.checkpoint.get("title_attempted") is True, \
            "D2：title_attempted 保持 true"
        assert calls == [], "未启动线程 ⇒ 零 invoke（不重试）"
        # 同一会话再次调度：already_attempted（不重试/不排队）
        assert maybe_schedule_title(
            session=session, session_mgr=mgr, session_id="s1",
            messages_log=messages_log, model_calls=_MC(), context=ctx) is False
        assert calls == [], "重试路径不得触发 invoke"
        assert mgr.set_calls == [], "不得 set_name"
        assert drain() == [], "不得 queue title"
    finally:
        fence.release()
    print("✅ D2：调度期 fence ⇒ 丢弃 title（标记保留/不重试/不 queue）")


if __name__ == "__main__":
    setup_stdout()
    tests = [
        test_title_sidecall_marks_request_and_result,
        test_stale_token_request_discarded_without_send,
        test_fence_between_request_and_result_discards_result,
        test_title_bg_fenced_after_invoke_skips_set_name_and_queue,
        test_title_bg_fenced_before_invoke_skips_everything,
        test_title_bg_normal_marks_event_and_queues,
        test_maybe_schedule_title_fence_discards_without_thread,
    ]
    failed = 0
    for fn in tests:
        try:
            fn()
        except Exception as exc:  # noqa: BLE001
            failed += 1
            import traceback
            print(f"❌ {fn.__name__} 失败: {exc}")
            traceback.print_exc()
    print()
    if failed:
        print(f"title 写栅栏测试: {len(tests) - failed}/{len(tests)} 通过，"
              f"{failed} 失败 ❌")
        sys.exit(1)
    print(f"title 写栅栏测试全部通过 ✅（{len(tests)} 项）")
