"""ModelPresentation 投影守卫（PROP-000038 / DEC-000054）。

判据：
1. detail / compact / startup 字段集合符合投影契约；
2. modalities 状态只标（协议阻断）/（协议未知），声明不裁剪；
3. video 行仅在声明 video 时出现（blocked 不隐藏 fps/res）；
4. 不输出（配置值）（未启用）（协议不发送）；
5. sampling 只展示标量键；profile 仅在 model_map 命中时出现。

运行：python tests/test_model_presentation.py
"""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402

from deeparche.llm.adapter import SamplingConfig  # noqa: E402
from deeparche.orch.model_descriptor import build_model_descriptor  # noqa: E402
from deeparche.product.orch.model_presentation import (  # noqa: E402
    present_model,
)

_TOML = {
    "models": {
        "full-model": {
            "name": "全模态模型",
            "aliases": ["fm"],
            "modalities": ["text", "image", "audio", "video"],
            "video_fps": 2.0,
            "video_resolution": "default",
            "thinking": True,
            "thinking_effort": "high",
            "thinking_efforts": ["low", "medium", "high"],
            "max_output_tokens": 131072,
            "context_window": 1048576,
            "temperature": 0.7,
            "top_p": 0.9,
        },
        "text-only": {"modalities": ["text"]},
    }
}

_FORBIDDEN = ("（配置值）", "（未启用）", "（协议不发送）")


def _desc(protocol="responses", wire="full-model", model_map=None, **kw):
    spec = SimpleNamespace(id="p", name="Provider", protocol=protocol,
                           model_map=model_map or {})
    return build_model_descriptor(spec, wire, _TOML, **kw)


def _map(fields):
    return {f.key: f.value for f in fields}


def test_detail_fields_and_modalities():
    fields = present_model(_desc("responses"), "detail")
    keys = [f.key for f in fields]
    assert keys == ["model", "name", "protocol", "modalities", "video",
                    "context_window", "max_output_tokens", "thinking",
                    "thinking_efforts", "sampling"], keys
    got = _map(fields)
    assert got["name"] == "全模态模型"
    assert got["modalities"] == \
        "text · image · audio（协议阻断） · video（协议阻断）"
    assert got["video"] == "fps=2.0 resolution=default"
    assert got["context_window"] == "1048576"
    assert got["max_output_tokens"] == "131072"
    assert got["thinking"] == "on (high)"
    assert got["thinking_efforts"] == "low/medium/high"
    assert got["sampling"] == "temperature=0.7 · top_p=0.9"
    assert "（协议未知）" not in " ".join(got.values())
    print("✅ detail：字段齐全 + modalities 状态 + video/sampling")


def test_compact_and_startup_fields():
    compact = _map(present_model(_desc("responses"), "compact"))
    assert list(compact) == ["model", "protocol", "modalities", "video",
                             "context_window", "max_output_tokens", "thinking"]
    assert compact["protocol"] == "responses"
    assert compact["video"] == "fps=2.0 resolution=default"
    assert "sampling" not in compact and "name" not in compact
    startup = _map(present_model(_desc("responses"), "startup"))
    assert list(startup) == ["model", "modalities",
                             "context_window", "max_output_tokens"]
    assert "name" not in startup
    print("✅ compact/startup：compact 含 protocol/video；startup 字段集合正确")


def test_display_name_only_detail_and_no_aliases():
    detail_fields = present_model(_desc("responses"), "detail")
    detail = _map(detail_fields)
    assert detail["name"] == "全模态模型"
    assert all(f.key != "aliases" for f in detail_fields), detail_fields
    assert "fm" not in " ".join(detail.values()), "aliases 不应展示"
    # name 未配置（text-only）== profile -> 不显示
    plain = _map(present_model(_desc("responses", wire="text-only"), "detail"))
    assert "name" not in plain, plain
    # name == profile -> 不显示
    same_toml = {"models": {"same-name": {"name": "same-name"}}}
    same = build_model_descriptor(
        SimpleNamespace(id="p", name="Provider", protocol="responses",
                        model_map={}), "same-name", same_toml)
    assert "name" not in _map(present_model(same, "detail"))
    print("✅ display_name：仅 detail 且 ≠ profile/wire；aliases 不展示")


def test_video_only_when_declared():
    text = _map(present_model(_desc("responses", wire="text-only"), "detail"))
    assert "video" not in text, text
    text_compact = _map(present_model(_desc("responses", wire="text-only"),
                                      "compact"))
    assert "video" not in text_compact, text_compact
    full = _map(present_model(_desc("claude"), "detail"))
    assert full["video"] == "fps=2.0 resolution=default"
    assert "audio（协议阻断）" in full["modalities"]
    print("✅ video 行只在声明 video 时出现（detail/compact；blocked 仍展示 fps/res）")


