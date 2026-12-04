"""工具命名空间与注册计划（0.44.0 D）。

内核 ToolRegistry 只负责 public_name 的合法性与唯一性；本模块在 product 侧
负责 namespace/local 校验、public_name 拼接、包级原子注册、优先级冲突、
scoped 配置视图与 RuntimeNotice。
"""
from __future__ import annotations

from dataclasses import dataclass, field
import re
from typing import Any, Callable, Iterable

PUBLIC_NAME_MAX = 64
_SEGMENT_RE = re.compile(r"^[A-Za-z0-9]+(?:[_-][A-Za-z0-9]+)*$")
_COMMAND_RE = re.compile(r"^/[A-Za-z0-9][A-Za-z0-9_-]*$")
_PACKAGE_KIND_RE = re.compile(r"^[a-z][a-z0-9_-]*$")
_PACKAGE_PART_RE = re.compile(r"^[A-Za-z0-9]+(?:[_-][A-Za-z0-9]+)*$")

PRIORITY_INTERNAL = 0
PRIORITY_USER = 10


@dataclass(frozen=True, order=True)
class PackageRef:
    """稳定资源引用：`kind:locator[/package]`。

    PackageRef 是用户配置身份，不是文件路径，也不是最终 tool 名。
    `source` 仍是内部诊断/来源标签；两者不能互相替代。
    """

    kind: str
    parts: tuple[str, ...]

    @property
    def locator(self) -> str:
        return self.parts[0]

    @property
    def package(self) -> str | None:
        return self.parts[1] if len(self.parts) == 2 else None

    def __str__(self) -> str:
        return f"{self.kind}:{'/'.join(self.parts)}"

    @classmethod
    def parse(cls, value: str | "PackageRef") -> "PackageRef":
        if isinstance(value, cls):
            return value
        if not isinstance(value, str):
            raise ValueError(f"PackageRef 必须是字符串: {value!r}")
        text = value.strip()
        if not text:
            raise ValueError("PackageRef 不能为空")
        if text.count(":") != 1:
            raise ValueError(
                f"PackageRef 语法非法（应为 kind:locator[/package]）: {value!r}")
        kind, payload = text.split(":", 1)
        if not _PACKAGE_KIND_RE.fullmatch(kind):
            raise ValueError(
                f"PackageRef kind 非法（必须小写字母开头）: {value!r}")
        parts = payload.split("/")
        expected = {"builtin": 1, "product": 1, "user": 1,
                    "agent": 2, "channel": 2}.get(kind)
        if len(parts) not in (1, 2) or (
                expected is not None and len(parts) != expected):
            raise ValueError(
                f"PackageRef 语法非法（kind/段数不匹配）: {value!r}")
        for part in parts:
            if not _PACKAGE_PART_RE.fullmatch(part):
                raise ValueError(
                    f"PackageRef component 非法（不得为空/含 glob 或空白）: {value!r}")
        return cls(kind=kind, parts=tuple(parts))


def parse_package_ref(value: str | PackageRef) -> PackageRef:
    """单一 parser 入口（alias；不做 glob/前缀/模糊匹配）。"""
    return PackageRef.parse(value)


def serialize_package_ref(value: str | PackageRef) -> str:
    """单一 serializer 入口（canonical text）。"""
    return str(PackageRef.parse(value))


def package_ref_from_source(source: str, namespace: str) -> PackageRef | None:
    """内部 source → PackageRef（只用于内部派生，不把 source 当配置契约）。

    未知 source 返回 None；调用方只在需要策略匹配时使用结果。
    """
    text = str(source or "")
    if text.startswith("builtin/"):
        return PackageRef.parse(f"builtin:{text.split('/', 1)[1]}")
    if text.startswith("product_packs/"):
        return PackageRef.parse(f"product:{text.split('/', 1)[1]}")
    if text.startswith("user_tools/"):
        return PackageRef.parse(f"user:{text.split('/', 1)[1]}")
    if text.startswith("agent_tools/"):
        tail = text.split("/", 1)[1]
        pieces = [p for p in tail.split("/") if p]
        if len(pieces) >= 2:
            return PackageRef.parse(f"agent:{pieces[0]}/{pieces[-1]}")
        # A4：单段 agent source 无法确定 agent 身份——不得猜 agent:unknown；
        # 按非法来源处理，由 loader 跳过该包并给 notice。
        raise ValueError(
            f"agent source 缺少 agent/pack 段: {source!r}")
    if text.startswith("channel:"):
        try:
            ref = PackageRef.parse(text)
        except ValueError:
            return None
        if ref.kind == "channel" and ref.package:
            return ref
    if text:
        return None
    return None


