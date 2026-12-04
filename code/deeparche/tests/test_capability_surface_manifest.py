#!/usr/bin/env python3
"""0.50.0 P4：能力面清单守卫（DEC-000101）。

锁定语义：
- 实际能力面 == 清单 -> PASS；
- 清单在同提交更新（旧清单 -> 新清单有 diff）且实际 == 清单 -> 声明变更
  （通过，但仍需审阅清单 diff）；
- 实际变化、清单未更新 -> 未声明漂移 FAIL；
- 清单有条目、实际不存在 -> 基线过期 FAIL；
- 生成器默认只读（无 auto-update）；只有显式 --write 才落盘。

本文件不写 `.reviewer/`、不自动提交清单；运行时清单是唯一期望基线，
数量仅作派生诊断（断言使用集合/结构，不硬编码 47/75/9/43）。
"""

import copy
import json
import sys
import tempfile
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402,F401
from deeparche.scripts import capability_surface as CS  # noqa: E402


def _manifest() -> dict:
    return copy.deepcopy(CS.load_manifest(CS.MANIFEST_PATH))


def _with_tool(surface: dict, name: str) -> dict:
    updated = copy.deepcopy(surface)
    updated["tools"][name] = {
        "source": "probe:declared",
        "scope": "global",
        "risk": "low",
        "capabilities": ["read_only"],
    }
    updated["scenarios"]["code"]["tools"].append(name)
    updated["scenarios"]["code"]["tools"].sort()
    return updated


def _different_risk(current: str) -> str:
    return "high" if current != "high" else "low"


def _codes(report: CS.Report) -> set[str]:
    return {item.code for item in report.errors}


def _has(report: CS.Report, code: str, *, name: str | None = None,
         change: str | None = None) -> bool:
    for item in report.errors:
        if item.code != code:
            continue
        if name is not None and item.name != name:
            continue
        if change is not None and item.change != change:
            continue
        return True
    return False


def test_manifest_matches_live_surface_and_covers_layers():
    """实际 == 清单：default/code/ask/plan/reviewer + definition/MCP/local。"""
    actual = CS.collect_surface()
    expected = _manifest()
    report = CS.evaluate(actual, expected,
                         previous=CS.head_manifest(CS.MANIFEST_PATH))
    assert not report.errors, report.describe()
    assert report.status in ("PASS", "DECLARED"), report.describe()

    # 场景覆盖：基线恰好包含默认场景集（schema 另保留 subagent/custom）。
    assert set(expected["scenarios"]) == set(CS.DEFAULT_SCENARIOS), \
        sorted(expected["scenarios"])
    assert set(expected["scenarios"]) <= set(CS.KNOWN_SCENARIOS)
    # 分层覆盖：definition / always_on / local / mcp（按结构断言，不按数量）。
    assert expected["definition"]["tools"]
    assert expected["definition"]["commands"]
    assert expected["always_on"]["commands"]
    assert expected["local"]["commands"]
    assert expected["mcp"]["management"]
    assert "browser" in expected["mcp"]["servers"]
    browser = expected["mcp"]["servers"]["browser"]
    assert browser.get("optional") is True, browser
    assert browser.get("environment"), browser
    # 元数据完备：每个集合条目都有 metadata；本地命令不混入模型命令面。
    tool_meta = set(expected["tools"])
    command_meta = set(expected["commands"])
    assert set(expected["definition"]["tools"]) <= tool_meta
    assert set(expected["mcp"]["management"]) <= tool_meta
    for scenario, surface in expected["scenarios"].items():
        assert set(surface["tools"]) <= tool_meta, scenario
        assert set(surface["commands"]) <= command_meta, scenario
    assert set(expected["always_on"]["commands"]) <= command_meta
    assert not (set(expected["local"]["commands"]) & command_meta)

    counts = ", ".join(
        f"{name} {len(surface['tools'])}/{len(surface['commands'])}"
        for name, surface in sorted(expected["scenarios"].items()))
    print(f"✅ 能力面清单 == 实际（definition "
          f"{len(expected['definition']['tools'])}/"
          f"{len(expected['definition']['commands'])}；{counts}；"
          f"always_on {len(expected['always_on']['commands'])}；"
          f"local {len(expected['local']['commands'])}；"
          f"MCP 管理 {len(expected['mcp']['management'])}）")