def test_compatible_has_no_blocked_suffix():
    got = _map(present_model(_desc("compatible"), "detail"))
    assert got["modalities"] == "text · image · audio · video", got
    print("✅ compatible：无阻断标记")


def test_unknown_protocol_suffix():
    got = _map(present_model(_desc("future-proto"), "detail"))
    assert got["modalities"] == \
        "text · image（协议未知） · audio（协议未知） · video（协议未知）"
    print("✅ 未知协议：非 text 标（协议未知）")


def test_profile_only_when_model_map_applied():
    mapped = _map(present_model(
        _desc("responses", wire="wire-x",
              model_map={"wire-x": "full-model"}), "detail"))
    assert mapped["profile"] == "full-model"
    plain = _map(present_model(_desc("responses", wire="text-only"), "detail"))
    assert "profile" not in plain
    print("✅ profile 仅在 model_map 命中且不同 wire 时出现")


def test_no_redundant_markers_and_sampling_scalar_only():
    fields = present_model(_desc("responses"), "detail")
    text = " ".join(f.label + ":" + f.value for f in fields)
    for marker in _FORBIDDEN:
        assert marker not in text, f"出现冗余标记 {marker}: {text}"
    sampling = SamplingConfig(temperature=0.2,
                              extra_body={"secret_body": 1},
                              extra_kwargs={"secret_kw": 2})
    got = _map(present_model(
        _desc("responses", sampling=sampling), "detail"))
    assert got["sampling"] == ("temperature=0.2 · extra_body=secret_body · "
                               "extra_kwargs=secret_kw"), got["sampling"]
    assert "=1" not in got["sampling"] and "=2" not in got["sampling"], \
        "extra 值不得倾倒"
    default = _map(present_model(_desc("responses", wire="text-only"), "detail"))
    assert default["sampling"] == "default"
    print("✅ 无冗余标记；extra 只显示键名、不倾倒值；空为 default")


def test_sampling_stop_only_is_not_default():
    one = SamplingConfig(stop=["END"])
    got = _map(present_model(_desc("responses", sampling=one), "detail"))
    assert got["sampling"] == "stop=END", got["sampling"]
    assert got["sampling"] != "default"
    multi = SamplingConfig(stop=["END", "STOP"])
    got2 = _map(present_model(_desc("responses", sampling=multi), "detail"))
    assert got2["sampling"] == "stop=END,STOP", got2["sampling"]
    print("✅ sampling stop-only：不误报 default（单/多值）")


def test_sampling_extra_only_is_not_default():
    body = SamplingConfig(extra_body={"foo": 1})
    got = _map(present_model(_desc("responses", sampling=body), "detail"))
    assert got["sampling"] == "extra_body=foo", got["sampling"]
    assert "=1" not in got["sampling"], "extra_body 值不得倾倒"
    kwargs = SamplingConfig(extra_kwargs={"bar": 2})
    got2 = _map(present_model(_desc("responses", sampling=kwargs), "detail"))
    assert got2["sampling"] == "extra_kwargs=bar", got2["sampling"]
    assert "=2" not in got2["sampling"], "extra_kwargs 值不得倾倒"
    print("✅ sampling extra-only：不误报 default；仅键名")


def test_thinking_off_and_missing_context():
    desc = _desc("responses", wire="text-only", thinking=False)
    got = _map(present_model(desc, "compact"))
    assert got["thinking"] == "off"
    assert got["context_window"] == "（未配置）" or got["context_window"]
    # text-only 未配置 context -> 默认 262144（resolve_model_config 兜底）
    assert got["context_window"] == "262144"
    print("✅ thinking off 直接表达；context 走配置真源（无 low 猜测）")


def main() -> None:
    setup_stdout()
    test_detail_fields_and_modalities()
    test_compact_and_startup_fields()
    test_display_name_only_detail_and_no_aliases()
    test_video_only_when_declared()
    test_compatible_has_no_blocked_suffix()
    test_unknown_protocol_suffix()
    test_profile_only_when_model_map_applied()
    test_no_redundant_markers_and_sampling_scalar_only()
    test_sampling_stop_only_is_not_default()
    test_sampling_extra_only_is_not_default()
    test_thinking_off_and_missing_context()
    print("\n✅ ModelPresentation 投影守卫 11/11 通过")


if __name__ == "__main__":
    main()
