#!/usr/bin/env python3
"""E0b 当前 CLI/渠道面冻结基线（OUT-000647 / REPORT-000648）。

判据：
1. current fixture 是**静态无回归基线**：默认 L1 只做结构/冻结完整性校验
   （SHA-256 + _meta + 顶层结构 + golden 形态），不重新 capture 当前代码；
2. `current_expected_changes.json` 有稳定 schema，只登记已批准差异
   （DEC-000128），未改前不预设 approval/channel；
3. current fixture 覆盖 startup/命令/补全/展示/REPL/--task/--exec/--session/
   审批/媒体/附件/边界/续跑/成本/会话 ID/退出码 + 非 CLI fake Display 基线。

final 对比由 test-only 工具 `tests/migration/compare_cli_surface.py` 显式执行：
final capture vs current + expected_changes；同输入零差异通过，未声明差异失败，
current fixture 不更新。旧 `tests/fixtures/legacy_cli/` 保留作历史参考，
本测试不读写它。

运行：python tests/test_cli_surface_baseline.py
"""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

code_dir = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402
from deeparche.tests.migration.compare_cli_surface import (  # noqa: E402
    FIXTURE_FILES,
    JSON_FIXTURES,
    load_expected_changes,
)

TESTS_DIR = Path(__file__).resolve().parent
FIXTURES = TESTS_DIR / "fixtures" / "cli_surface"
LEGACY = TESTS_DIR / "fixtures" / "legacy_cli"

#: current fixture 规范化文本（universal newline 后）的 SHA-256。
#: current 是迁移最终无回归判据；任何字节级改动都必须在这里显式重新登记，
#: 不允许为了让迁移通过而悄悄更新。
FROZEN_SHA256 = {
    "current_startup.json":
        "01f40c25245cebe945ea21b1ed40adb564f292bb01b32068d8ec9c513b93add9",
    "current_commands.json":
        "46dabb61634765e052fa6a32b24e2e6913c01d79284ef53ffed1e8d77df35897",
    "current_behaviors.json":
        "c408ba61362a0cecdc582665431dcc684edc845c513065c284f05f00cb1eeea0",
    "current_display_golden.txt":
        "0f9d28895bad123a36542dd4983eeab774ce562f4b3ff20b30a69085634e6011",
}

FROZEN_NORMALIZED = [
    "ansi", "<SCRATCH>", "<SCRATCH_ROOT>", "<SCRATCH_NAME>",
    "<SCRATCH_ROOT_NAME>", "<WORK_RUNTIME>", "<WORKDIR>", "<HOME>",
    "<TMP>", "<CODE>", "<REPO>", "<SESSION_ID>", "<ATTACHMENT_ID>",
    "<TS>", "<ELAPSED>", "<EVENT_ID>", "<LEASE_ID>", "<GENERATION>",
    "tok/s removed",
]

EXPECTED_TOP_LEVEL = {
    "current_startup.json": {
        "_meta", "blocked", "capabilities_projection", "parameters",
        "render", "report", "startup_projection",
    },
    "current_commands.json": {
        "_meta", "completion", "local", "registry",
        "required_commands_present", "startup_commands", "startup_count",
    },
    "current_behaviors.json": {
        "_meta", "approval", "attachment", "blocked", "business_commands",
        "channel", "cli_args", "cost", "main_runs", "media", "repl",
        "unverified",
    },
}

REQUIRED_CHANGES = {
    "attachment-image-default-path",
    "attachment-media-option",
    "attachment-audio-video-default-path",
    "channel-host-harness-context",
}


