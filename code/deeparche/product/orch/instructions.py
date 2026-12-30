"""
指令加载与文件监视——Kilo SystemContext 同构实现（更省 token 版本）。

设计来源：kilocode instruction-context.ts + system-context/index.ts

机制（与 Kilo 一致的三态模型）：
- baseline：新会话时把 AGENTS.md 等指令文件**完整渲染注入 system**
  （"Instructions from: {path}\n{content}"，会话内字节固定 → 缓存安全）
- update：会话中检测到文件变更 → **轻量提醒注入对话流**（一次性，
  不注入内容、不修改 system）→ 模型主动用 read 读取最新内容
  （变更监视器 FileWatcher 为平台通用能力——见 orch/watcher.py；
  本模块只负责产品的发现与渲染约定）
- removed：文件消失时提醒

与 Kilo 的差异（更省 token）：
- Kilo 变更时注入"完整替换文本"（模型无需读文件，但 token 重）
- 本实现变更时只注入一行提醒（模型依赖现有 read 工具按需读取）

缓存安全：
- system 基线会话内不变（前缀缓存永远命中）
- 提醒是一次性注入（对话流末尾），内容轻量，不影响稳定前缀

记忆约定（对齐 MiMo-Code data/memory 文件方式）：
- 记忆 = 普通 md 文件（默认目录 .deeparche/memory/——两级 project/+
    timeline/——2026-08-19 注释修正），模型用现有文件工具读写
  （read/edit/write/shell 搜索），人类可读、易维护
- 记忆文件同样被监视：变更时提醒（不注入内容），模型按需读取
- 后续如有需要可新增向量化检索工具，不需要时零复杂度
"""

from __future__ import annotations

import hashlib
import json
import warnings
from dataclasses import dataclass
from pathlib import Path

from deeparche.builtin.file_io import FidelityError, read_text

#: 单条指令文件上限（0.43.1）：避免任意大文件/日志把 system 撑爆。
MAX_INSTRUCTION_FILE_BYTES = 256 * 1024


def _warn_skip(path: Path, reason: str) -> None:
    warnings.warn(
        f"[instructions] 跳过 {path}：{reason}", RuntimeWarning, stacklevel=3)


# ============================================================
# 指令文件发现与渲染
# ============================================================

def candidate_instruction_files(work_dir: str,
                                extra_files: list[str] | None = None,
                                *, include_anchors: bool = True,
                                ) -> list[Path]:
    """候选指令文件（**包含启动时不存在者**——监视用；0.46）。

    这是 `discover_instruction_files` 的全集：用户级 AGENTS.md、cwd
    AGENTS.md、`[agent].instructions_files`（任意 .md）。存在性由调用方
    过滤（渲染只读存在的；监视需要包含"未来会创建"的路径）。

    `include_anchors=False`（[agent].instructions_files replace）：不加入
    user/cwd AGENTS.md 锚定，只使用 extra_files。
    """
    files: list[Path] = []
    if include_anchors:
        from deeparche.product.orch.config import user_config_dir
        global_cfg = user_config_dir() / "AGENTS.md"
        files.append(global_cfg)
        files.append(Path(work_dir).resolve() / "AGENTS.md")
    for f in extra_files or []:
        p = Path(f).expanduser()
        if not p.is_absolute():
            p = Path(work_dir) / p
        if p.suffix.lower() != ".md":
            _warn_skip(p, "仅接受 .md 指令文件")
            continue
        if p not in files:
            files.append(p)
    return files


def discover_instruction_files(work_dir: str,
                               extra_files: list[str] | None = None,
                               *, include_anchors: bool = True,
                               ) -> list[Path]:
    """发现**当前存在**的指令文件（渲染用；候选集见 candidate_*）。"""
    return [p for p in candidate_instruction_files(
        work_dir, extra_files, include_anchors=include_anchors)
        if p.exists()]


