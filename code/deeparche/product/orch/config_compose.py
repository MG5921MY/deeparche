"""配置字段组合语义（产品层单点——2026-11-17 OUT-000308）。

背景：配置来源仍保持"本地级/用户级二选一、不跨层合并"；本模块只解决
**同一来源内部**的字段如何与默认值/内置集合组合。默认 `extend`（默认集 +
用户项，按 identity 去重保序），可显式 `replace`（用户项完全覆盖默认集）。
只支持当前 `X` + `X_mode` 组合语义；旧 `*_extend` / `*_replace` 不再识别。

边界：
- 不读取/合并跨文件配置层（来源选择仍由 `config.py` 单源负责）；
- 不改变字段的默认集内容（默认集由各领域常量注入）；
- 配置错误（坏 mode、非数组值）一律 fail-visible。
"""

from __future__ import annotations

import os
import warnings
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any, Literal, TypeAlias

MergeKind: TypeAlias = Literal["extend", "replace"]

#: 合法组合模式（`extend` 默认；`replace` 完全覆盖默认集）
MERGE_MODES: tuple[str, ...] = ("extend", "replace")


def map_merge(base: Mapping[str, Any] | None,
              override: Mapping[str, Any] | None) -> dict[str, Any]:
    """映射字段组合：同 key 覆盖；数组/标量整体替换，不递归拼接。

    单源委托平台纯函数 `orch.model_config.deep_merge`（同一实现，
    不复制一套递归合并逻辑）；本函数只固定**配置语义命名**。
    """
    from deeparche.orch.model_config import deep_merge

    return deep_merge(dict(base or {}), dict(override or {}))


class ConfigComposeError(ValueError):
    """配置组合错误（上下文带 `节.键`；调用方不静默回退）。"""


@dataclass(frozen=True)
class AgentDirectorySettings:
    """`[agents].directories` 生效设置（值 + 模式 + 是否配置值）。

    `include_defaults=False` ⇔ replace：发现链**不得**追加
    project/user/builtin 锚定；只使用 values。
    """

    values: tuple[Any, ...]
    mode: MergeKind
    configured: bool

    @property
    def include_defaults(self) -> bool:
        return self.mode != "replace"


@dataclass(frozen=True)
class InstructionSettings:
    """`[agent].instructions_files` 生效设置（值 + 模式 + 是否配置值）。

    `include_anchors=False` ⇔ replace：不加载 user/cwd AGENTS.md 锚定；
    只使用 values。
    """

    values: tuple[Any, ...]
    mode: MergeKind
    configured: bool

    @property
    def include_anchors(self) -> bool:
        return self.mode != "replace"


def path_identity(value: Any) -> str:
    """路径 identity：expanduser + 分隔符归一 + normpath + normcase。

    仅用于去重比较，不改变原值（原值仍按各自消费者既有规则解析基准）。
    Windows 大小写不敏感由 `normcase` 表达；POSIX 保留大小写。
    """
    text = str(value).strip()
    if not text:
        return ""
    text = os.path.expanduser(text)
    # 可移植配置：两种分隔符都按本机分隔符归一后再比较。
    text = text.replace("\\", os.sep).replace("/", os.sep)
    return os.path.normcase(os.path.normpath(text))


def _dedupe(values: Iterable[Any], identity: Callable[[Any], Any]) -> list[Any]:
    """按 identity 去重保序（保留首次出现的原值）。"""
    seen: set[Any] = set()
    out: list[Any] = []
    for value in values:
        key = identity(value)
        if key in seen:
            continue
        seen.add(key)
        out.append(value)
    return out