@dataclass
class PackageEntry:
    package_ref: PackageRef
    source: str
    namespace: str
    tools: tuple[str, ...]
    commands: tuple[str, ...]
    status: str
    reason: str = ""
    priority: int = PRIORITY_INTERNAL
    config_requires: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "package_ref": str(self.package_ref),
            "source": self.source,
            "namespace": self.namespace,
            "tools": list(self.tools),
            "commands": list(self.commands),
            "status": self.status,
            "reason": self.reason,
            "priority": self.priority,
            "category": self.package_ref.kind,
            "config_requires": list(self.config_requires),
        }


class PackageCatalog:
    """target registry 的包目录（只作为 admission 的派生视图/诊断面）。"""

    def __init__(self) -> None:
        self.entries: dict[str, PackageEntry] = {}

    def record(self, unit: "RegistrationUnit", status: str,
               reason: str = "") -> None:
        try:
            ref = _unit_package_ref(unit)
        except ValueError:
            # 非法 source 派生引用不能反过来让“跳过该包”变成崩溃。
            return
        if ref is None:
            return
        try:
            public = tuple(unit.public_names)
        except (TypeError, ValueError):
            public = tuple(str(x) for x in (unit.tools or ()))
        self.entries[str(ref)] = PackageEntry(
            package_ref=ref,
            source=unit.source,
            namespace=unit.namespace,
            tools=public,
            commands=tuple(str(x) for x in (unit.commands or ())),
            status=status,
            reason=reason,
            priority=unit.priority,
            config_requires=tuple(str(x) for x in (
                (unit.config_requires,) if isinstance(
                    getattr(unit, "config_requires", ()), str)
                else (getattr(unit, "config_requires", ()) or ()))),
        )

    def namespace_owners(self) -> dict[str, PackageEntry]:
        return {
            entry.namespace: entry
            for entry in self.entries.values()
            if entry.status == "enabled"
        }

    def packages(self) -> list[dict[str, Any]]:
        return self.snapshot()

    def get(self, ref: str | PackageRef) -> PackageEntry | None:
        return self.entries.get(str(PackageRef.parse(ref)))

    def snapshot(self) -> list[dict[str, Any]]:
        return [entry.to_dict() for entry in
                sorted(self.entries.values(), key=lambda e: str(e.package_ref))]

    def snapshot_entries(self) -> dict[str, "PackageEntry"]:
        """内部事务快照（浅复制；entry 本身不原地修改）。"""
        return dict(self.entries)

    def restore_entries(self, entries: dict[str, "PackageEntry"]) -> None:
        self.entries = dict(entries)

    def remove_source_prefix(self, prefix: str) -> int:
        """删除某来源的 catalog 条目（agent 切换卸载用）。

        `agent_tools/<agent>/` 是运行期来源；agent 切出后其工具已从 master
        移除，catalog 若仍保留 enabled 会让同 namespace 的下一个 agent 被
        误判为冲突。只删该精确来源前缀，不影响全局包。
        """
        p = str(prefix or "").rstrip("/")
        if not p:
            return 0
        keys = [
            key for key, entry in self.entries.items()
            if entry.source == p or entry.source.startswith(p + "/")
        ]
        for key in keys:
            del self.entries[key]
        return len(keys)


_CATALOG_ATTR = "_dach_package_catalog"


def peek_package_catalog(registry: Any) -> PackageCatalog | None:
    """只读取得已附着 catalog（不创建；无则 None）。

    事务克隆/失败回滚需要区分"没有 catalog"与"空 catalog"；用
    `package_catalog()` 会顺手创建并写回原注册表。
    """
    catalog = getattr(registry, _CATALOG_ATTR, None)
    return catalog if isinstance(catalog, PackageCatalog) else None


def clone_package_catalog(registry: Any) -> PackageCatalog | None:
    """复制已附着 catalog（条目浅拷贝）——热重载 work 的事务快照。"""
    catalog = peek_package_catalog(registry)
    if catalog is None:
        return None
    cloned = PackageCatalog()
    cloned.entries = dict(catalog.entries)
    return cloned


