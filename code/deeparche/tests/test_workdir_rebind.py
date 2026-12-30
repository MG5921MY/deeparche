#!/usr/bin/env python3
"""服务面工作区切换（2026-09-30 建；2026-10-15 **语义升级：重装配 + 新会话**）。

用户实测原案（2026-09-30）：「新建任务 指定目录 无效 会话依然在首次 work-dir，
让模型执行 pwd 也没有改变」。根因：`work_dir` 在构造期被固化进 sandbox / 工具注册
闭包 / 渲染上下文 / 会话目录 / 装配产物——仅改 `rt.work_dir` 只影响**显示面**。

2026-10-15 升级（用户裁定）：切工作区**不是**"改一个执行目录"，而是**等价于用新
work_dir 重启**——重装配（配置/权限/指令/技能/MCP/沙箱/工具）+ **开新会话**。
序列单源在 `product/orch/reload.py`（归一化 / 信任门禁 / 幂等 / 结果契约）。

判据：
  W1 门禁：未登记目标 ⇒ `{ok: False, error: "untrusted"}`（与 `/cd` **同一判据**）
  W2 重装配生效：登记后切换 ⇒ `work_dir` / `sandbox.work_dir` / 会话目录跟随
     + **新会话 id**（`assemble_session` 本身建会话）
  W3 幂等：同目录重复调用 = `noop: True` 且 `rebuilt == []`
  W4 诚实边界：`rebuilt` 显式列出（装配覆盖全部工作区绑定面 ⇒ `not_rebuilt == []`）

运行：python tests/test_workdir_rebind.py
"""

import os
import pathlib
import shutil
import sys
import tempfile

code_dir = pathlib.Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))

import deeparche.orch.providers as providers_mod
from deeparche.core.types import Usage
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: F401


class _FakeAdapter:
    """最小假适配器（自持——不依赖其它测试模块）。"""

    model = "fake-model"
    base_url = "https://fake.local/v1"
    api_key = "k"
    thinking = None
    timeout = 120.0
    max_retries = 3
    append_suffix = True
    headers: dict = {}
    prompt_cache = None
    _client = None

    def __init__(self):
        self.calls = 0

    def chat(self, messages, tools=None, capabilities=None, format=None):
        return "回答", None, None, None, "stop"

    def chat_stream(self, messages, tools=None, capabilities=None, format=None,
                    **kwargs):
        self.calls += 1
        yield {"type": "text", "delta": "ok"}
        yield {"type": "done", "usage": Usage(input_tokens=1, output_tokens=1)}


_PROV = ('[providers.fake]\nbase_url = "https://fake.invalid/v1"\n'
         'api_key = "${RELOAD_TEST_KEY}"\nprotocol = "compatible"\nmodels = ["m"]\n')


_USER_ENV_KEYS = ("HOME", "USERPROFILE", "APPDATA")


def _isolated_registry(target):
    """用户级配置指向隔离 HOME（不碰真实 `~/.deeparche/deeparche.toml`）。"""
    if isinstance(target, pathlib.Path):
        home = target.parent / "user_home"
        home.mkdir(parents=True, exist_ok=True)
        saved = {k: os.environ.get(k) for k in _USER_ENV_KEYS}
        for key in saved:
            os.environ[key] = str(home)
        return saved
    for key, value in target.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value
    return None


def _ws() -> pathlib.Path:
    d = pathlib.Path(tempfile.mkdtemp(prefix="reload_"))
    (d / ".deeparche").mkdir(parents=True, exist_ok=True)
    (d / ".deeparche" / "deeparche.toml").write_text(_PROV, encoding="utf-8")
    return d


def _runtime(work: pathlib.Path):
    from deeparche.product.api import ProductRuntime
    # subprocess 沙箱：带 work_dir 属性（passthrough 的 SandboxRunner 无此属性，
    # 而 W2 要断言"沙箱跟随目标目录"）
    return ProductRuntime(provider="fake", model="m", api_key="k", work_dir=str(work),
                          sandbox_mode="subprocess", load_env=False)


def test_w1_gate_rejects_unregistered():
    """未登记目标 ⇒ 序列门禁拒绝（与 `/cd` 同一判据——路径单一）。"""
    os.environ.setdefault("RELOAD_TEST_KEY", "k")
    orig_ad = providers_mod.build_adapter
    providers_mod.build_adapter = lambda **k: _FakeAdapter()
    root = pathlib.Path(tempfile.mkdtemp(prefix="reload_reg_"))
    orig_reg = _isolated_registry(root / "deeparche.toml")
    d1, d2 = _ws(), _ws()
    try:
        rt = _runtime(d1)
        res = rt.reload_workspace(str(d2))
        assert res.get("ok") is False and res.get("error") == "untrusted", res
        assert pathlib.Path(rt.work_dir).name == d1.name, "拒绝后不得改 work_dir"
        rt.close()
        print("✅ W1 门禁：未登记目标 ⇒ 拒绝（不静默、不改状态）")
    finally:
        providers_mod.build_adapter = orig_ad
        _isolated_registry(orig_reg)
        for d in (d1, d2, root):
            shutil.rmtree(d, ignore_errors=True)