def render_instructions(files: list[Path], format_template: str | None = None,
                        *, text_encodings: tuple[str, ...] = ()) -> str:
    """渲染指令文本（Kilo 格式：Instructions from: {path}）。

    参数：
        files: 指令文件路径列表
        format_template: 自定义格式模板（占位符 {path} {content}；
            None = 默认 "Instructions from: {path}\\n{content}"）
        text_encodings: `[tools.file].text_encodings` 的产品解析结果（显式
            注入——builtin 不读 TOML）。读取/解码统一走
            `builtin/file_io.read_text`；二进制或未声明非 UTF-8 跳过并
            warn，不把 U+FFFD 注入上下文。

    返回：
        渲染后的指令文本（空列表时返回空字符串）
    """
    template = format_template or "Instructions from: {path}\n{content}"
    sections = []
    for path in files:
        # 0.43.1：只接受 .md；大小/NUL 在读取前/后双重边界（system 注入面）。
        if path.suffix.lower() != ".md":
            _warn_skip(path, "仅接受 .md 指令文件")
            continue
        try:
            size = path.stat().st_size
        except OSError as exc:
            _warn_skip(path, f"无法读取（{exc}）")
            continue
        if size > MAX_INSTRUCTION_FILE_BYTES:
            _warn_skip(path, f"超过 {MAX_INSTRUCTION_FILE_BYTES} 字节上限")
            continue
        try:
            content = read_text(path, encodings=text_encodings).text
        except FidelityError as exc:
            # binary / unknown encoding：可见跳过（不 replace 成乱码）。
            reason = "疑似二进制（含 NUL）" if "二进制" in str(exc) else str(exc)
            _warn_skip(path, reason)
            continue
        except OSError as exc:
            _warn_skip(path, f"无法读取（{exc}）")
            continue
        sections.append(template.format(path=path, content=content))
    return "\n\n".join(sections)


def render_memory_note(memory_dir: Path, template: str | None = None, *,
                       global_memory_dir: Path | None = None) -> str:
    """渲染记忆约定提示（workspace context，静态；模型主动调用，不自动注入）。

    统一记忆工具（两工具 × 三平面 × 两形态）：
    - `memory`：结构化 record（session/project/global；search/read/save/forget）
    - `memory_docs`：project/global 的 documents/ Markdown 只读检索/读取
      （文档由 file 工具维护）
    - 落点：session `<sessions>/<sid>/.state/memory.json`；project
      `<workdir>/.deeparche/memory/`（`memory.json` + `documents/`）；global
      `<user_root>/.deeparche/global/memory/`（同上）
    - 旧 `project/`、`timeline/` 文档不自动读取、不自动迁移（需手工移入
      documents/）

    参数：
        memory_dir: 项目记忆根路径
        template: 自定义提示模板（占位符 {memory_dir} / {global_memory_dir}；
            None = 默认文案）
        global_memory_dir: 用户级记忆根（None = 经 paths 单源解析）
    """
    if global_memory_dir is None:
        from deeparche.product.orch import paths
        global_memory_dir = paths.global_memory_dir()
    if template is not None:
        # P0-4：模板缺占位符时 KeyError 防御（自定义模板可能缺占位符）
        try:
            return template.format(memory_dir=memory_dir,
                                   global_memory_dir=global_memory_dir)
        except (KeyError, IndexError):
            return template
    return (
        "Memory 记忆（主动调用，不自动注入）：\n"
        "- memory 工具：结构化 record（search/read/save/forget；"
        "scope=session/project/global，search 缺省 all，read/save/forget 显式单一 scope）\n"
        "- memory_docs 工具：只读 Markdown 文档（search/read；"
        "scope=project/global；文档用 file 工具维护）\n"
        f"- 落点：session=<sessions>/<sid>/.state/memory.json；"
        f"project={memory_dir}/（record memory.json + documents/）；"
        f"global={global_memory_dir}/（record memory.json + documents/）\n"
        "- 旧 project/、timeline/ 文档不自动读取、不自动迁移；"
        "需要保留请手工移入对应 documents/ 根\n"
        "- 记忆内容不自动注入；项目 documents/ Markdown 变更会收到文件提醒"
    )


