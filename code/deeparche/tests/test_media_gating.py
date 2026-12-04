# -*- coding: utf-8 -*-
"""纯文本模型媒体丢弃测试（loop 工具结果媒体门控）。

设计（对齐 QwenPaw memory 层媒体剥离 + Codex 发送前剥离的分层共识）：
- 工具执行完整编码（file_read 纯执行）
- loop 工具结果处理处按 capabilities 模态过滤：
    支持（多模态）→ 媒体 Part（序列化真媒体块）
    不支持（纯文本）→ 丢弃 base64，结果文本追加路径提示（模型可用路径调 MCP/skills）
- 序列化层占位作为最终防线（用户显式 --image/[Image N] 输入路径）
"""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))
from deeparche.tests._test_bootstrap import setup_stdout  # 导入即钉扎临时根（.tmp/scratch/）

from deeparche.core.context import ContextManager
from deeparche.product.orch.approval import make_checker
from deeparche.core.loop import AgentLoop
from deeparche.core.permission import Resource
from deeparche.core.tools import ToolRegistry
from deeparche.core.types import StreamEvent, Usage
from deeparche.builtin.file_tools import register_file_tools


class MockLLM:
    """第一轮返回 file_read(媒体) 调用，第二轮结束。"""

    def __init__(self, media_path, media_name):
        self.media_path = media_path
        self.media_name = media_name
        self.calls = 0

    def stream(self, messages, tools=None, capabilities=None):
        self.calls += 1
        if self.calls == 1:
            yield StreamEvent(type="tool_call", tool_call={
                "id": "c1",
                "name": "file_read",
                "arguments": {"path": self.media_path},
            })
        else:
            yield StreamEvent(type="done", content="完成", usage=Usage())


def _make_loop(tmpdir, capabilities):
    reg = ToolRegistry()
    register_file_tools(reg, tmpdir)
    ctx = ContextManager(system_message="sys")
    llm = MockLLM(os.path.join(tmpdir, "x.png"), "x.png")
    loop = AgentLoop(
        llm=llm, context=ctx, tools=reg,
        max_turns=5,
        safety_checker=make_checker(tmpdir, include_user=False),
        capabilities=capabilities,
    )
    return loop, llm, ctx


def _make_media_file(tmpdir):
    p = os.path.join(tmpdir, "x.png")
    with open(p, "wb") as f:
        f.write(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)
    return p


class TestLoopMediaGating(unittest.TestCase):
    """loop 工具结果媒体门控（纯文本丢弃 / 多模态保留）。"""

    def _run(self, capabilities):
        with tempfile.TemporaryDirectory() as tmp:
            _make_media_file(tmp)
            loop, llm, ctx = _make_loop(tmp, capabilities)
            list(loop.run_stream("读取图片"))
            # 工具 turn（媒体门控的载体；末尾可能有空 assistant turn）
            tool_turn = next(t for t in ctx.turns if t.role == "tool")
            return tool_turn, llm

    def test_multimodal_keeps_media_part(self):
        multi = {"modalities": ("text", "image"), "video_fps": 2.0,
                 "video_resolution": "default"}
        turn, _ = self._run(multi)
        parts = turn.parts
        media = [p for p in parts if p.media_base64]
        self.assertEqual(len(media), 1, "多模态模型应保留媒体 Part")
        self.assertEqual(media[0].mime_type, "image/png")
        # 工具文本为中性描述
        text = next(p.tool_result for p in parts if p.type == "tool_result")
        self.assertIn("媒体已读取", text)
        self.assertNotIn("不支持媒体输入", text)

    def test_text_model_drops_media_keeps_path(self):
        text_only = {"modalities": ("text",)}
        turn, llm = self._run(text_only)
        parts = turn.parts
        media = [p for p in parts if p.media_base64]
        self.assertEqual(media, [], "纯文本模型应丢弃媒体编码")
        # 路径提示进工具文本（模型可用路径调用 MCP/skills）
        text = next(p.tool_result for p in parts if p.type == "tool_result")
        self.assertIn("x.png", text)
        self.assertIn("不支持媒体输入", text)
        # 两轮正常完成（丢弃不引发意外）
        self.assertEqual(llm.calls, 2)

    def test_text_model_tool_result_buildable(self):
        """纯文本模型丢弃后工具结果可正常进入上下文（synthetic user 不生成）。"""
        text_only = {"modalities": ("text",)}
        turn, _ = self._run(text_only)
        # 媒体被丢弃 → build_messages 不应产生 synthetic user 媒体消息
        # （context 由测试内 AgentLoop 使用，此处验证 turn 结构即可）
        self.assertTrue(any(p.type == "tool_result" for p in turn.parts))


if __name__ == "__main__":
    unittest.main(verbosity=2)
