"""
CLI 审批与确认对话框（B3 2026-09-12——自 cli/main.py 拆出）。

职责：审批三键弹窗（approve/deny/remember）与通用 y/N 确认（/sessions revert 等）、
confirm_request 参数提取。非交互恒安全拒绝（绝不 input() 回退）。
"""

from __future__ import annotations

import json

from deeparche.core.types import parse_tool_arguments
import os
import sys
import threading
import time
from typing import Any

from deeparche.product.cli.colors import DIM, RESET, YELLOW

#: 审批类别（与 `ApprovalRequestSpec.kind` 公共取值一致；CLI 不持有业务常量）。
_KIND_TOOL = "tool"
_KIND_COMMAND = "command"


def _presenters_mod():
    """审批展示方单源模块（延迟 import——展示面只读）。"""
    from deeparche.product.orch import approval_presenters as _presenters
    return _presenters


def _format_approval_args(arguments) -> str:
    """审批弹窗参数可读化：JSON 字符串 → 原文显示（修复双转义显示问题）。

    对 shell_execute 显示命令原文（如 del ".测试"），
    对 file 工具显示 path，其他显示 JSON 摘要。

    参数：
        arguments: 工具参数（dict 或 JSON 字符串）

    返回：
        可读文本
    """
    if isinstance(arguments, str):
        try:
            arguments = parse_tool_arguments(arguments)
        except json.JSONDecodeError:
            return arguments[:200]
    if not isinstance(arguments, dict):
        return str(arguments)[:200]
    if "command" in arguments:
        return f"command: {arguments['command']}"
    if "path" in arguments:
        return f"path: {arguments['path']}"
    return json.dumps(arguments, ensure_ascii=False)[:200]

def _letter_keybindings(letters: dict[str, Any]) -> Any:
    """字母快捷键（兑现按钮标签里的 `(y)`/`(n)`/`(a)`——2026-10-12）。

    为什么需要：`prompt_toolkit.button_dialog` 的按钮标签**只是显示文本**——
    上游 `_create_app` 只绑 `tab`/`s-tab` 移焦点（其余走 `load_key_bindings()`：
    方向键 + `Enter`/`Space` 触发；见 `shortcuts/dialogs.py:314-326`），
    `button_dialog` 签名亦无 key_bindings 参数 ⇒ 标签里的字母**此前不生效**
    （实测：按 `n` 仍落 `approve`，审计可证）。本函数按标签兑现：字母直接返回
    对应 value（**大小写均可**）。

    Args:
        letters: 字母 → 按钮 value 的映射（如 `{"y": "approve", "n": "deny"}`）
    """
    from prompt_toolkit.key_binding import KeyBindings

    kb = KeyBindings()
    for letter, value in (letters or {}).items():
        def _handler(event: Any, _v: Any = value) -> None:
            event.app.exit(result=_v)
        for variant in (letter, letter.upper()):
            kb.add(variant)(_handler)
    return kb


def _build_button_dialog(title: str, text: str, buttons: list,
                         letters: dict[str, Any]) -> Any:
    """构造**带字母快捷键**的 button_dialog（单源——审批三键与通用确认共用）。

    绑定只挂在这个模态 Application 上 ⇒ 字母键不外泄到 REPL 输入；dialog 内
    无文本输入控件 ⇒ 与字母无冲突（不需要 eager）。
    """
    from prompt_toolkit.key_binding.key_bindings import merge_key_bindings
    from prompt_toolkit.shortcuts.dialogs import button_dialog

    app = button_dialog(title=title, text=text, buttons=buttons)
    merged = [b for b in (app.key_bindings, _letter_keybindings(letters))
              if b is not None]
    app.key_bindings = merge_key_bindings(merged)
    return app


def _run_dialog_cancellable(app: Any, cancel_event: Any = None) -> Any:
    """运行 prompt_toolkit 弹窗；cancel_event 置位时经 event loop 退出为 deny。"""
    if cancel_event is None:
        return app.run()
    done = threading.Event()

    def _watch() -> None:
        deadline = time.monotonic() + 5.0
        while not done.is_set():
            if not cancel_event.wait(0.05):
                continue
            while not done.is_set() and time.monotonic() < deadline:
                loop = getattr(app, "loop", None)
                if loop is not None:
                    try:
                        loop.call_soon_threadsafe(app.exit, "deny")
                    except Exception:                 # noqa: BLE001
                        pass
                    return
                done.wait(0.01)
            return

    watcher = threading.Thread(target=_watch, daemon=True)
    watcher.start()
    try:
        return app.run()
    finally:
        done.set()