def package_catalog(registry: Any) -> PackageCatalog:
    catalog = peek_package_catalog(registry)
    if catalog is None:
        catalog = PackageCatalog()
        try:
            setattr(registry, _CATALOG_ATTR, catalog)
        except Exception:                                       # noqa: BLE001
            pass
    return catalog


def retire_source_packages(registry: Any, source_prefix: str,
                           keep_refs: Iterable[str]) -> list[str]:
    """退役某来源前缀下**本刷新不再出现**的包（tools+commands+aliases+catalog）。

    包注册的替换语义必须走 `RegistrationPlan`：同包由 plan 原子替换；
    本函数只处理"包已删除/改名/失效"这一类**不再有注册单元**的残留。删除
    依据是 catalog 的包账本（owner.tools / owner.commands），不按 `ToolDef.scope`
    模糊前缀删——避免误删其他 source 的同名/同 scope 工具。
    """
    catalog = package_catalog(registry)
    prefix = str(source_prefix or "").rstrip("/")
    keep = {str(ref) for ref in (keep_refs or ())}
    stale = [
        entry for entry in list(catalog.entries.values())
        if (entry.source == prefix or entry.source.startswith(prefix + "/"))
        and str(entry.package_ref) not in keep
    ]
    unregister_command = getattr(registry, "unregister_command", None)
    for entry in stale:
        for tool in entry.tools:
            registry.unregister(tool)
        if callable(unregister_command):
            for command in entry.commands:
                unregister_command(command)
        catalog.entries.pop(str(entry.package_ref), None)
    return [str(entry.package_ref) for entry in stale]


def package_catalog_snapshot(registry: Any) -> list[dict[str, Any]]:
    return package_catalog(registry).snapshot()


def attach_package_catalog(registry: Any, catalog: PackageCatalog) -> None:
    """把派生 catalog 绑定到指定 registry（scoped 视图诊断面）。"""
    try:
        setattr(registry, _CATALOG_ATTR, catalog)
    except Exception:                                       # noqa: BLE001
        pass


_RUNTIME_PACKAGES = ("subagent", "skills", "mcp", "model_info")


def record_runtime_package_catalog(registry: Any,
                                   tools_config: dict | None = None,
                                   *, policy: Any = None) -> None:
    """把运行期回调包（subagent/skills/mcp/model_info）记入 target catalog。

    只根据实际 tool/command 面派生 status，不伪造 manager、不注册工具；
    被策略拒绝的包即使 manager 未注入也可查询。
    """
    from deeparche.builtin.registry import BUILTIN_PACKAGE_BY_NAME
    from deeparche.product.tools.policy import PolicySpec

    catalog = package_catalog(registry)
    spec_policy = (policy if policy is not None
                   else PolicySpec.from_tools_config(tools_config))
    names = set(registry.names) if hasattr(registry, "names") else set()
    commands = (set(registry.command_names())
                if hasattr(registry, "command_names") else set())
    for name in _RUNTIME_PACKAGES:
        spec = BUILTIN_PACKAGE_BY_NAME.get(name)
        if spec is None:
            continue
        ref = PackageRef.parse(f"builtin:{name}")
        expected_tools = set(spec.tools)
        expected_commands = set(spec.commands)
        reason = spec_policy.denial_reason(ref)
        if reason:
            status = "disabled"
        elif expected_tools <= names and expected_commands <= commands:
            status, reason = "enabled", ""
        elif expected_tools & names or expected_commands & commands:
            status, reason = "partial", "运行期回调只注册了部分工具/命令"
        else:
            status, reason = "not_active", "运行期 manager/回调未注入"
        unit = RegistrationUnit(
            namespace=name, owner_key=name, source=f"builtin/{name}",
            package_ref=str(ref), priority=PRIORITY_INTERNAL,
            tools=list(spec.tools), commands=list(spec.commands),
            config_requires=list(spec.config_requires),
        )
        catalog.record(unit, status, reason)


def _unit_package_ref(unit: "RegistrationUnit") -> PackageRef | None:
    if unit.package_ref:
        try:
            return PackageRef.parse(unit.package_ref)
        except ValueError:
            return None
    return package_ref_from_source(unit.source, unit.namespace)


def validate_segment(value: str, kind: str = "namespace") -> str:
    """校验 namespace/local；失败 ValueError（不做隐式规整）。"""
    text = str(value or "")
    if not text:
        raise ValueError(f"{kind} 不能为空")
    if len(text) > PUBLIC_NAME_MAX:
        raise ValueError(f"{kind} 超过 {PUBLIC_NAME_MAX} 字符: {text!r}")
    if not _SEGMENT_RE.fullmatch(text):
        raise ValueError(
            f"{kind} 非法（禁止首尾 _/-、连续 __/--、/ . 空格等）: {text!r}")
    return text


