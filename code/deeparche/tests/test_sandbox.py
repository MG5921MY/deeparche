#!/usr/bin/env python3
"""
沙箱测试套件（2026-08-14 生产就绪——capability_guard 配置陷阱）。

覆盖：
- capability_guard 默认上限 write → 启动告警 + execute 级工具（shell）拒绝
- max_capability_level="execute" → 无告警 + shell 真实执行成功
- 能力排序表 capability_allows（read < write < network < execute）
- subprocess 沙箱基本执行回归 + create_sandbox 未知模式报错

运行：python tests/test_sandbox.py
"""

import os
import sys
import time
import warnings

code_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, code_dir)
from deeparche.tests._test_bootstrap import (  # 导入即钉扎临时根（.tmp/scratch/）
    setup_stdout, scratch_path,
)

from deeparche.core.sandbox import (
    SandboxRequest,
    capability_allows,
    create_sandbox,
)


def test_capability_guard_default_warns_and_denies_execute():
    """默认上限 write → 告警 + shell（execute 级）被拒。

    背景（2026-08-14 生产就绪）：此前默认 write 静默拒绝全部 shell/execute
    级工具且零提示——"配置 capability_guard 后 shell 全拒"的迷惑行为。
    修复：工厂告警说明原因与解法（配置即用原则）+ max_capability_level
    参数接线（toml [sandbox] 可达）。
    """
    with warnings.catch_warnings(record=True) as w:
        warnings.simplefilter("always")
        sb = create_sandbox(mode="capability_guard")
    msgs = [str(x.message) for x in w]
    assert any("capability_guard" in m and "execute" in m for m in msgs), \
        f"默认 write 应告警: {msgs}"
    result = sb.run_command("echo hi", request=SandboxRequest(
        tool_name="shell_execute", call_id="c1",
        capability_level="execute", requested_capabilities=["executes_code"]))
    assert result.status == "denied", "execute 级应被 write 上限拒绝"
    print("✅ capability_guard 默认告警 + execute 级拒绝")


def test_capability_guard_execute_allows_shell():
    """max_capability_level="execute" → 无告警 + shell 真实执行。"""
    with warnings.catch_warnings(record=True) as w:
        warnings.simplefilter("always")
        sb = create_sandbox(mode="capability_guard",
                            max_capability_level="execute")
    assert not any("capability_guard" in str(x.message) for x in w), \
        "execute 上限不应告警"
    result = sb.run_command("echo hi", request=SandboxRequest(
        tool_name="shell_execute", call_id="c2",
        capability_level="execute", requested_capabilities=["executes_code"]))
    assert result.status == "ok" and "hi" in str(result.value), \
        f"execute 上限应放行 shell: {result}"
    print("✅ capability_guard execute 上限（shell 放行 + 无告警）")


def test_capability_guard_proc_registry_passthrough():
    """runner 家族签名一致：capability_guard 接受 proc_registry（shell 工具
    无条件传参的契约）。

    2026-09-14 修复回归：此前 CapabilitySandboxRunner.run_command 缺该形参
    → capability_guard 模式下 shell 工具 TypeError（TOOL_CRASH）100% 失败；
    既有测试只直调 runner 不传参故未暴露。
    """
    import inspect
    from deeparche.core.sandbox import (
        CapabilitySandboxRunner,
        SandboxRunner,
        SubprocessSandbox,
    )
    for cls in (SandboxRunner, CapabilitySandboxRunner, SubprocessSandbox):
        assert "proc_registry" in inspect.signature(cls.run_command).parameters, \
            f"{cls.__name__}.run_command 缺 proc_registry（shell 工具传参必崩）"
    sb = create_sandbox(mode="capability_guard", max_capability_level="execute")
    registry: set = set()
    result = sb.run_command(
        "echo proc-registry-ok",
        request=SandboxRequest(
            tool_name="shell_execute", call_id="c3", arguments={},
            capability_level="execute", requested_capabilities=["executes_code"]),
        proc_registry=registry)
    assert result.status == "ok" and "proc-registry-ok" in str(result.value), \
        f"capability_guard 应放行并透传 proc_registry: {result}"
    print("✅ capability_guard proc_registry 透传（shell 工具签名一致）")