def test_declared_changes_pass_with_diff():
    """清单同提交更新：新增/删除/字段/策略变化 -> DECLARED（PASS + diff）。"""
    base = _manifest()

    # 新增
    added = _with_tool(base, "__declared_probe_tool__")
    report = CS.evaluate(added, added, previous=base)
    assert report.status == "DECLARED", report.describe()
    assert any(item.change == "added"
               and item.name == "__declared_probe_tool__"
               for item in report.changes), report.describe()

    # 删除（只从 code 场景移除；其他场景仍引用 ⇒ 元数据不成为孤儿）
    removed = copy.deepcopy(base)
    removed["scenarios"]["code"]["tools"].remove("mcp_list")
    report = CS.evaluate(removed, removed, previous=base)
    assert report.status == "DECLARED", report.describe()
    assert any(item.change == "removed" and item.name == "mcp_list"
               for item in report.changes), report.describe()

    # 工具字段变化
    shaped = copy.deepcopy(base)
    shaped["tools"]["file_read"]["risk"] = _different_risk(
        shaped["tools"]["file_read"]["risk"])
    report = CS.evaluate(shaped, shaped, previous=base)
    assert report.status == "DECLARED", report.describe()
    assert any(item.change == "changed" and item.name == "file_read"
               for item in report.changes), report.describe()

    # 命令字段变化
    command_changed = copy.deepcopy(base)
    command_changed["commands"]["/goal"]["layer"] = "always_on"
    report = CS.evaluate(command_changed, command_changed, previous=base)
    assert report.status == "DECLARED", report.describe()
    assert any(item.change == "changed" and item.name == "/goal"
               for item in report.changes), report.describe()

    # 策略变化
    policy_changed = copy.deepcopy(base)
    policy_changed["scenarios"]["code"]["policy"]["exclude_tools"].append(
        "__probe_policy_tool__")
    report = CS.evaluate(policy_changed, policy_changed, previous=base)
    assert report.status == "DECLARED", report.describe()
    assert any(item.kind == "policy" for item in report.changes), \
        report.describe()
    print("✅ 声明变更（新增/删除/工具字段/命令字段/策略）PASS 并输出 diff")


def test_undeclared_drift_fails():
    """实际变化、清单未更新 -> FAIL（新增/删除/字段/策略/MCP）。"""
    base = _manifest()

    added = _with_tool(base, "__undeclared_probe_tool__")
    report = CS.evaluate(added, base)
    assert report.status == "FAIL", report.describe()
    assert _has(report, "UNDECLARED_TOOL_ADDED",
                name="__undeclared_probe_tool__", change="added"), \
        report.describe()

    removed = copy.deepcopy(base)
    removed["scenarios"]["code"]["tools"].remove("mcp_list")
    report = CS.evaluate(removed, base)
    assert report.status == "FAIL", report.describe()
    assert _has(report, "UNDECLARED_TOOL_REMOVED",
                name="mcp_list", change="removed"), report.describe()
    assert any(item.stale for item in report.errors
               if item.name == "mcp_list"), "删除必须标基线过期"

    shaped = copy.deepcopy(base)
    shaped["tools"]["file_read"]["risk"] = _different_risk(
        shaped["tools"]["file_read"]["risk"])
    report = CS.evaluate(shaped, base)
    assert _has(report, "UNDECLARED_TOOL_SHAPE_CHANGED",
                name="file_read", change="changed"), report.describe()

    command_added = copy.deepcopy(base)
    command_added["commands"]["/__probe_cmd__"] = {
        "source": "probe:declared", "layer": "always_on"}
    command_added["scenarios"]["code"]["commands"].append("/__probe_cmd__")
    command_added["scenarios"]["code"]["commands"].sort()
    report = CS.evaluate(command_added, base)
    assert _has(report, "UNDECLARED_COMMAND_ADDED",
                name="/__probe_cmd__", change="added"), report.describe()

    command_removed = copy.deepcopy(base)
    command_removed["scenarios"]["code"]["commands"].remove("/mcp")
    report = CS.evaluate(command_removed, base)
    assert _has(report, "UNDECLARED_COMMAND_REMOVED",
                name="/mcp", change="removed"), report.describe()

    command_shaped = copy.deepcopy(base)
    command_shaped["commands"]["/goal"]["source"] = "probe:changed"
    report = CS.evaluate(command_shaped, base)
    assert _has(report, "UNDECLARED_COMMAND_CHANGED",
                name="/goal", change="changed"), report.describe()

    policy = copy.deepcopy(base)
    policy["scenarios"]["code"]["denied_packages"].append("builtin:probe")
    report = CS.evaluate(policy, base)
    assert "UNDECLARED_POLICY_CHANGED" in _codes(report), report.describe()

    server = copy.deepcopy(base)
    server["mcp"]["servers"]["__probe_server__"] = {
        "tools": [], "optional": False, "environment": ""}
    report = CS.evaluate(server, base)
    assert _has(report, "UNDECLARED_MCP_SERVER_ADDED",
                name="__probe_server__", change="added"), report.describe()

    base_mcp = copy.deepcopy(base)
    base_mcp["mcp"]["servers"]["__probe_server__"] = {
        "tools": ["mcp__probe_server__ping"], "optional": False,
        "environment": ""}
    actual_mcp = copy.deepcopy(base_mcp)
    actual_mcp["mcp"]["servers"]["__probe_server__"]["tools"].append(
        "mcp__probe_server__pong")
    report = CS.evaluate(actual_mcp, base_mcp)
    assert _has(report, "UNDECLARED_MCP_TOOL_CHANGED",
                name="mcp__probe_server__pong", change="added"), \
        report.describe()

    management = copy.deepcopy(base)
    management["mcp"]["management"].remove("mcp_list")
    report = CS.evaluate(management, base)
    assert "UNDECLARED_COMMAND_REMOVED" in _codes(report), report.describe()
    print("✅ 未声明漂移（工具/命令/字段/策略/MCP）全部 FAIL")


