"""workspace_scaffold —— DeepArche 工作区脚手架（产品级工具——2026-09-18）。

定位：给 LLM（兼用户）使用的 tools——快速准备一个可跑的 DeepArche 项目骨架。
- library（默认）：最小骨架（README/配置/两个入口/依赖样例）——import 开发；
- vendor（显式）：把 deeparche 运行时代码复制进工作区（深度定制）；
- docs_only：仅 README（说明 + 指针 + 下一步），不生成代码。

契约（产品 pack 通道——W0-1 2026-10-06 统一）：
    register(registry, *, work_dir) -> None   # 与用户工具同款签名
                                              # work_dir = 装配期工作目录

路径语义（2026-11-04 OUT-000118）：
- 默认基准 = `register(..., work_dir=...)` 捕获的**装配期工作目录**（不是 cwd）；
- 显式 `path` 覆盖：绝对路径原样；相对路径相对 **work_dir**；
- 父路径必须已存在；最终目标 = 父路径 / name；
- 结果文本回显最终绝对路径（不一致可见，不静默）。
- 默认值单源 = 包内 defaults.toml（勿在本文件或别处硬编码默认值）。

覆盖硬规则（用户定稿）：
- 默认 overwrite=false：目标目录必须不存在，否则拒绝（可见原因 + 怎么办）；
- 显式 overwrite=true：允许覆盖——结果首行警示「已覆盖」；仅写同名模板
  文件（不清理其他文件、不做智能合并）。

缓存红线：description/schema 为稳定契约（无版本号/无动态数量）——本工具
新增进产品工具面时在发行说明记录一次缓存纪元，此后字节稳定。
"""

from __future__ import annotations

import os
import re
import shutil
import tomllib
from pathlib import Path

_PACK_DIR = Path(__file__).resolve().parent
_TEMPLATES = _PACK_DIR / "templates"
_LIBRARY_MINIMAL = _TEMPLATES / "library_minimal"

# vendor 复制范围（约定子集——与 MANUAL/生成物 VENDOR_NOTES 一致）：
# 运行时代码 + 配置参考 + 契约清单；排除 tests/scripts/examples/docs 等
_VENDOR_SUBDIRS = ("core", "llm", "orch", "builtin", "product")
_VENDOR_FILES = ("__init__.py", "deeparche.example.toml", "CONTRACT.md")

# name 合法性（纯目录名——防路径成分注入）
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")

_COMBOS = {
    # mode: (允许的 scaffold 集, 该 mode 的默认 scaffold)
    "library": ({"minimal", "docs_only"}, "minimal"),
    "vendor": ({"full"}, "full"),
}


def _load_defaults() -> dict:
    """默认值单源（defaults.toml——每次调用读取；损坏即显式报错）。"""
    with open(_PACK_DIR / "defaults.toml", "rb") as f:
        data = tomllib.load(f)
    if not isinstance(data, dict):
        raise ValueError("workspace_scaffold: defaults.toml 解析异常")
    return data


def _manifest_description() -> str:
    """工具描述（tool.toml 单源——稳定契约字节）。"""
    with open(_PACK_DIR / "tool.toml", "rb") as f:
        data = tomllib.load(f)
    desc = ((data.get("tool") or {}).get("description") or "").strip()
    if not desc:
        raise ValueError("workspace_scaffold: tool.toml 缺 description")
    return desc


def _validate_name(name: str) -> str | None:
    """校验目录名（None = 合法；否则返回可见原因）。"""
    if not name:
        return "目录名不能为空"
    if not _NAME_RE.match(name):
        return ("目录名只允许字母/数字/./-/_，且以字母或数字开头"
                f"（不能含路径分隔符）——实际: {name!r}")
    if name in (".", ".."):
        return f"目录名非法: {name!r}"
    return None


def _resolve_target(path_arg: str, name: str,
                    work_dir: str | Path = ".") -> tuple[Path | None, str]:
    """解析最终目标目录 = 父路径/name（None + 原因 = 拒绝）。

    父路径语义：显式 path（可用 ~；相对 → 相对 **work_dir**）或默认
    **work_dir**（不是 cwd）；**父路径必须已存在且是目录**（不静默创建任意父链）。
    """
    base_root = (Path(work_dir).expanduser()
                 if str(work_dir).strip() else Path.cwd())
    try:
        base_root = base_root.resolve()
    except OSError as exc:
        return None, f"work_dir 无法解析: {base_root}（{exc}）"
    if path_arg:
        base = Path(path_arg).expanduser()
        if not base.is_absolute():
            base = base_root / base
    else:
        base = base_root
    try:
        base = base.resolve()
    except OSError as exc:
        return None, f"父路径无法解析: {base}（{exc}）"
    if not base.is_dir():
        return None, (f"父路径不存在或不是目录: {base}"
                      "（请先创建父目录，或改用存在的 path）")
    return base / name, ""