def test_capability_order_table():
    """能力排序表：read < write < network < execute（边界含相等）。"""
    assert capability_allows("write", "read")
    assert capability_allows("write", "write")
    assert not capability_allows("write", "network")
    assert not capability_allows("write", "execute")
    assert capability_allows("execute", "execute")
    assert capability_allows("execute", "read")
    print("✅ 能力排序表（read<write<network<execute）")


def test_subprocess_sandbox_and_unknown_mode():
    """subprocess 沙箱基本执行回归 + 未知模式报错。"""
    sb = create_sandbox(mode="subprocess")
    result = sb.run_command("echo hello")
    assert result.status == "ok" and "hello" in str(result.value)
    try:
        create_sandbox(mode="bogus")
        assert False, "未知模式应报错"
    except ValueError:
        pass
    print("✅ subprocess 沙箱回归 + 未知模式报错")


def test_gbk_decode_is_single_pass_in_sandbox():
    """沙箱路径只执行一次：编码由 core.process 对字节解码，不重跑命令。

    2026-10-21（shell 挂起根治）：旧的“U+FFFD → encoding='gbk' 重跑”
    会重复执行 `npm install`/`git commit` 等副作用命令，已删除。
    """
    from deeparche.core.tools import ToolRegistry
    from deeparche.builtin.shell_tool import register_shell_tool

    class FakeSandbox:
        """模拟 runner：返回已解码文本；shell 不得二次调用。"""
        name = "subprocess"

        def __init__(self):
            self.calls = []

        def run_command(self, command, *, cwd=None, timeout=None,
                        request=None, encoding="utf-8", proc_registry=None):
            self.calls.append(encoding)
            return type("R", (), {"status": "ok", "value": "中文输出",
                                  "error": "", "metadata": {}})()

    registry = ToolRegistry()
    fake = FakeSandbox()
    register_shell_tool(registry, work_dir=".", sandbox=fake)
    out = registry.get("shell_execute").fn("somecmd")
    assert fake.calls == ["utf-8"], \
        f"编码回退不得重跑命令: {fake.calls}"
    assert "中文输出" in out, f"应返回 runner 结果: {out!r}"
    assert "命令未重跑" not in out, f"无 fallback 不应加提示: {out!r}"
    print("✅ 沙箱编码单次解码（不得 gbk 重跑）")


def test_gbk_fallback_skipped_on_error_and_docker():
    """编码回退不作用于：非 ok 状态（失败命令不重执行）+ docker runner。"""
    from deeparche.core.tools import ToolRegistry
    from deeparche.builtin.shell_tool import register_shell_tool

    class ErrSandbox:
        name = "subprocess"

        def __init__(self):
            self.calls = 0

        def run_command(self, command, *, cwd=None, timeout=None,
                        request=None, encoding="utf-8", proc_registry=None):
            self.calls += 1
            return type("R", (), {"status": "error", "value": "err�",
                                  "error": "exit code 1",
                                  "metadata": {"exit_code": 1}})()

    class DockerSandbox:
        name = "docker"

        def __init__(self):
            self.calls = 0

        def run_command(self, command, *, cwd=None, timeout=None,
                        request=None, encoding="utf-8", proc_registry=None):
            self.calls += 1
            return type("R", (), {"status": "ok", "value": "容器�输出",
                                  "error": "", "metadata": {}})()

    # ① 失败命令（乱码 + error 状态）→ 不重跑（避免放大副作用）
    registry = ToolRegistry()
    err_sb = ErrSandbox()
    register_shell_tool(registry, work_dir=".", sandbox=err_sb)
    out = registry.get("shell_execute").fn("failcmd")
    assert err_sb.calls == 1, "失败命令不应重跑"
    assert "exit code 1" in out

    # ② docker runner（容器 Linux 无 GBK）→ 不重跑
    registry2 = ToolRegistry()
    dk_sb = DockerSandbox()
    register_shell_tool(registry2, work_dir=".", sandbox=dk_sb)
    registry2.get("shell_execute").fn("somecmd")
    assert dk_sb.calls == 1, "docker runner 不应触发 GBK 重跑"
    print("✅ GBK 回退边界（失败命令/docker 不重跑）")