def validate_command(value: str) -> str:
    text = str(value or "")
    if not _COMMAND_RE.fullmatch(text):
        raise ValueError(f"command 非法（应为 /name）: {text!r}")
    return text


def public_name(namespace: str, local_name: str) -> str:
    ns = validate_segment(namespace, "namespace")
    local = validate_segment(local_name, "local_name")
    name = f"{ns}__{local}"
    if len(name) > PUBLIC_NAME_MAX:
        raise ValueError(f"public_name 超过 {PUBLIC_NAME_MAX} 字符: {name!r}")
    return name


def split_public_name(name: str) -> tuple[str, str]:
    """按第一个 __ 分割，并校验 namespace/local 段。"""
    ns, sep, local = str(name).partition("__")
    if not sep or not ns or not local:
        raise ValueError(f"非法 public_name: {name!r}")
    validate_segment(ns, "namespace")
    validate_segment(local, "local_name")
    return ns, local


@dataclass(frozen=True)
class RuntimeNotice:
    severity: str
    code: str
    source: str
    message: str
    action: str = ""
    detail: str = ""

    def format(self) -> str:
        body = f"[{self.severity}] {self.source}: {self.message}"
        if self.action:
            body += f"（{self.action}）"
        return body


@dataclass
class RegistrationUnit:
    namespace: str
    owner_key: str
    source: str
    priority: int
    tools: list[str]
    commands: list[str]
    config_requires: list[str]
    prefix: bool = False
    registrar: Callable[..., Any] | None = None
    manifest: Any = None
    config_view: dict = field(default_factory=dict)
    #: 用户配置身份（`kind:locator[/package]`）；空 = 由内部 source 派生。
    package_ref: str = ""

    @property
    def public_names(self) -> list[str]:
        if self.prefix:
            return [public_name(self.namespace, tool) for tool in self.tools]
        return [validate_segment(tool, "tool") for tool in self.tools]

    def resolved_package_ref(self) -> PackageRef | None:
        return _unit_package_ref(self)

    def validate(self) -> None:
        validate_segment(self.namespace, "namespace")
        if self.package_ref:
            PackageRef.parse(self.package_ref)
        if self.owner_key != self.namespace:
            raise ValueError("owner_key 必须等于 namespace")
        if not isinstance(self.prefix, bool):
            raise ValueError("prefix 必须是布尔值")
        if not isinstance(self.tools, list) or not all(
                isinstance(x, str) for x in self.tools):
            raise ValueError("tools 必须是字符串列表")
        if self.prefix:
            for tool in self.tools:
                public_name(self.namespace, tool)
        else:
            for tool in self.tools:
                validate_segment(tool, "tool")
                if "__" in tool:
                    raise ValueError("prefix=false 的最终名不得含 __")
        if not isinstance(self.commands, list) or not all(
                isinstance(x, str) for x in self.commands):
            raise ValueError("commands 必须是字符串列表")
        for command in self.commands:
            validate_command(command)
        if not self.tools:
            raise ValueError("tools 不得为空（不支持单工具无后缀隐式语义）")
        if not isinstance(self.config_requires, list) or not all(
                isinstance(x, str) for x in self.config_requires):
            raise ValueError("config_requires 必须是字符串列表")
        for source in self.config_requires:
            validate_segment(source, "config_requires")


def build_unit_from_pack(pack: Any, *, source: str, priority: int,
                         registrar: Callable[..., Any] | None = None,
                         package_ref: str = "",
                         ) -> RegistrationUnit:
    """ManifestPack → RegistrationUnit（不做注册）。"""
    section = getattr(pack, "section", None) or {}
    namespace = str(getattr(pack, "name", "") or "")
    tools = section.get("tools")
    prefix = section.get("prefix", False)
    if not isinstance(prefix, bool):
        raise ValueError(f"[tool].prefix 必须是布尔值（{pack.path}）")
    commands = section.get("commands", [])
    requires = section.get("config_requires", [])
    if not isinstance(tools, list):
        raise ValueError(f"[tool].tools 必须是字符串列表（{pack.path}）")
    unit = RegistrationUnit(
        namespace=namespace,
        owner_key=namespace,
        source=source,
        priority=int(priority),
        tools=[str(x) for x in tools],
        commands=[str(x) for x in commands],
        config_requires=[str(x) for x in requires],
        prefix=prefix,
        registrar=registrar,
        manifest=pack,
        package_ref=package_ref,
    )
    unit.validate()
    return unit


