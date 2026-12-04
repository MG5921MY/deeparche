#!/usr/bin/env python3
"""
LLM 采样参数配置面测试（2026-08-16——A3）。

覆盖：
- resolve_model_config 采样解析（具体模型 > 通配；stop/extra 类型）
- SamplingConfig.merge 字段级覆盖（智能体 > 模型级）
- adapter._merge_sampling 三协议 wire 矩阵 + extra 透传 + 冲突显式报错
- agent.toml [agent] 采样字段解析
- /agent 切换采样覆盖合并（adapter 重建）

运行：python tests/test_llm_sampling.py
"""

import os
import sys
import tempfile
from pathlib import Path

code_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, code_dir)
from deeparche.tests._test_bootstrap import setup_stdout  # 任务E单源

from deeparche.llm.adapter import ProtocolAdapter, SamplingConfig


def test_resolve_model_config_sampling():
    """[models] 采样解析：具体模型 > 通配 > None；stop/extra 类型转换。"""
    from deeparche.orch.model_config import resolve_model_config

    toml_cfg = {"models": {
        "*": {"temperature": 0.7, "stop": ["<END>"]},
        "my-model": {"temperature": 0.2, "extra_body": {"seed": 42}},
    }}
    cfg = resolve_model_config("my-model", toml_cfg, {})
    s = cfg["sampling"]
    assert s.temperature == 0.2, f"具体模型应覆盖通配: {s.temperature}"
    assert s.stop == ["<END>"], "通配 stop 应继承"
    assert s.extra_body == {"seed": 42}, "extra_body 解析"
    assert s.top_p is None and s.frequency_penalty is None, "未配置 = None（不发送）"
    # 仅通配
    cfg2 = resolve_model_config("other", toml_cfg, {})
    assert cfg2["sampling"].temperature == 0.7
    print("✅ resolve_model_config 采样解析（具体>通配 + stop/extra 类型）")


def test_sampling_merge():
    """SamplingConfig.merge：override 非 None 值胜（智能体 > 模型级）。"""
    base = SamplingConfig(temperature=0.7, top_p=0.9, stop=["A"])
    override = SamplingConfig(temperature=0.2)
    merged = base.merge(override)
    assert merged.temperature == 0.2, "override 覆盖"
    assert merged.top_p == 0.9 and merged.stop == ["A"], "未覆盖字段继承"
    assert SamplingConfig().any_set() is False
    assert merged.any_set() is True
    print("✅ SamplingConfig.merge（字段级覆盖——智能体 > 模型级）")


def test_wire_matrix_per_protocol():
    """三协议 wire 矩阵：只发送该协议支持的标准参数。"""
    s = SamplingConfig(temperature=0.5, top_p=0.8, stop=["<E>"],
                       frequency_penalty=0.1, presence_penalty=0.2)
    # compatible：全 5 参数
    a = ProtocolAdapter(protocol="compatible", sampling=s)
    kw = {}
    a._merge_sampling(kw)
    assert kw == {"temperature": 0.5, "top_p": 0.8, "stop": ["<E>"],
                  "frequency_penalty": 0.1, "presence_penalty": 0.2}, kw
    # responses：无 penalty
    a2 = ProtocolAdapter(protocol="responses", sampling=s)
    kw2 = {}
    a2._merge_sampling(kw2)
    assert "frequency_penalty" not in kw2 and "presence_penalty" not in kw2
    assert kw2["temperature"] == 0.5 and kw2["stop"] == ["<E>"]
    # claude：无 penalty 无 top_p？矩阵 = temperature/top_p/stop
    a3 = ProtocolAdapter(protocol="claude", sampling=s)
    kw3 = {}
    a3._merge_sampling(kw3)
    assert set(kw3) == {"temperature", "top_p", "stop"}, kw3
    # None 采样 = 零键
    a4 = ProtocolAdapter(protocol="compatible")
    kw4 = {}
    a4._merge_sampling(kw4)
    assert kw4 == {}, "全 None 不发送"
    print("✅ 三协议 wire 矩阵（compatible 全量 / responses·claude 裁剪 / None 不发送）")


