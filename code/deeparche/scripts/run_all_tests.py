#!/usr/bin/env python3
"""
全量回归驱动（2026-08-17——并行 + WSL 本地副本）。

背景（测试性能审计）：
- 旧 ps1 串行 45 项——PowerShell 管道捕获开销 ~1s/项（总 119s 中 ~46s）
- WSL 下 repo 位于 /mnt/*（Windows 文件系统 9P 挂载）——文件 IO 慢
  100-300 倍：test_providers 254s / test_invariants 145s（本地副本仅
  0.8-1.2s）——全量 602s（10 分钟）。根因 = 挂载 IO，非测试逻辑。

方案：
- 并行：ThreadPoolExecutor 4-6 并发（subprocess 为 IO 密集——线程池足够）
- WSL 本地副本：检测 repo 在 /mnt/* 挂载 → rsync 增量同步到
  ~/.cache/deeparche-test/ → 在本地副本跑（IO 快）——每次测试前同步，
  快照与工作区一致；测试产物（快照/会话）在副本——不污染工作区
- 失败捕获：逐项 (name, rc, tail) 汇总；退出码 0 = 全绿

用法：
    python scripts/run_all_tests.py [--python PY] [--concurrency N]
    python scripts/run_all_tests.py --heavy-lane 2   # 可选：资源重套件限 2 worker
    python scripts/run_all_tests.py --public
    # PY：解释器路径（默认 sys.executable——Windows conda / WSL venv 均可显式传）
    # --public：公开树模式——check_doc_drift / check_terminology 传 --public，
    #          不依赖私有 .tasks/.reviewer/toolshed；暂存树位于源仓库工作区内时
    #          同时锚定缓存纪元 workspace；默认行为不变。

退出码：0 = 全部通过；1 = 存在失败。
"""
from __future__ import annotations

import argparse
import atexit
import concurrent.futures
import os
import shutil
import stat
import subprocess

# Windows：子进程不弹控制台窗口（139 个检查 × 并行 ⇒ 否则一次全量闪上百个窗口，
# 实测会导致系统无法交互——见 .tasks/PLAN/后续任务路线图-20261006.md 的 W3-7）
_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
#（该常量仅 Windows 有；非 Windows 由 getattr 取 0 = 同隐含默认）
import sys
import time
from pathlib import Path

CODE_DIR = Path(__file__).resolve().parent.parent  # code/deeparche
REPO_ROOT = CODE_DIR.parent.parent                 # 仓库根（`_root_allowed` 用）

#: 默认并行度（2026-12-03 · OUT-592 测试并发与 DLL 竞争调优）：
#: Windows 上多个并发子进程同时冷启动会竞争加载 `_ssl`/`shell32`/`CopyFile2`
#: 等 DLL（失败套件随机、单跑恒绿）⇒ Windows 默认 = `min(max(核数,5),14)`，
#: 并在并行前做一次 DLL 预热、初始任务 ramp 提交（见 `_windows_dll_warmup` /
#: `_RAMP_INITIAL`）。非 Windows 保持 `min(max(核数,5),16)`。显式
#: `--concurrency N` 仍覆盖此默认。这是**测试运行器资源调度**，不是产品并发
#: 修复——产品并发测试（如 64 线程子代理守卫）照常保留。
_DEFAULT_CONCURRENCY = (
    min(max(os.cpu_count() or 5, 5), 14) if sys.platform == "win32"
    else min(max(os.cpu_count() or 5, 5), 16)
)

#: 初始 ramp（OUT-592）：先提交 `min(4, 并发)` 个任务，短延迟后再提交其余——
#: 避免 Windows 上同一时刻 14 个子进程同时冷启动、同时加载相同 DLL。
_RAMP_INITIAL = 4
_RAMP_DELAY_S = 0.5

#: 归因白名单缓存（**每轮只算一次**——`_root_allowed` 要跑 git ls-tree）
_ROOT_ALLOWED_CACHE: dict = {}
try:
    from deeparche.scripts import scratch as scratch_mod
    from deeparche.scripts.scratch import scratch_root
except ImportError:  # 直接以脚本路径运行时
    import sys as _sys
    _sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))
    from deeparche.scripts import scratch as scratch_mod
    from deeparche.scripts.scratch import scratch_root



def _is_wsl_mounted(path: Path) -> bool:
    """repo 是否在 /mnt/*（Windows 9P 挂载——IO 慢需本地副本）。"""
    try:
        return sys.platform.startswith("linux") and str(path).startswith("/mnt/")
    except Exception:
        return False


def _prepare_local_copy(code_dir: Path) -> Path:
    """WSL 9P 挂载 → 同步到本地副本并返回副本路径。

    根因（2026-08-17 实测）：/mnt/* 挂载文件操作慢 100-300 倍
    （test_providers 254s→本地 0.79s）——测试必须在本地方跑。
    每次测试前同步：rsync 增量（存在时——快）；cp 全量回退
    （rm -rf + cp -r——干净——9P 读 ~10MB 可接受）。
    副本包目录名 = deeparche（import 依赖——PYTHONPATH 指向其父目录）。

    T8b 2026-10-06：示例资产（`examples/config/deeparche.example.toml` 等）已收进
    `code/deeparche/` 内 ⇒ 副本整树同步**自带**（`gen_feature_tree` 的权威基准
    同构落位）——不再需要单独的仓库根文件搬运。
    """
    dest = Path.home() / ".cache" / "deeparche-test" / "deeparche"
    src = str(code_dir)

    if shutil.which("rsync"):
        dest.parent.mkdir(parents=True, exist_ok=True)
        cmd = ["rsync", "-a", "--delete",
               "--exclude", "__pycache__",
               "--exclude", ".deeparche",
               src.rstrip("/") + "/", str(dest) + "/"]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=300, creationflags=_CREATE_NO_WINDOW)
        if r.returncode != 0:
            print(f"❌ rsync 同步失败: {r.stderr[:300]}", file=sys.stderr)
            sys.exit(2)
        return dest

    # rsync 不可用（如 WSL 未安装）——全量复制回退（干净：清目标再复制）
    if dest.exists():
        shutil.rmtree(dest, ignore_errors=True)
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(src, dest,
                    ignore=shutil.ignore_patterns("__pycache__", ".deeparche"))
    return dest


# sitecustomize（子进程**启动期**钉扎）**单源**在 `deeparche.scripts.scratch`
# （2026-10-13 收口——此前本文件与 `tests/_test_bootstrap.py` 各写一份根解析/钉扎；
# `check_scratch_isolation.py` 自己记过"两处漂移曾导致假绿"）。
_write_sitecustomize = scratch_mod.write_sitecustomize


