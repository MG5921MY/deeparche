"""shell 手册三层方案测试——system 注入（空悬修复）/工具注册/描述引导。"""

import sys
import tempfile
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._test_bootstrap import setup_stdout  # 任务E单源


def test_system_injects_shell_notes_and_recommended():
    """层1：system 注入 shell_notes + recommended_tools（修复空悬，缓存安全）。"""
    from deeparche.orch.bootstrap import build_agent

    work = tempfile.mkdtemp(prefix="test_shell_")
    c = build_agent(api_key="sk-test", base_url="https://x/v1", model="m",
                    work_dir=work)
    sys_msg = c.session.system_message
    # shell_notes 注入（按探测到的 shell 类型——cmd/pwsh/unix 任一）
    assert "&&" in sys_msg or "chain" in sys_msg, "shell_notes 应注入"
    # 推荐工具注入（rg/fd/jq/git 探测结果驱动）
    assert any(k in sys_msg for k in ("rg", "jq", "git", "fd")), "recommended_tools 应注入"


def test_system_byte_stable_within_session():
    """层1：system 会话内字节稳定（缓存安全核心）。"""
    from deeparche.orch.bootstrap import build_agent

    work = tempfile.mkdtemp(prefix="test_shell_")
    c = build_agent(api_key="sk-test", base_url="https://x/v1", model="m", work_dir=work)
    s1 = c.session.system_message
    s2 = c.session.system_message
    assert s1 == s2, "system 消息必须字节级稳定（前缀缓存依赖）"


def test_shell_manual_registered_and_content():
    """层3：shell_manual 工具注册 + 手册内容（三端互通优先 + 各端细节）。"""
    from deeparche.core.tools import ToolRegistry
    from deeparche.builtin.shell_manual import register_shell_manual, SHELL_MANUAL, shell_manual

    registry = ToolRegistry()
    register_shell_manual(registry)
    tool = registry._tools.get("shell_manual")
    assert tool is not None, "shell_manual 应注册"
    desc = tool.description
    assert "三端互通" in desc and "PowerShell" in desc
    assert "不确定命令" in desc, "描述应引导按需阅读"

    # 执行返回手册全文（2026-10-19：超时值由单源渲染 ⇒ 不再逐字等于模板）
    result = shell_manual()
    from deeparche.builtin.limits import ToolLimits
    _to = str(int(ToolLimits().shell_default_timeout_s))
    assert result == SHELL_MANUAL.replace("{shell_timeout}", _to), \
        "手册应 = 模板按 ToolLimits 单源渲染"
    assert f"默认超时 {_to} 秒" in result, result[-300:]
    assert "{shell_timeout}" not in result, "占位符必须被渲染"
    # 内容结构：任务决策表（优先）+ 三端互通 + 各端细节（极端场景覆盖）
    assert "任务 → 推荐命令（决策表" in result
    assert "Get-ChildItem -Recurse" in result and "tree" in result
    assert "三端互通命令表（优先）" in result
    assert "PowerShell（7+）" in result and "cmd.exe" in result and "Unix/macOS" in result
    assert "rg" in result and "findstr" in result and "grep" in result


def test_shell_execute_description_guidance():
    """层2：shell_execute 描述含核心引导（专用工具优先 + rg + 手册提示）。"""
    from deeparche.core.tools import ToolRegistry
    from deeparche.builtin.shell_tool import register_shell_tool

    registry = ToolRegistry()
    register_shell_tool(registry, ".")
    desc = registry._tools["shell_execute"].description
    assert "file_read" in desc and "repo_map" in desc, "应引导专用工具优先"
    assert "rg" in desc, "应推荐 rg"
    assert "shell_manual" in desc, "应提示按需读手册"


def test_shell_detect_pwsh_priority():
    """shell 探测策略（对齐 Kilo）：pwsh 优先统一，cmd 兜底。"""
    from unittest.mock import patch
    from deeparche.core import environment

    with patch("deeparche.core.environment.shutil.which", side_effect=lambda name: {
        "pwsh": "C:/pwsh/pwsh.exe",
        "powershell": None,
        "git": None,
    }.get(name)), patch("deeparche.core.environment.platform.system", return_value="Windows"):
        assert environment.detect_shell_name() == "pwsh"

    with patch("deeparche.core.environment.shutil.which", side_effect=lambda name: {
        "pwsh": None,
        "powershell": "C:/windows/powershell.exe",
        "git": None,
    }.get(name)), patch("deeparche.core.environment.platform.system", return_value="Windows"):
        assert environment.detect_shell_name() == "powershell"

    with patch("deeparche.core.environment.shutil.which", return_value=None), \
            patch("deeparche.core.environment.platform.system", return_value="Windows"), \
            patch.dict("os.environ", {"COMSPEC": "cmd"}, clear=False):
        assert environment.detect_shell_name() == "cmd"  # 兜底


def test_shell_command_args_explicit():
    """显式执行参数（无 shell=True）：pwsh UTF-8 注入 / cmd /c / bash -c。"""
    from deeparche.core.environment import shell_command_args

    args = shell_command_args("Get-ChildItem -Name", "pwsh")
    assert args[0] == "pwsh"
    assert "-Command" in args
    assert "UTF8Encoding" in args[-1], "pwsh 应注入 UTF-8 编码设置"
    assert args[-1].endswith("\nGet-ChildItem -Name")

    assert shell_command_args("dir /b", "cmd") == ["cmd", "/c", "dir /b"]
    assert shell_command_args("ls", "bash") == ["bash", "-c", "ls"]

    # 默认 shell 探测驱动（本机 pwsh 存在 → 构建 pwsh 参数）
    args_default = shell_command_args("echo hi")
    assert "-Command" in args_default or args_default[0] in ("cmd", "bash", "sh", "zsh")


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    for fn in fns:
        fn()
        print(f"PASS: {fn.__name__}")
    print(f"全部 {len(fns)} 项测试通过")