def _approval_dialog(tool_name: str, args_display: str, risk_line: str = "",
                     system_reason: str = "", model_reason: str = "",
                     source: str = "", cancel_event: Any = None) -> str:
    """安全审批交互弹窗（2026-08-03 修复——input() 挂死问题）。

    返回 "approve" | "deny" | "remember"（决策给 loop.resolve_confirm）。

    审批来源标注（2026-08-03 晚——区分主代理/子代理申请）：
    - source：申请方标识（"主代理" / "子代理 <id>"）；空 = 主代理（不标注）
    - 用户困惑点：子代理审批与主代理视觉相同——source 标注于标题与面板首行

    审批原因展示（来源区分，模型简述可选受控）：
    - system_reason：权限检查器判定的系统侧原因（orch/approval.make_checker
      ——可靠——label「系统判定」）
    - model_reason：模型提供的调用目的简述（可选——截断 ≤80 字；
      label「模型提供——仅供参考」——来源标注防误导决策）

    设计（交互选择模式，对齐 Kilo 权限系统）：
    - 统一 prompt_toolkit button_dialog（允许/拒绝/记住并允许 三键）
    - 非交互（管道/脚本）：安全拒绝（对齐子代理 confirm 默认语义）——绝不 input()
    - 弹窗异常：打印原因 + 安全拒绝（诊断可见）——绝不 input()
      （根因：input() 与 prompt_toolkit 控制台模式冲突会挂死且 Ctrl+C 无效，
       用户只能关闭窗口重开——任何路径不允许回退到 input()）

    架构（2026-09-10 收敛确认——两类原语 + 一个弹窗实现）：
    - 原语一 审批：回合内审批与子代理 pending 审批共用本函数
      （经 _approval_from_event 同一参数提取——主/子代理无第二实现）
    - 原语二 命令确认：_confirm_yn（/sessions revert、/agent 切换等显式动作）
    """
    # 交互判定：stdin 与 stdout 均须为 tty（prompt_toolkit 弹窗需要 stdout console——
    # 管道/重定向时 stdout 非 tty 会抛 "No Windows console found"）
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        print(f"{DIM}  非交互环境：已拒绝（自动化审批需配置审批策略——permissions.toml / require_approval）{RESET}")
        return "deny"
    try:
        # 注意：prompt_toolkit 3.0.x 的 message_dialog 无 buttons 参数
        # （签名仅 title/text/ok_text——曾导致弹窗异常回退 input 挂死）；
        # 三键选择用 button_dialog（run() 返回按钮 value）；字母快捷键见
        # `_build_button_dialog`（2026-10-12——标签里的 (y)/(n)/(a) 此前不生效）
        title = "安全审批" + (f"（{source}）" if source else "")
        lines = [f"申请方: {source}"] if source else []
        lines += [f"工具: {tool_name}", f"参数: {args_display}"]
        if risk_line:
            lines.append(f"风险: {risk_line}")
        if system_reason:
            lines.append(f"原因: {system_reason}（系统判定）")
        if model_reason:
            lines.append(f"简述: {model_reason}（模型提供——仅供参考）")
        app = _build_button_dialog(
            title,
            "\n".join(lines),
            [
                ("允许 (y)", "approve"),
                ("拒绝 (n)", "deny"),
                ("记住并允许 (a)", "remember"),
            ],
            {"y": "approve", "n": "deny", "a": "remember"},
        )
        result = _run_dialog_cancellable(app, cancel_event)
        return result if result in ("approve", "deny", "remember") else "deny"
    except (EOFError, KeyboardInterrupt):
        return "deny"
    except Exception as exc:
        # 弹窗不可用：安全拒绝 + 异常可见（便于定位——绝不回退 input 挂死）
        print(f"{DIM}  审批弹窗不可用（{exc}），已拒绝{RESET}")
        return "deny"


def _approval_service(service: Any = None, work_dir: str | None = None) -> Any:
    """审批 transport 服务（生产注入 active HarnessService；测试/独立调用自建）。

    只用于 `approval.publish/wait`——这些方法不依赖已打开会话，work_dir 级
    的 `FileApprovalBus` 就是单源 transport。
    """
    if service is not None:
        return service
    from deeparche.product.harness import HarnessService
    return HarnessService(work_dir or os.getcwd())