def _snapshot_dirs(paths) -> set:
    """目录顶层条目快照（逐测试归属检测用）。"""
    out = set()
    for p in paths:
        try:
            out |= {(str(p), n) for n in os.listdir(p)}
        except OSError:
            pass
    return out


#: 子进程 cwd 的目录名（本次 scratch 内）——**绝不是**包目录/仓库根（见
#: `prepare_scratch` 的说明：cwd 曾是临时目录回退链的落点 ⇒ 脏输出直接写进源码树）。
#: 2026-10-13：单源在 `deeparche.scripts.scratch.SUB_CWD`（本文件不再自持副本）。
CHILD_CWD_NAME = scratch_mod.SUB_CWD


def prepare_scratch(scratch: Path) -> None:
    """建好本次运行室的子树（`tmp`/`home`/`cwd`/`pysite`）。

    2026-10-13 收口：实现**单源**在 `deeparche.scripts.scratch.prepare_run_room`
    （此前本文件与 `tests/_test_bootstrap.py` 各写一份根解析/钉扎 ⇒ 漂移风险）。
    为什么 cwd 必须在运行室内（2026-10-09 结构性根治——用户裁定）：
    CPython 在 Windows 上的临时目录候选链**末端就是 `os.getcwd()`**（本机实测
    `c:\\temp`/`c:\\tmp`/`%SYSTEMROOT%\\Temp` 三者**目录存在但不可写**）⇒ 一旦钉扎
    失效，回退**必然**落到 cwd；cwd 在运行室内 ⇒ **最坏情况**也只脏在
    `<repo>/.tmp/scratch/<run>/cwd/`——"只落 `.tmp/scratch/`"由**目录位置**保证。
    """
    scratch_mod.prepare_run_room_for(scratch)


def build_child_env(scratch: Path, work_dir: Path) -> dict:
    """子进程环境（**单源**在 `deeparche.scripts.scratch.child_env`）。

    含三层保障：① 临时根/用户配置隔离全部指向本次运行室；② `PYTHONPATH` **前置**
    sitecustomize 目录 ⇒ 每个子进程在**解释器启动期**钉住 `tempfile.tempdir`
    （覆盖"测试忘记导入 bootstrap"这类漏网）；③ `DACH_REPO_ROOT` ⇒ 落点可追溯。
    """
    return scratch_mod.child_env(scratch, code_dir=work_dir,
                                 repo=CODE_DIR.parent.parent)


#: Windows DLL 预热脚本（OUT-592）：只 import/加载，不写盘、不建临时目录。
_DLL_WARMUP_CODE = (
    "import ctypes\n"
    "import shutil\n"
    "import ssl\n"
    "ctypes.WinDLL('shell32')\n"
)


def _windows_dll_warmup(python: str, cwd: Path, env: dict) -> tuple[bool, float, str]:
    """并行前一次轻量 DLL 预热（Windows）——返回 (是否成功, 耗时秒, 错误输出)。

    根因（OUT-592 / REPORT-000437/438/439）：多个子进程同时冷启动、同时加载
    `_ssl`/`shell32`/`CopyFile2` 等 DLL ⇒ Windows loader/文件缓存竞争，偶发
    ImportError（失败套件随机、单跑恒绿）。本预热只把相关 DLL 页读入系统缓存，
    不改变并发上限/测试集合；失败**不吞**——由调用方按停止条件 closeout。
    """
    t0 = time.time()
    try:
        r = subprocess.run([python, "-c", _DLL_WARMUP_CODE],
                           capture_output=True, text=True, encoding="utf-8",
                           errors="replace", cwd=str(cwd), env=env, timeout=120,
                           creationflags=_CREATE_NO_WINDOW)
    except (OSError, subprocess.SubprocessError) as exc:
        return False, time.time() - t0, f"{type(exc).__name__}: {exc}"
    if r.returncode != 0:
        return False, time.time() - t0, (r.stderr or r.stdout or "")[-800:]
    return True, time.time() - t0, ""


def _run_one(python: str, target: Path, cwd: Path, env: dict,
             watch: tuple | None = None,
             extra_args: tuple[str, ...] = ()) -> tuple:
    """跑单个套件/检查脚本——返回 (相对名, 退出码, 输出)。

    `cwd`：本次 scratch 内的 `cwd/`（见 `prepare_scratch`）——**不是**源码目录。
    `watch`（2026-10-09）：被监视目录元组（包目录 + 仓库根）。
    逐测试前后快照 ⇒ 子进程若在**源码树**留下新条目，**指名失败**（rc 置非零 +
    输出写明归属），而不是只在全量结束时给一个笼统"存在残留"。这样"谁在污染"
    当场可见，与临时根钉扎形成**结构预防 + 归属兜底**双保险。
    `extra_args`：仅公开树模式下的显式检查参数（`--public`）——默认空，行为不变。
    """
    t0 = time.time()
    before = _snapshot_dirs(watch) if watch else set()
    r = subprocess.run([python, str(target), *extra_args], capture_output=True,
                       text=True, encoding="utf-8", errors="replace",
                       cwd=str(cwd), env=env, timeout=1800, creationflags=_CREATE_NO_WINDOW)
    dt = time.time() - t0
    tail = (r.stdout or "")[-800:] + (r.stderr or "")[-800:]
    rc = r.returncode
    if watch:
        # 2026-10-18：**归因前先过白名单**——`PACKAGE_ALLOWLIST`（包目录）与
        # `_root_allowed()`（仓库根）内的条目是**已知允许项**（`__pycache__`
        # /`.ruff_cache`/既有顶层文件…），并发下由**别的**套件生成时会被
        # 误判给"当时在跑的那个"⇒ 每次失败套件不同、单跑恒绿（真实困扰）。
        # 白名单外的新条目**仍照报**（不放宽判据）。
        _ra = _ROOT_ALLOWED_CACHE.get("v")
        if _ra is None:
            _ra = _root_allowed(REPO_ROOT)
            _ROOT_ALLOWED_CACHE["v"] = _ra
        added = sorted((d, n) for (d, n) in (_snapshot_dirs(watch) - before)
                       if n not in PACKAGE_ALLOWLIST and n not in _ra)
        if added:
            names = ", ".join(n for _d, n in added[:12])
            tail += (f"\n❌ [污染物外溢] 本次运行在包目录/仓库根新建了 {len(added)} 项: {names}"
                     f"\n   ⇒ 该测试的输出未落到 `<repo>/.tmp/scratch/`"
                     f"（DACH_TEST_TMP={env.get('DACH_TEST_TMP')}）"
                     f"——请把裸 tempfile/相对 cwd 写入改走单源"
                     f"（deeparche.tests._test_bootstrap.scratch_path / "
                     f"deeparche.scripts.scratch.scratch_dir）")
            rc = rc or 97
    return target.name, rc, dt, tail


