"""
审批编排层（2026-08-26——最终精简——规则 + 策略 + 接线；S3 2026-09-12 路径显式化）。

职责（编排——规则集构建与未命中策略——用户定稿"策略在编排"）：
- load_permission_config：显式路径列表的 permissions 配置加载（键级合并）
- build_rules：来源层 permissions 配置 + 默认资源 pack（compile）→
  {"rules", "require_approval"}
- make_checker：策略闭包（注入 loop.safety_checker）——规则匹配（core.evaluate
  纯函数）→ 命中 allow/deny；fs 越界检查（策略输入——展示"工作区外"）；
  未命中 → require_approval ? ask : allow
- log_audit / log_auth：审计（决策记录——落盘路径显式传入）

平台零约定（S3）：`permission_paths` / `audit_path`
全部显式入参——平台不发现任何用户级/本地级配置路径；
产品约定（两级 permissions.toml 发现与审计落盘）见
`deeparche.product.orch.approval`。

不做（2026-08-26 清理——全部删除）：
- 状态机（request/pending/reply）——审批交互回归 loop 事件协议（yield
  confirm_request → resolve_confirm 三值）
- 审批工具注册（request_permissions/approval_status）——申请协议不需要
- 多审批人（approver）——审批人恒为用户
- 运行时写盘（SavedRules）——预留：将来以接线方式加回（当前无写入者，
  用户手写来源层配置）

分层：orch 依赖 core（evaluate/Resource/Rule——纯函数）——loop 经 checker
回调注入（core 零 orch 依赖）。
"""

from __future__ import annotations

import os
import time
import warnings
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from deeparche.core.permission import (
    DEFAULT_PERMISSION_RULES,
    Resource,
    Rule,
    evaluate,
    normalize_fs_path,
)
from deeparche.orch.model_config import deep_merge, load_toml

# ============================================================
# 规则构建（来源层 permissions.toml）
# ============================================================

#: 已知资源前缀（与 `Resource.parse` 的识别集**同源**——大小写敏感：
#: `CMD:git*` 在 parse 里落 `tool:`，本表据此同样判为未知）
_RESOURCE_KINDS = ("fs", "net", "cmd", "tool", "mcp")

#: cmd 前缀语义下"前缀里不该出现的通配字符"（含任一 ⇒ 该规则永不命中）
_CMD_WILDCARDS = "*?["


def _warn_unmatchable(text: str, *, where: str, entry_repr: str) -> None:
    """资源文本可匹配性检查（加载期可见——不阻断；2026-10-12）。

    覆盖两族"写错即永不命中"（实测见 `.tasks/DOING/R2-T6-权限配置静默
    失效族-定标报告-20261012.md`）：

    1. **未知前缀**（`fsx:/a`、`CMD:git*`、`fs`）——`Resource.parse` 对不认识
       的前缀**静默**落 `tool:`，而工具名不会含 `:` ⇒ 永不命中；
    2. **cmd 前缀语义下前缀仍含通配**（`cmd:**` ⇒ prefix=`"*"`）——命令不会
       以 `*` 开头 ⇒ 永不命中。**"任意命令"的正确写法是 `cmd:*`**
       （尾通配剥除后 prefix 为空串，恒真），`cmd:foo*` 表示"以 foo 开头"。

    告警**不阻断**（与同文件解析失败/非法条目/档案结构告警同一纪律）；
    `warnings` 的默认过滤器按（消息, 位置）去重 ⇒ 多次装配不重复刷屏。
    """
    if ":" in text:
        head = text.split(":", 1)[0]
        if head not in _RESOURCE_KINDS:
            warnings.warn(
                f"[权限] {where} 资源前缀未知（已按 tool: 处理——该规则永不命中）: "
                f"{entry_repr}；可用前缀：fs/net/cmd/tool/mcp", RuntimeWarning)
    if text.startswith("cmd:"):
        pattern = text[len("cmd:"):]
        prefix = pattern[:-1] if pattern.endswith("*") else pattern
        if any(ch in prefix for ch in _CMD_WILDCARDS):
            warnings.warn(
                f"[权限] {where} cmd 是**前缀**语义、前缀里不支持通配"
                f"（该规则永不命中）: {entry_repr}；任意命令请写 cmd:*", RuntimeWarning)
    # 3. **kind 与资源值语义不匹配**（P0-1 2026-10-16）：`tool:` 的 pattern 是
    #    **工具名**；写成 `参数名=值`（如 `tool:path=<某路径>`）⇒ 永不命中。
    #    **要匹配文件路径应写 `fs:<路径通配>`**。
    #    此前该族不被覆盖 ⇒ 产品侧的目录保护规则静默失效（实测：被 allow）。
    if text.startswith("tool:"):
        pattern = text[len("tool:"):]
        if "=" in pattern:
            warnings.warn(
                f"[权限] {where} tool 资源的值是**工具名**，但此处写成"
                f"`{pattern}`（形如 参数名=值）——该规则永不命中；"
                f"匹配文件路径请写 fs:<路径通配>", RuntimeWarning)


