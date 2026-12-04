#!/usr/bin/env python3
"""测试临时数据**落点**守卫（2026-10-09 —— 用户裁定）。

铁律：测试/脚本的临时数据**只能**落 `<repo>/.tmp/scratch/`——不得进源码树
（`code/deeparche`）、不得进仓库根、**也不得进系统临时目录（C:\\…）**。

为什么必须是**可执行证明**而不是事后扫描（用户明确要求）：
事后扫描/清理只能**发现**污染，不能**防止**污染；而残留多被 `.gitignore` 覆盖
⇒ `git status` 干净 ⇒ 静默累积无人察觉（实测事故：包目录积数百个
`asm_*` / `dach_llm_inject_*` / `snap_*`，并使 dist 清单守卫误报 937 处"源码遗漏"）。
本守卫构造**最坏环境**（`TEMP` 指向不存在的目录——实测事故的触发条件：本机
`c:\\temp`/`c:\\tmp`/`%SYSTEMROOT%\\Temp` 三者目录存在但不可写，候选链末端
`os.getcwd()` 是唯一可写落点），把**真实的** env 构造函数（`build_child_env`）
与钉扎产物（sitecustomize）放进子进程跑一遍，**当场量出落点**。

检查项：
  A  每个 `tests/test_*.py` 都导入 `tests/_test_bootstrap`（导入即钉扎）——静态；
  A2 `tests/_test_bootstrap.py` 不得把 `tempfile.gettempdir()` 当兜底
     （防"静默退回 C 盘"回归）；
  B  最坏 `TEMP` 下的子进程：`gettempdir()` 与新建目录都在 `.tmp/scratch/` 下，
     且子进程 cwd / 源码树 / 仓库根**零新条目**；
  C  临时根中途消失（`DACH_TEST_TMP` 指向不存在的目录）⇒ sitecustomize 兜底
     仍落 `.tmp/scratch/`；
  D  不走 runner（仅导入 `_test_bootstrap`）的进程 ⇒ `gettempdir()` 也在
     `.tmp/scratch/` 下（覆盖"直接单跑某个测试"路径）；
  E  runner 的子进程 cwd（`SUB_CWD`）不得是源码树/仓库根；
  F  钉扎**幂等 + 全量回收**：重复调 `temp_root()` 不新建根；进程退出后自建根
     全部消失（防"每跑一次泄漏一个空目录"回归——2026-10-10 实测过该缺陷）；
  G  **落点单源**（2026-10-13 加）：runner 与 `tests/_test_bootstrap.py` 都必须经
     `deeparche.scripts.scratch`，且不得自持钉扎赋值（此前两者**各写一份**——
     本守卫自己记过"两处漂移曾导致'守卫以为跑了钉扎、实际没跑'的假绿"）；
  H  **不得自造落点**（2026-10-13 加）：`tests/**` 与 `scripts/**` 内不得自拼
     `.tmp/<自建名>`、不得自钉 `tempfile.tempdir`（例外附理由见 `_DOT_TMP_EXEMPT`）；
  I  **非测试脚本入口**（2026-10-13 加）：`scripts/scratch_run.py` 真能钉扎——
     子进程跑一个裸 `mkdtemp` 的探针脚本，断言落点在 room 内
     （覆盖此前**完全裸奔**的开发期探针：其 `mkdtemp` 回退 `os.getcwd()` ⇒ 写进
     仓库根 ⇒ 让全量闸门的污染守卫把**并发套件一起判红**，2026-10-13 实测）；
  J  **仓库根残留判据本身是白名单**（2026-10-17 加）：造一个"任何名字黑名单都
     认不出"的临时条目 ⇒ 必须被 `run_all_tests._root_residue` 报出。背景：该判据
     改造前是**名字黑名单**（只认 `dach_test_|gen_tree_|tmp*`…）⇒ 探针裸用
     `mkdtemp()` 落在仓库根的 `helpskl*` / `skillsout*` **逃检**（实测漏报）。
     判据也会退化，故判据本身入守卫。

用法：
    python scripts/check_scratch_isolation.py
退出码：0 = 全部通过；1 = 有违规。
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

CODE_DIR = Path(__file__).resolve().parent.parent          # code/deeparche
REPO = CODE_DIR.parent.parent                               # 仓库根
sys.path.insert(0, str(CODE_DIR.parent))
from deeparche.scripts import run_all_tests as runner        # noqa: E402
from deeparche.scripts import scratch as scratch_mod         # noqa: E402

#: 子进程探针：打印 gettempdir() 与一次真实 mkdtemp 的落点
PROBE = ("import tempfile;"
         "print('TMP=' + tempfile.gettempdir());"
         "print('MADE=' + tempfile.mkdtemp(prefix='iso_probe_'))")
#: 不经 runner 的探针：导入钉扎单源本体（覆盖"直接单跑测试"路径）
PROBE_BOOT = ("import tempfile, deeparche.tests._test_bootstrap as b;"
              "print('TMP=' + tempfile.gettempdir());"
              "print('ROOT=' + b.temp_root());"
              "print('MADE=' + tempfile.mkdtemp(prefix='iso_boot_'))")
#: 幂等探针：同一进程内多次取根必须**同一个**（F 项）
PROBE_IDEM = ("import tempfile, deeparche.tests._test_bootstrap as b;"
              "print('A=' + b.temp_root());"
              "print('C=' + b.temp_root());"
              "print('TMP=' + tempfile.gettempdir())")

_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_FAILED: list[str] = []


def _fail(tag: str, msg: str) -> None:
    _FAILED.append(f"{tag}: {msg}")
    print(f"  ❌ {tag}: {msg}")


def _ok(tag: str, msg: str) -> None:
    print(f"  ✅ {tag}: {msg}")


def _room() -> Path:
    """钉扎根（`<repo>/.tmp/scratch/`）——本守卫的一切落点都在它之下。"""
    return scratch_mod.scratch_root()


def _inside_room(p: str) -> bool:
    if not p:
        return False
    got = os.path.abspath(p)
    root = os.path.abspath(_room())
    return got == root or got.startswith(root + os.sep)


def _snap(*dirs: Path) -> set:
    out = set()
    for d in dirs:
        try:
            out |= {(str(d), n) for n in os.listdir(d)}
        except OSError:
            pass
    return out


def _parse(out: str) -> dict:
    got = {}
    for ln in (out or "").splitlines():
        if "=" in ln:
            k, _, v = ln.partition("=")
            got[k.strip()] = v.strip()
    return got


def _spawn(code: str, env: dict, cwd: Path) -> dict:
    r = subprocess.run([sys.executable, "-c", code], cwd=str(cwd), env=env,
                       capture_output=True, text=True, encoding="utf-8",
                       errors="replace", timeout=300,
                       creationflags=_CREATE_NO_WINDOW)
    if r.returncode != 0:
        return {"rc": str(r.returncode), "err": (r.stderr or "").strip()[-400:]}
    got = _parse(r.stdout)
    got["rc"] = "0"
    return got


def _sabotage(env: dict, scratch: Path, break_dach_tmp: bool) -> dict:
    """最坏环境：`TEMP/TMP/TMPDIR` 与 `HOME/USERPROFILE/APPDATA` 全部指向**不存在**的路径。

    这正是实测事故的触发条件——候选链失去前几档后，末端 `os.getcwd()` 是唯一可写落点。
    """
    dead = str(scratch / "nonexistent_tmp")
    env = dict(env)
    env["TEMP"] = env["TMP"] = env["TMPDIR"] = dead
    env["HOME"] = env["USERPROFILE"] = env["APPDATA"] = str(scratch / "nonexistent_home")
    if break_dach_tmp:
        env["DACH_TEST_TMP"] = str(scratch / "nonexistent_root")
    return env


def _direct_env() -> dict:
    """不经 runner 的环境（只有 PYTHONPATH，无 sitecustomize/无 DACH_TEST_TMP）。"""
    env = dict(os.environ)
    env["PYTHONPATH"] = str(CODE_DIR.parent)
    env.pop("DACH_TEST_TMP", None)
    env["DACH_REPO_ROOT"] = str(REPO)
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def _own_roots() -> set:
    return {p.name for p in _room().glob("single_run_*")}


def check_static() -> None:
    """A / A2：静态不变量（导入齐全 + 无 gettempdir 兜底）。"""
    tests = sorted((CODE_DIR / "tests").glob("test_*.py"))
    missing = [f.name for f in tests
               if "_test_bootstrap" not in f.read_text(encoding="utf-8")]
    if missing:
        _fail("A", f"{len(missing)} 个测试文件未导入 _test_bootstrap（导入即钉扎）: "
                   f"{', '.join(missing[:8])}")
    else:
        _ok("A", f"{len(tests)} 个测试文件全部导入 _test_bootstrap")

    src = (CODE_DIR / "tests" / "_test_bootstrap.py").read_text(encoding="utf-8")
    if "return tempfile.gettempdir()" in src:
        _fail("A2", "_test_bootstrap 仍把 tempfile.gettempdir() 当兜底 ⇒ "
                    "找不到仓库根时会静默退回系统临时目录（C 盘）")
    else:
        _ok("A2", "无 gettempdir() 静默兜底（钉不住即硬失败）")


def check_runner_env() -> None:
    """B / C / E：经 runner 的真实 env 构造函数，在最坏环境下量落点。"""
    scratch = _room() / "check_isolation"
    if scratch.exists():
        shutil.rmtree(scratch, ignore_errors=True)
    runner.prepare_scratch(scratch)
    child_cwd = scratch / runner.CHILD_CWD_NAME
    env = runner.build_child_env(scratch, CODE_DIR)

    # E：子进程 cwd 不得是源码树/仓库根
    resolved = child_cwd.resolve()
    if resolved in (CODE_DIR.resolve(), REPO.resolve()) or not _inside_room(str(resolved)):
        _fail("E", f"子进程 cwd 不在 .tmp/scratch/ 下: {resolved}")
    else:
        _ok("E", f"子进程 cwd 在钉扎根内: {resolved}")

    watch = (CODE_DIR, REPO, child_cwd)
    for tag, break_tmp, desc in (
            ("B", False, "最坏 TEMP（临时根仍在）"),
            ("C", True, "临时根中途消失（走 sitecustomize 兜底）")):
        before = _snap(*watch)
        got = _spawn(PROBE, _sabotage(env, scratch, break_tmp), child_cwd)
        after = _snap(*watch)
        added = sorted(n for d, n in (after - before))
        if got.get("rc") != "0":
            _fail(tag, f"{desc} 子进程失败: rc={got.get('rc')} {got.get('err', '')}")
            continue
        bad = [k for k in ("TMP", "MADE") if not _inside_room(got.get(k, ""))]
        if bad:
            _fail(tag, f"{desc} 落点越界 {bad}: "
                       + ", ".join(f"{k}={got.get(k)}" for k in bad))
        elif added:
            _fail(tag, f"{desc} 在源码树/仓库根/cwd 新建了条目: {added[:8]}")
        else:
            _ok(tag, f"{desc} → gettempdir={got['TMP']}；源码树与 cwd 零新条目")


def check_direct_run() -> None:
    """D：不走 runner（无 sitecustomize）时，仅靠导入 `_test_bootstrap` 也须钉住。"""
    scratch = _room() / "check_isolation"
    runner.prepare_scratch(scratch)
    child_cwd = scratch / runner.CHILD_CWD_NAME
    before = _snap(CODE_DIR, REPO, child_cwd)
    got = _spawn(PROBE_BOOT, _sabotage(_direct_env(), scratch, False), child_cwd)
    after = _snap(CODE_DIR, REPO, child_cwd)
    added = sorted(n for d, n in (after - before))
    if got.get("rc") != "0":
        _fail("D", f"直接单跑（仅导入钉扎单源）失败: rc={got.get('rc')} {got.get('err', '')}")
        return
    bad = [k for k in ("TMP", "ROOT", "MADE") if not _inside_room(got.get(k, ""))]
    if bad:
        _fail("D", "直接单跑落点越界: " + ", ".join(f"{k}={got.get(k)}" for k in bad))
    elif added:
        _fail("D", f"直接单跑在源码树/仓库根/cwd 新建了条目: {added[:8]}")
    else:
        _ok("D", f"直接单跑 → gettempdir={got['TMP']}；源码树与 cwd 零新条目")


def check_idempotent_and_reclaim() -> None:
    """F：钉扎幂等 + 进程退出后自建根全部消失（防"每次泄漏一个空目录"回归）。"""
    scratch = _room() / "check_isolation"
    runner.prepare_scratch(scratch)
    child_cwd = scratch / runner.CHILD_CWD_NAME
    before = _own_roots()
    got = _spawn(PROBE_IDEM, _sabotage(_direct_env(), scratch, False), child_cwd)
    after = _own_roots()
    leaked = sorted(after - before)
    if got.get("rc") != "0":
        _fail("F", f"幂等探针失败: rc={got.get('rc')} {got.get('err', '')}")
        return
    if leaked:
        _fail("F", f"临时根未回收（泄漏 {len(leaked)} 个）: {leaked[:6]}")
        return
    if got.get("A") != got.get("C") or got.get("TMP") != got.get("A"):
        _fail("F", "钉扎不幂等（重复调用新建了根）: "
                   f"A={got.get('A')} C={got.get('C')} TMP={got.get('TMP')}")
        return
    _ok("F", f"钉扎幂等（重复调用同根）+ 退出后零泄漏: {got['A']}")


#: 允许自持"落点常量/钉扎赋值"的例外（各附理由）：
#: - `check_cache_epoch.py`：其 work_dir 是**仪器口径**的一部分（`system_norm` 只归一
#:   `Date:` 行 ⇒ 系统提示词 `Workspace:` 行**进哈希**；CHANGELOG 记录的
#:   `system_norm_sha256` 就是在这个路径下算的——改落点会**假报**"系统提示词变化"
#:   并使历史基线失去可比性。2026-10-13 实测：改到 `.tmp/scratch/` 后哈希从
#:   `d3878ace…` 变成 `04cb4a58…`）。
#: - `scratch.py`：**管理器自身**——它就是落点与钉扎的**唯一实现处**（判据要求别人
#:   经它，它自己当然写着这两个模式）。
_DOT_TMP_EXEMPT = {"check_cache_epoch.py", "scratch.py"}

#: 落点写法判据（**文本级**——落点就是字符串拼接，AST 反而绕）
_DOT_TMP_PATTERNS = (
    r'"\.tmp"\s*/',                    # ROOT / ".tmp" / "x"
    r'/\s*"\.tmp"',                    # "x" / ".tmp"
    r'os\.path\.join\([^)]*"\.tmp"',   # os.path.join(repo, ".tmp", ...)
)
_PIN_ASSIGN = r'tempfile\.tempdir\s*='


def check_single_source() -> None:
    """G：落点四件事（根解析 / 钉扎 / 硬校验 / 回收）**单源**在 `deeparche.scripts.scratch`。

    此前 `run_all_tests.py` 与 `tests/_test_bootstrap.py` **各写一份**——守卫注释自己
    记过"两处漂移曾导致'守卫以为跑了钉扎、实际没跑'的假绿"。现要求两者都**引用**管理器，
    且不得再自持钉扎赋值（`tempfile.tempdir = ...`）。
    """
    import re
    consumers = {
        "scripts/run_all_tests.py": CODE_DIR / "scripts" / "run_all_tests.py",
        "tests/_test_bootstrap.py": CODE_DIR / "tests" / "_test_bootstrap.py",
    }
    bad = []
    for name, path in consumers.items():
        src = path.read_text(encoding="utf-8")
        if "deeparche.scripts" not in src or "scratch" not in src:
            bad.append(f"{name} 未引用统一管理器 deeparche.scripts.scratch")
        if re.search(_PIN_ASSIGN, src):
            bad.append(f"{name} 仍自持钉扎（`tempfile.tempdir = ...`）")
    if bad:
        _fail("G", "；".join(bad))
    else:
        _ok("G", "落点单源：runner 与 _test_bootstrap 均经 deeparche.scripts.scratch")


def check_no_adhoc_landing() -> None:
    """H：`tests/**` 与 `scripts/**` 内不得自造 `.tmp/<自建名>` 落点、不得自钉。

    为什么：铁律是"临时数据只落 `<repo>/.tmp/scratch/`"，而"自造 `.tmp/<名字>`"
    （如 `.tmp/cli_interactive_check`）与"自钉 `tempfile.tempdir`"都是**绕过管理器**的
    第二/第三份实现（2026-10-13 实测：三处自造落点 + 一处自钉）。唯一例外见
    `_DOT_TMP_EXEMPT`（仪器口径，附理由）。
    """
    import re
    hits: list[str] = []
    for sub in ("tests", "scripts"):
        for py in sorted((CODE_DIR / sub).rglob("*.py")):
            if py.name in _DOT_TMP_EXEMPT or py.name == Path(__file__).name:
                continue
            try:
                src = py.read_text(encoding="utf-8")
            except OSError:
                continue
            for no, line in enumerate(src.splitlines(), 1):
                if any(re.search(p, line) for p in _DOT_TMP_PATTERNS):
                    hits.append(f"{sub}/{py.name}:{no} 自造 .tmp 落点")
                if re.search(_PIN_ASSIGN, line):
                    hits.append(f"{sub}/{py.name}:{no} 自钉 tempfile.tempdir")
    if hits:
        _fail("H", "落点须经管理器（" + "；".join(hits[:6])
                   + (f"…共 {len(hits)} 处" if len(hits) > 6 else "") + "）")
    else:
        _ok("H", "tests/ 与 scripts/ 内无自造 .tmp 落点、无自钉（落点只经管理器）")


def check_scratch_run() -> None:
    """I：非测试脚本的入口 `scripts/scratch_run.py` 真能钉扎（子进程实测）。

    为什么单列：`run_all_tests.py` 只保护**测试套件与检查脚本**；开发期临时探针
    （`.tmp/scratch/probe_*.py`）此前完全裸奔 ⇒ 裸 `mkdtemp` 回退到 `os.getcwd()`
    ⇒ 写进**仓库根**，并让全量闸门的污染守卫把**并发套件一起判红**（2026-10-13 实测）。
    """
    wrapper = CODE_DIR / "scripts" / "scratch_run.py"
    if not wrapper.is_file():
        _fail("I", "缺少非测试脚本入口 scripts/scratch_run.py")
        return
    # 探针写进守卫**自己的工作区**（`check_isolation/`，与 B/C/D/E 同处）——
    # 不落 room 顶层（避免守卫每跑一次就留一个文件）；用完即删。
    probe = _room() / "check_isolation" / "scratch_run_probe.py"
    probe.parent.mkdir(parents=True, exist_ok=True)
    probe.write_text(
        "import tempfile\nprint('P=' + tempfile.mkdtemp(prefix='p_'))\n",
        encoding="utf-8")
    try:
        r = subprocess.run(
            [sys.executable, str(wrapper), str(probe)],
            cwd=str(_room()), env=dict(os.environ),
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=300, creationflags=_CREATE_NO_WINDOW)
    finally:
        try:
            probe.unlink()
        except OSError:
            pass
    got = _parse(r.stdout or "")
    if r.returncode != 0 or not _inside_room(got.get("P", "")):
        _fail("I", f"经 scratch_run 跑脚本仍落 room 之外（rc={r.returncode}, "
                   f"P={got.get('P')!r}, err={(r.stderr or '')[-200:]})")
        return
    _ok("I", f"非测试脚本入口真钉扎（裸 mkdtemp 落 room 内: {got['P']}）")


def check_root_residue_whitelist() -> None:
    """J 项：仓库根残留判据是**白名单**（非名字黑名单）——用真实条目自证。

    **为什么判据本身也要入守卫**（2026-10-17）：名字黑名单的根本缺陷是**只能报
    "想起来过的形态"**。改造前 `_root_residue` 只认 `dach_test_|gen_tree_|eval_|
    stress_|bench_|tmp*` ⇒ 探针脚本裸用 `tempfile.mkdtemp()`（本机回退链末端是
    `os.getcwd()`）落在仓库根的 `helpskl2_ro_4wt63` / `skillsout__copxvlf`
    **全部逃检**，直到人工发现才清理。

    本项三重自证，缺一不可：
      ① 前置：仓库根**本已干净**——否则判定无意义（并顺带证明"现行合法条目
         零误报"：白名单覆盖了当前全部真实条目）；
      ② 正向：造一个**任何黑名单都认不出**的条目 ⇒ 必须被报出（判据没退化）；
      ③ 收尾：探针自己清理后必须回到干净（防探针**自伤**成新残留）。
    """
    root = REPO
    base = runner._root_residue(root)
    if base:
        _fail("J", f"仓库根本已不干净，无法判定白名单判据：{base}")
        return
    probe = root / "residue_probe_zz"
    try:
        probe.mkdir()
        got = runner._root_residue(root)
        if got != [probe.name]:
            _fail("J", f"白名单判据未报出新条目 {probe.name}（实际 {got}）"
                       "—— 判据可能退化成了名字黑名单")
            return
    finally:
        try:
            probe.rmdir()
        except OSError:
            pass
    after = runner._root_residue(root)
    if after:
        _fail("J", f"探针清理后仍报残留（探针自伤）：{after}")
        return
    _ok("J", f"仓库根残留判据 = 白名单（任意新条目「{probe.name}」被报 · "
             f"白名单 {len(runner._root_allowed(root))} 条 · 合法条目零误报）")


def main() -> int:
    print(f"临时数据落点守卫——钉扎根 = {_room()}")
    check_static()
    check_runner_env()
    check_direct_run()
    check_idempotent_and_reclaim()
    check_single_source()
    check_no_adhoc_landing()
    check_scratch_run()
    check_root_residue_whitelist()
    print()
    if _FAILED:
        print(f"❌ 临时数据落点违规 {len(_FAILED)} 项：")
        for line in _FAILED:
            print(f"  {line}")
        print("   修法：测试/脚本的临时产物走 "
              "`deeparche.tests._test_bootstrap.scratch_path` / "
              "`deeparche.scripts.scratch.scratch_dir`（均落 .tmp/scratch/）；"
              "开发期临时脚本用 `scripts/scratch_run.py <script>` 跑。")
        return 1
    print("✅ 测试临时数据落点合规（只在 <repo>/.tmp/scratch/ 下；落点单源在 "
          "deeparche.scripts.scratch）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
