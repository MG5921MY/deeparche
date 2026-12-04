"""
工具输出落盘（统一能力——2026-09-13 工具默认与信息可见性批次·子任务 B）。

设计（V3 用户定案——见 .tasks/PLAN/工具默认与信息可见性-20260913.md）：
- **落盘是工具侧能力**：内置工具在自身实现中显式调用本模块（同层依赖）；
  内核不感知（内核只保留自洽截断兜底——可见标记）；
- **单源语义**：全部内置工具共用 `store_preview`（预览 + 路径引用）；
- **不做自动套用**（无包装器）：自定义/第三方工具可调用发行库本方法，
  或复制实现（docs/extending.md 指引）；未接入者由内核可见截断兜底；
- **失败可见回退**：未配置目录（None）或写入失败 → 截断 + 可见标记
  （不静默、不阻断）；
- **可靠性**：原子写（临时文件 + 有界重试的原子替换）；线程安全（锁 + 序号）；
  确定性命名（无时间戳）：`<tool>-<seq:04d>-p<pid>.txt`（pid 防跨进程覆盖）；
- 平台零约定：目录由装配方显式传入（本模块不发明目录、无默认值）。

职责：builtin 层工具基础设施；仅依赖 core 与标准库。
"""

from __future__ import annotations

import itertools
import os
import re
import threading

from deeparche.core.atomic import replace_with_retry
from deeparche.core.tools import TRUNCATE_SUFFIX

# 可见截断标记单源（core.tools.TRUNCATE_SUFFIX——2026-09-14 收敛：此前本处
# 与内核各写一份，语义宣称一致却无机制保证）

_NAME_CLEAN = re.compile(r"[^a-z0-9_-]+")
_seq_lock = threading.Lock()
_seq = itertools.count(1)


def _tool_slug(tool_name: str) -> str:
    """工具名净化（文件名安全：小写字母/数字/下划线/连字符）。"""
    slug = _NAME_CLEAN.sub("-", (tool_name or "").strip().lower()).strip("-")
    return slug or "tool"


def store_output(text: str, tool_name: str, dump_dir: str | None) -> str | None:
    """全量写入输出文件；返回写入路径，或 None（未配置/写入失败）。

    原子写：先写 `<path>.tmp-<pid>` 再有界重试替换（防半文件；瞬时占用可重试）。
    线程安全：序号在锁内递增（并行工具批量命名唯一）。

    Args:
        text: 完整输出文本
        tool_name: 工具名（用于文件名；净化处理）
        dump_dir: 落盘目录（None = 未配置——不落盘）

    Returns:
        写入路径（str）或 None（未配置/失败——调用方回退可见截断）
    """
    if not dump_dir:
        return None
    try:
        os.makedirs(dump_dir, exist_ok=True)
        with _seq_lock:
            index = next(_seq)
        path = os.path.join(
            dump_dir, f"{_tool_slug(tool_name)}-{index:04d}-p{os.getpid()}.txt")
        tmp = f"{path}.tmp-{os.getpid()}"
        with open(tmp, "w", encoding="utf-8", errors="replace") as f:
            f.write(text)
        replace_with_retry(tmp, path)
        return path
    except Exception:
        # 落盘失败不阻断工具（回退可见截断——由 store_preview 处理）
        return None


def _display_path(path: str, work_dir: str | None) -> str:
    """引用路径展示：相对 work_dir（若可）——正斜杠统一（跨平台可读）。"""
    if work_dir:
        try:
            return os.path.relpath(path, work_dir).replace(os.sep, "/")
        except ValueError:
            pass
    return path.replace(os.sep, "/")


def store_preview(
    text: str,
    tool_name: str,
    dump_dir: str | None,
    budget: int = 0,
    work_dir: str | None = None,
    *,
    preview_mode: str = "head",
) -> str:
    """超预算 → 全量落盘 + 预览与路径引用；否则原样返回。

    语义（单源——所有内置工具共用）：
    - budget <= 0 或文本未超预算 → 原样返回（不落盘）；
    - 超预算 → 落盘全量 → 返回"预览 + 引用后缀"（后缀含路径与检索建议）；
      预览长度按 `budget - 后缀长度` 计算——**总长 ≤ budget**，保证引用
      不会被内核截断吃掉（截断后追加语义的落地）；
    - 未配置目录/写失败 → 截断 + 可见标记（不静默、不阻断）。

    Args:
        text: 工具原始输出
        tool_name: 工具名（命名与引用标注）
        dump_dir: 落盘目录（None = 不落盘——可见截断回退）
        budget: 结果预算（字符；0 = 不限——原样返回）
        work_dir: 引用路径展示基准（None = 原路径）
        preview_mode: `"head"`（默认，保持其他工具原语义）或
            `"head_tail"`（shell 构建错误常在尾部——保留头尾）。

    Returns:
        原样文本 / 预览+引用 / 截断+可见标记
    """
    if not budget or budget <= 0 or len(text) <= budget:
        return text
    path = store_output(text, tool_name, dump_dir)
    if path is None:
        # 未配置落盘目录（平台零约定）或写失败 → 可见截断（不静默）
        if preview_mode == "head_tail":
            return _head_tail_preview(text, budget) + TRUNCATE_SUFFIX
        return text[:budget] + TRUNCATE_SUFFIX
    display = _display_path(path, work_dir)
    suffix = (
        f"\n\n... 输出超过上限（共 {len(text)} 字符）——完整内容已保存："
        f"`{display}`——可用 file_read/file_grep 检索该文件"
    )
    if preview_mode == "head_tail":
        head_tail = _head_tail_preview(text, max(0, budget - len(suffix)))
        return head_tail + suffix
    head_len = max(0, budget - len(suffix))
    return text[:head_len] + suffix


def _head_tail_preview(text: str, budget: int) -> str:
    """头尾预览（头约 1/3、尾约 2/3；总长 ≤ budget）。"""
    if budget <= 0:
        return ""
    marker = "\n...\n"
    available = max(0, budget - len(marker))
    head_len = available // 3
    tail_len = available - head_len
    if head_len <= 0:
        return text[-tail_len:] if tail_len else ""
    if tail_len <= 0:
        return text[:head_len]
    return text[:head_len] + marker + text[-tail_len:]
