#!/usr/bin/env python3
"""
真实 CLI 交互测试（发布前手工检查——ConPTY/PTY 伪终端驱动 REPL）。

与 run_all_tests 的关系：**不属于自动回归**（需要真实 API 密钥与网络，
且驱动终端交互较慢）——发行前手工运行，保证"真实终端可用"。

覆盖（四个独立会话）：
- S1 基线：启动横幅 → 对话（工具真实执行——侧效应文件）→ /cost →
  /sessions → /max-turns → /exit 干净退出（码 0）
- S2 审批：approval 开启 → confirm 弹窗 → 真实按键批准 → 工具执行
- S3 续接：/sessions resume main <id> 恢复历史 → 上下文回忆（工具名）→ /exit
- S4 流式中 Ctrl+C：打断不退出、回到输入态
- **S7 快照深度（2026-10-16 加）**：① **启动崩溃 CLI 级回归**——预置"已跟踪于
  排除目录（`.deeparche/`）下"的快照索引（用户实机故障的复现条件）⇒ 真实 CLI
  启动**不得崩**且索引被收敛；② 真实回合创建文件 ⇒ `/diff` 可见 ⇒ `/sessions revert both turn 1`
  （真实按键确认）⇒ 文件按"当时不存在"删除 ⇒ `/sessions revert undo` ⇒ 恢复；
  ③ `/checkpoint <label>` + 真实回合改文件 ⇒ `/sessions revert both checkpoint <label>` ⇒ **内容还原**
- **S5 会话产物与工具状态（2026-10-13 加）**：真实模型回合调 `todo`/`goal_set` ⇒
  落 `<sid>/.state/{todo,goal}.json` → `/sessions fork` 复制（原会话保留）→ `/sessions resume main` 回切 →
  `/sessions` 列出 → `/sessions delete`（真实按键确认）产物全清 →
  **退出后新进程 `/sessions resume main` 再问一次**（跨进程状态存活 = 重启验证）

用法：
    python code/deeparche/scripts/cli_interactive_check.py
    python code/deeparche/scripts/cli_interactive_check.py --cli-python <conda python>
    python code/deeparche/scripts/cli_interactive_check.py --only S5,S6  # 会话产物 + 脚本模式腿
    （Windows 需 pywinpty：uv pip install pywinpty；Linux/macOS 用标准库 pty）

环境：
- 自动从仓库根 .env 读取 DEEPSEEK_API_KEY；或已导出的同名环境变量
- 测试项目与日志：.tmp/cli_interactive_check/（gitignored）
"""

from __future__ import annotations

import argparse
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
# 落点**单源**（2026-10-13 收口）：此前 `.tmp/cli_interactive_check/`（**在 room 之外**）
# ——铁律是"临时数据只落 `<repo>/.tmp/scratch/`"。
sys.path.insert(0, str(REPO / "code"))
from deeparche.scripts.scratch import scratch_dir                      # noqa: E402

WORK = scratch_dir("cli_interactive_check")
LOGS = WORK / "logs"
SESSIONS: list = []
CLI_PYTHON = sys.executable
ONLY: set = {"S1", "S2", "S3", "S4", "S5", "S6", "S7"}

# 2026-10-16：改用**用户裁定的可用模型**（opencode-go / deepseek-v4.1-flash）。
# 本地层覆盖用户层（来源唯一：首个有配置的层胜）⇒ 这里必须自带 base_url/models。
KEY_ENV = "OPENCODE_GO_API_KEY"
# opencode-go 的鉴权头模板引用它（缺了会 400 MissingSessionID）
EXTRA_ENV = ("MY_SESSION_TOKEN",)

TOML = """\
[agent]
provider = "opencode-go"
model = "deepseek-v4.1-flash"

[providers.opencode-go]
base_url = "https://opencode.ai/zen/go"
api_key = "${OPENCODE_GO_API_KEY}"
protocol = "compatible"
models = ["deepseek-v4.1-flash"]

# 模型级参数（2026-10-16 加——**配置生效**断言用：这些值必须真的进命令面）
[models."deepseek-v4.1-flash"]
context_window = 1048576
max_output_tokens = 65536
thinking_effort = "low"

[providers.opencode-go.headers]
# 2026-10-16：该端点要求会话头（缺了 ⇒ 400 MissingSessionID）；
# `${VAR}` 取环境变量、`{uuid}` 是模板占位符。
"x-opencode-session" = "${MY_SESSION_TOKEN}-{uuid}"

[tools]
paths = ["tools/probe_marker/tool.toml"]

[tools.goal]
# 交互测试**关掉回合间自动续跑**（S5 建目标后否则会无限续跑：烧预算 + 让断言
# 快照过期——实测 S5 首跑即因此失败）。续跑能力本身由 test_goal_state /
# test_goal_pack 覆盖（单元级），交互测试只需确定性。
auto_continue = false
"""

TOOL_TOML = """\
[tool]
name = "probe_marker"
description = "写入标记文件（侧效应）并返回当前时间字符串"
entry = "entry.py:register"
"""

