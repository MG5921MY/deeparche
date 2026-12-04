#!/usr/bin/env python3
"""供应商解析单源测试（U1 2026-09-16——CLI/服务面共用）。

覆盖：
- `resolve_active_provider` 解析链（显式 > 会话级默认 > 注册表第一个）/ 密钥
  解析与显式覆盖 / 成本预设坏配置告警降级 / 定价产出；
- 失败分派（kind：no_providers / unknown_provider / no_key / model）；
- CLI 薄包装 `_resolve_providers_and_model` 行为对照（guide 注入 / None 返回 /
  提示行——原语义保持）。

运行：python tests/test_provider_resolve.py
"""

import os
import sys
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402

_TOML = {
    "providers": {
        "p1": {"base_url": "https://a.test", "api_key": "${U1_KEY_A}",
               "protocol": "compatible", "models": ["m-a1", "m-a2"],
               "default_model": "m-a1", "pricing": "deepseek"},
        "p2": {"base_url": "https://b.test", "api_key": "${U1_KEY_B}",
               "protocol": "responses", "models": ["m-b1"]},
        "p3": {"base_url": "https://c.test", "api_key": "${U1_KEY_C}",
               "protocol": "compatible"},
    }
}


def test_chain_and_defaults():
    """解析链：显式 > 会话级默认 > 第一个；密钥解析与显式覆盖；定价产出。"""
    from deeparche.product.orch.app import resolve_active_provider

    os.environ["U1_KEY_A"] = "ka"
    os.environ["U1_KEY_B"] = "kb"
    try:
        # ① 显式 provider/model
        r = resolve_active_provider(_TOML, provider="p2", model="m-b1")
        assert r.spec.name == "p2" and r.model == "m-b1" and r.api_key == "kb"
        assert set(r.providers) == {"p1", "p2", "p3"}, "providers 全表透出"
        assert r.pricing is not None, "定价产出（pricing_for）"
        # ② 会话级默认（服务面参数面）
        r2 = resolve_active_provider(_TOML, default_provider="p2")
        assert r2.spec.name == "p2" and r2.model == "m-b1", "default_provider 生效"
        # ③ 注册表第一个（CLI/服务面共同缺省）
        r3 = resolve_active_provider(_TOML)
        assert r3.spec.name == "p1" and r3.model == "m-a1" and r3.api_key == "ka"
        # ④ 显式 api_key 覆盖（跳过 env 解析——环境无变量也可）
        os.environ.pop("U1_KEY_A")
        r4 = resolve_active_provider(_TOML, provider="p1", api_key="explicit")
        assert r4.api_key == "explicit"
    finally:
        os.environ.pop("U1_KEY_A", None)
        os.environ.pop("U1_KEY_B", None)
    print("✅ 解析链（显式>会话级>第一个；密钥覆盖；定价产出）")


def test_failure_kinds():
    """失败分派：no_providers / unknown_provider / no_key / model。"""
    from deeparche.product.orch.app import (
        ProviderResolutionError,
        resolve_active_provider,
    )

    def kind_of(toml, **kw):
        try:
            resolve_active_provider(toml, **kw)
            assert False, "应抛 ProviderResolutionError"
        except ProviderResolutionError as exc:
            return exc.kind, exc.api_key_env, str(exc)

    k, _, msg = kind_of({"providers": {}})
    assert k == "no_providers" and "example.toml" in msg
    k, _, msg = kind_of(_TOML, provider="ghost")
    assert k == "unknown_provider" and "ghost" in msg
    k, env, msg = kind_of(_TOML, provider="p1")  # U1_KEY_A 未设置
    assert k == "no_key" and env == "U1_KEY_A" and "U1_KEY_A" in msg
    # 模型错误（显式不在列表 / 未限定且无默认——凭证已备）
    os.environ["U1_KEY_A"] = "ka"
    os.environ["U1_KEY_C"] = "kc"
    try:
        k, _, _ = kind_of(_TOML, provider="p1", model="ghost-model")
        assert k == "model", f"列表外模型应报 model: {k}"
        k, _, _ = kind_of(_TOML, provider="p3")  # 无 models 无默认
        assert k == "model", f"无默认模型应报 model: {k}"
    finally:
        os.environ.pop("U1_KEY_A", None)
        os.environ.pop("U1_KEY_C", None)
    # ProviderResolutionError ⊂ ValueError（既有调用方 catch ValueError 兼容）
    assert issubclass(ProviderResolutionError, ValueError)
    print("✅ 失败分派（四 kind + ValueError 兼容）")


