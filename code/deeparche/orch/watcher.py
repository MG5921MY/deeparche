"""
文件变更监视器（平台通用——S3 2026-09-12 自 product.orch.instructions 上收）。

机制（Kilo SystemContext update 语义的轻量版，零约定）：
- 创建时记录基线快照（文件 → 内容哈希；目录则递归扫描 *.md）
- 每轮 LLM 调用前（before_llm_call）对比当前快照
- 变化（变更/新增/删除）→ 提醒追加到消息末尾（一次性，不注入内容）
- 提醒后更新基线（避免重复提醒同一变更）

路径显式（平台零约定）：监视哪些文件/目录由装配方传入；提醒文案模板
可覆盖（见 DEFAULT_REMINDER_TEMPLATES）。

缓存安全：提醒追加在对话流末尾（system 之后），system 基线不变；
追加尾部不破坏 tool 顺序约束（tool 紧跟 assistant 是前向约束）。
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

from deeparche.core.hooks import AgentHook

# 文件提醒文案模板（FileWatcher 可自定义；占位符 {name} {path}）
DEFAULT_REMINDER_TEMPLATES = {
    "changed": "[文件提醒] {name} 已变更（{path}），如需最新内容请读取该文件（内容不自动注入）。",
    "deleted": "[文件提醒] {name}（{path}）已被删除。",
    "added": "[文件提醒] 新增文件 {name}（{path}）。",
}


class FileWatcher(AgentHook):
    """文件/目录变更监视——会话中检测被监视文件变化，轻量提醒注入。

    机制：基线快照对比（见模块 docstring）；paths 显式传入（平台零约定）。
    """

    def __init__(self, paths: list[Path | str], context: Any,
                 reminder_templates: dict | None = None) -> None:
        """初始化。

        参数：
            paths: 要监视的文件或目录路径列表（目录递归扫描 *.md）
            context: ContextManager（未直接使用，保留接口一致性）
            reminder_templates: 提醒文案模板覆盖（键 changed/deleted/added，
                占位符 {name} {path}；None = DEFAULT_REMINDER_TEMPLATES）
        """
        self._context = context
        self._paths = [Path(p) for p in paths]
        self._reminders = {**DEFAULT_REMINDER_TEMPLATES, **(reminder_templates or {})}
        self._baseline: dict[Path, str] = {}
        self._baseline = self._snapshot()

    @staticmethod
    def _fmt(template: str, path: Path) -> str:
        """模板格式化（P0-4：自定义模板缺占位符时 KeyError 防御——hook 内异常会中断本轮）。"""
        try:
            return template.format(name=path.name, path=path)
        except (KeyError, IndexError):
            return template

    @staticmethod
    def _file_hash(path: Path) -> str:
        """文件内容哈希（变更检测）。"""
        try:
            return hashlib.md5(path.read_bytes()).hexdigest()
        except OSError:
            return ""

    def _snapshot(self) -> dict[Path, str]:
        """扫描当前快照：文件直接哈希；目录递归扫描 *.md。"""
        snapshot: dict[Path, str] = {}
        for p in self._paths:
            if p.is_dir():
                try:
                    files = sorted(p.rglob("*.md"))
                except OSError:
                    continue  # 2026-09-14：目录扫描异常不中断回合（防御）
                for f in files:
                    if f.is_file():
                        snapshot[f] = self._file_hash(f)
            elif p.exists():
                snapshot[p] = self._file_hash(p)
        return snapshot

    def before_llm_call(self, ctx: Any, messages: list[dict]):
        """每轮 LLM 调用前检查变更，注入轻量提醒（立即生效）。

        返回：
            修改后的消息列表（有提醒时）；None（无变化）
        """
        if not self._baseline and not self._paths:
            return None
        current = self._snapshot()
        reminders = []

        # 已跟踪文件：变更或删除
        for path, old_hash in self._baseline.items():
            if path not in current:
                reminders.append(self._fmt(self._reminders["deleted"], path))
            elif old_hash and current[path] != old_hash:
                reminders.append(self._fmt(self._reminders["changed"], path))
        # 新增文件
        for path in current:
            if path not in self._baseline:
                reminders.append(self._fmt(self._reminders["added"], path))

        self._baseline = current
        if reminders:
            updated = list(messages)
            updated.append({"role": "user", "content": "\n\n".join(reminders)})
            return updated
        return None