TOOL_ENTRY = '''"""交互测试探针工具：写 .probe_marker（侧效应证明真实执行）+ 返回时间。"""
import os
import time


def register(registry, *, work_dir, tools_config=None):
    def probe_marker() -> str:
        now = time.strftime("%Y-%m-%d %H:%M:%S")
        try:
            with open(os.path.join(os.getcwd(), ".probe_marker"), "a",
                      encoding="utf-8") as f:
                f.write(now + "\\n")
        except OSError:
            pass
        return f"probe_marker 执行时间: {now}"

    registry.add(
        name="probe_marker",
        description="写入标记文件（侧效应）并返回当前时间字符串",
        parameters={"type": "object", "properties": {}},
        fn=probe_marker,
        read_only=True,
    )
'''


def _child_env() -> dict:
    """子进程环境——**把工作树的 `code/` 前置进 PYTHONPATH**。

    ⚠ 为什么必须（2026-10-16 实测踩到）：`python -m deeparche.product.cli.main`
    在**没有** PYTHONPATH 时会导入 conda `site-packages` 里的**已安装 deeparche**
    （= 某次发布的快照）⇒ 交互测试跑的是**旧代码**，而断言"看着全绿"——
    实测 S7a 预置了启动崩溃条件却没崩，正是这个原因（假绿）。
    """
    parts = [str(REPO / "code")]
    cur = os.environ.get("PYTHONPATH", "")
    if cur:
        parts.append(cur)
    return {**os.environ, "PYTHONIOENCODING": "utf-8",
            "PYTHONPATH": os.pathsep.join(parts)}


class Session:
    """伪终端会话封装（Windows=ConPTY / POSIX=pty——同一接口）。"""

    def __init__(self, cwd: Path, name: str) -> None:
        env = _child_env()
        # 2026-10-10（T32-#5）：显式授权本次工作目录——否则 CLI 会在启动期
        # 追问"当前目录不在工作区清单，加入工作区？(Y/n)"，交互闸门永远等不到
        # `commands:` 横幅（实测启动超时）。`--allow-workdir` 即产品为此提供的
        # 显式授权入口（等价用户在提问处答 Y）。
        argv = [CLI_PYTHON, "-m", "deeparche.product.cli.main",
                "--work-dir", str(cwd), "--allow-workdir", str(cwd)]
        self.name = name
        self.buf = ""
        self.q: "queue.Queue" = queue.Queue()
        if os.name == "nt":
            from winpty import PtyProcess  # pywinpty
            self.p = PtyProcess.spawn(argv, cwd=str(cwd), env=env)
            self._reader_target = self._read_winpty
        else:
            import pty
            import subprocess
            master, slave = pty.openpty()
            self.p = subprocess.Popen(
                argv, cwd=str(cwd), env=env, stdin=slave, stdout=slave,
                stderr=slave, close_fds=True)
            os.close(slave)
            self._master = master
            self._reader_target = self._read_posix
        threading.Thread(target=self._reader_target, daemon=True).start()
        SESSIONS.append(self)

    # ---- 读 ----

    def _read_winpty(self) -> None:
        while True:
            try:
                data = self.p.read(4096)
            except Exception:
                break
            if not data:
                break
            self.q.put(data)
        self.q.put(None)

    def _read_posix(self) -> None:
        import select
        while True:
            try:
                r, _, _ = select.select([self._master], [], [], 0.5)
                if not r:
                    if self.p.poll() is not None:
                        # 排空后退出
                        try:
                            data = os.read(self._master, 4096)
                            if data:
                                self.q.put(data.decode("utf-8", "replace"))
                                continue
                        except OSError:
                            pass
                        break
                    continue
                data = os.read(self._master, 4096)
                if not data:
                    break
                self.q.put(data.decode("utf-8", "replace"))
            except OSError:
                break
        self.q.put(None)

    # ---- 公共接口 ----

    def wait(self, pattern: str, timeout: float, since: int = 0) -> bool:
        """等待 pattern 出现在缓冲区 since 之后（新输出区间）。"""
        deadline = time.time() + timeout
        while True:
            if re.search(pattern, self.buf[since:]):
                return True
            remain = deadline - time.time()
            if remain <= 0:
                return False
            try:
                item = self.q.get(timeout=min(remain, 0.5))
            except queue.Empty:
                continue
            if item is None:
                return bool(re.search(pattern, self.buf[since:]))
            self.buf += item

    def send(self, text: str) -> None:
        if os.name == "nt":
            self.p.write(text)
        else:
            os.write(self._master, text.encode("utf-8"))

    def pump(self, timeout: float = 0.5) -> None:
        """把已到达的输出**排空**进 `buf`（不判定模式——供自定义轮询使用）。

        为什么需要：`buf` 只由读线程/`wait()` 追加 ⇒ 自定义轮询若直接读 `buf`，
        队列里的新输出**永远不会进 buf**（S5 首跑即因此读到空输出）。
        """
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                item = self.q.get(timeout=0.2)
            except queue.Empty:
                return
            if item is None:
                return
            self.buf += item

    def line(self, text: str) -> None:
        self.send(text + "\r")

    def alive(self) -> bool:
        if os.name == "nt":
            try:
                return self.p.isalive()
            except Exception:
                return False
        return self.p.poll() is None

    def exitstatus(self):
        if os.name == "nt":
            return getattr(self.p, "exitstatus", None)
        return self.p.poll()

    def close(self) -> None:
        try:
            if os.name == "nt":
                if self.p.isalive():
                    self.p.terminate(force=True)
            elif self.p.poll() is None:
                self.p.terminate()
        except Exception:
            pass

    def dump(self) -> None:
        LOGS.mkdir(parents=True, exist_ok=True)
        (LOGS / f"{self.name}.log").write_text(self.buf, encoding="utf-8")


