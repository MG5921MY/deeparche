"""
权限决策最小内核（2026-08-26——最终精简——用户定稿）。

设计基线（最小语义——默认无审批）：
- evaluate → "allow" | "deny" | None（未命中——**策略由调用方决定**——内核不落默认）
- 审批开关/规则集构建/未命中策略：全部在编排（orch/approval.make_checker——
  注入 loop.safety_checker 回调）——内核不持有规则集、不持有模式、无状态机
- 资源模型（fs/net/cmd/tool/mcp）：权限**颗粒度标记**——规则匹配精确到资源——
  不是审批机制本身
- 规则两效（allow/deny）——无规则级 ask（"指定审批"不需要——审批范围 =
  白名单外一切——由开关 + 未命中表达）
- 裁决：每个资源独立匹配；同资源 deny > allow；跨资源 deny > ask > allow
  （ask 仅由审批未命中策略产生；parser 只产出 observation/unobservable）

内核职责（只此四件）：
  1. Resource 数据契约（类型 + parse + 匹配计算）
  2. Rule 数据契约（action × resource → allow/deny）
  3. evaluate 纯匹配函数（规则参数化——无状态）
  4. build_resources（工具参数 → 资源——loop/编排共用）
"""

from __future__ import annotations

import ntpath
import os
import posixpath
import re
from dataclasses import dataclass
from fnmatch import fnmatch

from deeparche.core.command_surface import CommandSurface
from typing import Any


@dataclass(frozen=True)
class Resource:
    """类型化资源（颗粒度标记——fs/net/cmd/tool/mcp）。

    kind：fs（文件系统）/ net（网络域）/ cmd（命令前缀）/ tool（工具名）/
          mcp（server:tool）
    pattern：glob 通配（cmd 为前缀语义——尾通配 * 表示"以该前缀开头"）
    """
    kind: str
    pattern: str = "*"
    #: cmd 匹配方式：prefix（默认——兼容既有前缀规则）/ regex（内置目录生成）
    match: str = "prefix"

    def matches_value(self, value: str, *, case_insensitive: bool = False) -> bool:
        """规则 pattern 匹配实际值（cmd 前缀/正则；其它 glob）。

        `case_insensitive` 仅由 Windows 的 **deny** 规则传入（命令名大小写
        不敏感）；allow/POSIX 默认保持大小写敏感，避免扩大放行面。
        """
        if self.kind == "cmd":
            if self.match == "regex":
                flags = re.IGNORECASE if case_insensitive else 0
                return re.search(self.pattern, value, flags) is not None
            prefix = self.pattern[:-1] if self.pattern.endswith("*") else self.pattern
            if case_insensitive:
                return value.casefold().startswith(prefix.casefold())
            return value.startswith(prefix)
        if case_insensitive:
            return fnmatch(value.casefold(), self.pattern.casefold())
        return fnmatch(value, self.pattern)

    @classmethod
    def parse(cls, text: str) -> "Resource":
        """解析资源文本（"fs:/docs/**" / "net:api.example.com" / "cmd:git push*"
        / "tool:file_*" / "mcp:browser:navigate"——缺省前缀 = tool）。"""
        text = (text or "").strip()
        for kind in ("fs", "net", "cmd", "tool", "mcp"):
            prefix = kind + ":"
            if text.startswith(prefix):
                return cls(kind=kind, pattern=text[len(prefix):])
        return cls(kind="tool", pattern=text)


def _cmd_prefix(pattern: str) -> str:
    """cmd 规则的前缀（尾 * 是前缀语义，不是 glob）。"""
    return pattern[:-1] if pattern.endswith("*") else pattern


def _has_unquoted_chain(text: str, *, windows: bool | None = None) -> bool:
    """命令尾部是否含未引用的链式/替换/重定向分隔符。"""
    if windows is None:
        windows = os.name == "nt"
    quote: str | None = None
    escaped = False
    for i, ch in enumerate(text):
        if escaped:
            escaped = False
            continue
        if ch == "\\" and not windows:
            escaped = True
            continue
        if quote == "'":
            if ch == "'":
                quote = None
            continue
        if quote == '"':
            if ch == '"':
                quote = None
                continue
            if ch == "`" or (ch == "$" and i + 1 < len(text) and text[i + 1] == "("):
                return True
            continue
        if ch in ("'", '"'):
            quote = ch
            continue
        if ch in (";", "|", "&", "`", "\n", "\r", "<", ">"):
            return True
        if ch == "$" and i + 1 < len(text) and text[i + 1] == "(":
            return True
    return False