def mode_for_generated(target: Path) -> int:
    """生成物 mode：deeparche.toml 0600；其余（permissions/.env.example/普通）0644。"""
    return 0o600 if target.name == "deeparche.toml" else 0o644


def _backup_existing_configs(target: Path) -> None:
    """overwrite=true 时，配置模板覆盖前备份（其他普通模板不强制）。"""
    from deeparche.product.orch.config_manager import ConfigManager
    for name, kind, mode in (
            ("deeparche.toml", "deeparche", 0o600),
            ("permissions.toml", "permissions", 0o644)):
        path = target / ".deeparche" / name
        if path.is_file():
            ConfigManager(path, kind=kind, new_mode=mode).backup()


def _write_tree(template_dir: Path, target: Path) -> list[str]:
    """把模板目录写入目标（同名覆盖——调用方已做 overwrite 判定）。

    文本走原子写 + 生成 mode；二进制复制后 POSIX 0644。
    返回写入的相对路径清单（sorted——结果稳定可测）。
    """
    from deeparche.product.orch.config_write import atomic_write_text
    written: list[str] = []
    for src in sorted(template_dir.rglob("*")):
        if not src.is_file() or "__pycache__" in src.parts:
            continue
        rel = src.relative_to(template_dir)
        dst = target / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        mode = mode_for_generated(dst)
        raw = src.read_bytes()
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            shutil.copyfile(src, dst)
            if os.name == "posix":
                os.chmod(dst, mode)
        else:
            atomic_write_text(dst, text, new_mode=mode)
        written.append(rel.as_posix())
    return written


def _copy_vendor_source(target: Path) -> list[str]:
    """复制 deeparche 运行时代码到 target/deeparche（vendor 模式）。

    返回写入的相对路径清单。源 = 本包安装目录（import 解析结果）。
    """
    import deeparche  # 自包（延迟 import——装载期零副作用）
    src_root = Path(deeparche.__file__).resolve().parent
    dst_root = target / "vendor" / "deeparche"  # 生成物：vendor/deeparche/（PYTHONPATH=vendor 可解析）
    written: list[str] = []
    for name in _VENDOR_FILES:
        src = src_root / name
        if not src.is_file():
            continue
        dst = dst_root / name
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        written.append(f"vendor/deeparche/{name}")
    for sub in _VENDOR_SUBDIRS:
        src_dir = src_root / sub
        if not src_dir.is_dir():
            continue
        for src in sorted(src_dir.rglob("*")):
            if not src.is_file() or "__pycache__" in src.parts:
                continue
            if src.suffix in (".pyc", ".pyo"):
                continue
            rel = src.relative_to(src_root)
            dst = dst_root / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            written.append(f"vendor/deeparche/{rel.as_posix()}")
    return written


def _format_result(target: Path, mode: str, scaffold: str,
                   written: list[str], overwritten: bool) -> str:
    """结构化结果文本（模型可消费：路径/模式/文件/下一步/说明书位置）。"""
    lines: list[str] = []
    if overwritten:
        lines.append(f"⚠ 已覆盖已存在目录: {target}"
                     "（overwrite=true——仅写入同名模板文件；未清理其他文件）")
    else:
        lines.append(f"✅ 工作区已创建: {target}")
    lines.append(f"模式: {mode} / 骨架: {scaffold}")
    lines.append(f"文件（{len(written)}）:")
    # 文件清单截断（vendor 可达上百个——结果保持可读/token 友好）
    shown = written if len(written) <= 24 else written[:16]
    lines.extend(f"  - {p}" for p in shown)
    if len(written) > len(shown):
        lines.append(f"  - …（共 {len(written)} 个——完整清单见目录树）")
    lines.append("下一步:")
    if scaffold == "docs_only":
        lines.append("  - 阅读 README.md 中的说明书指针与下一步清单")
    elif mode == "vendor":
        lines.append("  - 阅读 VENDOR_NOTES.md（使用/升级/守卫风险）")
        lines.append("  - 以 PYTHONPATH=vendor 运行/测试 vendored 源码")
    else:
        lines.append(f"  - cd {target}")
        lines.append("  - pip install -r requirements.txt（或用已装 deeparche 的环境）")
        lines.append("  - 复制 .deeparche/.env.example 为 .deeparche/.env 并填入密钥")
        lines.append("  - python main_agent.py \"你好\"")
        lines.append("  - 配置落在 .deeparche/（来源层）——放项目根不会被读取")
    lines.append(f"说明书（MANUAL.md）: {_PACK_DIR / 'MANUAL.md'}")
    return "\n".join(lines)


