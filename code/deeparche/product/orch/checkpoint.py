"""
检查点与代码回滚——git 快照仓库方案（对齐 Kilo Snapshot 服务，零用户 git 冲突）。

设计来源：kilocode packages/opencode/src/snapshot/index.ts + kilocode/session/revert.ts

根本矛盾与解法：
- 回滚需要"快照文件状态"，但不能触碰用户的 git 状态（index/HEAD/stash/未提交修改）
- 解法：独立快照仓库——所有 git 命令用 `--git-dir {snapshot}` 指向
  【我们自己的仓库】（.deeparche/snapshot/），`--work-tree {work_dir}` 指向用户目录。
  git 引擎复用（diff/对象存储/checkout），但仓库本体与用户 .git 完全隔离——
  用户的 index/HEAD/分支/stash 零操作。

能力：
- SnapshotRepo：快照仓库（baseline / checkpoint / revert / diff_files / list_checkpoints）
- extract_changed_files()：从会话消息提取 agent 变更的文件
  （对齐 Kilo files()：只恢复指定文件组，不 checkout 完整树）

比 Kilo 更通用的点：用户项目【不需要是 git 仓库】——快照仓库自带 git
（Kilo 要求项目 vcs=git；我们只需系统装有 git）。

职责边界：
- 编排层（依赖会话/工作区概念）；内核零改动；展示层提供 /checkpoint /revert 命令

使用方式：
    repo = SnapshotRepo(work_dir)          # 会话开始
    baseline = repo.baseline()             # 基线（会话开始时的工作区状态）
    cp = repo.checkpoint("before-refactor")# 检查点（用户/CLI 触发）
    repo.revert(baseline, ["src/a.py"])    # 回滚指定文件到基线
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
import contextlib
import time
import uuid
from deeparche.builtin.file_io import (
    FidelityError,
    normalize_text_encodings,
    read_text,
)
from deeparche.builtin.file_tools import SKIP_DIRS
from deeparche.builtin.ignore_rules import IgnoreRules, load_ignore_rules
from deeparche.core.types import Part, Usage
from deeparche.core.atomic import replace_with_retry
# S3 2026-09-12（单源上收）：纯函数迁平台 orch/messages.py——产品侧 re-export
# （CLI 渲染/回滚/tests 既有导入路径继续可用；实现不得复制）
from deeparche.orch.messages import parse_tool_arguments  # noqa: F401,E402
from deeparche.product.orch import paths
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class RevertResult:
    """回滚结果统计。"""
    restored: list[str] = field(default_factory=list)  # 已恢复的文件
    deleted: list[str] = field(default_factory=list)   # 已删除的文件（快照中不存在）
    failed: list[str] = field(default_factory=list)    # 失败的文件
    #: **保留现状**的文件——从未进入过任何快照（被快照策略排除）。
    #: 这类文件"不在快照里"不是"当时不存在"，删除它就是数据丢失，故跳过。
    skipped: list[str] = field(default_factory=list)

    def summary(self) -> str:
        parts = []
        if self.restored:
            parts.append(f"恢复 {len(self.restored)} 个文件")
        if self.deleted:
            parts.append(f"删除 {len(self.deleted)} 个文件")
        if self.skipped:
            parts.append(f"保留 {len(self.skipped)} 个文件（从未入过快照）")
        if self.failed:
            parts.append(f"失败 {len(self.failed)} 个文件")
        return "、".join(parts) if parts else "无变更"


# ============================================================
# 快照策略（`[snapshot]` 节——与 `[tools]` 同款 `*_mode` 惯例）
# ============================================================

#: `[snapshot].exclude_mode` 的合法取值（extend 追加 / replace 覆盖）
_EXCLUDE_MODES = ("extend", "replace")
#: on_failure 合法值（skip 默认：核心继续 + 警告；fail：中止装配）
_ON_FAILURE_MODES = ("skip", "fail")


class SnapshotUnavailable(RuntimeError):
    """快照不可用（领域化错误——`on_failure="fail"` 时抛出）。

    消息只含**产品语义**（超预算/超时/锁忙/暂存失败），不携带 git 原文
    与 Python 栈——由调用方以启动警告或干净错误呈现。
    """


@dataclass(frozen=True)
class SnapshotBaseline:
    """基线状态：active（有 commit）/ unavailable（有 reason）。"""

    status: str
    commit: str = ""
    reason: str = ""

    @property
    def available(self) -> bool:
        return self.status == "active" and bool(self.commit)


def windows_pid_alive(pid: int, kernel32, get_last_error) -> bool:
    """Windows 进程存活判定（纯 helper——可注入 mock kernel32）。

    只查询，不向目标进程发信号；`ERROR_ACCESS_DENIED`（活进程但无权
    查询）视为存活；`GetExitCodeProcess` 失败按存活处理（保守）。
    """
    import ctypes
    from ctypes import wintypes

    process_query_limited = 0x1000
    still_active = 259
    error_access_denied = 5
    # 显式 argtypes/restype：64 位 HANDLE 不能被默认 c_int 截断。
    kernel32.OpenProcess.argtypes = [
        wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.GetExitCodeProcess.argtypes = [
        wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    handle = kernel32.OpenProcess(process_query_limited, False, int(pid))
    if not handle:
        return get_last_error() == error_access_denied
    try:
        code = wintypes.DWORD()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return True                    # 查询失败——按存活处理
        return int(code.value) == still_active
    finally:
        kernel32.CloseHandle(handle)


@dataclass(frozen=True)
class SnapshotSettings:
    """快照策略（`[snapshot]` 节解析结果——**默认值即最安全档**）。

    默认值取向（2026-10-15 用户裁定："默认我们不做限制"）：

    - `max_file_size = 0`（**不限**）——快照存在的意义是"能把 agent 改过的
      东西还原回来"。把文件排除在快照之外，`/revert` 就无从还原它（旧实现
      甚至会**直接删除**"快照中不存在"的路径——见 `revert()` 的删除分支），
      即"没有快照包含导致数据丢失"。故大小上限是**用户显式开启**的选项。
    - 排除集只取 `SKIP_DIRS`（构建/依赖噪声目录），**不取 `SKIP_FILES`**：
      `.env` 等属于"模型别读"的**读取策略**，不是"别进快照"的**快照策略**
      ——agent 若改了它，快照仍应能还原。要排除就写 `[snapshot].exclude`。
    - `gitignore = True`（加载工作区 `.gitignore`）——关闭会让快照收进
      `node_modules` 级的目录（代价见示例配置里的警示注释）。
    """

    enabled: bool = True
    max_file_size: int = 0
    exclude: tuple[str, ...] = ()
    exclude_mode: str = "extend"
    gitignore: bool = True
    # 2026-11-13（OUT-000236 / PLAN-194）：启动边界——0 = 不限（保持历史），
    # 显式预算才在 baseline 前预检；超预算/超时/锁忙默认降级为 skip。
    max_files: int = 0
    max_total_bytes: int = 0
    stage_timeout_s: int = 30
    on_failure: str = "skip"

    def exclude_patterns(self) -> list[str]:
        """排除模式（gitignore 语法）。

        `extend`（默认）= 内置集 + 追加；`replace` = 仅用追加列表
        ——**空列表即"不排除任何路径"**（用户 2026-10-15 明确要求）。

        内置集 = `SKIP_DIRS`（与文件工具同源的跳过目录）+ 本地级目录
        （`paths.LOCAL_DIR`）。后者必须在内：`.deeparche/sessions/*.json`
        **每轮都变**，不排除则候选集永不为空 ⇒ 早退失效、且会话数据被收进快照。

        ⚠ `replace` 会**连内置集一起换掉**（含 `.deeparche/`）——除快照仓库
        自身（结构性排除，见 `_in_snapshot_repo`）外不再有任何默认排除。
        """
        if self.exclude_mode == "replace":
            return list(self.exclude)
        return ([f"{d}/" for d in sorted(SKIP_DIRS)]
                + [f"{paths.LOCAL_DIR}/"]
                + list(self.exclude))


def resolve_snapshot_settings(toml_config: dict | None) -> SnapshotSettings:
    """`[snapshot]` 节 → `SnapshotSettings`（**解析单点**）。

    非法取值 ⇒ **可见告警 + 回退默认**（fail-visible——不静默忽略用户配置）。
    """
    import warnings

    raw = (toml_config or {}).get("snapshot") or {}
    if not isinstance(raw, dict):
        warnings.warn(f"[snapshot] 节不是表（{type(raw).__name__}）——回退默认")
        return SnapshotSettings()

    base = SnapshotSettings()

    def _flag(key: str) -> bool:
        val = raw.get(key)
        if val is None:
            return getattr(base, key)
        if isinstance(val, bool):
            return val
        warnings.warn(f"[snapshot] {key}={val!r} 非法（需 bool）——回退默认 "
                      f"{getattr(base, key)}")
        return getattr(base, key)

    def _nonneg(key: str, default: int, label: str) -> int:
        val = raw.get(key)
        if val is None:
            return default
        try:
            size = int(val)
        except (TypeError, ValueError):
            size = -1
        if size < 0:
            warnings.warn(f"[snapshot] {key} 非法（需 ≥ 0 的整数）"
                          f"——回退默认 {default}（{label}）")
            return default
        return size

    mode = raw.get("exclude_mode", base.exclude_mode)
    if mode not in _EXCLUDE_MODES:
        warnings.warn(f"[snapshot] exclude_mode={mode!r} 非法（需 "
                      f"{'/'.join(_EXCLUDE_MODES)}）——回退默认 {base.exclude_mode}")
        mode = base.exclude_mode

    try:
        from deeparche.product.orch.config_compose import (
            ConfigComposeError,
            resolve_list_setting,
        )
        # mode 已按既有可见告警校验/回退；此处只复用同一组合器的值解析
        # （别名冲突/非数组等错误仍在本域转为可见告警——快照是辅助能力）。
        exclude_values = resolve_list_setting(
            raw, "exclude", identity=str, path="[snapshot]", mode=mode)
    except ConfigComposeError as exc:
        warnings.warn(f"[snapshot] exclude 非法: {exc}——按空处理")
        exclude_values = []

    # 2026-11-13（OUT-000236）：预算/超时非法值回退默认（fail-visible）。
    stage_timeout = _nonneg("stage_timeout_s", base.stage_timeout_s, "秒")
    if stage_timeout <= 0:
        warnings.warn("[snapshot] stage_timeout_s 非法（需 > 0 的整数）"
                      "——回退默认 30")
        stage_timeout = base.stage_timeout_s
    on_failure = raw.get("on_failure", base.on_failure)
    if on_failure not in _ON_FAILURE_MODES:
        warnings.warn(f"[snapshot] on_failure={on_failure!r} 非法（需 "
                      f"{'/'.join(_ON_FAILURE_MODES)}）——回退默认 {base.on_failure}")
        on_failure = base.on_failure

    return SnapshotSettings(
        enabled=_flag("enabled"),
        max_file_size=_nonneg("max_file_size", base.max_file_size, "不限"),
        max_files=_nonneg("max_files", base.max_files, "文件数"),
        max_total_bytes=_nonneg("max_total_bytes", base.max_total_bytes, "字节"),
        stage_timeout_s=stage_timeout,
        on_failure=on_failure,
        exclude=tuple(str(p).strip() for p in exclude_values if str(p).strip()),
        exclude_mode=mode,
        gitignore=_flag("gitignore"),
    )


class SnapshotRepo:
    """独立快照仓库（git 旁路）——检查点与代码回滚的核心。

    实现要点（对齐 Kilo snapshot/index.ts）：
    - 快照仓库目录：{work_dir}/.deeparche/snapshot/（git init 一次）
    - 所有命令：git --git-dir {gitdir} --work-tree {work_dir}
    - 快照 = 把索引**收敛**到"当前合格集合" + commit（commit hash 即检查点）
    - 回滚 = `git checkout {hash} -- {file}`（只写工作树文件，不碰用户 index/HEAD）
    - 快照中不存在的文件 → 删除（恢复"当时不存在"状态）；**但从未进入过任何
      快照的路径不删**——那类路径属于"被策略排除"，删了就是数据丢失
    - .gitignore 尊重（`[snapshot].gitignore` 可关）；排除集见 `SnapshotSettings`
    - 大小上限**默认不限**（`[snapshot].max_file_size`，0 = 不限）

    **索引语义（2026-10-15 重构的核心不变量）**：快照仓库索引恒等于
    "工作树中当前合格的文件集合"——但每轮只对**变更集**动手（O(变更)），
    不做全量重建（O(工作区)）。见 `_candidates` / `_eligible` / `_sync_index`。
    """

    def __init__(self, work_dir: str, data_dir: str | None = None,
                 settings: SnapshotSettings | None = None,
                 text_encodings: tuple[str, ...] = ()) -> None:
        """初始化快照仓库。

        参数：
            work_dir: 用户工作目录（快照仓库的工作树）
            data_dir: 快照仓库位置（默认 {work_dir}/.deeparche/snapshot/）
            settings: 快照策略（None = 默认档——见 `SnapshotSettings`）
            text_encodings: 文件文本编码策略（`[tools.file].text_encodings`
                由 product 解析后注入；builtin/file_io 是唯一真源）
        """
        self.text_encodings = normalize_text_encodings(text_encodings)
        self.work_dir = os.path.realpath(work_dir)
        self.gitdir = (Path(data_dir) if data_dir
                       else paths.local_path(self.work_dir, paths.SNAPSHOT_DIRNAME))
        self.settings = settings or SnapshotSettings()
        self.gitdir.mkdir(parents=True, exist_ok=True)
        self._ensure_init()
        self._ensure_excludes()
        # 规则在此先算一次（构造后即可用）；**取候选集前会重读**——见
        # `_refresh_exclude_rules`（工作区的 ignore 文件在会话中会变）
        self._exclude_rules = self._load_exclude_rules()
        self._exclude_sig = self._rules_signature(self._exclude_rules)
        self._rules_changed = False
        #: 会话内是否已做过一次**全量收敛**（见 `_sweep_ignored`）
        self._swept = False
        #: 最近一次 baseline 状态（active/unavailable——装配据此降级）
        self.last_baseline: SnapshotBaseline | None = None
        #: stale index.lock 只告警一次（不刷屏）
        self._lock_warned = False

    # ---- 基础 ----

    @property
    def available(self) -> bool:
        """系统 git 是否可用。"""
        return shutil.which("git") is not None

    def _ensure_init(self) -> None:
        """首次使用时初始化快照仓库（git init + 仓库级 identity）。

        identity 只写入快照仓库自身配置（--git-dir 隔离），
        用户仓库/全局 git 配置零影响——保证无全局 identity 的环境也能提交。
        """
        if not (self.gitdir / "HEAD").exists():
            self._git("init", "--quiet")
        code, _, _ = self._git("config", "user.email")
        if code != 0:
            self._git("config", "user.email", "deeparche@snapshot.local")
            self._git("config", "user.name", "deeparche")

    def _rel_gitdir(self) -> str:
        """快照仓库相对工作树的路径（**不在**工作树内 ⇒ 空串）。"""
        try:
            rel = os.path.relpath(str(self.gitdir), self.work_dir)
        except ValueError:
            return ""                     # 跨盘（Windows）——必然不在工作树内
        if not rel or rel.startswith("..") or os.path.isabs(rel):
            return ""
        return rel.replace("\\", "/")

    def _ensure_excludes(self) -> None:
        """重写快照仓库自身的 `info/exclude`（**对工作树视图的唯一声明**）。

        两项内容：

        ① **快照仓库自身**——`--work-tree` 指向用户目录时，`.deeparche/snapshot/**`
           是**未跟踪**文件 ⇒ 每轮都进候选集（实测新仓库 19~26 条，且**只增不减**
           ——松散对象累积）。后果：`git status` 每次都要列举它们，"无变更早退"
           永不生效。写进 `info/exclude` 后 git 自己就不看它（实测候选集从 23 条
           降到 4 条）。
        ② **产品排除集**（`SnapshotSettings.exclude_patterns()`——内置 skip 目录 +
           用户追加）——写在这里让 git **自己**不走进这些目录，省掉整树遍历；
           而不是等 git 列完再由 Python 过滤。

        ⚠ 这是**快照仓库自己的**配置文件（`--git-dir` 隔离，`$GIT_DIR/info/exclude`），
        **不碰用户 `.gitignore`**——用户仓库零影响。每次构造**重写**，故配置改动
        即时生效、不残留上一轮的模式。

        写入失败不阻断（无 `info/` 目录等）——`_eligible` 的 Python 判定仍兜底。
        """
        rel = self._rel_gitdir()
        lines = ["# 由 deeparche 生成——快照仓库对工作树视图的声明（请勿手改）"]
        if rel:
            lines.append(f"/{rel}/")
        lines.extend(self.settings.exclude_patterns())
        try:
            (self.gitdir / "info" / "exclude").write_text(
                "\n".join(lines) + "\n", encoding="utf-8")
        except OSError:
            pass

    def _load_exclude_rules(self) -> IgnoreRules:
        """快照排除规则（单源：`builtin.ignore_rules`——与文件工具同一引擎）。

        = 工作区 ignore 文件（`.gitignore` 受 `[snapshot].gitignore` 开关控制；
          `.deeparcheignore` 属**内置集**，受 `exclude_mode` 控制）
        + `[snapshot].exclude`（追加模式——**最后叠加，优先级最高**，
          便于用户用 `!` 否定恢复某条）。

        排除语义与 `[tools]` 同源（同一 gitignore 语法、同一实现），但
        **配置面独立**：`[tools]` 管"模型能看见什么"，`[snapshot]` 管"什么进快照"
        ——两者的 `.gitignore` 开关需求不同（工具要能全放行做教学演示，
        快照要能单独关掉以免收进 `node_modules`）。
        """
        names: list[str] = []
        if self.settings.gitignore:
            names.append(".gitignore")
        if self.settings.exclude_mode != "replace":
            names.append(paths.IGNORE_FILENAME)
        file_rules = load_ignore_rules(self.work_dir, tuple(names),
                                       text_encodings=self.text_encodings)
        # **内置集与追加集都取自 `exclude_patterns()`**——与 `_ensure_excludes`
        # 写进 `info/exclude` 的是**同一份**（单一来源）。
        # 2026-10-16 修复：此前这里只用了 `settings.exclude`（用户追加）而**漏了
        # 内置集** ⇒ 内置排除集只对 git 生效、对 Python 判定不生效 ⇒ 两者对
        # "同一路径是否被排除"给出**相反**结论。实测后果（启动崩）：`.deeparche/`
        # 下**已跟踪**的文件被改后 —— git 认它被忽略（info/exclude 正是我们写的）、
        # 我们判它合格 ⇒ 交给 `git add` ⇒ git 拒绝（`The following paths are
        # ignored …`）⇒ `_add_batch` 抛 ⇒ **装配失败、CLI 起不来**。
        own = IgnoreRules.from_patterns(
            [(p, False) for p in self.settings.exclude_patterns()])
        # 顺序即优先级（gitignore：最后匹配生效）——文件规则在前、内置+追加在后
        return IgnoreRules(file_rules.rules + own.rules)

    def _git(self, *args: str, timeout: int = 30,
             stdin: str | None = None,
             env: dict[str, str] | None = None) -> tuple[int, str, str]:
        """执行 git 命令（--git-dir 快照仓库 + --work-tree 用户目录）。

        参数：
            stdin: 写入子进程标准输入的内容（W-UI9：pathspec-from-file 用）
            env: 额外环境变量（临时索引 `GIT_INDEX_FILE`——写操作隔离）

        返回：
            (exit_code, stdout, stderr)
        """
        cmd = ["git", "--git-dir", str(self.gitdir), "--work-tree", self.work_dir, *args]
        timeout = timeout or 30            # None ⇒ 既有默认（调用点显式传预算）
        run_env = {**os.environ, **env} if env else None
        try:
            result = subprocess.run(
                cmd,
                capture_output=True, text=True, timeout=timeout,
                encoding="utf-8", errors="replace",
                input=stdin,
                env=run_env,
                # 2026-08-16（库用法修复）：cwd = work_dir——pathspec
                # （add/diff/checkout 的文件路径）按工作树根解析，而非进程
                # cwd（第三方展示在任意 cwd 构造 SnapshotRepo 时路径不再错位）
                cwd=self.work_dir,
            )
            return result.returncode, result.stdout, result.stderr
        except KeyboardInterrupt:
            # 用户在快照期间按 Ctrl+C（如轮次自动快照的 git add 等待）——
            # 以退出码 130（SIGINT 惯例）返回，让上层判定快照失败而不是崩溃
            return 130, "", "interrupted by user"
        except Exception as exc:
            return 1, "", str(exc)

    # ---- 启动边界（OUT-000236 / PLAN-194） --------------------------

    #: 快照应用级锁等待上限（有界；超时按 on_failure 降级/抛出）
    APP_LOCK_TIMEOUT_S = 5.0
    APP_LOCK_POLL_S = 0.05
    #: 损坏/无 pid 的 `.lock` 超过该年龄视为 stale（活跃 pid 优先判定）
    APP_LOCK_STALE_S = 300.0

    @staticmethod
    def _friendly_reason(exc: BaseException) -> str:
        """把内部异常映射为**产品语义**（不含 git 原文/栈）。"""
        text = str(exc)
        if "interrupted" in text:
            return "快照暂存被中断"
        if "timed out" in text or "timeout" in text.lower():
            return "快照暂存超时——可调整 [snapshot].stage_timeout_s"
        if "index.lock" in text:
            return "快照索引被占用——稍后重试"
        return "快照暂存失败——检查工作区与 git 可用性"

    def _unavailable(self, reason: str) -> str:
        """记录不可用状态；skip 返回 ""，fail 抛领域化错误。"""
        self.last_baseline = SnapshotBaseline("unavailable", "", reason)
        if self.settings.on_failure == "fail":
            raise SnapshotUnavailable(reason)
        return ""

    def _preflight(self, *, env: dict[str, str] | None = None
                   ) -> tuple[str, list[str] | None]:
        """预算预检（**不进入 git add**）——返回 (原因, 候选列表)。

        max_files/max_total_bytes 为 0 时不限；>0 时超限即 unavailable
        （不产生任何 git 写、不产生 index.lock）。总字节按 `_eligible`
        过滤后累计（与最终 keep 集合同口径，不含 git 忽略下限的二次收窄）。

        `env` 传入临时索引：baseline 从空索引开始 ⇒ 候选集 = 全树
        （与最终索引语义一致，不依赖旧的共享索引状态）。
        """
        try:
            self._refresh_exclude_rules()
            candidates = self._candidates(env=env)
        except Exception as exc:  # noqa: BLE001
            return self._friendly_reason(exc), None
        if (self.settings.max_files > 0
                and len(candidates) > self.settings.max_files):
            return (f"文件数 {len(candidates)} 超过上限 "
                    f"{self.settings.max_files}（[snapshot].max_files）"), None
        if self.settings.max_total_bytes > 0:
            total = 0
            for rel in candidates:
                if not self._eligible(rel):
                    continue
                try:
                    st = os.stat(os.path.join(self.work_dir, rel.rstrip("/")))
                except OSError:
                    continue
                if stat.S_ISREG(st.st_mode):
                    total += st.st_size
                    if total > self.settings.max_total_bytes:
                        return (f"候选总字节超过上限 "
                                f"{self.settings.max_total_bytes}"
                                "（[snapshot].max_total_bytes）"), None
        return "", candidates

    @staticmethod
    def _pid_alive(pid: int) -> bool:
        """pid 是否存活（**只查询，不向目标进程发信号**）。

        Windows 不能用 `os.kill(pid, 0)`：Win32 实现会对任意 sig
        调用 TerminateProcess（会杀掉活跃锁持有者）⇒ 改用
        `OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION)` +
        `GetExitCodeProcess`。查询失败/access denied 都按存活处理
        （保守，不误杀；见 `windows_pid_alive`）。
        """
        if pid <= 0:
            return False
        if sys.platform == "win32":
            import ctypes
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            return windows_pid_alive(pid, kernel32,
                                      ctypes.get_last_error)
        try:
            os.kill(pid, 0)                   # POSIX：0 只做存在性检查
            return True
        except PermissionError:
            return True
        except OSError:
            return False

    def _reclaim_stale_app_lock(self, lock: Path) -> bool:
        """隔离死进程/损坏超龄的 `snapshot/.lock`（活跃锁不盲删）。

        返回 True = 锁已清理（调用方立即重试获取）；False = 仍活跃。
        规则（OUT-000237 / REVIEW-218 B2）：
        - pid 可解析：pid 存活 ⇒ 活跃；pid 已死 ⇒ 隔离；
        - pid 缺失/损坏：mtime age > APP_LOCK_STALE_S ⇒ 隔离；
        - 隔离失败 ⇒ 可见告警，不静默。
        """
        try:
            raw = lock.read_text(encoding="ascii", errors="replace")
            age = time.time() - lock.stat().st_mtime
        except FileNotFoundError:
            return True                      # 已被其他进程回收
        except OSError:
            return False
        parts = raw.split()
        pid: int | None = None
        if parts:
            try:
                pid = int(parts[0])
            except (TypeError, ValueError):
                pid = None
        stale = (not self._pid_alive(pid)) if pid is not None \
            else age > self.APP_LOCK_STALE_S
        if not stale:
            return False
        stale_path = self.gitdir / f".lock.stale.{int(time.time())}"
        try:
            replace_with_retry(lock, stale_path)
        except OSError as exc:
            import warnings
            warnings.warn(f"[snapshot] 无法隔离 stale 快照锁（{exc}）",
                          RuntimeWarning, stacklevel=2)
            return False
        import warnings
        warnings.warn(f"[snapshot] 回收 stale 快照锁（{stale_path.name}）",
                      RuntimeWarning, stacklevel=2)
        return True

    @contextlib.contextmanager
    def _app_lock(self):
        """快照应用级锁（`snapshot/.lock`；有界等待——不盲删活跃锁）。

        2026-11-13（OUT-000237）：已有 `.lock` 时读取 pid/time 判定 stale
        （死 pid / 损坏超龄 ⇒ 隔离为 `.lock.stale.<ts>` 后重试；活跃锁
        只继续等待）。取得锁后把旧版残留的共享 `index.lock` 隔离为
        `index.lock.stale.<ts>`（不删除；告警一次）。
        """
        lock = self.gitdir / ".lock"
        deadline = time.monotonic() + self.APP_LOCK_TIMEOUT_S
        acquired = False
        while not acquired:
            try:
                fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                if self._reclaim_stale_app_lock(lock):
                    continue                 # 已隔离/已消失——立即重试
                if time.monotonic() >= deadline:
                    raise SnapshotUnavailable(
                        "另一会话正在使用快照（锁等待超时）")
                time.sleep(self.APP_LOCK_POLL_S)
                continue
            try:
                os.write(fd, f"{os.getpid()} {time.time()}".encode("ascii"))
            finally:
                os.close(fd)
            acquired = True
        try:
            shared_lock = self.gitdir / "index.lock"
            if shared_lock.exists():
                stale = self.gitdir / f"index.lock.stale.{int(time.time())}"
                try:
                    replace_with_retry(shared_lock, stale)
                except OSError:
                    pass
                if not self._lock_warned:
                    self._lock_warned = True
                    import warnings
                    warnings.warn(
                        f"[snapshot] 发现残留索引锁——已隔离为 {stale.name}",
                        RuntimeWarning, stacklevel=2)
            yield
        finally:
            try:
                lock.unlink()
            except FileNotFoundError:
                pass

    @contextlib.contextmanager
    def _index_transaction(self, *, copy_existing: bool):
        """临时索引事务：写操作不触碰共享 index/index.lock。

        baseline 从空临时索引开始；checkpoint 先复制当前共享索引；
        成功 ⇒ 原子替换共享索引（有界重试）；失败/超时 ⇒ 删除 temp 与
        temp.lock（共享索引保持不变）。
        """
        shared = self.gitdir / "index"
        temp = self.gitdir / f"index.{os.getpid()}.{uuid.uuid4().hex}"
        if copy_existing and shared.exists():
            try:
                shutil.copy2(shared, temp)
            except OSError:
                pass
        try:
            yield {"GIT_INDEX_FILE": str(temp)}
            if temp.exists():
                replace_with_retry(temp, shared)
        finally:
            for path in (temp, Path(str(temp) + ".lock")):
                try:
                    path.unlink()
                except OSError:
                    pass

    # ---- 快照 ----

    def _refresh_exclude_rules(self) -> None:
        """重读工作区 ignore 规则（**每次取候选集之前**，不得只在构造期算一次）。

        为什么必须刷新（2026-10-15 行为测试 B3 暴露）：`.gitignore` /
        `.deeparcheignore` 在会话中会变——**agent 自己就会改它们**，旧实现踩过的
        正是这一类（`.python-version` 那行的行尾注释被修正后规则才真正生效）。
        若把规则缓存在 `__init__`，构造之后新增的规则**永不生效** ⇒ 该被忽略的
        文件仍被收进快照。

        代价：每次读 1~2 个小文件 + 编译正则（微秒级）——相对 git 进程开销可忽略。
        """
        new = self._load_exclude_rules()
        sig = self._rules_signature(new)
        # 规则**变了**才需要全量收敛（见 `_sweep_ignored`）：未变更的路径不会进
        # 候选集，只有规则变化才会让它"未变更、却不再合格"
        self._rules_changed = sig != self._exclude_sig
        self._exclude_sig = sig
        self._exclude_rules = new

    @staticmethod
    def _rules_signature(rules: IgnoreRules) -> tuple:
        """规则集签名（检出"规则变化"用——只有它变了才需要全量收敛）。"""
        return tuple((rx.pattern, neg) for rx, neg in rules.rules)

    def _sweep_ignored(self, *, env: dict[str, str] | None = None) -> list[str]:
        """全量收敛清单：**已跟踪但被忽略**的路径（`ls-files --cached -i`）。

        为什么需要（2026-10-16 在 `tmp_harness` 实测发现）：增量算法只重判**变更集**
        里的路径 ⇒ "已跟踪 + 被忽略 + **未变更**"的路径会一直留在索引里（实测残留
        **354 条 `.deeparche/**`**，含 `.deeparche/.env`）⇒ 索引不再等于合格集合，
        且这些文件仍被快照收录（`/revert` 会连它们一起回退）。

        判据直接问 git（一次进程、精确、不重实现忽略语义）。

        调用时机**有界**（不是每轮）：会话内第一次（首轮 `baseline`）+ **排除规则
        变化时**——只有规则变了，才可能出现"未变更却不再合格"。

        `[snapshot].gitignore = false` 时不调用（那时有意收进被忽略的文件）。
        """
        code, out, _ = self._git("ls-files", "--cached", "-i",
                                 "--exclude-standard", env=env)
        if code != 0:
            return []
        return [ln.strip().replace("\\", "/")
                for ln in (out or "").splitlines() if ln.strip()]

    def _in_snapshot_repo(self, rel: str) -> bool:
        """该相对路径是否落在快照仓库目录内（快照仓库永不入快照）。

        **前缀比较 + normcase**，不逐文件 `realpath`——`realpath` 每文件一次
        `readlink`，实测 27k 文件上单独占 **10s**。前缀加分隔符，否则
        `.../snapshot2/` 会被误判为在 `.../snapshot/` 内。
        """
        clean = rel.rstrip("/")
        if not clean:
            return False
        norm = os.path.normcase(os.path.abspath(
            os.path.join(self.work_dir, clean)))
        gitdir_norm = os.path.normcase(os.path.abspath(str(self.gitdir)))
        return norm == gitdir_norm or norm.startswith(gitdir_norm + os.sep)

    def _candidates(self, *, env: dict[str, str] | None = None) -> list[str]:
        """本轮候选路径（相对工作树）——**一次 git 进程**取全变更集。

        为什么用 `git status` 而不是旧实现的 `ls-files --others` +
        `diff-index` ×2（3 次进程）：

        ① 一次进程同时给出「已跟踪的增删改」与「未跟踪新文件」；
        ② **无 HEAD（基线前）时 git 把整棵树报为未跟踪** ⇒ 基线路径与增量
           路径**同一条**（旧实现为此额外保留了"无 HEAD ⇒ 走全量"的第二套分支）；
        ③ `--no-renames` 让重命名呈现为「D 旧 + A 新」（确定性——与 `diff_stat`
           同款），免去解析 rename 的双条目语法；
        ④ `git status` 顺带刷新索引 stat 缓存 ⇒ 后续判定更快。

        `[snapshot].gitignore = false` 时补 `--ignored=matching`：让**被忽略的
        文件也进候选**（用户显式要求"不排除"；代价见示例配置的警示注释）。
        """
        args = ["status", "--porcelain=v1", "-z",
                "--untracked-files=all", "--no-renames"]
        if not self.settings.gitignore:
            args.append("--ignored=matching")
        code, out, err = self._git(*args, env=env)
        if code != 0:
            # 失败即抛（0.29.1 纪律）：绝不静默产出空基线
            raise RuntimeError(f"快照变更集获取失败: {(err or 'unknown')[:200]}")
        paths: list[str] = []
        for entry in (out or "").split("\0"):
            if len(entry) < 4:
                continue
            rel = entry[3:].strip()      # 格式：`XY<空格>PATH`（-z 不做引号转义）
            if rel:
                paths.append(rel.replace("\\", "/"))
        return paths

    def _eligible(self, rel: str) -> bool:
        """该候选路径是否可入快照（**合格判定的唯一实现**）。

        三个判据，**全部只作用于变更集**（O(变更)——不再物化全量清单）：

        ① 快照仓库自身——永不入快照；
        ② 排除规则（`[snapshot]`：内置 skip 目录 / 工作区 ignore 文件 / 追加模式）；
        ③ 大小上限（`max_file_size`；0 = 不限，即默认）。

        ⚠ 大小取**磁盘真实大小**（`os.stat`）：旧实现用
        `ls-files --cached --format=%(objectsize)`，那是**已暂存 blob 的大小**
        ——对"已修改且变大"的文件读到**旧值**，上限形同失效（实测：磁盘 3MB /
        objectsize 1MB ⇒ 放行）。
        """
        if self._in_snapshot_repo(rel):
            return False
        clean = rel.rstrip("/")
        if not clean:
            return False
        if self._exclude_rules.is_ignored(clean):
            return False
        limit = self.settings.max_file_size
        try:
            st = os.stat(os.path.join(self.work_dir, clean))
        except OSError:
            return False              # 已删除/扫描期间消失：不得交给 git add
        if rel.endswith("/"):
            # 目录条目（`gitignore=false` 模式下被折叠的忽略目录）不做大小判定
            return stat.S_ISDIR(st.st_mode)
        if not stat.S_ISREG(st.st_mode):
            return False
        if limit > 0 and st.st_size > limit:
            return False
        return True

    def _git_ignored(self, paths: list[str]) -> set[str]:
        """`paths` 中 **git 自己认为被忽略**的子集（`check-ignore` 批量判定）。

        为什么必须有：`git add` 会**拒绝**被忽略的路径——这是 git 的**强制下限**，
        我们的规则再怎么判都得服从。而 git 的忽略来源**不止我们能枚举的那几处**
        （还有全局 `core.excludesFile`、以及 `.gitignore` 里我们 `_translate` 未覆盖
        的语法）⇒ **在 Python 侧重实现必然漂移** ⇒ 直接问 git。

        2026-10-16 实测崩溃（本方法的由来）：`.deeparche/` 下**已跟踪**的文件被改后，
        git 认它被忽略（`info/exclude` 正是我们自己写的）而我们判它合格 ⇒ 交给
        `git add` ⇒ 被拒 ⇒ `_add_batch` 抛 ⇒ **启动崩**。上层已同步修掉"两个来源"
        （`_load_exclude_rules` 改用 `exclude_patterns()`）；本方法是不依赖那种
        一致性的**结构性防线**：只要 git 会拒，就不把它交给 `add`。

        `--no-index` 与 `git add` 的拒绝判据一致（只看忽略规则、不看索引状态——
        实测"已跟踪"并不会豁免拒绝）。

        `[snapshot].gitignore = false` 时**不调用**：那时我们有意收进被忽略的文件，
        `_sync_index` 会用 `git add -f` 绕过 git 的拒绝（语义自洽）。

        容错：`check-ignore` 自身失败（退出码非 0/1）⇒ 返回空集，不额外排除
        （真被拒时 `add` 仍会可见失败，不静默）。
        """
        if not paths:
            return set()
        code, out, _ = self._git("check-ignore", "--no-index", "-z", "--stdin",
                                 stdin="\0".join(paths) + "\0")
        if code not in (0, 1):          # 0=有命中 / 1=无命中
            return set()
        return {p for p in (out or "").split("\0") if p}

    def _sync_index(self, add_paths: list[str], drop_paths: list[str],
                    *, env: dict[str, str] | None = None,
                    timeout: int | None = None) -> None:
        """把快照索引**收敛**到"合格集合"（**收敛的唯一实现**）。

        为什么必须显式 drop（2026-10-15 修复）：旧实现靠
        `git rm -r --cached .` + 全量 add **重建**索引——索引恒等于合格集合，
        但代价 O(工作区)（27k 文件 27.4s）。增量改造去掉重建后，**只过滤 add
        清单、从不清理索引** ⇒ 文件一旦变不合格（超限 / 变被忽略 / 被删除），
        它就**留在索引里冻结在旧内容**、新内容永不入快照（实测：`keep.txt`
        加进 `.gitignore` 后 HEAD 中仍是旧值 `v1`）。故不合格与已删除都必须
        `rm --cached`。

        pathspec 经 **stdin** 传入（W-UI9：argv 会超 Windows 命令行上限——实测
        568 条 = 34,435 字节 > 32,767 ⇒ `WinError 206` 被 `_git` 吞成空索引 ⇒
        基线变空提交）。`rm` 与 `add` 同款（实测两者都支持
        `--pathspec-from-file=-` + `--pathspec-file-nul`）。
        """
        if drop_paths:
            code, _, err = self._add_locked(
                "rm", "--cached", "--quiet", "--ignore-unmatch",
                "--pathspec-from-file=-", "--pathspec-file-nul",
                stdin="\0".join(drop_paths) + "\0",
                timeout=timeout, env=env)
            if code != 0:
                raise RuntimeError(
                    f"快照索引清理失败（{len(drop_paths)} 项）: "
                    f"{(err or 'unknown')[:200]}")
        if not add_paths:
            return
        # git add 尊重 .gitignore（--work-tree 的 ignore 规则）；而
        # `gitignore=false` 时我们**有意**要收进被忽略的文件 ⇒ 必须 `-f`
        # （实测 `git add -- ig.txt` rc=1 被拒、`git add -f -- ig.txt` rc=0）。
        add_args = ["add"]
        if not self.settings.gitignore:
            add_args.append("-f")
        add_args += ["--pathspec-from-file=-", "--pathspec-file-nul"]
        code, _, err = self._add_locked(*add_args,
                                        stdin="\0".join(add_paths) + "\0",
                                        timeout=timeout, env=env)
        if code == 0:
            return
        # 回退：分批 argv（老 git 不支持 pathspec-from-file）。
        # 2026-10-09 两处修正（均由 test_stage_all_survives_argv_limit 暴露）：
        #  ① **按字节预算分批**而非固定条数——Windows 命令行上限 32,767 字符，
        #     固定 200 条在长路径下自身即超限（实测 200×190 字符 = 38,007 ⇒
        #     subprocess 抛 WinError 206）⇒ 回退分支"自己把自己压垮"。
        #  ② **不掩盖主路径原因**——此前 `e2 or err` 让回退的错误顶替真因；
        #     主路径失败的真实原因（如单文件路径超 Windows MAX_PATH 时 git 的
        #     `error: open("<path>")`）必须可见（纪律：失败可见，语义一致）。
        budget = 20000              # 保守预算（预留 git 自身参数与引用开销）
        batch: list[str] = []
        used = 0
        for rel in add_paths:
            cost = len(rel) + 1
            if batch and used + cost > budget:
                self._add_batch(batch, add_paths, err, env=env, timeout=timeout)
                batch, used = [], 0
            batch.append(rel)
            used += cost
        if batch:
            self._add_batch(batch, add_paths, err, env=env, timeout=timeout)

    def _stage_all(self, candidates: list[str] | None = None, *,
                   env: dict[str, str] | None = None,
                   timeout: int | None = None) -> list[str]:
        """把工作区当前状态**收敛**进快照仓库索引（返回本轮入索引的路径）。

        四步，各自单一职责（2026-10-15 重构；2026-10-16 补第 3 步下限）：

        1. `_candidates()`——取变更集（一次 git 进程）；
        2. `_eligible()`——逐条判合格（大小 / 排除 / 自身仓库）；
        3. `_git_ignored()`——**git 的忽略下限**（我们枚举不到的来源，问 git）；
        4. `_sweep_ignored()`——**有界全量收敛**（会话内一次 + 规则变化时）；
        5. `_sync_index()`——收敛索引（合格 `add`；不合格与已删 `rm --cached`）。

        语义与旧实现（`rm -r --cached .` + 全量 add **重建**）**结果等价**——
        索引恒等于合格集合；代价从 O(工作区) 降到 O(变更)。
        变更集为空 ⇒ 直接返回 `[]`（`_commit` 走"无暂存变更 ⇒ 返回当前 HEAD"
        分支，与成功同语义）。

        `[snapshot].enabled = false` ⇒ 整条能力停用（返回空、不动索引）。

        历史（2026-10-01 性能根因修复——DSH 宿主接入期实测暴露）：
        此前用 `Path.rglob("*")` **自行遍历整棵工作树**，且在应用 .gitignore
        之前就对**每个**文件 `stat()`——在含"被忽略的重目录"的工作区里等于无界
        扫描（仓库根实测 `.tmp` 单目录 **219,327 个文件**，rglob 阶段 **>600s
        未结束**），而它位于**每次 `ProductRuntime` 构造**之中 ⇒ 外部表现是
        "内核装配挂死"。git 本身就是这份清单的权威实现 ⇒ 向 git 要。
        """
        if not self.settings.enabled:
            return []
        self._refresh_exclude_rules()
        keep: list[str] = []
        drop: list[str] = []
        for rel in (candidates if candidates is not None
                    else self._candidates(env=env)):
            (keep if self._eligible(rel) else drop).append(rel)
        if keep and self.settings.gitignore:
            # git 的忽略是**强制下限**——只要 git 会拒，就不交给 add（见 `_git_ignored`）
            git_ignored = self._git_ignored(keep)
            if git_ignored:
                keep = [p for p in keep if p not in git_ignored]
                drop.extend(git_ignored)
        # 有界全量收敛（会话内一次 + 规则变化时）：清掉"已跟踪但被忽略且未变更"的
        # 残留——否则索引不再等于合格集合（见 `_sweep_ignored`）
        if self.settings.gitignore and (not self._swept or self._rules_changed):
            self._swept = True
            drop.extend(p for p in self._sweep_ignored(env=env)
                        if p not in drop)
        self._sync_index(keep, drop, env=env, timeout=timeout)
        return keep

    #: 索引锁竞争的重试预算（见 `_add_locked` 的说明）
    LOCK_RETRY_ATTEMPTS = 6
    LOCK_RETRY_BASE_S = 0.15

    def _add_locked(self, *args: str, **kw) -> tuple[int, str, str]:
        """**索引写操作**（`add` / `rm --cached`）带**锁竞争的有界重试**。

        为什么需要（T4 复测实测 2026-10-10）：两个 CLI **同时**在同一 work_dir 启动时，
        各自在 `baseline()` 里写索引 ⇒ 一方撞 `.git/index.lock`
        （`fatal: Unable to create '…/index.lock': File exists`）⇒ **整个启动失败**
        （RuntimeError）。而"多 agent / 多进程同 work_dir 协作"正是我们要支持的形态
        （跨 agent 审批、goal 状态共享都落在同一个 `.deeparche` 下）。
        锁是短命的（一次 add 毫秒级）⇒ 有界指数退避即可收敛；
        **重试耗尽仍原样返回失败**（保持"失败可见"，不静默降级）。
        """
        import time as _t
        delay = self.LOCK_RETRY_BASE_S
        last: tuple[int, str, str] = (1, "", "lock retry not attempted")
        for _ in range(self.LOCK_RETRY_ATTEMPTS):
            last = self._git(*args, **kw)
            if last[0] == 0:
                return last
            msg = (last[2] or "") + (last[1] or "")
            if "index.lock" not in msg and "File exists" not in msg:
                return last                      # 与锁无关的失败：不重试（原样可见）
            _t.sleep(delay)
            delay *= 1.6
        return last

    def _add_batch(self, batch: list[str], all_paths: list[str],
                   primary_err: str, *,
                   env: dict[str, str] | None = None,
                   timeout: int | None = None) -> None:
        """回退分批的单个批次（失败即抛，并**同时**给出主路径原因）。"""
        c2, _, e2 = self._add_locked("add", "--", *batch,
                                     env=env, timeout=timeout)
        if c2 != 0:
            raise RuntimeError(
                f"快照暂存失败（分批 argv，共 {len(all_paths)} 文件，本批 {len(batch)}）: "
                f"{(e2 or 'unknown')[:200]}；"
                f"主路径（--pathspec-from-file）原因: {(primary_err or 'unknown')[:200]}")

    def _commit(self, label: str, *,
                env: dict[str, str] | None = None,
                timeout: int | None = None) -> str:
        """提交当前索引为快照。返回 commit hash（无变更时返回当前 HEAD）。

        M12：commit 失败显式化——仅"nothing to commit"与成功同语义；
        真实错误（锁冲突/磁盘满等）抛异常，不再静默冒充旧 HEAD（此前回滚目标偏差）。
        """
        code, _, err = self._git("commit", "--quiet", "-m", label,
                                 timeout=timeout, env=env)
        if code == 0:
            code, out, _ = self._git("rev-parse", "HEAD")
            return out.strip() if code == 0 else ""
        # M12：无变更判定——--quiet 抑制了 "nothing to commit" 输出（err 可能为空）；
        # 用 git diff --cached --quiet 判定是否真有暂存变更（exit 0 = 无差异）
        c2, _, _ = self._git("diff", "--cached", "--quiet", env=env)
        if code != 0 and c2 == 0:
            # 无暂存变更（用户本轮未改文件）——返回当前 HEAD（与成功同语义）
            code, out, _ = self._git("rev-parse", "HEAD")
            return out.strip() if code == 0 else ""
        raise RuntimeError(f"快照提交失败: {err[:200]}")

    def baseline(self) -> str:
        """创建基线快照（会话开始时调用）。

        2026-11-13（OUT-000236 / PLAN-194）：启动边界——
        - 预算预检（max_files/max_total_bytes）先于任何 git 写；
        - 应用级锁（snapshot/.lock）有界等待；
        - 临时索引事务（不触碰共享 index/index.lock）；
        - 失败默认 skip（返回 "" + last_baseline.unavailable），
          `on_failure="fail"` 抛 SnapshotUnavailable（领域化，无 git 原文）。

        空工作区（无文件）也能成功——`--allow-empty` 创建空提交。

        返回：
            基线 commit hash（unavailable 时为 ""）
        """
        if not self.settings.enabled:
            return self._unavailable("快照已禁用（[snapshot].enabled=false）")
        if not self.available:
            return self._unavailable("系统未找到 git")
        try:
            with self._app_lock():
                with self._index_transaction(copy_existing=False) as env:
                    reason, candidates = self._preflight(env=env)
                    if reason:
                        return self._unavailable(reason)
                    self._stage_all(
                        candidates, env=env,
                        timeout=self.settings.stage_timeout_s)
                    code, _, err = self._git(
                        "commit", "--quiet", "-m", "baseline",
                        "--allow-empty",
                        timeout=self.settings.stage_timeout_s, env=env)
            if code != 0:
                raise SnapshotUnavailable(
                    self._friendly_reason(RuntimeError(err)))
            code, out, _ = self._git("rev-parse", "HEAD")
            commit = out.strip() if code == 0 else ""
            if not commit:
                raise SnapshotUnavailable("快照基线提交失败")
            self.last_baseline = SnapshotBaseline("active", commit)
            return commit
        except SnapshotUnavailable as exc:
            return self._unavailable(str(exc))
        except Exception as exc:  # noqa: BLE001
            return self._unavailable(self._friendly_reason(exc))

    def checkpoint(self, label: str = "checkpoint") -> str:
        """创建检查点（用户 /checkpoint 命令或代码关键节点调用）。

        临时索引事务 + 应用锁（同 baseline）；失败按既有语义**可见抛出**
        （轮次快照调用方已捕获并降级为告警）。

        参数：
            label: 检查点标签（git commit message）

        返回：
            检查点 commit hash
        """
        if not self.settings.enabled:
            return ""
        with self._app_lock():
            with self._index_transaction(copy_existing=True) as env:
                self._stage_all(
                    env=env, timeout=self.settings.stage_timeout_s)
                return self._commit(
                    label, env=env,
                    timeout=self.settings.stage_timeout_s)

    # ---- 回滚 ----

    #: 批量 git 路径参数的保守预算（Windows 命令行上限 32,767 字符）
    PATH_BATCH_BUDGET = 20000
    #: 单批路径条数上限（路径极短时也不无限放大 argv）
    PATH_BATCH_MAX_ITEMS = 512

    @classmethod
    def _path_batches(cls, paths: list[str]) -> list[list[str]]:
        """按条数与命令行长度预算切分路径批次（空输入 → 空批次）。"""
        batches: list[list[str]] = []
        batch: list[str] = []
        used = 0
        for rel in paths:
            cost = len(rel) + 1
            if batch and (len(batch) >= cls.PATH_BATCH_MAX_ITEMS
                          or used + cost > cls.PATH_BATCH_BUDGET):
                batches.append(batch)
                batch, used = [], 0
            batch.append(rel)
            used += cost
        if batch:
            batches.append(batch)
        return batches

    def _snapshot_tree(self, snapshot_hash: str
                       ) -> tuple[bool, set[str], set[str]]:
        """一次 `ls-tree -r -z --name-only` 批量读取目标快照树。

        返回 `(ok, files, dirs)`：命令失败 ok=False——调用方按旧逐文件
        ls-tree 失败语义全部标 failed（绝不当作“不存在”进入删除分支）；
        成功时 files = 快照全部文件、dirs = 其隐含目录前缀（含目录路径）。
        """
        code, out, _ = self._git(
            "ls-tree", "-r", "-z", "--name-only", snapshot_hash)
        if code != 0:
            return False, set(), set()
        files: set[str] = set()
        dirs: set[str] = set()
        for name in (out or "").split("\0"):
            if not name:
                continue
            files.add(name)
            clean = name
            while True:
                idx = clean.rfind("/")
                if idx <= 0:
                    break
                clean = clean[:idx]
                if clean in dirs:
                    break
                dirs.add(clean)
        return True, files, dirs

    @staticmethod
    def _tree_contains(rel: str, files: set[str], dirs: set[str]) -> bool:
        """该路径在目标树中是否存在（文件/目录/`.` 与 ls-tree 同义）。"""
        clean = rel.rstrip("/")
        if clean in ("", "."):
            return bool(files)
        return clean in files or clean in dirs

    def _checkout_many(self, snapshot_hash: str,
                       rels: list[str]) -> set[str]:
        """批量 checkout 目标快照路径（按路径数/命令行长度安全分批）。

        批次失败 ⇒ 对该批逐路径重试以保持旧逐文件语义：每条路径的
        restored/failed 精确归属、失败可见（不把整批当作全失败/全成功）。
        返回 checkout 成功的路径集合。
        """
        ok: set[str] = set()
        unique = list(dict.fromkeys(rels))
        for batch in self._path_batches(unique):
            code, _, _ = self._git("checkout", snapshot_hash, "--", *batch)
            if code == 0:
                ok.update(batch)
                continue
            for rel in batch:
                code, _, _ = self._git("checkout", snapshot_hash, "--", rel)
                if code == 0:
                    ok.add(rel)
        return ok

    def _never_snapshotted(self, rel: str) -> bool:
        """该相对路径是否**从未出现在任何快照**中（单路径入口→批量单源）。"""
        return rel in self._never_snapshotted_many([rel])

    def _never_snapshotted_many(self, rels: list[str]) -> set[str]:
        """批量判定“从未出现在任何快照”的路径集合（防误删护栏）。

        用途：把"目标快照里没有这个文件"拆成两种**语义完全不同**的情况——
        ① 曾在快照中、目标快照里没有 ⇒ 真的"当时不存在" ⇒ 删除是对的；
        ② **从未**进过任何快照 ⇒ 被快照策略排除（大小上限 / 忽略规则 / 目录
           排除）⇒ 删除即数据丢失。

        判据：一次/批 `git log --all --pretty=format: --name-only -z
        --no-renames -- <paths>` 输出中出现该路径（或目录前缀）= 曾在任意
        提交。命令失败 ⇒ 对该批逐路径回退旧 `rev-list --all -- rel`；
        仍失败或无输出按“从未入过快照”（返回集合含该路径）保守处理——
        判不了就不删。

        返回：`rels` 中判定为从未入过快照的路径集合。
        """
        never: set[str] = set()
        unique = list(dict.fromkeys(rels))
        for batch in self._path_batches(unique):
            code, out, _ = self._git(
                "log", "--all", "--pretty=format:", "--name-only", "-z",
                "--no-renames", "--", *batch)
            if code != 0:
                # 批量命令失败：逐路径回退旧判据（判不了同样保守跳过）
                for rel in batch:
                    rc, sout, _ = self._git(
                        "rev-list", "--all", "--", rel)
                    if rc != 0 or not (sout or "").strip():
                        never.add(rel)
                continue
            seen: set[str] = set()
            seen_dirs: set[str] = set()
            for name in (out or "").split("\0"):
                if not name:
                    continue
                seen.add(name)
                clean = name
                while True:
                    idx = clean.rfind("/")
                    if idx <= 0:
                        break
                    clean = clean[:idx]
                    if clean in seen_dirs:
                        break
                    seen_dirs.add(clean)
            any_seen = bool(seen)
            for rel in batch:
                clean = rel.rstrip("/")
                if clean in ("", "."):
                    touched = any_seen
                else:
                    touched = clean in seen or clean in seen_dirs
                if not touched:
                    never.add(rel)
        return never

    def revert(self, snapshot_hash: str, files: list[str]) -> RevertResult:
        """回滚指定文件到快照状态（对齐 Kilo revert 语义）。

        只恢复传入的文件清单（turn delta 的 files / checkpoint 文件并集），
        不在清单中的文件保持现状（不默认完整树 checkout）。

        批量实现（结果/顺序/错误语义与逐文件 git 版本一致）：
        - 路径安全校验逐条执行（工作区外/跨盘 → failed，不进入 git）；
        - `ls-tree -r -z --name-only` 一次取目标树/存在性（失败 ⇒ 该路径
          failed，不误入删除分支）；
        - 存在路径按路径数/命令行长度分批 `checkout`（批次失败逐路径回退，
          失败归属精确可见）；
        - 目标不存在的路径批量判定 `_never_snapshotted_many`：从未入过快照
          ⇒ skipped（保留现状）；曾在快照 ⇒ 删除（或本不存在 ⇒ restored）。

        参数：
            snapshot_hash: 目标快照 commit hash（通常为会话基线）
            files: 要恢复的文件路径列表（相对工作目录或绝对路径均可）

        返回：
            RevertResult（恢复/删除/失败/跳过统计）
        """
        result = RevertResult()
        outcomes: list[tuple[str, str]] = []
        safe: list[tuple[int, str, str]] = []
        for index, file in enumerate(files):
            # 安全边界（H2）：只允许工作树内路径——
            # ① 跨盘 relpath 抛 ValueError 会中断回滚
            # ② 快照仓库未跟踪的工作区外文件会被 os.remove 误删（数据丢失风险）
            # 参考 Kilo：文件恢复仅限消息 patch 记录的工作树相对路径
            try:
                # 2026-08-05（测试审计）：相对路径按 work_dir 解析（此前
                # os.path.abspath 基于 cwd——cwd≠work_dir 时相对路径被解析成
                # 工作区外拒绝——docstring 承诺"相对工作目录"未兑现）
                abs_file = file if os.path.isabs(file) else os.path.join(self.work_dir, file)
                # 跨盘安全（2026-10-12）：`os.path.relpath` 在 Windows 跨盘抛 ValueError
                # ⇒ 快照路径回退绝对形态（本层不得 import builtin——就地兜底）
                try:
                    rel = os.path.relpath(abs_file, self.work_dir)
                except ValueError:
                    rel = os.path.abspath(abs_file)
            except ValueError:
                outcomes.append(("failed", str(file)))
                continue
            if rel.startswith("..") or os.path.isabs(rel):
                # 工作区外：拒绝恢复（不中断——标记失败继续）
                outcomes.append(("failed", str(file)))
                continue
            rel = rel.replace("\\", "/")
            target = os.path.join(self.work_dir, rel)
            outcomes.append(("pending", rel))
            safe.append((index, rel, target))

        if safe:
            tree_ok, tree_files, tree_dirs = self._snapshot_tree(snapshot_hash)
            if not tree_ok:
                # ls-tree 失败（如坏 hash）与“目标不存在”语义不同：
                # 旧实现逐文件标 failed——这里同样全部 failed、不删不恢复。
                for idx, rel, _target in safe:
                    outcomes[idx] = ("failed", rel)
            else:
                exists_entries: list[tuple[int, str]] = []
                missing_entries: list[tuple[int, str, str]] = []
                for idx, rel, target in safe:
                    if self._tree_contains(rel, tree_files, tree_dirs):
                        exists_entries.append((idx, rel))
                    else:
                        missing_entries.append((idx, rel, target))
                if exists_entries:
                    ok = self._checkout_many(
                        snapshot_hash, [rel for _, rel in exists_entries])
                    for idx, rel in exists_entries:
                        outcomes[idx] = (
                            ("restored" if rel in ok else "failed"), rel)
                if missing_entries:
                    never = self._never_snapshotted_many(
                        [rel for _, rel, _ in missing_entries])
                    for idx, rel, target in missing_entries:
                        if rel in never:
                            # 「快照中不存在」有两种语义完全不同的情况：
                            # ① 曾在快照中、目标快照里没有 ⇒ 真的"当时不存在"
                            #    ⇒ 删除是对的；
                            # ② 从未进过任何快照 ⇒ 被策略排除 ⇒ 删除即数据
                            #    丢失；保留现状并可见报告（RevertResult.skipped）
                            outcomes[idx] = ("skipped", rel)
                            continue
                        # 快照中不存在 → 删除工作区文件（恢复"当时不存在"状态）
                        try:
                            if os.path.exists(target):
                                os.remove(target)
                                outcomes[idx] = ("deleted", rel)
                            else:
                                outcomes[idx] = ("restored", rel)
                        except OSError:
                            outcomes[idx] = ("failed", rel)

        for outcome, name in outcomes:
            if outcome == "restored":
                result.restored.append(name)
            elif outcome == "deleted":
                result.deleted.append(name)
            elif outcome == "skipped":
                result.skipped.append(name)
            else:
                result.failed.append(name)
        return result

    def diff_files(self, from_hash: str, to_hash: str | None = None) -> list[str]:
        """两个快照之间的变更文件（to_hash=None 时对比当前工作树）。

        参数：
            from_hash: 起始快照
            to_hash: 结束快照（None = 当前工作树状态）

        返回：
            变更文件列表（相对工作目录）
        """
        args = ["diff", "--name-only", "-z", from_hash]
        if to_hash:
            args.append(to_hash)
        args += ["--", "."]
        code, out, _ = self._git(*args)
        if code != 0:
            return []
        # -z：NUL 分隔——中文/空格路径不被 core.quotepath 转义（否则
        # revert/undo 会把带引号的八进制串当路径，回退失败）。
        return [line.strip() for line in out.split("\0") if line.strip()]

    def untracked_files(self) -> list[str]:
        """**未入快照索引的新文件**（相对工作树，已排序）。

        W-UI9 结果层（2026-09-29）：`git diff <baseline>` 只覆盖已跟踪文件——
        会话中**新建**的文件（agent 最常见的产出：脚手架/新模块）在下次
        快照前不出现在 diff 里。本方法补上这一面。

        规则与 `_stage_all` **同一实现**（2026-10-15 收敛）：合格性一律经
        `_eligible()`——不再各自复制一份大小/仓库/排除判定（旧实现两份判定会
        漂移，且逐文件 `realpath` 在 27k 文件上单独占 10s；docstring 早就写着
        "规则与 `_stage_all` 一致"，实际是两份代码）。

        用 `ls-files --others` 而非 `_candidates()`：这里问的是**另一个问题**
        （"哪些还没入索引" vs "哪些变了"），且必须在**调用时刻**求值
        （`_stage_all` 的结果不能复用——调用方常在快照之后问）。

        返回：
            相对工作树的新文件路径列表（无 git 时返回 []）
        """
        self._refresh_exclude_rules()
        args = ["ls-files", "--others"]
        if self.settings.gitignore:
            args.append("--exclude-standard")
        code, out, _ = self._git(*args)
        if code != 0:
            return []
        rels = (ln.strip().replace("\\", "/") for ln in out.splitlines())
        return sorted(rel for rel in rels if rel and self._eligible(rel))

    def _read_rel_text(self, rel: str) -> tuple[str | None, str]:
        """读取工作区相对路径文本（`file_io` 单源——binary/unknown 不伪造）。

        返回 `(text, reason)`：成功时 `reason == ""`；无法按文本展示时
        `text is None`，`reason` 为 `binary` / `unknown` / `unreadable`。
        编码策略与 `file_tools` 同源（`[tools.file].text_encodings` 由 product
        注入），本类不读 TOML、不自行解码。
        """
        path = Path(self.work_dir) / rel
        try:
            return read_text(path, encodings=self.text_encodings).text, ""
        except FidelityError as exc:
            # file_io 的拒绝文案按原因分派（binary / unknown encoding）——
            # 与 code_index 同一判定口径；unknown 不可伪装成文本内容。
            return None, ("binary" if "二进制" in str(exc) else "unknown")
        except OSError:
            return None, "unreadable"

    def _text_lines(self, rel: str) -> int | None:
        """文本文件行数（二进制/未知编码/不可读 → None——与 numstat 的 `-` 同语义）。"""
        text, _reason = self._read_rel_text(rel)
        if text is None:
            return None
        return len(text.splitlines())

    def _untracked_patch(self, rel: str) -> str:
        """未跟踪文件 → 合成 unified diff（新增块——供 `/diff` 与 `/api/diff` 共用）。"""
        body, reason = self._read_rel_text(rel)
        head = (f"diff --git a/{rel} b/{rel}\n"
                f"new file mode 100644\n")
        if body is None:
            # 二进制保持既有文案；未知编码单独可见区分（均不伪造内容）
            if reason == "unknown":
                return head + "Binary file (unknown encoding; content not shown)\n"
            return head + "Binary file (content not shown)\n"
        added = "".join("+" + ln + "\n" for ln in body.splitlines())
        return head + f"--- /dev/null\n+++ b/{rel}\n" + added

    def diff_stat(self, from_hash: str, to_hash: str | None = None, *,
                  include_untracked: bool = False) -> list[dict]:
        """两个快照之间的**结构化**变更列表（to_hash=None = 当前工作树）。

        W-UI9 结果层（2026-09-29）：WebUI dock「Changes」的唯一数据源——
        **不是新能力**，而是 `diff_files`/`diff_text` 同一 git diff 的
        结构化信封（命令 `/diff` = 文本信封；`/api/changes` = 结构化信封）。

        实现：`--name-status`（状态）+ `--numstat`（增删行）两次调用，
        均带 **--no-renames**——重命名按「A 新 + D 旧」呈现（确定性；
        免去解析 `{old => new}` 语法）。**不改动** `diff_files`/`diff_text`
        的既有语义（保 `/diff` 输出零变化）。

        参数：
            from_hash: 起始快照
            to_hash: 结束快照（None = 当前工作树状态）
            include_untracked: 是否把**未跟踪新文件**计为 `A`（W-UI9——
                让 `/diff` 与 `/api/changes` 两信封同义；缺省 False =
                严格镜像 `diff_files`，revert 等路径零影响）

        返回：
            [{"path": str, "status": "A"|"M"|"D"|"T", "added": int|None,
              "removed": int|None}]（按 path 排序；二进制文件增删行 = None）
        """
        base = ["diff", "--no-renames", from_hash]
        if to_hash:
            base.append(to_hash)
        base += ["--", "."]

        code, out, _ = self._git(*base[:1], "--name-status", *base[1:])
        if code != 0:
            return []
        status: dict[str, str] = {}
        for line in out.splitlines():
            parts = [p for p in line.split("\t") if p.strip()]
            if len(parts) >= 2:
                status[parts[-1].strip()] = parts[0].strip()[:1] or "M"

        code, out2, _ = self._git(*base[:1], "--numstat", *base[1:])
        counts: dict[str, tuple[int | None, int | None]] = {}
        if code == 0:
            for line in out2.splitlines():
                parts = line.split("\t")
                if len(parts) >= 3:
                    a, r, p = parts[0].strip(), parts[1].strip(), \
                        "\t".join(parts[2:]).strip()
                    counts[p] = (int(a) if a.isdigit() else None,
                                 int(r) if r.isdigit() else None)

        items = []
        for path, st in status.items():
            added, removed = counts.get(path, (None, None))
            items.append({"path": path, "status": st,
                          "added": added, "removed": removed})
        if include_untracked:
            known = {it["path"] for it in items}
            for rel in self.untracked_files():
                if rel in known:
                    continue
                items.append({"path": rel, "status": "A",
                              "added": self._text_lines(rel), "removed": 0})
        return sorted(items, key=lambda it: it["path"])

    def diff_text(self, from_hash: str, to_hash: str | None = None,
                  path: str | None = None, *,
                  include_untracked: bool = False) -> str:
        """两个快照间的 unified diff 文本（to_hash=None = 当前工作树）。

        2026-08-16（/diff 快照一致性）：展示层 /diff 的唯一差异来源——
        与用户 git 零接触（--git-dir 隔离仓库），用户项目无需是 git 仓库。

        W-UI9 结果层（2026-09-29）：新增可选 `path`（**单文件** diff）与
        `include_untracked`（未跟踪新文件合成为新增块）——同一实现、
        同一仓库；`/diff` 与 `/api/diff?file=` 共用本方法
        （一个能力一条实现，两信封同义）。

        参数：
            from_hash: 起始快照
            to_hash: 结束快照（None = 当前工作树状态）
            path: 相对工作树的单文件路径（None = 全部）
            include_untracked: 追加未跟踪新文件的合成 diff（缺省 False）

        返回：
            unified diff 文本（无差异/失败返回空串）
        """
        args = ["diff", from_hash]
        if to_hash:
            args.append(to_hash)
        args += ["--", path or "."]
        code, out, _ = self._git(*args)
        if code != 0:
            out = ""
        if include_untracked:
            targets = {path} if path else None
            patches = [self._untracked_patch(rel)
                       for rel in self.untracked_files()
                       if targets is None or rel in targets]
            if patches:
                sep = "" if (not out or out.endswith("\n")) else "\n"
                out = out + sep + "\n".join(patches)
        return out

    def current_hash(self) -> str:
        """当前快照仓库 HEAD（无提交时返回空字符串）。"""
        code, out, _ = self._git("rev-parse", "HEAD")
        return out.strip() if code == 0 else ""

    def list_checkpoints(self) -> list[tuple[str, str]]:
        """列出全部快照（checkpoint 列表）。

        返回：
            [(commit_hash, label), ...]（新到旧）
        """
        code, out, _ = self._git("log", "--pretty=format:%h|%s")
        if code != 0 or not out.strip():
            return []
        items = []
        for line in out.strip().splitlines():
            if "|" in line:
                h, label = line.split("|", 1)
                items.append((h.strip(), label.strip()))
        return items


def build_snapshot_repo(work_dir: str, toml_config: dict | None = None,
                        data_dir: str | None = None) -> SnapshotRepo:
    """构造会话快照仓库（**产品侧唯一构造点**——配置解析也在此单点）。

    装配方（`assembly`）经本函数建仓库；避免"同一仓库多处构造、各带一套默认"。
    `[snapshot]` 节的解析只在这里发生（`resolve_snapshot_settings`），
    调用方不再各自读配置。

    `[tools.file].text_encodings` 由产品配置解析单点转成规范 codec 元组后
    显式注入（`builtin/file_io` 是唯一真源；SnapshotRepo 不读 TOML）。
    """
    from deeparche.product.tools.registry import resolve_text_encodings

    tools_cfg = (toml_config or {}).get("tools") or {}
    return SnapshotRepo(work_dir, data_dir=data_dir,
                        settings=resolve_snapshot_settings(toml_config),
                        text_encodings=resolve_text_encodings(tools_cfg))


# ============================================================
# 变更文件提取——从会话消息定位 agent 改过的文件
# ============================================================

def extract_changed_files(messages: list[dict]) -> list[str]:
    """从会话消息提取 agent 变更的文件（对齐 Kilo files() 从 patch part 提取）。

    只统计 write / edit 工具的 path 参数——精确到 agent 改过的文件，
    用户自己的文件修改不会被回滚覆盖。

    参数：
        messages: 会话消息列表（assistant 消息含 tool_calls）

    返回：
        去重保序的文件路径列表
    """
    files: list[str] = []
    for message in messages:
        for call in message.get("tool_calls") or []:
            fn = call.get("function", {})
            name = fn.get("name", "")
            if name not in ("write", "edit"):
                continue
            try:
                arguments = parse_tool_arguments(fn.get("arguments") or "{}")
            except json.JSONDecodeError:
                continue
            path = arguments.get("path")
            if path and isinstance(path, str):
                files.append(path)
    # 去重保序
    return list(dict.fromkeys(files))


def append_compaction_summary(messages_log: list[dict],
                              info: dict | None) -> bool:
    """压缩摘要落盘单源（CMP-2A typed）：纯摘要正文 + 结构化字段。

    唯一写入点——自动压缩（loop 事件经展示层）与手动 /compact 共用。
    `content` = **纯摘要正文**（无 XML）；`compaction` 字段携带
    index/source/summary/tail_count/pinned——展示层只读字段，不解析文本。
    模型 Context 只认 typed CompactionEvent。重复（末尾同文）与空摘要不写入。

    **标记位置（D5 2026-10-18）**：**追加到末尾**——压缩**真实发生点**；
    视图锚点 = 标记自身位置 + `tail_count`（2026-10-19）。

    `pinned_msgs`（D2）：随标记的 `compaction.pinned` 字段存为展示元数据，
    不再往消息流里插副本（副本无判别位 ⇒ 渲染重复）。

    Returns:
        是否写入
    """
    info = info or {}
    summary_text = str(info.get("summary") or "").strip()
    if not summary_text:
        return False
    if messages_log and (messages_log[-1].get("content") or "") == summary_text:
        return False
    from deeparche.core.compaction import (COMPACTION_FIELD, COMPACTION_KIND,
                                           normalize_compaction_source)
    from deeparche.orch.messages import stamp_message
    marker_msg: dict = {
        "role": "user", "content": summary_text,
        # 标记**不是真人发言** ⇒ 带 kind（与系统通知同族：role=user + kind
        # ⇒ `_is_user_turn` 排除）⇒ 不计入 `/revert N` 轮数、不阻断自动命名。
        # role 仍为 user 是因为**模型必须看到摘要**。
        "kind": COMPACTION_KIND,
        COMPACTION_FIELD: {
            "index": int(info.get("index") or 0),
            "source": normalize_compaction_source(info.get("source")),
            "schema_status": str(info.get("schema_status") or ""),
            "summary": summary_text,
            "tail_count": max(0, int(info.get("tail_count") or 0)),
            "pinned": [stamp_message(dict(m))
                       for m in (info.get("pinned_msgs") or [])
                       if isinstance(m, dict)],
        },
    }
    messages_log.append(stamp_message(marker_msg))
    return True


# 展示回放 marker 的解析单源（不参与 Context 投影）
# 已上收平台（见本模块顶部 re-export）——此处不再保留副本，避免
# resume / revert 两路视图重建漂移（B2 的根因）。


# parse_tool_arguments 已上收平台
# （deeparche.orch.messages）——本模块顶部 re-export（产品侧既有导入路径
# 不变；实现单源在平台）
