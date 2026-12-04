r"""scratch —— 测试/脚本临时落点的**唯一管理器**（单源；2026-10-06 建，2026-10-13 升为管理器）。

铁律（用户裁定 2026-10-09 / 2026-10-13）：**测试与脚本的临时数据只能落
`<repo>/.tmp/scratch/` 下**——不得写进源码树（`code/deeparche`）、不得写进仓库根、
**也不得写到系统临时目录（C:\…）**。

为什么需要"管理器"而不是"一个路径函数"
----------------------------------------
落点正确需要**四件事同时成立**，缺一即漏：

1. **根解析**——不依赖 `gettempdir()`：CPython 在 Windows 上的候选链
   `TMPDIR/TEMP/TMP` → `~\AppData\Local\Temp` → `%SYSTEMROOT%\Temp` → `c:\temp` →
   `c:\tmp` → `\temp` → `\tmp` → **`os.getcwd()`**；本机实测后三者目录**存在但不可写**
   ⇒ 一旦 `TEMP` 失效，回退**必然**命中 cwd（不是偶发）。
2. **钉扎**——`TEMP`/`TMP`/`TMPDIR` + `tempfile.tempdir` 直接赋值 ⇒ `mkdtemp`
   在**结构上**无法逃出 room。
3. **硬校验**——钉不到 room 之下 ⇒ **立刻失败**（绝不静默退回 C 盘/cwd；
   本仓铁律：能探测就保真，探测不了就可见拒绝）。
4. **回收**——只删**本进程自建**的根；runner 注入的共享根由 runner 处置
   （否则先退出的子进程会删掉共享目录，同批其他子进程 `mkdtemp` 竞态失败）。

此前 1–4 在 `run_all_tests.py` 与 `tests/_test_bootstrap.py` **各写一份**
（漂移风险——`check_scratch_isolation.py` 自己记过"两处漂移曾导致'守卫以为跑了钉扎、
实际没跑'的假绿"），且**非测试脚本完全不受保护**：2026-10-13 实测，临时探针脚本的
裸 `mkdtemp` 落进**仓库根**，触发全量闸门的污染守卫，让并发套件被一起判红。
⇒ 收成**本模块单源**，三面共用：

- `run_all_tests.py`：`prepare_run_room()` + `child_env()` + `SITECUSTOMIZE_SRC`；
- `tests/_test_bootstrap.py`：`ensure_root()`（导入即钉扎）+ `new_dir()`；
- **任意脚本**：`scripts/scratch_run.py <script.py>`（先钉扎再执行），或
  `from deeparche.scripts.scratch import ensure_root; ensure_root("script_")` 一行接入。

机械保障：`scripts/check_scratch_isolation.py`（A–I 判据，挂全量闸门）。
"""

from __future__ import annotations

import atexit
import os
import shutil
import tempfile
from pathlib import Path

#: 仓库标记：同时存在这两者才认作仓库根（防误判）
_MARKERS = ("pyproject.toml", os.path.join("code", "deeparche"))

#: 暂存集合名——`.tmp/` 下唯一承载测试/脚本临时数据的目录（用户指定的 `xxx`）
SCRATCH_NAME = "scratch"

#: 运行室内的子树名（**单源**——runner 与守卫共用，杜绝两处各写一份）
SUB_TMP = "tmp"          # 临时根（`tempfile` 的去处）
SUB_HOME = "home"        # 用户级配置隔离（HOME/USERPROFILE/APPDATA）
SUB_CWD = "cwd"          # 子进程工作目录（**绝不是**源码树/仓库根）
SUB_PYSITE = "pysite"    # sitecustomize 目录（置 PYTHONPATH 首位）

#: 环境变量名（**单源**——跨进程约定）
ENV_RUN_ROOT = "DACH_TEST_TMP"    # 本次运行的临时根（runner 注入；子进程识别"已钉扎"）
ENV_TEST_HOME = "DACH_TEST_HOME"  # 用户配置隔离目录（runner 注入）
ENV_REPO_ROOT = "DACH_REPO_ROOT"  # 仓库根（供兜底与守卫核对）

