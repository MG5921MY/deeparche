"""测试公共引导单源（2026-08-26 审计任务E——48 个测试文件的重复样板收敛）。

设计（审计共识·选项 i——保留脚本风格，不引入 pytest 依赖）：
- 各测试文件保留各自的 sys.path.insert 引导（物理约束：导入本模块前
  必须先有 deeparche 可达——此处不做路径魔法）；
- 公共逻辑单源化至本模块：
    * 控制台 UTF-8 切换（Windows GBK 控制台 emoji/中文崩溃的历史修复）
    * 版本一致性断言助手（`__init__` 版本单一来源——hatchling 动态版本）
    * 用户级配置隔离（2026-09-11 B2——测试不得依赖开发机 ~/.deeparche）
    * **临时根钉扎**（2026-10-09 用户裁定；2026-10-13 收口到管理器）：
      导入本模块即把 `tempfile` 落点钉到 `<repo>/.tmp/scratch/`——测试临时数据
      **只能**放那里（不得进源码树、不得进仓库根、**也不得进系统临时目录 C:\\…**）；
      钉不住则**硬失败**。

**实现已收口到 `deeparche.scripts.scratch`**（2026-10-13——用户要求"统一文件管理器 +
统一启动调用它"）：根解析 / 钉扎 / 硬校验 / 回收 / 运行室 / 子进程 env / sitecustomize
**全部单源**在那一处（此前 `run_all_tests.py` 与本模块**各写一份**——漂移风险，
守卫自己记过"两处漂移曾导致假绿"）。本模块只保留测试面门面：
`setup_stdout()` / `scratch_path()` / `temp_root()`（对外签名与行为**逐字不变**）。

用法（各测试文件头部，path 引导之后一行）：
    from deeparche.tests._test_bootstrap import setup_stdout  # 导入即钉扎临时根

为什么不靠"事后清理"（用户明确要求）：事后扫描/删除只能**发现**污染，不能**防止**
污染，且残留多被 `.gitignore` 覆盖 ⇒ `git status` 干净 ⇒ 静默累积无人察觉。
**根治必须在写入之前**：把落点用目录位置钉死（见 `deeparche.scripts.scratch`）。
"""

from __future__ import annotations

import contextlib
import os
import shutil
import stat
import sys
import time

from deeparche.scripts import scratch as _scratch


def setup_stdout() -> None:
    """控制台输出切 UTF-8（幂等——GBK 控制台下保证 ✅/中文可打印）。"""
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


class _AssertRaises:
    """`with assert_raises(...)` 的脚本风格实现（本仓不依赖 pytest）。"""

    def __init__(self, exc_type: type) -> None:
        self.exc_type = exc_type
        self.value: BaseException | None = None

    def __enter__(self) -> "_AssertRaises":
        return self

    def __exit__(self, et, ev, tb) -> bool:
        if et is None:
            raise AssertionError(f"期望 {self.exc_type.__name__}，但未抛出")
        if issubclass(et, self.exc_type):
            self.value = ev
            return True
        return False


def assert_raises(exc_type: type) -> "_AssertRaises":
    """替代 `pytest.raises` 的上下文管理器（2026-10-09）。

    本仓测试为**脚本风格**（见模块头设计说明：不引入 pytest 依赖），
    但曾有两处直接用 `import pytest` + `pytest.raises` ⇒ 在未装 pytest 的环境
    恒红（且与自身约定冲突）。此处提供单源替代，调用点写法保持一致：

        with assert_raises(ValueError):
            fn()
    """
    return _AssertRaises(exc_type)


def assert_version_single_source(version_str: str) -> None:
    """断言版本字符串符合包内单一来源的格式契约（x.y.z 至少三段数字）。"""
    parts = [p for p in str(version_str).split(".") if p.isdigit()]
    assert len(parts) >= 3, f"版本应为 x.y.z 形式: {version_str!r}"


def isolate_user_config() -> str:
    """隔离测试进程的用户级配置目录（2026-09-11 B2——系统性加固）。

    做法：把 HOME/USERPROFILE/APPDATA 指向临时目录（三层配置语义不变——
    只是"用户级目录"变为空目录）。幂等：runner（B1）已设 `DACH_TEST_HOME`
    时复用其目录；独立单跑时自建（建在钉扎根下）——回收由钉扎根的属主负责
    （自建根 ⇒ 退出即删；runner 注入的共享根 ⇒ 由 runner 按"保留最近 N 次"处置）。
    """
    existing = os.environ.get("DACH_TEST_HOME", "")
    if existing and os.path.isdir(existing):
        return existing
    path = _scratch.new_dir("home_")
    os.environ["DACH_TEST_HOME"] = path
    os.environ["HOME"] = path
    os.environ["USERPROFILE"] = path
    os.environ["APPDATA"] = path
    return path