def scoped_config(tools_config: dict | None, unit: RegistrationUnit,
                  config_scope: str = "scoped") -> dict:
    """构造单元的配置视图；默认只给自身 namespace + config_requires。"""
    full = tools_config or {}
    if config_scope == "all":
        return dict(full)
    if config_scope != "scoped":
        raise ValueError(f"非法 config_scope: {config_scope!r}")
    view: dict[str, Any] = {}
    for key in ("result_truncate_limit", "output_dump_dir"):
        if key in full:
            view[key] = full[key]
    own = full.get(unit.namespace)
    if isinstance(own, dict):
        view[unit.namespace] = own
    for name in unit.config_requires:
        value = full.get(name)
        if isinstance(value, dict):
            view[name] = value
    return view


class RegistrationPlan:
    """粒度=注册单元；包级原子拒绝；不覆盖、不回退。"""

    def __init__(self, *, existing_tools: set[str] | None = None,
                 existing_commands: set[str] | None = None,
                 policy: Any = None,
                 existing_namespaces: dict[str, PackageEntry] | None = None,
                 catalog: PackageCatalog | None = None) -> None:
        self.existing_tools = set(existing_tools or ())
        self.existing_commands = set(existing_commands or ())
        self.policy = policy
        self.existing_namespaces = dict(existing_namespaces or {})
        self.catalog = catalog
        self.units: list[RegistrationUnit] = []
        self.approved: list[RegistrationUnit] = []
        self.rejected: list[RegistrationUnit] = []
        self.notices: list[RuntimeNotice] = []

    def _notice(self, severity: str, code: str, source: str, message: str,
                action: str = "", detail: str = "") -> None:
        self.notices.append(RuntimeNotice(
            severity=severity, code=code, source=source, message=message,
            action=action, detail=detail))

    def plan(self, units: list[RegistrationUnit]) -> list[RegistrationUnit]:
        self.units = list(units)
        self.approved = []
        self.rejected = []
        reasons: dict[int, str] = {}
        valid: list[RegistrationUnit] = []

        def reject(unit: RegistrationUnit, why: str, *,
                   notice: bool = True) -> None:
            if id(unit) in reasons:
                return
            reasons[id(unit)] = why
            if self.catalog is not None:
                self.catalog.record(unit, "rejected", why)
            if notice:
                self._notice("warning", "tool_skipped", unit.source,
                             f"{unit.namespace} 未注册：{why}")

        for unit in units:
            try:
                ref = unit.resolved_package_ref()
            except ValueError as exc:
                # 非法 PackageRef 是单包配置错误：跳过该包 + 可见 notice，
                # 不得让启动/agent 切换整体崩溃。
                reject(unit, f"非法 PackageRef：{exc}")
                continue
            if ref is not None and self.policy is not None:
                reason = self.policy.denial_reason(ref)
                if reason:
                    # 策略拒绝不是错误：不 build、不占 namespace、不告警。
                    reasons[id(unit)] = reason
                    if self.catalog is not None:
                        self.catalog.record(unit, "disabled", reason)
                    continue
            try:
                unit.validate()
            except ValueError as exc:
                reject(unit, str(exc))
                continue
            owner = self.existing_namespaces.get(unit.namespace)
            replace = owner is not None and owner.package_ref == ref
            if owner is not None and not replace:
                # 已注册的 namespace 是 target registry 的事实；不能静默共享。
                if unit.priority > owner.priority:
                    reject(unit, f"namespace {unit.namespace} "
                                 f"已由 {owner.package_ref} 占用，低优先级让位")
                elif unit.priority == owner.priority:
                    reject(unit, f"namespace {unit.namespace} 冲突，同优先级已存在")
                else:
                    reject(unit, f"namespace {unit.namespace} 已由 "
                                 f"{owner.package_ref} 占用")
                continue
            if not replace and any(
                    n in self.existing_tools for n in unit.public_names):
                reject(unit, "与已注册工具重名")
            elif not replace and any(
                    c in self.existing_commands for c in unit.commands):
                reject(unit, "与已注册命令重名")
            else:
                valid.append(unit)

        tool_groups: dict[str, list[RegistrationUnit]] = {}
        cmd_groups: dict[str, list[RegistrationUnit]] = {}
        for unit in valid:
            for name in unit.public_names:
                tool_groups.setdefault(name, []).append(unit)
            for command in unit.commands:
                cmd_groups.setdefault(command, []).append(unit)

        def resolve(group: list[RegistrationUnit], label: str) -> None:
            if len(group) < 2:
                return
            best = min(u.priority for u in group)
            winners = [u for u in group if u.priority == best]
            if len(winners) == 1:
                winner = winners[0]
                for unit in group:
                    if unit is not winner:
                        reject(unit, f"{label} 冲突，低优先级让位")
            else:
                for unit in group:
                    reject(unit, f"{label} 冲突，同优先级全部拒绝")

        for name, group in tool_groups.items():
            resolve(group, f"工具 {name} ")
        for command, group in cmd_groups.items():
            resolve(group, f"命令 {command} ")
        owner_groups: dict[str, list[RegistrationUnit]] = {}
        for unit in valid:
            owner_groups.setdefault(unit.owner_key, []).append(unit)
        for owner, group in owner_groups.items():
            resolve(group, f"namespace {owner} ")

        self.rejected = [u for u in units if id(u) in reasons]
        rejected_ids = {id(u) for u in self.rejected}
        self.approved = [u for u in units if id(u) not in rejected_ids]
        return self.approved

    def register(self, registry: Any, *, work_dir: str,
                 tools_config: dict | None = None,
                 config_scope: str = "scoped",
                 strict: bool = False) -> list[str]:
        """注册 approved 单元；实际 names 必须等于声明，否则回退整包。

        strict=True（运行期重装配/`/sandbox`）会把注册失败向上抛出，调用方
        才能撤销整个事务；启动期默认 False 保留“坏包跳过、其余继续”的既有
        语义。失败时 catalog 不得留下会锁死同包重试的 rejected 状态。
        """
        if config_scope not in ("scoped", "all"):
            raise ValueError(f"非法 config_scope: {config_scope!r}")
        if config_scope == "all":
            self._notice("warning", "config_scope_all", "product",
                         "config_scope=all：完整 [tools]（含 secret）将交给工具",
                         "建议改用 scoped")
        catalog_before = (self.catalog.snapshot_entries()
                          if self.catalog is not None else None)
        added: list[str] = []

        def _fail(unit: RegistrationUnit, reason: str, detail: str = "",
                  *, exc: BaseException | None = None,
                  replace: bool = False, owner: PackageEntry | None = None) -> None:
            if self.catalog is not None:
                if replace and owner is not None:
                    # 替换失败必须保留旧 enabled 所有者：否则下一次同包
                    # 重试会被“同名工具已存在 + catalog 无 owner”锁死。
                    self.catalog.entries[str(owner.package_ref)] = owner
                else:
                    self.catalog.record(unit, "rejected", reason)
            self._notice("error", "tool_skipped", unit.source,
                         f"{unit.namespace} 注册失败：{reason}", detail=detail)
            if strict:
                if catalog_before is not None:
                    self.catalog.restore_entries(catalog_before)
                if exc is not None:
                    raise exc
                raise RuntimeError(f"{unit.namespace} 注册失败：{reason}")

        for unit in self.approved:
            if unit.registrar is None:
                _fail(unit, "缺少注册器")
                continue
            view = scoped_config(tools_config, unit, config_scope)
            snap = registry.snapshot()
            before_tools = set(registry.names)
            before_commands = {c.name for c in registry.list_commands()}
            try:
                ref = unit.resolved_package_ref()
            except ValueError as exc:
                _fail(unit, f"非法 PackageRef：{exc}", exc=exc)
                continue
            owner = self.existing_namespaces.get(unit.namespace)
            replace = (owner is not None and owner.package_ref == ref)
            if replace:
                # 同一 package 的再次注册 = 原子替换（/sandbox 重建等）。
                # tools + commands + aliases 必须一起替换；snapshot 保证失败回滚。
                for old_name in owner.tools:
                    registry.unregister(old_name)
                unregister_command = getattr(registry, "unregister_command", None)
                if callable(unregister_command):
                    for command in owner.commands:
                        unregister_command(command)
                before_tools = set(registry.names)
                before_commands = {c.name for c in registry.list_commands()}
            target = NamespaceRegistry(
                registry, unit.namespace, prefix=unit.prefix)
            try:
                unit.registrar(target, work_dir=work_dir,
                               tools_config=view)
            except Exception as exc:  # noqa: BLE001
                registry.restore(snap)
                _fail(unit, f"{type(exc).__name__}: {exc}", exc=exc,
                      replace=replace, owner=owner)
                continue
            actual_tools = set(registry.names) - before_tools
            actual_commands = ({c.name for c in registry.list_commands()}
                               - before_commands)
            expected_tools = set(unit.public_names)
            expected_commands = set(unit.commands)
            if actual_tools != expected_tools or actual_commands != expected_commands:
                registry.restore(snap)
                _fail(
                    unit, "声明与实际不一致",
                    f"tools={sorted(actual_tools)} expected={sorted(expected_tools)}; "
                    f"commands={sorted(actual_commands)} expected={sorted(expected_commands)}",
                    replace=replace, owner=owner)
                continue
            if self.catalog is not None:
                self.catalog.record(unit, "enabled")
            added.extend(sorted(actual_tools))
        return added


