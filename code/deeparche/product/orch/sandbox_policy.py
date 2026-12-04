"""沙箱失败策略（产品层单点——2026-09-18 批 A 硬化）。

语义：[sandbox].failure 决定"沙箱创建失败"时两面（CLI 交互 / 服务面）的行为——

- ``raise``：向上抛错（fail fast）——调用方必须知道"当前没有沙箱保护"；
  服务面（ProductRuntime）**默认**（保持 0.8.0 审计 B3 语义）；
- ``fallback``：可见降级——warn 告警 + shell 直连（sandbox=None）；
  CLI 交互**默认**（保持现状：继续可用，风险可见）。

设计要点：
- **默认行为不变**：未配置 → 各面沿用各自现状默认（face_default）；
- **显式配置才改变**：`[sandbox].failure = "raise" | "fallback"` 一面生效、
  两面同语义（同经本模块——单源映射）；
- **禁止静默直连**：fallback 分支必须调用方可见（warn 回调——CLI 经 emit、
  服务面经 warnings）；
- 非法值 fail-visible（ValueError——不静默回默认）。
"""

from __future__ import annotations

from typing import Any, Callable

SANDBOX_FAILURE_VALUES = ("raise", "fallback")


def resolve_sandbox_failure(sandbox_cfg: dict | None, *, face_default: str,
                            where: str = "") -> str:
    """解析 [sandbox].failure（单源——两面共用）。

    Args:
        sandbox_cfg: toml [sandbox] 节
        face_default: 未配置时的本面默认（CLI="fallback" / Runtime="raise"）
        where: 错误定位前缀（可选）

    Returns:
        "raise" | "fallback"

    Raises:
        ValueError: 配置值非法（fail-visible——不静默回默认）
    """
    raw = (sandbox_cfg or {}).get("failure")
    if raw is None:
        return face_default
    value = str(raw).strip().lower()
    if value not in SANDBOX_FAILURE_VALUES:
        hint = f"——{where}" if where else ""
        raise ValueError(
            f"[sandbox].failure 非法: {raw!r}（可选: "
            f"{' / '.join(SANDBOX_FAILURE_VALUES)}）{hint}")
    return value


#: docker 探测结论的**跨进程缓存**（2026-10-13 P2 启动优化）。
#: **只缓存"不可用"结论**：Docker Desktop 未运行时 `docker info` 会卡满 timeout
#: （实测该探测占启动总耗时 5.1s）；"可用"时探测只需 <0.5s ⇒ 不缓存，
#: 保证 Docker 一旦启动**下次启动立刻识别**（缓存不会让"可用"迟到）。
_DOCKER_PROBE_TTL_S = 600.0
_DOCKER_PROBE_FILENAME = "sandbox_probe.json"


def _docker_probe_path(work_dir: str):
    """探测缓存落点（`<work_dir>/.deeparche/sandbox_probe.json`——与既有旁路产物同源）。"""
    from deeparche.product.orch.paths import local_path

    return local_path(work_dir, _DOCKER_PROBE_FILENAME)


def _read_docker_probe(work_dir: str) -> str | None:
    """读"docker 不可用"结论（TTL 内）⇒ 原因文本；否则 `None`（需要真探测）。

    任何异常（文件缺失 / 损坏 / 时间戳非法）都按**未命中**处理——缓存是优化，
    不是正确性依赖。
    """
    import json
    import time

    try:
        data = json.loads(_docker_probe_path(work_dir).read_text(encoding="utf-8"))
        if time.time() - float(data.get("ts") or 0) > _DOCKER_PROBE_TTL_S:
            return None
        if data.get("available"):
            return None              # 只缓存"不可用"（见上：可用时探测很快）
        return str(data.get("reason") or "（缓存：Docker 不可用）")
    except Exception:                                                # noqa: BLE001
        return None


def _write_docker_probe(work_dir: str, available: bool, reason: str) -> None:
    """写探测缓存（**只写"不可用"**；失败不阻断——缓存是优化）。"""
    import json
    import time

    if available:
        return
    try:
        p = _docker_probe_path(work_dir)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps({"ts": time.time(), "available": False,
                                 "reason": reason}, ensure_ascii=False),
                     encoding="utf-8")
    except Exception:                                                # noqa: BLE001
        pass