def _bus_approve(*, kind: str, tool_name: str, args_display: str, risk: str,
                 system_reason: str, model_reason: str,
                 work_dir: str | None, source: str,
                 session_id: str = "", call_id: str = "",
                 request_id: str = "", args_hash: str = "",
                 audit_here: bool = True, service: Any = None) -> str:
    """经**审批总线**等待外部主体作答（T3-P1；T3-P2 扩展；2026-10-17 两类共用）。

    调用方有两处，**同一条链路**（"路径单一"——不为第二类请求再造一条总线）：
    - 工具审批：`resolve_confirm_interactive` 的 bus 档（`kind=KIND_TOOL`）；
    - 命令确认：`_confirm_yn` 的 bus 档（`kind=KIND_COMMAND`）。
    差异只有**载荷与文案**（标题、可用作答词）——决策映射与审计**完全同源**。

    链路（与 TTY 弹窗**同一决策语义**，只是展示方式不同——用户裁定「新增一种
    审批展示方式」）：发布 `ApprovalRequest` → 打印**可见提示**（含 request_id 与
    作答命令）→ 取决策（**注册点优先**：`DACH_APPROVAL_AGENT` 声明决策 agent 时
    走 `AgentRelayPresenter`；无注册方 ⇒ 总线同步桥）→ 决策映射
    approve/deny/remember 回传（`timeout` ⇒ `deny`，安全默认不变）
    → `audited_decision`（**审计同源**；approver 由决策方身份单源映射，
    跨 agent 作答落 `agent:<id>`——T3-P2）。

    超时：**默认永不超时**（T3-P2 用户裁定 2026-10-10——审批是"等人/等别的 agent
    作答"，渠道能力矩阵单源：CLI 渠道"无限等（进程内——无超时语义）"）。
    超时语义只在**显式配置**处存在：`DACH_APPROVAL_TIMEOUT_S=<秒>`（未设/空/`0`
    = 无限等；>0 = 该秒数无应答即按安全默认 `deny`）——与渠道侧同一条路
    （同一 `ApprovalRequest.timeout_s` 字段 → 同一 `TIMEOUT` 枚举 → 同一审计）。
    永不超时不会挂死进程：取消/停机路径（Ctrl+C、`cancel_all_pending`）会拒绝
    未决审批解阻塞；子代理侧同理由 `policy.approval_timeout_s` 显式收窄。
    **命令确认适用同一口径**（2026-10-17 裁定 A：两类请求超时单源）——非 TTY
    批处理下无人作答会停在该命令上（Ctrl+C 可取消），与工具审批行为一致。
    """
    from types import SimpleNamespace

    from deeparche.product.harness import ApprovalRequestSpec

    try:
        raw_wait = os.environ.get("DACH_APPROVAL_TIMEOUT_S", "").strip()
        wait_s = float(raw_wait) if raw_wait else 0.0
    except ValueError:
        wait_s = 0.0
    wd = work_dir or os.getcwd()
    if kind == _KIND_TOOL and (not request_id or not args_hash):
        raise ValueError("工具审批必须复用 confirm_request 的 request_id/args_hash")
    svc = _approval_service(service, wd)
    # 发布/等待/审计全部经 harness 单源（transport 仍是 FileApprovalBus，
    # 由 harness 内部持有；CLI 不 import 审批业务模块/总线类）。
    ticket = svc.approval.publish(ApprovalRequestSpec(
        kind=kind, tool_name=tool_name or "",
        args_display=args_display or "", risk=risk or "",
        system_reason=system_reason or "", model_reason=model_reason or "",
        source=source or "main", session_id=str(session_id or ""),
        call_id=str(call_id or ""), request_id=str(request_id or ""),
        args_hash=str(args_hash or ""),
        timeout_s=(None if wait_s <= 0 else wait_s),
        default_on_timeout="deny"))
    # 展示**与 TTY 面板同构**（`render_request_lines` 单源——按 `kind` 分流：
    # 工具审批打"工具/参数/风险/原因"，命令确认只打"确认：<问句>"）。
    # 此前这里只打"需要审批（风险=空）"⇒ 决策方看不到参数与原因（实测反馈"少了原因"）。
    from deeparche.product.orch.approval_command import render_request_lines
    _is_cmd = kind == _KIND_COMMAND
    print(f"{YELLOW}  {'需要确认' if _is_cmd else '需要审批'}（非交互环境）{RESET}")
    _panel = SimpleNamespace(
        kind=ticket.kind, tool_name=ticket.tool_name,
        args_display=args_display or "", risk=risk or "",
        system_reason=system_reason or "", model_reason=model_reason or "",
        requester=ticket.requester, request_id=ticket.request_id,
        timeout_s=ticket.timeout_s)
    for _line in render_request_lines(_panel, indent="  "):
        print(f"{DIM}{_line}{RESET}")
    # 作答词提示按 `kind` 分流：命令确认无 `remember`（判据单源 `allows_remember`
    # 在 `/decide` 与 `decide_as_agent` 两处作答入口兜底）——不提示不可用的词。
    _words = "allow|deny" if _is_cmd else "allow|deny|remember"
    print(f"{DIM}  待批 id={ticket.request_id}——/pending 查看，"
          f"/decide {ticket.request_id} {_words} 作答"
          f"（{'无限等待' if ticket.timeout_s is None else str(int(ticket.timeout_s)) + 's 无应答即拒绝'}）{RESET}")
    if ticket.timeout_s is None:
        # 2026-10-20 用户裁定 C：批处理（`--exec` / 脚本）同样走总线 ⇒ 无人作答
        # 时会一直等。把"怎么给这个等待设上限"印在等待发生的地方，而不是要求
        # 用户去读文档——否则脚本卡住时看不出是自己没作答还是程序死了。
        print(f"{DIM}    无人作答会一直等；需要上限请设环境变量 "
              f"DACH_APPROVAL_TIMEOUT_S=<秒>（超时按拒绝处理）{RESET}")
    # 决策取回：注册点优先/总线同步桥由 harness wait 内部单源完成；
    # `audit_here=False` 用于已有 ApprovalPort/terminal 审计 owner 的路径
    # （旧 `_bus_approve(audit_here=False)` 同义，防双审计）。
    # `DACH_APPROVAL_AGENT`（可选）= 声明本条 ask 预期的**决策 agent 身份**；
    # 同源禁止（不得审自己的 ask）在展示方内按单源判据兜底。
    info = svc.approval.wait(
        ticket,
        agent_id=(os.environ.get("DACH_APPROVAL_AGENT") or "").strip(),
        audit=audit_here)
    # 状态保真：timeout/cancelled 不再降级为 deny；由 loop 的 ApprovalPort
    # 写唯一终态（本函数只返回决策词）。
    mapped = str(info.decision or "")
    _raw = str(info.raw_decision or mapped)
    print(f"{DIM}  总线结论：{_raw}（{info.decider}）→ {mapped}{RESET}")
    return mapped