def test_w2_w3_rebuild_effect_and_idempotent():
    """登记后切换 ⇒ 重装配生效 + 新会话；同目录重复 ⇒ no-op。"""
    os.environ.setdefault("RELOAD_TEST_KEY", "k")
    orig_ad = providers_mod.build_adapter
    providers_mod.build_adapter = lambda **k: _FakeAdapter()
    root = pathlib.Path(tempfile.mkdtemp(prefix="reload_reg_"))
    orig_reg = _isolated_registry(root / "deeparche.toml")
    d1, d2 = _ws(), _ws()
    try:
        from deeparche.product.orch.workspaces import add_workspace
        add_workspace(str(d1))
        add_workspace(str(d2))
        rt = _runtime(d1)
        assert pathlib.Path(str(rt.sandbox.work_dir)).name == d1.name
        sid_before = rt.session_id
        res = rt.reload_workspace(str(d2))
        assert res["ok"] is True, res
        assert pathlib.Path(rt.work_dir).name == d2.name
        assert pathlib.Path(str(rt.sandbox.work_dir)).name == d2.name, "沙箱须跟随"
        assert pathlib.Path(str(rt.session_mgr.sessions_dir)).parent.name == ".deeparche"
        assert res.get("session_id"), "重装配应产出新会话（assemble_session 建会话）"
        assert res["session_id"] != sid_before, "切工作区 = 新会话"
        rebuilt = set(res["rebuilt"])
        for k in ("workspace", "session", "commands", "tool_view"):
            assert k in rebuilt, f"{k} 应重建：{res['rebuilt']}"
        assert "hot_reload" in rebuilt, res
        reasons = {item["item"]: item["reason"]
                   for item in res["not_rebuilt"]}
        assert "hot_reload" not in reasons, res
        assert reasons.get("channel_tools"), res
        assert all(item.get("reason") for item in res["not_rebuilt"]), res
        assert res["preserved"] == [{"item": "on_approval", "state": "live"}], res
        assert res["queue"] == "cleared", res
        # 幂等（同目录重复调用）
        res2 = rt.reload_workspace(str(d2))
        assert res2["noop"] is True and res2["rebuilt"] == [], res2
        assert res2["queue"] == "preserved", res2
        rt.close()
        print("✅ W2/W3 重装配生效（work_dir/sandbox/会话目录 + 新会话）+ 幂等")
    finally:
        providers_mod.build_adapter = orig_ad
        _isolated_registry(orig_reg)
        for d in (d1, d2, root):
            shutil.rmtree(d, ignore_errors=True)


def test_w4_honest_boundary():
    """`rebuilt` 显式列出实际执行项；未执行项按 `{item, reason}` 报告。"""
    os.environ.setdefault("RELOAD_TEST_KEY", "k")
    orig_ad = providers_mod.build_adapter
    providers_mod.build_adapter = lambda **k: _FakeAdapter()
    root = pathlib.Path(tempfile.mkdtemp(prefix="reload_reg_"))
    orig_reg = _isolated_registry(root / "deeparche.toml")
    d1, d2 = _ws(), _ws()
    try:
        from deeparche.product.orch.workspaces import add_workspace
        add_workspace(str(d1))
        add_workspace(str(d2))
        rt = _runtime(d1)
        res = rt.reload_workspace(str(d2))
        assert res["not_rebuilt"], "未重建项必须显式报告（不猜）"
        assert all(set(item) >= {"item", "reason"} and item["reason"]
                   for item in res["not_rebuilt"]), res
        assert {item["item"] for item in res["not_rebuilt"]} == {
            "channel_tools"}, res
        assert res["rebuilt"], "rebuilt 必须显式列出"
        rt.close()
        print("✅ W4 诚实边界（rebuilt 显式；未重建项带原因）")
    finally:
        providers_mod.build_adapter = orig_ad
        _isolated_registry(orig_reg)
        for d in (d1, d2, root):
            shutil.rmtree(d, ignore_errors=True)


if __name__ == "__main__":
    setup_stdout()
    tests = [test_w1_gate_rejects_unregistered,
             test_w2_w3_rebuild_effect_and_idempotent,
             test_w4_honest_boundary]
    failed = 0
    for fn in tests:
        try:
            fn()
        except Exception as exc:  # noqa: BLE001 —— 运行器须跑完全部用例
            failed += 1
            import traceback
            print(f"❌ {fn.__name__} 失败: {exc}")
            traceback.print_exc()
    if failed:
        print(f"\n工作区切换测试: {len(tests) - failed}/{len(tests)} 通过，{failed} 失败")
        sys.exit(1)
    print(f"\n工作区切换测试全部通过 ✅（{len(tests)} 项）")
