"""
会话消息日志（2026-08-05——/sessions revert /sessions resume /save /checkpoint 的数据源；
2026-08-19 阶段3——从 api 下沉 core：纯消息收集容器（零 api 依赖）——
主代理/子代理/展示层共用单一事实源）。

背景（职责消除）：CLI 在 _run_stream 内自行构建 messages_log、TUI 在
_run_turn 内自行构建 _messages_log——两套同构结构且字段漂移（CLI 存
reasoning_content、TUI 存 thinking）。统一到本模块——单一事实源。

消息结构（与 CLI 既有完全一致——0 回归约束）：
- user:      {"role": "user", "content": ...}
- assistant: {"role": "assistant", "content": None, "reasoning_content": ...,
              "tool_calls": [{"id", "type", "function": {"name", "arguments"}}]}
- tool:      {"role": "tool", "tool_call_id": ..., "name": ..., "content": ...}
- assistant 终稿: {"role": "assistant", "content": ..., "reasoning_content": ...}

理论来源（.tmp/参考项目）：kilo/mimo 的会话存储是唯一实现（事件溯源 +
投影）——展示层只读写统一会话模型，不各自维护消息结构。
"""

from __future__ import annotations

import json
from typing import Any


class SessionLog:
    """会话消息日志（可变容器——命令/流式消费共用）。

    用法：
        log = SessionLog()
        log.append_user("你好")
        log.append_tool_call("id1", "file_read", {"path": "a.py"}, reasoning="...")
        log.append_tool_result("id1", "file_read", "内容...")
        log.append_assistant("完成", reasoning="...", has_tool_calls=False)
        entries = log.to_list()   # /sessions revert /sessions resume /save 数据源
    """

    def __init__(self, entries: list[dict] | None = None) -> None:
        """初始化。

        Args:
            entries: 初始条目（resume 加载时传入——引用共享，就地扩展）
        """
        self._entries: list[dict] = entries if entries is not None else []

    # ---- 写入 ----

    def append_user(self, content: str) -> None:
        """用户消息。"""
        self._entries.append({"role": "user", "content": content})

    def append_tool_call(self, call_id: str, name: str, arguments: dict,
                         reasoning: str = "", content: str = "") -> None:
        """assistant 工具调用消息（含 reasoning_content——MiMo/DeepSeek 要求）。

        0.6.1 协议修复：**同一次 LLM 响应的并行工具调用并入同一 assistant
        消息**（OpenAI 协议：assistant.tool_calls 后必须紧跟对应 tool 响应；
        此前每个调用一条 assistant 消息 → 会话落盘后 resume 重放 400
        "insufficient tool messages following tool_calls"——开发者模拟测试
        实测）。判定：上一条已是 assistant(tool_calls)（本响应首个调用写入）
        且其间无 tool 响应 → 合并。

        2026-09-14（落盘形状 = 实发形状）：新增 content——该调用**所属轮次**
        的正文叙述。实发时 assistant 消息 = 正文 + tool_calls（上下文构建
        即为该形状），此前落盘恒 content=None → 重建后叙述被挤到回合终稿、
        与实发不一致（回滚/恢复视图与缓存复现失真）。空串 → None：旧会话
        与"无叙述的工具轮"字节形状不变（零回归）。
        """
        call = {
            "id": call_id,
            "type": "function",
            "function": {
                "name": name,
                "arguments": json.dumps(arguments or {}, ensure_ascii=False),
            },
        }
        text = content or None
        last = self._entries[-1] if self._entries else None
        if (last is not None and last.get("role") == "assistant"
                and last.get("tool_calls")):
            last["tool_calls"].append(call)
            if not last.get("reasoning_content"):
                last["reasoning_content"] = reasoning or ""
            # 并行调用合并：仅首个调用携带本轮叙述（后续调用 content 为空）
            if text and not last.get("content"):
                last["content"] = text
            return
        self._entries.append({
            "role": "assistant",
            "content": text,
            "reasoning_content": reasoning or "",
            "tool_calls": [call],
        })

    def append_tool_result(self, call_id: str, name: str, content: str,
                           error_code: str = "") -> None:
        """工具结果消息。

        error_code（2026-08-14 dsh 借鉴 ①）：结构化错误码——仅在非空时
        写入条目（普通结果保持原字节形状——落库/精确断言零回归）；
        不进 EventLog 投影（content 之外的字段零影响——
        模型消息字节不变）。
        """
        entry = {
            "role": "tool",
            "tool_call_id": call_id,
            "name": name,
            "content": content,
        }
        if error_code:
            entry["error_code"] = error_code
        self._entries.append(entry)

    def rewrite_tool_result(self, call_id: str, content: str,
                            error_code: str = "") -> bool:
        """就地改写工具结果（崩溃回收——2026-09-14）。

        语义：被端点拒绝的请求从未送达模型——其工具结果可重写为失败说明
        （模型未见过原内容）。上下文与落盘经同一事件通道保持一致（主/子
        代理共用本类）。只改 content/error_code；其余字段不动（字节最小
        改动；resume 重建忽略 error_code——模型消息字节不变）。

        Returns:
            是否命中（tool_call_id 存在）
        """
        for entry in self._entries:
            if (entry.get("role") == "tool"
                    and entry.get("tool_call_id") == call_id):
                entry["content"] = content
                if error_code:
                    entry["error_code"] = error_code
                return True
        return False

    def append_assistant(self, content: str, reasoning: str = "",
                         has_tool_calls: bool = False) -> None:
        """assistant 终稿消息（回合完成——reasoning 随 tool_calls 必须携带）。"""
        msg: dict[str, Any] = {"role": "assistant", "content": content}
        if reasoning or has_tool_calls:
            msg["reasoning_content"] = reasoning or ""
        self._entries.append(msg)

    # ---- 读取 ----

    def to_list(self) -> list[dict]:
        """全部条目（列表引用——命令直接使用）。"""
        return self._entries

    def __len__(self) -> int:
        return len(self._entries)

    def __getitem__(self, key):
        return self._entries[key]

    def __iter__(self):
        return iter(self._entries)

    def extend(self, entries: list[dict]) -> None:
        """批量追加（resume 恢复）。"""
        self._entries.extend(entries)