@dataclass(frozen=True)
class Rule:
    """权限规则（action × resource → allow/deny——两效）。

    白名单（allow）/ 黑名单（deny）——无规则级 ask——ask 仅由"未命中 + 开关"
    在编排层产生。
    """

    action: str                       # 工具名通配（file_*）
    resource: Resource | None = None  # None = 任意资源（工具级）
    effect: str = "allow"             # "allow" | "deny"

    def matches_resource(self, action: str, resource: Resource) -> bool:
        """规则是否匹配 action + **单个**资源（资源级裁决的最小谓词）。"""
        if not fnmatch(action, self.action):
            return False
        if self.resource is None:
            return True
        if resource.kind != self.resource.kind:
            return False
        # Windows 命令名大小写不敏感：仅对 **deny** 做 casefold。allow 保持
        # 原有大小写语义（避免把放行面无意扩大）；POSIX 全部保持敏感。
        deny_casefold = (
            self.effect == "deny"
            and self.resource.kind == "cmd"
            and os.name == "nt"
        )
        if not self.resource.matches_value(
                resource.pattern, case_insensitive=deny_casefold):
            return False
        if self.effect == "allow" and self.resource.kind == "cmd":
            if self.resource.match != "prefix":
                return False
            prefix = _cmd_prefix(self.resource.pattern)
            if _has_unquoted_chain(
                    resource.pattern[len(prefix):], windows=(os.name == "nt")):
                return False
        return True

    def matches(self, action: str, resources: list[Resource]) -> bool:
        """兼容谓词：要求 action 命中且**全部**资源都匹配本规则。

        多资源授权请用 `evaluate`（逐资源裁决）；本方法不用于权限决策，
        避免旧的"任一资源命中"把不同资源压成一个 effect。
        """
        if not resources:
            return self.resource is None and bool(fnmatch(action, self.action))
        return all(self.matches_resource(action, r) for r in resources)


@dataclass(frozen=True)
class CommandVerdict:
    """命令适配器结果（deny / allow / none / unobservable + 观察状态）。

    unobservable 是 parser 的观察结论，不是权限裁决；unobservable 策略由
    编排/审批层决定（continue / approval / deny）。
    """

    effect: str = "none"
    reason: str = ""
    observation: str = "complete"
    resources: tuple["Resource", ...] = ()


#: 明确危险设备族（资源级默认 pack 的唯一来源；不是 cmd 黑名单）。
DANGEROUS_DEVICE_PATTERNS: tuple[str, ...] = (
    "/dev/sd*",
    "/dev/nvme*",
    "/dev/vd*",
    "/dev/hd*",
    "/dev/xvd*",
    "/dev/mmcblk*",
    "/dev/disk/*",
    "/dev/mapper/*",
    "/dev/dm-*",
    "/dev/md*",
    "/dev/loop*",
    "/dev/mem",
    "/dev/kmem",
    "/dev/kmsg",
    "/dev/port",
)

#: 内置默认 Rule pack（action=*，只含危险设备 fs 资源；由 rules_mode=extend
#: 注入）。安全目标不生成默认 deny，也不需要 allow 例外。
DEFAULT_PERMISSION_RULES: tuple[Rule, ...] = tuple(
    Rule("*", Resource("fs", pattern), "deny")
    for pattern in DANGEROUS_DEVICE_PATTERNS
)


class FsPathUnresolved(ValueError):
    """相对 fs 路径缺 base_dir——调用方必须转 ask/可见拒绝。"""


def _is_absolute_fs_path(text: str) -> bool:
    return text.startswith("/") or bool(re.match(r"^[A-Za-z]:/", text))