def test_cost_preset_bad_config_degrades():
    """坏成本预设：warnings 可见 + 默认价格继续（两面同源语义）。"""
    import warnings as _w

    from deeparche.product.orch.app import resolve_active_provider

    os.environ["U1_KEY_A"] = "ka"
    bad = dict(_TOML)
    bad["cost"] = {"presets": "not-a-table"}  # load_cost_presets 应拒绝
    try:
        with _w.catch_warnings(record=True) as rec:
            _w.simplefilter("always")
            r = resolve_active_provider(bad, provider="p1")
        assert r.cost_presets == {}, "降级为空预设"
        assert any("成本预设配置错误" in str(x.message) for x in rec), \
            "坏配置必须可见（warnings）"
    finally:
        os.environ.pop("U1_KEY_A", None)
    print("✅ 坏成本预设（warnings 可见 + 默认价格降级）")


def test_cli_wrapper_parity():
    """CLI 薄包装：guide 注入分支 / None 返回 / model 提示行（原语义保持）。"""
    from types import SimpleNamespace

    from deeparche.product.orch.app import _resolve_providers_and_model

    lines: list = []
    emit = lambda t, lv="info": lines.append((lv, t))  # noqa: E731
    args = SimpleNamespace(provider=None, model=None)

    # ① 无供应商 + 无 guide → None + 含 --auth 提示
    r = _resolve_providers_and_model(args, {"providers": {}}, emit=emit)
    assert r is None and any("--auth" in t for _, t in lines)

    # ② 无供应商 + guide → guide(None) 被调（sys.exit 语义）
    calls: list = []

    def guide(key_env):
        calls.append(key_env)
        raise SystemExit(2)

    try:
        _resolve_providers_and_model(args, {"providers": {}}, emit=emit, guide=guide)
        assert False, "guide 分支应退出"
    except SystemExit:
        pass
    assert calls == [None], f"guide(None): {calls}"

    # ③ 缺凭证 + guide → guide(api_key)
    os.environ.pop("U1_KEY_A", None)
    calls.clear()
    args1 = SimpleNamespace(provider="p1", model=None)
    try:
        _resolve_providers_and_model(args1, _TOML, emit=emit, guide=guide)
        assert False
    except SystemExit:
        pass
    assert calls == ["U1_KEY_A"], calls

    # ④ 正常路径：六元组（与单源同值；2026-10-20 item 2 增 pricing_source）
    os.environ["U1_KEY_A"] = "ka"
    try:
        r2 = _resolve_providers_and_model(SimpleNamespace(provider="p1", model="m-a2"),
                                          _TOML, emit=emit)
        assert r2 is not None and len(r2) == 6
        providers, spec, model, presets, pricing, pricing_source = r2
        assert spec.name == "p1" and model == "m-a2"
        assert pricing_source  # 定价来源非空（启动台 RUNTIME/Pricing 的数据源）
    finally:
        os.environ.pop("U1_KEY_A", None)

    # ⑤ 模型错误 → 提示行（原 CLI 文案；凭证已备）
    os.environ["U1_KEY_A"] = "ka"
    try:
        args3 = SimpleNamespace(provider="p1", model="not-in-list")
        r3 = _resolve_providers_and_model(args3, _TOML, emit=emit)
        assert r3 is None
        assert any("/model 切换" in t for _, t in lines), "model 错误提示行"
    finally:
        os.environ.pop("U1_KEY_A", None)
    print("✅ CLI 薄包装（guide(None)/guide(env)/五元组/提示行）")


if __name__ == "__main__":
    tests = [
        test_chain_and_defaults,
        test_failure_kinds,
        test_cost_preset_bad_config_degrades,
        test_cli_wrapper_parity,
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
        print(f"\n供应商解析单源: {len(tests) - failed}/{len(tests)} 通过，{failed} 失败")
        sys.exit(1)
    print(f"\n供应商解析单源全部通过 ✅（{len(tests)} 项）")