def test_stale_baseline_fails():
    """清单有条目、实际不存在 -> FAIL（工具/非 optional server/孤儿元数据）。"""
    base = _manifest()
    actual = copy.deepcopy(base)
    actual["scenarios"]["code"]["tools"].remove("mcp_list")
    report = CS.evaluate(actual, base)
    assert _has(report, "UNDECLARED_TOOL_REMOVED", name="mcp_list"), \
        report.describe()
    assert any(item.stale for item in report.errors
               if item.name == "mcp_list"), report.describe()

    expected = copy.deepcopy(base)
    expected["mcp"]["servers"]["__probe_server__"] = {
        "tools": [], "optional": False, "environment": ""}
    report = CS.evaluate(base, expected)
    assert _has(report, "STALE_BASELINE", name="__probe_server__"), \
        report.describe()

    expected = copy.deepcopy(base)
    expected["tools"]["__ghost_tool__"] = {
        "source": "probe:ghost", "scope": "global", "risk": "low",
        "capabilities": []}
    report = CS.evaluate(base, expected)
    assert _has(report, "STALE_BASELINE", name="__ghost_tool__"), \
        report.describe()
    print("✅ 基线过期（工具/非 optional server/孤儿元数据）全部 FAIL")


def test_mcp_optional_environment_semantics():
    """外部 MCP server：optional/environment；未声明工具集时不把动态工具当恒真。"""
    base = _manifest()
    actual = copy.deepcopy(base)
    actual["mcp"]["servers"]["browser"] = {
        "tools": ["mcp__browser__navigate"],
        "optional": True,
        "environment": base["mcp"]["servers"]["browser"]["environment"],
    }
    report = CS.evaluate(actual, base)
    assert not report.errors, report.describe()

    declared = copy.deepcopy(base)
    declared["mcp"]["servers"]["browser"]["tools"] = [
        "mcp__browser__navigate"]
    report = CS.evaluate(actual, declared)
    assert not report.errors, report.describe()

    actual["mcp"]["servers"]["browser"]["tools"].append(
        "mcp__browser__click")
    report = CS.evaluate(actual, declared)
    assert _has(report, "UNDECLARED_MCP_TOOL_CHANGED",
                name="mcp__browser__click"), report.describe()
    print("✅ 外部 MCP server：optional/environment 分流；声明后按 server 集合比较")


def test_generator_requires_explicit_write():
    """生成器默认只读：无 auto-update；--write 显式落盘且保留 optional server。"""
    base = _manifest()
    with tempfile.TemporaryDirectory(prefix="cap_manifest_") as tmp:
        path = Path(tmp) / "capability_surface_manifest.json"
        path.write_text(
            json.dumps(base, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8")
        before = path.read_bytes()

        # 默认只读：实际 == 清单 -> PASS，文件字节不变。
        rc = CS.main(["--manifest", str(path)], surface=base)
        assert rc == 0, rc
        assert path.read_bytes() == before, "默认运行不得写清单"

        # 未声明漂移 -> FAIL，且仍不得写清单（无 auto-update）。
        drifted = _with_tool(base, "__drift_probe_tool__")
        rc = CS.main(["--manifest", str(path)], surface=drifted)
        assert rc == 1, rc
        assert path.read_bytes() == before, "漂移时禁止自动改清单"

        # 显式 --write 才落盘；保留清单中 optional 外部 server 声明。
        rc = CS.main(["--manifest", str(path), "--write"], surface=drifted)
        assert rc == 0, rc
        written = json.loads(path.read_text(encoding="utf-8"))
        assert "__drift_probe_tool__" in written["scenarios"]["code"]["tools"]
        assert written["mcp"]["servers"]["browser"]["optional"] is True
        assert written["mcp"]["servers"]["browser"]["environment"]

        rc = CS.main(["--manifest", str(path)], surface=drifted)
        assert rc == 0, rc
    print("✅ 生成器默认只读（无 auto-update）；--write 显式落盘")


def _tests():
    return [
        test_manifest_matches_live_surface_and_covers_layers,
        test_declared_changes_pass_with_diff,
        test_undeclared_drift_fails,
        test_stale_baseline_fails,
        test_mcp_optional_environment_semantics,
        test_generator_requires_explicit_write,
    ]


if __name__ == "__main__":
    failed = 0
    for fn in _tests():
        try:
            fn()
        except Exception as exc:  # noqa: BLE001
            failed += 1
            import traceback
            print(f"❌ {fn.__name__} 失败: {exc}")
            traceback.print_exc()
    if failed:
        print(f"\n能力面清单守卫: {len(_tests()) - failed}/"
              f"{len(_tests())} 通过，{failed} 失败")
        sys.exit(1)
    print(f"\n能力面清单守卫全部通过 ✅（{len(_tests())} 项）")