#: 本进程自建的根（**只删这些**——见模块头第 4 条）
_OWNED: list[str] = []


# ============================================================
# ① 根解析（不依赖 gettempdir）
# ============================================================

def repo_root() -> Path:
    """仓库根（显式 env > 从本文件上溯找标记 > 上溯失败时用本文件的祖先）。"""
    env = os.environ.get(ENV_REPO_ROOT, "")
    if env and (Path(env) / _MARKERS[0]).is_file():
        return Path(env).resolve()
    here = Path(__file__).resolve()
    for cand in [here.parent, *here.parents]:
        if all((cand / m).exists() for m in _MARKERS):
            return cand
    return here.parent.parent.parent.resolve()


def repo_tmp_dir(repo: str | os.PathLike[str]) -> Path:
    """指定仓库的 `.tmp` 根（**只读路径**，不创建；供共享工具缓存定位）。"""
    return Path(repo) / ".tmp"


def room() -> Path:
    """**唯一落点根** = `<repo>/.tmp/scratch`（自动创建）。"""
    base = repo_tmp_dir(repo_root()) / SCRATCH_NAME
    base.mkdir(parents=True, exist_ok=True)
    return base


def scratch_dir(name: str = "") -> Path:
    """`<repo>/.tmp/scratch/<name>`（自动创建）。name 省略 = room 本身。

    **唯一落点**：任何"测试/脚本要写一次性的东西"都必须经此（或 `new_dir()`），
    不得裸用 `tempfile.mkdtemp()` 指望系统临时目录。
    """
    base = room()
    p = (base / name) if name else base
    p.mkdir(parents=True, exist_ok=True)
    return p


def scratch_root() -> Path:
    """钉扎临时根 = `<repo>/.tmp/scratch/`（`tempfile` 的唯一去处）。"""
    return room()


def prepare_run_room_for(run_dir: str | os.PathLike[str]) -> Path:
    """建**指定运行室**的四子树（`tmp`/`home`/`cwd`/`pysite`）并返回它。

    为什么 cwd 必须在运行室内（2026-10-09 结构性根治）：临时目录候选链末端是
    `os.getcwd()` ⇒ 一旦钉扎失效，**最坏情况**下脏输出也只落在
    `<repo>/.tmp/scratch/<run>/cwd/`——"只落 `.tmp/scratch/`"由**目录位置**保证，
    不再依赖任何环境变量是否健康。
    """
    run = Path(run_dir)
    assert_in_room(run)
    for sub in (SUB_TMP, SUB_HOME, SUB_CWD, SUB_PYSITE):
        (run / sub).mkdir(parents=True, exist_ok=True)
    return run


def prepare_run_room(run_id: str) -> Path:
    """建**本次运行**的运行室 `<room>/test_run_<run_id>/`（含四子树）并返回。"""
    return prepare_run_room_for(scratch_dir(f"test_run_{run_id}"))


# ============================================================
# ② 钉扎 + ③ 硬校验
# ============================================================

def assert_in_room(path: str | os.PathLike[str]) -> str:
    """**绊线**：落点必须在 room 之下，否则**硬失败**（不静默退回 C 盘/cwd）。"""
    root = os.path.abspath(str(room()))
    got = os.path.abspath(str(path))
    if got != root and not got.startswith(root + os.sep):
        raise RuntimeError(
            f"临时根不在 `<repo>/.tmp/scratch/` 下，已拒绝运行：\n"
            f"  实际: {got}\n  应在: {root} 之下\n"
            f"  铁律：测试/脚本的临时数据只能落项目根的 .tmp/scratch/。"
        )
    return str(path)


