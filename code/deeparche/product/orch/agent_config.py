"""智能体配置字段注册表与合并状态机（0.50.0 PLAN-000351 Phase 2）。

单一职责：
- **字段注册表**（`AGENT_FIELD_SPECS`）：每个可被 agent.toml 补充的字段声明
  路径、合并策略、模式键、默认值与 identity 规则；新增字段只加 `FieldSpec`。
- **合并状态机**：`state / override / extend / policy / replace / section` 六策略。
  - state：智能体身份字段（仅 supplement 层，缺省取默认）；
  - override：supplement 非 None 覆盖 base（max_turns / sampling 七字段）；
  - extend：路径/服务器列表（extend=base+supplement 去重；replace=supplement）；
  - policy：`[tools.policy]` 六字段按 DEC-000096 合并；
  - replace：`[prompts]` **整表覆盖**（不做 key merge）；
  - section：`[model_calls]` **section 级精准覆盖**（出现即整 section 替换，
    未出现的 section 继承全局；section 内不做 key merge）。
- **路径 normalize-then-merge**：main 相对 work_dir、agent 相对 preset dir，
  先绝对化再合并；tools.paths / skills.directories / hooks.paths 去重；
  `[[mcp.servers]]` 按 name 合并。
- **scoped schema**：只校验本阶段拥有的节（`[agent]` / `[tools]` 顶层与
  `[tools.policy]` / `[skills]` / `[hooks]` / `[mcp]` / `[prompts]` /
  `[model_calls]` / `[agents]`）；`[tools.<tool>]` 等动态节交给 handler。
  未知键统一 fail-visible，不维护"已删除键"清单。

边界：
- 不做运行期注册（scoped registry / package 物化属后续阶段）；
- 不读取配置文件（调用方提供 dict）；
- 旧键没有别名/双读/迁移。
"""

from __future__ import annotations

import copy
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

# ============================================================
# 键集单源
# ============================================================

#: `[prompts]` 全键（全局节与智能体级整表覆盖同一键集）
PROMPT_KEYS: tuple[str, ...] = (
    "framework_prompt",
    "system",
    "global_rules",
    "tools_description",
    "env_block",
    "shell_notes",
    "recommended_tools",
    "memory_note_template",
    "instructions_template",
    "loop_messages",
    "reminder_templates",
    "subagent_system_template",
    "title_prompt",
    "inject_messages",
)

#: sampling 七字段（`SamplingConfig.from_mapping` 同一键集）
SAMPLING_KEYS: tuple[str, ...] = (
    "temperature",
    "top_p",
    "stop",
    "frequency_penalty",
    "presence_penalty",
    "extra_body",
    "extra_kwargs",
)

#: `[model_calls.<name>]` 支持键（handler 字段单源——通用 14 键 + reviewer
#: 判别型 backend/uncertain_band/instructions；service / reviewer /
#: discriminator / auto_title / summarizer 实际读取键的并集）。
#: 旧 `prompt` / `prompt_file` 已删除（DEC-000153，0 兼容）：不在键集内 ⇒
#: agent/preset 校验即未知键 fail-visible；磁盘全局节由 service.call_config
#: 显式拒绝（带新键迁移提示）。
MODEL_CALL_KEYS: tuple[str, ...] = (
    "enabled",
    "provider",
    "model",
    "api_key",
    "prompt_system",
    "prompt_user",
    "prompt_system_file",
    "prompt_user_file",
    "fallback",
    "no_response_timeout_s",
    "max_tokens",
    "max_retries",
    "thinking",
    "thinking_effort",
    "backend",
    "uncertain_band",
    "instructions",
)

#: reviewer 后端枚举（`[model_calls.reviewer].backend`）
MODEL_CALL_BACKENDS: tuple[str, ...] = ("llm", "discriminator")

#: `[agent]` 节（智能体身份 + 运行策略）允许键
AGENT_KEYS: tuple[str, ...] = (
    "name",
    "description",
    "mode",
    "execution_mode",
    "persistent",
    "max_turns",
    *SAMPLING_KEYS,
)

#: 允许的 agent mode（D16：仅 primary|all；subagent 快照已退役）
AGENT_MODES: tuple[str, ...] = ("primary", "all")
MERGE_MODES: tuple[str, ...] = ("extend", "replace")

#: 智能体配置文件拥有的顶层节（动态节不在此列）
AGENT_TOP_SECTIONS: tuple[str, ...] = (
    "agent",
    "tools",
    "skills",
    "mcp",
    "hooks",
    "prompts",
    "model_calls",
)

