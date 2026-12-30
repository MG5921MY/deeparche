"""启动台统一渲染契约（item 2 · 2026-10-20）。

判据（可红可绿）：
1. `quiet` 一行；`normal` 分区齐全；`verbose` 展开工具/命令全量清单。
2. `color=False` 无 ANSI；`color=True` 有 ANSI（配色只由 level 决定）。
3. 长中文/长路径按**显示宽度**折行（不溢出；不按字符数误算）。
4. `build_startup_report` 的字段映射：pricing / sandbox notice / CONFIG 来源层 /
   trust 摘要 / 其它提示进 NOTICES。

运行：python tests/test_startup_report.py
"""

import re
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._test_bootstrap import (  # noqa: E402
    scoped_user_config,
    setup_stdout,
)

from wcwidth import wcswidth  # noqa: E402

from deeparche.product.cli.startup import (  # noqa: E402
    Header,
    Row,
    Section,
    StartupReport,
    build_startup_report,
    render,
)
from deeparche.product.orch.workspaces import config_paths  # noqa: E402

_ANSI = re.compile(r"\x1b\[[0-9;]*m")


def _plain(lines: list[str]) -> str:
    return "\n".join(_ANSI.sub("", ln) for ln in lines)


def _spec():
    return SimpleNamespace(
        id="prov", base_url="https://example.invalid/v1", protocol="compatible")


def _report(work_dir: str, notices=(), *, spec=None,
            start_model: str = "model-a", toml_config=None) -> StartupReport:
    return build_startup_report(
        version="9.9.9",
        session_id="sess-1",
        active_spec=spec or _spec(),
        start_model=start_model,
        pricing_source="exact（pricing-a）",
        thinking=True,
        thinking_effort="low",
        verbose=False,
        agent_name="code",
        agent_desc="默认智能体",
        subagent_configs=("code", "code-agent"),
        subagent_policy={"max_concurrent": None, "max_total": None},
        approval_desc="auto → local（TTY）（来源=default）",
        sandbox_mode="auto",
        notices=notices,
        work_dir=work_dir,
        trust_paths=tuple(config_paths(work_dir)),
        tools=("fake_read", "fake_write", "subagent"),
        skills_count=7,
        commands=("/help", "/model", "/tools"),
        compaction={"soft": 0.5, "hard": 0.8, "force": 0.9,
                    "tail": 16384, "turns": 2},
        mcp_results=(("mcp-a", True, ""),),
        user_tools=("my_tool",),
        toml_config=toml_config,
    )


def test_quiet_is_one_line():
    rep = _report(tempfile.mkdtemp(prefix="startup_"))
    lines = render(rep, density="quiet", color=False)
    assert len(lines) == 1, lines
    assert "DeepArche 9.9.9" in lines[0] and "sess-1" in lines[0], lines
    print("✅ quiet = 一行（产品/版本/会话/协议）")


def test_normal_sections_and_values():
    rep = _report(tempfile.mkdtemp(prefix="startup_"))
    out = _plain(render(rep, density="normal", color=False))
    for marker in ("RUNTIME", "SANDBOX", "WORKSPACE", "CONFIG",
                   "CAPABILITIES", "CACHE"):
        assert marker in out, f"缺分区 {marker}:\n{out}"
    for value in ("prov/model-a", "exact（pricing-a）", "code · 默认智能体",
                  "Effective request", "thinking=low",
                  "conc ≤∞ · total ≤∞", "3 registered · /tools",
                  "7 discovered", "3 · /help", "mcp-a 已连接", "my_tool",
                  "prefix byte-stable", "soft 0.5"):
        assert value in out, f"缺值 {value!r}:\n{out}"
    assert "fake_read" not in out, "normal 密度不展开工具清单"
    print("✅ normal：分区齐全 + 关键值映射（不展开全量清单）")


def test_verbose_expands_lists():
    rep = _report(tempfile.mkdtemp(prefix="startup_"))
    out = _plain(render(rep, density="verbose", color=False))
    assert "fake_read" in out and "subagent" in out, out
    assert "/help" in out and "/model" in out, out
    print("✅ verbose：工具/命令全量清单展开")


def test_color_semantics():
    rep = _report(tempfile.mkdtemp(prefix="startup_"))
    plain = "\n".join(render(rep, density="normal", color=False))
    colored = "\n".join(render(rep, density="normal", color=True))
    assert "\x1b[" not in plain, "color=False 不得含 ANSI"
    assert "\x1b[" in colored, "color=True 应有 ANSI"
    print("✅ 配色：color=False 零 ANSI / color=True 有 ANSI")


def test_wraps_long_cjk_within_width():
    long_cn = ("未检测到可用的 Docker 环境，已回落为进程级沙箱（SubprocessSandbox）。"
               "如需强隔离，请安装 Docker Desktop（Windows/WSL2）或 Docker Engine。")
    rep = StartupReport(
        header=Header("DeepArche", "9.9.9", "sess-1", "compatible"),
        sections=(Section("SANDBOX", (Row("Notice", long_cn, "warn"),)),),
    )
    lines = render(rep, density="normal", width=60, color=False)
    assert len(lines) > 3, lines
    for ln in lines:
        assert wcswidth(ln) <= 60, f"行宽溢出（{wcswidth(ln)}>60）: {ln!r}"
    joined = " ".join(ln.strip() for ln in lines[3:])
    assert "SubprocessSandbox" in joined, joined
    assert "Docker" in joined and "Engine" in joined, joined
    print("✅ 长中文按显示宽度折行（不溢出、英文词不被拆）")