# 包目录顶层白名单（2026-10-06 根治）：非白名单条目 = 测试残留，机械拦截。
PACKAGE_ALLOWLIST = {
    "__pycache__", ".ruff_cache", ".pytest_cache",
    "ARCHITECTURE.md", "CHANGELOG.md", "CONSISTENCY_CHECK.md", "CONTRACT.md",
    "README.md", "__init__.py", "dist.toml",
    "builtin", "core", "docs", "examples", "llm", "orch", "product",
    "protocols",   # 接入入口协议包（2026-10-14 批2）
    "harness",     # 唯一渠道公共 PyAPI（2026-12-07 T4）
    "scripts", "tests",
}


#: 仓库根**允许存在**的顶层条目——其余**一律报为残留**（用户 2026-10-17 裁定：
#: "白名单之外的新条目一律报"）。与 `PACKAGE_ALLOWLIST` **同一判据形态**
#: （白名单覆盖双向：既防漏报已知形态，也防"新形态没人管"）。
#:
#: 两级来源：
#:   ① **git 跟踪的顶层条目**（自动派生，见 `_root_allowed`）——自维护：新目录
#:      一旦提交就自动被允许，**不必手改常量表**（手改表是漏报的温床）；
#:   ② 本表：**已 gitignore 但属正常存在**的本地产物 / IDE / 运行时数据。
#: 新增顶层目录的正确做法：**提交它**（自动进白名单）；若确属本地产物，
#: 在此加一行并写明来源（`.gitignore` 里的对应规则）。
_ROOT_LOCAL_ALLOWED = {
    # 环境与依赖（.gitignore: .venv/ .python-version）
    ".venv", ".python-version",
    # 构建/分发产物（.gitignore: dist/ build/）
    "dist", "build",
    # 版本控制 / IDE / 外部工具（.gitignore: .idea/ .vscode/ .kilo/ .kiro/
    # .mimocode/ .playwright-mcp/ .workbuddy-ai/）
    ".git", ".idea", ".vscode", ".kilo", ".kiro", ".mimocode",
    ".playwright-mcp", ".workbuddy-ai",
    # 本地 git worktree 容器（.gitignore: .worktrees/）——public_main/审计 worktree；
    # 非测试 scratch，不进入 public tree（仅本地容器，守卫不得误报）
    ".worktrees",
    # 测试/工具缓存（.gitignore: .pytest_cache/ .ruff_cache/ htmlcov/）
    ".pytest_cache", ".ruff_cache", "__pycache__", "htmlcov",
    # 运行时数据 / 本地配置（.gitignore: .deeparche/ .env）
    ".deeparche", ".env", ".env.example",
    # 临时区（项目约定的**唯一** scratch 落点，见 scripts/scratch.py）
    ".tmp", ".tmp-simple",
}

#: git 不可用时的兜底（WSL 本地副本等）——= 当前**跟踪条目**的快照。
#: 仅在 `git ls-tree` 失败时并入；正常路径以 git 为准（自维护）。
_ROOT_ALLOWED_FALLBACK = {
    ".github", ".gitignore", ".python-version", ".tasks", "AGENTS.md",
    "LICENSE", "README.md", "RELEASE_POLICY.md", "REVIEWERS.md", "TASKS.md",
    "archive", "code", "docs", "pyproject.toml",
    "requirements.txt", "toolshed", "uv.lock",
}

#: 允许的**前缀**（仅限上游工具自建、名字不可预知的产物）。
#: `pip-*`：pip 构建/解包临时目录——`.gitignore` 有明文注释（本机系统 TEMP 对
#: `.venv` 解释器不可写 ⇒ `tempfile` 回退到 `os.getcwd()` = 仓库根）。
_ROOT_ALLOWED_PREFIXES = ("pip-",)


#: 公开树模式下需要显式 `--public` 的检查（只影响这两项——其余检查/测试照常；
#: `check_cache_epoch.py` 不改参数，仅由 `DACH_CACHE_EPOCH_ROOT` 锚定 workspace）。
PUBLIC_ONLY_CHECK_ARGS: dict[str, tuple[str, ...]] = {
    "check_doc_drift.py": ("--public",),
    "check_terminology.py": ("--public",),
}


def _root_allowed(root: Path) -> set[str]:
    """仓库根白名单 = git 跟踪的顶层条目 ∪ 已知本地产物（见上两表）。

    为什么以 **git 为准**而不是纯常量表：白名单必须**自维护**——否则每次新增
    合法顶层目录都要手改这里，忘记改就变成新的漏报源（正是本轮要根治的形态）。
    git 失败（无 git / 非仓库 / WSL 本地副本）⇒ 并入 `_ROOT_ALLOWED_FALLBACK`
    （跟踪条目快照）——**只多不少**，宁可不报也不假报。

    `--full-tree`（2026-11-17）：`git ls-tree` 默认只列**当前目录前缀**下的条目。
    公开 staging 位于 `<repo>/.tmp/<staging>`（不在任何 tracked 前缀下）⇒ 旧命令
    返回空集，staging 顶层全部被误报为残留。加 `--full-tree` 后始终取仓库根顶层
    条目；源仓库根调用时前缀为空，结果不变（默认行为不变）。
    """
    allowed = set(_ROOT_LOCAL_ALLOWED)
    try:
        out = subprocess.run(["git", "ls-tree", "--name-only", "--full-tree", "HEAD"],
                             cwd=str(root), capture_output=True, text=True,
                             timeout=20, creationflags=_CREATE_NO_WINDOW)
    except (OSError, subprocess.SubprocessError):
        return allowed | _ROOT_ALLOWED_FALLBACK
    if out.returncode != 0:
        return allowed | _ROOT_ALLOWED_FALLBACK
    allowed |= {ln.strip() for ln in out.stdout.splitlines() if ln.strip()}
    return allowed


