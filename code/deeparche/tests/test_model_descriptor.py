"""ModelDescriptor 语义守卫（PROP-000038 / DEC-000054）。

判据：
1. 声明 modalities 完整保留，不因协议裁切；
2. responses/claude 下 audio/video = blocked（保留）；compatible 全 available；
3. 协议未登记 => 非 text unknown；
4. video blocked 仍保留 fps/res 配置值；
5. model_map wire -> profile 能力；
6. 运行期 override（thinking/effort/output/context/sampling）优先。

运行：python tests/test_model_descriptor.py
"""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402

from deeparche.llm.adapter import SamplingConfig  # noqa: E402
from deeparche.orch.model_descriptor import (  # noqa: E402
    STATUS_AVAILABLE,
    STATUS_BLOCKED,
    STATUS_UNKNOWN,
    build_model_descriptor,
)

_FULL = {
    "models": {
        "full-model": {
            "name": "全模态模型",
            "aliases": ["fm"],
            "modalities": ["text", "image", "audio", "video"],
            "video_fps": 2.0,
            "video_resolution": "max",
            "thinking": True,
            "thinking_effort": "high",
            "thinking_efforts": ["low", "medium", "high"],
            "max_output_tokens": 4096,
            "context_window": 1000,
            "temperature": 0.7,
            "top_p": 0.9,
        },
        "text-only": {"modalities": ["text"]},
    }
}


def _spec(protocol: str = "responses", model_map=None):
    return SimpleNamespace(id="p", name="Provider", protocol=protocol,
                           model_map=model_map or {})


def _by_modality(desc):
    return {s.modality: s.status for s in desc.modality_statuses}


def test_declared_full_under_responses_blocked():
    desc = build_model_descriptor(_spec("responses"), "full-model", _FULL)
    assert desc.declared_modalities == ("text", "image", "audio", "video")
    statuses = _by_modality(desc)
    assert statuses["text"] == STATUS_AVAILABLE
    assert statuses["image"] == STATUS_AVAILABLE
    assert statuses["audio"] == STATUS_BLOCKED
    assert statuses["video"] == STATUS_BLOCKED
    assert desc.protocol_known is True
    print("✅ responses：声明全量保留，image 可用，audio/video 协议阻断")


def test_compatible_all_available():
    desc = build_model_descriptor(_spec("compatible"), "full-model", _FULL)
    assert set(_by_modality(desc).values()) == {STATUS_AVAILABLE}
    assert desc.protocol_modalities == ("image", "audio", "video")
    print("✅ compatible：全部声明模态 available")


def test_text_only_model():
    desc = build_model_descriptor(_spec("responses"), "text-only", _FULL)
    assert desc.declared_modalities == ("text",)
    assert _by_modality(desc) == {"text": STATUS_AVAILABLE}
    assert desc.video_fps == 2.0  # 配置默认值；presentation 不展示（未声明 video）
    print("✅ 纯文本模型：declared=text")


def test_model_map_wire_to_profile():
    spec = _spec("responses", {"wire-x": "full-model"})
    desc = build_model_descriptor(spec, "wire-x", _FULL)
    assert desc.wire_model == "wire-x"
    assert desc.profile == "full-model"
    assert desc.model_map_applied is True
    assert desc.display_name == "全模态模型"
    assert desc.aliases == ("fm",)
    assert desc.declared_modalities == ("text", "image", "audio", "video")
    print("✅ model_map：wire -> profile 能力/身份")


def test_unknown_protocol_marks_non_text_unknown():
    desc = build_model_descriptor(_spec("future-proto"), "full-model", _FULL)
    assert desc.protocol_known is False
    statuses = _by_modality(desc)
    assert statuses["text"] == STATUS_AVAILABLE
    assert statuses["image"] == STATUS_UNKNOWN
    assert statuses["audio"] == STATUS_UNKNOWN
    assert statuses["video"] == STATUS_UNKNOWN
    print("✅ 未知协议：text available，其余 unknown（不伪造可用）")


def test_video_blocked_keeps_config_values():
    desc = build_model_descriptor(_spec("claude"), "full-model", _FULL)
    assert _by_modality(desc)["video"] == STATUS_BLOCKED
    assert desc.video_fps == 2.0
    assert desc.video_resolution == "max"
    print("✅ video blocked：fps/res 配置值仍保留")


def test_runtime_overrides_win():
    sampling = SamplingConfig(temperature=0.3, top_p=0.5)
    desc = build_model_descriptor(
        _spec("responses"), "full-model", _FULL,
        sampling=sampling, thinking=False, thinking_effort="low",
        max_output_tokens=123, context_window=456)
    assert desc.sampling.temperature == 0.3
    assert desc.sampling.top_p == 0.5
    assert desc.thinking is False
    assert desc.thinking_effort == "low"
    assert desc.max_output_tokens == 123
    assert desc.context_window == 456
    print("✅ 运行期 override：sampling/thinking/effort/output/context")


def test_empty_spec_does_not_fabricate():
    desc = build_model_descriptor(None, "full-model", _FULL)
    assert desc.provider_id == ""
    assert desc.provider_name == ""
    assert desc.protocol == ""
    assert desc.protocol_known is False
    assert _by_modality(desc)["image"] == STATUS_UNKNOWN
    print("✅ 空 spec：身份空、协议未知，不伪造")


def main() -> None:
    setup_stdout()
    test_declared_full_under_responses_blocked()
    test_compatible_all_available()
    test_text_only_model()
    test_model_map_wire_to_profile()
    test_unknown_protocol_marks_non_text_unknown()
    test_video_blocked_keeps_config_values()
    test_runtime_overrides_win()
    test_empty_spec_does_not_fabricate()
    print("\n✅ ModelDescriptor 语义守卫 8/8 通过")


if __name__ == "__main__":
    main()