# ============================================================
# Workspace context（0.46：user 通道；不进 system）
# ============================================================

def render_workspace_context(files: list[Path], memory_note: str = "",
                             global_rules: str = "",
                             format_template: str | None = None,
                             *, text_encodings: tuple[str, ...] = ()) -> str:
    """渲染工作区上下文（单条 user 消息；带 source/scope/priority 标签）。

    只读**存在**的指令文件；内容与 system 分离——AGENTS/memory/global_rules
    属于 workspace context，不是身份/权限。`text_encodings` 由 product 从
    `[tools.file]` 解析后显式传入（builtin 不读 TOML）。
    """
    sections: list[str] = []
    instr = render_instructions(
        [p for p in files if p.exists()], format_template,
        text_encodings=text_encodings)
    if instr:
        sections.append(
            "## Instructions（source=AGENTS.md / [agent].instructions_files；"
            "scope=workspace；priority=context）\n" + instr)
    if memory_note:
        sections.append(
            "## Memory（source=memory dir；scope=workspace；priority=context）\n"
            + memory_note)
    if global_rules:
        sections.append(
            "## Global rules（source=[prompts].global_rules；scope=workspace；"
            "priority=context）\n" + global_rules)
    if not sections:
        return ""
    return ('<workspace_context scope="workspace" priority="context">\n'
            + "\n\n".join(sections) + "\n</workspace_context>")


@dataclass
class WorkspaceContextState:
    """工作区上下文快照/刷新（装配期创建；resume/new 共用）。"""

    work_dir: str
    files: list[Path]
    memory_docs_dir: Path
    memory_note: str = ""
    global_rules: str = ""
    instructions_template: str | None = None
    #: `[tools.file].text_encodings` 的产品解析结果（builtin 不读 TOML）。
    text_encodings: tuple[str, ...] = ()

    def text(self) -> str:
        return render_workspace_context(
            self.files, self.memory_note, self.global_rules,
            self.instructions_template,
            text_encodings=self.text_encodings)

    def snapshot(self) -> dict:
        hashes: dict[str, str] = {}
        for p in self.files:
            if not p.exists() or not p.is_file():
                continue
            try:
                hashes[str(p)] = hashlib.sha256(p.read_bytes()).hexdigest()
            except OSError:
                continue
        text = self.text()
        digest = hashlib.sha256(
            (text + "\n" + json.dumps(hashes, sort_keys=True,
                                      ensure_ascii=False)).encode("utf-8")
        ).hexdigest()
        return {"digest": digest, "files": hashes}

    def watch_paths(self) -> list[Path]:
        # 只监视 project documents/ Markdown（不监视 record/旧目录）
        return list(self.files) + [self.memory_docs_dir]

    def inject_initial(self, context, checkpoint: dict) -> dict:
        """新会话：注入完整工作区上下文（一条 user 消息）。"""
        text = self.text()
        snap = self.snapshot()
        if text:
            context.inject(text, kind="workspace_context")
        checkpoint["workspace_context"] = snap
        return snap

    def refresh(self, context, checkpoint: dict) -> bool:
        """resume：快照不一致 → 轻量提醒（不重注全文）；一致 → no-op。"""
        stored = checkpoint.get("workspace_context") or {}
        current = self.snapshot()
        if not stored:
            self.inject_initial(context, checkpoint)
            return True
        if stored.get("digest") == current.get("digest"):
            return False
        old = stored.get("files") or {}
        new = current.get("files") or {}
        changed = sorted(
            {Path(k).name for k in set(old) | set(new)
             if old.get(k) != new.get(k)})
        names = "、".join(changed) if changed else "工作区文件"
        context.inject(
            "[workspace context 变更] " + names
            + " 与上次快照不一致；如需最新内容请读取该文件（内容不自动注入）。",
            kind="workspace_context")
        checkpoint["workspace_context"] = current
        return True