def _confirm_yn(prompt_text: str, *, work_dir: str | None = None,
                command: str = "", args: str = "",
                service: Any = None) -> bool:
    """通用确认（是/否）——**命令确认原语**的展示实现。

    返回 True（是）/ False（否/取消/超时/任何非明确允许——**安全默认拒绝**）。
    用于 `/sessions revert`、`/sessions delete`、`/new`、`/agent*` 等显式确认动作。

    `command` / `args`（2026-10-17 工具/命令对齐）：**当前命令名与原始参数**，
    由 `CommandContext.confirm()` 从**分发点单源**补齐（handler 不手写）⇒ 命令
    确认的载荷与工具审批同构（工具 = 工具名 + 参数；命令 = 命令名 + 参数），
    决策方在 `/pending` / TTY 面板里看到的是同一种请求。

    **2026-10-17 接入展示方选档**（与工具审批**同一套**——`approval_presenters`，
    "路径单一"：不为命令确认另判一次环境）：
    - `auto`（缺省）：TTY ⇒ 本地面板；非 TTY ⇒ **总线**（`/pending` + `/decide`）；
    - `local`：只本地面板；非 TTY ⇒ **可见拒绝**（`local_unavailable` 原因 + 指路）；
    - `bus`：即使 TTY 也走总线（语义 = 把这条确认交给外部主体答）。

    改前这里是**硬判 `isatty()` 并在非 TTY 下直接拒绝**（无替代指引、不落审）⇒
    deeparche 被 CLI 当任务子代理拉起时，`/sessions revert` 一类命令**无人能批**（能力缺口，
    与工具审批在 T3-P1 收口前的状态同形）。

    `batch`（**已移除**，2026-10-20 用户裁定 C）：曾加过一个"`--exec` 批处理
    立即拒绝、不等待"的档，依据是"批处理没有决策方"。该前提不成立——批处理的
    执行序列里虽然没有 `/pending` + `/decide` 的回合，但**外部主体**（另一个
    终端、父代理）可以作答，实测发布到总线后面板会打印待批 id 与作答命令，
    外部 approve 后 0.06s 即继续执行。特判反而砍掉了一个可用能力，故删除；
    无人作答时的等待上限交给 `DACH_APPROVAL_TIMEOUT_S`（与工具审批同一开关）。

    超时口径与工具审批**单源**（`DACH_APPROVAL_TIMEOUT_S`；缺省无限等）——见
    `_bus_approve` 的说明。
    """
    wd = work_dir or os.getcwd()
    _presenters = _presenters_mod()
    _plan = _presenters.resolve(wd)
    _blocked = _presenters.local_unavailable(_plan)
    if _blocked is not None:
        print(f"{YELLOW}  {_blocked}{RESET}")
        # 显式声明 local 但环境不支持 ⇒ 可见拒绝（**不静默降级**为总线）
        return False
    if _plan.effective == _presenters.PRESENTER_BUS:
        _dec = _bus_approve(
            kind=_KIND_COMMAND, tool_name=command or "", args_display=args or "",
            risk="", system_reason=prompt_text or "", model_reason="",
            work_dir=wd, source="主代理", service=service)
        # 只有**明确 allow** 才为"是"：`deny`/`timeout`/任何异常路径 ⇒ 否
        # （命令确认无 `remember` 语义——`/decide` 已在作答入口拦住，此处兜底）
        return _dec == "approve"
    return _confirm_yn_local(prompt_text, work_dir=wd,
                             command=command, args=args, service=service)