def _compile_rules(entries: list[dict], *,
                   where: str = "[permissions].rules") -> list[Rule]:
    """编译规则条目（{action, resource, effect}——effect 仅 allow/deny）。

    `where` = 配置来源段名（告警点名用——用户据此定位到写错的段）。

    effect 非法 ⇒ **丢弃该条** + 告警（2026-10-12 用户裁定）：此前静默改成
    `allow`——把 "deny" 写成 `dney`/`DENY`/`block` 就变成"放行"，方向危险
    （丢弃 = 该条不生效，比"意图被反转"安全）。
    """
    rules = []
    for e in entries or []:
        try:
            action = str(e.get("action") or "*")
            resource_text = str(e.get("resource") or "*")
            effect = str(e.get("effect") or "allow")
            if effect not in ("allow", "deny"):
                warnings.warn(
                    f"[权限] {where} effect 非法（仅 allow/deny——**该条已丢弃**）: "
                    f"{e!r}", RuntimeWarning)
                continue
            _warn_unmatchable(resource_text, where=where, entry_repr=repr(e))
            rules.append(Rule(action, Resource.parse(resource_text), effect))
        except Exception as exc:
            # 单条非法跳过（不阻断）——但必须可见（配置静默失效是更大的坑）
            warnings.warn(f"[权限] {where} 规则条目非法已跳过: {e!r} ({exc})",
                          RuntimeWarning)
            continue  # 单条非法跳过（配置错误不阻断）
    return rules


# ============================================================
# 工作区根（2026-08-26——fs 资源编译语义——非新权限级别）
# ============================================================

def _normalize_roots(work_dir: str, entries: list | None) -> list[str]:
    """归一化信任工作区根（缺省 [work_dir]——相对路径 join work_dir 后
    realpath——Windows 大小写统一 casefold——后续判定用）。

    语义：roots = 信任工作区（加入路径 = 信任）——fs:** 规则展开为各根
    通配——根外 = 未命中（模式兜底——ask_all 下审批——codex 语义）。
    """
    entries = entries or [work_dir]
    roots = []
    for r in entries:
        try:
            full = os.path.realpath(os.path.join(work_dir, str(r)))
            roots.append(full)
        except (OSError, ValueError):
            continue
    # 去重（casefold——Windows 大小写不敏感）
    seen = set()
    uniq = []
    for r in roots:
        key = r.casefold() if os.name == "nt" else r
        if key not in seen:
            seen.add(key)
            uniq.append(r)
    return uniq or [os.path.realpath(work_dir)]


def _expand_fs_roots(rule: Rule, roots: list[str]) -> list[Rule]:
    """fs:** 规则展开（fs 资源编译语义——2026-08-26）。

    `fs:**`（根内通配）→ 每个信任根两条规则：`fs:<root>`（根自身——
    目录列举等场景）+ `fs:<root>/**`（fnmatch 的 `*` 匹配含路径分隔符的
    一切——天然递归）——根内任意深度命中、根外不匹配。其余规则原样返回。

    Args:
        rule: 待展开规则
        roots: 信任工作区根（realpath 归一化）

    Returns:
        展开后的规则列表（fs:** → 每根 2 条；其余 → [rule]）
    """
    if (rule.resource is not None and rule.resource.kind == "fs"
            and rule.resource.pattern == "**"):
        expanded: list[Rule] = []
        for r in roots:
            # 2026-09-10（实测修复）：此前只有 `<root>/**`——工作区根目录
            # 自身（file_read "."）不命中 → 区内却要求审批
            expanded.append(Rule(rule.action, Resource("fs", r), rule.effect))
            expanded.append(Rule(rule.action, Resource("fs", f"{r}{os.sep}**"),
                                 rule.effect))
        return expanded
    return [rule]