STRATEGIES = ("state", "override", "extend", "policy", "replace", "section")


class AgentConfigError(ValueError):
    """智能体配置非法（fail-visible——错误信息含完整键路径）。"""


# ============================================================
# 字段注册表
# ============================================================


@dataclass(frozen=True)
class FieldSpec:
    """一个可合并字段的声明（新增字段只加本对象）。"""

    path: tuple[str, ...]
    strategy: Literal["state", "override", "extend", "policy", "replace",
                      "section"]
    mode_key: tuple[str, ...] | None = None
    default: Any = None
    #: extend 列表的 identity 规则：path（绝对路径）/ hook（文件+类）/ name
    identity: Literal["path", "hook", "name", "value"] = "value"
    agent_private: bool = False

    def label(self) -> str:
        return ".".join(self.path)


AGENT_FIELD_SPECS: tuple[FieldSpec, ...] = (
    # ---- 身份状态（仅 supplement；缺省默认）----
    FieldSpec(("agent", "name"), "state", default=""),
    FieldSpec(("agent", "description"), "state", default=""),
    FieldSpec(("agent", "mode"), "state", default="all"),
    FieldSpec(("agent", "execution_mode"), "state", default="auto"),
    FieldSpec(("agent", "persistent"), "state", default=True),
    # ---- 运行期覆盖（supplement 非 None 胜出）----
    FieldSpec(("agent", "max_turns"), "override"),
    *(FieldSpec(("agent", key), "override") for key in SAMPLING_KEYS),
    # ---- 集合字段（extend / replace + *_mode）----
    FieldSpec(("tools", "paths"), "extend", ("tools", "paths_mode"),
              default=(), identity="path"),
    FieldSpec(("skills", "directories"), "extend",
              ("skills", "directories_mode"), default=(), identity="path"),
    FieldSpec(("hooks", "paths"), "extend", ("hooks", "paths_mode"),
              default=(), identity="hook"),
    FieldSpec(("mcp", "servers"), "extend", ("mcp", "servers_mode"),
              default=(), identity="name"),
    # ---- 工具策略（DEC-000096 六字段合并）----
    FieldSpec(("tools", "policy"), "policy"),
    # ---- 提示词整表替换（D25：提供即整表，缺失走内置/全局）----
    FieldSpec(("prompts",), "replace", default=None),
    # ---- 系统模型调用 section 级覆盖（P1：section 是独立单位）----
    FieldSpec(("model_calls",), "section", default=None),
)

#: 供外部按叶子路径查询注册表
FIELD_BY_PATH: dict[tuple[str, ...], FieldSpec] = {
    spec.path: spec for spec in AGENT_FIELD_SPECS
}


# ============================================================
# dict 路径工具
# ============================================================

_MISSING = object()


def get_path(doc: Any, path: tuple[str, ...], default: Any = _MISSING) -> Any:
    """读取嵌套键（缺失返回 default；非 dict 视作缺失）。"""
    cur = doc
    for key in path:
        if not isinstance(cur, dict) or key not in cur:
            return default
        cur = cur[key]
    return cur


def set_path(doc: dict, path: tuple[str, ...], value: Any) -> None:
    """写入嵌套键（自动建中间表）。"""
    cur = doc
    for key in path[:-1]:
        nxt = cur.get(key)
        if not isinstance(nxt, dict):
            nxt = {}
            cur[key] = nxt
        cur = nxt
    cur[path[-1]] = value


# ============================================================
# 路径/identity 归一
# ============================================================


def path_identity(value: Any) -> str:
    """路径 identity：绝对化后 expanduser + 分隔符归一 + normpath + normcase。"""
    text = str(value).strip()
    if not text:
        return ""
    text = os.path.expanduser(text)
    text = text.replace("\\", os.sep).replace("/", os.sep)
    return os.path.normcase(os.path.normpath(text))


def _dedupe(values: list[Any], identity: str) -> list[Any]:
    """按 identity 去重保序（保留首次出现的原值）。"""
    seen: set[Any] = set()
    out: list[Any] = []
    for value in values:
        key = _identity_of(value, identity)
        if key in seen:
            continue
        seen.add(key)
        out.append(value)
    return out


def _identity_of(value: Any, identity: str) -> Any:
    if identity == "path":
        return path_identity(value)
    if identity == "hook":
        return _hook_identity(str(value))
    if identity == "name":
        if isinstance(value, dict):
            return str(value.get("name") or "")
        return str(value)
    return value


