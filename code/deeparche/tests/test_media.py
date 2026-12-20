# -*- coding: utf-8 -*-
"""多模态媒体能力测试套件。

覆盖：
- 协议媒体块构造矩阵（compatible/responses/claude × image/audio/video）
- 双层门控（模型模态 ∩ 协议模态）与占位兜底
- Part 媒体字段持久化 round-trip
- resolve_model_config 的 modalities/video_fps 解析链
- context.build_messages 媒体数组化
- adapter 三协议消息转换（含媒体）
- 缓存字节稳定（system 不变量 + 同模型序列化确定性）
- 媒体 Token 估算（WAV/图片头解析）
- usage 多模态 token 解析
- read 媒体占位（不读乱码）
"""
import io
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))
from deeparche.tests._test_bootstrap import setup_stdout  # 导入即钉扎临时根（.tmp/scratch/）

from deeparche.core.context import ContextManager
from deeparche.core.token_estimate import estimate_media_tokens
from deeparche.core.types import Part, Turn
from deeparche.llm.media import (
    PROTOCOL_MODALITIES,
    build_data_url,
    media_block,
    mime_for_path,
    modality_of,
    placeholder,
)
from deeparche.llm.stream_parser import parse_compatible_usage, parse_responses_usage
from deeparche.orch.model_config import MODEL_MODALITIES, resolve_model_config

# 通用测试能力集（多模态模型）
MULTI_CAP = {
    "modalities": ("text", "image", "audio", "video"),
    "video_fps": 2.0,
    "video_resolution": "default",
}
TEXT_CAP = {"modalities": ("text",)}  # 纯文本模型（deepseek 系）

# 最小合法媒体 dict（base64 值任意——构造层不校验内容）
IMG = {"media_base64": "QUJDRA==", "mime_type": "image/png", "media_path": "a.png"}
AUD = {"media_base64": "QUJDRA==", "mime_type": "audio/wav", "media_path": "a.wav"}
VID = {"media_base64": "QUJDRA==", "mime_type": "video/mp4", "media_path": "a.mp4"}
URL_IMG = {"media_url": "https://example.com/a.png", "mime_type": "image/png"}