def load_permission_config(paths: Sequence[str | Path], *,
                           env: Mapping[str, str] | None = None,
                           missing: str = "warn",
                           typed: Mapping[str, str] | None = None) -> dict:
    """permissions 配置显式路径加载 + 键级合并 + 统一 env 解析。

    合并顺序（deep_merge——后者覆盖前者同名键）：按传入顺序，后者优先。
    无向上扫描（所见即所得）。数组键（rules/roots/deny）为覆盖语义
    （层级覆盖——非追加）。单层解析失败跳过（防御——不阻断）。
    **合并后**统一走 `resolve_env_tree`（env 由产品传入有效映射；missing
    默认 warn；typed 仅 env-origin 已知字段）。

    产品两级路径（用户级/本地级）由 product.orch.approval 组装
    传入——平台不发现任何默认路径。
    """
    merged: dict = {}
    for raw in paths or []:
        path = Path(raw)
        if not path.exists():
            continue
        # B2（2026-10-16）：改用同层 `load_toml`——**错误策略单源**（它已是
        # "失败可见 + 返回空 dict"；与下方运行时规则处同一实现）。此前两处各写
        # 一遍 tomllib + 各自的 except/warn。该层解析失败 ⇒ 合并空 dict
        # = **跳过该层**（语义不变；告警由 load_toml 给出，含路径）。
        # 教训保留：permissions.toml 手写转义错误会让 [approval] 静默失效
        # （退回最小语义全放行）——所以"失败可见"这条不能丢。
        merged = deep_merge(merged, load_toml(path))
    if not merged:
        return merged
    from deeparche.orch.providers import resolve_env_tree
    resolved = resolve_env_tree(
        merged, where="[permissions]", env=env, missing=missing, typed=typed)
    return resolved if isinstance(resolved, dict) else merged


def build_rules(work_dir: str, *,
                require_approval: bool | None = None,
                extra_rules: list[Rule] | None = None,
                permission_paths: Sequence[str | Path] | None = None,
                workspace_roots: Sequence[str] | None = None,
                env: Mapping[str, str] | None = None,
                missing: str = "warn",
                typed: Mapping[str, str] | None = None) -> dict:
    """构建**单一 ordered Rule 列表**（DEC-000080）。

    只读一个 `[permissions]`：
    - rules_mode=extend（默认）+ 无 rules -> DEFAULT_PERMISSION_RULES
    - rules_mode=replace + 无 rules -> []
    - rules_mode=extend + rules -> 默认 pack + 用户 rules
    - rules_mode=replace + rules -> 仅用户 rules

    只读当前 [permissions]；旧权限节不存在，不做识别/告警。
    无独立 global_deny 层；规则顺序不是安全优先级（资源级裁决见 core）。
    """
    cfg = load_permission_config(permission_paths or [], env=env,
                                 missing=missing, typed=typed)
    permissions_cfg = cfg.get("permissions") or {}
    if not isinstance(permissions_cfg, dict):
        raise ValueError("[permissions] 必须是表")
    mode = str(permissions_cfg.get("rules_mode", "extend")
               or "extend").strip().lower()
    if mode not in ("extend", "replace"):
        raise ValueError(
            f"[permissions].rules_mode 只能是 extend | replace，实际 {mode!r}")
    unobservable = str(permissions_cfg.get("unobservable", "continue")
                       or "continue").strip().lower()
    if unobservable not in ("continue", "approval", "deny"):
        raise ValueError(
            "[permissions].unobservable 只能是 continue | approval | deny，"
            f"实际 {unobservable!r}")
    user_entries = permissions_cfg.get("rules")
    if user_entries is None:
        user_rules: list[Rule] = []
    elif not isinstance(user_entries, (list, tuple)):
        raise ValueError("[permissions].rules 必须是数组")
    else:
        user_rules = _compile_rules(list(user_entries),
                                    where="[permissions].rules")

    approval_cfg = cfg.get("approval") or {}
    final_approval = require_approval
    if final_approval is None:
        if not isinstance(approval_cfg, dict):
            raise ValueError("[权限] [approval] 必须是表（table）")
        raw_confirmation = approval_cfg.get("tool_confirmation", False)
        if not isinstance(raw_confirmation, bool):
            raise ValueError(
                "[权限] [approval].tool_confirmation 期望 true/false，"
                f"实际 {raw_confirmation!r}")
        final_approval = raw_confirmation

    roots = _normalize_roots(work_dir, list(workspace_roots) if workspace_roots else None)
    default_rules = list(DEFAULT_PERMISSION_RULES) if mode == "extend" else []
    rules: list[Rule] = []
    for raw in [*default_rules, *user_rules]:
        rules.extend(_expand_fs_roots(raw, roots))
    rules.extend(extra_rules or [])
    return {
        "rules": rules,
        "require_approval": final_approval,
        "unobservable": unobservable,
        "roots": roots,
    }