def _resolve_path(value: Any, base: Path) -> str:
    p = Path(str(value)).expanduser()
    if not p.is_absolute():
        p = base / p
    return str(p.resolve())


_HOOK_CLASS_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")


def _normalize_hook(value: Any, base: Path) -> str:
    text = str(value).strip()
    if not text:
        return text
    file_part, sep, cls = text.rpartition(":")
    if sep and _HOOK_CLASS_RE.fullmatch(cls):
        return f"{_resolve_path(file_part, base)}:{cls}"
    return _resolve_path(text, base)


def _hook_identity(value: str) -> tuple[str, str]:
    text = str(value).strip()
    file_part, sep, cls = text.rpartition(":")
    if sep and _HOOK_CLASS_RE.fullmatch(cls):
        return (_resolve_path(file_part, Path.cwd()), cls)
    return (_resolve_path(text, Path.cwd()), "")


def normalize_agent_paths(data: dict | None,
                          base_dir: str | Path) -> dict:
    """深拷贝并**先绝对化**注册表内的路径字段（相对 base_dir）。"""
    out = copy.deepcopy(dict(data or {}))
    base = Path(base_dir)
    for spec in AGENT_FIELD_SPECS:
        if spec.strategy != "extend" or spec.identity not in ("path", "hook"):
            continue
        raw = get_path(out, spec.path)
        if raw is None or raw is _MISSING:
            continue
        if not isinstance(raw, (list, tuple)):
            raise AgentConfigError(
                f"[{'.'.join(spec.path)}] 必须是数组，实际 {type(raw).__name__}")
        if spec.identity == "hook":
            values = [_normalize_hook(item, base) for item in raw]
        else:
            values = [_resolve_path(item, base) for item in raw]
        set_path(out, spec.path, _dedupe(values, spec.identity))
    return out


# ============================================================
# 合并状态机
# ============================================================


def _mode_from(doc: dict, spec: FieldSpec) -> str:
    raw = get_path(doc, spec.mode_key) if spec.mode_key else None
    if raw is None or raw is _MISSING:
        return "extend"
    mode = str(raw).strip().lower()
    if mode not in MERGE_MODES:
        raise AgentConfigError(
            f"[{'.'.join(spec.mode_key or spec.path)}] 非法: {raw!r}"
            f"（可选: {' / '.join(MERGE_MODES)}）")
    return mode


def _merge_mcp_servers(base: list, agent: list) -> list:
    """`[[mcp.servers]]` 按 name 合并（agent 同名覆盖 base 位置）。"""
    out = list(base)
    index = {str(s.get("name") or ""): i
             for i, s in enumerate(out) if isinstance(s, dict)}
    for server in agent:
        name = str(server.get("name") or "") if isinstance(server, dict) else ""
        if name and name in index:
            out[index[name]] = server
        else:
            if name:
                index[name] = len(out)
            out.append(server)
    return out


def _merge_policy(base_cfg: dict | None, agent_cfg: dict | None):
    from deeparche.product.tools.policy import PolicySpec, merge_policies

    base_policy = (PolicySpec.from_tools_config(
        (base_cfg or {}).get("tools") or {}) if base_cfg else None)
    agent_tools = (agent_cfg or {}).get("tools") or {}
    agent_table = agent_tools.get("policy") if isinstance(agent_tools, dict) else None
    agent_policy = (PolicySpec.from_policy_table(agent_table)
                    if isinstance(agent_table, dict) else None)
    return merge_policies(base_policy, agent_policy,
                          agent_source="agent [tools.policy]")


def resolve_agent_model_calls(global_model_calls: dict | None,
                              agent_model_calls: dict | None) -> dict | None:
    """`[model_calls]` 生效值解析（section 级精准覆盖）。

    语义（P1 / D25 修正）：
    - agent 未提供 `[model_calls]`（None）或提供**空表** → 继承全局；
    - 对 agent 中出现的每个 `[model_calls.<name>]`，**该 section 整体替换**
      全局同名 section；
    - 未出现的 section 继承全局；
    - section 内未写字段 → 该 Spec 默认/会话继承，**不**继承全局 section
      （不做 section 内 key merge）。

    两侧都缺失 ⇒ None（调用方仍可回退磁盘全局）；否则返回新 dict。
    agent 表走 schema 校验（未知键/类型 fail-visible）。
    """
    from deeparche.orch.subagent_config import merge_model_call_sections

    base = (None if global_model_calls is None
            else _as_table(global_model_calls, "[model_calls]"))
    if agent_model_calls is not None:
        validate_model_calls_table(_as_table(agent_model_calls, "[model_calls]"))
    return merge_model_call_sections(base, agent_model_calls)