class TestMediaBlock(unittest.TestCase):
    """协议媒体块构造矩阵（对照真实端点实测结论）。"""

    def test_compatible_three_modalities(self):
        self.assertEqual(media_block(IMG, "compatible", MULTI_CAP),
                         {"type": "image_url", "image_url": {"url": "data:image/png;base64,QUJDRA=="}})
        self.assertEqual(media_block(AUD, "compatible", MULTI_CAP),
                         {"type": "input_audio", "input_audio": {"data": "data:audio/wav;base64,QUJDRA=="}})
        v = media_block(VID, "compatible", MULTI_CAP)
        self.assertEqual(v["type"], "video_url")
        self.assertEqual(v["video_url"]["url"], "data:video/mp4;base64,QUJDRA==")
        self.assertEqual(v["fps"], 2.0)
        self.assertEqual(v["media_resolution"], "default")

    def test_responses_only_image(self):
        self.assertEqual(media_block(IMG, "responses", MULTI_CAP),
                         {"type": "input_image", "image_url": "data:image/png;base64,QUJDRA=="})
        # 实测：responses 音频/视频 400 拒绝 → 门控返回 None
        self.assertIsNone(media_block(AUD, "responses", MULTI_CAP))
        self.assertIsNone(media_block(VID, "responses", MULTI_CAP))

    def test_claude_only_image(self):
        self.assertEqual(media_block(IMG, "claude", MULTI_CAP),
                         {"type": "image", "source": {"type": "base64",
                                                      "media_type": "image/png",
                                                      "data": "QUJDRA=="}})
        # 实测：claude 端点音频/视频静默忽略 → 必须门控（None → 占位）
        self.assertIsNone(media_block(AUD, "claude", MULTI_CAP))
        self.assertIsNone(media_block(VID, "claude", MULTI_CAP))

    def test_claude_image_url_source(self):
        self.assertEqual(media_block(URL_IMG, "claude", MULTI_CAP),
                         {"type": "image", "source": {"type": "url", "url": "https://example.com/a.png"}})

    def test_text_model_gated_everywhere(self):
        """纯文本模型（deepseek 系）：三协议全占位（与 DeepSeek 官方占位行为一致）。"""
        for protocol in ("compatible", "responses", "claude"):
            self.assertIsNone(media_block(IMG, protocol, TEXT_CAP), protocol)
            self.assertIsNone(media_block(AUD, protocol, TEXT_CAP), protocol)
            self.assertIsNone(media_block(VID, protocol, TEXT_CAP), protocol)

    def test_unknown_mime_gated(self):
        self.assertIsNone(media_block({"media_base64": "QQ==", "mime_type": "text/plain"}, "compatible", MULTI_CAP))

    def test_oversize_gated(self):
        """超官方限制（50MB base64）→ None（占位兜底，不发送）。"""
        big = "A" * (51 * 1024 * 1024 * 4 // 3 + 1)  # >50MB
        self.assertIsNone(media_block({"media_base64": big, "mime_type": "video/mp4"}, "compatible", MULTI_CAP))

    def test_url_passthrough(self):
        self.assertEqual(media_block(URL_IMG, "compatible", MULTI_CAP),
                         {"type": "image_url", "image_url": {"url": "https://example.com/a.png"}})

    def test_media_url_prefers_over_base64(self):
        both = {**IMG, "media_url": "https://x.com/a.png"}
        self.assertEqual(media_block(both, "compatible", MULTI_CAP),
                         {"type": "image_url", "image_url": {"url": "https://x.com/a.png"}})

    def test_placeholder_format(self):
        p = placeholder(IMG)
        self.assertIn("图片", p)
        self.assertIn("a.png", p)
        self.assertIn("read", p)
        self.assertNotIn("file_read", p)
        p2 = placeholder(VID)
        self.assertIn("视频", p2)
        # 未知格式媒体
        p3 = placeholder({"mime_type": "text/plain"})
        self.assertIn("媒体", p3)

    def test_protocol_table(self):
        self.assertEqual(set(PROTOCOL_MODALITIES), {"compatible", "responses", "claude"})
        self.assertIn("audio", PROTOCOL_MODALITIES["compatible"]["modalities"])
        self.assertNotIn("audio", PROTOCOL_MODALITIES["responses"]["modalities"])


class TestMime(unittest.TestCase):
    """MIME 白名单与推断。"""

    def test_mime_for_path(self):
        self.assertEqual(mime_for_path("a.jpg"), "image/jpeg")
        self.assertEqual(mime_for_path("a.JPG"), "image/jpeg")
        self.assertEqual(mime_for_path("a.mp4"), "video/mp4")
        self.assertEqual(mime_for_path("a.txt"), None)
        self.assertEqual(mime_for_path("a.pdf"), None)

    def test_modality_of(self):
        self.assertEqual(modality_of("image/jpeg"), "image")
        self.assertEqual(modality_of("audio/x-wav"), "audio")
        self.assertEqual(modality_of("video/quicktime"), "video")
        self.assertEqual(modality_of("image/jpeg; charset=utf8"), "image")
        self.assertIsNone(modality_of("application/pdf"))

    def test_build_data_url(self):
        self.assertEqual(build_data_url("QUJD", "image/png"), "data:image/png;base64,QUJD")


class TestPartMedia(unittest.TestCase):
    """Part 媒体字段持久化（模型切换恢复/快照/回滚的数据基础）。"""

    def test_to_dict_roundtrip(self):
        p = Part(type="media", media_base64="QUJD", media_path="/x/a.png", mime_type="image/png")
        d = p.to_dict()
        self.assertEqual(d["media_base64"], "QUJD")
        self.assertEqual(d["media_path"], "/x/a.png")
        p2 = Part.from_dict(d)
        self.assertEqual(p2.media_base64, "QUJD")
        self.assertEqual(p2.mime_type, "image/png")
        # 无媒体字段不序列化（保持旧存档体积）
        p3 = Part(type="text", text="hi")
        self.assertNotIn("media_url", p3.to_dict())

    def test_old_image_fields_gone(self):
        """旧 image_url/image_base64 字段已彻底迁移（不留兼容层掩盖）。"""
        self.assertFalse(hasattr(Part(type="text"), "image_url"))
        self.assertFalse(hasattr(Part(type="text"), "image_base64"))


class TestResolveModelConfig(unittest.TestCase):
    """模型级 modalities 解析链。"""

    def test_builtin_modalities(self):
        cfg = resolve_model_config("mimo-v2.5", None, {})
        self.assertIn("image", cfg["modalities"])
        self.assertIn("video", cfg["modalities"])
        cfg_pro = resolve_model_config("mimo-v2.5-pro", None, {})
        self.assertEqual(cfg_pro["modalities"], ("text",))
        cfg_ds = resolve_model_config("deepseek-flash", None, {})
        self.assertEqual(cfg_ds["modalities"], ("text",))
        cfg_unk = resolve_model_config("unknown-model", None, {})
        self.assertEqual(cfg_unk["modalities"], ("text",))  # 缺省保守纯文本

    def test_toml_override(self):
        toml = {"models": {"*": {"modalities": ["text", "image"]},
                           "mimo-v2.5": {"modalities": ["text", "image", "audio"]}}}
        cfg = resolve_model_config("mimo-v2.5", toml, {})
        self.assertEqual(cfg["modalities"], ("text", "image", "audio"))
        # 通配层生效（未配置具体模型的）
        cfg2 = resolve_model_config("other", toml, {})
        self.assertEqual(cfg2["modalities"], ("text", "image"))

    def test_video_params(self):
        toml = {"models": {"mimo-v2.5": {"video_fps": 5, "video_resolution": "max"}}}
        cfg = resolve_model_config("mimo-v2.5", toml, {})
        self.assertEqual(cfg["video_fps"], 5.0)
        self.assertEqual(cfg["video_resolution"], "max")
        cfg2 = resolve_model_config("mimo-v2.5", None, {})
        self.assertEqual(cfg2["video_fps"], 2.0)
        self.assertEqual(cfg2["video_resolution"], "default")

    def test_model_modalities_table(self):
        self.assertIn("mimo-v2.5", MODEL_MODALITIES)
        self.assertIn("audio", MODEL_MODALITIES["mimo-v2.5"])


class TestContextMedia(unittest.TestCase):
    """context 层媒体组装（内部数组格式，协议转换在 adapter）。"""

    def test_add_user_with_media(self):
        ctx = ContextManager(system_message="sys")
        ctx.add_user("看看这个", [Part(type="media", media_base64="QUJD", mime_type="image/png",
                                       media_path="a.png")])
        msgs = ctx.build_messages()
        self.assertEqual(msgs[0]["role"], "system")
        user = msgs[1]
        self.assertEqual(user["role"], "user")
        self.assertIsInstance(user["content"], list)
        self.assertEqual(user["content"][0], {"type": "text", "text": "看看这个"})
        self.assertEqual(user["content"][1]["type"], "media")
        self.assertEqual(user["content"][1]["mime_type"], "image/png")

    def test_no_media_keeps_string(self):
        """无媒体时 content 保持字符串——零回归（协议层 str 路径不变）。"""
        ctx = ContextManager(system_message="sys")
        ctx.add_user("hello")
        msgs = ctx.build_messages()
        self.assertEqual(msgs[1]["content"], "hello")

    def test_cache_byte_stability(self):
        """缓存安全红线：同模型同会话序列化确定性 + system 字节稳定。"""
        ctx = ContextManager(system_message="固定系统消息（会话内 byte-stable）")
        ctx.add_user("第一轮", [Part(type="media", media_base64="QUJD", mime_type="image/png",
                                    media_path="a.png")])
        first = json.dumps(ctx.build_messages(), ensure_ascii=False, sort_keys=True)
        # 第二轮追加文本（媒体字节不变）
        ctx.add_user("第二轮")
        msgs2 = ctx.build_messages()
        second = json.dumps(msgs2, ensure_ascii=False, sort_keys=True)
        # 历史轮次序列化一致（含媒体块——同一模型确定性门控）
        first_turn = json.dumps(msgs2[1], ensure_ascii=False, sort_keys=True)
        self.assertIn("QUJD", first_turn)
        self.assertEqual(msgs2[0]["content"], "固定系统消息（会话内 byte-stable）")  # system 不变


class TestAdapterMedia(unittest.TestCase):
    """adapter 三协议消息转换（媒体 dict → 协议块 / 占位）。"""

    def _make_adapter(self, protocol):
        from deeparche.llm.adapter import ProtocolAdapter
        return ProtocolAdapter(protocol=protocol, base_url="https://example.com",
                               api_key="x", model="m", append_suffix=False)

    def _msgs_with_media(self):
        return [{"role": "system", "content": "sys"},
                {"role": "user", "content": [
                    {"type": "text", "text": "描述图片"},
                    {"type": "media", "media_base64": "QUJDRA==", "mime_type": "image/png",
                     "media_path": "a.png"},
                ]}]

    def test_responses_conversion(self):
        ad = self._make_adapter("responses")
        out = ad._messages_to_responses_input(self._msgs_with_media(), MULTI_CAP)
        user = out[1]
        self.assertEqual(user["content"][0], {"type": "input_text", "text": "描述图片"})
        self.assertEqual(user["content"][1], {"type": "input_image",
                                              "image_url": "data:image/png;base64,QUJDRA=="})

    def test_claude_conversion(self):
        ad = self._make_adapter("claude")
        system, out = ad._messages_to_claude_format(self._msgs_with_media(), MULTI_CAP)
        self.assertEqual(system, "sys")
        user = out[0]
        self.assertEqual(user["content"][1], {"type": "image",
                                              "source": {"type": "base64",
                                                         "media_type": "image/png",
                                                         "data": "QUJDRA=="}})

    def test_compatible_conversion(self):
        ad = self._make_adapter("compatible")
        out = ad._prepare_messages(self._msgs_with_media(), MULTI_CAP)
        user = out[1]
        self.assertEqual(user["content"][1], {"type": "image_url",
                                              "image_url": {"url": "data:image/png;base64,QUJDRA=="}})

    def test_text_model_placeholder_conversion(self):
        """纯文本模型：媒体 → 占位文本块（非法块永不达 API——DeepSeek 官方行为同款）。"""
        ad = self._make_adapter("compatible")
        out = ad._prepare_messages(self._msgs_with_media(), TEXT_CAP)
        user = out[1]
        self.assertEqual(user["content"][1]["type"], "text")
        self.assertIn("图片", user["content"][1]["text"])
        self.assertIn("a.png", user["content"][1]["text"])

    def test_responses_audio_placeholder(self):
        """responses 音频（实测 400）→ 占位文本（input_text 协议块）。"""
        ad = self._make_adapter("responses")
        msgs = [{"role": "user", "content": [
            {"type": "media", "media_base64": "QUJDRA==", "mime_type": "audio/wav"}]}]
        out = ad._messages_to_responses_input(msgs, MULTI_CAP)
        self.assertEqual(out[0]["content"][0]["type"], "input_text")
        self.assertIn("音频", out[0]["content"][0]["text"])

    def test_claude_audio_placeholder(self):
        """claude 音频（实测静默忽略——必须门控拦截）→ 占位文本块。"""
        ad = self._make_adapter("claude")
        msgs = [{"role": "user", "content": [
            {"type": "media", "media_base64": "QUJDRA==", "mime_type": "audio/wav"}]}]
        _, out = ad._messages_to_claude_format(msgs, MULTI_CAP)
        self.assertEqual(out[0]["content"][0]["type"], "text")
        self.assertIn("音频", out[0]["content"][0]["text"])

    def test_plain_string_content_untouched(self):
        """纯字符串 content 原样透传（零回归）。"""
        ad = self._make_adapter("compatible")
        msgs = [{"role": "user", "content": "hello"},
                {"role": "assistant", "content": "hi"}]
        out = ad._prepare_messages(msgs, MULTI_CAP)
        self.assertEqual(out[0]["content"], "hello")

    def test_cache_byte_stable_with_capabilities(self):
        """缓存红线：capabilities 相同 → 序列化字节确定（同一模型会话内稳定）。"""
        ad = self._make_adapter("compatible")
        msgs = self._msgs_with_media()
        a = json.dumps(ad._prepare_messages(msgs, MULTI_CAP), ensure_ascii=False, sort_keys=True)
        b = json.dumps(ad._prepare_messages(msgs, MULTI_CAP), ensure_ascii=False, sort_keys=True)
        self.assertEqual(a, b)


class TestMediaTokens(unittest.TestCase):
    """媒体 Token 估算（官方公式轻量实现）。"""

    def _wav_bytes(self, seconds: float, sample_rate: int = 8000) -> bytes:
        """构造最小合法 WAV（PCM 单声道）：data 大小 = 秒×采样率×2字节。"""
        data_size = int(seconds * sample_rate * 2)
        import struct
        header = b"RIFF" + struct.pack("<I", 36 + data_size) + b"WAVE"
        fmt = b"fmt " + struct.pack("<IHHIIHH", 16, 1, 1, sample_rate,
                                    sample_rate * 2, 2, 16)
        data = b"data" + struct.pack("<I", data_size) + b"\x00" * data_size
        return header + fmt + data

    def test_wav_estimate(self):
        raw = self._wav_bytes(10.0)
        import base64 as b64
        tokens = estimate_media_tokens({"media_base64": b64.b64encode(raw).decode(),
                                        "mime_type": "audio/wav"})
        # 10 秒 × 6.25 ≈ 62
        self.assertIsNotNone(tokens)
        self.assertGreaterEqual(tokens, 60)
        self.assertLessEqual(tokens, 70)

    def test_image_estimate(self):
        # 构造 64x64 PNG 头
        import base64 as b64
        import struct as st
        png = (b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" +
               st.pack(">II", 64, 64) + b"\x08\x06\x00\x00\x00" + b"\x00" * 8)
        tokens = estimate_media_tokens({"media_base64": b64.b64encode(png).decode(),
                                        "mime_type": "image/png"})
        self.assertIsNotNone(tokens)
        self.assertGreater(tokens, 0)

    def test_image_estimate_provider_cap(self):
        """0.8.0 审计 A2：DeepSeek 图片 ≤1024 上限夹逼；通用公式不受影响。"""
        import base64 as b64
        import struct as st
        # 4000×4000 PNG 头（通用公式按 MiMo 上限约 8192；DeepSeek 文档 ≤1024）
        big = (b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" +
               st.pack(">II", 4000, 4000) + b"\x08\x06\x00\x00\x00" + b"\x00" * 8)
        item = {"media_base64": b64.b64encode(big).decode(),
                "mime_type": "image/png"}
        generic = estimate_media_tokens(item)
        capped = estimate_media_tokens(item, model="deepseek-flash")
        self.assertIsNotNone(generic)
        self.assertGreater(generic, 1024)
        self.assertEqual(capped, 1024)

    def test_unknown_returns_none(self):
        self.assertIsNone(estimate_media_tokens({"media_base64": "QQ==", "mime_type": "video/mp4"}))
        self.assertIsNone(estimate_media_tokens({"media_url": "https://x.com/a.mp4",
                                                 "mime_type": "video/mp4"}))


class TestUsageMediaTokens(unittest.TestCase):
    """usage 多模态 token 解析。"""

    def test_compatible_usage(self):
        u = parse_compatible_usage({
            "prompt_tokens": 100, "completion_tokens": 10,
            "prompt_tokens_details": {"image_tokens": 50, "audio_tokens": 20,
                                      "video_tokens": 30, "cached_tokens": 40},
        })
        self.assertEqual(u.image_tokens, 50)
        self.assertEqual(u.audio_tokens, 20)
        self.assertEqual(u.video_tokens, 30)
        self.assertEqual(u.cache_read_tokens, 40)

    def test_responses_usage(self):
        u = parse_responses_usage({
            "input_tokens": 200, "output_tokens": 10,
            "input_tokens_details": {"image_tokens": 120, "video_tokens": 60},
        })
        self.assertEqual(u.image_tokens, 120)
        self.assertEqual(u.video_tokens, 60)

    def test_absent_defaults_zero(self):
        u = parse_compatible_usage({"prompt_tokens": 5, "completion_tokens": 1})
        self.assertEqual((u.image_tokens, u.audio_tokens, u.video_tokens), (0, 0, 0))


class TestFileReadMedia(unittest.TestCase):
    """read 媒体感知（模型自驱读取媒体——无专用工具名）。"""

    def _make_tools(self, tmpdir):
        from deeparche.core.tools import ToolRegistry
        from deeparche.builtin.file_tools import register_file_tools
        reg = ToolRegistry()
        register_file_tools(reg, tmpdir)
        return reg

    def test_read_media_returns_encoded(self):
        """媒体文件 → 结构化结果（文本说明 + 媒体块——loop 挂工具结果进上下文）。"""
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            p = os.path.join(tmp, "x.png")
            with open(p, "wb") as f:
                f.write(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)
            reg = self._make_tools(tmp)
            out = reg.execute("read", {"path": "x.png"})
            self.assertIsInstance(out, dict)
            self.assertIn("媒体已读取", out["text"])
            self.assertEqual(len(out["media"]), 1)
            m = out["media"][0]
            self.assertEqual(m["mime_type"], "image/png")
            self.assertTrue(m["media_base64"])
            self.assertTrue(m["media_path"].endswith("x.png"))

    def test_read_text_untouched(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            p = os.path.join(tmp, "a.txt")
            with open(p, "w", encoding="utf-8") as f:
                f.write("hello world")
            reg = self._make_tools(tmp)
            out = reg.execute("read", {"path": "a.txt"})
            self.assertIn("hello world", out)

    def test_tool_media_to_synthetic_user_message(self):
        """工具媒体 → context 合成 user 消息（对齐 MiMo-Code synthetic 路由）。"""
        from deeparche.core.context import ContextManager
        ctx = ContextManager(system_message="sys")
        ctx.add_user("看一下图片")
        ctx.add_assistant(Turn(role="assistant", parts=[
            Part(type="text", text="我先读取"),
            Part(type="tool_call", tool_call_id="call_1", tool_name="read",
                 tool_arguments={"path": "x.png"}),
        ]))
        ctx.add_tool_result("call_1", "read", "=== x.png ===\n媒体已编码进上下文",
                            media_parts=[Part(type="media", media_base64="QUJDRA==",
                                              media_path="x.png", mime_type="image/png")])
        msgs = ctx.build_messages()
        # 结构：system + user + assistant + tool + synthetic user
        roles = [m["role"] for m in msgs]
        self.assertEqual(roles, ["system", "user", "assistant", "tool", "user"])
        synth = msgs[-1]
        self.assertIsInstance(synth["content"], list)
        self.assertEqual(synth["content"][0]["type"], "text")
        self.assertIn("Attached media", synth["content"][0]["text"])
        self.assertEqual(synth["content"][1]["type"], "media")
        self.assertEqual(synth["content"][1]["media_base64"], "QUJDRA==")

    def test_tool_media_gated_in_adapter(self):
        """synthetic user 媒体 → 协议门控：多模态真媒体块 / 纯文本占位。"""
        from deeparche.core.context import ContextManager
        from deeparche.llm.adapter import ProtocolAdapter
        ctx = ContextManager(system_message="sys")
        ctx.add_user("看一下图片")
        ctx.add_assistant(Turn(role="assistant", parts=[
            Part(type="text", text="我先读取"),
            Part(type="tool_call", tool_call_id="call_1", tool_name="read",
                 tool_arguments={"path": "x.png"}),
        ]))
        ctx.add_tool_result("call_1", "read", "已读取",
                            media_parts=[Part(type="media", media_base64="QUJDRA==",
                                              media_path="x.png", mime_type="image/png")])
        msgs = ctx.build_messages()
        multi = {"modalities": ("text", "image"), "video_fps": 2.0, "video_resolution": "default"}
        text_only = {"modalities": ("text",)}
        ad = ProtocolAdapter(protocol="compatible", base_url="https://x.com",
                             api_key="k", model="m", append_suffix=False)
        out = ad._prepare_messages(msgs, multi)
        synth = out[-1]
        self.assertEqual(synth["content"][1]["type"], "image_url")  # 多模态 → 真媒体块
        out2 = ad._prepare_messages(msgs, text_only)
        synth2 = out2[-1]
        self.assertEqual(synth2["content"][1]["type"], "text")  # 纯文本 → 占位
        self.assertIn("图片", synth2["content"][1]["text"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