def test_docker_check_permission_denied_diagnosis():
    """docker info 权限不足 → 诊断说明权限而非"daemon 未运行"（2026-08-14 WSL 实测）。

    背景：WSL 内非 root 用户（不在 docker 组）跑 docker info → permission
    denied——此前 returncode != 0 一律报"Docker daemon 未运行"（诊断误导——
    daemon 明明在跑）。修复：stderr 含 permission denied → 给出权限指引。
    """
    import shutil as sh
    import subprocess as sp
    from deeparche.core.sandbox import DockerSandbox

    class FakeCompleted:
        returncode = 1
        stderr = ("permission denied while trying to connect to the "
                  "Docker daemon socket at unix:///var/run/docker.sock")
        stdout = ""

    real_which, real_run = sh.which, sp.run
    sh.which = lambda name: "/usr/bin/docker" if name == "docker" else real_which(name)
    sp.run = lambda *a, **kw: FakeCompleted()
    try:
        avail, reason = DockerSandbox.docker_check()
    finally:
        sh.which, sp.run = real_which, real_run
    assert avail is False
    assert "权限不足" in reason and "docker 组" in reason, \
        f"应给出权限指引: {reason}"
    assert "未运行" not in reason, f"不应误报 daemon 未运行: {reason}"
    print("✅ docker_check 权限不足诊断（权限指引——不误报 daemon 未运行）")


def test_docker_check_stdin_devnull():
    """docker_check 探测 stdin=DEVNULL（2026-08-17 管道输入被抢回归锁定）。

    背景（实测根因）：Windows 无 docker CLI 时探测
    `wsl -e docker --version`——wsl 子进程 stdin 默认**继承父进程**——
    WSL 初始化会**读走父进程 stdin**（管道输入被吞——CLI 管道对话
    "时跑时不跑"；实测 wsl 启动后父 stdin 读到 EOF）。修复：探测类
    子进程统一 stdin=DEVNULL（探测不需要父输入——wsl 无法读走）。
    """
    import shutil as sh
    import subprocess as sp
    from deeparche.core.sandbox import DockerSandbox

    class FakeCompleted:
        returncode = 1  # wsl 探测失败 → 继续"未安装 Docker"路径
        stderr = ""
        stdout = ""

    captured = {}

    def fake_run(*a, **kw):
        captured["cmd"] = a[0]
        captured["stdin"] = kw.get("stdin", "未设置(继承!)")
        return FakeCompleted()

    real_which, real_run = sh.which, sp.run
    if sys.platform == "win32":
        # Windows：无 docker CLI → wsl 探测分支（修复核心）
        sh.which = lambda name: None if name == "docker" else "/usr/bin/wsl"
    else:
        # 非 win32：wsl 分支不执行（sys.platform 守卫）——docker=None 直接返回
        sh.which = lambda name: None if name == "docker" else None
    sp.run = fake_run
    try:
        avail, reason = DockerSandbox.docker_check()
    finally:
        sh.which, sp.run = real_which, real_run
    if sys.platform == "win32":
        # wsl 探测必须带 stdin=DEVNULL（防读走父进程 stdin）
        assert captured["cmd"] == ["wsl", "-e", "docker", "--version"], captured
        assert captured["stdin"] is sp.DEVNULL, \
            f"wsl 探测必须 stdin=DEVNULL: {captured['stdin']}"
    else:
        assert not captured, "非 win32 不应有 wsl 探测调用"
    print("✅ docker_check 探测 stdin=DEVNULL（wsl 不读父 stdin——管道输入安全）")