def test_extra_transparent_channels():
    """extra_body/extra_kwargs 透传 + 冲突显式报错。"""
    # openai：extra_body 合并进 kwargs["extra_body"]（保留框架既有键）
    s = SamplingConfig(extra_body={"seed": 123},
                       extra_kwargs={"logprobs": True})
    a = ProtocolAdapter(protocol="compatible", sampling=s)
    kw = {"model": "m", "extra_body": {"thinking": {"type": "enabled"}}}
    a._merge_sampling(kw)
    assert kw["extra_body"] == {"thinking": {"type": "enabled"}, "seed": 123}, kw
    assert kw["logprobs"] is True, "extra_kwargs 直接合并"
    # claude：extra_body 键直接进 kwargs
    a2 = ProtocolAdapter(protocol="claude", sampling=SamplingConfig(
        extra_body={"metadata": {"user_id": "u1"}}))
    kw2 = {"model": "m"}
    a2._merge_sampling(kw2)
    assert kw2["metadata"] == {"user_id": "u1"}
    # 冲突：extra_kwargs 覆盖框架键 → ValueError
    a3 = ProtocolAdapter(protocol="compatible", sampling=SamplingConfig(
        extra_kwargs={"model": "evil"}))
    try:
        a3._merge_sampling({"model": "m"})
        assert False, "extra_kwargs 覆盖框架键应 ValueError"
    except ValueError as exc:
        assert "冲突" in str(exc)
    # 冲突：extra_body 覆盖框架 extra_body 键（thinking）→ ValueError
    a4 = ProtocolAdapter(protocol="compatible", sampling=SamplingConfig(
        extra_body={"thinking": "evil"}))
    try:
        a4._merge_sampling({"extra_body": {"thinking": {"type": "enabled"}}})
        assert False, "extra_body 覆盖框架键应 ValueError"
    except ValueError as exc:
        assert "冲突" in str(exc)
    print("✅ extra 透传通道（openai/claude 语义 + 两类冲突显式报错）")


def test_preset_sampling_parsed():
    """agent.toml [agent] 采样字段解析。"""
    from deeparche.product.orch.agents import load_preset

    work = Path(tempfile.mkdtemp(prefix="preset_samp_"))
    pd = work / "agent1"
    pd.mkdir()
    (pd / "agent.toml").write_text(
        '[agent]\ndescription = "x"\ntemperature = 0.3\nextra_body = { seed = 7 }\n',
        encoding="utf-8")
    preset = load_preset(pd)
    assert preset.sampling is not None
    assert preset.sampling.temperature == 0.3
    assert preset.sampling.extra_body == {"seed": 7}
    # 无采样字段 → None
    pd2 = work / "agent2"
    pd2.mkdir()
    (pd2 / "agent.toml").write_text('[agent]\ndescription = "y"\n',
                                    encoding="utf-8")
    assert load_preset(pd2).sampling is None
    print("✅ agent.toml [agent] 采样字段解析（有/无）")


def test_request_extensions_merge():
    """供应商顶层 body 扩展：compatible/claude 落点 + 冲突显式报错。"""
    def render(m):
        return {k: ("s-1:title" if v == "{affinity_key}" else v)
                for k, v in m.items()}

    a = ProtocolAdapter(
        protocol="compatible", api_key="k", model="m",
        request_extensions={"prompt_cache_key": "{affinity_key}"},
        request_extensions_render=render)
    kw = a._kwargs_compatible([], None, {}, None, stream=False)
    assert kw["extra_body"]["prompt_cache_key"] == "s-1:title", kw
    assert "prompt_cache_key" not in kw, "不得污染框架顶层参数"
    c = ProtocolAdapter(
        protocol="claude", api_key="k", model="m",
        request_extensions={"metadata_user": "{affinity_key}"},
        request_extensions_render=render)
    kwc = c._kwargs_claude([], None, {}, None, stream=False)
    assert kwc["metadata_user"] == "s-1:title", kwc
    try:
        ProtocolAdapter(protocol="compatible",
                        request_extensions={"model": "x"})._kwargs_compatible(
                            [], None, {}, None, stream=False)
    except ValueError as exc:
        assert "保留字段" in str(exc), exc
    else:
        raise AssertionError("保留键必须显式报错")
    print("✅ request_extensions 顶层扩展（compatible/claude/冲突）")
if __name__ == "__main__":
    tests = [
        test_resolve_model_config_sampling,
        test_sampling_merge,
        test_wire_matrix_per_protocol,
        test_extra_transparent_channels,
        test_preset_sampling_parsed,
        test_request_extensions_merge,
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
        print(f"\n采样参数测试: {len(tests) - failed}/{len(tests)} 通过，{failed} 失败")
        sys.exit(1)
    print(f"\n采样参数测试全部通过 ✅（{len(tests)} 项）")