def merge_agent_config(base: dict | None, supplement: dict | None, *,
                       work_dir: str | Path,
                       preset_dir: str | Path) -> dict:
    """按注册表合并全局配置（base）与智能体补充（supplement）。

    返回新 dict：base 的完整副本 + 注册表字段的生效值。路径字段已绝对化；
    `[prompts]` 缺省为 None（未提供）、提供则整表覆盖；`[model_calls]`
    按 section 精准覆盖（未出现的 section 继承全局）。
    """
    base_norm = normalize_agent_paths(base or {}, work_dir)
    agent_norm = normalize_agent_paths(supplement or {}, preset_dir)
    out = copy.deepcopy(base_norm)

    for spec in AGENT_FIELD_SPECS:
        base_val = get_path(base_norm, spec.path)
        agent_val = get_path(agent_norm, spec.path)

        if spec.strategy == "state":
            value = agent_val if agent_val is not _MISSING else spec.default
        elif spec.strategy == "override":
            if agent_val is not _MISSING and agent_val is not None:
                value = agent_val
            elif base_val is not _MISSING and base_val is not None:
                value = base_val
            else:
                value = spec.default
        elif spec.strategy == "extend":
            if agent_val is _MISSING or agent_val is None:
                value = list(base_val if base_val is not _MISSING and base_val
                             is not None else spec.default or ())
                mode = _mode_from(base_norm, spec)
            else:
                if not isinstance(agent_val, (list, tuple)):
                    raise AgentConfigError(
                        f"[{'.'.join(spec.path)}] 必须是数组，"
                        f"实际 {type(agent_val).__name__}")
                mode = _mode_from(agent_norm, spec)
                base_list = list(base_val or ()) if base_val is not _MISSING \
                    else []
                if spec.identity == "name" and spec.path == ("mcp", "servers"):
                    value = (_merge_mcp_servers(base_list, list(agent_val))
                             if mode == "extend" else list(agent_val))
                else:
                    value = (_dedupe([*base_list, *agent_val], spec.identity)
                             if mode == "extend" else list(agent_val))
            if spec.mode_key:
                set_path(out, spec.mode_key, mode)
        elif spec.strategy == "policy":
            value = _merge_policy(base_norm, agent_norm)
        elif spec.strategy == "section":
            base_table = (None if base_val is _MISSING else base_val)
            agent_table = (None if agent_val is _MISSING else agent_val)
            value = resolve_agent_model_calls(base_table, agent_table)
        else:  # replace
            if agent_val is not _MISSING:
                value = copy.deepcopy(agent_val)
            elif base_val is not _MISSING:
                value = copy.deepcopy(base_val)
            else:
                value = spec.default
        set_path(out, spec.path, value)

    return out


# ============================================================
# scoped schema（fail-visible；不维护已删除键清单）
# ============================================================


def _as_table(value: Any, where: str) -> dict:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise AgentConfigError(f"{where} 必须是表，实际 {type(value).__name__}")
    return value


def _unknown(where: str, keys: set[str], allowed: tuple[str, ...] | set[str]) -> None:
    if keys:
        raise AgentConfigError(
            f"{where} 未知键: {sorted(keys)}（允许: {sorted(allowed)}）")


def _require_str(value: Any, where: str) -> str:
    if not isinstance(value, str):
        raise AgentConfigError(f"{where} 必须是字符串，实际 {type(value).__name__}")
    return value


def _require_bool(value: Any, where: str) -> bool:
    if not isinstance(value, bool):
        raise AgentConfigError(f"{where} 必须是布尔值，实际 {type(value).__name__}")
    return value


