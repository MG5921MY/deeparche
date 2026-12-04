"""
DeepArche 内置 Shell 工具模块

本模块提供 DeepArche 的内置 Shell 工具。

设计原理：
- 安全检查：拒绝执行危险命令
- 编码处理：按字节解码一次（UTF-8 → GBK/locale → replace；**不重跑命令**）
- 超时控制：防止命令长时间运行（= `ToolLimits.shell_default_timeout_s`；0 = 不限）
- 输出落盘（2026-09-13 收敛）：超预算全量落盘（builtin/output_store
  .store_preview）——返回预览 + 路径引用；未配置目录/写失败 → 可见截断

核心组件：
- shell_execute：执行 shell 命令

使用场景：
- 执行 shell 命令
- 获取命令输出
- 系统操作

注意事项：
- 危险命令会被拒绝
- Windows 平台编码特殊处理
- 超预算输出落盘（预览+路径）；未配置目录时为可见截断（不静默）
"""

from __future__ import annotations

import subprocess
from typing import Any
from deeparche.core.environment import detect_shell_name, shell_command_args, shell_display_name
from deeparche.builtin.command_surface import evaluate_command_surface
from deeparche.core.tools import ToolRegistry
from deeparche.builtin.limits import ToolLimits
from deeparche.builtin.output_store import store_preview


def _format_shell_error(exit_code: int | None, detail: str,
                        timed_out: bool, timeout: float | int | None,
                        detail_limit: int | None = None) -> str:
    """统一失败文案（沙箱/直连共用——2026-08-14 生产就绪）。

    背景：沙箱版非 0 报 `Error: {stderr}`、直连版**完全不感知退出码**
    （原样返回 stdout+stderr——失败静默）——同一命令两路径输出格式不同、
    语义分裂。统一为：超时 > 非 0 退出码（保留 stderr/stdout 详情
    ≤ detail_limit——超限加可见省略标记）> 兜底错误。详情优先 stderr。

    Args:
        exit_code: 退出码（None = 未知——超时/被杀）
        detail: 错误详情（stderr 或 stdout——调用方裁剪语义）
        timed_out: 是否超时
        timeout: 超时配置（超时文案用）
        detail_limit: 详情字符上限（None = 单源默认
            `ToolLimits.shell_error_detail_chars`=2000；传 0 = 不截断）

    Returns:
        统一失败文案
    """
    if detail_limit is None:
        # 默认值单源（A2⑫ 2026-10-16）：此前本参数默认值是 2000 字面量
        # （与 `ToolLimits.shell_error_detail_chars` 双源）
        detail_limit = ToolLimits().shell_error_detail_chars
    if timed_out:
        return f"Error: command timed out after {timeout}s"
    d = (detail or "").strip()
    if detail_limit and len(d) > detail_limit:
        d = d[:detail_limit] + " …（详情已截断）"
    if exit_code is not None and exit_code != 0:
        # 去重：沙箱 runner 的兜底 detail 就是 "exit code N"——避免
        # "exit code 5: exit code 5" 的冗余
        if d and d != f"exit code {exit_code}":
            return f"Error: 命令执行失败 (exit code {exit_code}): {d}"
        return f"Error: 命令执行失败 (exit code {exit_code})"
    return f"Error: {d or '未知错误'}"


def _error_result(text: str, code: str | None) -> str | dict:
    """错误返回形态（2026-08-14 dsh 借鉴 ①——结构化错误码旁路）。

    - code 为空 → 返回 str（工具契约 fn→str 不变——业务失败不编码）
    - code 非空 → 返回 {"text", "error_code"} 旁路 dict（与媒体工具的
      {"text", "media"} 同模式——loop 提取 text 与 code；**模型只见 text**
      ——缓存红线零影响）
    """
    if code:
        return {"text": text, "error_code": code}
    return text


def _cancel_registry(registry: set) -> None:
    """遍历取消注册集（形态分工与内核 _cancel_active 一致——F8/S2）：
    Popen → 杀进程树；callable → 调用（工具自实现协作式中断）。best-effort。"""
    from deeparche.core.sandbox import _kill_process_tree
    for item in list(registry):
        try:
            if callable(item):
                item()
            else:
                _kill_process_tree(item)
        except Exception:
            pass