class PackageAdmissionPlan(RegistrationPlan):
    """绑定到一个目标 registry 的包准入计划。

    所有来源（builtin/product/user/agent/channel）都使用同一实现；catalog
    从 target registry 取得，因此顺序注册也能看见已占用的 namespace。
    渠道 scope 应传入独立 catalog，避免把渠道包混入全局目录。
    """

    def __init__(self, registry: Any, *,
                 policy: Any = None,
                 catalog: PackageCatalog | None = None,
                 existing_tools: set[str] | None = None,
                 existing_commands: set[str] | None = None) -> None:
        cat = catalog if catalog is not None else package_catalog(registry)
        self.registry = registry
        super().__init__(
            existing_tools=(set(registry.names)
                            if existing_tools is None else existing_tools),
            existing_commands=(set(registry.command_names())
                               if existing_commands is None
                               else existing_commands),
            policy=policy,
            existing_namespaces=cat.namespace_owners(),
            catalog=cat,
        )


def apply_notices(registry: Any, notices: list[RuntimeNotice]) -> None:
    """把通知挂到 registry（/notices 与启动展示共用；不进 schema/context）。"""
    current = list(getattr(registry, "runtime_notices", []) or [])
    current.extend(notices)
    try:
        registry.runtime_notices = current
    except Exception:
        pass