def _public_cache_anchor() -> Path | None:
    """公开 staging 的缓存纪元 workspace 锚定根（源仓库根）。

    仅当 staging 位于**另一个** git 工作树内（例如 `<repo>/.tmp/public_tree`）
    时返回该工作树根；源仓库自身/独立公开检出返回 None（默认行为不变）。
    `check_cache_epoch.py` 的 `system_norm` 含绝对 workspace 路径——公开 staging
    直接复算会把"路径重定位"误报成代码漂移；本锚定根让复算回到声明口径。
    """
    try:
        out = subprocess.run(["git", "-C", str(REPO_ROOT), "rev-parse",
                              "--show-toplevel"],
                             capture_output=True, text=True, encoding="utf-8",
                             errors="replace", timeout=20,
                             creationflags=_CREATE_NO_WINDOW)
    except (OSError, subprocess.SubprocessError):
        return None
    if out.returncode != 0:
        return None
    top = Path(out.stdout.strip()).resolve()
    if os.path.normcase(str(top)) == os.path.normcase(str(REPO_ROOT)):
        return None
    return top


def _root_residue(root: Path) -> list:
    """仓库根**白名单之外的顶层条目**（用户明确要求：不得污染有用目录）。

    2026-10-17 改造（用户裁定）：此前是**名字黑名单**——`_DIRT_PAT` 只匹配
    `dach_test_|gen_tree_|eval_|stress_|bench_|tmp*` ⇒ **非既有前缀的残留一律
    逃检**。实测漏报：`helpskl2_ro_4wt63` / `skillsout__copxvlf`（探针脚本裸用
    `tempfile.mkdtemp()`，本机回退链末端是 `os.getcwd()` ⇒ 落进仓库根）。
    黑名单的根本缺陷是**只能报"想起来过的形态"**；白名单覆盖双向。
    """
    allowed = _root_allowed(root)
    try:
        return sorted(n for n in os.listdir(root)
                      if n not in allowed
                      and not n.startswith(_ROOT_ALLOWED_PREFIXES))
    except OSError:
        return []


def _rm_readonly_safe(path: str) -> bool:
    """删一棵树——**只读感知**（Windows git object 属性）。返回是否删净。

    `[根因]`（2026-10-18）此前用 `shutil.rmtree(d, ignore_errors=True)`：
    `rmtree` **不**处理只读文件——Windows 上遇只读项抛 `PermissionError`
    （`WinError 5`），而 `ignore_errors=True` **把它吞掉** ⇒ 目录**静默残留**。
    实测（`.tmp/_prune_cost.py`）：332 个 run 室全部含只读文件（抽样 949/949、
    973/973 …）⇒ prune **一个都没删掉**，却每次都白走一遍遍历：
    抽样平均 0.55s/室 ⇒ 每次闸门在**开跑前**空烧 ≈183s（330k 文件 / 497MB
    长期累积）。该耗时落在 `t_start` **之前** ⇒ 闸门自报的"耗时 62s"看不见它。

    修法：`onerror` 回调按只读项 `chmod +w` 后重试（Windows 惯用解）；
    仍失败则**返回 False** 由调用方**可见上报**（铁律：不静默降级）。
    """
    def _retry(func, target, _exc) -> None:
        try:
            os.chmod(target, stat.S_IWRITE)
            func(target)
        except OSError:
            pass

    shutil.rmtree(path, onerror=_retry)
    return not os.path.exists(path)


def _prune_old_runs(base: Path, keep: int = 3, protect: str = "") -> None:
    """保留最近 keep 个 `test_run_*` 暂存目录（`.tmp/` 内，避免无限累积）。

    `protect`（2026-10-09）：只清理**名字严格小于本次**的 run ⇒ 本次及以后的 run
    绝不被触碰。此前若误删**正在跑**的 run，其子进程的 `TEMP` 会指向不存在的目录
    ⇒ 候选链回退到末端 `os.getcwd()`（本机实测：`c:\\temp`/`c:\\tmp`/
    `%SYSTEMROOT%\\Temp` 目录存在但不可写，cwd 是唯一可写末端）⇒ 污染源码树。

    删不净**可见上报**（2026-10-18）：只读残留此前被 `ignore_errors=True` 吞掉
    ⇒ 无人察觉地累积到 332 个室 / 330k 文件 / 497MB（详见 `_rm_readonly_safe`）。
    """
    try:
        runs = sorted(d for d in base.iterdir()
                      if d.is_dir() and d.name.startswith("test_run_")
                      and d.name < protect)
    except OSError:
        return
    doomed = runs[:-keep] if len(runs) > keep else []
    if not doomed:
        return
    failed = [d.name for d in doomed if not _rm_readonly_safe(str(d))]
    if failed:
        print(f"  ⚠ 暂存室清理未删净 {len(failed)}/{len(doomed)} 个"
              f"（如 {', '.join(failed[:3])}）——磁盘会持续增长，"
              f"请检查是否有进程仍占用 `{base}`")


#: **独占套件**：必须**串行、且不与任何套件重叠**运行。
#:
#: 判据：该套件会在**监视面（包目录 / 仓库根）内故意制造瞬时条目**以自证守卫判据
#: ⇒ 并行时别的套件的 before/after 快照窗口会跨到该瞬时条目 ⇒ **旁观者被顶罪**
#: （`rc = rc or 97`），表现为"每次失败套件不同、单跑恒绿"。
#:
#: `[根因]` 2026-10-18 实测复现（`.tmp/_gate_batch1.log`）：
#: `check_scratch_isolation.py` 的自证项 J 在仓库根建 `residue_probe_zz`（毫秒级
#: 建→验→删），恰逢 `check_capability_matrix.py`（1.4s，窗口宽）在跑
#: ⇒ 后者被报 `❌ [污染物外溢] … 新建了 1 项: residue_probe_zz`。
#: **不是套件不稳**，是"自证探针"与"归属检测"共用一个监视面。
#:
#: 新增到此表的前提（满足其一）：
#:   1) 该套件**必须**在监视面内造瞬时条目（否则不该独占——独占会让它退出并行提速）。
#:   2) 临时改写共享跟踪文档（如 ARCHITECTURE.md、docs/feature_tree.html）以自证
#:      漂移判据的自证测试（如 test_feature_tree.py）也需独占：改写窗口内若与
#:      并行 `check_feature_tree.py` / `test_api_contract.py` 并发读取同一文档，
#:      Windows 会报 `OSError [Errno 22]`（2026-12-27 L2 实测）。
#: 独占套件仍走 `_run_one(..., watch=...)`：
#: 探针在自身窗口内建→删（前后快照相同）不误伤自己，真残留照样被归属。
EXCLUSIVE_SUITES = frozenset({
    "check_scratch_isolation.py",
    # 临时改写共享跟踪文档（ARCHITECTURE.md / docs/feature_tree.html）自证漂移：
    # 避免与并行 check_feature_tree.py / test_api_contract.py 并发读写竞争。
    "test_feature_tree.py",
})