def test_build_report_maps_and_splits_notices():
    with scoped_user_config(prefix="startup_home_"):
        work = Path(tempfile.mkdtemp(prefix="startup_wd_"))
        (work / ".deeparche").mkdir(parents=True, exist_ok=True)
        (work / ".deeparche" / "deeparche.toml").write_text(
            "[providers.p]\nname='p'\nbase_url='https://x.invalid/v1'\n"
            "api_key='k'\ndefault_model='m'\n", encoding="utf-8")
        notices = (
            ("[沙箱] 未检测到可用的 Docker 环境（SubprocessSandbox）", "warn"),
            ("[配置] 某引用未设置（该字段保留原样）", "warn"),
        )
        rep = _report(str(work), notices)
        out = _plain(render(rep, density="normal", color=False))
        assert "auto → subprocess" in out, out
        assert "未检测到可用的 Docker 环境" in out, out
        assert "NOTICES" in out and "某引用未设置" in out, out
        local = next(ln for ln in out.splitlines()
                     if ln.strip().startswith("local"))
        user = next(ln for ln in out.splitlines()
                    if ln.strip().startswith("user"))
        assert "effective (loaded)" in local, local
        assert "absent (not loaded)" in user, user
        assert "config ✓" in out and "permission" in out, out
    print("✅ build_startup_report：pricing/沙箱提示/CONFIG 来源/信任摘要/NOTICES")


def test_capabilities_line_uses_model_descriptor():
    """启动台 Capabilities 行来自 ModelDescriptor（声明模态 + 状态 + ctx/out）。"""
    from types import SimpleNamespace

    spec = SimpleNamespace(id="prov", base_url="https://example.invalid/v1",
                           protocol="responses")
    toml = {"models": {"full": {
        "modalities": ["text", "image", "audio", "video"],
        "context_window": 1000, "max_output_tokens": 200}}}
    rep = _report(tempfile.mkdtemp(prefix="startup_caps_"),
                  spec=spec, start_model="full", toml_config=toml)
    out = _plain(render(rep, density="normal", color=False))
    assert "Capabilities" in out, out
    assert "audio（协议阻断）" in out and "video（协议阻断）" in out, out
    assert "ctx 1000" in out and "out 200" in out, out
    assert "（协议不发送）" not in out, out
    print("✅ 启动台 Capabilities：声明模态 + 协议状态 + ctx/out")


def test_wordmark_lazy_and_width_safe():
    """wordmark：pyfiglet 生成多行；窄终端**丢弃**（不溢出）而非硬切。"""
    from deeparche.product.cli.startup import make_wordmark

    wm = make_wordmark()
    assert wm and all(isinstance(x, str) for x in wm), wm
    rep = StartupReport(
        header=Header("DeepArche", "9.9.9", "sess-1", "compatible"),
        sections=(Section("CACHE", (Row("System", "ok"),)),),
        wordmark=("X" * 200,),
    )
    lines = render(rep, density="normal", width=60, color=False)
    assert not any(ln.startswith("X") for ln in lines), \
        "超宽 wordmark 在窄终端应整块丢弃"
    print("✅ wordmark：生成非空 + 窄终端整块丢弃（不溢出）")


def test_wrap_preserves_path_separators_at_cjk_boundary():
    """A5：CJK/拉丁交界与行首分隔符不得被 tokenizer 丢弃（只修展示）。"""
    for text in ("D:\\测试\\工作目录\\tmp_all",
                 "/home/用户/工作目录/tmp_all",
                 "C:\\工作目录\\子目录\\tmp_all"):
        rep = _report(text)
        out = _plain(render(rep, density="normal", width=30, color=False))
        joined = "".join(ln.strip() for ln in out.splitlines())
        assert text in joined, (text, out)
        assert "工作目录tmp_all" not in joined, out
    print("✅ 路径分隔符：CJK 交界/行首不丢字符；WORKSPACE 渲染完整")


def main() -> None:
    setup_stdout()
    test_quiet_is_one_line()
    test_normal_sections_and_values()
    test_verbose_expands_lists()
    test_color_semantics()
    test_wraps_long_cjk_within_width()
    test_build_report_maps_and_splits_notices()
    test_capabilities_line_uses_model_descriptor()
    test_wordmark_lazy_and_width_safe()
    test_snapshot_notice_rendered()
    test_wrap_preserves_path_separators_at_cjk_boundary()
    print("\n✅ 启动台统一渲染契约 10/10 通过")


def test_snapshot_notice_rendered():
    """OUT-000236：快照降级警告在启动台 NOTICES 段可见（一次，非 traceback）。"""
    from deeparche.product.cli.startup import snapshot_unavailable_notice

    rep = _report(tempfile.mkdtemp(prefix="snap_notice_"),
                  notices=(snapshot_unavailable_notice("文件数超限"),))
    out = _plain(render(rep, density="normal", color=False))
    assert "快照不可用" in out and "会话继续" in out, out
    assert "Traceback" not in out, out
    print("✅ 启动台快照降级警告（NOTICES 段）")


if __name__ == "__main__":
    main()
