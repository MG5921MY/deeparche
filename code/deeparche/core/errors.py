"""
结构化工具错误码（2026-08-14——dsh 借鉴项 ①：错误码集中单源）。

设计来源（实考 dsh packages/guard/timeout-policy + core/tools）：
- dsh 三概念：工具声明超时（不进模型 schema）+ 结构化 code + 模型只见
  文案、code 只做机器路由（"route on code, never by parsing message"）
- dsh 无中央枚举（各包自有字符串常量 8+ 处）——本项目的教学定位要求
  **集中枚举**（少而清晰），不做分散式

设计原则（与 dsh 一致的硬边界）：
- code **不进模型消息字节**——模型只见既有文本文案（缓存红线零影响）
- code 走旁路：StreamEvent.error_code / SandboxResult.error_code /
  SessionLog 落库条目（不进 EventLog 投影——
  只读 content）

六码定义（谁产生 → 谁消费）：
- TOOL_TIMEOUT      —— 沙箱 runner 超时 / 直连 subprocess 超时
- PERMISSION_DENIED —— 安全策略 deny + 审批拒绝（loop 层产生）
- SANDBOX_BLOCKED   —— 能力守卫拒绝（capability_guard 上限不足）
- TOOL_CRASH        —— 工具执行异常（is_error 且无更具体码时兜底）
- TOOL_CANCELLED    —— 工具执行中被取消（2026-08-18——execute_parallel
  轮询取消：未完成调用补取消结果——配对完整——模型上下文可见"已取消"）
- TOOL_INVALID_ARGS —— 工具必填参数缺失（2026-11-13 0.45.2——唯一执行
  边界 ToolRegistry.execute 校验 schema 的 required；不泄漏内部函数名）

非码情形（刻意不编码——文案路由即够）：
- shell 非零退出码：命令的业务失败，不是框架级错误
- doom loop force_end：循环防护，非工具失败
"""

from __future__ import annotations

TOOL_TIMEOUT = "TOOL_TIMEOUT"
PERMISSION_DENIED = "PERMISSION_DENIED"
SANDBOX_BLOCKED = "SANDBOX_BLOCKED"
TOOL_CRASH = "TOOL_CRASH"
TOOL_CANCELLED = "TOOL_CANCELLED"
TOOL_INVALID_ARGS = "TOOL_INVALID_ARGS"

# 全部合法码（校验/文档/测试遍历用）
ALL_TOOL_ERROR_CODES = (
    TOOL_TIMEOUT,
    PERMISSION_DENIED,
    SANDBOX_BLOCKED,
    TOOL_CRASH,
    TOOL_CANCELLED,
    TOOL_INVALID_ARGS,
)


def is_tool_error_code(value: str | None) -> bool:
    """是否合法的结构化错误码（None = 无码——合法）。"""
    return value is None or value in ALL_TOOL_ERROR_CODES


class ToolError(Exception):
    """工具失败哨兵异常（2026-08-26 任务C1——结构化失败的抛出式通道）。

    设计（审计共识方案·渐进式）：
    - 工具 fn 可 `raise ToolError("用户文件不存在", code=TOOL_TIMEOUT)`——
      ToolRegistry.execute 既有异常通道向上传播，execute_parallel 的
      异常→结果映射点 isinstance 识别 → 产出 {"text": message,
      "error_code": code} 字典结果（is_error=True）——与媒体 dict 结果
      同一消费路径（loop._emit_tool_results 已支持）。
    - __str__ 返回 message——不 catch 时行为同普通异常（消息可见）。
    - 普通字符串返回 + "Error:" 前缀契约保留为第三方兼容回退（C2 后
      第一方全迁哨兵——误判面收窄至外部工具）。
    """

    def __init__(self, message: str, code: str | None = None,
                 outcome: str | None = None) -> None:
        super().__init__(message)
        self.message = message
        # 无码 / 非法码统一兜底 TOOL_CRASH（哨兵即失败——码必须有值）
        self.code = code if code and is_tool_error_code(code) else TOOL_CRASH
        self.outcome = outcome

    def __str__(self) -> str:  # noqa: D105
        return self.message

    def to_result(self) -> dict:
        """转换为 ToolRegistry 异常映射点的字典结果形态。"""
        out = {"text": self.message, "error_code": self.code}
        if self.outcome:
            out["outcome"] = self.outcome
        return out