def make_project(name: str, approval: bool) -> Path:
    d = WORK / name
    # **整目录重建**（2026-10-16 修正）：此前只清 `.deeparche` ⇒ 上一轮场景留下的
    # **项目文件**会活到下一轮，让断言假绿/假红——实测 S7b：上轮的 `snap_demo.txt`
    # （内容与本次相同）被装配基线收录 ⇒ 模型"创建文件"成了空操作 ⇒ `/diff` 正确
    # 报"无变更"，而前置断言"模型真实创建了文件"却因文件本就在而**假绿**。
    shutil.rmtree(d, ignore_errors=True)
    d.mkdir(parents=True, exist_ok=True)
    # 清陈旧状态（会话/快照）——**必须先于**写本地配置（`.deeparche/` 现为配置落点）
    shutil.rmtree(d / ".deeparche", ignore_errors=True)
    d.mkdir(parents=True, exist_ok=True)
    # 2026-10-10（T32-#5）：配置落**本地层** `<work_dir>/.deeparche/`——项目仓库级
    # （`<work_dir>/deeparche.toml`）自 2026-10-03 起已不再被读取；本地层是当前
    # 产品按工作区读取的唯一落点（来源唯一：本地级 → 用户级，首个有配置者胜）。
    local = d / ".deeparche"
    local.mkdir(parents=True, exist_ok=True)
    (local / "deeparche.toml").write_text(TOML, encoding="utf-8")
    repo_env = REPO / ".env"
    _repo_lines = (repo_env.read_text(encoding="utf-8").splitlines()
                   if repo_env.exists() else [])
    env_lines = []
    for name in (KEY_ENV, *EXTRA_ENV):
        val = os.environ.get(name, "")
        if not val:
            for line in _repo_lines:
                if line.startswith(f"{name}="):
                    val = line.split("=", 1)[1].strip()
                    break
        if not val:
            raise SystemExit(f"缺少 {name}（仓库 .env 或环境变量）")
        env_lines.append(f"{name}={val}")
    (local / ".env").write_text("\n".join(env_lines) + "\n", encoding="utf-8")
    (local / "permissions.toml").write_text(
        f"[approval]\ntool_confirmation = {'true' if approval else 'false'}\n",
        encoding="utf-8")
    tool_dir = d / "tools" / "probe_marker"
    tool_dir.mkdir(parents=True, exist_ok=True)
    (tool_dir / "tool.toml").write_text(TOOL_TOML, encoding="utf-8")
    (tool_dir / "entry.py").write_text(TOOL_ENTRY, encoding="utf-8")
    (d / ".probe_marker").unlink(missing_ok=True)
    return d


def _snap(project: Path):
    """会话快照仓库（只读用途——构造本身不改索引）。"""
    from deeparche.product.orch.checkpoint import SnapshotRepo
    return SnapshotRepo(str(project))


def _snap_index(project: Path) -> list:
    """快照索引里的路径清单。"""
    code, out, _ = _snap(project)._git("ls-files")
    return [ln.strip().replace("\\", "/") for ln in out.splitlines() if ln.strip()]


def _snap_tree(repo) -> set:
    code, out, _ = repo._git("ls-tree", "-r", "--name-only", "HEAD")
    return {ln.strip().replace("\\", "/") for ln in out.splitlines() if ln.strip()}


def _confirm(s: Session, mark: int, done_pat: str, name: str,
             timeout: float = 60) -> None:
    """真实按键确认弹窗（S5a 同款：`< 是 (y) >` → y/回车）。"""
    s.wait(r"< 是 \(y\) >", 20, since=mark)
    time.sleep(0.5)
    for key in ("y", "\r"):
        s.send(key)
        if s.wait(done_pat, timeout, since=mark):
            return
    raise AssertionError(f"{name}: 确认后未见预期输出: {s.buf[mark:][-400:]}")


def boot(project: Path, name: str) -> Session:
    s = Session(project, name)
    assert s.wait(r"Enter submit", 180), f"{name}: 启动超时"
    assert "DeepArche" in s.buf, f"{name}: 未见启动横幅"
    assert "Traceback" not in s.buf, f"{name}: 启动异常"
    print(f"✅ {name}: 启动（横幅 + 命令表）")
    return s


def check_no_error(s: Session, name: str, since: int = 0) -> None:
    tail = s.buf[since:]
    assert "Traceback" not in tail, f"{name}: 出现 Traceback"
    assert "error:" not in tail, f"{name}: 出现 error 事件: " + \
        tail[max(0, tail.find('error:') - 80):][:300]


def clean_exit(s: Session, name: str) -> None:
    deadline = time.time() + 20
    while time.time() < deadline and s.alive():
        time.sleep(0.5)
    assert not s.alive(), f"{name}: /exit 后进程未退出"
    assert s.exitstatus() == 0, f"{name}: /exit 退出码 {s.exitstatus()}"
    print(f"✅ {name}: /exit 干净退出（码 0）")


