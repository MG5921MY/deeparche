"""工具面策略（0.50.0——`[tools.policy]` 六字段的唯一实现）。

职责边界（PLAN-000350 R1/R2/R3 + DEC-000096）：
- 解析 global / agent / subagent 同一 `[tools.policy]` 六字段；
- global + agent 先合并为**单一 effective PolicySpec**（only 交集 /
  exclude 并集 / exclude 胜出），再交两个处理器；
- 资源/包级：注册/物化时整包跳过（命令随包）；
- 工具级：只做模型视图过滤（only=[] 空集；exclude 胜出）；
- 未知工具 warning；语法非法 fail-visible。

core / builtin / orch 不解释本模块；只有产品层消费。
"""
from __future__ import annotations

import re
import warnings
from dataclasses import dataclass
from typing import Any, Iterable, Mapping

from deeparche.product.tools.namespace import PackageRef

RESOURCE_KINDS: tuple[str, ...] = (
    "builtin", "product", "user", "agent", "channel")

POLICY_FIELDS: tuple[str, ...] = (
    "only_resources", "exclude_resources",
    "only_packages", "exclude_packages",
    "only_tools", "exclude_tools",
)

#: 根 `[tools]` 顶层当前键（owned scalar/table）；动态 `[tools.<tool>]` 子表
#: 由各自 handler 解释。旧键不在允许集合内，自然按未知键失败（不维护旧键清单）。
TOOLS_SECTION_KEYS: tuple[str, ...] = (
    "default_async",
    "result_truncate_limit",
    "output_dump_dir",
    "change_log_max",
    "config_scope",
    "product_packs",
    "hot_reload_trigger",
    "hot_reload_sources_mode",
    "hot_reload_sources",
    "hot_reload_interval",
    "paths",
    "paths_mode",
    "policy",
)

_TOOL_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")

#: 已移除的包引用（0 兼容——不做 alias；配置期 fail-visible）。当前只登记
#: P4 从 builtin 迁出的 hot_reload（新包 `product:hot_reload`）。
_RETIRED_PACKAGE_REFS: dict[str, str] = {
    "builtin:hot_reload": "product:hot_reload",
}


def validate_tools_section(tools_config: Mapping[str, Any] | None,
                           *, where: str = "[tools]") -> Mapping[str, Any]:
    """校验根 `[tools]` 的 owned 顶层键（unknown-key scoped schema）。

    允许集合 = 当前顶层标量/表键 + 任意 `[tools.<tool>]` 子表（dict，交给
    handler）。旧键不是表、也不在允许集合内 ⇒ 按未知键 fail-visible；不维护
    “已删除键”清单。dynamic 根节（`[models.*]` / `[providers.*]` /
    `[workspace.*]` / `[cost.*]`）不经过本校验。
    """
    cfg = {} if tools_config is None else tools_config
    if not isinstance(cfg, Mapping):
        raise ValueError(f"{where} 必须是表")
    unknown: list[str] = []
    for key, value in cfg.items():
        if key in TOOLS_SECTION_KEYS:
            continue
        if isinstance(value, Mapping):
            continue  # 动态 [tools.<tool>]：交给 handler
        unknown.append(str(key))
    if unknown:
        raise ValueError(
            f"{where} 未知键: {sorted(unknown)}（允许: "
            f"{sorted(TOOLS_SECTION_KEYS)} / 动态 [tools.<tool>] 子表）")
    return cfg