def _confirm_yn_local(prompt_text: str, *, work_dir: str, command: str = "",
                      args: str = "", service: Any = None) -> bool:
    """本地确认（**面板 + 两键弹窗**——`local` 档的实现，与工具审批**同构**）。

    与 `resolve_confirm_interactive` 的 TTY 路径**结构对齐**（2026-10-17）：
    ① 打印**展示行单源**面板（`render_request_lines`——非手拼，与 `/pending` 投影
    同源）；② 弹窗；③ 落**审计单点**（`audited_decision`）。

    为什么要三步都对齐（改前只有第 ② 步）：
    - **面板**：TTY 下滚动回看要能看到"问了什么"；展示行单源是 C4（2026-10-16）
      已为工具审批建立的契约——命令确认绕过它就是**第二份渲染**（同 D03/D08 的
      教训：展示面必须单一实现）；
    - **审计**：工具审批 TTY 路径落审、飞书命令确认**两条分支都落审**
      （`feishu/inbound.py::_make_command_confirm`），唯 CLI 命令确认的 TTY 路径
      **不落审** ⇒ 同一类原语在 audit.log 里时有时无（下游按 decision 过滤会漏）。

    非交互/弹窗异常 ⇒ **安全拒绝**（绝不 `input()` 回退——见 `_approval_dialog`
    的挂死事故说明）。路由到此处时环境已由 `_confirm_yn` 判过 TTY；本函数仍保留
    判定作为**防御**（环境可能在路由与弹窗之间变化）。
    """
    # 交互判定：stdin 与 stdout 均须为 tty（弹窗需要 stdout console）
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        print(f"{DIM}  非交互环境：已默认拒绝{RESET}")
        return False
    from types import SimpleNamespace

    from deeparche.product.cli.colors import BOLD, RESET, YELLOW
    from deeparche.product.orch.approval_command import render_request_lines
    # 展示行单源（与 `/pending` 投影、工具审批面板**同一份渲染**）。
    # `include_identity=False`：本地面板不需要"申请方/id/等待上限"（就是当前
    # 进程在问——与工具审批 TTY 面板同款理由）。只读字段用轻量适配对象，
    # 不构造审批业务 DTO（CLI 不持有构造权）。
    _req = SimpleNamespace(
        request_id="-", kind=_KIND_COMMAND, tool_name=command or "",
        created_at=0.0, args_display=args or "",
        system_reason=prompt_text or "", requester="main",
        model_reason="", risk="", timeout_s=None)
    print(f"{BOLD}{YELLOW}── 命令确认 ──────────────────────────────{RESET}\n"
          + "\n".join(f"{YELLOW}{_l}{RESET}"
                      for _l in render_request_lines(_req, include_identity=False))
          + f"\n{YELLOW}────────────────────────────────────────────{RESET}")
    try:
        # prompt_toolkit 3.0.x：button_dialog（run 返回按钮 value）；
        # 字母快捷键见 `_build_button_dialog`（2026-10-12）
        result = _build_button_dialog(
            "确认",
            prompt_text,
            [("是 (y)", True), ("否 (n)", False)],
            {"y": True, "n": False},
        ).run()
        decision = bool(result)
    except (EOFError, KeyboardInterrupt):
        decision = False
    except Exception as exc:
        # 弹窗不可用：安全拒绝 + 异常可见（绝不回退 input 挂死）
        print(f"{DIM}  确认弹窗不可用（{exc}），已拒绝{RESET}")
        decision = False
    # 审计单点（与工具审批 TTY 路径 / 飞书命令确认**同一入口**）：`what` 记
    # **命令名**（与工具审批记工具名同构；无命令名时才落空——不编造），
    # 摘要 = 那句问句。E4b：经 `harness.approval.audit_local`（audit_decision
    # 单源），CLI 不再直连 `approval_pending.audit_decision`。
    try:
        _approval_service(service, work_dir).approval.audit_local(
            work_dir=work_dir, tool_name=command or "",
            decision="approve" if decision else "deny",
            summary=str(prompt_text or ""), approver="user")
    except Exception:                       # noqa: BLE001
        pass       # 审计失败不得阻断确认链（与既有容错策略一致）
    return decision