def normalize_fs_path(path: str, *, base_dir: str | None = None) -> str:
    r"""fs 资源词法归一（`//`、`.`、`..`）——**只用于分析和授权**。

    - 绝对路径：直接词法归一（保留 `/dev/...` 设备语义）；
    - 相对路径 + base_dir：先 join 再归一；
    - 相对路径且无 base_dir：抛 `FsPathUnresolved`，不得当作安全（调用方转
      ask/可见拒绝）。

    不解析符号链接、不读取文件系统、不改变执行命令文本。Windows 反斜杠
    统一为 `/` 后再做 POSIX 词法归一，避免 `/dev/shm\..\sda` 逃逸。
    """
    text = str(path or "").strip().replace("\\", "/")
    if not text:
        return text
    if not _is_absolute_fs_path(text):
        if not base_dir:
            raise FsPathUnresolved(
                f"相对 fs 路径缺少 base_dir，无法确定设备语义: {text!r}")
        base = str(base_dir or "").strip().replace("\\", "/")
        if not _is_absolute_fs_path(base):
            # work_dir 可以是相对约定（如默认 "."）——按实际进程 cwd 解析；
            # 不改变执行命令，只给授权分析一个确定基准。
            base = os.path.abspath(base).replace("\\", "/")
        if re.match(r"^[A-Za-z]:/", base):
            # Windows drive：必须用 ntpath，posixpath 会把 "E:" 当普通段
            # 并在 `..` 时丢掉盘符（实测会把 E:/tmp/../../dev 变成 dev）。
            return ntpath.normpath(
                ntpath.join(base, text)).replace("\\", "/")
        text = posixpath.join(base, text)
    text = re.sub(r"^/+", "/", text)
    if re.match(r"^[A-Za-z]:/", text):
        return ntpath.normpath(text).replace("\\", "/")
    return posixpath.normpath(text)


def is_dangerous_device_path(path: str, *,
                             base_dir: str | None = None) -> bool:
    """归一化后是否命中明确危险设备族（默认 pack 同源）。"""
    target = normalize_fs_path(path, base_dir=base_dir)
    return target.startswith("/dev/") and any(
        fnmatch(target, pattern) for pattern in DANGEROUS_DEVICE_PATTERNS
    )


def command_surface_resources(surface: CommandSurface, *,
                              base_dir: str | None = None) -> list[Resource]:
    """命令面 → 同一 Rule 可消费的资源（cmd segment + 危险输出设备）。

    fs 只生成**归一化后命中危险设备族**的输出目标；安全目标不生成 fs
    资源，因此默认 pack 不需要 allow 例外。相对 redirect target 必须提供
    base_dir（shell/process 的实际工作目录）；缺失时抛 `FsPathUnresolved`
    由上层转 unobservable/可见拒绝。cmd 文本保持 parser 的 canonical 形式，仅用于
    授权分析，不参与执行。
    """
    out: list[Resource] = []
    seen: set[tuple[str, str]] = set()

    def _add(resource: Resource) -> None:
        key = (resource.kind, resource.pattern)
        if key in seen:
            return
        seen.add(key)
        out.append(resource)

    # raw 始终保留并参与决策（残缺解析不得替代原文）；与片段相同则去重。
    if surface.raw:
        _add(Resource("cmd", surface.raw))
    for segment in surface.all_segments():
        if segment.argv:
            _add(Resource("cmd", segment.command))
        for redirect in segment.redirects:
            if not redirect.is_output:
                continue
            target = normalize_fs_path(redirect.target, base_dir=base_dir)
            if is_dangerous_device_path(target):
                _add(Resource("fs", target))
    return out


