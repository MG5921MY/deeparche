#!/usr/bin/env python3
"""批1 契约守卫：CONTRACT/integration 服务面条目 ↔ 代码一致（文档可被测试引用）。

设计（用户要求：文档必须可被测试引用，禁止文档↔API 漂移）：
1. 文档 fenced ```python 块中的 `deeparche.*` 导入语句逐条真实解析（符号存在）；
2. CONTRACT《服务面细则》声明的 ProductRuntime 成员/签名存在；
3. 事件类型常量与文档列表一字不差（含 tool_result_rewrite）；
4. 命令桥范围：业务命令清单 + /tools 在注册表；/exit 不在；
5. 服务面最小真实可用性（Mock LLM）：run/stream/execute_command/close/session；
6. 第一方 import 基线：CLI→orch 只减不增（新增仅 display allowlist）；
   CLI→api 允许增长；API/ orch 反向依赖为零。

运行：python tests/test_api_contract.py
"""

import ast
import contextlib
import inspect
import os
import re
import shutil
import sys
import tempfile
from collections import Counter
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._config_fixture import write_config
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402,F401

CONTRACT = code_dir / "deeparche" / "CONTRACT.md"
INTEGRATION = code_dir / "deeparche" / "docs" / "integration.md"
PRODUCT_ROOT = code_dir / "deeparche" / "product"

DOC_EVENTS = ["reasoning", "reasoning_end", "text", "tool_call", "tool_result",
              "tool_result_rewrite", "confirm_request", "compaction", "done",
              "error", "warn"]
BUSINESS_COMMANDS = [
    "/agent", "/approval", "/auth",
    "/cancel", "/cd", "/checkpoint", "/checkpoints", "/cleanup", "/compact",
    "/config",
    "/cost", "/cost-display", "/decide", "/diff", "/fork", "/help",
    "/max-turns", "/model", "/name", "/new", "/pending", "/provider", "/pwd",
    "/reload", "/revert", "/sandbox", "/save", "/sessions",
    "/thinking", "/verbose", "/workspace",
]
CAPABILITY_COMMANDS = ["/tools", "/skills", "/persistent", "/mcp",
                       "/subagent-cancel", "/goal"]

