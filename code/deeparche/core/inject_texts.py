"""用户通道**注入文案**单源（D2 2026-10-16——提示词可达性收编）。

## 为什么需要本模块

审计（2026-10-16）确认：**所有让模型得知的信息都应可通过 `[prompts]` 修改**。
`[prompts]` 是提示词的**唯一配置面**，但有 17 处模型可见文案**绕开了它**——
各自在代码里写字面量。根因不是"漏了几个键"，而是**没有统一入口**。

本模块给出该入口的**平台侧**半边：

- **键集单源**：`INJECT_MESSAGE_KEYS` 是 `[prompts].inject_messages` 的键清单，
  与 `product/orch/agents.PROMPT_KEYS`、示例 toml **逐键对应**（测试断言完整性）；
- **解析器单源**：`inject_text()` 统一"覆盖优先 / 空即内置默认"语义——
  与 `shell_notes` / `global_rules` 的 **override 语义**完全一致
  （配了就接管；空串 = 用内置默认）。

## 分层（平台零约定）

本模块**只给键名与解析函数**，**不读配置、不含具体文案**——各消费方
（`core.loop` / `core.background` / `core.compaction` / `orch.*` / `builtin.*`）
自己持有内置默认；产品经装配把 `[prompts].inject_messages` 解析结果
**显式传入**。平台因此既能依赖本协议，又不必读任何产品配置。

## 缓存安全

本表全部文案**只进 user 通道 / 事件流**（不进 system、不进 tools 描述）
⇒ 覆盖它们**不影响前缀缓存字节**；未覆盖时行为与默认逐字相同。

## 键集（逐键语义见各消费方）

    审批拒绝（`core.loop`）        deny_safety · deny_user
    后台任务终态（`core.background`） background_done · background_error
    子代理审批（`orch.subagent`）   subagent_approval_timeout
                                   · subagent_approval_unavailable
    子代理等待（`orch.subagent_background`） subagent_wait_timeout
    子代理后台回执（`builtin.subagent_tool`） subagent_background_started
    子代理指引（`product.orch.assembly`）     subagent_guide
    能力变更（`product.orch.capabilities`）   skills_updated · mcp_updated
    热重载生效（`product.orch.turn_boundary`） hot_reload_applied
    目标注入（`product.orch.goal`）            goal_inject
"""

from __future__ import annotations

#: `[prompts].inject_messages` 的**键清单**（单源——测试对示例 toml/消费方
#: 做完整性断言；新增键必须先改本元组）。
INJECT_MESSAGE_KEYS: tuple[str, ...] = (
    "deny_safety",
    "deny_user",
    "background_done",
    "background_error",
    "subagent_approval_timeout",
    "subagent_approval_unavailable",
    "subagent_wait_timeout",
    "subagent_background_started",
    "subagent_guide",
    "subagent_model_guide",
    "skills_updated",
    "mcp_updated",
    "hot_reload_applied",
    "goal_inject",
    "goal_pause",
)


def inject_text(overrides: dict | None, key: str, default: str) -> str:
    """取注入文案（**覆盖优先；空/非字符串/缺键 = 内置默认**）。

    语义与 `[prompts].shell_notes` / `global_rules` 一致：**配了就完全接管**，
    空串 = 用内置默认（因此"空串"不能用来表达"关闭该段"——与既有两键同约定）。

    Args:
        overrides: `[prompts].inject_messages` 解析结果（None = 未配置）
        key: `INJECT_MESSAGE_KEYS` 之一
        default: 消费方的内置默认文案

    Returns:
        生效文案（调用方可对其做 `str.format`——占位符由消费方定义）
    """
    value = (overrides or {}).get(key)
    return value if isinstance(value, str) and value else default