def resolve_sandbox_env_whitelist(toml_config: dict | None) -> list[str] | None:
    """`[sandbox]` 子进程环境变量白名单（2026-10-19 用户裁定——提配置面）。

    此前 `SubprocessSandbox.env_whitelist` **在产品路径根本不可达**
    （`build_sandbox` 无该形参、不传）⇒ 用户自定义环境变量（代理/工具链等）
    在子进程里一律不可见。现补全透传链。

    组合语义（产品层 `config_compose` 单源）：
    - `env_whitelist = [...]`：内置白名单 + 追加（默认 extend）
    - `env_whitelist_mode = "replace"`：完全覆盖（空表 = 一个都不传）
    - 旧 `env_whitelist_extend/_replace` 不识别/读取。

    Returns:
        None ⇒ 用 core 内置白名单（未配置）；list ⇒ 生效白名单
    """
    from deeparche.product.orch.config_compose import resolve_env_whitelist

    return resolve_env_whitelist(toml_config)


def resolve_sandbox_limits(toml_config: dict | None) -> dict:
    """`[sandbox]` 执行/容器限额（2026-10-19 用户裁定——提配置面）。

    此前 `SandboxRunner` 的执行默认超时**硬编码 30**（未显式传 timeout 的调用
    必被杀）、Docker 的 `memory_limit="512m"` / `pids_limit=256` 也写死 ⇒ 用户
    既改不了也看不到。

    键（**未配置的键不出现在返回值里**——由 core 默认兜底）：
    - `timeout_s`（int，秒；>0）——执行默认超时（core 默认 600）
    - `memory_limit`（str，docker `--memory`；默认 "512m"）
    - `pids_limit`（int，docker `--pids-limit`；默认 256）
    """
    sec = (toml_config or {}).get("sandbox") or {}
    if not isinstance(sec, dict):
        return {}
    out: dict = {}
    raw_t = sec.get("timeout_s")
    if raw_t is not None:
        try:
            tv = int(raw_t)
        except (TypeError, ValueError):
            raise ValueError(f"[sandbox] timeout_s 必须是正整数（秒），实际 {raw_t!r}")
        if tv <= 0:
            raise ValueError(f"[sandbox] timeout_s 必须 > 0（秒），实际 {tv}")
        out["timeout"] = tv
    if sec.get("memory_limit") is not None:
        out["memory_limit"] = str(sec.get("memory_limit"))
    raw_p = sec.get("pids_limit")
    if raw_p is not None:
        try:
            pv = int(raw_p)
        except (TypeError, ValueError):
            raise ValueError(f"[sandbox] pids_limit 必须是正整数，实际 {raw_p!r}")
        if pv <= 0:
            raise ValueError(f"[sandbox] pids_limit 必须 > 0，实际 {pv}")
        out["pids_limit"] = pv
    return out


def build_sandbox(*, mode: str, work_dir: str, max_capability_level: str,
                  failure: str, warn: Callable[[str], None],
                  env_whitelist: list[str] | None = None,
                  limits: dict | None = None) -> Any:
    """创建沙箱并按失败策略处理（两面同源——统一 try/策略/告警）。

    Args:
        mode: 沙箱模式（"auto"/"subprocess"/"passthrough"/"docker"/
            "capability_guard"——与 create_sandbox 同参）
        work_dir: 工作区基准
        max_capability_level: 能力上限
        failure: "raise" | "fallback"（见 resolve_sandbox_failure）
        warn: 降级告警回调（fallback 分支必调——禁止静默直连）

    Returns:
        沙箱实例；fallback 分支失败时 None（shell 直连）

    Raises:
        Exception: failure="raise" 时原样上抛 create_sandbox 的异常

    缓存（2026-10-13 P2）：`auto` 档先查**跨进程探测缓存**（只记"不可用"，TTL
    600s）⇒ 命中即零探测（省实测 5.1s）；未命中才真探测并写缓存。显式
    `mode="docker"` **绕过缓存**（用户显式要求 docker ⇒ 必须给准确结论）。
    探测结论经 `docker_available` **注入** core（依赖倒置——core 零约定，
    不读产品目录）；`create_sandbox` 内不再重复探测。
    """
    from deeparche.core.sandbox import DockerSandbox, create_sandbox

    docker_available: bool | None = None
    docker_reason = ""
    if mode == "auto":
        _cached = _read_docker_probe(work_dir)
        if _cached is not None:
            docker_available, docker_reason = False, _cached
        else:
            docker_available, docker_reason = DockerSandbox.docker_check()
            _write_docker_probe(work_dir, docker_available, docker_reason)
    try:
        return create_sandbox(
            mode=mode, work_dir=work_dir,
            max_capability_level=max_capability_level,
            docker_available=docker_available, docker_reason=docker_reason,
            env_whitelist=env_whitelist, **(limits or {}))
    except Exception as exc:
        if failure == "raise":
            raise
        warn(f"沙箱不可用（{exc}），shell 直连执行")
        return None