def _shell_cancel_factory(args: dict) -> Any:
    """shell 的声明式后台取消（F8/S2 2026-09-19——submit 时求值）。

    返回 CancelSlot；执行期协作交换：进程（组）启动后 shell 经
    `get_active_cancel_slot()` 取槽并 bind 终止器——
    - 直连路径：`core.process.ProcessHandle.cancel`（Job Object /
      POSIX 进程组；有界回收——2026-10-21 shell 挂起根治）；
    - 沙箱路径：私有注册集遍历（Docker=kill+rm 容器；进程级=
      supervisor handle 终止器）——与直连路径同一"终止器"形态。

    未声明本工厂的工具/同步路径：行为不变（无后台级联取消）。
    """
    from deeparche.core.tools import CancelSlot
    return CancelSlot()


def register_shell_tool(
    registry: ToolRegistry,
    work_dir: str = ".",
    *,
    sandbox: Any = None,
    dump_dir: str | None = None,
    limits: ToolLimits | None = None,
    permission_rules: Any = (),
) -> None:
    """注册 shell 工具到注册表。

    Args:
        registry: 工具注册表
        work_dir: 工作目录
        sandbox: 沙箱执行器（可选，来自 core.sandbox）。
            提供时 shell 命令通过沙箱执行（环境白名单/cwd 限制/超时/能力守卫）；
            为 None 时行为与之前一致（直接 subprocess）。
        dump_dir: 大输出落盘目录（None = 未配置——可见截断；由装配方注入
            具体约定目录，平台不发明路径）
        limits: 工具默认值（None = ToolLimits() 单源默认）
    """
    lim = limits or ToolLimits()
    deny_rules = tuple(permission_rules or ())
    # 描述按实际执行 shell 动态生成（与 system 的 Shell 行同源）——
    # 避免"描述写死 PowerShell 而实际是 cmd"导致模型首命令必失败
    shell_name = detect_shell_name()
    shell_desc = shell_display_name(shell_name)
    # 2026-10-21（shell 挂起根治）：前台执行单源——临时文件 +
    # Job Object/进程组 + 有界回收；直连与沙箱共用同一 supervisor。
    from deeparche.core.process import ProcessSupervisor
    process_supervisor = ProcessSupervisor(spool_dir=dump_dir)

    @registry.register(
        name="shell_execute",
        description=(
            f"执行 shell 命令（{shell_desc}），返回 stdout + stderr。"
            "文件读写/搜索优先用专用工具（file_read/file_write/file_edit、repo_map），"
            "内容搜索用 rg（三端互通）勿用 grep；目录树用 Get-ChildItem -Recurse 勿用 tree；"
            "不确定命令用法或推荐命令时先调用 shell_manual 阅读手册。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "command": {"type": "string", "description": "Shell 命令"},
                "timeout": {"type": "integer",
                            "description": f"超时秒数（缺省 {lim.shell_default_timeout_s:g}；0 = 不限）"},
                # 审批简述（2026-08-03——可选受控）：模型提供的调用目的，
                # 审批面板标注"（模型提供——仅供参考）"；非审批场景无作用
                "reason": {"type": "string", "description": "调用目的简述（可选，≤80 字）"},
            },
            "required": ["command"],
        },
        executes_code=True,
        risk_level="medium",
        # F8/S2 2026-09-19：声明式后台取消（进程组终止——见 _shell_cancel_factory）
        cancel_factory=_shell_cancel_factory,
        # 2026-08-25（权限内核 v3）：command → cmd 资源（前缀审批）
        resource_args={"command": "cmd"},
    )
    def shell_execute(command: str, timeout: float | None = None,
                      reason: str | None = None) -> str:
        """执行 shell 命令。

        设计原理：
        - 安全检查：拒绝执行危险命令
        - 编码处理：按字节解码一次（UTF-8 → GBK/locale → replace；**不重跑命令**）
        - 超时控制：`ToolLimits.shell_default_timeout_s`；0 = 不限（平台统一 `0=不限` 语义）
        - 输出落盘：超预算 → 全量落盘 + 预览 + 路径引用（未配置目录 → 可见截断）

        Args:
            command: Shell 命令
            timeout: 超时秒数（缺省 = ToolLimits.shell_default_timeout_s；0 = 不限）
            reason: 调用目的简述（可选——审批面板展示参考，函数体不消费）

        Returns:
            命令输出（stdout + stderr）
        """
        effective_timeout = (lim.shell_default_timeout_s if timeout is None
                             else max(0.0, float(timeout)))
        from deeparche.core.errors import PERMISSION_DENIED
        from deeparche.core.environment import detect_shell_name
        try:
            verdict = evaluate_command_surface(
                "shell_execute", command, detect_shell_name(), deny_rules,
                base_dir=work_dir)
        except Exception as exc:  # noqa: BLE001 —— parser 不可用 fail-visible
            return _error_result(f"Error: 命令解析器不可用：{exc}",
                                 PERMISSION_DENIED)
        if verdict.effect == "deny":
            return _error_result(
                f"Error: 拒绝执行危险命令（{verdict.reason}）",
                PERMISSION_DENIED)
        # 工具边界只执行 parser 能确认的 visible deny；unobservable 的
        # continue/approval/deny 统一由 loop safety_checker/审批链裁决。
        from deeparche.core.tools import get_active_cancel_slot
        cancel_slot = get_active_cancel_slot()  # F8/S2：后台声明式取消槽（可 None）
        try:
            # 沙箱模式：通过沙箱执行器运行（环境白名单/能力守卫/超时）
            if sandbox is not None:
                from deeparche.core.sandbox import SandboxRequest
                from deeparche.core.tools import get_active_cancellables
                # 2026-08-18（工具取消内核）：沙箱 Popen 注册到当前批次
                # 注册集——取消遍历内核杀进程树（真实打断——不依赖工具实现）
                reg = get_active_cancellables()
                if cancel_slot is not None:
                    # F8/S2：后台执行——本调用私有注册集；槽终止器遍历之
                    # （沙箱内部把 kill/清理回调注册进来——形态同同步路径）
                    reg = set()
                    cancel_slot.bind(lambda _r=reg: _cancel_registry(_r))
                request = SandboxRequest(
                    tool_name="shell_execute",
                    call_id="",
                    arguments={"command": command},
                    capability_level="execute",
                    requested_capabilities=["executes_code"],
                )
                result = sandbox.run_command(
                    command, cwd=work_dir, timeout=effective_timeout, request=request,
                    proc_registry=reg,
                )
                if result.status == "denied":
                    from deeparche.core.errors import SANDBOX_BLOCKED
                    return _error_result(
                        f"Error: {result.error}",
                        getattr(result, "error_code", None) or SANDBOX_BLOCKED)
                # 2026-10-21（shell 挂起根治）：编码由 core.process 按字节
                # 解码一次（UTF-8 → GBK/locale → replace），不再“gbk 重跑”
                # ——重跑会重复执行 npm install/git commit 等副作用命令。
                meta = result.metadata or {}
                if result.status == "error":
                    # 2026-08-14（生产就绪）：退出码/超时语义与直连版对齐——
                    # 统一文案（此前只报 result.error——丢失 exit_code 且
                    # 超时/失败不可区分）
                    # 2026-08-14（dsh 借鉴 ①）：携带 runner 的结构化错误码
                    # （超时/沙箱拒绝/崩溃——旁路 dict；业务失败无码保持 str）
                    if meta.get("cancelled"):
                        from deeparche.core.errors import TOOL_CANCELLED
                        return _error_result("Error: command cancelled",
                                             TOOL_CANCELLED)
                    if meta.get("output_exceeded"):
                        from deeparche.core.errors import TOOL_CRASH
                        return _error_result(
                            "Error: command output exceeded the limit "
                            "and was terminated", TOOL_CRASH)
                    return _error_result(
                        _format_shell_error(
                            meta.get("exit_code"), result.error or "",
                            bool(meta.get("timed_out")), effective_timeout,
                            lim.shell_error_detail_chars),
                        getattr(result, "error_code", None))
                output = result.value or ""
                if meta.get("encoding_fallback"):
                    output += "\n[提示] 输出编码自动识别（命令未重跑）。"
                if meta.get("descendants_terminated"):
                    output += (
                        f"\n[提示] 命令结束时已清理 "
                        f"{meta['descendants_terminated']} 个后台子进程"
                        "（前台命令不保留常驻进程；如需常驻请用 process_start）。"
                    )
                if meta.get("ownership") == "taskkill":
                    output += (
                        "\n[提示] 进程树清理使用 taskkill 兜底，可能有残留。"
                    )
                # 2026-09-13（收敛）：超预算 → store_preview（预览+路径引用；
                # 未配置目录/写失败 → 可见截断——不再有私有落盘实现）
                output = store_preview(output, "shell", dump_dir,
                                       lim.result_budget, work_dir,
                                       preview_mode="head_tail")
            else:
                # 显式 shell 执行（对齐 Kilo）：pwsh 优先统一（UTF-8 注入），
                # cmd 兜底；无 shell=True——消除字符串注入歧义（生产级安全）。
                # 2026-10-21（shell 挂起根治）：完成权威 = 直接子进程退出；
                # 临时文件 + Job Object/进程组 + 有界回收全部在
                # core.process.ProcessSupervisor（直连/沙箱单源）。
                shell_name = detect_shell_name()
                cmd_args = shell_command_args(command, shell_name)
                from deeparche.core.tools import get_active_cancellables
                reg = get_active_cancellables()

                def _bind_cancel(handle: Any) -> None:
                    if cancel_slot is not None:
                        cancel_slot.bind(handle.cancel)

                try:
                    result = process_supervisor.run_foreground(
                        cmd_args,
                        cwd=work_dir,
                        timeout=effective_timeout or None,
                        registry=reg,
                        on_spawn=_bind_cancel,
                    )
                finally:
                    if cancel_slot is not None:
                        cancel_slot.unbind()

                if result.cancelled:
                    from deeparche.core.errors import TOOL_CANCELLED
                    return _error_result("Error: command cancelled",
                                         TOOL_CANCELLED)
                if result.output_exceeded:
                    from deeparche.core.errors import TOOL_CRASH
                    return _error_result(
                        "Error: command output exceeded the limit "
                        "and was terminated", TOOL_CRASH)
                if result.timed_out:
                    from deeparche.core.errors import TOOL_TIMEOUT
                    message = (
                        f"Error: command timed out after {effective_timeout}s"
                    )
                    if result.residual_pids:
                        pids = ",".join(str(p) for p in result.residual_pids)
                        message += (
                            f"; process may still be running (pid={pids})"
                        )
                    return _error_result(message, TOOL_TIMEOUT)
                if result.exit_code is None:
                    from deeparche.core.errors import TOOL_CRASH
                    return _error_result(
                        "Error: command terminated without exit code",
                        TOOL_CRASH)
                if result.exit_code != 0:
                    detail = (result.stderr or result.stdout or "").strip()
                    return _format_shell_error(
                        result.exit_code, detail, False,
                        effective_timeout, lim.shell_error_detail_chars)
                output = result.stdout
                if result.stderr:
                    output += result.stderr
                if result.encoding_fallback:
                    output += "\n[提示] 输出编码自动识别（命令未重跑）。"
                if result.descendants_terminated:
                    output += (
                        f"\n[提示] 命令结束时已清理 "
                        f"{result.descendants_terminated} 个后台子进程"
                        "（前台命令不保留常驻进程；如需常驻请用 process_start）。"
                    )
                if result.ownership == "taskkill":
                    output += (
                        "\n[提示] 进程树清理使用 taskkill 兜底，可能有残留。"
                    )
                output = store_preview(output, "shell", dump_dir,
                                       lim.result_budget, work_dir,
                                       preview_mode="head_tail")
            return output
        except subprocess.TimeoutExpired:
            from deeparche.core.errors import TOOL_TIMEOUT
            return _error_result(
                f"Error: command timed out after {effective_timeout}s", TOOL_TIMEOUT)
        except Exception as exc:
            from deeparche.core.errors import TOOL_CRASH
            return _error_result(f"Error: {exc}", TOOL_CRASH)