def _text(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def _load(name: str) -> dict:
    return json.loads(_text(name))


def test_fixture_freeze_integrity():
    """A2/A3：fixture 结构 + 冻结完整性 + expected_changes schema。"""
    for name in FIXTURE_FILES:
        path = FIXTURES / name
        assert path.is_file(), f"current fixture 丢失：{name}"
        digest = hashlib.sha256(_text(name).encode("utf-8")).hexdigest()
        assert digest == FROZEN_SHA256[name], (
            f"current fixture 被改动：{name}\n"
            f"expected {FROZEN_SHA256[name]}\nactual   {digest}\n"
            "—— current 是迁移最终无回归判据；已批准差异应写入 "
            "current_expected_changes.json，不得改 current")

    startup = _load("current_startup.json")
    commands = _load("current_commands.json")
    behaviors = _load("current_behaviors.json")
    metas = [data["_meta"] for data in (startup, commands, behaviors)]
    assert metas[0] == metas[1] == metas[2], "三个 fixture 的 _meta 必须一致"
    meta = metas[0]
    assert meta["deterministic"] is True
    assert meta["runs_compared"] == 2
    assert meta["freeze_task"] == "OUT-000639 / REPORT-000640"
    assert meta["frozen_at"] == "2026-12-09"
    assert meta["capture_script"] == (
        "code/deeparche/tests/migration/capture_current_cli.py")
    assert meta["probe"] == (
        "code/deeparche/tests/support/current_cli_probe.py")
    assert meta["normalized"] == FROZEN_NORMALIZED, meta["normalized"]
    assert "current CLI surface" in meta["source"]
    assert meta["package_version"], "package_version 不得为空"

    for name in JSON_FIXTURES:
        assert set(_load(name)) == EXPECTED_TOP_LEVEL[name], (
            f"{name} 顶层结构漂移")

    golden = _text("current_display_golden.txt")
    assert "\x1b[" not in golden, "golden 必须无 ANSI"
    assert golden.endswith("\n"), "golden 必须以单换行结尾"
    assert golden.splitlines()[0].startswith("## density=quiet"), golden[:80]

    manifest, rules = load_expected_changes(
        FIXTURES / "current_expected_changes.json")
    assert manifest["schema"] == 1
    assert manifest["reserved"].get("approval"), "必须声明 approval 未预设"
    assert manifest["reserved"].get("channel"), "必须声明 channel 未预设"
    ids = {rule.change_id for rule in rules}
    assert REQUIRED_CHANGES <= ids, (
        f"expected_changes 缺少已批准差异：{sorted(REQUIRED_CHANGES - ids)}")
    for rule in rules:
        assert rule.source.startswith("DEC-"), (
            f"{rule.change_id} 必须引用 DEC：{rule.source}")
        assert rule.task, f"{rule.change_id} 缺少落地任务"
        if rule.fixture == "current_behaviors.json":
            if rule.pattern.startswith("approval"):
                assert False, (
                    f"{rule.change_id} 在 approval 面板影响未确定前不得预设路径："
                    f"{rule.pattern}")
            if rule.pattern.startswith("channel"):
                assert rule.change_id == "channel-host-harness-context", (
                    f"channel 路径只允许 E5 已登记的迁移差异：{rule.change_id}")
    for tool in ("capture_current_cli.py", "compare_cli_surface.py"):
        assert (TESTS_DIR / "migration" / tool).is_file(), f"缺少工具 {tool}"
    print("✅ fixture 冻结完整性（SHA-256/_meta/顶层结构/golden）+ "
          "expected_changes schema（A2/A3）")


def test_no_default_recapture():
    """A1：默认 L1 不启动 capture/子进程；final 对比只在显式工具中。"""
    source = Path(__file__).read_text(encoding="utf-8")
    banned = "sub" + "process"
    assert f"import {banned}" not in source
    assert f"from {banned}" not in source
    assert ("_run" + "_capture") not in source
    print("✅ 默认 L1 不重新 capture 当前代码（A1）")


def test_startup_surface_covered():
    """A2：startup 全字段/输出、命令/补全集合、展示 golden 覆盖。"""
    startup = _load("current_startup.json")
    commands = _load("current_commands.json")
    meta = startup["_meta"]
    assert meta["deterministic"] is True
    assert meta["runs_compared"] == 2
    assert meta["freeze_task"] == "OUT-000639 / REPORT-000640"
    assert "current CLI surface" in meta["source"]
    for token in ("<WORKDIR>", "<SESSION_ID>", "<TS>", "<ELAPSED>"):
        assert token in meta["normalized"], meta["normalized"]

    params = startup["parameters"]
    for key in (
            "version", "session_id", "exec_steps", "active_spec",
            "start_model", "pricing_source", "thinking", "thinking_effort",
            "verbose", "agent_name", "agent_desc", "subagent_configs",
            "subagent_policy", "approval_desc", "sandbox_mode", "notices",
            "work_dir", "trust_paths", "tools", "skills_count", "commands",
            "compaction", "mcp_results", "user_tools", "wordmark",
            "toml_config"):
        assert key in params, f"startup parameters 缺字段 {key}"
    assert params["pricing_source"], "startup pricing_source 不得为空"
    assert params["commands"] == commands["startup_commands"]
    assert len(params["tools"]) > 0
    assert params["compaction"]["soft"] and params["compaction"]["hard"]

    projection = startup["startup_projection"]
    for key in (
            "session_ref", "work_dir", "provider", "model", "protocol",
            "endpoint", "thinking", "thinking_effort", "context_window",
            "agent", "sandbox_mode", "sandbox_effective", "sandbox_source",
            "trust_policy", "trust", "pricing_source", "subagent_configs",
            "subagent_policy", "trust_paths", "snapshot_unavailable_reason",
            "capabilities"):
        assert key in projection, f"startup 投影缺字段 {key}"
    assert projection["session_ref"]["session_id"] == "<SESSION_ID>"
    assert projection["trust"]["trusted"] is True
    assert projection["capabilities"]["compaction"] == {
        "soft": 0.5, "hard": 0.8, "force": 0.9,
        "tail_tokens": 0, "tail_turns": 2, "max_tokens": 262144}

    report = startup["report"]
    titles = [section["title"] for section in report["sections"]]
    for expected in ("RUNTIME", "SANDBOX", "WORKSPACE", "CONFIG",
                     "CAPABILITIES", "CACHE"):
        assert expected in titles, titles
    assert report["header"]["session"] == "<SESSION_ID>"
    assert report["header"]["protocol"] == "compatible"

    golden = _text("current_display_golden.txt")
    assert "\x1b[" not in golden, "golden 必须无 ANSI"
    for marker in ("## density=quiet", "## density=normal",
                   "## density=verbose", "RUNTIME", "CONFIG",
                   "CAPABILITIES", "Compaction", "<WORKDIR>",
                   "<SESSION_ID>"):
        assert marker in golden, f"golden 缺 {marker}"
    print("✅ startup 全字段/输出 + 命令/补全集合 + 三档展示 golden（A2）")


def test_commands_and_completion_sets():
    """命令集合/补全集合同源且覆盖业务命令 + CLI 本地命令。"""
    commands = _load("current_commands.json")
    registry = commands["registry"]
    completion = commands["completion"]
    local = commands["local"]
    assert registry["canonical_count"] == completion["canonical_count"]
    assert registry["canonical_count"] == len(registry["commands"])
    assert set(registry["command_names"]) == set(completion["command_names"])
    assert set(completion["all_names"]) == set(commands["startup_commands"])
    assert commands["startup_count"] == len(completion["all_names"])
    canonical = set(registry["command_names"])
    local_names = {row["name"] for row in local["commands"]}
    assert local_names == {"/quit", "/exit", "/q", "/clear", "/display", "/t"}
    assert local_names.isdisjoint(canonical), "本地命令不得混入业务注册表"
    assert set(completion["all_names"]) == canonical | local_names
    for required in ("/help", "/cost", "/sessions", "/model", "/tools",
                     "/skills"):
        assert required in canonical, f"业务命令缺 {required}"
    for row in registry["commands"]:
        assert row["name"].startswith("/"), row
        assert row["grammar"] is not None, row["name"]
    print("✅ 命令/补全集合同源（业务 canonical + CLI 本地 6）")


def test_main_modes_and_exit_codes():
    """--task/--exec/--session + 错误路径的当前退出码与输出。"""
    behaviors = _load("current_behaviors.json")
    plan = behaviors["cli_args"]["plan_order"]
    assert [step["kind"] for step in plan["steps"]] == [
        "TaskStep", "CommandStep", "TaskStep"], plan
    assert [step["text"] for step in plan["steps"]] == [
        "first", "/cost", "second"], plan
    assert plan["exec_texts"] == ["/cost"]
    assert plan["has_task"] is True and plan["has_exec"] is True
    assert "--task 不能为空" in behaviors["cli_args"]["empty_task"]["result"]
    assert "精确会话 ID" in \
        behaviors["cli_args"]["whitespace_session"]["result"]
    assert behaviors["cli_args"]["removed_config_flag"]["code"] == 2
    assert "unrecognized arguments: --model" in \
        behaviors["cli_args"]["removed_config_flag"]["stderr"]
    assert behaviors["cli_args"]["task_exempts_removed_flag_token"]["code"] == 0

    runs = behaviors["main_runs"]
    expected_codes = {
        "help": 0, "version": 0, "task_success": 0, "exec_cost": 0,
        "exec_local_rejected": 2, "exec_unknown": 2, "empty_task": 2,
        "session_missing": 2, "removed_flag": 2, "trust_refused": 3,
        "channel_task_rejected": 2,
    }
    assert {name: run["code"] for name, run in runs.items()} == expected_codes
    success = runs["task_success"]["stdout"]
    assert "capture-ok" in success, success
    assert "会话已保存: <SESSION_ID>" in success, success
    assert "本轮消耗" in success and "输入 Token" in success, success
    assert "exec /cost" in runs["exec_cost"]["stdout"]
    assert runs["exec_cost"]["stdout"].count("成本统计") == 1
    assert "展示层本地命令不支持 --exec: /quit" in \
        runs["exec_local_rejected"]["stdout"]
    assert "未知命令（--exec）" in runs["exec_unknown"]["stdout"]
    assert "会话不存在" in runs["session_missing"]["stderr"]
    assert "未登记工作区，拒绝启动" in runs["trust_refused"]["stdout"]
    assert "非 CLI 渠道不支持" in runs["channel_task_rejected"]["stderr"]
    assert "usage: deeparche" in runs["help"]["stdout"]
    assert "--channel {cli,demo}" in runs["help"]["stdout"]
    assert runs["version"]["stdout"].strip().startswith("deeparche ")
    print("✅ --task/--exec/--session 与退出码 0/2/3（真实 main 路径）")


def test_repl_and_runtime_behaviors():
    """REPL 普通回合/本地命令/退出/中断/续跑/边界/成本基线。"""
    behaviors = _load("current_behaviors.json")
    repl = behaviors["repl"]
    ordinary = repl["ordinary_turn"]["output"]
    assert "capture-ok" in ordinary, ordinary
    assert "本轮消耗" in ordinary
    assert "会话已保存: <SESSION_ID>" in ordinary, ordinary
    assert "再见" in ordinary, ordinary
    assert repl["quit"]["prompt_calls"] == 1
    assert repl["quit"]["close_calls"] == 1
    assert "再见" in repl["quit"]["output"]
    assert repl["force_exit"]["prompt_calls"] == 1
    assert repl["force_exit"]["turn_calls"] == ["hello"]
    cont = repl["continuation"]
    assert cont["returned"] == "CAPTURE-NEXT"
    assert cont["slept"] is True
    assert cont["removed"] == ["in-cont"]
    assert "⏱" in cont["output"] and "后继续" in cont["output"]
    assert "background result ready" in repl["boundary"]["output"]
    assert "tools reloaded" in repl["boundary"]["output"]
    local = repl["local_commands"]
    assert "当前模式: normal" in local["display_status"]["output"]
    assert "显示模式: verbose" in local["display_verbose"]["output"]
    assert "未知显示模式: bogus" in local["display_invalid"]["output"]
    assert "工具结果 (file_read)" in local["transcript_last"]["output"]
    assert "所有输出 (1 条)" in local["transcript_all"]["output"]
    assert local["transcript_shortcut"]["returned"] == "handled"

    business = behaviors["business_commands"]
    assert "成本统计" in business["cost"]["output"]
    assert "未知命令" in business["unknown"]["output"]
    assert behaviors["cost"]["summary"]
    assert behaviors["cost"]["report"]["entries"], "成本报告条目不空"
    print("✅ REPL 普通回合/本地命令/退出/续跑/边界/成本基线")


def test_approval_media_attachment_baseline():
    """审批面板/非 TTY 决策；媒体 Part；附件 current auto media 语义。"""
    behaviors = _load("current_behaviors.json")
    approval = behaviors["approval"]
    plans = approval["presenter_plans"]
    assert plans["auto_non_tty"]["plan"]["effective"] == "bus"
    assert "非 TTY" in plans["auto_non_tty"]["describe"]
    assert plans["explicit_local_non_tty"]["local_unavailable"]
    assert plans["explicit_bus_tty"]["plan"]["effective"] == "bus"
    panel = approval["panel_output"]
    for marker in ("── 安全审批", "工具：file_read", "参数：",
                   "风险：", "原因：", "简述："):
        assert marker in panel, panel
    assert approval["non_tty_dialog"]["decision"] == "deny"
    assert "非交互环境：已拒绝" in approval["non_tty_dialog"]["output"]
    assert approval["format_args"]["command_dict"] == "command: git status"

    media = behaviors["media"]["direct_parts"]
    assert media["multimodal"][0]["has_media_base64"] is True
    assert media["multimodal"][0]["mime_type"] == "image/png"
    assert media["text_only"][0]["has_media_base64"] is False
    assert media["text_only"][0]["media_path"].endswith("probe.png")
    assert media["url"][0]["has_media_url"] is True
    paste = behaviors["media"]["paste_markers"]
    assert paste["cleaned_text"] == " describe"
    assert paste["parts"][0]["has_media_base64"] is True

    attachment = behaviors["attachment"]
    sigs = attachment["public_signatures"]
    for name in ("submit", "stream", "run"):
        assert sigs[name]["has_attachment_media"] is False, name
    refs = attachment["refs"]
    assert [row["media_type"] for row in refs] == ["image/png", "text/plain"]
    assert {row["status"] for row in refs} == {"ready"}
    assert attachment["storage_before_turn"]["unbound"] == 2
    assert attachment["storage_before_turn"]["bound"] == 0
    assert attachment["storage_after_turn"]["bound"] == 2
    assert attachment["storage_after_turn"]["unbound"] == 0
    assert "done" in attachment["turn_events"]
    message = attachment["last_user_message"]
    assert message["role"] == "user"
    blocks = message["content"]
    text_block = next(item for item in blocks if item["type"] == "text")
    media_block = next(item for item in blocks if item["type"] == "media")
    assert "[上传附件 2]" in text_block["text"]
    assert "note.txt" in text_block["text"]
    assert media_block["mime_type"] == "image/png"
    assert media_block["media_base64"] == "<MEDIA_BASE64>"
    assert "DEC-000128" in attachment["current_behavior"][
        "attachment_media_argument"]
    print("✅ 审批面板/非 TTY 拒绝 + 媒体 Part + 附件 current auto media 语义")


def test_non_cli_channel_fake_display_baseline():
    """非 CLI 渠道 fake Display 启停 + channel tools 安装/卸载/回滚基线。"""
    behaviors = _load("current_behaviors.json")
    channel = behaviors["channel"]
    launcher = channel["launcher"]
    activate = launcher["after_activate"]
    stop = launcher["after_stop"]
    assert activate["display_events"] == ["init", "start"]
    assert stop["display_events"] == ["init", "start", "stop"]
    assert activate["api_calls"][0]["action"] == "install"
    assert activate["api_calls"][0]["name"] == "demo"
    assert stop["api_calls"][-1]["action"] == "uninstall"
    assert stop["active"] == []
    context = activate["context"]
    assert context["descriptor"] == "demo"
    assert context["source"] == "demo"
    assert context["approval_presenter"] == "local"
    assert context["capabilities"]["roles"] == ["controller"]
    assert context["api_has_install_channel_tools"] is True

    host = channel["host"]
    assert host["return_code"] == 0
    assert host["runtime_closed"] is True
    assert [call["action"] for call in host["runtime_calls"]] == [
        "install", "uninstall", "close"]
    assert host["display_events"] == [
        "init", "start", "host_stop_registered", "stop"]
    assert "stopped reason=ui" in host["stdout"]
    assert launcher["after_activate"]["api_calls"][0]["root_path"].endswith(
        "tools\\probe")
    # Display 自身事件流只有生命周期；install/uninstall 只在 API/runtime 记录。
    assert all("install" not in event and "uninstall" not in event
               for event in host["display_events"])
    print("✅ 非 CLI fake Display 启停 + channel tools install/uninstall（H2）")


def test_legacy_fixture_preserved_as_history():
    """旧 legacy_cli fixture 保留（不被 current 覆盖）。"""
    for name in ("startup.json", "commands.json", "runtime.json",
                 "behaviors.json", "startup.golden.txt"):
        assert (LEGACY / name).is_file(), f"legacy fixture 丢失：{name}"
    legacy = json.loads((LEGACY / "startup.json").read_text(encoding="utf-8"))
    assert "legacy_commit" in legacy.get("_meta", {}), "legacy 保留历史来源"
    print("✅ legacy_cli fixture 保留作历史参考（不覆盖）")


def main() -> None:
    setup_stdout()
    tests = [
        test_fixture_freeze_integrity,
        test_no_default_recapture,
        test_startup_surface_covered,
        test_commands_and_completion_sets,
        test_main_modes_and_exit_codes,
        test_repl_and_runtime_behaviors,
        test_approval_media_attachment_baseline,
        test_non_cli_channel_fake_display_baseline,
        test_legacy_fixture_preserved_as_history,
    ]
    failed = 0
    for fn in tests:
        try:
            fn()
        except Exception as exc:  # noqa: BLE001
            failed += 1
            import traceback
            print(f"❌ {fn.__name__} 失败: {exc}")
            traceback.print_exc()
    if failed:
        print(f"\nCLI surface 基线: {len(tests) - failed}/{len(tests)} 通过，"
              f"{failed} 失败")
        sys.exit(1)
    print(f"\nCLI surface 基线全部通过 ✅（{len(tests)} 项）")


if __name__ == "__main__":
    main()