def _as_mapping(value: Any, path: str) -> Mapping[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise ConfigComposeError(
            f"{path} 必须是配置表，实际 {type(value).__name__}")
    return value


def _as_list(value: Any, path: str) -> list[Any]:
    if isinstance(value, (list, tuple)):
        return list(value)
    raise ConfigComposeError(f"{path} 必须是数组，实际 {type(value).__name__}")


def _normalize_mode(value: Any, path: str) -> MergeKind:
    mode = str(value).strip().lower()
    if mode not in MERGE_MODES:
        raise ConfigComposeError(
            f"{path} 非法: {value!r}（可选: {' / '.join(MERGE_MODES)}）")
    return mode  # type: ignore[return-value]


def field_configured(section: Mapping[str, Any] | None, key: str) -> bool:
    """字段是否被配置（只认新字段；旧别名出现会在解析时报错）。"""
    sec = section or {}
    return key in sec


def _resolve_field(
    section: Mapping[str, Any] | None,
    key: str,
    *,
    default: Iterable[Any] = (),
    identity: Callable[[Any], Any] = str,
    path: str = "",
    mode: str | None = None,
) -> tuple[list[Any], MergeKind, bool]:
    """解析一个 list 字段 → (生效值, 模式, 是否配置了值)。

    只接受当前 `X` + `X_mode = "extend"|"replace"`；旧 `X_extend` /
    `X_replace` 不识别、不读取、不迁移。
    `X_mode` 无 X 是显式声明（DEC-000078 A）：replace → 空，
    extend → 默认集；configured=True。完全无 mode 才是未配置值。
    """
    sec = _as_mapping(section, path or key)
    base = f"{path}.{key}" if path else key
    has_new = key in sec
    raw_mode = sec.get(f"{key}_mode")
    if mode is not None:
        # 调用方已完成模式校验（如 snapshot 先按既有可见告警回退）——
        # 仍校验一次，防止绕过公共入口写入坏值。
        effective_mode = _normalize_mode(mode, f"{base}_mode")
    elif raw_mode is not None:
        effective_mode = _normalize_mode(raw_mode, f"{base}_mode")
    else:
        effective_mode = "extend"

    if not has_new:
        # DEC-000078 A：X_mode 无 X 是显式模式声明（configured=True）。
        # replace -> 空；extend -> 默认集；完全无 mode -> 未配置值。
        if mode is not None or raw_mode is not None:
            if effective_mode == "replace":
                return [], effective_mode, True
            return _dedupe(default, identity), effective_mode, True
        return _dedupe(default, identity), effective_mode, False

    values = _as_list(sec[key], base)
    if effective_mode == "replace":
        return _dedupe(values, identity), effective_mode, True
    return _dedupe([*default, *values], identity), effective_mode, True


def resolve_list_setting(
    section: Mapping[str, Any] | None,
    key: str,
    *,
    default: Iterable[Any] = (),
    identity: Callable[[Any], Any] = str,
    path: str = "",
    mode: str | None = None,
) -> list[Any]:
    """解析 list 字段（默认 extend；`[]` 语义固定）。

    - `extend + []` = 不追加（返回默认集）
    - `replace + []` = 显式清空
    """
    values, _mode, _configured = _resolve_field(
        section, key, default=default, identity=identity, path=path, mode=mode)
    return values


def resolve_optional_list_setting(
    section: Mapping[str, Any] | None,
    key: str,
    *,
    default: Iterable[Any] = (),
    identity: Callable[[Any], Any] = str,
    path: str = "",
) -> list[Any] | None:
    """同 `resolve_list_setting`，但未配置值返回 None（供"None=内置默认"语义）。"""
    values, _mode, configured = _resolve_field(
        section, key, default=default, identity=identity, path=path)
    return values if configured else None


def _section(config: Mapping[str, Any] | None, name: str,
             *, path: str) -> Mapping[str, Any]:
    if config is None:
        return {}
    root = _as_mapping(config, path)
    value = root.get(name)
    if value is None:
        return {}
    return _as_mapping(value, f"{path}.{name}")


# ============================================================
# 发现集合
# ============================================================

def _warn_replace_empty(label: str, values: Iterable[Any]) -> None:
    """replace + [] 的可见高风险提示（允许，不阻止）。"""
    if not list(values):
        warnings.warn(
            f"{label} replace + []：默认集合被完全清空（高风险，允许）",
            RuntimeWarning, stacklevel=3)


def resolve_instruction_settings(
    toml_config: Mapping[str, Any] | None,
) -> InstructionSettings:
    """`[agent].instructions_files` → 值 + 模式 + 是否配置。"""
    values, mode, configured = _resolve_field(
        _section(toml_config, "agent", path="配置"),
        "instructions_files", default=(), identity=path_identity,
        path="[agent]")
    if mode == "replace":
        _warn_replace_empty("[agent].instructions_files", values)
    return InstructionSettings(tuple(values), mode, configured)


def resolve_agent_directory_settings(
    toml_config: Mapping[str, Any] | None,
) -> AgentDirectorySettings:
    """`[agents].directories` → 值 + 模式 + 是否配置。

    0.50.0：`[agents]` 只接受 directories / directories_mode——内联
    `[agents.<name>]` 已删除，未知键 fail-visible（不静默忽略）。
    """
    section = _section(toml_config, "agents", path="配置")
    unknown = sorted(set(section) - {"directories", "directories_mode"})
    if unknown:
        raise ConfigComposeError(
            f"[agents] 未知键: {unknown}（仅接受 directories / "
            f"directories_mode；内联 [agents.<name>] 已删除——请使用预设目录）")
    values, mode, configured = _resolve_field(
        section, "directories", default=(), identity=path_identity,
        path="[agents]")
    if mode == "replace":
        _warn_replace_empty("[agents].directories", values)
    return AgentDirectorySettings(tuple(values), mode, configured)


def resolve_tool_paths(tools_config: Mapping[str, Any] | None) -> list[Any]:
    """`[tools].paths`（工具 manifest 清单；extend 默认）。"""
    return resolve_list_setting(
        _as_mapping(tools_config, "[tools]"), "paths",
        identity=path_identity, path="[tools]")


def resolve_skill_directories(
    toml_config: Mapping[str, Any] | None,
    *,
    defaults: Iterable[Any] = (),
) -> list[Any]:
    """`[skills].directories`（默认技能目录 + 用户项；replace 可完全覆盖）。"""
    return resolve_list_setting(
        _section(toml_config, "skills", path="配置"),
        "directories", default=defaults, identity=path_identity,
        path="[skills]")


# ============================================================
# 过滤集合
# ============================================================

def resolve_file_tools_config(
    file_config: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """解析 `[tools.file]` 过滤/编码字段（只认 X + X_mode；默认集由 builtin 合并）。

    - skip_dirs / skip_files / readonly_paths：值与 mode；内置默认集由
      `builtin.file_tools` 按同款 `*_mode` 合并（不在本处重复默认集）。
    - ignore_files：产品默认 `.gitignore` + `.deeparcheignore`；extend 默认
      追加用户项，replace 完全覆盖。
    - text_encodings：唯一配置源；校验/归一走 `builtin.file_io`
      `normalize_text_encodings`（字符串数组 + codecs.lookup），非法即
      fail-visible。解析结果随 `product_tools_config` 返回给消费者。
    """
    from deeparche.builtin.file_io import normalize_text_encodings
    from deeparche.product.orch import paths

    cfg = dict(_as_mapping(file_config, "[tools.file]"))
    for key in ("skip_dirs", "skip_files", "readonly_paths"):
        values, mode, configured = _resolve_field(
            cfg, key, default=(), identity=str, path="[tools.file]")
        if configured:
            cfg[key] = values
            cfg[f"{key}_mode"] = mode

    default_ignore = (".gitignore", paths.IGNORE_FILENAME)
    values, _mode, _configured = _resolve_field(
        cfg, "ignore_files", default=default_ignore, identity=str,
        path="[tools.file]")
    cfg["ignore_files"] = values
    cfg.pop("ignore_files_mode", None)
    try:
        cfg["text_encodings"] = list(
            normalize_text_encodings(cfg.get("text_encodings")))
    except ValueError as exc:
        raise ConfigComposeError(str(exc)) from exc
    return cfg


def _media_section(tools_config: Mapping[str, Any] | None) -> Mapping[str, Any]:
    root = _as_mapping(tools_config, "[tools]")
    if "media" not in root:
        return root
    return _as_mapping(root.get("media"), "[tools.media]")


def resolve_media_exts(
    tools_config: Mapping[str, Any] | None,
) -> frozenset[str]:
    """`[tools.media].media_exts` → 生效扩展名集合（extend 默认）。

    只接受当前 `media_exts` + `media_exts_mode`。
    未知扩展名忽略（与既有行为一致）。
    """
    from deeparche.core.media import DEFAULT_MEDIA_EXTS, EXT_TO_MIME

    default = tuple(sorted(DEFAULT_MEDIA_EXTS))
    values, _mode, _configured = _resolve_field(
        _media_section(tools_config), "media_exts", default=default,
        identity=lambda v: str(v).strip().lower(), path="[tools.media]")
    enabled = {str(v).strip().lower() for v in values}
    return frozenset(v for v in enabled if v in EXT_TO_MIME)


def resolve_env_whitelist(
    toml_config: Mapping[str, Any] | None,
) -> list[str] | None:
    """`[sandbox].env_whitelist` → 生效白名单；None = 使用 core 内置默认。

    只接受当前 `env_whitelist` + `env_whitelist_mode`。
    """
    from deeparche.core.sandbox import SubprocessSandbox

    section = _section(toml_config, "sandbox", path="配置")
    default = tuple(SubprocessSandbox.DEFAULT_ENV_WHITELIST)
    return resolve_optional_list_setting(
        section, "env_whitelist", default=default, identity=str,
        path="[sandbox]")


def resolve_field_mode(
    section: Mapping[str, Any] | None,
    key: str,
    *,
    path: str = "",
) -> MergeKind:
    """只解析字段组合模式（不返回值；供 `/config` 诊断）。"""
    _values, mode, _configured = _resolve_field(
        section, key, default=(), identity=str, path=path)
    return mode


def composition_summary(
    toml_config: Mapping[str, Any] | None,
) -> list[str]:
    """`/config` 的字段组合摘要（模式 + 声明数/锚定开关）。

    不写盘、不改变值；仅把当前来源内的组合语义显式化，避免用户误以为
    `replace` 被忽略。来源路径仍由 `/config` 的既有来源行展示。
    """
    cfg = _as_mapping(toml_config, "配置")
    lines: list[str] = []

    def _settings_line(label: str, section_name: str, key: str) -> None:
        try:
            values, mode, _configured = _resolve_field(
                _section(cfg, section_name, path="配置"), key,
                default=(), identity=path_identity, path=f"[{section_name}]")
            anchor_state = ("默认锚定开启" if mode != "replace"
                            else "默认锚定关闭")
            lines.append(
                f"{label}={mode}（声明 {len(values)}；{anchor_state}）")
        except ConfigComposeError as exc:
            lines.append(f"{label}=invalid（{exc}）")

    _settings_line("[agents].directories", "agents", "directories")
    _settings_line("[agent].instructions_files", "agent", "instructions_files")
    _settings_line("[skills].directories", "skills", "directories")
    _settings_line("[tools].paths", "tools", "paths")

    filter_fields = (
        ("[tools.file].skip_dirs", "tools.file", "skip_dirs"),
        ("[tools.file].skip_files", "tools.file", "skip_files"),
        ("[tools.file].readonly_paths", "tools.file", "readonly_paths"),
        ("[tools.file].ignore_files", "tools.file", "ignore_files"),
        ("[tools.media].media_exts", "tools.media", "media_exts"),
        ("[sandbox].env_whitelist", "sandbox", "env_whitelist"),
        ("[snapshot].exclude", "snapshot", "exclude"),
    )
    for label, section_path, key in filter_fields:
        section: Any = cfg
        try:
            for part in section_path.split("."):
                section = _as_mapping(section, f"[{section_path}]").get(part)
            mode = resolve_field_mode(
                section, key, path=f"[{section_path}]")
            lines.append(f"{label}={mode}")
        except ConfigComposeError as exc:
            lines.append(f"{label}=invalid（{exc}）")
    return lines