# 第一方 import 基线（OUT-000141）：
# 允许减少，不允许新增/换名后静默出现。每项 = (file, module, names) -> 次数。
# 记录的是 import 语句，不是符号数；同一语句在多个作用域出现时保留次数。
CLI_ORCH_BASELINE = Counter({
    ('cli/approval_ui.py', 'deeparche.product.orch', ('approval_presenters as _presenters',)): 2,
    ('cli/approval_ui.py', 'deeparche.product.orch.approval_api', ('APPROVE', 'DENY', 'KIND_COMMAND', 'ApprovalRequest')): 1,
    ('cli/approval_ui.py', 'deeparche.product.orch.approval_api', ('APPROVE', 'KIND_COMMAND')): 1,
    ('cli/approval_ui.py', 'deeparche.product.orch.approval_api', ('DENY', 'KIND_COMMAND')): 1,
    ('cli/approval_ui.py', 'deeparche.product.orch.approval_api', ('KIND_TOOL',)): 2,
    ('cli/approval_ui.py', 'deeparche.product.orch.approval_api', ('KIND_TOOL', 'ApprovalRequest')): 1,
    ('cli/approval_ui.py', 'deeparche.product.orch.approval_command', ('render_request_lines',)): 3,
    ('cli/approval_ui.py', 'deeparche.product.orch.approval_relay', ('audit_approver_for',)): 1,
    ('cli/approval_ui.py', 'deeparche.product.orch.approval_pending', ('audit_decision',)): 2,
    ('cli/approval_ui.py', 'deeparche.product.orch.approval_pending', ('audit_decision', 'build_request', 'normalize_decision', 'publish_request', 'wait_request')): 1,
    ('cli/approval_ui.py', 'deeparche.product.orch.approval_pending', ('run_pending_tick',)): 1,
    ('cli/approval_ui.py', 'deeparche.product.orch.config', ('resolve_work_dir',)): 2,
    ('cli/approval_ui.py', 'deeparche.product.orch.tool_risk', ('risk_line',)): 1,
    ('cli/auth.py', 'deeparche.product.orch.actions.config', ('init_config',)): 1,
    ('cli/auth.py', 'deeparche.product.orch.approval', ('log_auth',)): 1,
    ('cli/auth.py', 'deeparche.product.orch.config', ('BootstrapTargetError', 'describe_bootstrap_target', 'resolve_bootstrap_target', 'resolve_config_source')): 1,
    ('cli/auth.py', 'deeparche.product.orch.config', ('config_filename', 'local_config_dir_name', 'user_config_dir')): 1,
    ('cli/auth.py', 'deeparche.product.orch.config', ('resolve_config_source',)): 1,
    ('cli/auth.py', 'deeparche.product.orch.config_manager', ('ConfigManager',)): 1,
    ('cli/auth.py', 'deeparche.product.orch.config_write', ('atomic_write_text',)): 1,
    ('cli/auth.py', 'deeparche.product.orch.env', ('write_env_text',)): 1,
    ('cli/banner.py', 'deeparche.product.orch.checkpoint', ('parse_tool_arguments',)): 1,
    ('cli/banner.py', 'deeparche.product.orch.system_notice', ('unwrap',)): 1,
    ('cli/banner.py', 'deeparche.product.orch.workspaces', ('render_trust_display',)): 1,
    ('cli/consume.py', 'deeparche.product.orch.channel', ('LoopPort',)): 1,
    ('cli/consume.py', 'deeparche.product.orch.checkpoint', ('append_compaction_summary',)): 1,
    ('cli/consume.py', 'deeparche.product.orch.internal_events', ('queue',)): 1,
    ('cli/input_stack.py', 'deeparche.product.orch.actions', ('fmt_session_time',)): 1,
    ('cli/input_stack.py', 'deeparche.product.orch.command_args', ('resolve_args',)): 1,
    ('cli/main.py', 'deeparche.product.orch', ('approval_presenters as _presenters',)): 1,
    ('cli/main.py', 'deeparche.product.orch.actions.config', ('init_config',)): 1,
    ('cli/main.py', 'deeparche.product.orch.app', ('_resolve_providers_and_model', '_apply_model_level_config', '_make_register_builtin_tools', '_discover_start_preset')): 1,
    ('cli/main.py', 'deeparche.product.orch.app', ('register_subagent_tool', '_register_skill_tools', 'make_skill_manager', 'make_mcp_manager', 'load_global_hooks', '_load_user_tool_registrars')): 1,
    ('cli/main.py', 'deeparche.product.orch.approval', ('audited_decision',)): 1,
    ('cli/main.py', 'deeparche.product.orch.assembly', ('AssemblyConfig', 'assemble_session')): 1,
    ('cli/main.py', 'deeparche.product.orch.channel', ('ChannelHost',)): 1,
    ('cli/main.py', 'deeparche.product.orch.config', ('BootstrapTargetError', 'RuntimeConfig', 'SessionConfig', 'SessionOverrides', 'describe_bootstrap_target', 'load_config', 'resolve_bootstrap_target', 'resolve_config_source', 'resolve_session_config', 'resolve_work_dir')): 1,
    ('cli/main.py', 'deeparche.product.orch.config', ('describe_config_sources',)): 1,
    ('cli/main.py', 'deeparche.product.orch.console', ('reset_console_mode as _reset_console_mode', 'set_console_processed as _set_console_processed')): 1,
    ('cli/main.py', 'deeparche.product.orch.env', ('load_env',)): 1,
    ('cli/main.py', 'deeparche.product.orch.paths', ('sessions_dir',)): 1,
    ('cli/main.py', 'deeparche.product.orch.session_store', ('make_session_store', 'session_active')): 1,
    ('cli/main.py', 'deeparche.product.orch.template', ('RenderContext',)): 1,
    ('cli/main.py', 'deeparche.product.orch.workspaces', ('TrustDecision',)): 1,
    ('cli/main.py', 'deeparche.product.orch.workspaces', ('normalize_path',)): 1,
    ('cli/main.py', 'deeparche.product.orch.workspaces', ('require_trusted',)): 1,
    ('cli/queue_wiring.py', 'deeparche.product.channels', ('BUILTIN_CLI_SOURCE',)): 1,
    ('cli/queue_wiring.py', 'deeparche.product.orch.input_queue', ('KIND_CANCEL', 'KIND_COMMAND', 'KIND_CONFIRM', 'KIND_USER_TEXT', 'InputHandlers', 'InputQueue')): 1,
    ('cli/renderer.py', 'deeparche.product.orch.roles', ('BOUNDARY_INTERNAL_PREFIX',)): 1,
    ('cli/renderer.py', 'deeparche.product.orch.system_notice', ('unwrap',)): 1,
    ('cli/repl.py', 'deeparche.product.orch', ('continuation as _cont',)): 1,
    ('cli/repl.py', 'deeparche.product.orch.actions.helpers', ('_current_model_efforts as _shared',)): 1,
    ('cli/repl.py', 'deeparche.product.orch.agents', ('agent_options',)): 1,
    ('cli/repl.py', 'deeparche.product.orch.agents', ('discover_presets',)): 1,
    ('cli/repl.py', 'deeparche.product.orch.approval_command', ('_bus_for',)): 1,
    ('cli/repl.py', 'deeparche.product.channels', ('BUILTIN_CLI_SOURCE',)): 1,
    ('cli/repl.py', 'deeparche.product.orch.config', ('RuntimeConfig', 'config_write_target')): 1,
    ('cli/repl.py', 'deeparche.product.orch.console', ('reset_console_mode as _reset_console_mode', 'set_console_processed as _set_console_processed')): 1,
    ('cli/repl.py', 'deeparche.product.orch.revert', ('finalize as revert_finalize', 'snapshot_recorder as revert_snapshot_recorder')): 1,
    ('cli/repl.py', 'deeparche.product.orch.turn_boundary', ('flush_turn_boundary',)): 1,
    ('cli/repl.py', 'deeparche.product.orch.workspaces', ('entries_for as _entries_for',)): 1,
    ('cli/startup.py', 'deeparche.product.orch.config', ('ENV_FILENAME', 'config_filename')): 1,
    ('cli/startup.py', 'deeparche.product.orch.config', ('resolve_config_source',)): 1,
    ('cli/startup.py', 'deeparche.product.orch.workspaces', ('config_paths',)): 1,
    ('cli/supervise.py', 'deeparche.product.orch.config', ('resolve_supervisor_settings',)): 1,
    ('cli/supervise.py', 'deeparche.product.orch.workspaces', ('normalize_path', 'require_trusted')): 1,
    ('cli/tasks.py', 'deeparche.product.orch.actions', ('rebuild_context_for_resume',)): 1,
    ('cli/tasks.py', 'deeparche.product.orch.channel', ('LoopPort',)): 1,
    ('cli/tasks.py', 'deeparche.product.orch.config', ('resolve_work_dir',)): 1,
    ('cli/tasks.py', 'deeparche.product.orch.restore', ('apply_agent_identity', 'apply_goal_guard', 'apply_llm_settings', 'build_restore_plan')): 1,
    ('cli/tasks.py', 'deeparche.product.orch.revert', ('finalize as revert_finalize', 'snapshot_recorder as revert_snapshot_recorder')): 1,
    ('cli/tasks.py', 'deeparche.product.orch.turn_boundary', ('flush_turn_boundary',)): 1,
})

# 第一方 CLI→orch 新增 import 的 display allowlist（OUT-000164）：
# - 只有展示适配可以新增；B/D（业务/审计/配置写/私有实现）不得加入；
# - 模块整体 "*" 仅用于 display-only 模块；
# - 混合模块必须列具体展示符号。
CLI_DISPLAY_ORCH_ALLOWLIST: dict[str, dict[str, str]] = {
    "deeparche.product.orch.approval_presenters": {
        "*": "审批展示档位/presenter（display-only）",
    },
    "deeparche.product.orch.console": {
        "*": "控制台卫生/模式展示（display-only）",
    },
    "deeparche.product.orch.approval_command": {
        "render_request_lines": "审批面板展示行",
    },
    "deeparche.product.orch.tool_risk": {
        "risk_line": "审批风险展示行",
    },
    "deeparche.product.orch.workspaces": {
        "render_trust_display": "工作区信任展示行",
    },
    "deeparche.product.orch.checkpoint": {
        "parse_tool_arguments": "历史工具参数展示",
        "SnapshotUnavailable": "快照降级（启动警告/命令面呈现）",
    },
    "deeparche.product.orch.system_notice": {
        "unwrap": "通知文本展示",
    },
    "deeparche.product.orch.roles": {
        "BOUNDARY_INTERNAL_PREFIX": "内部角色边界前缀展示",
    },
    "deeparche.product.orch.actions": {
        "fmt_session_time": "会话时间展示格式",
    },
    "deeparche.product.orch.template": {
        "RenderContext": "展示渲染上下文",
    },
    "deeparche.product.orch.command_completion": {
        "*": "slash 命令补全 resolver（display-only）",
    },
    "deeparche.product.orch.completion_view": {
        "*": "命令补全只读数据视图（display-only）",
    },
    "deeparche.product.orch.model_presentation": {
        "*": "模型语义投影（display-only）",
    },
    "deeparche.product.orch.transcript_view": {
        "messages_from_page": "展示页记录 → UI messages（display-only）",
        "messages_from_transcript": "branch 可见投影 → UI messages（display-only）",
        "TranscriptWindow": "展示页游标窗口（display-only）",
    },
}