#: **前置串行套件**（Phase 0，先于并行池；2026-11-22 · OUT-418）。
#:
#: 判据：启动外部工具/冷缓存代价高，且与 heavy tests 同时运行会互相拖慢。
#: 放到并行池前串行跑：既让冷启动成本只发生一次，也避免 `uvx ruff` 的首次
#: 安装/扫描与 `test_revert`/`test_code_index_pack` 等重资源套件争 CPU。
#: 这不是正确性隔离（正确性隔离见 `EXCLUSIVE_SUITES`），也不改变测试内容/L1
#: 归属；仅调整调度顺序。
PREFLIGHT_SUITES = frozenset({
    "check_lint.py",
})

#: 资源重套件（Phase 2 heavy lane，2026-11-20）。只影响**并发调度**，
#: 不改变测试内容/L1 归属；默认关闭（`--heavy-lane 0`），因为 OUT-373
#: 根因修复后尚未证明收益。启用时这些套件最多占 1–2 个 worker，其余
#: worker 由 light lane 填满；不得把它们塞进 EXCLUSIVE_SUITES。
HEAVY_SUITES = frozenset({
    "test_code_index_pack.py",       # HTTP server + ToolHost
    "test_revert.py",                # git snapshot/checkpoint
    "test_revert_from_archive.py",   # archive/分支恢复
    "test_checkpoint_perf.py",       # git stage/checkpoint
    "test_commands_side_effects.py", # ToolHost + checkpoint
    "test_tool_host.py",             # process IPC
})

#: **长套件优先**（2026-12-02 · OUT-589 / REPORT-555 调度尾延迟）：
#: 默认是单一 worker 池 + 按文件名提交；`test_revert` 等长套件文件名靠后
#: ⇒ 启动偏晚，尾部决定 wall。已知长套件先提交，短套件填满剩余 worker。
#: **只调整提交顺序**：测试集合/并发/EXCLUSIVE/PREFLIGHT/HEAVY_SUITES 语义均
#: 不变；排序不是测试契约（未列入的新套件按名称排队，不影响 L1 归属）。
PRIORITY_SUITES = frozenset({
    "test_revert.py",
    "test_code_index_pack.py",
    "test_cli_integration.py",
    "test_commands_side_effects.py",
    "test_product_api.py",
    "test_subagent.py",
    "test_webfetch_recall.py",
    "test_supervisor.py",
    "test_config_sync.py",
    "test_checkpoint_perf.py",
})


def _schedule_key(target: Path) -> tuple[int, str]:
    """默认并行提交顺序：长套件优先（0），其余按名称（1）——确定性排序。"""
    return (0 if target.name in PRIORITY_SUITES else 1, target.name)


def _submit_ramped(pool, submit_one, targets: list[Path], limit: int) -> dict:
    """初始 ramp 提交（OUT-592）：先 `min(4, limit)` 个，0.5s 后其余。

    只改变**提交时刻**——任务集合、并发上限、EXCLUSIVE/PREFLIGHT/heavy lane
    语义均不变；返回 `{future: target}` 供 `_consume` 统一收集。
    """
    futs = {}
    first = min(_RAMP_INITIAL, max(1, int(limit)), len(targets))
    for t in targets[:first]:
        futs[submit_one(t)] = t
    if first < len(targets):
        time.sleep(_RAMP_DELAY_S)
        for t in targets[first:]:
            futs[submit_one(t)] = t
    return futs


def _package_residue(pkg: Path) -> list:
    """包目录内非白名单顶层条目（测试临时目录回退到 cwd 时的遗留）。

    背景（2026-10-06 实测）：见 `tests/_test_bootstrap.py::isolate_temp_dir`
    的根因说明——子进程 cwd = 本包目录，临时根曾被解析到 cwd ⇒ 残留静默累积。
    """
    try:
        return sorted(n for n in os.listdir(pkg) if n not in PACKAGE_ALLOWLIST)
    except OSError:
        return []

