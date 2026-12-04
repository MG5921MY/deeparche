"""只读补全数据视图（**不读盘/不改状态**）。

CLI/API 都把手头已有的数据注入本视图；语法与候选解析在
`command_completion.py`，本模块不承担第二套命令分支。

`data_for(source, text)` 由调用方提供（CLI = DeepArcheCompleter 的 getter；
API = ProductRuntime 的现有只读数据面）。异常一律空候选——候选面不得阻断输入。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable

from deeparche.core.command_grammar import tokenize
from deeparche.product.orch.command_args import resolve_args


_SESSION_RESUME_VIEWS = ("main", "subagent", "all")


def session_view_for_text(text: str) -> str:
    """从 `/sessions resume <view>` 原文提取视图；其他命令形态返回 ""。

    视图位只认第一位置非旗标 token（grammar 允许 flag 任意位置）；缺失/
    非法值返回 ""（不按视图过滤，执行面仍由 handler 校验）。
    """
    try:
        tokens = tokenize(str(text or ""))
    except Exception:                                      # noqa: BLE001
        return ""
    if len(tokens) < 3:
        return ""
    if tokens[0].value != "/sessions" or tokens[1].value != "resume":
        return ""
    for token in tokens[2:]:
        value = str(token.value or "")
        if value.startswith("-"):
            continue
        view = value.lower()
        return view if view in _SESSION_RESUME_VIEWS else ""
    return ""


@dataclass
class CompletionView:
    data_for: Callable[[str, str], dict] | None = None
    #: 直接注入的静态数据（测试/独立使用）；优先于 data_for 中的同名键。
    data: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_mapping(cls, data: dict[str, Any]) -> "CompletionView":
        return cls(data=dict(data))

    def source_rows(self, source: str, text: str = "") -> list[tuple[str, str, str]]:
        if not source or source == "none":
            return []
        payload = dict(self.data)
        if self.data_for is not None:
            try:
                payload.update(self.data_for(source, text) or {})
            except Exception:                                  # noqa: BLE001
                return []
        if source == "sessions":
            payload["session_view"] = session_view_for_text(text)
        try:
            return list(resolve_args(source, **payload))
        except Exception:                                      # noqa: BLE001
            return []

    # 显式命名方法用于守卫/测试；语义仍走 source_rows（单源）。
    def sessions(self, text: str = ""):
        return self.source_rows("sessions", text)

    def persistent_ids(self, text: str = ""):
        return self.source_rows("persistent_ids", text)

    def workspaces(self, text: str = ""):
        return self.source_rows("workspaces", text)

    def config_backups(self, text: str = "", kind: str = "deeparche"):
        return self.source_rows("config_backups", text)

    def config_keys(self, text: str = "", kind: str = "deeparche"):
        return self.source_rows("config_keys", text)

    def config_sections(self, text: str = "", kind: str = "deeparche"):
        return self.source_rows("config_sections", text)

    def cleanup_ops(self, text: str = ""):
        return self.source_rows("cleanup_ops", text)

    def approvals(self, text: str = ""):
        return self.source_rows("approval_ids", text)

    def agents(self, text: str = ""):
        return self.source_rows("agents", text)

    def providers(self, text: str = ""):
        return self.source_rows("providers", text)

    def models(self, text: str = ""):
        return self.source_rows("models", text)

    def skills(self, text: str = ""):
        return self.source_rows("skill_names", text)

    def todo_ids(self, text: str = ""):
        return self.source_rows("todo_ids", text)

    def subagent_tasks(self, text: str = ""):
        return self.source_rows("subagent_tasks", text)

    def feishu_targets(self, text: str = ""):
        return self.source_rows("feishu_arg1", text)

    def transcript_entries(self, text: str = ""):
        return self.source_rows("transcript_args", text)

    def reload_sources(self, text: str = ""):
        return self.source_rows("reload_sources", text)


__all__ = ["CompletionView"]