class NamespaceRegistry:
    """给用户包注册函数提供 namespace 前缀的 registry 代理。

    只影响 ToolDef 名；其余方法原样转发。用户包只需要声明 local name，
    实际 public_name 由 product 统一拼接。
    """

    def __init__(self, registry: Any, namespace: str,
                 prefix: bool = False) -> None:
        self._registry = registry
        self.namespace = namespace
        self.prefix = bool(prefix)

    def add(self, name: str, *args: Any, **kwargs: Any) -> Any:
        target = (public_name(self.namespace, name) if self.prefix
                  else validate_segment(name, "tool"))
        return self._registry.add(target, *args, **kwargs)

    def register(self, *args: Any, **kwargs: Any):
        # 装饰器形态：@registry.register(name="x", ...)
        if args and isinstance(args[0], str):
            name, rest = args[0], args[1:]
            def deco(fn):
                self.add(name, *rest, fn=fn, **kwargs)
                return fn
            return deco
        name = kwargs.pop("name")
        def deco(fn):
            self.add(name, *args, fn=fn, **kwargs)
            return fn
        return deco

    def __getattr__(self, item: str) -> Any:
        return getattr(self._registry, item)


class PackageFilterRegistry:
    """按包策略过滤注册副作用的 registry 代理（用于运行期回调注册面）。

    只过滤明确属于被禁用包的 tool/command 名称；其余方法原样转发。
    不用于最终工具视图；视图仍由 admission 后的 master 派生。
    """

    def __init__(self, registry: Any, *, blocked_tools: Iterable[str] = (),
                 blocked_commands: Iterable[str] = (),
                 strict: bool = False,
                 allowed_tools: Iterable[str] = (),
                 allowed_commands: Iterable[str] = ()) -> None:
        self._registry = registry
        self._blocked_tools = set(blocked_tools)
        self._blocked_commands = set(blocked_commands)
        self._strict = bool(strict)
        self._allowed_tools = set(allowed_tools)
        self._allowed_commands = set(allowed_commands)

    def _check_known(self, name: str, kind: str, allowed: set[str]) -> None:
        if self._strict and name not in allowed:
            raise ValueError(
                f"被策略拒绝的包回调注册了无法归属的{kind} {name!r}——"
                "请声明包清单，禁止静默绕过 [tools.policy]")

    def add(self, name: str, *args: Any, **kwargs: Any) -> Any:
        if name in self._blocked_tools:
            return None
        self._check_known(name, "工具", self._allowed_tools)
        return self._registry.add(name, *args, **kwargs)

    def register(self, *args: Any, **kwargs: Any):
        name = kwargs.get("name")
        if name is None and args and isinstance(args[0], str):
            name = args[0]
        if name in self._blocked_tools:
            def _skip(fn):
                return fn
            return _skip
        if name is not None:
            self._check_known(str(name), "工具", self._allowed_tools)
        return self._registry.register(*args, **kwargs)

    def add_command(self, command: Any) -> Any:
        name = str(getattr(command, "name", "") or "")
        aliases = tuple(str(a) for a in (getattr(command, "aliases", ()) or ()))
        # alias 也是命令查找面的入口；只查 canonical 会让 blocked alias /
        # 未知 alias 绕过包策略。
        if name in self._blocked_commands or any(
                alias in self._blocked_commands for alias in aliases):
            return None
        self._check_known(name, "命令", self._allowed_commands)
        return self._registry.add_command(command)

    def __getattr__(self, item: str) -> Any:
        return getattr(self._registry, item)