def _approval_from_event(event: Any, loop: Any) -> tuple[str, str, str, str, str]:
    """从 confirm_request 事件提取弹窗参数（2026-08-03——父子共用，消重复）。

    返回 (tool_name, args_display, risk_line, system_reason, model_reason)：
    - 系统判定：SafetyPolicy 原因（可靠——事件 reason 字段）
    - 模型简述：工具 reason 参数（可选受控——截断 80 字）
    """
    tool_name = event.tool_name or ""
    args_display = _format_approval_args(event.tool_arguments)
    # 风险元数据（只读/写本地/网络/执行代码 + 等级）——**单源**：与 reviewer 输入
    # 同一份格式化（product/orch/tool_risk），工具缺定义 ⇒ 空串（不编造）
    from deeparche.product.orch.tool_risk import risk_line
    tool_def = loop.tools.get(tool_name) if loop.tools else None
    risk_line_text = risk_line(tool_def)
    # 审批原因（来源区分）
    sys_reason = event.reason or ""
    model_reason = ""
    if isinstance(event.tool_arguments, dict):
        mr = str(event.tool_arguments.get("reason", "") or "").strip()
        if len(mr) > 80:
            mr = mr[:80] + "..."
        model_reason = mr
    return tool_name, args_display, risk_line_text, sys_reason, model_reason


def _approval_owner(loop: Any) -> Any:
    """本 loop 的单一审批 owner（显式 port 或 context 绑定）。

    **宿主接线，不是业务实现**：CLI 只用它判断"本 loop 是否已有 ApprovalPort"。
    有 owner ⇒ 终态/业务 audit 由 port 的 `ScopedApprovalPending` 唯一写者负责；
    无 owner ⇒ 纯展示测试/裁剪路径才由 CLI 经 service audit 兜底。
    CLI 不在此实现 decision/remember/同源判断。
    """
    return (getattr(loop, "approval", None)
            or getattr(getattr(loop, "context", None), "approval_port", None))