def test_docker_cleanup_returncode_visibility():
    """C2b 2026-09-18：清理命令**非零退出**判定——白名单静默 / 其余告警。

    白名单（目标状态已达成）：kill 对已死/已删容器（is not running /
    no such container）；rm -f 对不存在容器（no such container）。
    其余非零（权限/daemon 故障）→ warnings 可见（含 rc + stderr 摘要）。
    monkeypatch subprocess.run——不依赖 Docker 环境（跨平台可跑）。
    """
    import warnings
    import deeparche.core.sandbox as sbmod

    class _R:
        def __init__(self, rc: int, err: str = "") -> None:
            self.returncode = rc
            self.stderr = err
            self.stdout = ""

    real_run = sbmod.subprocess.run
    calls: list = []
    try:
        # ① 白名单：kill 报 is not running / rm 报 No such container——静默
        def fake_expected(args, **kw):
            calls.append(args)
            if args[1] == "kill":
                return _R(1, "Error response from daemon: Cannot kill "
                             "container: abc: Container abc is not running")
            return _R(1, "Error: No such container: abc")

        sbmod.subprocess.run = fake_expected
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            sbmod._docker_container_cleanup("abcdef123456", "测试")
        hits = [w for w in caught if "沙箱" in str(w.message)]
        assert not hits, f"白名单预期非零不应告警: {[str(w.message) for w in hits]}"
        assert [c[1] for c in calls] == ["kill", "rm"], \
            f"kill 非零不阻断 rm（两条都应执行）: {calls}"

        # ② 非白名单非零（permission denied）——可见
        def fake_denied(args, **kw):
            return _R(1, "permission denied while trying to connect to the "
                         "Docker daemon socket")

        sbmod.subprocess.run = fake_denied
        with warnings.catch_warnings(record=True) as caught2:
            warnings.simplefilter("always")
            sbmod._docker_container_cleanup("abcdef123456", "测试")
        hits2 = [str(w.message) for w in caught2 if "沙箱" in str(w.message)]
        assert hits2, "非白名单非零退出应告警"
        assert "rc=1" in hits2[0], f"告警应含 rc: {hits2[0]}"
    finally:
        sbmod.subprocess.run = real_run
    print("✅ Docker 清理 returncode 可见性（白名单静默 / 其余告警含 rc）")


def test_kill_process_tree_returncode_visibility():
    """C2b：taskkill 非零退出 + 进程仍存活 → 告警 + 回退 proc.kill。

    monkeypatch sys.platform=win32 + subprocess.run 返回 rc=1——不真实杀进程。
    """
    import warnings
    import deeparche.core.sandbox as sbmod

    class _R:
        returncode = 1
        stderr = 'ERROR: The process "424242" not found.'
        stdout = ""

    state = {"killed": False}

    class _FakeProc:
        pid = -424242

        def poll(self):
            return None  # 仍存活（未退出——需兜底）

        def kill(self):
            state["killed"] = True

    real_run = sbmod.subprocess.run
    real_platform = sbmod.sys.platform
    try:
        sbmod.subprocess.run = lambda *a, **k: _R()
        sbmod.sys.platform = "win32"
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            sbmod._kill_process_tree(_FakeProc())
        hits = [str(w.message) for w in caught if "taskkill" in str(w.message)]
        assert hits, f"非零且存活应告警: {[str(w.message) for w in caught]}"
        assert state["killed"], "应回退 proc.kill"
    finally:
        sbmod.subprocess.run = real_run
        sbmod.sys.platform = real_platform
    print("✅ _kill_process_tree returncode 可见性（非零+存活 → 告警+回退）")