def _require_int(value: Any, where: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise AgentConfigError(f"{where} 必须是整数，实际 {type(value).__name__}")
    return value


def _require_number(value: Any, where: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise AgentConfigError(f"{where} 必须是数字，实际 {type(value).__name__}")
    return float(value)


def _require_list(value: Any, where: str) -> list:
    if not isinstance(value, (list, tuple)):
        raise AgentConfigError(f"{where} 必须是数组，实际 {type(value).__name__}")
    return list(value)


def _require_mode(value: Any, where: str,
                  allowed: tuple[str, ...] = MERGE_MODES) -> str:
    mode = str(value).strip().lower()
    if mode not in allowed:
        raise AgentConfigError(
            f"{where} 非法: {value!r}（可选: {' / '.join(allowed)}）")
    return mode


def validate_prompts_table(prompts: Any, *, where: str = "[prompts]") -> dict:
    """`[prompts]` 节校验（未知键 fail-visible；容器键类型校验）。"""
    table = _as_table(prompts, where)
    _unknown(where, set(table) - set(PROMPT_KEYS), set(PROMPT_KEYS))
    for key in ("system", "loop_messages", "reminder_templates",
                "inject_messages"):
        if key in table and table[key] is not None:
            _as_table(table[key], f"{where}.{key}")
    return table


def _validate_uncertain_band(value: Any, where: str) -> None:
    """`uncertain_band`：[low, high] 两数值，0 <= low < high <= 1。"""
    band = _require_list(value, where)
    if len(band) != 2:
        raise AgentConfigError(f"{where} 必须是 [low, high] 两元素，实际 {value!r}")
    low = _require_number(band[0], f"{where}[0]")
    high = _require_number(band[1], f"{where}[1]")
    if not (0.0 <= low < high <= 1.0):
        raise AgentConfigError(
            f"{where} 需满足 0 <= low < high <= 1，实际 [{low}, {high}]")


def validate_model_calls_table(model_calls: Any) -> dict:
    """`[model_calls]` 表校验：节名动态，节内键受 handler 契约约束。

    键集 = 通用 12 键 + reviewer 判别型 `backend` / `uncertain_band` /
    `instructions`（handler 实际读取并集）；未知键 fail-visible。
    """
    table = _as_table(model_calls, "[model_calls]")
    for name, raw in table.items():
        if not isinstance(name, str) or not name.strip():
            raise AgentConfigError(
                f"[model_calls] 节名必须是非空字符串，实际 {name!r}")
        section = _as_table(raw, f"[model_calls.{name}]")
        where = f"[model_calls.{name}]"
        _unknown(where, set(section) - set(MODEL_CALL_KEYS), set(MODEL_CALL_KEYS))
        for key in ("enabled", "thinking"):
            if key in section:
                _require_bool(section[key], f"{where}.{key}")
        for key in ("provider", "model", "api_key",
                    "prompt_system", "prompt_user",
                    "prompt_system_file", "prompt_user_file",
                    "thinking_effort", "instructions"):
            if key in section:
                _require_str(section[key], f"{where}.{key}")
        if "fallback" in section:
            for i, item in enumerate(_require_list(
                    section["fallback"], f"{where}.fallback")):
                _require_str(item, f"{where}.fallback[{i}]")
        if "backend" in section:
            _require_str(section["backend"], f"{where}.backend")
            _require_mode(section["backend"], f"{where}.backend",
                          MODEL_CALL_BACKENDS)
        if "uncertain_band" in section:
            _validate_uncertain_band(section["uncertain_band"],
                                     f"{where}.uncertain_band")
        for key in ("no_response_timeout_s",):
            if key in section:
                _require_number(section[key], f"{where}.{key}")
        for key in ("max_tokens", "max_retries"):
            if key in section:
                _require_int(section[key], f"{where}.{key}")
    return table


def validate_agent_sections(data: Any, *, where: str = "agent.toml") -> dict:
    """校验 agent.toml 的 owned sections（未知键统一 fail-visible）。"""
    doc = _as_table(data, where)
    _unknown(where, set(doc) - set(AGENT_TOP_SECTIONS),
             set(AGENT_TOP_SECTIONS))

    agent = _as_table(doc.get("agent"), f"{where}[agent]")
    _unknown(f"{where}[agent]", set(agent) - set(AGENT_KEYS), set(AGENT_KEYS))
    for key in ("name", "description"):
        if key in agent:
            _require_str(agent[key], f"{where}[agent].{key}")
    if "mode" in agent:
        _require_str(agent["mode"], f"{where}[agent].mode")
        _require_mode(agent["mode"], f"{where}[agent].mode", AGENT_MODES)
    if "execution_mode" in agent:
        _require_str(agent["execution_mode"], f"{where}[agent].execution_mode")
    if "persistent" in agent:
        _require_bool(agent["persistent"], f"{where}[agent].persistent")
    if "max_turns" in agent:
        _require_int(agent["max_turns"], f"{where}[agent].max_turns")
    for key in ("temperature", "top_p", "frequency_penalty",
                "presence_penalty"):
        if key in agent:
            _require_number(agent[key], f"{where}[agent].{key}")
    if "stop" in agent:
        for i, item in enumerate(_require_list(agent["stop"],
                                               f"{where}[agent].stop")):
            _require_str(item, f"{where}[agent].stop[{i}]")
    for key in ("extra_body", "extra_kwargs"):
        if key in agent:
            _as_table(agent[key], f"{where}[agent].{key}")

    tools = _as_table(doc.get("tools"), f"{where}[tools]")
    for key, value in tools.items():
        if key in ("paths", "paths_mode"):
            continue
        if key == "policy":
            if value is not None and not isinstance(value, dict):
                raise AgentConfigError(
                    f"{where}[tools.policy] 必须是表，"
                    f"实际 {type(value).__name__}")
            continue
        if isinstance(value, dict):
            continue  # 动态 [tools.<tool>]：交给 handler
        raise AgentConfigError(
            f"{where}[tools] 未知键: {key!r}（允许: paths / paths_mode / policy"
            f" / 动态 [tools.<tool>] 子表）")
    if "paths" in tools:
        for i, item in enumerate(_require_list(tools["paths"],
                                               f"{where}[tools].paths")):
            _require_str(item, f"{where}[tools].paths[{i}]")
    if "paths_mode" in tools:
        _require_str(tools["paths_mode"], f"{where}[tools].paths_mode")
        _require_mode(tools["paths_mode"], f"{where}[tools].paths_mode")
    if isinstance(tools.get("policy"), dict):
        from deeparche.product.tools.policy import PolicySpec
        try:
            PolicySpec.from_policy_table(tools["policy"])
        except ValueError as exc:
            raise AgentConfigError(f"{where}{exc}") from exc

    skills = _as_table(doc.get("skills"), f"{where}[skills]")
    _unknown(f"{where}[skills]", set(skills) - {"directories", "directories_mode"},
             {"directories", "directories_mode"})
    if "directories" in skills:
        for i, item in enumerate(_require_list(
                skills["directories"], f"{where}[skills].directories")):
            _require_str(item, f"{where}[skills].directories[{i}]")
    if "directories_mode" in skills:
        _require_str(skills["directories_mode"],
                     f"{where}[skills].directories_mode")
        _require_mode(skills["directories_mode"],
                      f"{where}[skills].directories_mode")

    hooks = _as_table(doc.get("hooks"), f"{where}[hooks]")
    _unknown(f"{where}[hooks]", set(hooks) - {"paths", "paths_mode"},
             {"paths", "paths_mode"})
    if "paths" in hooks:
        for i, item in enumerate(_require_list(hooks["paths"],
                                               f"{where}[hooks].paths")):
            _require_str(item, f"{where}[hooks].paths[{i}]")
    if "paths_mode" in hooks:
        _require_str(hooks["paths_mode"], f"{where}[hooks].paths_mode")
        _require_mode(hooks["paths_mode"], f"{where}[hooks].paths_mode")

    mcp = _as_table(doc.get("mcp"), f"{where}[mcp]")
    _unknown(f"{where}[mcp]", set(mcp) - {"servers", "servers_mode"},
             {"servers", "servers_mode"})
    if "servers" in mcp:
        for i, server in enumerate(_require_list(mcp["servers"],
                                                 f"{where}[mcp].servers")):
            _as_table(server, f"{where}[mcp].servers[{i}]")
    if "servers_mode" in mcp:
        _require_str(mcp["servers_mode"], f"{where}[mcp].servers_mode")
        _require_mode(mcp["servers_mode"], f"{where}[mcp].servers_mode")

    if "prompts" in doc:
        validate_prompts_table(doc["prompts"], where=f"{where}[prompts]")
    if "model_calls" in doc:
        validate_model_calls_table(doc["model_calls"])

    return doc


def validate_agents_section(data: Any) -> dict:
    """校验全局 `[agents]`：只接受 directories / directories_mode。"""
    section = _as_table(data, "[agents]")
    _unknown("[agents]", set(section) - {"directories", "directories_mode"},
             {"directories", "directories_mode"})
    if "directories" in section:
        for i, item in enumerate(_require_list(section["directories"],
                                               "[agents].directories")):
            _require_str(item, f"[agents].directories[{i}]")
    if "directories_mode" in section:
        _require_str(section["directories_mode"],
                     "[agents].directories_mode")
        _require_mode(section["directories_mode"],
                      "[agents].directories_mode")
    return section