def resolve_confirm_interactive(ev: Any, loop: Any, *,
                                source: str = "主代理",
                                work_dir: str | None = None,
                                resolve: Any = None) -> str:

    # T3-P2 追补②（2026-10-10 实测反馈：命令面"少了原因"、`风险=-`、无参数）：
    # **展示字段单源提取**——风险行来自**工具定义**（`tool_risk.risk_line`，TTY 面板
    # 走的同一条）、参数走同一格式化（`command: …` 而非 dict repr）、原因取
    # `event.reason` + 模型简述。提到分支之前算一次，TTY 面板与总线/agent 面
    # **共用同一份值** ⇒ "同构"由代码结构保证，而不是两边各写一遍。
    tool_name, args_display, risk_line, sys_reason, model_reason = \
        _approval_from_event(ev, loop)

    # T3-P2.5（2026-10-10 用户裁定）：**展示方显式档位**——消灭"`isatty()` 隐含双路"。
    # 档位 `auto|local|bus`（`auto` = 可见的兼容档：TTY⇒local，否则⇒bus），
    # 优先级：运行期 `/approval presenter` > 显式 presenter API 声明 > toml > auto。
    # `local` 在非 TTY 下**可见拒绝**（`local_unavailable`），绝不静默降级——"显式"的意义
    # 就是不让行为被环境悄悄改写。
    _presenters = _presenters_mod()
    _plan = _presenters.resolve(work_dir or os.getcwd())
    _blocked = _presenters.local_unavailable(_plan)
    if _blocked is not None:
        from deeparche.product.cli.colors import RESET, YELLOW
        print(f"{YELLOW}  {_blocked}{RESET}")
        # 显式声明但环境不支持 ⇒ 按安全默认拒绝（**可见原因已打印**，不静默降级）
        (resolve or loop.resolve_confirm)("deny")
        return "deny"

    # T3-P1（2026-10-10）：**走总线**——由用户 / 主代理 / 其他 agent 经
    # `/pending` + `/decide <id> …` 作答；无人作答 ⇒ 超时 `deny`（安全默认不变）。
    # `auto` 档下与改前**逐字等价**（非 TTY 才进本分支）；显式 `bus` 档下**TTY 会话也走
    # 这里**（语义 = 把这条 ask 交给外部主体答，本会话不弹窗——这是"执行过程中的
    # agent 友好交互式审批"在交互会话里的入口）。走 `local` 档时**不进入本分支**
    # ⇒ 既有面板/弹窗/审计路径逐字不变（0 回归）。
    # 防御：work_dir 缺省统一落 `os.getcwd()`（与旧 resolve_work_dir 缺省分支
    # 逐字节一致；不在局部 import 业务配置解析器）。
    if _plan.effective == _presenters.PRESENTER_BUS:
        _owner = _approval_owner(loop)
        _session_id = (str(getattr(_owner, "session_id", "") or "")
                       or str(getattr(getattr(loop, "context", None),
                                      "session_id", "") or ""))
        _dec = _bus_approve(
            kind=_KIND_TOOL,
            tool_name=tool_name,
            args_display=args_display,
            risk=risk_line,
            system_reason=sys_reason,
            model_reason=model_reason,
            work_dir=(work_dir or os.getcwd()), source=source,
            session_id=_session_id,
            call_id=str(getattr(ev, "tool_call_id", "") or ""),
            request_id=str(getattr(ev, "request_id", "") or ""),
            args_hash=str(getattr(ev, "args_hash", "") or ""),
            audit_here=_owner is None)
        # 投递**单源**（与 TTY 路径末尾同一行）：缺省 loop.resolve_confirm；
        # 子代理经 resolve 钩子交所属 manager——早返回**不得跳过投递**（实测：
        # 跳过时审批虽 approve，工具结果仍 PERMISSION_DENIED）。
        (resolve or loop.resolve_confirm)(_dec)
        return _dec
    """审批交互单源（批5 2026-09-22——自 consume 移入；行为逐字保持）。

    面板打印 → 交互弹窗 → `loop.resolve_confirm` 三值回传 → 审计
    （`audited_decision` 单点）。返回决策（approve/deny/remember）。

    CLI 主代理与输入队列 confirm handler 共用本函数——禁止第二份展示/审计逻辑。

    `resolve`（D08 2026-10-09）：**决策投递钩子**——缺省 `loop.resolve_confirm`
    （主代理回合）。子代理待决审批经本钩子交给**所属 manager** 的
    `resolve_approval(approval_id, decision)`。⇒ 展示/审计**单一实现**，
    只有"投递对象"参数化——这正是 D03（主代理 panel 打印两遍）与 D08（子代理
    **一遍都不打印**、且无来源标注）同源的根治。
    """
    from deeparche.product.cli.colors import BOLD, RESET, YELLOW

    # 字段已在**函数入口**单源提取（面板与总线面共用——见上方注释，勿在此重复提取）
    # C4（2026-10-16）：面板改用**展示行单源** `render_request_lines`
    # ——`approval_command` 的 docstring 早已声称"与 TTY 面板同构"，但面板
    # 一直**手拼**（半角冒号 + 缺"原因"）⇒ 声明与实现不符、且两处易漂移。
    # `include_identity=False`：本地面板不需要"申请方/id/等待上限"（就是当前
    # 进程在问）。字段呈现规则（哪些总打、哪些有值才打）随单源统一。
    # R5（2026-12-09）：面板打印抽为 `_print_tool_panel`——`_make_turn_confirm`
    #（Harness 五参回调路径）复用同一实现，防两处漂移。
    _print_tool_panel(tool_name, args_display, risk_line,
                      sys_reason, model_reason, source)
    # 交互弹窗（统一 prompt_toolkit 弹窗，非交互/异常安全拒绝；
    # 绝不回退 input()（与 prompt_toolkit 控制台模式冲突会挂死））
    decision = _approval_dialog(tool_name, args_display, risk_line,
                                sys_reason, model_reason, source=source)
    # 决策回传（loop 事件协议——三值：approve/deny/remember——
    # remember = 会话内同类放行——loop 持有缓存）
    # 决策回传（loop 事件协议——三值：approve/deny/remember；
    # 子代理路径经 resolve 钩子投给所属 manager——见 docstring）
    (resolve or loop.resolve_confirm)(decision)
    # 审计（决策记录——单点 audited_decision）。有 ApprovalPort 时由 port
    # 的唯一 terminal 写者落审；无 port 的纯展示测试路径经
    # `harness.approval.audit_local` 落审（audit_decision 单源——E4b：
    # CLI 不再直连 `approval_pending.audit_decision`）。
    if _approval_owner(loop) is None:
        try:
            _approval_service(None, work_dir or os.getcwd()).approval.audit_local(
                work_dir=(work_dir or os.getcwd()), tool_name=ev.tool_name or "",
                decision=decision,
                summary=str(ev.tool_arguments) if ev.tool_arguments else "",
                approver="user",
                session_id=str(getattr(getattr(loop, "context", None),
                                       "session_id", "") or ""),
                request_id=str(getattr(ev, "request_id", "") or ""))
        except Exception:                   # noqa: BLE001
            pass       # 审计失败不得阻断确认链（与既有容错策略一致）
    return decision