def test_docker_sandbox_cancel_real():
    """Docker 沙箱取消（2026-08-18——WSL 真实 docker 实测）：取消回调
    杀 CLI + kill 容器——3s 内收敛 + 无残留容器。

    跳过条件：无 docker 环境（Windows 无 docker——WSL 有——测试在
    WSL 下真实执行；docker_check 不可用即跳过——不误报）。
    """
    from deeparche.builtin.shell_tool import register_shell_tool
    from deeparche.core.errors import TOOL_CANCELLED
    from deeparche.core.sandbox import DockerSandbox
    from deeparche.core.tools import ToolRegistry

    avail, _reason = DockerSandbox.docker_check()
    if not avail:
        print("（跳过——无可用 Docker 环境）")
        return
    import tempfile
    work = tempfile.mkdtemp(prefix="dockertest_")
    sb = DockerSandbox(work_dir=work, timeout=30)

    # 基本执行（容器内 sh 语义）
    r = sb.run_command("echo docker-ok")
    assert r.status == "ok" and "docker-ok" in (r.value or ""), r

    # 取消链路：长命令（sleep 60）→ cancel_check 立即触发 → 杀 CLI +
    # kill 容器 → 快速收敛（<15s——此前 NameError/cid 竞态拖满 60s）
    registry = ToolRegistry()
    register_shell_tool(registry, work_dir=work, sandbox=sb)
    t0 = time.time()
    results = registry.execute_parallel(
        [{"id": "c1", "name": "shell_execute",
          "arguments": {"command": "sleep 60; echo no", "timeout": 60}}], 1,
        cancel_check=lambda: True)
    dt = time.time() - t0
    r2 = results[0]
    assert r2[3], "取消应报错误状态"
    assert isinstance(r2[2], dict) and r2[2]["error_code"] == TOOL_CANCELLED, r2[2]
    assert dt < 15, f"取消应快速收敛（实测 3s 级）: {dt:.1f}s"

    # 无残留容器（取消回调 docker kill/rm 生效）
    import subprocess
    from deeparche.core.environment import NO_WINDOW_FLAGS
    out = subprocess.run(["docker", "ps", "-a", "-q"],
                         capture_output=True, text=True,
                         creationflags=NO_WINDOW_FLAGS).stdout.strip()
    assert not out, f"不应残留容器: {out!r}"
    print(f"✅ Docker 沙箱取消（WSL 实测：{dt:.1f}s 收敛 + 无残留容器）")


def test_docker_probe_injection_skips_subprocess():
    """docker 可用性**注入** ⇒ 跳过 `docker info` 子进程探测（2026-10-13 P2）。

    启动优化实测：`mode="auto"` 每次启动都跑 `docker info`（Docker Desktop 未运行时
    卡满 timeout）——该探测占启动总耗时 **5.1s**。修法（**依赖倒置**——core 零约定、
    不读产品目录）：`create_sandbox(docker_available=…)` / `DockerSandbox(docker_available=…)`
    非 `None` 时**直接采用调用方结论、不探测**；`None`（默认）= 自行探测（平台语义
    逐字不变）。产品层据此接跨进程缓存（`product/orch/sandbox_policy.py`）。
    """
    from deeparche.core import sandbox as sb

    calls: list[int] = []

    def _counting_check():
        calls.append(1)
        return (False, "探针：不可用")

    orig = sb.DockerSandbox.docker_check
    sb.DockerSandbox.docker_check = staticmethod(_counting_check)
    try:
        # 隔离工作区（2026-10-19 修）：`create_sandbox` 会把 docker 探测缓存写到
        # `<work_dir>/.deeparche/sandbox_probe.json` ⇒ 传 `os.getcwd()` 等于往**仓库根**
        # 写状态（实测仓库 `.deeparche/` 里就有这个文件），且命中旧缓存会让断言随本机
        # 历史改变。测试不得读写仓库实例状态。
        wd = scratch_path("sandbox_wd_")
        # ① 注入 False ⇒ 零探测 + 降级 SubprocessSandbox（与真实不可用同语义）
        r = sb.create_sandbox(mode="auto", work_dir=wd,
                              docker_available=False, docker_reason="探针：不可用")
        assert not calls, f"注入后不应再探测：{len(calls)} 次"
        assert type(r).__name__ == "SubprocessSandbox", type(r).__name__
        # ② 注入 True ⇒ 零探测 + 直接 DockerSandbox
        r2 = sb.create_sandbox(mode="auto", work_dir=wd,
                               docker_available=True)
        assert not calls, f"注入后不应再探测：{len(calls)} 次"
        assert type(r2).__name__ == "DockerSandbox", type(r2).__name__
        # ③ 不注入（None）⇒ 自行探测一次（平台默认语义不变）
        sb.create_sandbox(mode="auto", work_dir=wd)
        assert len(calls) == 1, f"None 应探测一次：{len(calls)} 次"
    finally:
        sb.DockerSandbox.docker_check = staticmethod(orig)
    print("✅ docker 可用性注入（跳过子进程探测；None 保持平台默认探测语义）")