def _is_allowed_display_import(module: str, names: tuple[str, ...]) -> bool:
    """新增 CLI→orch import 是否命中 display allowlist（alias 按原符号名）。"""
    allowed = CLI_DISPLAY_ORCH_ALLOWLIST.get(module)
    if not allowed:
        return False
    if "*" in allowed:
        return True
    return all(name.split(" as ")[0] in allowed for name in names)


_TOML = """\
[agent]
provider = "fake"
model = "fake-model"

[providers.fake]
base_url = "https://fake.invalid/v1"
api_key = "${CONTRACT_FAKE_KEY}"
protocol = "compatible"
default_model = "fake-model"
"""


def _fenced_python_blocks(path: Path) -> list[str]:
    text = path.read_text(encoding="utf-8")
    return re.findall(r"```python\n(.*?)```", text, re.DOTALL)


def _doc_import_nodes(path: Path) -> list[ast.stmt]:
    nodes: list[ast.stmt] = []
    for block in _fenced_python_blocks(path):
        try:
            tree = ast.parse(block)
        except SyntaxError:
            continue  # 纯用法示例（非可解析片段）——跳过
        for node in tree.body:
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                nodes.append(node)
    return nodes


def _module_imports(root: Path) -> Counter:
    """收集 root 下所有 Python 的 deeparche.product import 语句。

    返回 (相对 product 的文件, module, names) -> 出现次数。
    names 保留 `as` 别名；同一语句的多个符号合并为一条记录。
    """
    records: Counter = Counter()
    for path in sorted(root.rglob("*.py")):
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except SyntaxError:
            continue
        rel = str(path.relative_to(PRODUCT_ROOT)).replace("\\", "/")
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                if not node.module or not node.module.startswith("deeparche.product"):
                    continue
                names = tuple(
                    a.name + (f" as {a.asname}" if a.asname else "")
                    for a in node.names
                )
                records[(rel, node.module, names)] += 1
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.startswith("deeparche.product"):
                        records[(rel, alias.name,
                                 (alias.asname or alias.name,))] += 1
    return records


def _assert_import_subset(actual: Counter, baseline: Counter, label: str) -> None:
    unknown = sorted(k for k in actual if k not in baseline)
    over = sorted((k, actual[k], baseline.get(k, 0))
                  for k in actual if actual[k] > baseline.get(k, 0))
    assert not unknown, f"{label} 出现未记录 import:\n" + "\n".join(map(str, unknown))
    assert not over, f"{label} import 次数超过基线:\n" + "\n".join(map(str, over))


def _check_cli_orch_imports(actual: Counter) -> None:
    """CLI→orch：baseline 只减不增；baseline 外新增必须是 A display。"""
    for (file, module, names), count in actual.items():
        baseline = CLI_ORCH_BASELINE.get((file, module, names), 0)
        if baseline:
            assert count <= baseline, (
                f"{file} {module} {names} import 次数超过基线: "
                f"{count} > {baseline}")
            continue
        assert _is_allowed_display_import(module, names), (
            f"新增 CLI→orch import 未命中 display allowlist: "
            f"{file} {module} {names}")


def test_cli_import_baseline():
    """第一方 import 基线（OUT-000141/165）：orch 只减不增；API 方向允许增长。"""
    assert sum(CLI_ORCH_BASELINE.values()) == 78, "orch 基线应为 78 条"

    actual_orch = _module_imports(PRODUCT_ROOT / "cli")
    actual_orch = Counter({k: v for k, v in actual_orch.items()
                           if k[1].startswith("deeparche.product.orch")})
    actual_api = _module_imports(PRODUCT_ROOT / "cli")
    actual_api = Counter({k: v for k, v in actual_api.items()
                          if k[1].startswith("deeparche.product.api")})
    _check_cli_orch_imports(actual_orch)
    # OUT-000165：CLI→product.api 不设精确上界；新增能力优先走 API。
    # actual_api 仅作统计输出，不参与拒绝。

    # D 类私有 import：只减不增（含 alias 时按原符号名判断）
    private_base: Counter = Counter()
    for (file, module, names), count in CLI_ORCH_BASELINE.items():
        priv = tuple(n for n in names if n.split(" as ")[0].startswith("_"))
        if priv:
            private_base[(file, module, priv)] += count
    private_actual: Counter = Counter()
    for (file, module, names), count in actual_orch.items():
        priv = tuple(n for n in names if n.split(" as ")[0].startswith("_"))
        if priv:
            private_actual[(file, module, priv)] += count
    _assert_import_subset(private_actual, private_base, "CLI 私有 orch import")
    assert sum(private_actual.values()) <= sum(private_base.values()), \
        "D 类私有 import 只能减少"

    for rec in _module_imports(PRODUCT_ROOT / "api"):
        assert not rec[1].startswith("deeparche.product.cli"), \
            f"API 反向 import CLI: {rec}"
    for rec in _module_imports(PRODUCT_ROOT / "orch"):
        assert not rec[1].startswith(("deeparche.product.api",
                                      "deeparche.product.cli",
                                      "deeparche.product.channels")), \
            f"product.orch 反向 import API/CLI/Channels: {rec}"

    print(
        "✅ 第一方 import 基线（CLI→orch 78 / "
        f"CLI→api {sum(actual_api.values())}（允许增长） / "
        f"私有 {sum(private_actual.values())} / API→CLI 0 / orch→API|CLI 0）"
    )