def unit_from_registrar(registrar: Any, *, source: str, priority: int = PRIORITY_USER,
                        ) -> RegistrationUnit:
    """从加载器附着的 manifest 构造用户/agent 工具单元。"""
    pack = getattr(registrar, "_dach_pack", None)
    if pack is None:
        raise ValueError("用户注册函数缺少 tool.toml manifest 元数据")
    return build_unit_from_pack(pack, source=source, priority=priority,
                                registrar=registrar)


def register_user_tool_registrars(
        registry: Any, registrars: list[Any], *, work_dir: str,
        tools_config: dict | None = None, config_scope: str = "scoped",
        source_prefix: str = "user_tools",
        policy: Any = None) -> list[RuntimeNotice]:
    """用户/agent 工具统一 plan → namespace proxy → 原子注册。

    刷新事务（2026-12-01）：先按 catalog 退役本来源前缀下**不再出现**的包
    （tools+commands+aliases+catalog 一起清），再构造 `PackageAdmissionPlan`
    ——同包仍在时由 plan 走原子替换；不做裸 `unregister_scope`（那会绕过
    commands/aliases 的包级替换语义）。
    """
    from deeparche.product.tools.policy import PolicySpec

    global_policy = PolicySpec.from_tools_config(tools_config)
    spec_policy = policy if policy is not None else global_policy
    units = []
    invalid: list[tuple[str, str]] = []
    for fn in registrars:
        pack = getattr(fn, "_dach_pack", None)
        source = (f"{source_prefix}/{pack.name}" if pack is not None
                  else f"{source_prefix}/unknown")
        try:
            unit = unit_from_registrar(fn, source=source)
        except ValueError as exc:
            invalid.append((source, str(exc)))
            continue
        units.append(unit)
    keep_refs: set[str] = set()
    for unit in units:
        try:
            ref = unit.resolved_package_ref()
        except ValueError:
            continue
        if ref is not None:
            keep_refs.add(str(ref))
    retire_source_packages(registry, source_prefix, keep_refs)
    plan = PackageAdmissionPlan(registry, policy=spec_policy)
    for source, message in invalid:
        plan._notice("error", "config_invalid", source, message)
    plan.plan(units)
    plan.register(registry, work_dir=work_dir, tools_config=tools_config,
                  config_scope=config_scope)
    apply_notices(registry, plan.notices)
    return plan.notices
def make_user_registrar_group(registrars: list[Any], *,
                              config_scope: str = "scoped",
                              source_prefix: str = "user_tools",
                              policy: Any = None) -> Callable[..., Any]:
    """把多个用户注册函数合成一个 BuildConfig 注册器（内部走 plan）。"""
    def _group(registry: Any, *, work_dir: str, tools_config: dict | None = None):
        return register_user_tool_registrars(
            registry, registrars, work_dir=work_dir,
            tools_config=tools_config, config_scope=config_scope,
            source_prefix=source_prefix, policy=policy)
    _group._dach_group = True
    return _group
