"""热重载工具（product:hot_reload pack）与 `/reload` 全局命令（2026-12-02 P4）。

语义（P4 2026-12-02——D7 product:hot_reload）
-------------------------------------------
- **工具面**：`hot_reload` 由标准产品工具包 `product/tools/packs/hot_reload/`
  注册（`tools=["hot_reload"]`、`commands=[]`）——受 `[tools] product_packs`
  总闸与 `[tools.policy]` 包/工具策略管辖；
- **命令面**：`/reload` 是**全局 always-on 系统命令**（`product/api/commands.py`
  调用 `register_reload_command`）——不随 `product:hot_reload` 包/policy 消失；
- 管理器 always-on（装配总是创建）；源只有 manager 级 `tools` / `mcp`
  （`VALID_SOURCES`）：旧 `skills` / `user_tools` / `agent` / `hooks` 名
  **fail-visible**；
- 自动档（`hot_reload_trigger = "auto"`）负责轮询 + 回合边界应用；本模块是
  **手动触发面**（`manual` 档的主要入口），失败把逐源原因返回给模型；
- 兜底在底层：失败源**自动回退到内存旧版本**（磁盘文件不动）——见
  `product/orch/hot_reload.py`。

接线（为什么**不改任何调用点**）
-----------------------------
管理器是**运行期**对象（装配后才存在），而工具注册发生在**装配中**。项目既有
惯例是"产品状态挂在**注册表实例**上"（`product/tools/_state.py::
register_tool_state` —— pack 的注册契约没有注入位，故按注册表实例取）。本模块
沿用同一惯例：

- 注册期：pack entry 调 `register_hot_reload_tool(registry)`（只注册工具）；
- 装配期：`product/api/commands.py::register_commands` 调
  `register_reload_command(registry)` 注册 `/reload`（全局 always-on）；
- 装配后：`attach(registry, mgr)` 把**管理器**挂到该注册表（`product/orch/
  assembly.py`）；
- 调用期：工具 fn 经 `manager_of(registry)` 取当前管理器；命令经
  `ctx.components.hot_reload_manager` 取。
"""

from __future__ import annotations

from typing import Any

from deeparche.core.command_grammar import A, CommandResult, G
from deeparche.core.tools import CommandDef
from deeparche.product.orch.hot_reload import VALID_SOURCES

#: 注册表上的管理器槽（产品状态挂注册表——与 `_state.register_tool_state` 同惯例）
_ATTR = "_hot_reload_manager"


def attach(registry: Any, manager: Any) -> None:
    """把热重载管理器挂到注册表（**装配后**调用——manager 为 None 亦写入）。"""
    try:
        setattr(registry, _ATTR, manager)
    except Exception:                                            # noqa: BLE001
        pass


def manager_of(registry: Any) -> Any:
    """取该注册表上的热重载管理器（未挂载 ⇒ None）。"""
    return getattr(registry, _ATTR, None)


def _invalid_sources(names: list[str]) -> list[str]:
    """返回不在 `VALID_SOURCES` 内的源名（旧 source 名 → fail-visible）。"""
    return [name for name in names if name not in VALID_SOURCES]


def register_hot_reload_tool(registry: Any) -> None:
    """注册 `hot_reload` 工具（product:hot_reload pack 的 entry 唯一动作）。

    只注册工具；`/reload` 命令由 `register_reload_command` 在全局命令装配点
    独立注册（always-on——不随本包 policy 消失）。

    Args:
        registry: 目标工具注册表
    """

    def _run(sources: Any = None) -> str:
        names = [str(s) for s in sources] if sources else None
        if names:
            bad = _invalid_sources(names)
            if bad:
                return (f"热重载失败：非法源 {bad}——只允许 {VALID_SOURCES}"
                        "（旧 skills/user_tools/agent/hooks 已不是源）")
        mgr = manager_of(registry)
        if mgr is None:
            return ("热重载不可用：本面未装配热重载管理器（always-on 装配缺失）"
                    "——请检查装配接线。")
        try:
            report = mgr.reload(names)
        except Exception as exc:                                 # noqa: BLE001
            return f"热重载执行失败：{type(exc).__name__}: {exc}"
        # 成功/失败/跳过/回退**全在 summary 里**（失败带逐源原因——模型可见）
        return report.summary()

    registry.add(
        name="hot_reload",
        description=(
            "触发一次**工具面热重载**（源：tools = 用户工具 / 当前智能体工具 / "
            "渠道工具根；mcp = 全局 + 当前智能体 MCP）——重新读取磁盘并应用，"
            "**无需重启进程**。无源时明确返回 no sources。"
            "源集合由 `[tools] hot_reload_sources_mode`（extend|replace）与 "
            "`hot_reload_sources`（tools|mcp）决定。"
            "失败项会连同原因返回（失败源自动回退到内存旧版本——磁盘文件不被改动）。"
            "本工具由 product:hot_reload 包提供（受 [tools.policy] 与 "
            "product_packs 总闸管辖）；/reload 命令始终可用。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "sources": {
                    "type": "array",
                    "items": {"type": "string", "enum": list(VALID_SOURCES)},
                    "description": ("要重载的源（tools / mcp）；"
                                    "缺省 = 当前生效源集合"),
                },
            },
        },
        fn=_run,
        scope="global",
        # 只重载工具面（tools 参数）——不触碰 system/messages、不改写任何文件
        read_only=True,
    )


def register_reload_command(registry: Any) -> None:
    """注册 `/reload` 全局 always-on 命令（**不属于任何工具包**）。

    由 `product/api/commands.py::register_commands` 调用——`product_packs=false`
    或 `[tools.policy]` 排除 `product:hot_reload` 时该命令仍存在；无管理器时
    明确返回 `unavailable`（不静默成功）。
    """

    def _cmd_reload(ctx: Any, arg: str) -> CommandResult:
        """`/reload [tools|mcp]` —— 手动触发一次工具面热重载。"""
        mgr = getattr(getattr(ctx, "components", None),
                      "hot_reload_manager", None)
        if mgr is None:
            ctx.emit("  热重载管理器未装配（always-on 装配缺失）")
            return CommandResult.user_error("unavailable", "")
        pieces = [t for t in str(arg or "").split() if t]
        if len(pieces) > 1:
            ctx.emit(f"  /reload 只接受一个 source（{'|'.join(VALID_SOURCES)}）",
                     "err")
            return CommandResult.user_error("unexpected_argument", "")
        if pieces:
            bad = _invalid_sources(pieces)
            if bad:
                ctx.emit(f"  非法 source {bad}——只允许 "
                         f"{'|'.join(VALID_SOURCES)}", "err")
                return CommandResult.user_error("invalid_argument", "")
        names = pieces or None
        try:
            report = mgr.reload(names)
        except Exception as exc:                                 # noqa: BLE001
            ctx.emit(f"  热重载执行失败：{type(exc).__name__}: {exc}")
            return CommandResult.internal_error("reload_failed", str(exc))
        ctx.emit(f"  {report.summary()}")
        return CommandResult.ok_result()

    registry.add_command(CommandDef(
        "/reload",
        f"触发一次工具面热重载（/reload [{'|'.join(VALID_SOURCES)}]；"
        "全局 always-on，不随 product:hot_reload 策略消失）",
        _cmd_reload, grammar=G(positionals=(A(
            "reload_sources", name="source", choices=VALID_SOURCES),))))