def test_cli_new_imports_are_display_or_api():
    """新增 CLI→orch import 只能是 display allowlist；现有 78 条基线不变。"""
    actual = _module_imports(PRODUCT_ROOT / "cli")
    actual_orch = Counter({k: v for k, v in actual.items()
                           if k[1].startswith("deeparche.product.orch")})
    new = actual_orch - CLI_ORCH_BASELINE
    _check_cli_orch_imports(actual_orch)
    assert sum(CLI_ORCH_BASELINE.values()) == 78, "现有 78 条基线不得改动"
    print(f"✅ CLI 新增 orch import display 守卫（新增 {sum(new.values())} 条）")


def test_cli_new_api_imports_allowed():
    """合成新增 product.api import：API 方向允许增长，B/D orch 仍拒绝。"""
    global _module_imports
    real = _module_imports
    extra = Counter({
        ("cli/main.py", "deeparche.product.api.commands",
         ("future_command",)): 1,
    })

    def _fake(root):
        result = real(root)
        if root == PRODUCT_ROOT / "cli":
            result = result + extra
        return result

    _module_imports = _fake
    try:
        # 旧精确上界若存在，会因 extra 失败；OUT-000165 后应通过。
        test_cli_import_baseline()
    finally:
        _module_imports = real

    assert not _is_allowed_display_import(
        "deeparche.product.orch.approval_pending", ("audit_decision",))
    assert sum(CLI_ORCH_BASELINE.values()) == 78
    print("✅ 新增 CLI→product.api import 放行；B/D orch 仍拒绝")


def test_cli_orch_import_growth_synthetic():
    """合成 A/B/D：新增 A display 通过，新增 B/D 仍被拒绝。"""
    base = Counter(CLI_ORCH_BASELINE)

    # A：新展示文件导入 allowlist 中的 display 符号
    a = base + Counter({
        ("cli/new_display.py", "deeparche.product.orch.workspaces",
         ("render_trust_display",)): 1,
    })
    _check_cli_orch_imports(a)

    # B：审批业务/审计 import 必须拒绝
    b = base + Counter({
        ("cli/approval_ui.py", "deeparche.product.orch.approval_pending",
         ("audit_decision",)): 1,
    })
    try:
        _check_cli_orch_imports(b)
    except AssertionError:
        pass
    else:
        raise AssertionError("新增 B 类 orch import 未被拒绝")

    # D：私有实现 import 必须拒绝
    d = base + Counter({
        ("cli/repl.py", "deeparche.product.orch.approval_command",
         ("_bus_for",)): 1,
    })
    try:
        _check_cli_orch_imports(d)
    except AssertionError:
        pass
    else:
        raise AssertionError("新增 D 类 orch import 未被拒绝")

    assert sum(CLI_ORCH_BASELINE.values()) == 78
    print("✅ 新增 A display orch import 放行；B/D 仍拒绝")


def test_cli_display_allowlist_synthetic():
    """合成 A/B/D：展示 import 放行，业务/私有 import 拒绝。"""
    allowed = [
        ("deeparche.product.orch.approval_presenters", ("PRESENTERS",)),
        ("deeparche.product.orch.console", ("reset_console_mode as _reset",)),
        ("deeparche.product.orch.approval_command",
         ("render_request_lines",)),
        ("deeparche.product.orch.tool_risk", ("risk_line",)),
        ("deeparche.product.orch.workspaces",
         ("render_trust_display",)),
        ("deeparche.product.orch.checkpoint",
         ("parse_tool_arguments",)),
        ("deeparche.product.orch.system_notice", ("unwrap",)),
        ("deeparche.product.orch.roles", ("BOUNDARY_INTERNAL_PREFIX",)),
        ("deeparche.product.orch.actions", ("fmt_session_time",)),
        ("deeparche.product.orch.template", ("RenderContext",)),
    ]
    for module, names in allowed:
        assert _is_allowed_display_import(module, names), (module, names)

    rejected = [
        ("deeparche.product.orch.approval_pending", ("audit_decision",)),
        ("deeparche.product.orch.approval_api", ("ApprovalRequest",)),
        ("deeparche.product.orch.config", ("atomic_write_text",)),
        ("deeparche.product.orch.workspaces", ("require_trusted",)),
        ("deeparche.product.orch.assembly", ("assemble_session",)),
        ("deeparche.product.orch.app", ("_resolve_providers_and_model",)),
        ("deeparche.product.orch.approval_command", ("_bus_for",)),
    ]
    for module, names in rejected:
        assert not _is_allowed_display_import(module, names), (module, names)
    print("✅ display allowlist 合成 A/B/D 判定")


def test_docs_import_blocks_resolve():
    """文档中的产品/事件导入必须可解析（文档↔代码一致守卫）。"""
    total = 0
    for doc in (CONTRACT, INTEGRATION):
        nodes = _doc_import_nodes(doc)
        assert nodes, f"{doc.name} 应有可解析的导入块"
        module = ast.Module(body=nodes, type_ignores=[])
        ast.fix_missing_locations(module)
        ns: dict = {}
        exec(compile(module, str(doc), "exec"), ns)  # noqa: S102 —— 文档导入校验
        total += len(nodes)
    # 至少覆盖 product.api 与 orch.service 两个面
    joined = "".join(ast.dump(n) for n in _doc_import_nodes(CONTRACT))
    assert "product" in joined and "service" in joined
    print(f"✅ 文档导入可解析（CONTRACT + integration 共 {total} 条导入语句）")


def test_tier2_assembly_surface_exports():
    """Tier 2 三符号在 product / product.api 同一导出口径（OUT-000162）。"""
    import deeparche.product as product
    import deeparche.product.api as api
    from deeparche.product.orch.assembly import (
        AssemblyConfig,
        ProductSessionAssembler,
        assemble_session,
    )

    expected = {
        "AssemblyConfig": AssemblyConfig,
        "assemble_session": assemble_session,
        "ProductSessionAssembler": ProductSessionAssembler,
    }
    for name, obj in expected.items():
        assert name in product.__all__, f"product.__all__ 缺 {name}"
        assert getattr(product, name) is obj, f"product.{name} 非同一对象"
        assert name in api.__all__, f"product.api.__all__ 缺 {name}"
        assert getattr(api, name) is obj, f"product.api.{name} 非同一对象"

    assert inspect.isclass(AssemblyConfig)
    assert inspect.isfunction(assemble_session)
    assert list(inspect.signature(assemble_session).parameters) == ["cfg"]
    assert inspect.isclass(ProductSessionAssembler)
    assert "spec" in inspect.signature(
        ProductSessionAssembler.build).parameters

    contract = CONTRACT.read_text(encoding="utf-8")
    for name in expected:
        assert name in contract, f"CONTRACT 缺 Tier2 符号: {name}"
    print("✅ Tier2 三符号导出一致（product / product.api + 签名）")