def main() -> int:
    parser = argparse.ArgumentParser(description="全量回归驱动（并行 + WSL 本地副本）")
    parser.add_argument("--python", default=sys.executable, help="解释器路径")
    parser.add_argument("--slow-warn", type=float, default=60.0,
                        help="慢测试告警阈值（秒，默认 60）——逐项计时超阈值即"
                             "告警并给慢项清单（2026-10-18 用户要求：测试过长"
                             "须提示检查是否存在异常测试导致）")
    parser.add_argument("--total-warn", type=float, default=120.0,
                        help="**全量总耗时**告警阈值（秒，默认 120 = 硬上限）——"
                             "超过即警告并要求定位根因。**允许临时指定**（如"
                             "`--total-warn 240`）：测试点显著增多且确属必要耗时时"
                             "可临时放宽；**长期放宽须在 .tasks 台账写明理由**")
    parser.add_argument("--concurrency", type=int,
                        default=_DEFAULT_CONCURRENCY,
                        help="并行度（默认：Windows=min(max(核数,5),14)——16 个"
                             "并发子进程同时加载 DLL 会触发瞬态导入失败，故默认"
                             "14 并配合 DLL 预热/ramp；其他平台 = "
                             "min(max(核数,5),16)；IO 密集 subprocess；"
                             "显式 N 覆盖默认）")
    parser.add_argument("--heavy-lane", type=int, choices=(0, 1, 2), default=0,
                        help="资源重套件并发上限（0=关闭，默认；1–2=启用 "
                             "heavy lane，light lane 填满剩余 worker；"
                             "不改变测试内容/EXCLUSIVE_SUITES）")
    parser.add_argument("--public", action="store_true",
                        help="公开树模式：check_doc_drift / check_terminology 传 "
                             "--public（不依赖私有 .tasks/.reviewer/toolshed）；"
                             "暂存树位于源仓库工作区内时同时锚定缓存纪元 "
                             "workspace；默认不传，私有完整行为不变")
    args = parser.parse_args()

    # 1. WSL 9P 挂载 → 本地副本（IO 快 100-300 倍——2026-08-17 根因修复）
    work_dir = CODE_DIR
    if _is_wsl_mounted(CODE_DIR):
        print("WSL 9P 挂载检测——同步本地副本…")
        work_dir = _prepare_local_copy(CODE_DIR)
        print(f"  副本: {work_dir}")
    else:
        print(f"直接运行（{sys.platform}）")

    # 用户级配置隔离（2026-09-11 B1——测试不得依赖开发机真实 ~/.deeparche：
    # 全局配置含 provider 的 ${ENV} 引用时，未加载 .env 的测试进程会显式报错）。
    # DACH_TEST_HOME 供 tests/_test_bootstrap（B2）识别"已隔离"——避免重复建目录。
    # 测试暂存根（2026-10-06 用户裁定）：**统一落 `<repo>/.tmp/`**，不依赖
    # `tempfile.gettempdir()`（其在 Windows 上的候选链末端含 `os.getcwd()`，
    # 环境异常时会把临时目录建进仓库/包目录并静默累积）。保留最近 3 次以便查验。
    run_id = time.strftime("%Y%m%d-%H%M%S")
    scratch = scratch_root() / f"test_run_{run_id}"
    prepare_scratch(scratch)
    # 只清理**更早**的 run（绝不碰本次——此前若误删当前根，子进程会回退到 cwd）
    _prune_old_runs(scratch_root(), keep=3, protect=scratch.name)
    child_cwd = scratch / CHILD_CWD_NAME
    # 子进程环境（**单源**——与 check_scratch_isolation.py 共用，杜绝两处漂移）
    env = build_child_env(scratch, work_dir)
    if args.public:
        _anchor = _public_cache_anchor()
        if _anchor is not None:
            env["DACH_CACHE_EPOCH_ROOT"] = str(_anchor)
            # public staging 是源仓库的一次性副本：复用源仓库的 uvx ruff
            # 工具/包缓存，避免每个 staging 首次 check_lint 重新安装 ruff
            # （OUT-418 实测冷启动 12–22s；共享缓存热启动约 1s）。
            # 独立 public 检出（anchor=None）仍走 staging 自己的 scratch。
            env["DACH_RUFF_CACHE_ROOT"] = str(
                scratch_mod.repo_tmp_dir(_anchor) / scratch_mod.SCRATCH_NAME / "uv")
    for _d in (scratch / "tmp", scratch / "home", child_cwd):
        assert _d.is_dir(), f"scratch 子树缺失（不得启动子进程）: {_d}"

    # 2. 收集全部项（测试套件 + 检查脚本——2026-08-26 任务D 增 doc_drift）
    items = sorted((work_dir / "tests").glob("test_*.py")) + [
        work_dir / "scripts" / "check_dependencies.py",
        work_dir / "scripts" / "check_terminology.py",
        work_dir / "scripts" / "check_feature_tree.py",
        work_dir / "scripts" / "check_doc_drift.py",
        # 退役符号零残留守卫（2026-10-22 · P4 封板）：把"人工 grep 0 命中"
        # 变成机械闭环（复核打回后新增；<1s）——符号清单见守卫脚本本身。
        work_dir / "scripts" / "check_retired_symbols.py",
        # Phase B（2026-10-23）：转录路径守卫（load 纯读/无第二写者/
        # CRITICAL_KINDS 事实）——与 `check_retired_symbols` 同族。
        work_dir / "scripts" / "check_transcript_paths.py",
        # A7 固化（2026-09-29）→ 2026-10-01 摘除：前端接线守卫随 `webui`
        # 展示层一并归档（恢复步骤见 `code/archived/webui/RESTORE.md` §2.2）
        #
        # 归档面零残留守卫（2026-10-01）：展示层归档后树内不得再有活引用；
        # face 在档时自动放行（恢复演练无需改守卫）
        work_dir / "scripts" / "check_face_residue.py",
        # 多构建发行守卫（2026-10-01）：声明 dist.toml ↔ 仓库 ↔ 实际 wheel
        # 三方一致（所有权/依赖方向/同版本/公开 API 归属）；无产物时显式跳过 B 段
        work_dir / "scripts" / "check_dist_manifest.py",
        # 命令面补全批次·第 1 步（2026-10-01）：work_dir 解析**单源**守卫——
        # `product/**` 内 `work_dir=` 不得直传 cwd()/字面量/模块常量，唯一入口
        # `product/orch/config.py::resolve_work_dir`
        work_dir / "scripts" / "check_workdir_source.py",
        # 测试归属守卫（2026-10-06 · W3-1）：`tests/ownership.toml` 完备 + 归档
        # 零残留 + 存活必有测或豁免 + 与 `dist.toml` 同源（**发现机制不变**——
        # 仍按文件名扁平 glob，只在此追加一项检查；测试不挪目录）
        work_dir / "scripts" / "check_test_ownership.py",
        # 语言级 lint 守卫（2026-10-11 用户裁定：最小集纳管 ruff）——
        # F811 重复定义 / F821 未定义名 / F841 未使用变量（**生产面**；
        # 规则集与排除项在 `pyproject.toml [tool.ruff]`，版本锁在 dev 依赖组）；
        # ruff 不可用时**可见跳过**（rc=0——保住"干净环境可跑完整闸门"）
        work_dir / "scripts" / "check_lint.py",
        # 解释器契约 + 全量语法闸门（2026-10-09）：`requires-python = ">=3.10"`
        # 与 `.python-version` 钉住基准；包内**每个** .py 必须可解析——此前
        # `test_subagent_depends_on.py` 用了 3.12 才合法的 f-string 写法（含反斜杠），
        # 在 3.11 下是 SyntaxError（导入即失败）⇒ 一条从未生效的防线。
        work_dir / "scripts" / "check_python_syntax.py",
        # 测试临时数据**落点**守卫（2026-10-09 用户裁定）：铁律 = 测试/脚本的临时数据
        # **只能**落 `<repo>/.tmp/scratch/`（不得进源码树/仓库根/**系统临时目录 C:\…**）。
        # 可执行证明（非事后扫描）：构造"TEMP 指向不存在目录"的**最坏环境**，
        # 用真实的 `build_child_env` + sitecustomize 起子进程，当场量落点。
        work_dir / "scripts" / "check_scratch_isolation.py",
        # 临时落点显式化守卫（2026-10-10 事故根治的二道防线）：包内凡
        # `tempfile` 的创建调用**必须显式给 dir=**——否则落点会由
        # `gettempdir()` 决定，而它在 Windows 上**末端是 cwd**（实测仓库根
        # 出现被锁定的 `tmp*` 文件）。
        work_dir / "scripts" / "check_temp_dir_source.py",
        # 缓存纪元声明复算守卫（2026-10-12 · T6-R2）：CHANGELOG 的 system_norm/tools
        # sha256 与工具数此前**手工写、无复算**（我方上一轮发行记录也在这个洞里）；
        # 本守卫复算当前树（与 toolshed 仪器同算法）并与**最新版**声明比对（不改历史段）
        work_dir / "scripts" / "check_cache_epoch.py",
        # 命令补全端到端检查（2026-10-12 · 用户裁定"避免补全失效/命令清单不可得"复发）：
        # 真实装配**全部能力面**（业务命令 + builtin 族 + 全部 packs，走真实装载链）⇒
        # 逐命令逐**参数位**扫描候选，四类失败即红：死声明 / 源名越域 /
        # 固定词表与 help 不一致 / 补全清单 ⊄ `/help`。
        # 为什么单独一项：`tests/test_completer.py` 的守卫只覆盖它自己装配的注册表
        # （业务命令 + 两条 builtin）——packs 与其余 builtin 族的漏声明查不出来
        # （`/goal` 就是这么漏的）。
        work_dir / "scripts" / "check_command_completion.py",
        # 能力单源 / 面接线覆盖守卫（2026-10-13 · A2-b 防回潮）：本轮 A1–A4 的
        # 共同缺陷形态是"实现齐全、只在某一面被调用"⇒ 其它面静默失效。修好后
        # 极易回潮（删一个调用点、加第二个接线点），而测试未必红 ⇒ 把"哪两面
        # 都该调"变成机械判据：S1 `startup_sync` 装配单源；S2 `flush_turn_boundary`
        # 三面覆盖（CLI 交互/CLI 脚本/服务面）；S3 `next_turn_input` 两面覆盖。
        work_dir / "scripts" / "check_single_source.py",
        # 运行期能力面单源守卫（2026-10-15 · T-B）：把"运行期可切换能力 × 各面
        # 是否真的可达"变成**声明 + 机械核对**（声明单源在脚本内
        # `RUNTIME_CAPABILITIES`）。本批起因：工作区切换的三处"快照式引用"
        # （command_ctx 真源 / args.work_dir / task_env）**全靠人工排查**才发现 ⇒
        # 新增一条运行期能力/新增一个面若漏接线，这里当场红。判据 CM1–CM6：
        # 声明自洽 / 命令在册 / 参数在册 / 面接线可达 / 真源单点 / 禁快照回潮。
        work_dir / "scripts" / "check_capability_matrix.py",
        # 不弹窗守卫（2026-10-19 用户反馈"黑窗口又出来了"）：闸门/发行链里的
        # **每个** subprocess 调用必须带 `creationflags`——否则父进程无控制台时
        # Windows 会为每个子进程分配新控制台窗口（W3-7 实测上百个闪烁窗口；
        # 当次修复只覆盖了闸门自身的 2 处 spawn，套件内部的 10 处从未覆盖）。
        work_dir / "scripts" / "check_spawn_no_window.py",
        # 测试自洽性守卫（2026-10-19——用户裁定"测试该自己 mock 值，不该读仓库根
        # 的 .deeparche/"）：`tests/**` 里读配置的函数（make_checker / build_rules /
        # load_config / assemble_session …）若用 cwd 当工作区 ⇒ 读进开发机的本机
        # 权限配置（gitignore 状态）⇒ 断言取决于"谁在哪台机器上跑"。本次实测代价：
        # 17 项"失败"里 7 项纯由此产生，且闸门的 cwd 隔离让它们**在闸门里是绿的**
        # （台账 R8）⇒ 必须机械执法，不能只写注释。
        work_dir / "scripts" / "check_tests_hermetic.py",
        # 装配链**单点写入**守卫（2026-10-20 装配链审计）：模型派生状态的 4 类写入
        # （rebuild_llm 调用 / compaction.max_tokens / capabilities / checkpoint
        # 的 provider·model）只允许出现在 `product/orch/model_state.py`——否则下次
        # 又会「各处自己抄一遍、漏一个就静默不一致」（审计查出 5 处正是此形态）。
        # 矩阵测试只覆盖「走单点函数」的路径，抓不到绕过 ⇒ 必须静态执法。
        work_dir / "scripts" / "check_model_state_single_source.py",
    ]

    # 2a. **独占套件**（必须**串行**、且不与任何套件重叠）——见 `EXCLUSIVE_SUITES`。
    # 它们会在**监视面内**故意制造瞬时条目以自证判据 ⇒ 与并行套件同跑时，
    # 别的套件的 before/after 窗口会跨到该瞬时条目 ⇒ **旁观者被顶罪**
    # （2026-10-18 实测复现：`check_capability_matrix.py` 因
    #  `residue_probe_zz` 被报"污染物外溢"，单跑恒绿）。
    preflight = [t for t in items if t.name in PREFLIGHT_SUITES]
    exclusive = [t for t in items
                 if t.name in EXCLUSIVE_SUITES and t.name not in PREFLIGHT_SUITES]
    parallel = sorted((t for t in items
                       if t.name not in EXCLUSIVE_SUITES
                       and t.name not in PREFLIGHT_SUITES),
                      key=_schedule_key)

    results: list[tuple[str, int, float, str]] = []
    t_start = time.time()
    _watch = (CODE_DIR, CODE_DIR.parent.parent)       # 包目录 + 仓库根（归属检测面）
    _public_args = PUBLIC_ONLY_CHECK_ARGS if args.public else {}
    for t in preflight:
        results.append(_run_one(args.python, t, child_cwd, env, _watch,
                                _public_args.get(t.name, ())))
    for t in exclusive:
        results.append(_run_one(args.python, t, child_cwd, env, _watch,
                                _public_args.get(t.name, ())))

    # 3. 并行执行（线程池——subprocess IO 密集）
    # Windows DLL 预热（OUT-592）：一次轻量子进程先把 `ssl`/`shell32`/`shutil`
    # 涉及的 DLL 读入系统缓存，避免 14 个 worker 同时冷加载竞争（预热失败
    # 按停止条件 closeout，不伪造测试通过）。
    if sys.platform == "win32":
        _warm_ok, _warm_dt, _warm_err = _windows_dll_warmup(
            args.python, child_cwd, env)
        if not _warm_ok:
            print(f"❌ DLL 预热失败（{_warm_dt:.2f}s）——按 OUT-592 停止条件"
                  f"closeout：", file=sys.stderr)
            print(_warm_err, file=sys.stderr)
            return 2
        print(f"  DLL 预热完成（{_warm_dt:.2f}s）")
    # Phase 2 heavy lane（可选）：资源重套件限 1–2 worker，light lane 使用
    # 剩余 worker；默认关闭，先由 OUT-373 消除重复 server/client 根因。
    heavy: list[Path] = []
    light: list[Path] = list(parallel)
    heavy_cap = 0
    if args.heavy_lane and args.concurrency > 1:
        heavy = [t for t in parallel if t.name in HEAVY_SUITES]
        light = [t for t in parallel if t.name not in HEAVY_SUITES]
        heavy_cap = min(int(args.heavy_lane), int(args.concurrency))
        # 没有余量给 light lane 时，heavy 分类没有调度意义；退回单 pool，
        # 绝不超过用户给定的总并发。
        if heavy and light and args.concurrency <= heavy_cap:
            heavy, light, heavy_cap = [], list(parallel), 0
        print(f"  heavy lane: {len(heavy)} 项 / 上限 {heavy_cap}；"
              f"light lane: {len(light)} 项")

    def _submit_one(pool, target: Path):
        return pool.submit(_run_one, args.python, target, child_cwd, env,
                           _watch, _public_args.get(target.name, ()))

    def _consume(futs) -> None:
        for fut in concurrent.futures.as_completed(futs):
            name, rc, dt, tail = fut.result()
            results.append((name, rc, dt, tail))
            tag = "✓" if rc == 0 else "✗"
            _slow = " ⚠慢" if dt >= args.slow_warn else ""
            print(f"  {tag} {name} ({dt:.1f}s){_slow}")
            if rc != 0:
                print(tail[-500:])

    if heavy_cap and heavy:
        futs = {}
        light_workers = (max(1, int(args.concurrency) - heavy_cap)
                         if light else 0)
        with concurrent.futures.ThreadPoolExecutor(
                max_workers=heavy_cap) as heavy_pool:
            futs.update(_submit_ramped(
                heavy_pool, lambda t: _submit_one(heavy_pool, t),
                heavy, heavy_cap))
            if light:
                with concurrent.futures.ThreadPoolExecutor(
                        max_workers=light_workers) as light_pool:
                    futs.update(_submit_ramped(
                        light_pool, lambda t: _submit_one(light_pool, t),
                        light, light_workers))
                    _consume(futs)
            else:
                _consume(futs)
    else:
        with concurrent.futures.ThreadPoolExecutor(
                max_workers=args.concurrency) as pool:
            futs = _submit_ramped(
                pool, lambda t: _submit_one(pool, t), light, args.concurrency)
            _consume(futs)
    for name, rc, dt, tail in [r for r in results
                               if r[0] in EXCLUSIVE_SUITES or r[0] in PREFLIGHT_SUITES]:
        print(f"  {'✓' if rc == 0 else '✗'} {name} ({dt:.1f}s)")
        if rc != 0:
            print(tail[-500:])

    # 4. 汇总（顺序稳定——按名称排序输出失败清单）
    results.sort(key=lambda x: x[0])
    failed = [(n, rc) for n, rc, _, _ in results if rc != 0]
    total = len(results)
    elapsed = time.time() - t_start
    # 4a. **全量总耗时计时器与告警**（2026-10-18 用户要求）：超阈值即警告并
    #     要求**检查是否有异常测试**；阈值**允许临时指定**（`--total-warn`）——
    #     测试点显著增多且确属必要耗时时可临时放宽；长期放宽须在
    #     `.tasks/DOING/测试耗时登记与维护要求-*.md` 写明理由（含测试点数与耗时）。
    if elapsed >= args.total_warn:
        print(f"  ⚠ 总耗时告警：{elapsed:.1f}s ≥ 阈值 {args.total_warn:.0f}s"
              f"（{total} 项）——请检查是否有**异常测试**（先剖析，勿猜）；"
              f"若确属必要耗时（测试点增多）可临时 `--total-warn <更大值>`，"
              f"长期放宽须在 .tasks 台账写明理由。")
    # 4b. **耗时标记与告警**（2026-10-18 用户要求）：逐项计时已在上面逐行打出；
    #     此处给"慢项清单 + 超阈值告警"，并提示**检查是否存在异常测试**——
    #     闸门若莫名变慢，通常正是某个测试引入了不该有的开销（实测先例：
    #     工具装载 `resolve()` 热路径占单文件 82% ⇒ 46s；详见
    #     `.tasks/DOING/测试闸门提速-定位与修复-20261018.md`）。
    _slow = sorted(((dt, n) for n, _rc, dt, _t in results), reverse=True)
    _over = [(dt, n) for dt, n in _slow if dt >= args.slow_warn]
    print()
    if _slow:
        print("  耗时 Top10: " + " · ".join(
            f"{n} {dt:.1f}s" for dt, n in _slow[:10]))
    if _over:
        print(f"  ⚠ 慢测试告警（≥{args.slow_warn:.0f}s，{len(_over)} 项）: "
              + ", ".join(f"{n}({dt:.1f}s)" for dt, n in _over[:10]))
        print("     处置：① **剖析**定位（勿猜——先例：resolve() 热路径）；"
              "② 单项超阈值须在 `.tasks/DOING/测试耗时登记-*.md` 写明原因与维护要求；"
              "③ 与其他测试**无绑定**的长测试 ⇒ 按类拆成独立文件，闸门按文件并行即可覆盖。")
    print()
    residue = _package_residue(CODE_DIR) + _root_residue(CODE_DIR.parent.parent)
    if not failed and not residue:
        print(f"全部通过 ✅（{total}/{total} 项，耗时 {elapsed:.1f}s）")
        return 0
    if failed:
        print(f"存在失败 ❌（{len(failed)} 项，耗时 {elapsed:.1f}s）: "
              f"{', '.join(n for n, _ in failed)}")
    if residue:
        print(f"目录残留 ❌（{len(residue)} 项——**白名单之外的顶层条目**）: "
              f"{', '.join(residue[:20])}")
        print("   判据（2026-10-17 起为白名单）："
              "仓库根 = git 跟踪条目 ∪ 已知本地产物（`_ROOT_LOCAL_ALLOWED` + `pip-*`）；"
              "包目录 = `PACKAGE_ALLOWLIST`。")
        print("   处置：① 测试/脚本输出应落 `.tmp/`（见 scripts/scratch.py）⇒ 删除即可；"
              "② 确属本地产物 ⇒ 加进 `_ROOT_LOCAL_ALLOWED` 并注明来源；"
              "③ 确属仓库内容 ⇒ 提交它（提交后自动进白名单）。")
    return 1


if __name__ == "__main__":
    sys.exit(main())
