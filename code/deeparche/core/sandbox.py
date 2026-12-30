"""
沙箱执行——工具执行隔离后端（执行后端定位，非内核六件事）。

设计来源：legacy runtime/sandbox.py（subprocess/capability_guard/passthrough 部分）
按新内核重写：去掉 docker 桩实现与 legacy 状态模型依赖。

定位（2026-09-10 校准——决策文档 08）：沙盒是"执行后端"而非工具内部实现，
也不属于内核循环；AgentLoop 零引用本模块，实例由展示层 create_sandbox
构造、经注册函数注入 shell 工具（builtin）。core/tools 仅复用其进程终止
工具（取消级联）——因此保留在 core，不另设 runtime 层。

职责：
- SandboxRunner（passthrough）：透传执行（受信本地环境）
- CapabilitySandboxRunner：能力上限守卫（read/write/network/execute 分级）
- SubprocessSandbox：子进程隔离（环境白名单 + cwd 限制 + 超时 + 输出捕获）
- DockerSandbox：容器隔离（三模式对齐 Codex SandboxPolicy；不可用自动回落）
- create_sandbox()：工厂 + 自动选择

执行语义（唯一入口）：
- run_command(command, *, cwd, timeout, request, encoding, proc_registry) → SandboxResult：
  直接执行 shell 命令（命令字符串无法通过代码生成序列化，走隔离子进程/
  容器）——2026-08-15（四层审计 P1-6）：此前 docstring 承诺第二种入口
  run(request, fn)（Python 函数执行）——从未实现，已移除虚假承诺；
  需要 Python 函数隔离执行时自行构造命令注入 runner

缓存安全：沙箱只影响工具执行过程，不产生任何消息字节变化。

注意事项：
- 子进程隔离是弱隔离：不阻止子进程内的网络/文件访问（受用户权限约束）
- Docker 模式 cwd 语义：容器内固定 /workspace（与 work_dir 不同时仅校验，
  不映射子目录——启用期功能，见 DockerSandbox.run_command docstring）
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import threading
import time  # 2026-08-18（Docker 取消回调——轮询 cidfile 用；此前缺失 NameError）
from dataclasses import dataclass, field
from pathlib import Path  # H9 实测发现：DockerSandbox 用 Path 未导入（真容器路径必崩）
from typing import Any, Literal


SafetyLevel = Literal["read", "write", "network", "execute"]

#: 沙箱模式**唯一取值集**（2026-11-13 OUT-000240）。
#: 派生消费者：`product/orch/actions/runtime.py`（命令语义）、
#: `product/orch/command_args.py`（补全词表）、`product/cli/main.py`
#: （配置/运行期模式集）、`product/api/commands.py`（help）。
#: 禁止任何消费点再手写模式清单（历史缺陷：补全只有 3 项 vs 实际 5 项）。
SANDBOX_MODES = (
    "auto", "docker", "subprocess",
    "passthrough", "capability_guard",
)

#: 沙箱模式**说明单源**（2026-11-17 OUT-000307）。
#: 派生消费者：`product/orch/command_args.py`（`/sandbox mode` 补全 footer）。
#: 禁止消费点再手写各模式说明（历史缺陷：5 个候选 footer 全是同一句
#: “沙箱模式”＝无信息量）。键必须与 `SANDBOX_MODES` 一一对应。
SANDBOX_MODE_DESCRIPTIONS: dict[str, str] = {
    "auto": "自动选择：Docker 可用用容器隔离，否则回落子进程沙箱",
    "docker": "容器隔离：容器边界 + 网络/资源限制（需 Docker）",
    "subprocess": "子进程隔离：环境白名单 + cwd 限制 + 超时",
    "passthrough": "无隔离：直接在宿主执行（仅受信环境）",
    "capability_guard": "能力守卫：按 read/write/network/execute 分级放行",
}

CAPABILITY_ORDER: dict[SafetyLevel, int] = {
    "read": 0,
    "write": 1,
    "network": 2,
    "execute": 3,
}


@dataclass
class SandboxRequest:
    """沙箱执行请求。"""
    tool_name: str
    call_id: str
    arguments: dict[str, Any] = field(default_factory=dict)
    capability_level: SafetyLevel = "read"
    requested_capabilities: list[str] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)
    tool_module: str | None = None
    tool_qualname: str | None = None


@dataclass
class SandboxResult:
    """沙箱执行结果。

    error_code（2026-08-14 dsh 借鉴 ①）：结构化错误码（core/errors.py
    单源四码）——机器路由旁路；None = 无码（业务失败不编码，如 shell
    非零退出）。
    """
    status: Literal["ok", "denied", "error"]
    value: Any = None
    error: str | None = None
    runner_name: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)
    error_code: str | None = None


def capability_allows(max_capability_level: SafetyLevel, requested_level: SafetyLevel) -> bool:
    """检查请求的能力级别是否在允许范围内。"""
    return CAPABILITY_ORDER[requested_level] <= CAPABILITY_ORDER[max_capability_level]


def _kill_process_tree(proc: subprocess.Popen) -> None:
    """强制杀死进程树（跨平台）。

    设计原理（参考 Go exec.CommandContext / Node tree-kill）：
    - Windows：subprocess.run(shell=True) 超时只杀 cmd.exe，子进程（如 ping）
      仍持有管道句柄，导致 communicate() 阻塞到子进程自然结束——必须 taskkill /T 杀整棵树
    - POSIX：start_new_session 创建的独立进程组，os.killpg 全部终止

    C2 2026-09-16：终止失败可见（warnings——此前 except: pass 静默；
    两级都失败 = 进程可能残留，必须可感知）。
    """
    import warnings
    if sys.platform == "win32":
        ok = False
        note = ""
        try:
            killed = subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                capture_output=True, timeout=10, text=True,
            )
            ok = killed.returncode == 0
            if not ok:
                note = (killed.stderr or "").strip()[:200]
        except Exception as exc:
            note = str(exc)
        # C2b 2026-09-18（returncode 可见性）：命令异常**或非零退出**都可能
        # 意味着进程仍存活——以 poll() 判定（已退出 = 目标达成，不告警）
        if not ok and proc.poll() is None:
            warnings.warn(
                f"[沙箱] taskkill 未成功终止（pid={proc.pid}）: "
                f"{note or 'rc≠0'}——回退 proc.kill", RuntimeWarning)
            try:
                proc.kill()
            except Exception as exc2:
                warnings.warn(
                    f"[沙箱] proc.kill 亦失败（pid={proc.pid}）: {exc2}"
                    "——进程可能残留", RuntimeWarning)
    else:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except Exception as exc:
            if proc.poll() is None:
                warnings.warn(
                    f"[沙箱] killpg 失败（pid={proc.pid}）: {exc}"
                    "——回退 proc.kill", RuntimeWarning)
                try:
                    proc.kill()
                except Exception as exc2:
                    warnings.warn(
                        f"[沙箱] proc.kill 亦失败（pid={proc.pid}）: {exc2}"
                        "——进程可能残留", RuntimeWarning)


def _docker_container_cleanup(cid: str, where: str) -> None:
    """Docker 容器清理单点（C2 2026-09-16——kill + rm -f 收敛）。

    两条命令各自独立（kill 失败不阻断 rm——rm -f 对已死/不存在容器幂等）；
    清理失败 warnings.warn（此前各处 `except: pass` 静默——容器残留不可见
    是最大的坑）。静默经标准 warnings 过滤器（用户可配）。

    C2b 2026-09-18（returncode/stderr 可见性）：命令异常**与非零退出**
    都判定——
    - `docker kill`：目标已死/已删（"is not running"/"No such container"）
      = 目标状态已达成（预期——白名单静默）；
    - `docker rm -f`：容器不存在（"No such container"）= 幂等（白名单）；
    - 其余非零（权限/daemon 不可达等）= warnings 可见（含 rc + stderr 摘要）。

    Args:
        cid: 容器 id（空 = 无操作——调用方判定）
        where: 触发场景（"取消" / "超时"——错误信息可定位）
    """
    import warnings
    # 预期非零（目标状态已达成——静默白名单）：命令 → stderr 子串表
    _expected = {
        "kill": ("is not running", "no such container"),
        "rm": ("no such container",),
    }
    for args in (["docker", "kill", cid], ["docker", "rm", "-f", cid]):
        verb = args[1]
        try:
            proc = subprocess.run(args, capture_output=True, text=True,
                                  timeout=10)
        except Exception as exc:
            warnings.warn(
                f"[沙箱] Docker 容器清理失败（{verb}·{where}·"
                f"{cid[:12]}）: {exc}——可能残留容器", RuntimeWarning)
            continue
        if proc.returncode == 0:
            continue
        stderr = (proc.stderr or "").strip()
        if any(s in stderr.lower() for s in _expected.get(verb, ())):
            continue  # 目标状态已达成（幂等/预期——静默）
        warnings.warn(
            f"[沙箱] Docker 容器清理非零退出（{verb}·{where}·{cid[:12]}·"
            f"rc={proc.returncode}）: {stderr[:200] or '(无 stderr)'}"
            "——可能残留容器", RuntimeWarning)


def _resolve_timeout(timeout: int | float | None, default: int | float) -> int | float | None:
    """超时归一化（2026-09-13——平台 `0 = 不限制` 语义统一）。

    - None → default（未指定用默认；default 经同样的 0/负归一——2026-09-14
      修复此前 default=0 直接透传 0，与"0=不限制"矛盾）
    - <=0 → None（不限制——透传 subprocess.communicate(timeout=None)）
    - >0 → 原值
    """
    if timeout is None:
        timeout = default
    if timeout is None:
        return None
    return None if timeout <= 0 else timeout


def _run_with_timeout(
    cmd: list[str] | str,
    *,
    shell: bool,
    cwd: str | None,
    env: dict[str, str] | None,
    timeout: int | float | None,
    encoding: str = "utf-8",
    registry: set | None = None,
) -> Any:
    """带超时与进程树所有权的命令执行（委托 `core.process`）。

    2026-10-21（shell 挂起根治）：不再使用 PIPE + `communicate()`。
    完成权威 = 直接子进程退出；stdout/stderr 走临时文件；超时/取消由
    `ProcessSupervisor` 的 Job Object / 进程组有界回收。

    Args:
        cmd: 参数列表（禁止 shell=True 字符串执行）
        shell: 必须为 False（保留形参供旧调用点显式断言）
        cwd: 工作目录
        env: 环境变量
        timeout: 超时秒数（None/0 = 不限——显式语义）
        encoding: 首选解码编码（失败按 UTF-8 → GBK/locale 回退；不重跑）
        registry: 可取消资源注册集（supervisor 放入 callable 终止器）

    Returns:
        `ProcessResult`（exit_code/stdout/stderr/timed_out/...）
    """
    if shell:
        raise ValueError("core.process 只接受参数列表执行（禁止 shell=True）")
    if isinstance(cmd, str):
        raise TypeError("cmd 必须是参数列表（禁止字符串命令）")
    from deeparche.core.process import ProcessSupervisor
    return ProcessSupervisor().run_foreground(
        list(cmd),
        cwd=cwd,
        env=env,
        timeout=timeout,
        registry=registry,
        preferred_encoding=encoding,
    )


class SandboxRunner:
    """透传执行器——不隔离，用于受信本地开发环境。"""

    name = "passthrough"

    #: 默认执行超时（秒）——2026-10-19（用户裁定）：30 → **600**。
    #: 此前硬编码 30 ⇒ 未显式传 timeout 的调用（展示层/嵌入方）长命令必被杀；
    #: `[sandbox] timeout_s` 可覆盖（经 `create_sandbox(timeout=…)` 注入）。
    DEFAULT_TIMEOUT_S = 600

    def describe(self) -> dict[str, Any]:
        return {
            "runner_name": self.name,
            "mode": "passthrough",
            "enforces_isolation": False,
            "supports": ["read", "write", "network", "execute"],
        }

    def run_command(
        self,
        command: str,
        *,
        cwd: str | None = None,
        timeout: int | None = None,
        request: SandboxRequest | None = None,
        encoding: str = "utf-8",
        proc_registry: set | None = None,
    ) -> SandboxResult:
        """直接执行 shell 命令（透传，与宿主行为一致）。

        Args:
            command: Shell 命令
            cwd: 工作目录
            timeout: 超时秒数
            request: 沙箱请求（可选）
            encoding: 输出解码编码（GBK 回退通道——2026-08-14）
            proc_registry: 可取消资源注册集（2026-08-18——工具取消内核：
                Popen 注册——取消遍历内核杀；None = 不注册）

        Returns:
            SandboxResult（value = stdout + stderr）
        """
        try:
            # 参数化执行（2026-08-05 与 SubprocessSandbox 统一——shell=True
            # 在 Windows 默认 cmd，PowerShell 语法命令失败；错误详情写入 error）
            from deeparche.core.environment import shell_command_args
            result = _run_with_timeout(
                shell_command_args(command), shell=False, cwd=cwd, env=None,
                timeout=_resolve_timeout(timeout, self.DEFAULT_TIMEOUT_S),
                encoding=encoding,
                registry=proc_registry,
            )
            output = result.output
            metadata = {
                "exit_code": result.exit_code,
                "timed_out": result.timed_out,
                "cancelled": result.cancelled,
                "output_exceeded": result.output_exceeded,
                "descendants_terminated": result.descendants_terminated,
                "residual_pids": list(result.residual_pids),
                "ownership": result.ownership,
                "encoding_fallback": result.encoding_fallback,
            }
            if result.output_exceeded:
                from deeparche.core.errors import TOOL_CRASH
                return SandboxResult(
                    status="error",
                    error="命令输出超过磁盘上限，已终止进程树",
                    value=output, runner_name=self.name, metadata=metadata,
                    error_code=TOOL_CRASH,
                )
            if result.timed_out:
                from deeparche.core.errors import TOOL_TIMEOUT
                detail = (result.stderr or result.stdout or "").strip()[:500]
                return SandboxResult(
                    status="error",
                    error=detail or "command timed out",
                    value=output, runner_name=self.name, metadata=metadata,
                    error_code=TOOL_TIMEOUT,
                )
            if result.cancelled:
                from deeparche.core.errors import TOOL_CANCELLED
                detail = (result.stderr or result.stdout or "").strip()[:500]
                return SandboxResult(
                    status="error",
                    error=detail or "command cancelled",
                    value=output, runner_name=self.name, metadata=metadata,
                    error_code=TOOL_CANCELLED,
                )
            if result.exit_code != 0:
                detail = (result.stderr or result.stdout or "").strip()[:500]
                return SandboxResult(
                    status="error", error=detail or f"exit code {result.exit_code}",
                    value=output, runner_name=self.name, metadata=metadata,
                    # 非零退出 = 业务失败（不编码）
                )
            return SandboxResult(
                status="ok", value=output, runner_name=self.name,
                metadata=metadata,
            )
        except Exception as exc:
            from deeparche.core.errors import TOOL_CRASH
            return SandboxResult(status="error", error=str(exc),
                                 runner_name=self.name, error_code=TOOL_CRASH)


class CapabilitySandboxRunner(SandboxRunner):
    """能力上限守卫——强制能力级别，不提供进程隔离。"""

    name = "capability_guard"

    def __init__(
        self,
        *,
        max_capability_level: SafetyLevel = "write",
        allowed_requested_capabilities: list[str] | None = None,
    ) -> None:
        self.max_capability_level = max_capability_level
        self.allowed_requested_capabilities = (
            set(allowed_requested_capabilities) if allowed_requested_capabilities is not None else None
        )

    def describe(self) -> dict[str, Any]:
        return {
            "runner_name": self.name,
            "mode": "capability_guard",
            "enforces_isolation": False,
            "enforces_capability_policy": True,
            "max_capability_level": self.max_capability_level,
            "supports": [
                level for level in ("read", "write", "network", "execute")
                if capability_allows(self.max_capability_level, level)
            ],
        }

    def _denial_reason(self, request: SandboxRequest) -> str | None:
        if not capability_allows(self.max_capability_level, request.capability_level):
            return (
                f"Sandbox runner '{self.name}' allows up to {self.max_capability_level}, "
                f"got {request.capability_level}."
            )
        if self.allowed_requested_capabilities is None:
            return None
        disallowed = sorted(
            c for c in request.requested_capabilities
            if c not in self.allowed_requested_capabilities
        )
        if disallowed:
            return (
                f"Sandbox runner '{self.name}' does not allow requested capabilities: "
                f"{', '.join(disallowed)}."
            )
        return None

    def _check(self, request: SandboxRequest) -> SandboxResult | None:
        """能力检查，返回拒绝结果或 None。"""
        reason = self._denial_reason(request)
        if reason is None:
            return None
        from deeparche.core.errors import SANDBOX_BLOCKED
        return SandboxResult(
            status="denied",
            error=reason,
            runner_name=self.name,
            metadata={"denied_reason": reason, "tool_name": request.tool_name},
            error_code=SANDBOX_BLOCKED,
        )

    def run_command(
        self,
        command: str,
        *,
        cwd: str | None = None,
        timeout: int | None = None,
        request: SandboxRequest | None = None,
        encoding: str = "utf-8",
        proc_registry: set | None = None,
    ) -> SandboxResult:
        """能力检查 + 透传执行（签名与 SandboxRunner 基类一致——工具侧统一
        传 proc_registry；2026-09-14 修复：此前缺该形参导致 capability_guard
        模式下 shell 工具无条件 TypeError）。"""
        denied = self._check(request) if request is not None else None
        if denied is not None:
            return denied
        return super().run_command(command, cwd=cwd, timeout=timeout,
                                   request=request, encoding=encoding,
                                   proc_registry=proc_registry)


class SubprocessSandbox(SandboxRunner):
    """子进程沙箱——跨平台、零依赖、弱隔离。

    隔离措施：
    - 工具在子进程中运行（崩溃不影响父进程）
    - 工作目录限制为 work_dir
    - 环境变量白名单（仅传递需要的变量）
    - 超时强制结束
    - stdout/stderr 捕获

    不阻止：
    - 用户权限内的文件系统访问
    - 网络访问
    - 子进程内的进程派生
    """

    name = "subprocess"

    # 环境变量白名单（默认）
    DEFAULT_ENV_WHITELIST = [
        "PATH", "HOME", "USERPROFILE", "HOMEDRIVE", "HOMEPATH",
        "TEMP", "TMP", "TMPDIR",
        "USER", "USERNAME", "SHELL", "LANG", "LC_ALL",
        "PYTHONPATH", "PYTHONIOENCODING", "PYTHONUTF8",
        "SYSTEMROOT", "SYSTEMDRIVE", "COMSPEC", "PATHEXT", "WINDIR",
        "CONDA_PREFIX", "CONDA_DEFAULT_ENV", "CONDA_EXE",
        "CONDA_ROOT", "CONDA_SHLVL", "CONDA_PROMPT_MODIFIER",
        "VIRTUAL_ENV", "SSL_CERT_FILE", "SSL_CERT_DIR",
    ]

    def __init__(
        self,
        *,
        work_dir: str | None = None,
        timeout: int = 600,
        env_whitelist: list[str] | None = None,
    ) -> None:
        self.work_dir = work_dir or os.getcwd()
        self.timeout = timeout
        # 2026-10-19：`None` = 未指定 ⇒ 用内置白名单；**显式空表 = 一个都不传**
        # （此前 `or` 会把空表静默回落默认 ⇒ `env_whitelist_mode = "replace"`
        # 配合空表这种"清空"写法配了不生效）
        self.env_whitelist = (list(self.DEFAULT_ENV_WHITELIST)
                              if env_whitelist is None else list(env_whitelist))

    def describe(self) -> dict[str, Any]:
        return {
            "runner_name": self.name,
            "mode": "subprocess",
            "enforces_isolation": True,
            "isolation_level": "weak",
            "work_dir": self.work_dir,
            "timeout": self.timeout,
            "supports": ["read", "write", "execute"],
        }

    def run_command(
        self,
        command: str,
        *,
        cwd: str | None = None,
        timeout: int | None = None,
        request: SandboxRequest | None = None,
        encoding: str = "utf-8",
        proc_registry: set | None = None,
    ) -> SandboxResult:
        """在隔离子进程中执行 shell 命令。

        隔离：环境白名单 + cwd 限制 + 超时（含进程树杀死）+ 输出捕获。

        2026-08-05 修复（shell 语义统一）：此前 `shell=True`（Windows 默认
        cmd）执行——PowerShell 语法命令（Get-ChildItem 等）在 cmd 下报
        "不是内部或外部命令"（exit_code≠0）→ status="error" 但 error=None
        → 工具输出 "Error: None"（沙箱版与直连版 shell 语义不一致——
        直连版用 shell_command_args 参数化 pwsh）。现统一：参数化执行
        （shell=False + 按 detect_shell_name 分解）——与直连版一致；
        错误详情（stderr 摘要）写入 error 字段——信息不丢失。

        Args:
            proc_registry: 可取消资源注册集（2026-08-18——工具取消内核：
                Popen 注册——取消遍历内核杀；None = 不注册）
        """
        env = {k: v for k, v in os.environ.items() if k in self.env_whitelist}
        exec_cwd = cwd or self.work_dir
        effective_timeout = _resolve_timeout(timeout, self.timeout)
        metadata: dict[str, Any] = {"mode": "subprocess", "work_dir": exec_cwd}
        try:
            # 参数化执行（统一 shell 语义——pwsh 优先；无 shell=True 消除注入歧义）
            from deeparche.core.environment import shell_command_args
            cmd_args = shell_command_args(command)
            result = _run_with_timeout(
                cmd_args, shell=False, cwd=exec_cwd, env=env,
                timeout=effective_timeout, encoding=encoding,
                registry=proc_registry,
            )
        except Exception as exc:
            from deeparche.core.errors import TOOL_CRASH
            return SandboxResult(status="error", error=str(exc),
                                 runner_name=self.name, metadata=metadata,
                                 error_code=TOOL_CRASH)

        metadata.update({
            "exit_code": result.exit_code,
            "timed_out": result.timed_out,
            "cancelled": result.cancelled,
            "output_exceeded": result.output_exceeded,
            "descendants_terminated": result.descendants_terminated,
            "residual_pids": list(result.residual_pids),
            "ownership": result.ownership,
            "encoding_fallback": result.encoding_fallback,
        })
        output = result.output
        if result.output_exceeded:
            from deeparche.core.errors import TOOL_CRASH
            return SandboxResult(
                status="error",
                error="命令输出超过磁盘上限，已终止进程树",
                value=output, runner_name=self.name, metadata=metadata,
                error_code=TOOL_CRASH,
            )
        if result.timed_out:
            from deeparche.core.errors import TOOL_TIMEOUT
            return SandboxResult(
                status="error",
                error=f"Command timed out after {effective_timeout}s",
                value=output, runner_name=self.name,
                metadata=metadata,
                error_code=TOOL_TIMEOUT,
            )
        if result.cancelled:
            from deeparche.core.errors import TOOL_CANCELLED
            return SandboxResult(
                status="error", error="Command cancelled",
                value=output, runner_name=self.name,
                metadata=metadata,
                error_code=TOOL_CANCELLED,
            )
        if result.exit_code != 0:
            # 非零退出 = 业务失败（不编码——文案路由即够）
            detail = (result.stderr or result.stdout or "").strip()[:500]
            return SandboxResult(
                status="error", error=detail or f"exit code {result.exit_code}",
                value=output, runner_name=self.name, metadata=metadata,
            )
        return SandboxResult(status="ok", value=output, runner_name=self.name, metadata=metadata)

def create_sandbox(
    *,
    mode: str = "auto",
    work_dir: str | None = None,
    timeout: int = 600,
    env_whitelist: list[str] | None = None,
    max_capability_level: SafetyLevel = "write",
    docker_available: bool | None = None,
    docker_reason: str = "",
    memory_limit: str = "512m",
    pids_limit: int = 256,
) -> SandboxRunner:
    """创建沙箱执行器。

    模式:
      - "auto": 自动选择——Docker 可用时用 DockerSandbox（强隔离），
        否则回落 SubprocessSandbox（进程级，提示一次）
      - "docker": Docker 强隔离（无 Docker 时降级 + 明确警告声明沙盒受限）
      - "subprocess": 子进程沙箱（auto 模式的回落落点——零依赖）
      - "passthrough": 无隔离（受信环境）
      - "capability_guard": 能力守卫（不隔离进程，仅强制能力级别）

    Args:
        mode: 沙箱模式
        work_dir: 工作目录
        timeout: 默认超时（秒）
        env_whitelist: 环境变量白名单（subprocess 模式；None = 内置 30 项）
        memory_limit / pids_limit: Docker 容器限额（2026-10-19 提配置面——
            `[sandbox] memory_limit` / `pids_limit`；仅 docker 档生效）
        max_capability_level: capability_guard 上限（read/write/network/execute
            ——2026-08-14 接线：此前工厂不支持传参，toml 配置不可达）
        docker_available: **可用性结论注入**（**依赖倒置**——2026-10-13）：
            `None`（默认）= 自行探测；`True` / `False` = 采用调用方给定的结论
            （**跳过 `docker info` 子进程探测**——该探测在目标不可达时会**阻塞到
            timeout**）。core **不读任何外部目录 / 配置**。
        docker_reason: 注入结论的原因文本（`docker_available` 非 None 时用于降级
            告警文案；空串 = 无原因说明）

    Returns:
        SandboxRunner 实例

    Raises:
        ValueError: 未知模式
    """
    if mode == "passthrough":
        return SandboxRunner()
    if mode == "capability_guard":
        # 2026-08-14（生产就绪）：max 上限低于 execute 时显式告警——
        # 此前默认 write 静默拒绝全部 shell/execute 级工具（shell_tool
        # 声明 capability_level="execute"——"配置后 shell 全拒"的迷惑行为
        # 且零提示）。告警说明原因与解法（配置即用原则）：
        # toml [sandbox] max_capability_level = "execute" 或代码传参
        if not capability_allows(max_capability_level, "execute"):
            import warnings
            warnings.warn(
                f"[沙箱] capability_guard 上限 {max_capability_level} 将拒绝 "
                f"execute 级工具（shell_execute 等——shell 工具声明 execute）。"
                f"如需允许：toml [sandbox] 设 max_capability_level = \"execute\""
                f"（或代码 create_sandbox(max_capability_level=\"execute\")）。",
                stacklevel=2,
            )
        return CapabilitySandboxRunner(
            max_capability_level=max_capability_level)
    if mode == "docker":
        return DockerSandbox(work_dir=work_dir or ".", timeout=timeout,
                             require_docker=True,
                             docker_available=docker_available,
                             docker_reason=docker_reason,
                             env_whitelist=env_whitelist,
                             memory_limit=memory_limit, pids_limit=pids_limit)
    if mode == "auto":
        # docker 可用性**可注入**（2026-10-13 P2 依赖倒置）：调用方（产品层）可给
        # 缓存结论 ⇒ 跳过 `docker info` 子进程探测（实测该探测占启动 5.1s）。
        # None = 自行探测（平台默认语义逐字不变）。
        if docker_available is None:
            available, _reason = DockerSandbox.docker_check()
        else:
            available, _reason = bool(docker_available), docker_reason
        if available:
            # 已知可用 ⇒ 构造时**不再探测**（`docker_available=True` 透传）
            return DockerSandbox(work_dir=work_dir or ".", timeout=timeout,
                                 docker_available=True, docker_reason=_reason,
                                 env_whitelist=env_whitelist,
                                 memory_limit=memory_limit, pids_limit=pids_limit)
        # Docker 不可用：回落进程级（首次创建时提示一次）
        import warnings
        warnings.warn(
            "[沙箱] 未检测到可用的 Docker 环境，已回落为进程级沙箱（SubprocessSandbox）。"
            "如需强隔离，请安装 Docker Desktop（Windows/WSL2）或 Docker Engine。",
            stacklevel=2,
        )
    if mode in ("auto", "subprocess"):
        return SubprocessSandbox(
            work_dir=work_dir,
            timeout=timeout,
            env_whitelist=env_whitelist,
        )
    raise ValueError(f"Unknown sandbox mode: {mode!r}. Use auto/docker/subprocess/passthrough/capability_guard.")


class DockerSandbox(SandboxRunner):
    """Docker 强隔离沙箱——docker CLI 薄封装（复用 Docker 引擎，零 Python 依赖）。

    设计来源：
    - OpenAI Agents SDK DockerSandbox（隔离语义）、Codex SandboxPolicy（三模式）、
      smolagents DockerExecutor（镜像可配置）
    - 我们不实现容器生命周期管理/PTY/archive——那些是产品级基础设施，
      教学定位只做"安全调用参数"（薄轮子，把深度留给 Docker 引擎）

    三模式（对齐 Codex SandboxPolicy）：
    - read_only：工作区只读挂载 + 网络禁用（最强保护，适合只读任务）
    - workspace_write（默认）：工作区可写 + 网络禁用（agent 正常工作的标准模式）
    - full：工作区可写 + 网络可用（风险最高，须显式启用）

    环境检测（三层）：
    - docker CLI + daemon（Docker Desktop / Linux / macOS）→ 正常启用
    - 仅 WSL 内 docker（Windows 侧无 CLI）→ 提示用户（路径映射风险，不自动启用）
    - 无 docker → auto 静默降级 + 提示；docker 强制模式明确警告（声明沙盒受限）

    安全配置（生产级参数纪律）：
    - --network none（full 模式除外）
    - --cap-drop ALL --security-opt no-new-privileges（防提权）
    - --user（非 root 运行，默认 1000:1000）
    - --memory / --pids-limit（资源限制）
    - --read-only 根文件系统（workspace_write 挂 /tmp）
    - 超时 → docker kill（容器进程树由引擎清理，比宿主进程树更干净）
    - 不挂载 docker socket（防 docker-in-docker 逃逸）

    缓存安全：沙箱只影响工具执行过程，零消息字节影响。
    """

    name = "docker"

    MODES = ("read_only", "workspace_write", "full")

    def __init__(
        self,
        *,
        work_dir: str = ".",
        image: str = "python:3.12-slim",
        mode: str = "workspace_write",
        require_docker: bool = False,
        user: str = "1000:1000",
        memory_limit: str = "512m",
        pids_limit: int = 256,
        timeout: int = 30,
        docker_available: bool | None = None,
        docker_reason: str = "",
        env_whitelist: list[str] | None = None,
    ) -> None:
        """初始化。

        Args:
            work_dir: 工作区目录（挂载到容器 /workspace）
            image: 容器镜像（默认 python:3.12-slim，可自建）
            mode: 三模式之一（read_only / workspace_write / full）
            require_docker: True = 强制模式（无 Docker 时明确警告）；False = 静默降级
            user: 容器内运行用户（默认非 root）
            memory_limit: 内存上限（docker --memory）
            pids_limit: 进程数上限（docker --pids-limit）
            timeout: 默认超时（秒）

        Raises:
            ValueError: mode 非法
        """
        if mode not in self.MODES:
            raise ValueError(f"Unknown docker sandbox mode: {mode!r}. Use {self.MODES}.")
        self.work_dir = os.path.realpath(work_dir)
        self.image = image
        self.mode = mode
        self.user = user
        self.memory_limit = memory_limit
        self.pids_limit = pids_limit
        self.timeout = timeout

        # 环境检测：可用则正常；不可用按 require_docker 决定警告级别
        # 2026-10-13（P2）：`docker_available` 非 None ⇒ 采用调用方结论（**不探测**
        # ——产品层缓存注入；None = 自行探测，平台默认语义不变）。
        self._degraded = False
        self._fallback: SandboxRunner | None = None
        if docker_available is None:
            available, reason = self.docker_check()
        else:
            available, reason = bool(docker_available), docker_reason
        if not available:
            self._degraded = True
            self._fallback = SubprocessSandbox(
                work_dir=self.work_dir, timeout=timeout,
                env_whitelist=env_whitelist)
            import warnings
            level = "警告" if require_docker else "提示"
            note = (
                "[沙箱受限] 您强制声明了 docker 沙盒，但" if require_docker
                else "[沙箱] 未检测到可用的 Docker 环境，"
            )
            warnings.warn(
                f"{note}{reason}。\n"
                f"已降级为进程级沙箱（SubprocessSandbox）——{level}：当前隔离级别受限，"
                "无法提供容器级文件/网络隔离。\n"
                "  可选方案："
                "① 安装 Docker Desktop（Windows/WSL2，Windows 侧 CLI 直接可用）；"
                "② 直接在 WSL 发行版内运行本程序（docker 原生可用，Codex 同款模式）。",
                stacklevel=2,
            )

    # ---- 环境检测 ----

    @staticmethod
    def docker_check() -> tuple[bool, str]:
        """检测 Docker 可用性。返回 (可用, 不可用原因)。

        检测顺序：
        1. Windows 侧 docker CLI（Docker Desktop / Linux / macOS 原生）
        2. 仅 WSL 内 docker（Windows 侧无 CLI）→ 提示（不自动启用）
        3. daemon 运行状态（docker info）

        Returns:
            (可用, 原因字符串)；可用时原因为空
        """
        import shutil

        if shutil.which("docker") is None:
            # 补充检测：WSL 内的 docker（仅提示，路径映射风险不自动启用）
            if sys.platform == "win32" and shutil.which("wsl") is not None:
                try:
                    # 2026-08-17（管道输入被抢修复——实测根因）：wsl 子进程
                    # stdin 默认继承父进程——WSL 初始化会**读走父进程 stdin**
                    # （管道输入被吞——CLI 管道对话"时跑时不跑"；实测
                    # wsl -e docker --version 后父 stdin 读到 EOF）。探测
                    # 不需要 stdin——DEVNULL 隔离（wsl 无法读父输入）
                    probe = subprocess.run(
                        ["wsl", "-e", "docker", "--version"],
                        capture_output=True, timeout=5,
                        stdin=subprocess.DEVNULL,
                    )
                    if probe.returncode == 0:
                        return False, (
                            "检测到 WSL 内的 Docker，但 Windows 侧没有 docker CLI"
                            "（不支持 Windows→WSL 自动转发：路径映射/权限/性能风险，参考项目零先例）。"
                            "请安装 Docker Desktop（Windows 侧 CLI），或直接在 WSL 内运行本程序。"
                        )
                except Exception:
                    pass
            return False, "未安装 Docker（未找到 docker CLI）"

        # daemon 是否运行（Docker Desktop 未启动 / 引擎未运行）
        # 2026-10-13：timeout 3s → **1s**——目标不可达时 `docker info` 会**卡满
        # timeout**（可达时应答 <0.5s）⇒ 取较短超时以缩短"不可用路径"的阻塞。
        # （跨进程缓存由**调用方**负责——core 零约定，不写任何外部目录。）
        try:
            probe = subprocess.run(
                ["docker", "info"],
                capture_output=True, timeout=1.0,
                text=True,
                # 2026-08-17：同 wsl 探测——启动期子进程统一 stdin 隔离
                # （探测类命令不需要父 stdin——防读走管道输入）
                stdin=subprocess.DEVNULL,
            )
        except Exception as exc:
            return False, f"Docker daemon 不可达（{exc}）"
        if probe.returncode != 0:
            # 2026-08-14（WSL 实测）：daemon 在跑但 CLI 无 socket 权限
            # （permission denied）时此前误报"daemon 未运行"——诊断误导。
            # 区分权限问题与真未运行（WSL 内非 root 用户不在 docker 组
            # 是典型场景）
            stderr = (probe.stderr or "").lower()
            if "permission denied" in stderr:
                return False, (
                    "docker CLI 权限不足（daemon socket 拒绝访问——当前用户"
                    "不在 docker 组）。解决：sudo usermod -aG docker $USER "
                    "后重新登录，或用 sudo 运行本程序。"
                )
            return False, "Docker daemon 未运行（Docker Desktop 未启动？）"
        return True, ""

    # ---- 执行 ----

    def _docker_run_args(self, exec_cwd: str) -> list[str]:
        """构建 docker run 安全参数（生产级配置纪律）。"""
        args = ["run", "--rm"]
        # 资源限制
        args += ["--memory", self.memory_limit, "--pids-limit", str(self.pids_limit)]
        # 防提权
        args += ["--cap-drop", "ALL", "--security-opt", "no-new-privileges"]
        # 非 root 运行
        if self.user:
            args += ["--user", self.user]
        # 工作区挂载（三模式）
        mount = f"{self.work_dir}:/workspace"
        if self.mode == "read_only":
            mount += ":ro"
            args += ["--read-only"]
        elif self.mode == "workspace_write":
            args += ["--read-only", "--tmpfs", "/tmp"]
        # 网络（full 模式才放开）
        if self.mode != "full":
            args += ["--network", "none"]
        args += ["-v", mount, "-w", "/workspace"]
        return args

    def run_command(
        self,
        command: str,
        *,
        cwd: str | None = None,
        timeout: int | None = None,
        request: SandboxRequest | None = None,
        encoding: str = "utf-8",
        proc_registry: set | None = None,
    ) -> SandboxResult:
        """在隔离容器中执行 shell 命令。

        隔离：容器边界（文件/网络/进程）+ 资源限制 + 超时 kill。
        降级：Docker 不可用时走 SubprocessSandbox（构造时已警告）。

        Args:
            command: Shell 命令
            cwd: 工作目录（容器内固定 /workspace——2026-08-14 P3 边角
                注明：与 work_dir 不同时仅用于宿主侧目录校验/cidfile 落盘，
                容器内不生效；子目录映射待 Docker 沙箱启用期实现）
            timeout: 超时秒数
            request: 沙箱请求（可选）
            encoding: 输出解码编码（容器内 Linux UTF-8——接受但固定
                utf-8，GBK 回退不适用于容器）
            proc_registry: 可取消资源注册集（2026-08-18——工具取消内核：
                注册自定义取消回调——杀 docker CLI + docker kill 容器——
                容器残留不落孤儿；None = 不注册）

        Returns:
            SandboxResult
        """
        if self._degraded:
            return self._fallback.run_command(command, cwd=cwd, timeout=timeout,
                                              request=request,
                                              proc_registry=proc_registry)

        exec_cwd = cwd or self.work_dir
        effective_timeout = _resolve_timeout(timeout, self.timeout)
        metadata: dict[str, Any] = {
            "mode": "docker",
            "image": self.image,
            "sandbox_mode": self.mode,
            "work_dir": exec_cwd,
        }
        # cwd 语义分裂显式化（2026-08-14 P3 边角）：cwd 与挂载根不同时，
        # 容器内仍执行于 /workspace（与 SubprocessSandbox 尊重 cwd 的语义
        # 分裂——此前静默忽略）。metadata 标记 + 告警（不改变执行行为：
        # 子目录映射是启用期功能，当前环境无 Docker 回落 Subprocess——
        # "潜伏"项按登记处理）
        if exec_cwd and os.path.abspath(exec_cwd) != os.path.abspath(self.work_dir):
            metadata["cwd_note"] = (
                "cwd 与 work_dir 不同——容器内固定 /workspace（当前版本不映射子目录）"
            )
            import warnings
            warnings.warn(
                f"[沙箱] Docker 模式 cwd={exec_cwd} 与 work_dir={self.work_dir} "
                f"不同——容器内仍在 /workspace 执行（与 SubprocessSandbox 语义"
                f"分裂，子目录映射待启用期实现）。",
                stacklevel=2,
            )

        # 首次运行自动拉取镜像（失败给出明确错误）
        try:
            pull = subprocess.run(
                ["docker", "image", "inspect", self.image],
                capture_output=True, timeout=10,
            )
            if pull.returncode != 0:
                subprocess.run(
                    ["docker", "pull", self.image],
                    capture_output=True, timeout=120,
                )
        except Exception as exc:
            from deeparche.core.errors import TOOL_CRASH
            return SandboxResult(status="error", error=f"Docker 镜像检查失败: {exc}",
                                 runner_name=self.name, metadata=metadata,
                                 error_code=TOOL_CRASH)

        # work_dir 必须存在（挂载点 + cidfile 目录）；不存在则自动创建（H9 实测修复）
        if exec_cwd and not os.path.isdir(exec_cwd):
            try:
                os.makedirs(exec_cwd, exist_ok=True)
            except OSError as exc:
                return SandboxResult(status="error", error=f"工作目录不可用: {exc}",
                                     runner_name=self.name, metadata=metadata)

        # --cidfile：记录容器 id，超时时强制 kill（--rm 不保证清理被杀客户端的容器）
        # 位置：必须在 docker run 之后（docker CLI 顶层不认识 --cidfile——H9 实测修复）；
        # docker run 要求 cidfile 不存在——先删除占位文件（H9 实测残留冲突修复）
        import tempfile
        cid_file = tempfile.NamedTemporaryFile(delete=False, suffix=".cid", dir=exec_cwd)
        cid_path = Path(cid_file.name)
        cid_file.close()
        try:
            os.unlink(cid_path)
        except OSError:
            # 占位文件删除失败保持静默：docker run 会以 "cidfile exists"
            # 显式报错（下游可见——C2 2026-09-16 与清理失败告警区分）
            pass
        # 2026-08-06（D4 语义说明）：容器内以 `sh -c` 执行——**Linux sh 语义**。
        # 模型被引导为 PowerShell 语法（宿主 Windows）——容器内 PowerShell 命令
        # 会报错（错误详情已写入 error 字段——模型可感知并调整 bash 语法）；
        # 语义矛盾待 Docker 沙箱真正启用时解决（当前环境无 Docker 回落 Subprocess）。
        args = ["docker", *self._docker_run_args(exec_cwd), "--cidfile", str(cid_path),
                self.image, "sh", "-c", command]
        # 2026-08-18（工具取消内核——Docker 接入）：Popen + 自定义取消回调
        # ——取消时杀 docker CLI 进程 + docker kill 容器（容器残留清理——
        # 对齐超时路径语义；纯 kill CLI 会残留容器——孤儿进程不落）
        proc_holder: dict[str, Any] = {}
        cancelled = threading.Event()

        def _cancel_cb() -> None:
            # 顺序关键（2026-08-18 WSL 实测）：**先取 cid 再杀 CLI**——
            # cidfile 由 docker CLI 进程写入——先杀 CLI 则 cidfile 永不
            # 写入 → 容器孤儿残留（docker ps 实测）。正确顺序：
            # ① 轮询 cidfile（5s 有界——docker run 启动即写）
            # ② docker kill + rm 容器（容器死 → CLI 客户端自动退出 →
            #    管道关闭 → communicate 立即返回）
            # ③ CLI 兜底 kill（容器已死——保险）
            cancelled.set()
            proc = proc_holder.get("proc")
            if proc is None:
                # 进程尚未启动：只记录取消，由启动前/后检查收口（不阻塞调用方）。
                return
            cid = ""
            deadline = time.time() + 5
            while time.time() < deadline:
                try:
                    cid = cid_path.read_text(encoding="utf-8").strip()
                    if cid:
                        break
                except Exception:
                    # 预期状态：docker CLI 尚未写入 cidfile——轮询等待，
                    # 非错误（C2 2026-09-16：此处保持静默，与清理失败区分）
                    pass
                time.sleep(0.05)
            if cid:
                _docker_container_cleanup(cid, "取消")
            try:
                proc.kill()
            except Exception as exc:
                if proc.poll() is None:
                    import warnings
                    warnings.warn(
                        f"[沙箱] 取消路径 proc.kill 失败: {exc}"
                        "——CLI 进程可能残留", RuntimeWarning)

        if proc_registry is not None:
            proc_registry.add(_cancel_cb)
        try:
            if cancelled.is_set():
                from deeparche.core.errors import TOOL_CANCELLED
                return SandboxResult(
                    status="error", error="命令已取消",
                    runner_name=self.name, metadata=metadata,
                    error_code=TOOL_CANCELLED)
            proc = subprocess.Popen(
                args,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                text=True, encoding="utf-8", errors="replace",
            )
            proc_holder["proc"] = proc
            if cancelled.is_set():
                _cancel_cb()
            try:
                stdout, stderr = proc.communicate(timeout=effective_timeout)
            except subprocess.TimeoutExpired:
                # 超时：强制清理容器（docker run 客户端被杀时容器可能残留）
                try:
                    cid = cid_path.read_text(encoding="utf-8").strip()
                except Exception as exc:
                    cid = ""
                    import warnings
                    warnings.warn(
                        f"[沙箱] 超时路径读取 cidfile 失败: {exc}"
                        "——容器可能残留（无法定位）", RuntimeWarning)
                if cid:
                    _docker_container_cleanup(cid, "超时")
                from deeparche.core.errors import TOOL_TIMEOUT
                return SandboxResult(
                    status="error",
                    error=f"Command timed out after {effective_timeout}s (docker sandbox)",
                    runner_name=self.name,
                    metadata={**metadata, "timed_out": True},
                    error_code=TOOL_TIMEOUT,
                )
            result = proc
            metadata["exit_code"] = result.returncode
            output = stdout
            if stderr:
                output += stderr
            if result.returncode != 0:
                # 错误详情补全（2026-08-05 与 SubprocessSandbox 统一——
                # 此前 error=None → 工具输出 "Error: None"——实际错误在
                # stdout/stderr 中被丢弃；容器内为 Linux sh 语义——PowerShell
                # 语法命令会在此报错（模型可感知并调整 bash 语法））
                detail = (stderr or stdout or "").strip()[:500]
                return SandboxResult(
                    status="error", error=detail or f"exit code {result.returncode}",
                    value=output, runner_name=self.name, metadata=metadata,
                )
            return SandboxResult(status="ok", value=output, runner_name=self.name, metadata=metadata)
        except Exception as exc:
            from deeparche.core.errors import TOOL_CRASH
            return SandboxResult(status="error", error=str(exc),
                                 runner_name=self.name, metadata=metadata,
                                 error_code=TOOL_CRASH)
        finally:
            if proc_registry is not None:
                proc_registry.discard(_cancel_cb)
            try:
                cid_path.unlink(missing_ok=True)
            except OSError as exc:
                # C2 2026-09-16：清理失败可见（cidfile 残留不静默）
                import warnings
                warnings.warn(
                    f"[沙箱] cidfile 清理失败（{cid_path}）: {exc}",
                    RuntimeWarning)