def test_dispatch_command_tier2_contract():
    """dispatch_command 是 Tier2 命令宿主面（导出/签名/文档）。"""
    import deeparche.product.api as api
    from deeparche.product.api import dispatch_command

    assert "dispatch_command" in api.__all__
    sig = inspect.signature(dispatch_command)
    assert list(sig.parameters) == ["ctx", "spec", "text", "after_sync"]
    assert sig.parameters["after_sync"].default is None
    contract = CONTRACT.read_text(encoding="utf-8")
    assert "dispatch_command" in contract
    assert "Tier2 命令宿主面" in contract
    print("✅ dispatch_command Tier2 导出/签名/文档一致")


def test_cli_command_sync_failure_is_not_command_failure():
    """OUT-000167 L-01：同步失败可见，但不误报为命令失败。"""
    import io
    from types import SimpleNamespace
    from unittest import mock

    from deeparche.product.cli import repl

    spec = SimpleNamespace(name="/sync-probe")
    ctx = SimpleNamespace(request_run=None)
    env = SimpleNamespace(
        master_tools=SimpleNamespace(find_command=lambda _text: spec),
        command_ctx=ctx,
    )

    def _dispatch(c, _spec, _text, **kwargs):
        assert "after_sync" not in kwargs, "CLI 不应把 after_sync 传给宿主"
        c.request_run = "next-turn"
        return True

    def _sync_fail(_env, _ctx):
        raise RuntimeError("sync boom")

    with mock.patch.object(repl, "dispatch_command", _dispatch), \
            mock.patch.object(repl, "_sync_cli_after_command", _sync_fail):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            result = repl._dispatch_business_command(env, "/sync-probe")
    assert result == "next-turn", "命令成功状态必须保留"
    assert "同步失败" in buf.getvalue(), buf.getvalue()

    def _dispatch_fail(*_a, **_k):
        raise RuntimeError("command boom")

    with mock.patch.object(repl, "dispatch_command", _dispatch_fail), \
            mock.patch.object(repl, "_sync_cli_after_command",
                              lambda _env, _ctx: None):
        buf2 = io.StringIO()
        with contextlib.redirect_stdout(buf2):
            result2 = repl._dispatch_business_command(env, "/sync-probe")
    assert result2 is None, "命令失败仍应返回 None"
    assert "命令执行失败" in buf2.getvalue(), buf2.getvalue()
    print("✅ CLI 同步失败与命令失败语义分离")


def test_session_store_path_single_source():
    """L-25：CLI 会话路径走 sessions_dir 单源，不保留 local_path 别名。"""
    import shutil

    from deeparche.product.orch.paths import local_path, sessions_dir

    wd = tempfile.mkdtemp(prefix="contract_session_path_")
    try:
        assert local_path(wd, "sessions") == sessions_dir(wd)
        cli_src = (PRODUCT_ROOT / "cli" / "main.py").read_text(
            encoding="utf-8")
        assert "make_session_store(sessions_dir(work_dir))" in cli_src
        assert '_local_path(work_dir, "sessions")' not in cli_src
        print("✅ CLI session store 路径单源（sessions_dir）")
    finally:
        shutil.rmtree(wd, ignore_errors=True)


def test_runtime_surface_documented():
    """CONTRACT《服务面细则》声明的成员存在且签名一致（以实现为准）。"""
    from deeparche.product.api import ProductRuntime

    # 类级成员（方法/property）；实例属性 last_content 由 smoke 用例断言
    for name in ("run", "stream", "execute_command", "command_context",
                 "sync_from_context", "resume", "close", "cost_summary",
                 "cost_full", "sessions", "session_id",
                 "loop", "context", "session", "tools", "master_tools",
                 "cost_tracker", "messages_log", "config_source",
                 "config_get", "config_list", "config_set",
                 "config_unset", "config_backups", "config_restore",
                 "approvals", "decide_approval", "command_candidates",
                 "install_channel_tools", "uninstall_channel_tools",
                 "queue_clear"):
        assert hasattr(ProductRuntime, name), f"ProductRuntime 缺公开成员: {name}"
    clear_sig = inspect.signature(ProductRuntime.queue_clear)
    assert list(clear_sig.parameters) == ["self", "attachment_id"], clear_sig
    candidates_sig = inspect.signature(ProductRuntime.command_candidates)
    assert list(candidates_sig.parameters) == [
        "self", "attachment_id", "text", "cursor"], candidates_sig
    assert candidates_sig.parameters["cursor"].default is None
    install_sig = inspect.signature(ProductRuntime.install_channel_tools)
    assert list(install_sig.parameters) == [
        "self", "channel_name", "tool_root", "tools_config"], install_sig
    assert install_sig.parameters["tools_config"].default is None
    uninstall_sig = inspect.signature(ProductRuntime.uninstall_channel_tools)
    assert list(uninstall_sig.parameters) == [
        "self", "channel_name"], uninstall_sig
    sig = inspect.signature(ProductRuntime.__init__)
    for param in ("provider", "model", "api_key", "work_dir", "session_id",
                  "hooks", "register_tools", "on_confirm", "sandbox_mode",
                  "session_overrides", "llm", "load_env",
                  "restore_product_state"):
        assert param in sig.parameters, f"构造参数缺失: {param}"
    assert sig.parameters["on_confirm"].default is None, \
        "on_confirm 默认应为 None（安全拒绝——文档语义）"
    assert inspect.signature(ProductRuntime.run).parameters["task"].default \
        is inspect.Parameter.empty
    # 文档文本与签名互证（防止只改代码不改文档）
    contract = CONTRACT.read_text(encoding="utf-8")
    assert "restore_product_state" in contract and "on_confirm" in contract
    print("✅ 服务面成员/构造签名与 CONTRACT 一致（含 on_confirm=None 安全默认）")