def temp_root() -> str:
    """当前进程的临时根（钉住的；未钉住时先钉住）。"""
    return _scratch.ensure_root()


def _remove_tree_best_effort(path: str) -> None:
    """有界重试删除测试目录；失败 ⇒ **可见告警**（清理不是被测语义，不抛）。

    为什么需要（2026-10-20 实测）：Windows 上子进程 / PowerShell 可能短暂持有
    fake home 里的文件（`AppData/Local/Microsoft/PowerShell/StartupProfileData-NonInteractive`
    → `WinError 32`）。`tempfile.TemporaryDirectory.cleanup()` 会因此抛
    `PermissionError`，把**测试逻辑已通过**的用例判成失败。此处改为：
    占用类错误有界重试 + 只读项 chmod 后重试；仍失败则**打印告警**（目录留在
    运行室内，由 `scripts.run_all_tests._prune_old_runs` 按"保留最近 N 次"回收）。
    """
    for attempt in range(6):
        try:
            shutil.rmtree(path)
            return
        except FileNotFoundError:
            return
        except OSError:
            for root, dirs, files in os.walk(path):
                for name in dirs + files:
                    try:
                        os.chmod(os.path.join(root, name), stat.S_IWRITE)
                    except OSError:
                        pass
            time.sleep(0.05 * (attempt + 1))
    print(f"[测试] ⚠ 隔离目录未能清理（可能仍被占用；留在运行室待回收）: {path}",
          file=sys.stderr)


@contextlib.contextmanager
def scoped_user_config(prefix: str = "dach_home_"):
    """Per-test 用户级隔离（HOME/USERPROFILE/APPDATA → 临时目录）。

    2026-10-20 收口：此前 7 个测试文件各持一份 `TemporaryDirectory` 副本；
    同一缺陷在 `test_feishu_inbound` 复现（Windows 文件占用 ⇒ 清理抛错）。
    现为**单源**：建目录走钉扎根（`_scratch.new_dir`），退出时恢复环境变量，
    清理走 `_remove_tree_best_effort`（有界重试 + 可见告警）。
    `prefix` 由调用方给（临时目录名可看出是哪个套件——纯诊断，不影响语义）。
    """
    saved = {k: os.environ.get(k) for k in ("HOME", "USERPROFILE", "APPDATA")}
    home = _scratch.new_dir(prefix)
    for key in saved:
        os.environ[key] = home
    try:
        yield home
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        _remove_tree_best_effort(home)


def scratch_path(prefix: str) -> str:
    """在**单源临时根**下建唯一目录（测试内部临时产物统一走这里）。

    为什么需要它：`tempfile.mkdtemp(prefix=...)` 的落点由 `gettempdir()` 决定，
    而它在 Windows 上会回退到 `os.getcwd()`——实测 `test_revert.make_repo` 的
    裸 `mkdtemp(prefix="snap_")` 因此把 32 个 `snap_*` 落进了**包目录**，
    并连带让 dist 清单守卫报 937 处"源码遗漏"。
    """
    return _scratch.new_dir(prefix)


def isolate_temp_dir() -> str:
    """钉住测试临时根（= `deeparche.scripts.scratch.ensure_root()`）。

    历史（2026-10-06 根治 / 2026-10-09 收口）与实现细节见
    `deeparche.scripts.scratch` 模块 docstring（那四件事：根解析 / 钉扎 /
    硬校验 / 回收）。本函数只是测试面的名字——**导入即调用**（见文件末）。
    """
    return _scratch.ensure_root()


def install_completer_test_registry() -> None:
    """测试面注入：给未显式传 `registry_getter` 的补全器提供真实命令注册表。

    E4（2026-12-09）删除了 `input_stack` 的 `registry=None` 旁路
    （ToolRegistry/register_commands）——补全器只消费调用方注入的运行时目录。
    脚本测试未装配会话，因此在**测试进程**内注入同一 `register_commands`
    注册表；生产代码无此回退。
    """
    from deeparche.core.tools import ToolRegistry
    from deeparche.product.api.commands import register_commands
    from deeparche.product.cli.input_stack import DeepArcheCompleter

    if getattr(DeepArcheCompleter, "_test_registry_installed", False):
        return
    orig = DeepArcheCompleter._registry

    def _registry(self):
        reg = orig(self)
        if reg is not None:
            return reg
        reg = getattr(self, "_test_registry", None)
        if reg is None:
            reg = ToolRegistry()
            register_commands(reg)
            self._test_registry = reg
        return reg

    DeepArcheCompleter._registry = _registry
    DeepArcheCompleter._test_registry_installed = True


# 导入即生效（兼容既有文件的零参数习惯——迁移期允许直接 import 不调用）
setup_stdout()
isolate_temp_dir()      # 必须先于 isolate_user_config
isolate_user_config()