# ============================================================
# 策略闭包（make_checker——注入 loop.safety_checker）
# ============================================================

def _is_external_path(path: str, work_dir: str, roots: list[str]) -> bool:
    """路径是否在信任工作区外（2026-08-26 多根化——roots 任一内 = 工作区内）。

    realpath 前缀判定——Windows 大小写不敏感（casefold）。

    Args:
        path: 待判定路径（fs 资源值——可能相对 work_dir）
        work_dir: 工作目录（相对路径基准）
        roots: 信任工作区根（_normalize_roots 归一化）

    Returns:
        True = 工作区外（不在任何信任根内）
    """
    if not work_dir or not path or not roots:
        return False
    try:
        full = os.path.realpath(os.path.join(work_dir, path))
        full_key = full.casefold() if os.name == "nt" else full
        for root in roots:
            r_key = root.casefold() if os.name == "nt" else root
            if full_key == r_key or full_key.startswith(r_key + os.sep.lower()):
                return False
        return True
    except (OSError, ValueError):
        return False


def make_checker(work_dir: str, *,
                 require_approval: bool | None = None,
                 extra_rules: list[Rule] | None = None,
                 permission_paths: Sequence[str | Path] | None = None,
                 workspace_roots: Sequence[str] | None = None,
                 command_evaluator: Callable[[str, str], Any] | None = None,
                 rules: Sequence[Rule] | None = None,
                 require_approval_value: bool | None = None,
                 env: Mapping[str, str] | None = None,
                 missing: str = "warn",
                 typed: Mapping[str, str] | None = None) -> Callable:
    """策略闭包（编排注入 loop.safety_checker——loop 零权限知识）。

    checker(tool_name, resources) -> (decision: "allow"|"deny"|"ask", reason)

    决策：
    - 规则匹配（core.evaluate——资源级：同资源 deny > allow；
      跨资源 deny > ask > allow）→ allow/deny/未命中
      （fs:** 已展开为信任根通配——根内命中/根外未命中）
    - fs 越界（编排检查——策略输入——弹窗显示"工作区外"）→
      require_approval ? ask : allow
    - 未命中 → require_approval ? ask : allow（未命中策略在编排——用户定稿）

    平台零约定：permission_paths 显式传入（None = 不加载配置层）。
    产品路径发现见 product.orch.approval。
    """
    cfg = build_rules(work_dir,
                      require_approval=require_approval,
                      extra_rules=extra_rules,
                      permission_paths=permission_paths,
                      workspace_roots=workspace_roots,
                      env=env, missing=missing, typed=typed)
    rules = tuple(cfg["rules"] if rules is None else rules)
    need_approval = (cfg["require_approval"]
                     if require_approval_value is None
                     else require_approval_value)
    unobservable = cfg["unobservable"]
    roots = cfg["roots"]

    def checker(action: str, resources: list[Resource]) -> tuple[str, str]:
        # fs 资源值归一化（2026-08-26——8.3 短路径 → 长路径——Windows
        # 常态（Windows 8.3 短路径与长路径文本不一致导致 fnmatch 不匹配——
        # 实测暴露）——相对路径 join work_dir——规则展开的根是长路径）
        norm = []
        for r in resources:
            if r.kind == "fs":
                # 词法归一先于 realpath；`/dev/...` 是设备资源，不做
                # work_dir join/realpath（Windows 上会被映射到 C:\dev）。
                lexical = normalize_fs_path(r.pattern, base_dir=work_dir)
                if lexical.startswith("/dev/"):
                    norm.append(Resource("fs", lexical))
                    continue
                try:
                    norm.append(Resource(
                        "fs", os.path.realpath(os.path.join(work_dir, lexical))))
                except (OSError, ValueError):
                    norm.append(Resource("fs", lexical))
            else:
                norm.append(r)
        # 命令面语义策略（parser 由产品层注入；默认集/用户 cmd deny 同源）。
        # 解析失败/未知结构 → ask；有审批面时弹审批，无审批面时可见告警后
        # 继续既有规则链（不静默 deny/allow）。
        if command_evaluator is not None and action in ("shell_execute", "process_start"):
            for r in norm:
                if r.kind != "cmd":
                    continue
                try:
                    verdict = command_evaluator(action, r.pattern)
                except Exception as exc:  # noqa: BLE001 —— parser 不可见
                    reason = f"命令解析器不可用：{exc}"
                    return ("ask" if need_approval else "deny"), reason
                if verdict is None:
                    continue
                effect = getattr(verdict, "effect", "none")
                reason = str(getattr(verdict, "reason", "") or "")
                if effect == "deny":
                    return "deny", f"命令拒绝：{reason}"
                if effect == "unobservable":
                    status = str(getattr(verdict, "observation", "")
                                 or "unobservable")
                    if unobservable == "deny":
                        return "deny", (
                            f"命令不可完整观察（unobservable=deny，{status}）："
                            f"{reason}")
                    if unobservable == "approval":
                        return ("ask" if need_approval else "deny",
                                f"命令不可完整观察（unobservable=approval，"
                                f"{status}）：{reason}")
                    # continue：不特例放行；visible resources + raw 走正常规则/
                    # 未命中/审批链。原 `norm` 是工具参数资源（含 raw cmd）。
                    visible = list(getattr(verdict, "resources", ()) or ())
                    if visible:
                        norm = visible + [r for r in norm if r not in visible]
                    continue

        decision = evaluate(action, norm, rules=rules)
        if decision is not None:
            return decision, ("资源拒绝" if decision == "deny" else "规则允许")
        # fs 越界（策略输入——工作区外路径——弹窗可显示）
        for r in norm:
            if r.kind == "fs" and _is_external_path(r.pattern, work_dir, roots):
                return ("ask" if need_approval else "allow"), "工作区外路径"
        # 未命中 → 未命中策略（编排）
        return ("ask" if need_approval else "allow"), \
               ("需要审批" if need_approval else "默认放行")

    return checker