def test_event_types_match_doc():
    """事件常量 ↔ 文档列表一致（含 tool_result_rewrite 单源常量）。"""
    import deeparche.orch.service as svc
    from deeparche.orch.service import events as ev

    doc_text = CONTRACT.read_text(encoding="utf-8")
    for name in DOC_EVENTS:
        assert f"`{name}`" in doc_text, f"CONTRACT 未列事件: {name}"
    consts = sorted(v for k, v in vars(ev).items()
                    if k.startswith("TYPE_") and isinstance(v, str))
    assert consts == sorted(DOC_EVENTS), \
        f"常量集与文档不一致: {consts} vs {sorted(DOC_EVENTS)}"
    assert svc.TYPE_TOOL_RESULT_REWRITE == "tool_result_rewrite"
    print(f"✅ 事件常量 {len(consts)} 个与文档一致（含 tool_result_rewrite）")


def test_command_bridge_scope():
    """命令桥：业务命令**清单与注册表一致** + `/tools` 随通用工具注册；
    `/exit` REPL 专属（不在注册表）。"""
    from deeparche.core.tools import ToolRegistry
    from deeparche.product.api.commands import register_commands
    from deeparche.product.tools.registry import register_product_tools

    work = tempfile.mkdtemp(prefix="contract_cmds_")
    reg = ToolRegistry()
    register_product_tools(reg, work_dir=work)
    register_commands(reg)
    for name in BUSINESS_COMMANDS:
        assert reg.find_command(name) is not None, f"业务命令未注册: {name}"
    # 2026-10-12（R1）：此前断言的是**本地列表长度**（`== 22`）——与注册表无关，
    # 清单过期也照样绿（实测曾停在 22、而注册表已 32）。现改为**与注册表真比对**：
    # 清单 = 人写的期望，注册表 = 实现事实，两者必须一致（漂移即失败）。
    # 业务命令的**权威口径 = 单独 `register_commands`**：上面的 `reg` 还含随工具族
    # 注册的**能力命令**（`/tools` `/goal` …）⇒ 不能拿它当业务命令集。
    biz_reg = ToolRegistry()
    register_commands(biz_reg)
    actual = set(biz_reg.command_names())
    assert "/resume" not in actual, "/resume 已移除（/sessions 唯一命名空间）"
    assert set(BUSINESS_COMMANDS) == actual, (
        f"业务命令清单与注册表不一致（清单 {len(BUSINESS_COMMANDS)} / 实测 {len(actual)}；"
        f"实测有而清单缺: {sorted(actual - set(BUSINESS_COMMANDS))}；"
        f"清单有而实测无: {sorted(set(BUSINESS_COMMANDS) - actual)}）")
    assert reg.find_command("/tools") is not None, "/tools 随通用工具注册"
    assert reg.find_command("/exit") is None, "/exit 应 REPL 专属（不进注册表）"
    contract = CONTRACT.read_text(encoding="utf-8")
    for name in CAPABILITY_COMMANDS:
        assert f"`{name}`" in contract, f"CONTRACT 未列能力命令: {name}"
    print(f"✅ 命令桥范围（业务命令清单 == 注册表：{len(actual)} 条；"
          f"/tools 随工具注册；/exit 不入注册表）")


class _FakeAdapter:
    """最小 adapter 替身（契约测试不需要真实网络）。"""
    model = "fake-model"
    base_url = "https://fake.invalid/v1"
    api_key = "k"
    timeout = 120.0
    max_retries = 3
    thinking = None
    append_suffix = False
    headers: dict = {}
    prompt_cache = None
    _client = None

    def stream(self, messages, tools=None, capabilities=None, **kwargs):
        yield {"type": "text", "delta": "契约测试回答。"}
        yield {"type": "done", "usage": None}

    # LLMClient 经 adapter.chat_stream 消费（假 adapter 与 stream 同源）
    def chat_stream(self, messages, tools=None, capabilities=None, format=None,
                    **kwargs):
        yield from self.stream(messages, tools, capabilities)

    def complete(self, messages):
        return "ok", None, None, None


@contextlib.contextmanager
def _fake_provider():
    import deeparche.orch.providers as providers_mod
    real = providers_mod.build_adapter
    providers_mod.build_adapter = lambda **k: _FakeAdapter()
    os.environ["CONTRACT_FAKE_KEY"] = "k"
    try:
        yield
    finally:
        providers_mod.build_adapter = real
        os.environ.pop("CONTRACT_FAKE_KEY", None)


def test_public_api_contract_snapshot():
    """Phase 0：公共 API 签名与 docs/contracts_snapshot.json 一致。

    签名变更必须显式更新快照（评审可见）；内部实现改动不会触发。
    """
    sys.path.insert(0, str(code_dir / "deeparche" / "scripts"))
    from contracts_snapshot_lib import dump_snapshot, snapshot_path

    path = snapshot_path()
    assert path.is_file(), f"契约快照缺失: {path}"
    assert path.read_text(encoding="utf-8") == dump_snapshot(), (
        "公共 API 契约快照不一致——运行 "
        "`python scripts/gen_contracts_snapshot.py --update` 并评审 diff")
    print(f"✅ 公共 API 契约快照一致（{path.name}）")


def test_runtime_config_source_readonly():
    """config_source：local/user/none 三态、目录一致、无 secret、不写盘。"""
    from deeparche.product.api import ProductRuntime

    def tree(root: Path) -> list[str]:
        return sorted(str(p.relative_to(root)) for p in root.rglob("*"))

    root = Path(tempfile.mkdtemp(prefix="contract_cfg_src_"))
    work = root / "work"
    home = root / "home"
    work.mkdir()
    home.mkdir()
    old = {k: os.environ.get(k) for k in ("HOME", "USERPROFILE", "APPDATA")}
    for key in old:
        os.environ[key] = str(home)
    try:
        rt = object.__new__(ProductRuntime)   # 只测纯只读方法，不触发装配
        rt.work_dir = str(work)

        write_config(work, "deeparche.toml", "[display]\nverbose = false\n")
        before = tree(root)
        local = rt.config_source()
        assert set(local) == {"layer", "directory", "label"}, local
        assert local["layer"] == "local", local
        assert local["directory"] == str(work / ".deeparche"), local
        assert local["label"] == "本地级", local
        assert tree(root) == before, "config_source 不得写盘"

        # 删本地、建用户级 -> user
        (work / ".deeparche" / "deeparche.toml").unlink()
        write_config(home, "deeparche.toml", "[display]\nverbose = false\n")
        before = tree(root)
        user = rt.config_source()
        assert user["layer"] == "user", user
        assert user["directory"] == str(home / ".deeparche"), user
        assert user["label"] == "用户级", user
        assert tree(root) == before, "config_source 不得写盘"

        # 两级都没有 -> none
        (home / ".deeparche" / "deeparche.toml").unlink()
        before = tree(root)
        none = rt.config_source()
        assert none == {"layer": "none", "directory": None,
                        "label": "内置默认"}, none
        assert tree(root) == before, "config_source 不得写盘"
        assert "secret" not in repr(none).lower()
    finally:
        for key, value in old.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
    print("✅ ProductRuntime.config_source 只读三态（local/user/none；不写盘/无 secret）")