def pin(root: str | os.PathLike[str], *, owned: bool = False) -> str:
    """把 `tempfile` 的落点**钉住**到 `root`（env + `tempfile.tempdir`）+ 硬校验。

    `owned=True` ⇒ 记为"本进程自建"（退出时由 `cleanup_owned()` 删除）；
    runner 注入的共享根**不**记（由 runner 处置）。
    """
    pinned = assert_in_room(root)
    os.environ["TEMP"] = os.environ["TMP"] = os.environ["TMPDIR"] = pinned
    tempfile.tempdir = pinned
    if owned and pinned not in _OWNED:
        _OWNED.append(pinned)
        atexit.register(cleanup_owned)
    return pinned


def current_root() -> str:
    """当前已钉扎的根（未钉 / 不在 room 下 ⇒ 空串）。"""
    now = _OWNED[-1] if _OWNED else (tempfile.tempdir or "")
    if not now or not os.path.isdir(now):
        return ""
    try:
        assert_in_room(now)
    except RuntimeError:
        return ""
    return now


def ensure_root(prefix: str = "single_run_") -> str:
    """取（或建）**本进程**的钉扎根——幂等；脚本/测试的统一接入点。

    顺序（与原 `_test_bootstrap.isolate_temp_dir` 逐条一致）：
      ① runner 注入的 `DACH_TEST_TMP` 可用 ⇒ 复用它（**不**记 owned）；
      ② 本进程已钉在 room 下 ⇒ 复用（**幂等**——此前每次调用都建新根 ⇒ 每进程泄漏空目录）；
      ③ 否则在 room 下建 `<prefix>XXXX` 并记 owned（退出回收）。

    脚本用法（非测试）：`ensure_root("script_")`——一行即受保护。
    """
    injected = os.environ.get(ENV_RUN_ROOT, "")
    if injected and os.path.isdir(injected):
        return pin(injected)
    now = current_root()
    if now:
        return pin(now)
    made = tempfile.mkdtemp(prefix=prefix, dir=str(room()))
    return pin(made, owned=True)


def new_dir(prefix: str) -> str:
    """在**钉扎根**下建唯一目录（测试/脚本内部临时产物的统一入口）。

    为什么要有它（而不是裸 `mkdtemp`）：裸 `mkdtemp` 的落点由 `gettempdir()` 决定，
    而它在 Windows 上会回退到 `os.getcwd()`——实测 `test_revert.make_repo` 的裸
    `mkdtemp(prefix="snap_")` 因此把 32 个 `snap_*` 落进**包目录**，并连带让
    dist 清单守卫报 937 处"源码遗漏"。
    """
    return tempfile.mkdtemp(prefix=prefix, dir=ensure_root())


def cleanup_owned() -> None:
    """删除本进程自建的**全部**根（runner 注入的共享根不动）。幂等。"""
    while _OWNED:
        p = _OWNED.pop()
        if os.path.isdir(p):
            shutil.rmtree(p, ignore_errors=True)


# ============================================================
# ④ 子进程环境 + sitecustomize（runner 用；**单源**）
# ============================================================

