#!/usr/bin/env python3
"""通道 C（SystemModelCall）**跟随切换**守卫（2026-10-20 装配链审计 F8）。

## 缺陷（实测代码路径）

`SystemModelCallService._runtime_for` 曾按 spec 名缓存 `_SpecRuntime`，且**全仓无任何
失效点**（只在 `__init__` 与首次构建时写）⇒ 首次 `invoke` 之后，目标模型 / 凭证 /
SDK 客户端全部**冻结**：

- `/model` `/provider` 切模型后，title / summarize / reviewer 仍打**旧模型**；
- reviewer 的 live `fallback_model` getter 被这层缓存吞掉（`_resolve_targets` 只跑一次）。

## 本测试锁定

同一个 `SystemModelCallService` 实例，**配置改了之后下次解析必须跟随**：

1. 显式 `[model_calls.<name>].model` 改值 → 目标模型跟随；
2. 未配 `model`、靠 `fallback_model` live getter 继承会话模型 → 会话切模型后跟随；
3. `api_key` 改值 → 目标凭证跟随（凭证同样是"冻结即错"的一类）。

零网络：`build_llm_client` 构造 SDK 客户端不发请求，本测试只读 `targets` 元数据。
"""

import sys
import tempfile
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402

from deeparche.product.orch.model_calls import SystemModelCallService  # noqa: E402

TOML_TMPL = """\
[agent]
provider = "p"
model = "{agent_model}"

[providers.p]
base_url = "https://p.invalid/v1"
api_key = "{api_key}"
protocol = "compatible"
default_model = "m1"

[model_calls.reviewer]
enabled = true
provider = "p"
{model_line}

[models.m1]
max_output_tokens = 1111
context_window = 65536

[models.m2]
max_output_tokens = 2222
context_window = 1048576
"""


def _write(work: str, *, agent_model: str, model_line: str,
           api_key: str = "sk-a") -> None:
    d = Path(work) / ".deeparche"
    d.mkdir(parents=True, exist_ok=True)
    (d / "deeparche.toml").write_text(
        TOML_TMPL.format(agent_model=agent_model, model_line=model_line,
                         api_key=api_key),
        encoding="utf-8")


def _target_of(svc: SystemModelCallService) -> dict:
    """解析一次 reviewer 的目标（不发请求）。"""
    spec = svc.spec("reviewer")
    cfg = svc.call_config("reviewer")
    runtime = svc._runtime_for(spec, cfg)
    assert not runtime.unavailable, runtime.unavailable
    t, _client = runtime.targets[0]
    return t


def test_explicit_model_follows_config_change():
    """显式 `model` 改值 ⇒ 同一 service 实例的目标模型必须跟随。"""
    with tempfile.TemporaryDirectory() as work:
        _write(work, agent_model="m1", model_line='model = "m1"')
        svc = SystemModelCallService(work)
        t1 = _target_of(svc)
        assert t1["model"] == "m1", t1["model"]
        assert (t1.get("mcfg") or {}).get("max_output_tokens") == 1111

        _write(work, agent_model="m1", model_line='model = "m2"')
        t2 = _target_of(svc)          # 同一个实例——修复前这里返回缓存的 m1
        assert t2["model"] == "m2", (
            f"切模型后通道 C 仍用旧模型 {t2['model']!r}（审计 F8：运行时缓存未失效）")
        assert (t2.get("mcfg") or {}).get("max_output_tokens") == 2222
    print("✅ 显式 model 跟随配置变化（同实例）")


def test_inherited_model_follows_live_session_model():
    """未配 `model` ⇒ 跟随**会话模型 live getter**（reviewer 成对继承的落点）。"""
    with tempfile.TemporaryDirectory() as work:
        _write(work, agent_model="m1", model_line="")
        live = {"model": "m1"}
        svc = SystemModelCallService(work, fallback_provider="p",
                                     fallback_model=lambda: live["model"])
        assert _target_of(svc)["model"] == "m1"

        live["model"] = "m2"          # 会话 /model 切换
        assert _target_of(svc)["model"] == "m2", (
            "会话切模型后通道 C 未跟随（live getter 被运行时缓存吞掉）")
    print("✅ 继承模型跟随会话 live getter")


def test_api_key_follows_config_change():
    """凭证改值 ⇒ 目标凭证跟随（冻结的凭证会让调用打到旧 key）。"""
    with tempfile.TemporaryDirectory() as work:
        _write(work, agent_model="m1", model_line='model = "m1"', api_key="sk-a")
        svc = SystemModelCallService(work)
        assert _target_of(svc)["api_key"] == "sk-a"

        _write(work, agent_model="m1", model_line='model = "m1"', api_key="sk-b")
        assert _target_of(svc)["api_key"] == "sk-b", "凭证未跟随配置变化"
    print("✅ 凭证跟随配置变化")


if __name__ == "__main__":
    setup_stdout()
    test_explicit_model_follows_config_change()
    test_inherited_model_follows_live_session_model()
    test_api_key_follows_config_change()
    print("\n通道 C 跟随切换守卫全部通过 ✅")