def test_runtime_config_read_write_backups():
    """配置读写 API：target、raw value、backups DTO、含 config_restore。"""
    import shutil
    from deeparche.product.api import ProductRuntime

    work = tempfile.mkdtemp(prefix="contract_cfg_api_")
    write_config(work, "deeparche.toml", (
        "[display]\nverbose = false\n"
        "[providers.demo]\napi_key = \"sk-old\"\nmodels = [\"m1\"]\n"
        "[other]\ntoken = \"tok-old\"\n"))
    write_config(work, "permissions.toml", "[approval]\nenabled = true\n")
    rt = object.__new__(ProductRuntime)
    rt.work_dir = work
    try:
        plain = rt.config_get("display.verbose")
        assert plain["value"] is False and "redacted" not in plain, plain
        secret = rt.config_get("providers.demo.api_key")
        assert secret["value"] == "sk-old" and "redacted" not in secret, secret
        nested = rt.config_get("providers.demo")
        assert nested["value"]["api_key"] == "sk-old", nested
        assert nested["value"]["models"] == ["m1"], nested
        assert "redacted" not in nested, nested

        listed = rt.config_list("display")
        assert listed["keys"] == ["verbose"] and "value" not in listed, listed

        first = rt.config_set("display.verbose", True)
        assert first["verified"] is True and first["value"] is True, first
        assert "redacted" not in first and first["backup"], first
        secret_set = rt.config_set("providers.demo.api_key", "sk-new")
        assert secret_set["verified"] is True, secret_set
        assert secret_set["value"] == "sk-new" and "redacted" not in secret_set
        removed = rt.config_unset("display.verbose")
        assert removed["removed"] is True and removed["backup"], removed

        p = rt.config_set("approval.enabled", False, target="permissions")
        assert p["target"] == "permissions" and p["verified"] is True, p
        assert "approval" in (Path(work) / ".deeparche" /
                              "permissions.toml").read_text(encoding="utf-8")

        backups = rt.config_backups()
        assert backups and all(
            set(item) == {"name", "mtime", "size"} for item in backups), backups
        assert all(not Path(item["name"]).is_absolute() for item in backups)
        assert backups == sorted(
            backups, key=lambda x: (x["mtime"], x["name"]), reverse=True)

        restored = rt.config_restore(Path(first["backup"]).name)
        assert set(restored) == {"target", "name", "verified", "pre_backup"}, \
            restored
        assert restored["verified"] is True and restored["pre_backup"], restored
        assert rt.config_get("display.verbose")["value"] is False

        for bad in ("../outside", str(Path(work) / "outside.toml"),
                    "sub/file", ".", ""):
            try:
                rt.config_restore(bad)
                raise AssertionError(f"非法备份名应拒绝: {bad!r}")
            except ValueError:
                pass
        try:
            rt.config_restore(backups[0]["name"], target="bad")
            raise AssertionError("非法 target 应拒绝")
        except ValueError:
            pass

        try:
            rt.config_get("display.verbose", target=str(Path(work) / "evil.toml"))
            raise AssertionError("绝对路径 target 应拒绝")
        except ValueError:
            pass
    finally:
        shutil.rmtree(work, ignore_errors=True)
    print("✅ ProductRuntime 配置读写/raw value/backups/name-only restore")


def test_runtime_approval_bridge_internal():
    """legacy bus bridge 只作为私有内部实现；公共面不得暴露。"""
    import shutil
    from deeparche.product.api import ProductRuntime
    from deeparche.product.api.runtime import WorkspaceAssembler
    from deeparche.product.orch.approval_api import (
        ApprovalRequest, FileApprovalBus, KIND_TOOL,
    )

    for name in ("approval_pending", "approval_decide",
                 "request_approval", "request"):
        assert not hasattr(ProductRuntime, name), (
            f"legacy/请求创建 API 不得公开: {name}")

    work = tempfile.mkdtemp(prefix="contract_approval_")
    req = ApprovalRequest(
        request_id=ApprovalRequest.new_id(), kind=KIND_TOOL,
        tool_name="shell_execute", created_at=1.0,
        args_display='{"command":"echo hi"}',
        args_raw='{"command":"echo hi"}', risk="medium",
        system_reason="需要审批", requester="main", session_id="s1",
        work_dir=work)
    FileApprovalBus(work).publish(req)
    rt = object.__new__(ProductRuntime)
    rt.work_dir = work
    rt._services = (WorkspaceAssembler(rt),)
    try:
        rows = rt._approval_pending_internal(session_id="s1")
        assert len(rows) == 1, rows
        row = rows[0]
        assert row["request_id"] == req.request_id
        assert row["args_raw"] == req.args_raw, "DTO 不得丢 args_raw"
        assert "work_dir" not in row, "DTO 不返回绝对路径"
        assert rt._approval_pending_internal(session_id="s2") == []

        unknown = rt._approval_decide_internal(req.request_id, "bogus")
        assert unknown["accepted"] is False and unknown["decision"] == ""
        missing = rt._approval_decide_internal("apr-missing", "allow")
        assert missing["accepted"] is False

        ok = rt._approval_decide_internal(req.request_id, "allow")
        assert ok["accepted"] is True and ok["decision"] == "approve"
        assert ok["decider"] == "api"
        dec = FileApprovalBus(work).get_decision(req.request_id)
        assert dec is not None and dec.decision == "approve"
    finally:
        shutil.rmtree(work, ignore_errors=True)
    print("✅ legacy approval bridge 私有；公共无 request/legacy")