def child_env(scratch: str | os.PathLike[str], *,
              code_dir: str | os.PathLike[str] | None = None,
              repo: str | os.PathLike[str] | None = None,
              base_env: dict | None = None) -> dict:
    """子进程环境（**单源**——runner 与 `check_scratch_isolation.py` 共用）。

    含三层保障：
      ① 临时根/用户配置隔离 → 全部指向本次运行室（`TEMP`/`HOME`/`DACH_*`）；
      ② `PYTHONPATH` **前置** sitecustomize 目录 ⇒ 每个子进程在**解释器启动期**
        （早于任何测试代码）钉住 `tempfile.tempdir`——覆盖"测试文件忘记导入
        bootstrap"这类漏网；
      ③ `DACH_REPO_ROOT` ⇒ 让被钉住的落点可追溯到仓库根（供兜底与守卫核对）。

    `code_dir`：包目录（`<repo>/code/deeparche`）——其**父目录**进 `PYTHONPATH`
    （使 `import deeparche` 可用）；WSL 本地副本场景由调用方传入副本路径。
    """
    scratch = Path(scratch)
    env = dict(os.environ if base_env is None else base_env)
    env["PYTHONIOENCODING"] = "utf-8"
    test_home = str(scratch / SUB_HOME)
    env[ENV_TEST_HOME] = test_home
    env["HOME"] = env["USERPROFILE"] = env["APPDATA"] = test_home
    test_tmp = str(scratch / SUB_TMP)
    env[ENV_RUN_ROOT] = test_tmp
    env["TEMP"] = env["TMP"] = env["TMPDIR"] = test_tmp
    if repo is not None:
        env[ENV_REPO_ROOT] = str(repo)
    code_dir = Path(code_dir) if code_dir is not None else repo_root() / "code" / "deeparche"
    pysite = write_sitecustomize(scratch / SUB_PYSITE)
    env["PYTHONPATH"] = os.pathsep.join(
        [str(pysite), str(Path(code_dir).parent)]).rstrip(os.pathsep)
    return env


#: sitecustomize 源码（由**本模块生成**——常量单源；子进程启动期钉扎）。
#: 为什么自包含而不 import 本模块：sitecustomize 在 site 初始化期运行，此刻导入
#: `deeparche` 会触发整包导入（重且可能有副作用）——故把常量**内联**进来。
SITECUSTOMIZE_SRC = f'''"""由 deeparche.scripts.scratch 生成——**临时根钉扎**（子进程启动期）。

铁律：测试/脚本的临时数据**只能**落 `<repo>/.tmp/scratch/`——不得进源码树、
不得进仓库根、**也不得进系统临时目录（C:\\\\…）**。

事故根因（实测复发）：裸 `tempfile.mkdtemp(...)` 的落点由 `tempfile.gettempdir()`
决定，而 CPython 在 Windows 上的候选链**末端是 `os.getcwd()`** ⇒ 一旦 `TEMP` 指向的
目录不可用，回退**必然**命中 cwd（本机实测 `c:\\\\temp`/`c:\\\\tmp`/`%SYSTEMROOT%\\\\Temp`
三者目录存在但不可写）。本文件由运行器置于 `PYTHONPATH` **首位** ⇒ 每个子进程在
**解释器启动期**（早于任何测试代码）把 `tempfile.tempdir` 直接赋值钉住 ⇒ `gettempdir()`
永不回退。
"""

import os
import tempfile

_ROOM = os.path.join(".tmp", {SCRATCH_NAME!r})
_ROOT = os.environ.get({ENV_RUN_ROOT!r}, "")

# 兜底（`{ENV_RUN_ROOT}` 失效/未注入时）：自建兜底根——仍锚定 `.tmp/scratch/`，
# **绝不**让候选链落到 `os.getcwd()` 或系统临时目录。
if not (_ROOT and os.path.isdir(_ROOT)):
    _repo = os.environ.get({ENV_REPO_ROOT!r}, "")
    if _repo and os.path.isdir(_repo):
        _ROOT = os.path.join(_repo, _ROOM, "fallback_tmp")
        try:
            os.makedirs(_ROOT, exist_ok=True)
        except OSError:
            _ROOT = ""

if _ROOT and os.path.isdir(_ROOT):
    os.environ["TEMP"] = os.environ["TMP"] = os.environ["TMPDIR"] = _ROOT
    tempfile.tempdir = _ROOT
'''


def write_sitecustomize(dirpath: str | os.PathLike[str]) -> Path:
    """写入钉扎用的 `sitecustomize.py`，返回该目录（应置于 `PYTHONPATH` 首位）。"""
    d = Path(dirpath)
    d.mkdir(parents=True, exist_ok=True)
    (d / "sitecustomize.py").write_text(SITECUSTOMIZE_SRC, encoding="utf-8")
    return d