@dataclass(frozen=True)
class PolicySpec:
    """工具面策略（global / agent / subagent 同一 schema）。

    六字段按粒度独立：
        only_resources / exclude_resources -> resource kind（builtin/product/...）
        only_packages  / exclude_packages  -> PackageRef 精确匹配
        only_tools     / exclude_tools     -> 最终工具名（模型视图）

    only 缺省（None）= 全部；only=[] = 空集；
    exclude 缺省/[] = 不拒绝；exclude 永远胜出。
    """

    only_resources: tuple[str, ...] | None = None
    exclude_resources: tuple[str, ...] = ()
    only_packages: tuple[PackageRef, ...] | None = None
    exclude_packages: tuple[PackageRef, ...] = ()
    only_tools: tuple[str, ...] | None = None
    exclude_tools: tuple[str, ...] = ()

    @classmethod
    def from_tools_config(cls, tools_config: Mapping[str, Any] | None,
                          ) -> "PolicySpec":
        """解析根 `[tools]` 中的 `[tools.policy]`（owned 顶层未知键 fail-visible）。"""
        cfg = validate_tools_section(tools_config)
        raw = cfg.get("policy")
        if raw is None:
            return cls()
        return cls.from_policy_table(raw)

    @classmethod
    def from_policy_table(cls, raw: Mapping[str, Any] | None,
                          ) -> "PolicySpec":
        """解析一张六字段策略表（global / agent / subagent 同构）。"""
        if raw is None:
            return cls()
        if not isinstance(raw, Mapping):
            raise ValueError("[tools.policy] 必须是表")
        unknown = sorted(set(raw) - set(POLICY_FIELDS))
        if unknown:
            raise ValueError(f"[tools.policy] 未知键: {unknown}")
        return cls(
            only_resources=_parse_resources(raw.get("only_resources"),
                                            "only_resources"),
            exclude_resources=_parse_resources(
                raw.get("exclude_resources"), "exclude_resources") or (),
            only_packages=_parse_packages(raw.get("only_packages"),
                                          "only_packages"),
            exclude_packages=_parse_packages(
                raw.get("exclude_packages"), "exclude_packages") or (),
            only_tools=_parse_tools(raw.get("only_tools"), "only_tools"),
            exclude_tools=_parse_tools(
                raw.get("exclude_tools"), "exclude_tools") or (),
        )

    def admit_package(self, ref: PackageRef | str) -> bool:
        """资源/包注册前硬准入；exclude 永远胜出。"""
        return not self.denial_reason(ref)

    def denial_reason(self, ref: PackageRef | str) -> str:
        package = PackageRef.parse(ref)
        if package.kind in self.exclude_resources:
            return f"[tools.policy] exclude_resources 命中 {package.kind}"
        if (self.only_resources is not None
                and package.kind not in self.only_resources):
            return f"[tools.policy] only_resources 不含 {package.kind}"
        if package in self.exclude_packages:
            return f"[tools.policy] exclude_packages 命中 {package}"
        if (self.only_packages is not None
                and package not in self.only_packages):
            return f"[tools.policy] only_packages 不含 {package}"
        return ""

    def allowed_tool_names(self, names: Iterable[str]) -> set[str]:
        """工具级视图过滤（only 缺省=全部；only=[]=空集；exclude 胜出）。"""
        allowed = set(names)
        if self.only_tools is not None:
            allowed &= set(self.only_tools)
        allowed -= set(self.exclude_tools)
        return allowed


def merge_policies(global_policy: "PolicySpec | None",
                   agent_policy: "PolicySpec | None",
                   *, agent_source: str = "agent") -> PolicySpec:
    """global + agent 先合并为单一 effective policy（DEC-000096）。

    only：交集（缺省=全部；[]=空集）；agent 多出的项被丢弃并 warning。
    exclude：并集（去重）；exclude 胜出由各处理器统一执行。
    只有一边提供 -> 该边；两边都缺省 -> 全部允许。
    """
    if global_policy is None:
        return agent_policy or PolicySpec()
    if agent_policy is None:
        return global_policy
    return PolicySpec(
        only_resources=_intersect_only(
            global_policy.only_resources, agent_policy.only_resources,
            field="only_resources", agent_source=agent_source),
        exclude_resources=_union(
            global_policy.exclude_resources,
            agent_policy.exclude_resources),
        only_packages=_intersect_only(
            global_policy.only_packages, agent_policy.only_packages,
            field="only_packages", agent_source=agent_source),
        exclude_packages=_union(
            global_policy.exclude_packages,
            agent_policy.exclude_packages),
        only_tools=_intersect_only(
            global_policy.only_tools, agent_policy.only_tools,
            field="only_tools", agent_source=agent_source),
        exclude_tools=_union(
            global_policy.exclude_tools, agent_policy.exclude_tools),
    )


def effective_policy(tools_config: Mapping[str, Any] | None,
                     agent_policy: Any, *, agent_source: str = "agent",
                     ) -> PolicySpec:
    """global `[tools.policy]` + agent policy -> 单一 effective PolicySpec。"""
    return merge_policies(
        PolicySpec.from_tools_config(tools_config),
        coerce_policy(agent_policy, source=f"{agent_source}.tool_policy"),
        agent_source=agent_source,
    )


def coerce_policy(value: Any, *, source: str) -> "PolicySpec | None":
    """把 orch 携带的六字段表 / 已解析 PolicySpec 统一为 PolicySpec。"""
    if value is None:
        return None
    if isinstance(value, PolicySpec):
        return value
    if isinstance(value, Mapping):
        try:
            return PolicySpec.from_policy_table(value)
        except ValueError as exc:
            raise ValueError(f"{source}: {exc}") from exc
    raise ValueError(f"{source} 必须是 [tools.policy] 六字段表或 PolicySpec")


def resolve_tool_view(policy: "PolicySpec | None",
                      names: Iterable[str]) -> set[str]:
    """六字段工具级视图集合（only/exclude；唯一计算实现）。"""
    allowed = set(names)
    if policy is None:
        return allowed
    return policy.allowed_tool_names(allowed)


def warn_unknown_tools(policy: Any, registry: Any, *,
                       source: str = "[tools.policy]") -> None:
    """对 only/exclude 引用未注册工具发出统一可见告警。"""
    only, exclude = _policy_tool_fields(policy)
    _warn_unknown_tools(only, exclude, registry, source=source)