def test_runtime_min_smoke_mock_llm():
    """服务面最小真实可用性（Mock LLM——无 Key）：run/stream/命令/会话/关闭。"""
    from deeparche.orch.service import DisplayEvent
    from deeparche.product.api import ProductRuntime

    work = Path(tempfile.mkdtemp(prefix="contract_rt_"))
    write_config(work, "deeparche.toml", _TOML, encoding="utf-8")
    with _fake_provider():
        rt = ProductRuntime(provider="fake", api_key="k", work_dir=str(work),
                            sandbox_mode="passthrough", load_env=False)
        sid = rt.session_id
        assert sid and isinstance(sid, str), "session_id 应非空"
        result = rt.run("你好", on_confirm=lambda *a: "deny")
        assert result is not None and hasattr(result, "final_content")
        assert rt.last_content  # 回合末正文已刷新
        events = list(rt.stream("继续", on_confirm=lambda *a: "deny"))
        assert events and all(isinstance(e, DisplayEvent) for e in events)
        assert any(e.type == "done" for e in events), "stream 应含 done"
        assert rt._execute_command_internal("/cost") is True, "业务命令 /cost 应命中"
        assert rt._execute_command_internal("/no-such-command") is False, "未命中应 False"
        assert isinstance(rt.cost_summary(), str) and rt.cost_summary()
        assert isinstance(rt.sessions(), list)
        rt.close()
    print("✅ 服务面最小可用（session_id/run/stream/命令/成本/关闭——Mock LLM）")


def test_command_candidates_sessions_resume_view():
    """/sessions resume 补全视图：API command_candidates 与 CLI 同源。"""
    from deeparche.core.tools import ToolRegistry
    from deeparche.orch.session import FileSessionStore
    from deeparche.product.api import ProductRuntime
    from deeparche.product.api.commands import register_commands
    from deeparche.product.api.runtime import (
        CommandRuntime, CostRuntime, SessionLifecycle, SessionRuntime,
        WorkspaceAssembler,
    )
    from deeparche.tests.support.context_fixture import write_event_session
    from types import SimpleNamespace

    tmp = Path(tempfile.mkdtemp(prefix="contract_cand_view_"))
    try:
        mgr = FileSessionStore(sessions_dir=tmp)
        write_event_session(mgr, "ses_main111", "SYS",
                            [{"role": "user", "content": "hi"}])
        write_event_session(
            mgr, "ses_sub111", "SYS", [{"role": "user", "content": "hi"}],
            checkpoint={"agent_type": "subagent", "parent": "ses_main111",
                        "root": "ses_main111", "lineage": ["ses_main111"]})
        reg = ToolRegistry()
        register_commands(reg)
        rt = object.__new__(ProductRuntime)
        rt.work_dir = str(tmp)
        rt._generation = 1
        rt._session_id_override = "ses_main111"
        rt.session_mgr = mgr
        rt.components = SimpleNamespace(tools=reg)
        rt._attachments = {}
        rt._controller_attachment_id = None
        rt._services = (WorkspaceAssembler(rt), SessionRuntime(rt),
                        CommandRuntime(rt), CostRuntime(rt),
                        SessionLifecycle(rt))
        att = rt.attach("observer")

        def values(text):
            return [row["value"] for row in rt.command_candidates(
                att.attachment_id, text)["candidates"]]

        assert set(values("/sessions resume main ")) == {"ses_main111"}
        assert set(values("/sessions resume subagent ")) == {"ses_sub111"}
        assert set(values("/sessions resume all ")) == {
            "ses_main111", "ses_sub111"}
        assert values("/sessions resume main sub") == []
        assert values("/sessions resume subagent ses_sub") == ["ses_sub111"]
        assert set(values("/sessions show ")) == {"ses_main111", "ses_sub111"}
        print("✅ API command_candidates /sessions resume 视图过滤")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_approval_presenter_compat():
    """CLI/API 共享 presenter=auto|local|bus；auto 只由宿主策略解析。"""
    from deeparche.product.orch import approval_presenters as p

    work = tempfile.mkdtemp(prefix="contract_approval_presenters_")
    p._reset_for_tests()
    try:
        tty = p.resolve(work, tty=True)
        non_tty = p.resolve(work, tty=False)
        assert tty.effective == p.PRESENTER_LOCAL
        assert non_tty.effective == p.PRESENTER_BUS
        assert p.resolve(work, tty=True).declared == p.PRESENTER_AUTO
    finally:
        p._reset_for_tests()
        shutil.rmtree(work, ignore_errors=True)
    print("✅ presenter auto/local/bus（auto 可见解析）")


def test_display_snapshot_optional_transport_fields():
    """Snapshot 单一契约：可选 before_cursor/has_more，无版本字段。"""
    from dataclasses import fields

    from deeparche.product.api import EventBatch, SessionRef, Snapshot

    ref = SessionRef("/w", "s", 1)
    snap = Snapshot(ref, 0, {}, "t")
    assert snap.before_cursor is None and snap.has_more is False
    names = [f.name for f in fields(Snapshot)]
    assert names[:4] == ["session_ref", "cursor", "state", "ts"]
    assert names[-2:] == ["before_cursor", "has_more"]
    assert "version" not in names
    batch = EventBatch()
    assert batch.events == [] and batch.next_cursor == 0
    assert batch.truncated is False and batch.snapshot_required is False
    print("✅ Snapshot 单一契约（before_cursor/has_more；无 version）")


if __name__ == "__main__":
    tests = [
        test_docs_import_blocks_resolve,
        test_tier2_assembly_surface_exports,
        test_dispatch_command_tier2_contract,
        test_cli_command_sync_failure_is_not_command_failure,
        test_session_store_path_single_source,
        test_runtime_surface_documented,
        test_event_types_match_doc,
        test_command_bridge_scope,
        test_public_api_contract_snapshot,
        test_display_snapshot_optional_transport_fields,
        test_runtime_config_source_readonly,
        test_runtime_config_read_write_backups,
        test_runtime_approval_bridge_internal,
        test_command_candidates_sessions_resume_view,
        test_approval_presenter_compat,
        test_runtime_min_smoke_mock_llm,
        test_cli_import_baseline,
        test_cli_new_api_imports_allowed,
        test_cli_new_imports_are_display_or_api,
        test_cli_orch_import_growth_synthetic,
        test_cli_display_allowlist_synthetic,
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
        print(f"\nAPI 契约测试: {len(tests) - failed}/{len(tests)} 通过，{failed} 失败")
        sys.exit(1)
    print(f"\nAPI 契约测试全部通过 ✅（{len(tests)} 项）")