def main() -> None:
    # 自证：被测的必须是**工作树**代码（见 `_child_env` 的说明）
    _probe = subprocess.run(
        [CLI_PYTHON, "-c",
         "import deeparche, sys; print(deeparche.__file__)"],
        cwd=str(REPO), env=_child_env(), capture_output=True, text=True,
        encoding="utf-8", errors="replace")
    _where = (_probe.stdout or _probe.stderr or "").strip()
    print(f"被测代码来源: {_where}")
    _expect = str(REPO / "code").replace("\\", "/")
    assert _expect in _where.replace("\\", "/"), (
        f"被测 deeparche 不是工作树代码（{_where}）——交互测试会假绿")

    proj_a = make_project("interactive_a", approval=False)
    proj_b = make_project("interactive_b", approval=True)

    # ---------- S1 基线 ----------
    sid = ""
    if "S1" in ONLY:
        s = boot(proj_a, "S1-基线")
        mark = len(s.buf)
        s.line("请调用 probe_marker 工具（它会写标记文件），然后用一句话告诉我它返回的时间。")
        assert s.wait(r"本轮", 300, since=mark), "S1: 回合未完成"
        check_no_error(s, "S1", mark)
        turn = s.buf[mark:]
        marker = proj_a / ".probe_marker"
        assert marker.exists(), "S1: 工具未真实执行（无 .probe_marker）"
        assert re.search(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}",
                         marker.read_text(encoding="utf-8")), "S1: 标记内容异常"
        assert re.search(r"\d{1,2}\s*[:：点]\s*\d{1,2}", turn), "S1: 回答未见时间"
        print("✅ S1: 真实对话——工具真实执行（侧效应文件）+ 回答 + 成本行")
        mark = len(s.buf)
        s.line("/cost")
        assert s.wait(r"累计", 30, since=mark), "S1: /cost 无输出"
        print("✅ S1: /cost 命令")
        mark = len(s.buf)
        s.line("/sessions")
        assert s.wait(r"[0-9a-f]{12}", 30, since=mark), "S1: /sessions 无会话"
        ids = re.findall(r"([0-9a-f]{12})", s.buf[mark:])
        sid = ids[0] if ids else ""
        assert sid, "S1: 未解析到会话 id"
        print(f"✅ S1: /sessions（会话 {sid}）")
        # **配置生效**断言（2026-10-16 用户实测报障的回归锁）：模型级参数必须真的
        # 进命令面——`/config` 的 context_window / max_output_tokens 必须等于
        # **配置里的值**。此前命令上下文的这两项取自**原始 flag**（默认 None）而
        # 解析结果从未回写 ⇒ 显示 `None`（"解析对了但没生效"= 副本未随真源）。
        mark = len(s.buf)
        s.line("/config")
        assert s.wait(r"context_window:\s*1048576", 30, since=mark), \
            "S1: /config 的 context_window 未取到配置值（模型级参数未生效？）"
        assert re.search(r"max_output_tokens:\s*65536", s.buf[mark:]), \
            "S1: /config 的 max_output_tokens 未取到配置值"
        assert re.search(r"model:\s+\S+/deepseek-v4\.1-flash", s.buf[mark:]), \
            "S1: /config 的 model 为空（生效模型未回写？）"
        print("✅ S1: /config 显示**配置里的**模型级参数（context_window / "
              "max_output_tokens / model——配置生效）")

        mark = len(s.buf)
        s.line("/max-turns 5")
        assert s.wait(r"max_turns: 5", 30, since=mark), "S1: /max-turns 未生效"
        print("✅ S1: /max-turns 命令")
        s.line("/exit")
        clean_exit(s, "S1")
        s.dump()

    # ---------- S2 审批弹窗 ----------
    if "S2" in ONLY:
        s2 = boot(proj_b, "S2-审批")
        mark = len(s2.buf)
        s2.line("请调用 probe_marker 工具，然后告诉我它的返回时间。")
        assert s2.wait(r"安全审批", 300, since=mark), "S2: 未出现审批弹窗"
        # 等完整按钮渲染（避免按键早于对话框输入就绪——跨平台时序）
        s2.wait(r"< 允许 \(y\) >", 30, since=mark)
        time.sleep(0.5)
        # 回车激活默认焦点（首键=允许）；空格为 prompt_toolkit Button 备用键
        approved = False
        for key in ("\r", " ", "\r"):
            s2.send(key)
            if s2.wait(r"本轮", 60, since=mark):
                approved = True
                break
        assert approved, "S2: 批准后回合未完成"
        check_no_error(s2, "S2", mark)
        assert (proj_b / ".probe_marker").exists(), "S2: 批准后工具未执行"
        print("✅ S2: 真实按键批准 + 工具执行（侧效应）+ 回合完成")
        s2.line("/exit")
        clean_exit(s2, "S2")
        s2.dump()

    # ---------- S3 交互续接 ----------
    if "S3" in ONLY:
        if not sid:
            # --only S3 单跑：从最近会话列表取一个（或要求同跑 S1）
            sessions = sorted((proj_a / ".deeparche" / "sessions").glob("*.json"))
            assert sessions, "S3: 无历史会话（先跑 S1）"
            sid = sessions[-1].stem
        s3 = boot(proj_a, "S3-续接")
        mark = len(s3.buf)
        s3.line(f"/sessions resume main {sid}")
        assert s3.wait(r"历史|已有|恢复", 60, since=mark), "S3: /sessions resume main 无响应"
        s3.line("刚才我让你调用了哪个工具？只回答工具名。")
        assert s3.wait(r"本轮", 240, since=mark), "S3: 续接回合未完成"
        check_no_error(s3, "S3", mark)
        assert "probe_marker" in s3.buf[mark:], "S3: 续接后未保持上下文"
        print("✅ S3: /sessions resume main 交互续接 + 上下文回忆")
        s3.line("/exit")
        clean_exit(s3, "S3")
        s3.dump()

    # ---------- S4 流式输出中 Ctrl+C（2026-09-15 用户实测修复的回归锁定）----------
    if "S4" in ONLY:
        s4 = boot(proj_a, "S4-CtrlC")
        mark = len(s4.buf)
        s4.line("请分点详细解释 Python 的协程与线程的区别，不少于 800 字。")
        # ⚠ 就绪判据必须是**模型侧**信号（2026-10-16 修正）：原用 `[。！？，]`
        # 会被**用户输入的回显**命中（提示词自己就带句号）⇒ Ctrl+C 可能在回合
        # 尚未开始时就发出去 ⇒ 进程退出、S4 假失败（实测一次）。
        assert s4.wait(r"等待模型响应", 300, since=mark), "S4: 未进入模型请求态"
        time.sleep(1.5)               # 让流式真正开始（有增量输出再打断）
        s4.send("\x03")               # 真实 Ctrl+C（winpty/PTY 按键注入）
        time.sleep(1.5)
        # 核心断言：**未退出**（打断 → 回输入态；而非直接退出）
        assert s4.alive(), "S4: Ctrl+C 导致进程退出（应为打断后等待输入）"
        # 输入态可用性：打断后仍能正常执行命令
        s4.line("/cost")
        assert s4.wait(r"累计", 60, since=mark), "S4: Ctrl+C 后无法继续输入/命令"
        print("✅ S4: 流式中 Ctrl+C → 未退出 + 回到输入态（可继续命令）")
        s4.line("/exit")
        clean_exit(s4, "S4")
        s4.dump()

    # ---------- S5 会话产物与工具状态（含 /sessions fork /sessions resume main /sessions delete + 重启）----------
    if "S5" in ONLY:
        proj_c = make_project("interactive_c", approval=False)
        s5a = boot(proj_c, "S5a-工具状态")
        mark = len(s5a.buf)
        s5a.line("请依次做三件事，然后逐条报告结果：①用 todo 工具添加任务「写需求」；"
                 "②用 todo 工具添加任务「改代码」；③用 goal_set 建立目标"
                 "「把会话状态落盘验证做完」。")
        assert s5a.wait(r"本轮", 300, since=mark), "S5a: 回合未完成"
        check_no_error(s5a, "S5a", mark)
        s5a_turn = s5a.buf[mark:]
        assert "todo" in s5a_turn, "S5a: 模型未调用 todo 工具"
        assert "goal_set" in s5a_turn, "S5a: 模型未调用 goal_set 工具"
        print("✅ S5a: 真实回合——todo + goal_set 工具被调用")

        # **CLI 面自动命名**（2026-10-13 回归锁——用户报障"CLI 下自动命名失效"）：
        # 触发点此前**只在服务面**显式调用 ⇒ CLI 三条回合路径全漏 ⇒ 功能在 CLI 完全
        # 失效。现由平台 `run_turn` 经 `components.after_turn` 统一调用 ⇒ 真实 CLI
        # 首条消息后会话必须拿到**生成名**（而非只有 id）。生成是**异步**的（通道 C
        # 一次真实小请求）⇒ 有界等待。
        _sess_dir = proj_c / ".deeparche" / "sessions"
        # 2026-10-16：45s -> 90s——满负载连跑时标题请求可能排队更久（
        # 实测一次全量连跑 S5a 因此偶发；命名本身正常（--task 与单跑均绿））
        _named, _deadline = "", time.time() + 90
        while not _named and time.time() < _deadline:
            for _f in sorted(_sess_dir.glob("*.json")):
                try:
                    _meta = (json.loads(_f.read_text(encoding="utf-8"))
                             or {}).get("meta") or {}
                except (OSError, ValueError):
                    continue
                _named = str(_meta.get("name") or "").strip()
                if _named:
                    break
            if not _named:
                time.sleep(0.5)
        assert _named, ("S5a: 真实 CLI 首条消息后会话**未自动命名**"
                        "（`components.after_turn` 接线失效？——见 "
                        "product/orch/auto_title.py 模块 docstring）")
        print(f"✅ S5a: CLI 自动命名生效（会话名 = {_named!r}）")

        mark = len(s5a.buf)
        s5a.line("/sessions")
        assert s5a.wait(r"[0-9a-f]{12}", 30, since=mark), "S5a: /sessions 无会话"
        s5_sid = re.findall(r"([0-9a-f]{12})", s5a.buf[mark:])[0]
        state = proj_c / ".deeparche" / "sessions" / s5_sid / ".state"
        todo_f, goal_f = state / "todo.json", state / "goal.json"
        assert todo_f.is_file(), f"S5a: todo 状态未落盘 {state}"
        assert goal_f.is_file(), f"S5a: goal 状态未落盘 {state}"
        todo_txt = todo_f.read_text(encoding="utf-8")
        assert "写需求" in todo_txt and "改代码" in todo_txt, todo_txt[:300]
        assert "把会话状态落盘验证做完" in goal_f.read_text(encoding="utf-8")
        print(f"✅ S5a: 会话级落盘 <sid>/.state/{{todo,goal}}.json（{s5_sid}）")

        mark = len(s5a.buf)
        s5a.line("/sessions fork")
        assert s5a.wait(r"已分叉新会话", 60, since=mark), "S5a: /sessions fork 无响应"
        fork_txt = s5a.buf[mark:]
        s5_new = re.findall(r"已分叉新会话: ([0-9a-f]{12})", fork_txt)
        assert s5_new, f"S5a: 未解析新会话 id: {fork_txt[-300:]}"
        s5_new = s5_new[0]
        new_state = proj_c / ".deeparche" / "sessions" / s5_new / ".state"
        assert new_state.is_dir(), f"S5a: fork 未复制状态目录 {new_state}"
        # 与**源当下字节**比对（此前用回合结束时的快照——若回合后又发生写入
        # （如自动续跑）会误报；此处以 fork 时刻为准）
        assert (new_state / "todo.json").read_bytes() == todo_f.read_bytes(), \
            "S5a: fork 复制的 todo 内容不一致"
        assert state.is_dir(), "S5a: fork 后原会话状态丢失（应为复制而非移动）"
        print(f"✅ S5a: /sessions fork 复制工具状态到 {s5_new}（原会话保留）")

        mark = len(s5a.buf)
        s5a.line(f"/sessions resume main {s5_sid}")
        assert s5a.wait(r"恢复会话|历史|已有", 60, since=mark), "S5a: /sessions resume main 无响应"
        print("✅ S5a: /sessions resume main 回切原会话")

        mark = len(s5a.buf)
        s5a.line("/sessions")
        # 等**两个** id 都出现（wait 会在首个匹配即返回 ⇒ 直接 findall 会读到半行输出）
        deadline = time.time() + 30
        listed: set = set()
        while time.time() < deadline:
            s5a.pump(0.5)
            listed = set(re.findall(r"([0-9a-f]{12})", s5a.buf[mark:]))
            if {s5_sid, s5_new} <= listed:
                break
        assert {s5_sid, s5_new} <= listed, f"S5a: 两会话应都在列表: {listed}"
        print("✅ S5a: /sessions 列出两个会话")

        mark = len(s5a.buf)
        s5a.line(f"/sessions delete {s5_new}")
        assert s5a.wait(r"删除 \d+ 个会话", 30, since=mark), \
            f"S5a: 未出现删除确认弹窗: {s5a.buf[mark:][-300:]}"
        s5a.wait(r"< 是 \(y\) >", 20, since=mark)
        time.sleep(0.5)
        confirmed = False
        for key in ("y", "\r"):
            s5a.send(key)
            if s5a.wait(r"已删除会话", 30, since=mark):
                confirmed = True
                break
        assert confirmed, f"S5a: 确认后未删除: {s5a.buf[mark:][-300:]}"
        assert not (proj_c / ".deeparche" / "sessions" / f"{s5_new}.json").exists(), \
            "S5a: 会话 manifest 未删"
        assert not new_state.exists(), "S5a: 旁路 .state/ 未删（产物未清干净）"
        assert state.is_dir(), "S5a: 误删了当前/其它会话的状态"
        print("✅ S5a: /sessions delete 真实按键确认 → 产物全清（其它会话未受影响）")

        s5a.line("/exit")
        clean_exit(s5a, "S5a")
        s5a.dump()

        # ---- 重启（**新进程**）⇒ 同一会话的工具状态必须仍在 ----
        s5b = boot(proj_c, "S5b-重启续接")
        mark = len(s5b.buf)
        s5b.line(f"/sessions resume main {s5_sid}")
        assert s5b.wait(r"恢复会话|历史|已有", 60, since=mark), "S5b: /sessions resume main 无响应"
        # 目标重启保护（F2 2026-10-13 回归锁）：**另一个进程**恢复带 active 目标的
        # 会话 ⇒ 必须可见"已自动暂停（重启保护）"。此前 `run_mark` 只由 `mark_runtime`
        # 自己写 ⇒ 判据短路 ⇒ 保护恒空转（本腿当时看到提示只因 S5a 中途 `/sessions resume main` 过，
        # 属偶然覆盖——不是主场景）。断言按**主场景**语义写：跨进程恢复必见提示。
        assert s5b.wait(r"重启保护", 30, since=mark), (
            "S5b: 跨进程恢复未触发目标重启保护（run_mark 判据失效？）："
            f"{s5b.buf[mark:][-500:]}")
        print("✅ S5b: 跨进程恢复 ⇒ 目标重启保护可见（F2）")
        s5b.line("请用 todo 工具列出当前任务清单，并用 goal_status 报告目标状态；"
                 "只依据工具返回作答。")
        assert s5b.wait(r"本轮", 300, since=mark), "S5b: 回合未完成"
        check_no_error(s5b, "S5b", mark)
        turn_b = s5b.buf[mark:]
        assert "写需求" in turn_b and "改代码" in turn_b, \
            f"S5b: 重启后 todo 状态丢失: {turn_b[-500:]}"
        assert "把会话状态落盘验证做完" in turn_b, \
            f"S5b: 重启后 goal 状态丢失: {turn_b[-500:]}"
        print("✅ S5b: **新进程** /sessions resume main → todo + goal 状态存活（跨进程）")
        s5b.line("/exit")
        clean_exit(s5b, "S5b")
        s5b.dump()

    # ---------- S6 脚本模式续接（`--exec "/sessions resume main X"` + 命令/任务步——C4b 指定方式）----------
    if "S6" in ONLY:
        proj_c = WORK / "interactive_c"
        sessions_dir = proj_c / ".deeparche" / "sessions"
        assert sessions_dir.is_dir(), "S6: 需要先跑 S5（要有带状态的会话）"
        def _state_holders() -> set[str]:
            return {d.name for d in sessions_dir.iterdir()
                    if d.is_dir() and (d / ".state").is_dir()}

        with_state = sorted(_state_holders())
        assert with_state, "S6: 未找到带 .state 的会话（先跑 S5）"
        s6_sid = with_state[0]
        before_states = _state_holders()
        env6 = _child_env()

        def _run_cli(*extra: str) -> tuple[int, str]:
            p = subprocess.run(
                [CLI_PYTHON, "-m", "deeparche.product.cli.main",
                 "--work-dir", str(proj_c), "--allow-workdir", str(proj_c), *extra],
                cwd=str(proj_c), env=env6, capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=600)
            return p.returncode, (p.stdout or "") + (p.stderr or "")

        # ① **纯命令步**（零模型回合）：命令面读会话级状态（`get_tool_state("goal")`）
        #    ⇒ 必须读**续接会话**的。这条同时是"仪器可失败"的自证：槽未跟随时必红
        #    （输出"当前没有目标"）。
        rc1, out1 = _run_cli("--exec", f"/sessions resume main {s6_sid}", "--exec", "/goal status")
        assert rc1 == 0 and "Traceback" not in out1, f"S6①: rc={rc1}\n{out1[-600:]}"
        assert "把会话状态落盘验证做完" in out1, (
            "S6①: 命令面未读到续接会话的目标状态（槽未跟随 ⇒ 读到装配期会话）\n"
            f"{out1[-600:]}")
        print("✅ S6①: `--exec /sessions resume main` + `--exec /goal status` 读到**续接会话**状态")

        # ② 命令步 + **任务步**：模型回合经工具读状态 ⇒ 必须读到续接会话的任务清单，
        #    且**不得**给装配期那个新会话留下 `.state/`（产物污染 = 落错会话）
        rc2, out2 = _run_cli(
            "--exec", f"/sessions resume main {s6_sid}",
            "--task", "用 todo 工具列出任务清单，并原样报告任务描述。")
        assert rc2 == 0, f"S6②: 退出码 {rc2}\n{out2[-800:]}"
        assert "Traceback" not in out2, f"S6②: 出现 Traceback\n{out2[-800:]}"
        assert "写需求" in out2, \
            f"S6②: 续接会话的工具状态未被读到（工具解析到了别的会话？）\n{out2[-800:]}"
        after_states = _state_holders()
        assert after_states == before_states, (
            "S6②: 工具状态落到了**别的会话**（装配期会话）——`--exec /sessions resume main` 后"
            f"槽未跟随：新增 {after_states - before_states}")
        print("✅ S6②: 脚本模式 `--exec /sessions resume main` + `--task` —— 工具状态落**续接会话**"
              "（未污染装配期会话）")

    # ---------- S7 快照深度（2026-10-16：新增能力 + 用户实机故障 CLI 级回归）-----
    if "S7" in ONLY:
        proj_d = make_project("interactive_d", approval=False)
        # ---- S7a：**预置"已跟踪于排除目录下"的索引** ⇒ 真实 CLI 启动不得崩 ----
        # 这是用户实机故障（`快照暂存失败 … The following paths are ignored …
        # .deeparche`）的**复现条件**：旧会话遗留的索引里已跟踪 `.deeparche/` 下的
        # 文件，而新版把 `.deeparche/` 写进 info/exclude ⇒ git 认它被忽略、Python
        # 曾判它合格 ⇒ `git add` 被拒 ⇒ 装配崩、CLI 起不来。
        from deeparche.product.orch.checkpoint import (  # noqa: PLC0415
            SnapshotRepo, SnapshotSettings)
        seeded = SnapshotRepo(str(proj_d), settings=SnapshotSettings(
            exclude_mode="replace", exclude=()))
        (proj_d / ".deeparche" / "seeded_state.json").write_text(
            '{"v": 1}', encoding="utf-8")
        seeded.baseline()
        assert ".deeparche/seeded_state.json" in _snap_tree(seeded), \
            "S7a: 前置失败——未能预置出'已跟踪于排除目录下'的状态"
        (proj_d / ".deeparche" / "seeded_state.json").write_text(
            '{"v": 2}', encoding="utf-8")      # 已跟踪 + 已改 ⇒ 触发条件齐备

        s7 = boot(proj_d, "S7a-崩溃回归")       # 修复前：这里启动就崩
        left = [p for p in _snap_index(proj_d) if p.startswith(".deeparche/")]
        assert not left, f"S7a: 排除目录下的路径未被收敛出索引: {left}"
        print("✅ S7a: 预置崩溃条件 ⇒ 真实 CLI 启动不崩 + 索引已收敛")

        # ---- S7b：真实回合创建文件 ⇒ /diff ⇒ /sessions revert both turn 1 ⇒ /sessions revert undo ----
        mark = len(s7.buf)
        s7.line("请在当前目录创建文件 snap_demo.txt，内容恰好是 SNAP_DEMO_V1，"
                "然后用一句话确认。")
        assert s7.wait(r"本轮", 300, since=mark), "S7b: 回合未完成"
        check_no_error(s7, "S7b", mark)
        demo = proj_d / "snap_demo.txt"
        assert demo.is_file(), f"S7b: 模型未真实创建文件: {s7.buf[mark:][-400:]}"
        print(f"✅ S7b: 真实回合创建文件（内容 {demo.read_text(encoding='utf-8').strip()!r}）")

        mark = len(s7.buf)
        s7.line("/diff")
        assert s7.wait(r"snap_demo", 60, since=mark), "S7b: /diff 未列出新增文件"
        print("✅ S7b: /diff 列出本会话新增文件")

        mark = len(s7.buf)
        s7.line("/sessions revert both turn 1")
        assert s7.wait(r"回退到", 60, since=mark), "S7b: /sessions revert 未出现确认预览"
        _confirm(s7, mark, r"已回退到", "S7b /sessions revert")
        assert not demo.exists(), "S7b: /sessions revert 未按'当时不存在'删除该文件"
        print("✅ S7b: /sessions revert both turn 1 → 文件按'当时不存在'删除")

        mark = len(s7.buf)
        s7.line("/sessions revert undo")
        assert s7.wait(r"已撤销", 60, since=mark), "S7b: /sessions revert undo 无响应"
        assert demo.is_file(), "S7b: /sessions revert undo 未恢复文件"
        print("✅ S7b: /sessions revert undo → 文件已恢复")

        # ---- S7c：/checkpoint <label> + 真实回合改文件 ⇒ /sessions revert both checkpoint <label> ----
        mark = len(s7.buf)
        s7.line("/checkpoint demo-cp")
        assert s7.wait(r"检查点", 60, since=mark), "S7c: /checkpoint 无响应"
        print("✅ S7c: /checkpoint 记录检查点")

        mark = len(s7.buf)
        s7.line("请把 snap_demo.txt 的内容改成 SNAP_DEMO_V2（用 edit 工具），"
                "然后一句话确认。")
        assert s7.wait(r"本轮", 300, since=mark), "S7c: 回合未完成"
        check_no_error(s7, "S7c", mark)
        assert "SNAP_DEMO_V2" in demo.read_text(encoding="utf-8"), \
            f"S7c: 模型未真实改文件: {demo.read_text(encoding='utf-8')!r}"

        mark = len(s7.buf)
        s7.line("/sessions revert both checkpoint demo-cp")
        assert s7.wait(r"回退到", 60, since=mark), "S7c: /sessions revert both checkpoint <label> 无确认预览"
        _confirm(s7, mark, r"已回退到", "S7c /sessions revert both checkpoint <label>")
        assert demo.read_text(encoding="utf-8").strip() == "SNAP_DEMO_V1", \
            f"S7c: 检查点回退未还原内容: {demo.read_text(encoding='utf-8')!r}"
        print("✅ S7c: /sessions revert both checkpoint <label> → 文件内容还原到检查点")

        s7.line("/exit")
        clean_exit(s7, "S7")
        s7.dump()

    print("真实 CLI 交互测试全部通过 ✅（S1 基线 / S2 审批 / S3 续接 / "
          "S4 流式中 Ctrl+C / S5 会话产物与工具状态 / S6 脚本模式续接 / "
          "S7 快照深度）")



if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="真实 CLI 交互测试（ConPTY/PTY）")
    ap.add_argument("--cli-python", default=sys.executable,
                    help="运行 CLI 的解释器（默认=本脚本解释器；可指定 conda python）")
    ap.add_argument("--only", default="S1,S2,S3,S4,S5,S6,S7",
                    help="仅跑指定场景（逗号分隔：S1..S7——默认全部）")
    _args = ap.parse_args()
    CLI_PYTHON = _args.cli_python
    ONLY = {x.strip().upper() for x in _args.only.split(",") if x.strip()}
    try:
        main()
    except BaseException:
        LOGS.mkdir(parents=True, exist_ok=True)
        for sess in SESSIONS:
            try:
                sess.dump()
            except Exception:
                pass
            try:
                sess.close()
            except Exception:
                pass
        print(f"（失败——已保存 {len(SESSIONS)} 份交互日志到 {LOGS}）")
        raise
