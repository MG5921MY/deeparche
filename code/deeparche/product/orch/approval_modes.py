"""审批模式单源（2026-09-29——`/approval` 命令 + 三端接线）。

背景（用户实测）：权限侧早已具备三种审批形态，但 **CLI 与展示面都没有接线**——
用户无法用统一命令切换，只能改配置文件。本模块是**模式的唯一词汇与状态源**：

| 模式 | 语义 | 配置等价 |
|---|---|---|
| `full` | 完全权限（**不审批**——未命中规则直接放行） | `[approval].tool_confirmation = false` |
| `reviewer` | 模型自动审批（仅"未命中规则的 ask"交给 reviewer 判定） | `[approval].tool_confirmation = true` + reviewer enabled |
| `manual` | 人工审批（未命中规则的 ask 交给用户确认） | `[approval].tool_confirmation = true` + reviewer disabled |

**边界（DEC-000129）**：以上模式与 `[approval].tool_confirmation` 只控制**工具权限审批**；
命令确认（`/sessions delete`、`/sessions revert`、`/new`、`/agent` 等）不因
`full` / `tool_confirmation=false` 关闭——仍按 presenter 路由（非 TTY auto -> bus，可由
`/decide` 作答）。`full` 不等于所有确认自动 allow。

设计要点（为什么是"覆盖表"而不是"替换 checker"）：

- **会话级覆盖，按 work_dir 生效**：CLI 一个进程一个会话；服务面一个进程多会话——
  粒度与 `make_checker(work_dir)` 的粒度**一致**（本来就是按目录建规则）。
- **调用时读取**（不是构造时决定）：loop 在 resume/新回合可能被重建，
  若靠"替换 loop.safety_checker"就会在重建后失效；覆盖表则天然穿透。
- **写回配置来源层**：`/approval <模式>` 会持久化到当前生效的
  `permissions.toml` + `deeparche.toml`（读写同址；命令输出列出实际文件），
  同时更新本次运行覆盖；`/approval presenter` 仍是会话级展示方选择。
- **`full` 的实测语义（2026-09-29 定标）**：走 `require_approval=False` 的规则链——
  **未命中 → 放行；显式 `deny` 规则仍然拒绝**（完全权限 = 不弹审批，**不是**拆护栏）。
  实测（`.tmp/src8895/probe_approval_rules.py`）：`[permissions].rules` 的 deny 在
  `need=False` 下仍返回 `deny` ✓；`echo hi`（未命中）返回 `allow` ✓。
  ⚠️ 同一探针的教训（**规则写法**）：只有 `[permissions].rules` 会被加载；
  `[global]`/`[profiles]` 已移除；全局规则写 action="*" 的 Rule
  ——旧节不会读取，规则必须写在 `[permissions].rules`；见
  `.tasks/EXPERIENCE/权限规则写法定标-20260929.md`。

路径单一：CLI 交互 / CLI `--exec "/approval mode reviewer"` / 服务面命令入口与
`POST /api/command` 全部经**同一个命令注册表**到达本模块——没有第二套实现。
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

# 模式词汇（单源——命令、文档、测试都引用这里）
MODE_FULL = "full"
MODE_REVIEWER = "reviewer"
MODE_MANUAL = "manual"
MODES: tuple[str, ...] = (MODE_FULL, MODE_REVIEWER, MODE_MANUAL)

# 别名（用户口语/旧称 → 规范模式）——只做输入归一，不新增模式
_ALIASES = {
    "full": MODE_FULL, "off": MODE_FULL, "none": MODE_FULL, "no": MODE_FULL,
    "nocheck": MODE_FULL, "完全权限": MODE_FULL, "不审批": MODE_FULL,
    "reviewer": MODE_REVIEWER, "auto": MODE_REVIEWER, "model": MODE_REVIEWER,
    "自动": MODE_REVIEWER,
    "manual": MODE_MANUAL, "human": MODE_MANUAL, "ask": MODE_MANUAL,
    "人工": MODE_MANUAL,
}

_MODE_LABEL = {
    MODE_FULL: "完全权限（工具审批关闭）",
    MODE_REVIEWER: "reviewer（模型自动审批）",
    MODE_MANUAL: "人工审批",
}

# 覆盖表：path-key → mode（进程内；`clear` 即恢复配置文件语义）
_OVERRIDES: dict[str, str] = {}


def _key(work_dir: str | os.PathLike[str]) -> str:
    """覆盖表键（Windows 大小写不敏感——与注册表 key 同规矩）。"""
    p = os.path.realpath(str(work_dir or "."))
    return p.casefold() if os.name == "nt" else p


def normalize(arg: str) -> str:
    """输入归一（别名 → 规范模式）。未知取值 → ValueError（fail-visible）。

    Raises:
        ValueError: 取值不在模式集（错误信息列出可选值——教学友好）
    """
    token = str(arg or "").strip().lower()
    mode = _ALIASES.get(token, token)
    if mode not in MODES:
        raise ValueError(
            f"未知审批模式 {arg!r}——可选：{' | '.join(MODES)}"
            f"（{MODE_FULL}=工具审批关闭 · {MODE_REVIEWER}=模型自动 · "
            f"{MODE_MANUAL}=人工）"
            f"，或 status 查看 / config 恢复配置语义")
    return mode


def label(mode: str) -> str:
    """模式中文标签（展示单源）。"""
    return _MODE_LABEL.get(mode, mode)


def set_mode(work_dir: str | os.PathLike[str], mode: str) -> None:
    """设置会话级覆盖（mode 须已归一——调用方走 normalize）。"""
    _OVERRIDES[_key(work_dir)] = mode


def clear_mode(work_dir: str | os.PathLike[str]) -> None:
    """清除覆盖（回到配置文件语义）。"""
    _OVERRIDES.pop(_key(work_dir), None)


def get_mode(work_dir: str | os.PathLike[str]) -> str | None:
    """当前覆盖（None = 未覆盖——按配置文件）。**决策闭包调用时读本函数**。"""
    return _OVERRIDES.get(_key(work_dir))


def config_mode(work_dir: str | os.PathLike[str], *,
                include_user: bool = True,
                provider: str | None = None) -> str:
    """由配置文件推导模式（无覆盖时的生效值——用于 status 展示）。

    `provider` = 当前对话供应商：reviewer 未显式配置 provider 时**继承**它
    （否则落盘后被读成 manual——实测过的"写盘成功但回读不同步"缺陷）。
    """
    from deeparche.product.orch.approval import tool_confirmation_enabled

    if not tool_confirmation_enabled(str(work_dir or "."),
                                     include_user=include_user):
        return MODE_FULL
    try:
        from deeparche.product.orch.reviewer import ApprovalReviewer
        rev = ApprovalReviewer.from_config(
            str(work_dir or "."), include_user=include_user,
            fallback_provider=str(provider or ""))
    except Exception:                     # noqa: BLE001 —— 配置非法时不阻断 status 展示
        rev = None
    return MODE_REVIEWER if rev is not None else MODE_MANUAL


def effective_mode(work_dir: str | os.PathLike[str], *,
                   include_user: bool = True,
                   provider: str | None = None) -> str:
    """生效模式 = 覆盖 ?? 配置推导（reviewer 继承同规则）。"""
    return (get_mode(work_dir)
            or config_mode(work_dir, include_user=include_user, provider=provider))


def session_policy(work_dir: str | os.PathLike[str], *,
                   include_user: bool = True,
                   provider: str | None = None) -> tuple[str | None, str]:
    """会话策略 + 来源（P7.7 子代理继承的显式输入）。

    Returns: (effective_mode | None, "override"|"config"|"unknown")
    配置异常 ⇒ (None, "unknown")，由子 checker fail-closed 成 ask。
    """
    try:
        override = get_mode(work_dir)
        if override:
            return override, "override"
        return (config_mode(work_dir, include_user=include_user,
                            provider=provider), "config")
    except Exception:  # noqa: BLE001 —— 未知策略必须 fail-closed
        return None, "unknown"


# 严格度：full < reviewer < manual；unknown = manual
_STRICTNESS = {MODE_FULL: 0, MODE_REVIEWER: 1, MODE_MANUAL: 2}


def strictness(mode: str | None) -> int:
    """审批模式严格度（unknown/空 = manual）。"""
    return _STRICTNESS.get(str(mode or ""), _STRICTNESS[MODE_MANUAL])


def combine_policy(parent_mode: str | None, parent_source: str,
                   child_mode: str | None,
                   child_source: str) -> tuple[str, str]:
    """父/子策略严格度上界 + 胜出来源。

    Returns: (effective_mode, source)
    source ∈ {parent_override,parent_config,child_override,child_config,unknown}
    - 任何 unknown/缺失 → manual（unknown）
    - 子只能更严格；父 manual 不会被 child full 放宽
    """
    p_mode = parent_mode if parent_mode in MODES else None
    c_mode = child_mode if child_mode in MODES else None
    p_src = parent_source if p_mode is not None else "unknown"
    c_src = child_source if c_mode is not None else "unknown"
    p_score = strictness(p_mode)
    c_score = strictness(c_mode)
    if c_score > p_score:
        mode, src = c_mode or MODE_MANUAL, c_src
        return mode, f"child_{src}" if src != "unknown" else "unknown"
    mode, src = p_mode or MODE_MANUAL, p_src
    return mode, f"parent_{src}" if src != "unknown" else "unknown"


def policy_snapshot(parent_wd: str | os.PathLike[str],
                    child_wd: str | os.PathLike[str] = "", *,
                    include_user: bool = True,
                    provider: str | None = None) -> dict:
    """父/子实时策略快照（审计与 checker 共用）。"""
    pm, ps = session_policy(parent_wd, include_user=include_user,
                            provider=provider)
    if child_wd and str(child_wd) != str(parent_wd):
        cm, cs = session_policy(child_wd, include_user=include_user,
                                provider=provider)
    else:
        cm, cs = pm, ps
    eff, src = combine_policy(pm, ps, cm, cs)
    return {
        "effective_mode": eff, "approval_source": src,
        "policy_parent_mode": pm or "", "policy_parent_source": ps,
        "policy_child_mode": cm or "", "policy_child_source": cs,
    }


def _targets(work_dir: str | os.PathLike[str], *,
             include_user: bool = True) -> tuple[str, str]:
    """两个域真源的**读写同址**路径（(permissions.toml, deeparche.toml)）。

    两者都落在**配置来源层的工作区**（`resolve_config_source`）——不再固定写项目
    本地级：固定写本地级正是本轮要根治的缺陷（"加载的是用户全局配置，命令却向项目
    `.deeparche/` 新建 `permissions.toml`"），也是闭环自破坏的起手（那个自建的小
    文件下次会成为来源、遮蔽用户级配置 ⇒ 误判"未配置供应商"）。

    为什么写**来源层**：写入必须**读得回来**（否则"设了不生效"）。
    """
    from deeparche.product.orch.config import (
        config_write_target,
        permission_write_target,
    )
    proj = str(work_dir or ".")
    return (str(permission_write_target(proj, include_user=include_user)),
            str(config_write_target(proj, include_user=include_user)))


def persist_plan(work_dir: str | os.PathLike[str],
                 mode: str, *, include_user: bool = True,
                 ) -> list[tuple[str, str, str, bool]]:
    """模式 → 写盘清单 `[(path, section, key, value), …]`（**顺序即安全性**）。

    规格 = 上面模式表的机械化：
    - `full`：只写 `[approval] tool_confirmation=false`（**不碰** reviewer 键：
      `tool_confirmation=false` 已短路，reviewer 保持用户原样）；
    - `manual` / `reviewer`：**必须成对写** reviewer 键——两者差别只在该键，
      漏写会让配置"残留旧值"，切换以更隐蔽的形态复发。
    写入顺序 = **先 reviewer 键、后 approval 键**（中间态偏保守：先关 reviewer
    不会误开自动审批）。
    """
    m = normalize(mode)
    perms, prod = _targets(work_dir, include_user=include_user)
    if m == MODE_FULL:
        return [(perms, "approval", "tool_confirmation", False)]
    if m == MODE_MANUAL:
        return [(prod, "model_calls.reviewer", "enabled", False),
                (perms, "approval", "tool_confirmation", True)]
    return [(prod, "model_calls.reviewer", "enabled", True),
            (perms, "approval", "tool_confirmation", True)]


def reviewer_precheck(work_dir: str | os.PathLike[str], *,
                      include_user: bool = True,
                      provider: str | None = None) -> str | None:
    """reviewer 落盘**硬前置**：预校验不可解析 → 返回原因（拒写）。

    语义（用户 2026-09-30 确认）：
    - `[model_calls.reviewer].provider` **只用于指定别的运营商**；
    - 未填 → **继承当前对话供应商**（`provider` 参数 = 运行时活动供应商，
      与装配共用**同一条服务层规则**（`SystemModelCallService`
      `fallback_provider`）——单一语义，无第二套白名单）；
    - 只有"显式配置了不存在的供应商"或"既无配置也无会话供应商"才拒绝
      （fail-visible：避免把 enabled=true 落盘后下次装配直接崩）。
    """
    try:
        from deeparche.product.orch.model_calls.service import (
            SystemModelCallService,
        )
        svc = SystemModelCallService(
            str(work_dir or "."), overrides={"reviewer": {"enabled": True}},
            # **最弱层**继承：显式 [model_calls.reviewer].provider 仍优先
            fallback_provider=str(provider or ""))
        svc.validate("reviewer")
        return None
    except Exception as exc:              # noqa: BLE001 —— 任何异常都视为"不可用"
        return f"{type(exc).__name__}: {exc}"[:300]


def persist_mode(work_dir: str | os.PathLike[str], mode: str, *,
                 include_user: bool = True,
                 provider: str | None = None) -> dict[str, Any]:
    """把模式**落盘**到来源层域真源，并**回读校验**（不信"写完了"）。

    返回：`{mode, written, verified, readback}`——`verified=False` 表示有其它键
    压过了我们写的值（回读值与目标不符），调用方须**可见报错**而非静默。
    """
    from deeparche.product.orch.config_manager import ConfigManager

    m = normalize(mode)
    if m == MODE_REVIEWER:
        reason = reviewer_precheck(work_dir, include_user=include_user,
                                   provider=provider)
        if reason:
            raise ValueError(
                "reviewer 不可用，拒绝落盘（否则下次装配会失败）：" + reason)
    written: list[str] = []
    for path, section, key, value in persist_plan(work_dir, m,
                                                  include_user=include_user):
        # 写前硬校验（防同类事故：`None`/空路径曾让内容写进名为 "None" 的文件）
        if not path or str(path).strip().lower() in ("none", "null", ""):
            raise ValueError(f"落盘目标路径非法（{path!r}）——拒绝写入")
        kind = ("permissions" if Path(path).name == "permissions.toml"
                else "deeparche")
        new_mode = 0o644 if kind == "permissions" else 0o600
        ConfigManager(path, kind=kind, new_mode=new_mode).write_sections(
            {section: {key: value}}, readback=False)
        written.append(f"{path} → [{section}] {key} = "
                       + ("true" if value else "false"))
    got = config_mode(work_dir, include_user=include_user,
                                           provider=provider)
    return {"mode": m, "written": written, "readback": got,
            "verified": got == m}


def status(work_dir: str | os.PathLike[str], *,
           provider: str | None = None,
           include_user: bool = True,
           probe_reviewer: bool = False) -> dict[str, Any]:
    """状态投影（服务面/CLI 共用的**词汇与来源单源**）。

    `probe_reviewer=True` 时额外做 provider 预校验（较贵——只在需要展示
    "reviewer 是否可用"时开；`/api/state` 走默认 False，保持状态面轻量）。
    """
    from deeparche.product.orch.approval import tool_confirmation_enabled

    wd = str(work_dir or ".")
    ov = get_mode(wd)
    # provider 感知（2026-09-30）：reviewer 未配 provider 时继承当前对话供应商，
    # 否则这里会判成 manual → `persisted=False`（落盘了却显示未落盘，实测踩到）
    cfg = config_mode(wd, include_user=include_user, provider=provider)
    eff = ov or cfg
    perms, prod = _targets(wd, include_user=include_user)
    out: dict[str, Any] = {
        "mode": eff,
        "label": label(eff),
        "config_mode": cfg,
        "override": ov,
        "source": "override" if ov else "config",
        "options": list(MODES),
        "labels": {m: label(m) for m in MODES},
        "config_file": perms,
        "reviewer_file": prod,
        # 工具权限审批开关（[approval] tool_confirmation 的真实值——不是推导）
        "tool_confirmation": tool_confirmation_enabled(
            wd, include_user=include_user),
        # 配置与生效一致 = 已落盘（否则说明只活在进程内/被覆盖）
        "persisted": cfg == eff,
    }
    if probe_reviewer:
        reason = reviewer_precheck(wd, include_user=include_user,
                                  provider=provider)
        out["reviewer_ok"] = reason is None
        out["reviewer_reason"] = reason
    return out


def describe(work_dir: str | os.PathLike[str], *,
             include_user: bool = True) -> str:
    """status 文本（当前模式 + 来源 + 落盘状态 + 可选值——单源渲染）。"""
    st = status(work_dir, include_user=include_user)
    src = ("会话覆盖（/approval 设置；本次运行 + 配置来源层写回）"
           if st["override"] else "配置文件")
    persisted = ("已落盘（与配置文件一致）" if st["persisted"]
                 else "**未落盘**（仅本次运行有效）")
    return "\n".join([
        f"审批模式：{st['label']}  [{st['mode']}]",
        f"来源：{src} · {persisted}",
        f"工具权限审批：{'开启' if st['tool_confirmation'] else '关闭'}"
        f"（[approval] tool_confirmation="
        f"{'true' if st['tool_confirmation'] else 'false'}）",
        f"配置文件：{st['config_file']}（[approval] tool_confirmation）",
        f"          {st['reviewer_file']}（[model_calls.reviewer] enabled）",
        f"工作区：{os.path.realpath(str(work_dir or '.'))}",
        f"可选：{' | '.join(MODES)} ｜ status ｜ reset"
        + "（full=工具审批关闭（命令确认不变） · reviewer 模型自动 · "
        + "manual 人工）",
        "提示：`/approval mode <模式>` 会**写入上面两个工作区文件**"
        + "（配置来源层；读写同址 ⇒ 重启后仍然生效）；`mode reset` 恢复配置语义。",
    ])


def _reset_for_tests() -> None:
    """测试用：清空覆盖表（不对外承诺——仅测试隔离）。"""
    _OVERRIDES.clear()


def override_snapshot() -> dict[str, Any]:
    """覆盖表快照（诊断/测试用——只读副本）。"""
    return dict(_OVERRIDES)