def test_docker_probe_cache_roundtrip():
    """docker 探测**跨进程缓存**：命中"不可用"⇒ 零探测；只缓存"不可用"。

    2026-10-13 P2：缓存落 `<work_dir>/.deeparche/sandbox_probe.json`（与既有旁路
    产物同源，`paths.local_path` 单源），TTL 600s。语义：**只记"不可用"**——
    可用时探测 <0.5s 故不缓存 ⇒ Docker 一旦启动，**下次启动立刻识别**（缓存不会
    让"可用"迟到）。显式 `mode="docker"` 绕过缓存（用户显式要求 ⇒ 必须准确）。
    """
    from deeparche.core import sandbox as sb
    from deeparche.product.orch import sandbox_policy as sp
    from deeparche.product.orch.paths import local_path
    from deeparche.scripts.scratch import ensure_root

    work = str(ensure_root("sb_probe_"))
    calls: list[int] = []

    def _probe():
        calls.append(1)
        return (False, "探针：不可用")

    orig = sb.DockerSandbox.docker_check
    sb.DockerSandbox.docker_check = staticmethod(_probe)
    try:
        def _build(mode):
            return sp.build_sandbox(mode=mode, work_dir=work,
                                    max_capability_level="write",
                                    failure="fallback", warn=lambda m: None)

        _build("auto")                       # ① 首跑：探测一次 + 落盘
        assert len(calls) == 1, f"首跑应探测一次：{len(calls)}"
        assert local_path(work, "sandbox_probe.json").is_file(), "未写探测缓存"
        _build("auto")                       # ② 再跑：命中缓存 ⇒ 零探测
        assert len(calls) == 1, f"缓存未命中（应零探测）：{len(calls)}"
        _build("docker")                     # ③ 显式 docker 档 ⇒ 绕过缓存（探测）
        assert len(calls) == 2, f"显式 docker 档应绕过缓存：{len(calls)}"
    finally:
        sb.DockerSandbox.docker_check = staticmethod(orig)
    print("✅ docker 探测缓存（首跑探测+落盘 / 再跑零探测 / 显式 docker 绕过）")


if __name__ == "__main__":
    tests = [
        test_capability_guard_default_warns_and_denies_execute,
        test_capability_guard_execute_allows_shell,
        test_capability_guard_proc_registry_passthrough,
        test_capability_order_table,
        test_subprocess_sandbox_and_unknown_mode,
        test_gbk_decode_is_single_pass_in_sandbox,
        test_gbk_fallback_skipped_on_error_and_docker,
        test_docker_check_permission_denied_diagnosis,
        test_docker_check_stdin_devnull,
        test_docker_cleanup_returncode_visibility,
        test_kill_process_tree_returncode_visibility,
        test_docker_sandbox_cancel_real,
        test_docker_probe_injection_skips_subprocess,
        test_docker_probe_cache_roundtrip,
    ]
    failed = 0
    for fn in tests:
        try:
            fn()
        except Exception as exc:
            failed += 1
            import traceback
            print(f"❌ {fn.__name__} 失败: {exc}")
            traceback.print_exc()
    if failed:
        print(f"\n沙箱测试: {len(tests) - failed}/{len(tests)} 通过，{failed} 失败")
        sys.exit(1)
    print(f"\n沙箱测试全部通过 ✅（{len(tests)} 项）")