def _scaffold_impl(mode: str = "", name: str = "", path: str = "",
                   scaffold: str = "", overwrite: bool = False, *,
                   work_dir: str | Path = ".") -> str:
    """准备工作区骨架（默认值见包内 defaults.toml——勿在调用处重复默认）。

    `work_dir` 由 `register(..., work_dir=...)` 捕获后注入，是 `path` 缺省
    和相对路径的基准；工具模型参数面不暴露它。
    """
    defaults = _load_defaults()
    mode = (mode or str(defaults.get("mode") or "library")).strip().lower()
    name = (name or str(defaults.get("name") or "")).strip()
    scaffold = (scaffold or "").strip().lower()
    if not isinstance(overwrite, bool):
        overwrite = bool(overwrite)

    if mode not in _COMBOS:
        return (f"错误: mode 非法: {mode!r}（可选: "
                + " / ".join(sorted(_COMBOS)) + "）")
    allowed, default_scaffold = _COMBOS[mode]
    if scaffold:
        # 显式传入——必须匹配模式（不静默改写用户输入）
        if scaffold not in allowed:
            return (f"错误: mode={mode} 不支持 scaffold={scaffold!r}"
                    f"（可选: {' / '.join(sorted(allowed))}）")
    else:
        # 未显式传：library 走 defaults.toml 单源；其余模式走模式默认
        from_defaults = (str(defaults.get("scaffold") or "")
                         if mode == "library" else "")
        scaffold = from_defaults if from_defaults in allowed else default_scaffold

    name_err = _validate_name(name)
    if name_err:
        return f"错误: {name_err}"

    target, reason = _resolve_target(path, name, work_dir)
    if target is None:
        return f"错误: {reason}"

    exists = target.exists()
    if exists and not overwrite:
        return (
            f"错误: 目标目录已存在: {target}\n"
            "默认不覆盖（overwrite=false）。可选：\n"
            "  - 换一个 name（如 name=\"<项目名>\"）；或\n"
            "  - 换一个 path（父目录）；或\n"
            "  - 显式 overwrite=true 强制覆盖（仅写同名模板文件）")
    if exists and not target.is_dir():
        return f"错误: 目标路径已存在且不是目录: {target}"

    target.mkdir(parents=True, exist_ok=True)
    if exists and overwrite:
        _backup_existing_configs(target)
    if mode == "vendor":
        written = _copy_vendor_source(target)
        notes = _TEMPLATES / "vendor_notes.md"
        dst_notes = target / "VENDOR_NOTES.md"
        shutil.copy2(notes, dst_notes)
        written.append("VENDOR_NOTES.md")
    elif scaffold == "docs_only":
        readme = _TEMPLATES / "docs_only_readme.md"
        dst_readme = target / "README.md"
        shutil.copy2(readme, dst_readme)
        written = ["README.md"]
    else:
        written = _write_tree(_LIBRARY_MINIMAL, target)
    return _format_result(target, mode, scaffold, written, overwritten=exists)


def _make_scaffold(work_dir: str | Path):
    """把装配期 work_dir 绑定进工具 fn（模型参数面不出现 work_dir）。"""
    def _scaffold(mode: str = "", name: str = "", path: str = "",
                  scaffold: str = "", overwrite: bool = False) -> str:
        return _scaffold_impl(mode, name, path, scaffold, overwrite,
                               work_dir=work_dir)
    return _scaffold


def register(registry, *, work_dir: str,
             tools_config: dict | None = None) -> None:
    """注册 workspace_scaffold 工具（产品 pack 契约——
    register(registry, *, work_dir)；W0-1 2026-10-06 统一——work_dir =
    装配期工作目录，也是 path 缺省/相对路径的基准）。

    schema 描述从 defaults.toml 单源拼装（默认目录名不写死在多处）。
    """
    defaults = _load_defaults()
    default_name = str(defaults.get("name") or "deeparche_workspace")
    default_mode = str(defaults.get("mode") or "library")
    default_scaffold = str(defaults.get("scaffold") or "minimal")
    registry.add(
        name="workspace_scaffold",
        description=_manifest_description(),
        parameters={
            "type": "object",
            "properties": {
                "mode": {
                    "type": "string",
                    "description": (
                        "安装形态：library=环境已装 deeparche 后 import 开发"
                        f"（默认 {default_mode}）；vendor=把 deeparche 源码"
                        "复制进工作区（深度定制）"),
                },
                "name": {
                    "type": "string",
                    "description": f"工作区目录名（默认 {default_name}）",
                },
                "path": {
                    "type": "string",
                    "description": (
                        "父目录（缺省=装配期 work_dir；相对路径相对 work_dir；"
                        "显式 path 覆盖；须已存在）"),
                },
                "scaffold": {
                    "type": "string",
                    "description": (
                        "骨架规模：minimal=最小可改骨架"
                        f"（library 默认 {default_scaffold}）；docs_only=仅"
                        " README（说明+指针）；full=vendor 专用（复制源码）"),
                },
                "overwrite": {
                    "type": "boolean",
                    "description": (
                        "true=允许覆盖已存在目标目录（默认 false——目标"
                        "必须不存在；覆盖结果会警示「已覆盖」）"),
                },
            },
            "required": [],
        },
        fn=_make_scaffold(work_dir),
        # 元数据：写工作区（非只读）——审批链按产品策略展示风险
        writes_local=True,
        risk_level="medium",
    )