def apply_tool_policy(registry: Any, policy: "PolicySpec | None", *,
                      hard_exclude: Iterable[str] = (),
                      source: str = "[tools.policy]",
                      warn_missing: bool = True) -> Any:
    """工具级视图过滤（唯一实现：主代理 / 子代理 / 恢复共用）。

    only 缺省=全部；only=[]=空集；exclude 胜出。
    0.50.0 Phase 4：invocation 收窄由子代理视图层显式叠加，本函数不再有
    `granted`（动态授权已删除——0 兼容）。
    """
    only, exclude = _policy_tool_fields(policy)
    if warn_missing:
        _warn_unknown_tools(only, exclude, registry, source=source)
    allow: set[str] | None = only if only is None else set(only)
    deny = set(exclude) or None
    return registry.clone(
        allow=allow,
        deny=deny,
        exclude=set(hard_exclude) or None,
    )


def policy_tool_fields(policy: Any) -> tuple[tuple[str, ...] | None,
                                             tuple[str, ...]]:
    """读取 only_tools/exclude_tools（PolicySpec 或六字段原始表）。"""
    return _policy_tool_fields(policy)


def _policy_tool_fields(policy: Any) -> tuple[tuple[str, ...] | None,
                                              tuple[str, ...]]:
    if policy is None:
        return None, ()
    if isinstance(policy, Mapping):
        only = policy.get("only_tools")
        exclude = policy.get("exclude_tools") or ()
    else:
        only = getattr(policy, "only_tools", None)
        exclude = getattr(policy, "exclude_tools", ()) or ()
    only_t = tuple(str(x) for x in only) if only is not None else None
    exclude_t = tuple(str(x) for x in exclude)
    return only_t, exclude_t


def _warn_unknown_tools(only: tuple[str, ...] | None,
                        exclude: tuple[str, ...],
                        registry: Any, *, source: str) -> None:
    names = set(getattr(registry, "names", ()) or ())
    missing = sorted((set(only or ()) | set(exclude)) - names)
    if not missing:
        return
    warnings.warn(
        f"[工具] {source} 的 [tools.policy] 引用未注册工具: "
        f"{', '.join(missing)}——已从工具视图剔除",
        RuntimeWarning, stacklevel=3)


def _intersect_only(global_only: tuple[str, ...] | None,
                    agent_only: tuple[str, ...] | None,
                    *, field: str, agent_source: str,
                    ) -> tuple[str, ...] | None:
    if global_only is None:
        return agent_only
    if agent_only is None:
        return global_only
    global_set = set(global_only)
    dropped = [item for item in agent_only if item not in global_set]
    if dropped:
        warnings.warn(
            f"[工具] {agent_source} 的 [tools.policy] {field} 项 "
            f"{', '.join(str(x) for x in dropped)} 不在全局声明内——"
            "已丢弃（agent 只能收窄）",
            RuntimeWarning, stacklevel=3)
    return tuple(item for item in global_only if item in set(agent_only))


def _union(left: Iterable[Any], right: Iterable[Any]) -> tuple[Any, ...]:
    return tuple(dict.fromkeys((*left, *right)))


def _parse_resources(raw: Any, key: str) -> tuple[str, ...] | None:
    items = _parse_string_list(raw, f"[tools.policy].{key}")
    if items is None:
        return None
    out: list[str] = []
    for item in items:
        if item not in RESOURCE_KINDS:
            raise ValueError(
                f"[tools.policy].{key} 含未知 resource {item!r}"
                f"（合法: {'/'.join(RESOURCE_KINDS)}）")
        if item not in out:
            out.append(item)
    return tuple(out)


def _parse_packages(raw: Any, key: str) -> tuple[PackageRef, ...] | None:
    items = _parse_string_list(raw, f"[tools.policy].{key}")
    if items is None:
        return None
    out: list[PackageRef] = []
    for item in items:
        ref = PackageRef.parse(item)
        replacement = _RETIRED_PACKAGE_REFS.get(str(ref))
        if replacement is not None:
            raise ValueError(
                f"[tools.policy].{key} 引用已移除包 {ref}——当前包为 "
                f"{replacement}（0 兼容，不做 alias）")
        if ref not in out:
            out.append(ref)
    return tuple(out)


def _parse_tools(raw: Any, key: str) -> tuple[str, ...] | None:
    items = _parse_string_list(raw, f"[tools.policy].{key}")
    if items is None:
        return None
    out: list[str] = []
    for item in items:
        if not _TOOL_NAME_RE.fullmatch(item):
            raise ValueError(
                f"[tools.policy].{key} 含非法工具名 {item!r}"
                "（最终 public name，不含空白/:/路径）")
        if item not in out:
            out.append(item)
    return tuple(out)


def _parse_string_list(raw: Any, where: str) -> list[str] | None:
    if raw is None:
        return None
    if not isinstance(raw, list) or not all(
            isinstance(x, str) and x.strip() for x in raw):
        raise ValueError(f"{where} 必须是字符串列表")
    return [x.strip() for x in raw]