# ============================================================
# 审计（决策记录——只写——查询后续）
# ============================================================

def write_audit_line(audit_path: str | Path, line: str) -> None:
    """审计日志单写者（2026-09-10——审批与 auth 共用同一落盘与容错）。

    落盘路径显式传入（平台零约定——产品传本地级目录下审计文件路径）。
    审计失败不阻断对话（warn 暴露——不静默掩盖）。
    """
    try:
        path = Path(audit_path)
        os.makedirs(path.parent, exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            f.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {line}\n")
    except OSError as exc:
        warnings.warn(f"[审计] 日志写入失败: {exc}", RuntimeWarning)


def log_audit(tool_name: str, decision: str, summary: str,
              approver: str = "user", *, audit_path: str | Path,
              session_id: str = "", request_id: str = "",
              actor: str = "", root_session_id: str = "",
              lineage: list[str] | tuple[str, ...] = ()) -> None:
    """审批审计——时间/工具/决策/摘要/审批人 + session/request/actor。

    S3：可选 root/origin/lineage；origin 即 `session_id`（审计可回答
    子代理树里"root 是谁、origin 在哪条 lineage"）。
    """
    _tail = f" | session: {session_id} | request: {request_id}"
    if actor:
        _tail += f" | actor: {actor}"
    if root_session_id:
        _tail += f" | root: {root_session_id}"
    if lineage:
        _tail += f" | lineage: {' > '.join(str(x) for x in lineage)}"
    write_audit_line(
        audit_path,
        f"{tool_name} → {decision} | {summary} | 审批人: {approver}{_tail}")


def log_auth(target: str, provider_id: str, key_env: str, *,
             mode: str = "new",
             audit_path: str | Path) -> None:
    """auth 写入审计（2026-09-10 并入单写者——不含密钥值）。"""
    write_audit_line(
        audit_path,
        f"auth 写入 | target={target} provider={provider_id} key_env={key_env} "
        f"mode={mode}")