def _print_tool_panel(tool_name: str, args_display: str, risk_line: str,
                      sys_reason: str, model_reason: str,
                      source: str) -> None:
    """TTY 安全审批面板（`── 安全审批 ──` 块）——面板打印单源。

    两个入口共用：`resolve_confirm_interactive`（事件路径）与
    `_make_turn_confirm`（ApprovalInfo 回调路径）。C4（2026-10-16）：行内容走
    `render_request_lines` 展示行单源（`include_identity=False`——本地面板
    不需要"申请方/id/等待上限"）。
    """
    from types import SimpleNamespace

    from deeparche.product.cli.colors import BOLD, RESET, YELLOW
    from deeparche.product.orch.approval_command import render_request_lines
    _req = SimpleNamespace(
        request_id="-", kind=_KIND_TOOL, tool_name=tool_name or "",
        created_at=0.0, args_display=args_display or "", risk=risk_line or "",
        system_reason=sys_reason or "", model_reason=model_reason or "",
        requester=source or "main", timeout_s=None)
    panel = (
        f"{BOLD}{YELLOW}── 安全审批 ──────────────────────────────{RESET}\n"
        + "\n".join(f"{YELLOW}{_l}{RESET}"
                    for _l in render_request_lines(_req, include_identity=False))
        + f"\n{YELLOW}────────────────────────────────────────────{RESET}"
    )
    print(panel)


def _make_turn_confirm(control: Any, work_dir: str) -> Any:
    """`turn.stream(on_approval=...)` 的 CLI 展示/决策实现（单参回调）。

    DEC-000126 D2：身份（`request_id`/`args_hash`/`session_id`/`call_id`/
    `source`）与展示字段同在一次 `ApprovalInfo` 中，不做展示字符串反查；
    bus 档要求身份齐备（缺 ⇒ 可见拒绝——与 `build_request` 的 fail-closed
    同源）；local 档继续复用 `_print_tool_panel`/`_approval_dialog` 单源，
    面板文案逐字不变。
    """
    _presenters = _presenters_mod()

    def _confirm(info: Any) -> str:
        plan = _presenters.resolve(work_dir)
        blocked = _presenters.local_unavailable(plan)
        if blocked is not None:
            print(f"{YELLOW}  {blocked}{RESET}")
            return "deny"
        tool_name = str(getattr(info, "tool_name", "") or "")
        args_display = str(getattr(info, "args_display", "") or "")
        risk = str(getattr(info, "risk_line", "") or "")
        system_reason = str(getattr(info, "system_reason", "") or "")
        model_reason = str(getattr(info, "model_reason", "") or "")
        request_id = str(getattr(info, "request_id", "") or "")
        args_hash = str(getattr(info, "args_hash", "") or "")
        session_id = str(getattr(info, "session_id", "") or "")
        call_id = str(getattr(info, "call_id", "") or "")
        # R5b（2026-12-09）：主代理路径的 source 为空——本地面板/弹窗必须
        # 同值回退，否则丢失"（主代理）/申请方"来源标注（A1）。
        source = str(getattr(info, "source", "") or "") or "主代理"
        if plan.effective == _presenters.PRESENTER_BUS:
            if not (request_id and args_hash):
                # 身份缺失 ⇒ 不能把展示串当身份发布（不静默降级）。
                print(f"{YELLOW}  审批总线：缺少事件身份"
                      f"（request_id/args_hash），已拒绝{RESET}")
                return "deny"
            return _bus_approve(
                kind=_KIND_TOOL, tool_name=tool_name,
                args_display=args_display, risk=risk,
                system_reason=system_reason,
                model_reason=model_reason,
                work_dir=work_dir, source=source,
                session_id=session_id,
                call_id=call_id,
                request_id=request_id,
                args_hash=args_hash,
                audit_here=False,
                service=getattr(control, "service", None))
        # 本地面板：与 `resolve_confirm_interactive` 同一打印/弹窗实现
        # （旧 CLI 面板逐字不变——A1）。
        _print_tool_panel(tool_name, args_display, risk,
                          system_reason, model_reason, source)
        decision = _approval_dialog(
            tool_name, args_display, risk, system_reason, model_reason,
            source=source,
            cancel_event=getattr(control, "_cancel_event", None))
        return "approve" if decision == "approve" else (
            "remember" if decision == "remember" else "deny")

    return _confirm
