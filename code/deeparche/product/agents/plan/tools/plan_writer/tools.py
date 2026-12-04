"""plan_writer——plan 智能体专用计划工具（2026-08-25——路径受限）。

设计（用户定稿——智能体管控范畴内的专用写通道）：
- **唯一写通道**：plan 智能体的 [agent.tools] deny 黑名单挡掉 file_write/
  file_edit/shell 等全部工作区写工具——本工具是计划文件的唯一写入途径
- **路径硬约束**：所有读写锁定在 {cwd}/.deeparche/plans/ 下——realpath
  前缀校验（防 ../ 与符号链接逃逸）——工作区其他文件不可触碰
- **scope=agent:plan**：经智能体级能力加载（agent.toml tools 声明）——
  仅 plan 智能体可见——切出自动卸载
- 基准 = **注入的 `work_dir`**（2026-10-19 修）：此前取进程 cwd，而智能体级
  通道按 2026-10-11 裁定 A 是"work_dir 显式传入"⇒ 服务面/嵌入方用自定义
  work_dir 时计划文件会落到进程 cwd 下（与本文件"路径硬约束"自相矛盾）。
  `work_dir` 由装配处传入并在 `register` 期捕获。

回调注入合约：register(registry, *, work_dir) -> None（W0-1 2026-10-06
统一——用户文件零 import——复用 add）。work_dir = 装配期工作目录，
本工具的文件基准即它（不再回退进程 cwd）。
"""

from pathlib import Path

# 计划目录名（相对工作区根——与 .deeparche/memory 同级）
_PLANS_REL = Path(".deeparche") / "plans"


def _plans_dir(work_dir: str | Path) -> Path:
    """计划目录（**注入的 work_dir 基准**——懒创建由写路径负责）。"""
    return Path(work_dir) / _PLANS_REL


def _is_within(target: Path, base: Path) -> bool:
    """realpath 前缀校验（防御 ../ 与符号链接逃逸——大小写不敏感）。"""
    try:
        rt = str(target.resolve()).casefold()
        rb = str(base.resolve()).casefold()
    except OSError:
        return False
    return rt == rb or rt.startswith(rb + "/") or rt.startswith(rb + "\\")


def _safe_target(filename: str, work_dir: str | Path) -> Path | None:
    """校验并解析计划文件目标（纯文件名——仅计划目录下——None = 非法）。"""
    name = Path(filename or "").name.strip()  # 剥路径（防 ../ 注入——只取文件名）
    if not name:
        return None
    if not name.endswith(".md"):
        name += ".md"
    base = _plans_dir(work_dir)
    target = base / name
    if not _is_within(target, base):
        return None
    return target


def register(registry, *, work_dir, tools_config=None):
    """注册 plan_writer 工具族（plan_write/plan_read/plan_list）。"""
    # 注册期捕获基准（2026-10-19：不再在调用期读进程 cwd）
    base_dir = Path(work_dir)

    def _do_write(filename: str, content: str) -> str:
        target = _safe_target(filename or "plan", base_dir)
        if target is None:
            return "错误: 计划文件名非法或路径越界（仅 .deeparche/plans/ 下）"
        content = (content or "").strip()
        if not content:
            return "错误: 计划内容为空"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        return f"计划已写入: {target}（{len(content)} 字符——用户可见可编辑）"

    def _do_read(filename: str) -> str:
        target = _safe_target(filename, base_dir)
        if target is None:
            return "错误: 计划文件名非法或路径越界（仅 .deeparche/plans/ 下）"
        if not target.exists():
            return f"错误: 计划文件不存在: {target.name}（先 plan_write 创建）"
        return target.read_text(encoding="utf-8")

    def _do_list() -> str:
        plans = _plans_dir(base_dir)
        if not plans.is_dir():
            return "计划目录为空（.deeparche/plans/ 尚未创建）"
        files = sorted(p.name for p in plans.glob("*.md"))
        if not files:
            return "计划目录为空（.deeparche/plans/ 下无 .md 文件）"
        return "计划文件:\n" + "\n".join(f"- {f}" for f in files)

    registry.add(
        name="plan_write",
        description=(
            "将计划写入计划文件（唯一写通道——仅 .deeparche/plans/ 目录——"
            "工作区其他文件不可写）。filename 可选（缺省 plan.md）——content "
            "为 Markdown 全文。写后计划文件用户可见可编辑。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "filename": {
                    "type": "string",
                    "description": "计划文件名（可选——缺省 plan.md——自动补 .md）",
                },
                "content": {
                    "type": "string",
                    "description": "计划 Markdown 全文（步骤/风险/验证方式）",
                },
            },
            "required": ["content"],
        },
        fn=lambda filename="", content="": _do_write(filename or "", content),
        risk_level="medium",
    )
    registry.add(
        name="plan_read",
        description="读取指定计划文件内容（仅 .deeparche/plans/ 下——filename 缺省 plan.md）。",
        parameters={
            "type": "object",
            "properties": {
                "filename": {
                    "type": "string",
                    "description": "计划文件名（可选——缺省 plan.md）",
                },
            },
            "required": [],
        },
        fn=lambda filename="": _do_read(filename or ""),
        read_only=True,
    )
    registry.add(
        name="plan_list",
        description="列出计划目录（.deeparche/plans/）下的全部计划文件。",
        parameters={"type": "object", "properties": {}},
        fn=lambda: _do_list(),
        read_only=True,
    )