def evaluate_command_surface(
    action: str,
    surface: CommandSurface,
    rules: tuple[Rule, ...] | list[Rule] = (),
    *,
    base_dir: str | None = None,
) -> CommandVerdict:
    """命令面适配器：parser 结构 → resources → 同一 `evaluate`。

    parser 只给观察；这里仍先算 visible deny（visible deny 永远优先）。
    非 complete 的观察返回 effect="unobservable" + 已解析资源；
    具体 continue/approval/deny 由编排审批层决定。
    """
    status = surface.observation.status
    try:
        resources = tuple(command_surface_resources(
            surface, base_dir=base_dir))
    except FsPathUnresolved as exc:
        return CommandVerdict("unobservable", f"命令路径无法确定基准：{exc}",
                              observation=status or "unavailable")
    if status != "complete":
        # 已解析片段/raw 的显式 deny 仍优先。
        try:
            if evaluate(action, list(resources),
                        rules=tuple(rules)) == "deny":
                return CommandVerdict(
                    "deny", f"命中权限规则（{status} 仍拒绝）",
                    observation=status, resources=resources)
        except (FsPathUnresolved, OSError, ValueError):
            pass
        return CommandVerdict(
            "unobservable",
            f"命令不可完整观察（{status}）"
            + (f"：{surface.observation.diagnostics[0].message}"
               if surface.observation.diagnostics else ""),
            observation=status, resources=resources)
    decision = evaluate(action, list(resources), rules=tuple(rules))
    if decision == "deny":
        return CommandVerdict("deny", "命中权限规则", status, resources)
    if decision == "allow":
        return CommandVerdict("allow", "命中允许规则", status, resources)
    return CommandVerdict("none", "", status, resources)


def _resource_effect(action: str, resource: Resource,
                     rules: tuple[Rule, ...]) -> str | None:
    """单个资源：deny > allow；无命中 None（规则顺序不参与）。"""
    denied = False
    allowed = False
    for rule in rules:
        if not rule.matches_resource(action, resource):
            continue
        if rule.effect == "deny":
            denied = True
        elif rule.effect == "allow":
            allowed = True
    return "deny" if denied else "allow" if allowed else None


def evaluate(action: str, resources: list[Resource], *,
             rules: tuple[Rule, ...] = ()) -> str | None:
    """资源级纯匹配：同资源 deny > allow；跨资源 deny > ask > allow。

    返回 "allow" | "deny" | None（None = 存在未命中资源或全部未命中；
    审批策略由编排层按开关决定）。`tool` 资源未命中视为中性——它是工具级
    附加过滤，不应让仅按业务资源放行的规则（如 file_* fs allow）变成 ask。
    规则顺序不是安全优先级。
    """
    if not resources:
        effects = [rule.effect for rule in rules
                   if rule.resource is None
                   and fnmatch(action, rule.action)]
        if "deny" in effects:
            return "deny"
        return "allow" if "allow" in effects else None

    effects: list[str | None] = []
    for resource in resources:
        effect = _resource_effect(action, resource, rules)
        if effect is None and resource.kind == "tool":
            continue
        effects.append(effect)

    if "deny" in effects:
        return "deny"
    if any(effect is None for effect in effects):
        return None
    return "allow" if effects and all(
        effect == "allow" for effect in effects) else None


def build_resources(tool_def: Any, args: dict | None, *,
                    base_dir: str | None = None) -> list[Resource]:
    """工具参数 → 资源列表（经 tool_def.resource_args 映射——零逻辑声明）。

    resource_args = {"path": "fs", "url": "net", "command": "cmd"}：
    参数值 → Resource(kind, value)——多参数 = 多资源；参数值为 list/tuple 时
    **逐项**生成（如 image_paths=["a.png","b.png"] ⇒ 两个 fs 资源），
    空串/空序列不生成。base_dir 用于相对 fs 的授权分析；未提供时保留
    原值，由编排 checker 以其 work_dir 归一（loop 不携带路径约定）。
    基础资源：工具名 → `tool:<name>`（2026-09-10 实测修复——此前无参数工具
    资源为空，`tool:xxx` 类规则永不匹配：模板承诺的"完全禁用某工具"失效）；
    无 name 的工具（测试替身）跳过基础资源。
    """
    mapping = getattr(tool_def, "resource_args", None) or {}
    args = args or {}
    resources: list[Resource] = []
    _name = str(getattr(tool_def, "name", "") or "").strip()
    if _name:
        resources.append(Resource("tool", _name))
    for param, kind in mapping.items():
        raw = args.get(param)
        if isinstance(raw, (list, tuple)):
            values = [str(item or "").strip() for item in raw]
        else:
            values = [str(raw or "").strip()]
        for value in values:
            if value:
                if kind == "fs":
                    try:
                        value = normalize_fs_path(value, base_dir=base_dir)
                    except FsPathUnresolved:
                        # 无 base 的相对路径不能在 core 独立判定；
                        # 保留原值，由 checker 用实际 work_dir 归一。
                        pass
                resources.append(Resource(kind, value))
    return resources
