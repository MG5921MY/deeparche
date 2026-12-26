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
              "error", "warn", "step_ready"]
BUSINESS_COMMANDS = [
    "/agent", "/approval", "/auth",
    "/cancel", "/cd", "/checkpoint", "/checkpoints", "/cleanup", "/compact",
    "/config",
    "/cost", "/cost-display", "/decide", "/diff", "/help",
    "/max-turns", "/model", "/name", "/new", "/pending", "/provider", "/pwd",
    "/reload", "/sandbox", "/save", "/sessions",
    "/thinking", "/verbose", "/workspace",
]
CAPABILITY_COMMANDS = ["/tools", "/skills", "/persistent", "/mcp",
                       "/subagent-cancel", "/goal"]

# CLI 模块分类（E6 最终守卫，OUT-000645）：每个 CLI 文件必须恰好属于一类。
# - business：业务/控制面，只允许 `deeparche.product.harness`（业务→orch=0）；
# - display：终端展示/交互，只允许 harness + 下方逐文件/逐符号 display 例外；
# - process_auth：auth/supervisor 管理面，只允许 harness + 逐文件 process 例外；
# - entry：入口/组合根（main），允许 harness + 显式 process/channel 入口例外。
CLI_BUSINESS_MODULES = frozenset({
    "commands.py", "control.py", "media.py", "tasks.py",
})
CLI_DISPLAY_MODULES = frozenset({
    "approval_ui.py", "banner.py", "colors.py", "consume.py",
    "display_state.py", "history.py", "input_stack.py", "picker.py",
    "renderer.py", "repl.py", "startup.py",
})
CLI_PROCESS_AUTH_MODULES = frozenset({"auth.py", "supervise.py"})
CLI_ENTRY_MODULES = frozenset({"__init__.py", "__main__.py", "main.py"})
CLI_HARNESS_MODULE = "deeparche.product.harness"

# display-only orch 例外（E6 最终口径）：按 (file, module, names) 精确登记。
# names 保留 `as` 别名；同一语句新增/删除符号都会变成未登记 import。
CLI_DISPLAY_ORCH_EXCEPTIONS: dict[tuple[str, str, tuple[str, ...]], str] = {
    ("approval_ui.py", "deeparche.product.orch",
     ("approval_presenters as _presenters",)):
        "审批 presenters 展示档位（display-only）",
    ("approval_ui.py", "deeparche.product.orch.approval_command",
     ("render_request_lines",)):
        "审批面板展示行（display-only）",
    ("approval_ui.py", "deeparche.product.orch.tool_risk",
     ("risk_line",)):
        "审批风险展示行（display-only）",
    ("banner.py", "deeparche.product.orch.transcript_view",
     ("messages_from_page",)):
        "展示页记录 → UI messages（display-only）",
    ("banner.py", "deeparche.product.orch.system_notice",
     ("unwrap",)):
        "通知文本展示（display-only）",
    ("input_stack.py", "deeparche.product.orch.command_completion",
     ("COMPLETION_EXTENSION_KEY", "config_completion_kind",
      "resolve_completion")):
        "slash 命令补全 resolver + 本地命令扩展命名空间（display-only）",
    ("input_stack.py", "deeparche.product.orch.completion_view",
     ("CompletionView", "visible_event_rows")):
        "命令补全只读数据视图（display-only）",
    ("main.py", "deeparche.product.orch.console",
     ("reset_console_mode as _reset_console_mode",
      "set_console_processed as _set_console_processed")):
        "控制台卫生/模式展示（display-only）",
    ("main.py", "deeparche.product.orch",
     ("approval_presenters as _presenters",)):
        "审批 presenters 展示档位（display-only）",
    ("renderer.py", "deeparche.product.orch.roles",
     ("BOUNDARY_INTERNAL_PREFIX",)):
        "内部角色边界前缀展示（display-only）",
    ("renderer.py", "deeparche.product.orch.system_notice",
     ("unwrap",)):
        "通知文本展示（display-only）",
    ("repl.py", "deeparche.product.orch.config",
     ("config_write_target",)):
        "feishu target 名称投影路径（display-only；不装配/不解析 env/不碰 ID）",
    ("repl.py", "deeparche.product.orch.console",
     ("reset_console_mode as _reset_console_mode",
      "set_console_processed as _set_console_processed")):
        "控制台卫生/模式展示（display-only）",
    ("startup.py", "deeparche.product.orch.model_presentation",
     ("present_model",)):
        "模型语义投影（display-only）",
}

# process/auth 例外（DEC-000126 D1/D6）：auth/config env 不进 harness。
CLI_PROCESS_AUTH_EXCEPTIONS: dict[tuple[str, str, tuple[str, ...]], str] = {
    ("auth.py", "deeparche.product.process", ("auth as auth_api",)):
        "auth 管理面（process 所有）",
    ("auth.py", "deeparche.product.process", ("config_env",)):
        "config/env 管理面（process 所有）",
    ("main.py", "deeparche.product.process", ("config_env",)):
        "启动前 config/env 管理面（process 所有）",
    ("main.py", "deeparche.product.process.config_env",
     ("BootstrapTargetError", "SessionConfig", "describe_bootstrap_target",
      "load_env", "resolve_bootstrap_target", "resolve_session_config",
      "resolve_work_dir")):
        "启动 bootstrap/config 投影（process 单源）",
    ("supervise.py", "deeparche.product.orch.config",
     ("resolve_supervisor_settings",)):
        "supervisor 配置解析（process 启动面）",
}

# `--channel` 入口例外：只允许组合根 main.py 走 process 启动器/渠道注册表。
CLI_CHANNEL_EXCEPTIONS: dict[tuple[str, str, tuple[str, ...]], str] = {
    ("main.py", "deeparche.product.process",
     ("ChannelHostOptions", "launch_host")):
        "--channel 非 CLI 渠道宿主启动（process）",
    ("main.py", "deeparche.product.channels",
     ("build_channel_registry",)):
        "--channel/help 渠道注册表发现（渠道配置）",
}

def _cli_category(file: str) -> str:
    """CLI 文件 → 守卫分类（未分类/重复分类即失败）。"""
    groups = (
        ("business", CLI_BUSINESS_MODULES),
        ("display", CLI_DISPLAY_MODULES),
        ("process_auth", CLI_PROCESS_AUTH_MODULES),
        ("entry", CLI_ENTRY_MODULES),
    )
    hits = [name for name, members in groups if file in members]
    assert len(hits) == 1, f"CLI 文件必须恰好属于一类：{file} -> {hits}"
    return hits[0]


def _assert_cli_files_classified() -> None:
    """所有 CLI .py 都必须显式分类（新增文件不得默认放行）。"""
    files = {path.name for path in (PRODUCT_ROOT / "cli").glob("*.py")}
    classified = (set(CLI_BUSINESS_MODULES) | set(CLI_DISPLAY_MODULES)
                  | set(CLI_PROCESS_AUTH_MODULES) | set(CLI_ENTRY_MODULES))
    assert classified == files, (
        f"CLI 模块分类与文件不一致：缺 {sorted(files - classified)} / "
        f"多 {sorted(classified - files)}")
    duplicates = (
        len(CLI_BUSINESS_MODULES) + len(CLI_DISPLAY_MODULES)
        + len(CLI_PROCESS_AUTH_MODULES) + len(CLI_ENTRY_MODULES)
        - len(classified))
    assert duplicates == 0, "CLI 模块分类重叠"


def _cli_name(file: str) -> str:
    """`cli/x.py` -> `x.py`（例外表用裸文件名，actual 用 product 相对路径）。"""
    return file.rsplit("/", 1)[-1]


def _cli_policy_view(actual: Counter) -> Counter:
    """把 actual 的 CLI 记录归一化为裸文件名 key（便于例外精确比对）。"""
    view: Counter = Counter()
    for (file, module, names), count in actual.items():
        if file.startswith("cli/"):
            view[(_cli_name(file), module, names)] += count
    return view


def _assert_exception_keys_present(
        actual: Counter,
        exceptions: dict[tuple[str, str, tuple[str, ...]], str],
        label: str) -> None:
    """例外必须是现存 import 的精确快照——过期例外同样失败。"""
    missing = sorted(key for key in exceptions if key not in actual)
    assert not missing, f"{label} 例外已过期（import 已删除/改名）：{missing}"


def _check_cli_import_policy(actual: Counter) -> None:
    """E6：business 只允许 harness；display/process/auth/channel 例外精确登记。"""
    _assert_cli_files_classified()
    view = _cli_policy_view(actual)
    for (file, module, names), _count in view.items():
        category = _cli_category(file)
        if module == "deeparche.product.cli" \
                or module.startswith("deeparche.product.cli."):
            continue
        if module == CLI_HARNESS_MODULE:
            continue
        key = (file, module, names)
        if category == "business":
            raise AssertionError(
                f"业务 CLI 只允许 import {CLI_HARNESS_MODULE}：{key}")
        if key in CLI_DISPLAY_ORCH_EXCEPTIONS:
            assert category in ("display", "entry"), (
                f"display 例外只能出现在 display/entry：{key} -> {category}")
            continue
        if key in CLI_PROCESS_AUTH_EXCEPTIONS:
            assert category in ("process_auth", "entry"), (
                f"process/auth 例外只能出现在 process_auth/entry："
                f"{key} -> {category}")
            continue
        if key in CLI_CHANNEL_EXCEPTIONS:
            assert category == "entry" and file == "main.py", (
                f"--channel 例外只允许 main.py：{key} -> {category}")
            continue
        raise AssertionError(
            f"未登记的 CLI→产品 import：{key}（业务只允许 harness；"
            f"display/process/auth/channel 例外必须显式登记）")
    _assert_exception_keys_present(
        view, CLI_DISPLAY_ORCH_EXCEPTIONS, "display")
    _assert_exception_keys_present(
        view, CLI_PROCESS_AUTH_EXCEPTIONS, "process/auth")
    _assert_exception_keys_present(
        view, CLI_CHANNEL_EXCEPTIONS, "channel")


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


def _expect_cli_reject(base: Counter, extra: dict, label: str) -> None:
    try:
        _check_cli_import_policy(base + Counter(extra))
    except AssertionError:
        return
    raise AssertionError(f"{label} 未被拒绝：{extra}")


def test_cli_import_guard():
    """E6 最终守卫：business 只允许 harness；例外逐文件/逐符号登记。"""
    actual = _module_imports(PRODUCT_ROOT / "cli")
    _check_cli_import_policy(actual)
    view = _cli_policy_view(actual)

    business_orch = sorted(
        key for key in view
        if key[0] in CLI_BUSINESS_MODULES
        and key[1].startswith("deeparche.product.orch"))
    assert not business_orch, f"业务 CLI→orch 必须为 0：{business_orch}"
    private_orch = sorted(
        key for key in view
        if key[1].startswith("deeparche.product.orch")
        and any(name.split(" as ")[0].startswith("_") for name in key[2]))
    assert not private_orch, f"CLI 不得 import 私有 orch 实现：{private_orch}"
    api_imports = sorted(
        key for key in view if key[1].startswith("deeparche.product.api"))
    assert not api_imports, f"CLI→product.api 必须显式例外（当前为 0）：{api_imports}"

    for rec in _module_imports(PRODUCT_ROOT / "api"):
        assert not rec[1].startswith("deeparche.product.cli"), \
            f"API 反向 import CLI: {rec}"
    for rec in _module_imports(PRODUCT_ROOT / "orch"):
        assert not rec[1].startswith(("deeparche.product.api",
                                      "deeparche.product.cli",
                                      "deeparche.product.channels")), \
            f"product.orch 反向 import API/CLI/Channels: {rec}"

    print(
        "✅ CLI import 最终守卫（business→orch=0 / "
        f"display 例外 {len(CLI_DISPLAY_ORCH_EXCEPTIONS)} / "
        f"process-auth 例外 {len(CLI_PROCESS_AUTH_EXCEPTIONS)} / "
        f"channel 例外 {len(CLI_CHANNEL_EXCEPTIONS)} / "
        f"CLI→api {len(api_imports)}）")


def test_cli_channel_no_private_command_bypass():
    """T7 最终守卫：CLI/Channel 不直连内部控制面、不调用私有命令入口。"""
    targets = [
        PRODUCT_ROOT / "cli",
        PRODUCT_ROOT / "channels",
        PRODUCT_ROOT / "orch" / "channel.py",
    ]
    banned_modules = (
        "deeparche.product.api.runtime",
        "deeparche.product.orch.session_store",
        "deeparche.product.orch.session_service",
        "deeparche.product.orch.session_lock",
        "deeparche.product.orch.workspaces",
        "deeparche.product.orch.workspace_service",
        "deeparche.product.orch.input_queue",
        "deeparche.orch.event_journal",
    )
    banned_names = {"ProductRuntime", "CommandContext", "EventJournal",
                    "FileApprovalBus", "SessionService", "WorkspaceService",
                    "InputQueue", "InputHandlers", "make_session_store"}
    files = []
    channel_files = []
    for target in targets:
        if target.is_file():
            files.append(target)
            channel_files.append(target)
        else:
            found = sorted(target.rglob("*.py"))
            files.extend(found)
            if target.name == "channels":
                channel_files.extend(found)
    checked = 0
    for path in files:
        if "__pycache__" in path.parts:
            continue
        text = path.read_text(encoding="utf-8")
        assert "_execute_command_internal" not in text, (
            f"{path} 仍引用私有命令旁路: _execute_command_internal")
        if path in channel_files:
            for token in ("find_command", "dispatch_command",
                          "register_commands", "_command_registry"):
                assert token not in text, (
                    f"{path} 出现第二命令 parser/registry 线索: {token}")
        tree = ast.parse(text)
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                module = str(node.module or "")
                for banned in banned_modules:
                    assert not (module == banned
                                or module.startswith(banned + ".")), (
                        f"{path} import 内部模块: {module}")
                for alias in node.names:
                    assert alias.name not in banned_names, (
                        f"{path} import 内部符号: {alias.name}")
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    for banned in banned_modules:
                        assert not (alias.name == banned
                                    or alias.name.startswith(banned + ".")), (
                            f"{path} import 内部模块: {alias.name}")
            elif isinstance(node, ast.Name):
                assert node.id not in banned_names, (
                    f"{path} 直接引用内部符号: {node.id}")
        checked += 1
    assert checked > 0
    print(f"✅ CLI/Channel 无内部运行时/私有命令旁路（{checked} 个文件）")


def test_cli_exception_categories():
    """E6：display/process/auth/channel 例外按文件分类与模块前缀校验。"""
    for (file, module, names), reason in CLI_DISPLAY_ORCH_EXCEPTIONS.items():
        assert _cli_category(file) in ("display", "entry"), file
        assert module.startswith("deeparche.product.orch"), (file, module)
        assert names and reason, (file, module)
    for (file, module, names), reason in CLI_PROCESS_AUTH_EXCEPTIONS.items():
        assert _cli_category(file) in ("process_auth", "entry"), file
        assert module.startswith(("deeparche.product.process",
                                  "deeparche.product.orch")), (file, module)
        assert names and reason, (file, module)
    for (file, module, names), reason in CLI_CHANNEL_EXCEPTIONS.items():
        assert file == "main.py", file
        assert module.startswith(("deeparche.product.process",
                                  "deeparche.product.channels")), (file, module)
        assert names and reason, (file, module)
    print("✅ CLI 例外分类（display/process-auth/channel 逐文件逐符号）")


def test_cli_import_guard_synthetic():
    """E6 合成守卫：业务/展示/process 新 import 被拒；harness 放行；过期例外报错。"""
    base = _module_imports(PRODUCT_ROOT / "cli")
    _check_cli_import_policy(base)

    _expect_cli_reject(base, {
        ("cli/commands.py", "deeparche.product.orch.config",
         ("RuntimeConfig",)): 1}, "业务→orch")
    _expect_cli_reject(base, {
        ("cli/approval_ui.py", "deeparche.product.orch.approval_pending",
         ("audit_decision",)): 1}, "展示→未登记 orch")
    _expect_cli_reject(base, {
        ("cli/commands.py", "deeparche.product.api",
         ("ProductRuntime",)): 1}, "业务→api")
    _expect_cli_reject(base, {
        ("cli/banner.py", "deeparche.product.process",
         ("ChannelHostOptions",)): 1}, "展示→process")
    _expect_cli_reject(base, {
        ("cli/media.py", "deeparche.product.orch.console",
         ("reset_console_mode",)): 1}, "业务→display orch")

    # harness 是业务唯一允许的产品依赖。
    _check_cli_import_policy(base + Counter({
        ("cli/commands.py", "deeparche.product.harness",
         ("HarnessService",)): 1}))

    # 例外必须是现存 import 的精确快照：删除一条即视为过期。
    stale = Counter(base)
    key = ("cli/approval_ui.py", "deeparche.product.orch.approval_command",
           ("render_request_lines",))
    assert stale[key] > 0, "测试前提：display 例外必须存在"
    del stale[key]
    try:
        _check_cli_import_policy(stale)
    except AssertionError:
        pass
    else:
        raise AssertionError("过期 display 例外未报错")
    print("✅ CLI import 合成守卫（业务/展示/process/过期例外）")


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
    """T5：CLI 命令异常可见，但不误报为回合失败；request_run 原样返回。"""
    import io
    from types import SimpleNamespace
    from unittest import mock

    from deeparche.product.harness import CommandOutcome, CommandResultInfo
    from deeparche.product.cli import repl

    env = SimpleNamespace(
        control=SimpleNamespace(
            command=lambda *_a, **_k: CommandOutcome(
                ok=True, request_run="next-turn",
                last_command_result=CommandResultInfo(ok=True))),
        work_dir=tempfile.mkdtemp(prefix="api_contract_cli_"),
        args=SimpleNamespace(verbose=False),
        history=None, context_window=None,
    )
    with mock.patch.object(repl, "_cli_select_adapter", lambda *_a: None), \
            mock.patch.object(repl, "_cli_render_history_adapter",
                              lambda *_a: None), \
            mock.patch.object(repl, "_make_confirm", lambda *_a: None):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            result = repl._dispatch_business_command(env, "/probe")
    assert result == "next-turn", "命令成功状态必须保留"

    class _Boom:
        def command(self, *_a, **_k):
            raise RuntimeError("command boom")

        def cost_summary(self, **_k):
            return ""

    env2 = SimpleNamespace(
        control=_Boom(),
        work_dir=env.work_dir, args=env.args, history=None,
        context_window=None)
    with mock.patch.object(repl, "_cli_select_adapter", lambda *_a: None), \
            mock.patch.object(repl, "_cli_render_history_adapter",
                              lambda *_a: None), \
            mock.patch.object(repl, "_make_confirm", lambda *_a: None):
        buf2 = io.StringIO()
        with contextlib.redirect_stdout(buf2):
            result2 = repl._dispatch_business_command(env2, "/probe")
    assert result2 is None, "命令失败仍应返回 None"
    assert "命令执行失败" in buf2.getvalue(), buf2.getvalue()
    print("✅ CLI 命令异常与回合语义分离（Harness 单源）")


def test_session_store_path_single_source():
    """T5：CLI 会话生命周期经 Harness，不再自建 FileSessionStore。"""
    import shutil

    from deeparche.product.orch.paths import local_path, sessions_dir

    wd = tempfile.mkdtemp(prefix="contract_session_path_")
    try:
        assert local_path(wd, "sessions") == sessions_dir(wd)
        cli_src = (PRODUCT_ROOT / "cli" / "main.py").read_text(
            encoding="utf-8")
        assert "CliControl(" in cli_src
        assert "make_session_store" not in cli_src
        assert "sessions_dir(" not in cli_src
        assert '_local_path(work_dir, "sessions")' not in cli_src
        print("✅ CLI 会话生命周期经 Harness（无第二 session store）")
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
                  "hooks", "register_tools", "on_approval", "sandbox_mode",
                  "session_overrides", "llm", "load_env",
                  "restore_product_state"):
        assert param in sig.parameters, f"构造参数缺失: {param}"
    assert sig.parameters["on_approval"].default is None, \
        "on_approval 默认应为 None（安全拒绝——文档语义）"
    assert inspect.signature(ProductRuntime.run).parameters["task"].default \
        is inspect.Parameter.empty
    # 文档文本与签名互证（防止只改代码不改文档）
    contract = CONTRACT.read_text(encoding="utf-8")
    assert "restore_product_state" in contract and "on_approval" in contract
    print("✅ 服务面成员/构造签名与 CONTRACT 一致（含 on_approval=None 安全默认）")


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
    write_config(work, "permissions.toml", "[approval]\ntool_confirmation = true\n")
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

        p = rt.config_set("approval.tool_confirmation", False,
                          target="permissions")
        assert p["target"] == "permissions" and p["verified"] is True, p
        assert "approval" in (Path(work) / ".deeparche" /
                              "permissions.toml").read_text(encoding="utf-8")

        page = rt.config_backups()
        assert set(page) == {"items", "next_cursor", "has_more"}, page
        backups = page["items"]
        assert backups and all(
            set(item) == {"name", "mtime", "size"} for item in backups), backups
        assert all(not Path(item["name"]).is_absolute() for item in backups)
        assert backups == sorted(
            backups, key=lambda x: (x["mtime"], x["name"]), reverse=True)
        assert page["has_more"] is False and page["next_cursor"] is None

        paged: list[dict] = []
        cursor = None
        while True:
            chunk = rt.config_backups(limit=1, cursor=cursor)
            assert len(chunk["items"]) <= 1, chunk
            paged.extend(chunk["items"])
            if not chunk["has_more"]:
                assert chunk["next_cursor"] is None
                break
            assert chunk["next_cursor"]
            cursor = chunk["next_cursor"]
        assert paged == backups, "游标分页必须无重复/漏项且顺序一致"

        exact = rt.config_backups(limit=len(backups))
        assert exact["has_more"] is False and exact["next_cursor"] is None
        for bad_limit in (0, -1, 501, True, "1", 1.5):
            try:
                rt.config_backups(limit=bad_limit)
                raise AssertionError(f"非法 limit 应拒绝: {bad_limit!r}")
            except ValueError:
                pass
        for bad_cursor in ("", "bogus", 123):
            try:
                rt.config_backups(cursor=bad_cursor)
                raise AssertionError(f"非法 cursor 应拒绝: {bad_cursor!r}")
            except ValueError:
                pass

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
        result = rt.run("你好", on_approval=lambda info: "deny")
        assert result is not None and hasattr(result, "final_content")
        assert rt.last_content  # 回合末正文已刷新
        events = list(rt.stream("继续", on_approval=lambda info: "deny"))
        assert events and all(isinstance(e, DisplayEvent) for e in events)
        assert any(e.type == "done" for e in events), "stream 应含 done"
        assert rt._execute_command_internal("/cost") is True, "业务命令 /cost 应命中"
        assert rt._execute_command_internal("/no-such-command") is False, "未命中应 False"
        assert isinstance(rt.cost_summary(), str) and rt.cost_summary()
        assert isinstance(rt.sessions(), list)
        rt.close()
    print("✅ 服务面最小可用（session_id/run/stream/命令/成本/关闭——Mock LLM）")


def test_event_targets_full_journal_source():
    """event target 完整时间线：压缩后旧 user turn 仍在；API 候选同源。"""
    from types import SimpleNamespace

    from deeparche.core.context import ContextManager
    from deeparche.core.tools import ToolRegistry
    from deeparche.core.types import Part, Turn
    from deeparche.orch.event_journal import EventJournal
    from deeparche.product.api import ProductRuntime
    from deeparche.product.api.commands import register_commands
    from deeparche.product.api.runtime import (
        CommandRuntime, CostRuntime, SessionLifecycle, SessionRuntime,
        WorkspaceAssembler,
    )
    from deeparche.product.orch.completion_view import visible_event_rows

    tmp = Path(tempfile.mkdtemp(prefix="contract_event_targets_"))
    journal = None
    try:
        sid = "ses_event_targets"
        ctx = ContextManager("SYS")
        journal = EventJournal(tmp, sid)
        ctx.attach_event_journal(journal)
        ctx.ensure_epoch("SYS", [])
        u1 = ctx.add_user("one")
        ctx.add_assistant(Turn(role="assistant", parts=[
            Part(type="text", text="a1")]))
        u2 = ctx.add_user("two")
        ctx.add_assistant(Turn(role="assistant", parts=[
            Part(type="text", text="a2")]))
        u3 = ctx.add_user("three")
        ctx.flush_event_journal()
        ctx.apply_compaction({
            "summary": "SUM", "source": "model", "index": 1,
            "tail_start_id": u3.event_id,
            "pinned_ids": [], "prefix_ids": [],
        })
        ctx.flush_event_journal()

        # 当前模型窗口只剩 u3；完整 journal 仍含 u1/u2/u3。
        window_ids = [row[0] for row in visible_event_rows(ctx.events)]
        assert window_ids == [u3.event_id], window_ids

        reg = ToolRegistry()
        register_commands(reg)
        rt = object.__new__(ProductRuntime)
        rt.work_dir = str(tmp)
        rt._generation = 1
        rt._session_id_override = sid
        rt.components = SimpleNamespace(context=ctx, tools=reg)
        rt._attachments = {}
        rt._controller_attachment_id = None
        rt._services = (WorkspaceAssembler(rt), SessionRuntime(rt),
                        CommandRuntime(rt), CostRuntime(rt),
                        SessionLifecycle(rt))

        full = rt.event_targets(limit=100)
        assert [row[0] for row in full["rows"]] == [
            u1.event_id, u2.event_id, u3.event_id], full
        assert full["has_more"] is False and full["next_before_seq"] is None
        for bad_limit in (0, -1, 501, True, "x"):
            try:
                rt.event_targets(limit=bad_limit)
            except ValueError:
                pass
            else:
                raise AssertionError(f"非法 limit 未拒绝: {bad_limit!r}")
        for bad_cursor in (-1, True, "x"):
            try:
                rt.event_targets(limit=2, before_seq=bad_cursor)
            except ValueError:
                pass
            else:
                raise AssertionError(f"非法 before_seq 未拒绝: {bad_cursor!r}")

        page = rt.event_targets(limit=2)
        assert [row[0] for row in page["rows"]] == [
            u2.event_id, u3.event_id], page
        assert page["has_more"] is True, page
        older = rt.event_targets(
            limit=2, before_seq=page["next_before_seq"])
        assert [row[0] for row in older["rows"]] == [u1.event_id], older
        assert older["has_more"] is False, older

        att = rt.attach("observer")
        for text in ("/sessions fork event ",
                     "/sessions revert both event "):
            values = [row["value"] for row in rt.command_candidates(
                att.attachment_id, text)["candidates"]]
            assert u1.event_id in values, (text, values)
            assert values == [u1.event_id, u2.event_id, u3.event_id], values
        print("✅ event target 完整 journal 源（压缩后旧轮仍在；API 候选同源）")
    finally:
        if journal is not None:
            journal.close()
        shutil.rmtree(tmp, ignore_errors=True)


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


def test_event_candidates_full_rows_cache():
    """事件候选完整 150+ rows + 只读缓存（版本/会话/context 失效）。"""
    from types import SimpleNamespace

    from deeparche.core.context import ContextManager
    from deeparche.core.tools import ToolRegistry
    from deeparche.product.api import ProductRuntime
    from deeparche.product.api.commands import register_commands
    from deeparche.product.api.runtime import (
        CommandRuntime, CostRuntime, SessionLifecycle, SessionRuntime,
        WorkspaceAssembler,
    )

    def _bare_runtime(context, sid):
        reg = ToolRegistry()
        register_commands(reg)
        rt = object.__new__(ProductRuntime)
        rt.work_dir = "."
        rt._generation = 1
        rt._session_id_override = sid
        rt.components = SimpleNamespace(context=context, tools=reg)
        rt._attachments = {}
        rt._controller_attachment_id = None
        rt._services = (WorkspaceAssembler(rt), SessionRuntime(rt),
                        CommandRuntime(rt), CostRuntime(rt),
                        SessionLifecycle(rt))
        return rt, reg

    ctx = ContextManager("SYS")
    users = [ctx.add_user(f"u{i:03d}") for i in range(160)]
    rt, reg = _bare_runtime(ctx, "ses_event_cache")
    att = rt.attach("observer")

    def values(text, attachment_id=None):
        attachment_id = attachment_id or att.attachment_id
        return [row["value"] for row in rt.command_candidates(
            attachment_id, text)["candidates"]]

    expected = [ev.event_id for ev in users]
    for text in ("/sessions fork event ", "/sessions revert both event "):
        got = values(text)
        assert len(got) == 160, (text, len(got))
        assert got == expected, (text, got[:3], got[-3:])

    # 公共分页语义：显式 limit 截断；before_seq 翻页（无 limit=0 全量）。
    full = rt.event_targets(limit=500)
    assert [row[0] for row in full["rows"]] == expected
    assert full["has_more"] is False and full["next_before_seq"] is None
    page = rt.event_targets(limit=100)
    assert [row[0] for row in page["rows"]] == expected[-100:]
    assert page["has_more"] is True
    assert page["next_before_seq"] == int(users[-100].seq)
    older = rt.event_targets(limit=100, before_seq=page["next_before_seq"])
    assert [row[0] for row in older["rows"]] == expected[:60]
    assert older["has_more"] is False and older["next_before_seq"] is None

    # 同 event_version 复用缓存：屏蔽完整事件源与分页调用后仍返回同一候选。
    original_targets = CommandRuntime.event_targets
    calls = {"n": 0}

    def _counted(self, limit=100, before_seq=None):
        calls["n"] += 1
        return original_targets(self, limit=limit, before_seq=before_seq)

    def _boom(*_args, **_kwargs):
        raise RuntimeError("cache miss: full events reloaded")

    CommandRuntime.event_targets = _counted
    rt._full_events = _boom
    try:
        assert values("/sessions fork event ") == expected
        assert calls["n"] == 0, calls
        # 新事件 → event_version 变化 → 重建并包含新 user turn（不调用全量源）。
        added = ctx.add_user("new-turn")
        got = values("/sessions fork event ")
        assert calls["n"] == 1, calls
        assert len(got) == 161 and got[-1] == added.event_id, got[-1]
        # 会话切换 → 失效重建。
        rt._session_id_override = "ses_event_cache_2"
        att2 = rt.attach("observer")
        assert values("/sessions fork event ", att2.attachment_id) == got
        assert calls["n"] == 2, calls
        # context 替换（同一会话 id）→ 失效重建，候选来自新 context。
        rt._session_id_override = "ses_event_cache"
        att3 = rt.attach("observer")
        ctx2 = ContextManager("SYS")
        u2 = [ctx2.add_user("ctx2-a"), ctx2.add_user("ctx2-b")]
        rt.components = SimpleNamespace(context=ctx2, tools=reg)
        got2 = values("/sessions fork event ", att3.attachment_id)
        assert calls["n"] == 3, calls
        assert got2 == [ev.event_id for ev in u2], got2
    finally:
        CommandRuntime.event_targets = original_targets
        del rt._full_events
    print("✅ 事件候选完整 rows（160+）+ 缓存命中/版本/会话/context 失效")


def test_command_candidates_sessions_ttl_cache():
    """候选面 /sessions 1.0s TTL：重复按键复用；过期/mgr/work_dir 变化重读。"""
    import types
    from types import SimpleNamespace

    import deeparche.product.api.runtime as runtime_mod
    from deeparche.core.tools import ToolRegistry
    from deeparche.product.api import ProductRuntime
    from deeparche.product.api.commands import register_commands
    from deeparche.product.api.runtime import (
        CommandRuntime, CostRuntime, SessionLifecycle, SessionRuntime,
        WorkspaceAssembler,
    )

    class _Meta:
        def __init__(self, sid):
            self.session_id = sid
            self.agent_kind = "primary"
            self.name = ""
            self.last_active = 0.0
            self.role = "main"

    class _Store:
        def __init__(self, rows):
            self.rows = list(rows)
            self.calls = 0

        def list_sessions(self):
            self.calls += 1
            return list(self.rows)

    def _bare_runtime(store, work_dir):
        reg = ToolRegistry()
        register_commands(reg)
        rt = object.__new__(ProductRuntime)
        rt.work_dir = work_dir
        rt._generation = 1
        rt._session_id_override = "ses_sessions_ttl"
        rt.session_mgr = store
        rt.components = SimpleNamespace(tools=reg)
        rt._attachments = {}
        rt._controller_attachment_id = None
        rt._services = (WorkspaceAssembler(rt), SessionRuntime(rt),
                        CommandRuntime(rt), CostRuntime(rt),
                        SessionLifecycle(rt))
        return rt

    store = _Store([_Meta("ses-a"), _Meta("ses-b")])
    rt = _bare_runtime(store, "wd-a")
    att = rt.attach("observer")

    def values(attachment_id=None):
        attachment_id = attachment_id or att.attachment_id
        return [row["value"] for row in rt.command_candidates(
            attachment_id, "/sessions show ")["candidates"]]

    clock = {"t": 1000.0}
    orig_time = runtime_mod.time
    runtime_mod.time = types.SimpleNamespace(monotonic=lambda: clock["t"])
    try:
        assert values() == ["ses-a", "ses-b"], values()
        clock["t"] += 0.5
        assert values() == ["ses-a", "ses-b"]
        assert store.calls == 1, store.calls
        clock["t"] += 1.1              # 累计 1.6s：越过 1.0s TTL
        assert values() == ["ses-a", "ses-b"]
        assert store.calls == 2, store.calls
        store2 = _Store([_Meta("ses-c")])
        rt.session_mgr = store2
        assert values() == ["ses-c"]
        assert store2.calls == 1, store2.calls
        rt.work_dir = "wd-b"
        att2 = rt.attach("observer")
        assert values(att2.attachment_id) == ["ses-c"]
        assert store2.calls == 2, store2.calls
    finally:
        runtime_mod.time = orig_time
    print("✅ /sessions 候选 TTL（1.0s 内复用；过期/mgr/work_dir 变化重读）")


def _write_agent_preset(anchor: Path, name: str, description: str) -> Path:
    preset_dir = anchor / name
    preset_dir.mkdir(parents=True, exist_ok=True)
    (preset_dir / "agent.toml").write_text(
        f'[agent]\ndescription = "{description}"\nmode = "all"\n',
        encoding="utf-8")
    return preset_dir


def _agent_candidate_rows(rt, attachment_id: str) -> dict[str, str]:
    rows = rt.command_candidates(attachment_id, "/agent ")["candidates"]
    return {str(row["value"]): str(row["detail"]) for row in rows}


def _file_state(root: Path) -> dict[str, tuple[int, int]]:
    return {
        str(path.relative_to(root)): (
            path.stat().st_size, path.stat().st_mtime_ns)
        for path in root.rglob("*") if path.is_file()
    }


def _tree_state(root: Path) -> dict[str, tuple[int, int] | None]:
    """文件+目录全量状态（候选只读：不得写文件/新建配置目录）。"""
    state: dict[str, tuple[int, int] | None] = {}
    for path in root.rglob("*"):
        rel = str(path.relative_to(root))
        if path.is_file():
            state[rel] = (path.stat().st_size, path.stat().st_mtime_ns)
        else:
            state[rel] = None
    return state


def _agent_surfaces(rt, attachment_id: str, service, work: Path,
                    cfg: dict) -> list[tuple[str, str]]:
    """同一 work_dir + 同一配置快照：API/Harness/CLI 三面候选对齐。"""
    from types import SimpleNamespace

    from deeparche.core.command_grammar import quote_token
    from deeparche.product.cli import repl as repl_mod
    from deeparche.product.orch.command_args import resolve_args

    api = rt.command_candidates(attachment_id, "/agent ")["candidates"]
    harness = [(str(agent.name), str(agent.description))
               for agent in service.agents.options(
                   work_dir=str(work), toml_config=cfg).items]
    cli = repl_mod._agent_options_from_harness(
        SimpleNamespace(service=service), str(work), cfg)
    assert harness == cli, ("Harness/CLI 候选不一致", harness, cli)
    expected = [
        {"value": quote_token(str(value)), "label": str(value),
         "detail": str(footer)}
        for value, _label, footer in resolve_args("agents", agents=harness)]
    # P1：/agent 当前 agent 带可选 active；候选形状/顺序比较剥离该展示字段。
    plain = [{key: value for key, value in row.items() if key != "active"}
             for row in api]
    assert plain == expected, ("API/CLI 候选不一致", plain, expected)
    active = {row["value"] for row in api if row.get("active")}
    candidate_values = {row["value"] for row in expected}
    current = quote_token(str(rt._active_agent))
    assert active == ({current} & candidate_values), (
        "active agent 必须且只能是当前候选", active, current)
    return harness


def test_command_candidates_agents_api_live():
    """真实装配：/agent 候选 live；快照/active/caps 不变，无 refresh/写盘。"""
    from deeparche.product.api import ProductRuntime
    from deeparche.product.orch.agents import agent_options

    work = Path(tempfile.mkdtemp(prefix="contract_agent_api_live_"))
    write_config(work, "deeparche.toml", _TOML, encoding="utf-8")
    anchor = work / ".deeparche" / "agents"
    _write_agent_preset(anchor, "contract_snap_before", "装配前")
    rt = None
    try:
        with _fake_provider():
            rt = ProductRuntime(
                provider="fake", api_key="k", work_dir=str(work),
                sandbox_mode="passthrough", load_env=False)
            att = rt.attach("observer")
            rows = _agent_candidate_rows(rt, att.attachment_id)
            assert rows.get("contract_snap_before") == "装配前", rows
            assert "contract_live_added" not in rows, rows

            presets = rt.presets
            snapshot = presets.snapshot
            snapshot_names = sorted(presets)
            active_before = rt._active_agent
            caps_before = dict(rt.agent_presets)
            caps_options_before = agent_options(caps_before)

            _write_agent_preset(anchor, "contract_live_added", "装配后新增")
            rows = _agent_candidate_rows(rt, att.attachment_id)
            assert rows.get("contract_live_added") == "装配后新增", rows

            shutil.rmtree(anchor / "contract_live_added")
            _write_agent_preset(anchor, "contract_live_renamed", "已改名")
            rows = _agent_candidate_rows(rt, att.attachment_id)
            assert "contract_live_added" not in rows, rows
            assert rows.get("contract_live_renamed") == "已改名", rows

            shutil.rmtree(anchor / "contract_live_renamed")
            rows = _agent_candidate_rows(rt, att.attachment_id)
            assert "contract_live_renamed" not in rows, rows

            write_config(
                work, "deeparche.toml",
                _TOML + '\n[agents]\ndirectories = ["outside"]\n'
                        'directories_mode = "replace"\n',
                encoding="utf-8")
            _write_agent_preset(work / "outside", "contract_disk_only", "磁盘新配置")
            rows = _agent_candidate_rows(rt, att.attachment_id)
            assert "contract_disk_only" not in rows, rows
            assert "contract_snap_before" in rows, rows

            before_state = _file_state(work)
            for _ in range(3):
                _agent_candidate_rows(rt, att.attachment_id)
            assert _file_state(work) == before_state, "候选调用不得写盘"

            assert rt.presets is presets, "候选不得替换 AgentCatalog"
            assert presets.snapshot is snapshot, "候选不得 refresh 快照"
            assert sorted(presets) == snapshot_names
            assert "contract_live_added" not in presets
            assert rt._active_agent == active_before, "候选不得改变 active"
            caps_after = dict(rt.agent_presets)
            assert caps_after.keys() == caps_before.keys()
            assert all(caps_after[name] is caps_before[name]
                       for name in caps_before)
            assert agent_options(caps_after) == caps_options_before, \
                "caps.agent_options 快照投影不得改变"

            rt._toml_config = {"agents": {"directories": "not-a-list"}}
            assert _agent_candidate_rows(rt, att.attachment_id) == {}, \
                "非法 [agents] 配置不得伪造候选"
    finally:
        if rt is not None:
            rt.close()
        shutil.rmtree(work, ignore_errors=True)
    print("✅ API /agent 候选 live（增删改名；快照/active/caps/无写盘/非法不伪造）")


def test_command_candidates_agents_api_settings_snapshot():
    """真实装配：extend/replace 应用会话快照；磁盘配置不热读（D1=A）。"""
    from deeparche.product.api import ProductRuntime

    ext_work = Path(tempfile.mkdtemp(prefix="contract_agent_api_ext_"))
    rep_work = Path(tempfile.mkdtemp(prefix="contract_agent_api_rep_"))
    ext_rt = None
    rep_rt = None
    try:
        ext_cfg = _TOML + '\n[agents]\ndirectories = ["extra"]\n'
        write_config(ext_work, "deeparche.toml", ext_cfg, encoding="utf-8")
        _write_agent_preset(ext_work / ".deeparche" / "agents",
                            "contract_anchor_ext", "锚定")
        _write_agent_preset(ext_work / "extra", "contract_extra", "声明")
        _write_agent_preset(ext_work / "other", "contract_out", "未声明")
        with _fake_provider():
            ext_rt = ProductRuntime(
                provider="fake", api_key="k", work_dir=str(ext_work),
                sandbox_mode="passthrough", load_env=False)
            att = ext_rt.attach("observer")
            rows = _agent_candidate_rows(ext_rt, att.attachment_id)
            assert "contract_anchor_ext" in rows, rows
            assert "contract_extra" in rows, rows
            assert "contract_out" not in rows, rows

            write_config(
                ext_work, "deeparche.toml",
                _TOML + '\n[agents]\ndirectories = ["other"]\n'
                        'directories_mode = "replace"\n',
                encoding="utf-8")
            _write_agent_preset(ext_work / "other", "contract_out_added",
                                "磁盘追加")
            rows = _agent_candidate_rows(ext_rt, att.attachment_id)
            assert "contract_out_added" not in rows, \
                "当前会话快照外目录不得因磁盘配置变化进入候选"
            assert "contract_anchor_ext" in rows, rows
            assert "contract_extra" in rows, rows

            _write_agent_preset(ext_work / "extra", "contract_extra_live",
                                "目录内新增")
            rows = _agent_candidate_rows(ext_rt, att.attachment_id)
            assert "contract_extra_live" in rows, "已配置目录内新增仍须 live"

        rep_cfg = _TOML + ('\n[agents]\ndirectories = ["only"]\n'
                           'directories_mode = "replace"\n')
        write_config(rep_work, "deeparche.toml", rep_cfg, encoding="utf-8")
        _write_agent_preset(rep_work / ".deeparche" / "agents",
                            "contract_default_anchor", "默认锚定")
        _write_agent_preset(rep_work / "only", "contract_only", "仅声明")
        _write_agent_preset(rep_work / "extra", "contract_extra_ignored",
                            "未声明")
        with _fake_provider():
            rep_rt = ProductRuntime(
                provider="fake", api_key="k", work_dir=str(rep_work),
                agent="contract_only",
                sandbox_mode="passthrough", load_env=False)
            att = rep_rt.attach("observer")
            rows = _agent_candidate_rows(rep_rt, att.attachment_id)
            assert set(rows) == {"contract_only"}, (
                "replace 只扫显式目录（默认锚点/builtin code 均不追加）: "
                f"{rows}")

            shutil.rmtree(rep_work / "only" / "contract_only")
            _write_agent_preset(rep_work / "only", "contract_only_renamed",
                                "改名")
            rows = _agent_candidate_rows(rep_rt, att.attachment_id)
            assert set(rows) == {"contract_only_renamed"}, rows
    finally:
        if ext_rt is not None:
            ext_rt.close()
        if rep_rt is not None:
            rep_rt.close()
        shutil.rmtree(ext_work, ignore_errors=True)
        shutil.rmtree(rep_work, ignore_errors=True)
    print("✅ API /agent 候选应用会话 [agents] 快照（extend/replace；磁盘不热读）")


def test_agent_candidates_api_cli_live_parity():
    """T4：同一 work_dir/配置快照下 API 与真实 Harness/CLI 候选一致且 live。

    真实装配 ProductRuntime + 真实 HarnessService（CLI getter 路径）：
    - 已配置目录内新增/改名/删除 -> 三面下一次调用都反映；
    - 每轮候选三面集合一致（值/描述；API detail = 菜单 footer 投影）；
    - 不 refresh AgentCatalog、不改 active/caps 快照、不写盘/不建配置目录；
    - replace 两边都不追加默认锚点；磁盘改 directories 不热读（会话快照为准）。
    """
    import shutil as _shutil

    from deeparche.product.api import ProductRuntime
    from deeparche.product.harness import HarnessService
    from deeparche.product.orch.agents import agent_options
    from deeparche.tests._test_bootstrap import scoped_user_config

    with scoped_user_config(prefix="contract_agent_parity_home_"):
        work = Path(tempfile.mkdtemp(prefix="contract_agent_parity_"))
        rep_work = Path(tempfile.mkdtemp(prefix="contract_agent_parity_rep_"))
        rt = None
        rep_rt = None
        try:
            ext_cfg = _TOML + '\n[agents]\ndirectories = ["extra_agents"]\n'
            write_config(work, "deeparche.toml", ext_cfg, encoding="utf-8")
            anchor = work / ".deeparche" / "agents"
            extra = work / "extra_agents"
            _write_agent_preset(anchor, "parity_anchor", "锚定")
            _write_agent_preset(extra, "parity_extra", "声明")
            _write_agent_preset(work / "unconfigured", "parity_out", "未声明")
            with _fake_provider():
                rt = ProductRuntime(
                    provider="fake", api_key="k", work_dir=str(work),
                    sandbox_mode="passthrough", load_env=False)
                att = rt.attach("observer")
                cfg = rt._toml_config
                assert cfg.get("agents", {}).get("directories") == [
                    "extra_agents"], cfg
                service = HarnessService(str(work))
                rows = _agent_surfaces(
                    rt, att.attachment_id, service, work, cfg)
                assert ("parity_anchor", "锚定") in rows, rows
                assert ("parity_extra", "声明") in rows, rows
                assert "parity_out" not in [name for name, _ in rows], rows

                presets = rt.presets
                snapshot = presets.snapshot
                snapshot_names = sorted(presets)
                active_before = rt._active_agent
                caps_before = dict(rt.agent_presets)
                caps_options_before = agent_options(caps_before)

                _write_agent_preset(extra, "parity_added", "新增")
                rows = _agent_surfaces(
                    rt, att.attachment_id, service, work, cfg)
                assert ("parity_added", "新增") in rows, rows

                _shutil.rmtree(extra / "parity_added")
                _write_agent_preset(extra, "parity_renamed", "改名")
                rows = _agent_surfaces(
                    rt, att.attachment_id, service, work, cfg)
                assert ("parity_renamed", "改名") in rows, rows
                assert "parity_added" not in [name for name, _ in rows], rows

                _shutil.rmtree(extra / "parity_renamed")
                rows = _agent_surfaces(
                    rt, att.attachment_id, service, work, cfg)
                assert "parity_renamed" not in [name for name, _ in rows], rows

                before_tree = _tree_state(work)
                for _ in range(2):
                    _agent_surfaces(
                        rt, att.attachment_id, service, work, cfg)
                assert _tree_state(work) == before_tree, \
                    "候选调用不得写文件/新建配置目录"

                write_config(
                    work, "deeparche.toml",
                    _TOML + ('\n[agents]\ndirectories = ["other_agents"]\n'
                             'directories_mode = "replace"\n'),
                    encoding="utf-8")
                _write_agent_preset(work / "other_agents",
                                    "parity_disk_only", "磁盘")
                before_tree = _tree_state(work)
                rows = _agent_surfaces(
                    rt, att.attachment_id, service, work, cfg)
                assert "parity_disk_only" not in [name for name, _ in rows], \
                    "磁盘 directories 变更不得热读（当前会话 cfg 为准）"
                assert "parity_anchor" in [name for name, _ in rows], rows
                assert _tree_state(work) == before_tree, \
                    "候选调用不得写文件/新建配置目录"

                assert rt._toml_config is cfg, "候选不得重建配置快照"
                assert rt.presets is presets, "候选不得替换 AgentCatalog"
                assert presets.snapshot is snapshot, "候选不得 refresh 快照"
                assert sorted(presets) == snapshot_names
                assert "parity_added" not in presets
                assert rt._active_agent == active_before, \
                    "候选不得改变 active agent"
                caps_after = dict(rt.agent_presets)
                assert caps_after.keys() == caps_before.keys()
                assert all(caps_after[name] is caps_before[name]
                           for name in caps_before)
                assert agent_options(caps_after) == caps_options_before, \
                    "caps.agent_options 快照投影不得改变"

            rep_cfg = _TOML + ('\n[agents]\ndirectories = ["only_agents"]\n'
                               'directories_mode = "replace"\n')
            write_config(rep_work, "deeparche.toml", rep_cfg,
                         encoding="utf-8")
            _write_agent_preset(rep_work / ".deeparche" / "agents",
                                "parity_default_anchor", "默认锚定")
            only = rep_work / "only_agents"
            _write_agent_preset(only, "parity_only", "仅声明")
            _write_agent_preset(rep_work / "extra_agents",
                                "parity_ignored", "未声明")
            with _fake_provider():
                rep_rt = ProductRuntime(
                    provider="fake", api_key="k", work_dir=str(rep_work),
                    agent="parity_only",
                    sandbox_mode="passthrough", load_env=False)
                rep_att = rep_rt.attach("observer")
                rep_snap = rep_rt._toml_config
                rep_service = HarnessService(str(rep_work))
                rows = _agent_surfaces(
                    rep_rt, rep_att.attachment_id, rep_service,
                    rep_work, rep_snap)
                assert rows == [("parity_only", "仅声明")], (
                    "replace 三面都只扫显式目录（默认锚点/code 不追加）: "
                    f"{rows}")

                _shutil.rmtree(only / "parity_only")
                _write_agent_preset(only, "parity_only_renamed", "改名")
                rows = _agent_surfaces(
                    rep_rt, rep_att.attachment_id, rep_service,
                    rep_work, rep_snap)
                assert rows == [("parity_only_renamed", "改名")], rows
                assert "code" not in [name for name, _ in rows], rows
        finally:
            if rt is not None:
                rt.close()
            if rep_rt is not None:
                rep_rt.close()
            _shutil.rmtree(work, ignore_errors=True)
            _shutil.rmtree(rep_work, ignore_errors=True)
    print("✅ API/Harness/CLI 候选一致（live 增删改名；replace 无锚点；"
          "快照/active/caps 不变；无写盘；磁盘配置不热读）")


def test_command_candidates_business_commands_real_data():
    """方案 B：真实 ProductRuntime 对业务命令参数给出真实候选（非空）。"""
    from deeparche.core.command_grammar import quote_token
    from deeparche.core.request_cleanup import (
        KIND_CLEANUP,
        CleanupPlan,
        CleanupRule,
        CleanupTarget,
        plan_event_payload,
    )
    from deeparche.product.api import ProductRuntime
    from deeparche.tests._test_bootstrap import scoped_user_config

    with scoped_user_config(prefix="contract_candidates_home_"):
        work = Path(tempfile.mkdtemp(prefix="contract_candidates_ws_"))
        ws = work / "ws-demo"
        ws.mkdir()
        ws_norm = os.path.realpath(str(ws))
        write_config(
            work, "deeparche.toml",
            _TOML + f"\n[workspace.'{ws_norm}']\nalias = \"demo-ws\"\n",
            encoding="utf-8")
        rt = None
        try:
            with _fake_provider():
                rt = ProductRuntime(
                    provider="fake", api_key="k", work_dir=str(work),
                    sandbox_mode="passthrough", load_env=False)
                att = rt.attach("observer")

                def values(text):
                    payload = rt.command_candidates(att.attachment_id, text)
                    return [row["value"] for row in payload["candidates"]]

                quoted_ws = quote_token(ws_norm)
                for text in ("/workspace use ", "/workspace rename ",
                             "/workspace remove ", "/sessions copy --to "):
                    got = values(text)
                    assert quoted_ws in got, (text, got)

                class _McpServers:
                    @staticmethod
                    def list_servers():
                        return [{"name": "restart-demo", "tools": 1,
                                 "lazy": 0, "tool_names": [],
                                 "reconnecting": None, "command": "demo"}]

                rt.components.mcp_manager = _McpServers()
                got = values("/mcp restart ")
                assert "restart-demo" in got, got

                ctx = rt.components.context
                pid = ctx.inject_persistent("契约候选：项目约定", level="user")
                for text in ("/persistent show ", "/persistent set ",
                             "/persistent remove "):
                    got = values(text)
                    assert pid in got, (text, got)

                op_id = "cln-contract-candidates"
                plan = CleanupPlan(
                    op_id=op_id,
                    rule=CleanupRule(op_id=op_id,
                                     categories=("reasoning",),
                                     scope="before_current"),
                    targets=[CleanupTarget(
                        event_id="evt-contract", part_index=0,
                        category="reasoning", reason="contract",
                        original_bytes=1, placeholder="…")])
                ctx.append_control(KIND_CLEANUP, plan_event_payload(plan),
                                   critical=True)
                got = values("/cleanup restore ")
                assert op_id in got, got
        finally:
            if rt is not None:
                rt.close()
            shutil.rmtree(work, ignore_errors=True)
    print("✅ 业务命令 API 候选真实数据（workspace/sessions copy/mcp/"
          "persistent/cleanup）")


def test_command_candidates_approval_mode_active():
    """`/approval mode` 只给当前生效模式可选 active；其余行/字段不变。"""
    from deeparche.product.api import ProductRuntime
    from deeparche.product.orch import approval_modes
    from deeparche.product.orch.command_args import STATIC_ARGS
    from deeparche.tests._test_bootstrap import scoped_user_config

    with scoped_user_config(prefix="contract_active_home_"):
        work = Path(tempfile.mkdtemp(prefix="contract_active_ws_"))
        write_config(work, "deeparche.toml", _TOML, encoding="utf-8")
        rt = None
        try:
            with _fake_provider():
                rt = ProductRuntime(
                    provider="fake", api_key="k", work_dir=str(work),
                    sandbox_mode="passthrough", load_env=False)
                att = rt.attach("observer")

                def rows(text):
                    return rt.command_candidates(
                        att.attachment_id, text)["candidates"]

                by_value = {row["value"]: row for row in rows(
                    "/approval mode ")}
                assert set(by_value) == {
                    "full", "reviewer", "manual", "status", "reset"}, by_value
                assert by_value["full"].get("active") is True
                for value in ("reviewer", "manual", "status", "reset"):
                    assert "active" not in by_value[value], by_value[value]
                expected = {
                    value: (label, detail)
                    for value, label, detail
                    in STATIC_ARGS["approval_mode_args"]}
                assert {value: (row["label"], row["detail"])
                        for value, row in by_value.items()} == expected

                approval_modes.set_mode(work, "manual")
                try:
                    manual = {row["value"]: row for row in rows(
                        "/approval mode ")}
                    assert manual["manual"].get("active") is True
                    assert not any(
                        "active" in manual[value]
                        for value in ("full", "reviewer", "status", "reset"))
                    assert rows("/approval mode ma") == [manual["manual"]]
                finally:
                    approval_modes.clear_mode(work)

                # P1 后 `/approval presenter` `/agent` 会带 active；严格键形状
                # 由无 active 命令守护（`/auth reauth` 复用 providers source，
                # 但 command 不同 ⇒ 不得误标供应商 active）。
                for text in ("/auth reauth ",):
                    for row in rows(text):
                        assert set(row) == {
                            "value", "label", "detail"}, (text, row)
        finally:
            if rt is not None:
                rt.close()
            shutil.rmtree(work, ignore_errors=True)
    print("✅ /approval mode active 可选字段（当前 mode 标记；其余不变）")


def test_command_candidates_active_p1_state_commands():
    """P1 状态命令按 command/source 标记**真实当前值**；未命中不伪造。"""
    from types import SimpleNamespace

    from deeparche.product.api import ProductRuntime
    from deeparche.product.orch import approval_presenters
    from deeparche.tests._test_bootstrap import scoped_user_config

    with scoped_user_config(prefix="contract_active_p1_home_"):
        work = Path(tempfile.mkdtemp(prefix="contract_active_p1_ws_"))
        write_config(work, "deeparche.toml", _TOML, encoding="utf-8")
        rt = None
        approval_presenters._reset_for_tests()
        try:
            with _fake_provider():
                rt = ProductRuntime(
                    provider="fake", api_key="k", work_dir=str(work),
                    sandbox_mode="passthrough", load_env=False)
                att = rt.attach("observer")

                def rows(text):
                    return rt.command_candidates(
                        att.attachment_id, text)["candidates"]

                def by_value(text):
                    return {row["value"]: row for row in rows(text)}

                def active_values(text):
                    return {row["value"] for row in rows(text)
                            if row.get("active")}

                # /approval presenter：declared 才是当前值；auto 不标 effective。
                plan = approval_presenters.resolve(work, tty=False)
                assert (plan.declared, plan.effective) == ("auto", "bus"), plan
                presenter = by_value("/approval presenter ")
                assert set(presenter) == {
                    "auto", "local", "bus", "status", "reset"}, presenter
                assert presenter["auto"].get("active") is True
                for value in ("local", "bus", "status", "reset"):
                    assert "active" not in presenter[value], presenter[value]
                approval_presenters.set_presenter(work, "local")
                assert active_values("/approval presenter ") == {"local"}
                approval_presenters.set_presenter(work, "bus")
                assert active_values("/approval presenter ") == {"bus"}
                approval_presenters.clear_presenter(work)
                assert active_values("/approval presenter ") == {"auto"}

                # /provider /model /agent：当前值 active；其他候选不受影响。
                assert active_values("/provider ") == {"fake"}
                assert active_values("/model ") == {"fake-model"}
                current_agent = str(rt._active_agent)
                assert active_values("/agent ") == {current_agent}
                saved = (rt._active_provider, rt._active_model,
                         rt._active_agent)
                try:
                    rt._active_provider = "ghost-provider"
                    assert active_values("/provider ") == set()
                    rt._active_model = "ghost-model"
                    assert active_values("/model ") == set()
                    rt._active_agent = "ghost-agent"
                    assert active_values("/agent ") == set()
                finally:
                    (rt._active_provider, rt._active_model,
                     rt._active_agent) = saved

                # /auth reauth 复用 providers source，但命令不同 ⇒ 不误标。
                auth = by_value("/auth reauth ")
                assert set(auth) == {"fake"}, auth
                assert "active" not in auth["fake"], auth

                # /thinking：仅 enabled + effort 才 active；不在候选不伪造。
                adapter = (getattr(getattr(rt.components, "llm", None),
                                   "adapter", None)
                           or getattr(rt.components, "adapter", None))
                assert adapter is not None
                old_thinking = getattr(adapter, "thinking", None)
                try:
                    adapter.thinking = None
                    assert active_values("/thinking ") == set()
                    adapter.thinking = SimpleNamespace(
                        enabled=True, effort="high")
                    assert active_values("/thinking ") == {"high"}
                    adapter.thinking = SimpleNamespace(
                        enabled=False, effort="high")
                    assert active_values("/thinking ") == set()
                    adapter.thinking = SimpleNamespace(
                        enabled=True, effort="ultra")
                    assert active_values("/thinking ") == set()
                finally:
                    adapter.thinking = old_thinking

                # /sandbox mode：当前 mode active；其他 mode 不标记。
                sandbox = by_value("/sandbox mode ")
                assert sandbox["passthrough"].get("active") is True
                for value in ("auto", "docker", "subprocess",
                              "capability_guard"):
                    assert "active" not in sandbox[value], sandbox[value]

                # /verbose 与 /cost-display 共用 onoff_status，必须按命令区分。
                rt._verbose = True
                rt._cost_display = False
                assert active_values("/verbose ") == {"on"}
                assert active_values("/cost-display ") == {"off"}
                assert "active" not in by_value("/verbose ")["status"]
                assert "active" not in by_value("/cost-display ")["status"]
                rt._verbose = False
                rt._cost_display = True
                assert active_values("/verbose ") == {"off"}
                assert active_values("/cost-display ") == {"on"}
                # provider 直接契约：共用 onoff_status 时按各自命令取值，
                # 未知 source 不标记（命令自有 extensions；runtime 无名单）。
                from deeparche.product.orch.command_completion import (
                    COMPLETION_EXTENSION_KEY)

                def own_active(spec_name, source):
                    spec = rt._command_registry().find_command(spec_name)
                    section = ((spec.extensions or {}).get(
                        COMPLETION_EXTENSION_KEY) or {})
                    provider = section.get("active")
                    assert callable(provider), (spec_name, spec.extensions)
                    return tuple(provider(
                        rt._completion_context(), spec_name, source, ""))

                assert own_active("/verbose", "onoff_status") == ("off",)
                assert own_active("/cost-display", "onoff_status") == ("on",)
                assert own_active("/verbose", "onoff_statusx") == ()
        finally:
            approval_presenters._reset_for_tests()
            if rt is not None:
                rt.close()
            shutil.rmtree(work, ignore_errors=True)
    print("✅ P1 active（presenter/provider/model/agent/thinking/sandbox/"
          "verbose/cost-display；按 command/source 区分；未命中不伪造）")


def test_command_candidates_command_owned_extensions():
    """新工具只靠自己的 CommandDef.extensions 提供 active；runtime 不感知。"""
    from deeparche.core.command_grammar import A, G
    from deeparche.core.tools import CommandDef
    from deeparche.product.api import ProductRuntime
    from deeparche.product.orch.command_args import STATIC_ARGS
    from deeparche.product.orch.command_completion import (
        COMPLETION_EXTENSION_KEY)
    from deeparche.tests._test_bootstrap import scoped_user_config

    with scoped_user_config(prefix="contract_owned_ext_home_"):
        work = Path(tempfile.mkdtemp(prefix="contract_owned_ext_ws_"))
        write_config(work, "deeparche.toml", _TOML, encoding="utf-8")
        rt = None
        try:
            with _fake_provider():
                rt = ProductRuntime(
                    provider="fake", api_key="k", work_dir=str(work),
                    sandbox_mode="passthrough", load_env=False)
                att = rt.attach("observer")
                calls = []

                def owned_active(context, command, source, text=""):
                    calls.append((command, source, context is not None))
                    if source != "onoff_status":
                        return ()
                    return ("off",)

                rt._command_registry().add_command(CommandDef(
                    "/ext-demo", "扩展演示：新工具自带 active provider",
                    lambda ctx, arg: None,
                    grammar=G(positionals=(A("onoff_status",),)),
                    extensions={COMPLETION_EXTENSION_KEY: {
                        "active": owned_active}}))

                rows = rt.command_candidates(
                    att.attachment_id, "/ext-demo ")["candidates"]
                by_value = {row["value"]: row for row in rows}
                assert set(by_value) == {
                    value for value, _label, _detail
                    in STATIC_ARGS["onoff_status"]}, by_value
                assert by_value["off"].get("active") is True, by_value
                for value in ("on", "status"):
                    assert "active" not in by_value[value], by_value[value]
                    assert set(by_value[value]) == {
                        "value", "label", "detail"}, by_value[value]
                assert calls and calls[0][0] == "/ext-demo", calls
                assert calls[0][2] is True, calls

                # 既有命令仍由各自 provider 决定（runtime 无 /ext-demo 名单，
                # 也无共享状态污染）：默认 verbose=False ⇒ 只标 off。
                verbose_active = {
                    row["value"] for row in rt.command_candidates(
                        att.attachment_id, "/verbose ")["candidates"]
                    if row.get("active")}
                assert verbose_active == {"off"}, verbose_active
        finally:
            if rt is not None:
                rt.close()
            shutil.rmtree(work, ignore_errors=True)
    print("✅ 命令自有 extensions active（新工具零 runtime 修改；候选形状不变）")


def test_command_candidates_workspace_use_active():
    """P2：`/workspace use` 只标当前 work_dir 候选；不在候选不伪造。"""
    from deeparche.core.command_grammar import quote_token
    from deeparche.product.api import ProductRuntime
    from deeparche.product.orch.command_args import resolve_args
    from deeparche.product.orch.workspaces import entries_for, normalize_path
    from deeparche.tests._test_bootstrap import scoped_user_config

    with scoped_user_config(prefix="contract_active_p2_home_"):
        work = Path(tempfile.mkdtemp(prefix="contract_active_p2_ws_"))
        other = Path(tempfile.mkdtemp(prefix="contract_active_p2_other_"))
        work_norm = normalize_path(str(work))
        other_norm = normalize_path(str(other))
        write_config(
            work, "deeparche.toml",
            _TOML + f"\n[workspace.'{work_norm}']\nname = \"当前工作区\"\n"
                    f"\n[workspace.'{other_norm}']\nname = \"其他工作区\"\n",
            encoding="utf-8")
        rt = None
        try:
            with _fake_provider():
                rt = ProductRuntime(
                    provider="fake", api_key="k", work_dir=str(work),
                    sandbox_mode="passthrough", load_env=False)
                att = rt.attach("observer")

                def rows(text):
                    return rt.command_candidates(
                        att.attachment_id, text)["candidates"]

                def by_value(text):
                    return {row["value"]: row for row in rows(text)}

                # 候选 value/label/detail 与 resolve_args 完全一致（顺序/内容
                # 不变），唯一差异是当前 work_dir 行多可选 active:true。
                expected = [(quote_token(value), label, detail)
                            for value, label, detail in resolve_args(
                                "workspaces",
                                workspaces=entries_for(str(work)))]
                assert [(row["value"], row["label"], row["detail"])
                        for row in rows("/workspace use ")] == expected

                current = quote_token(work_norm)
                other_quoted = quote_token(other_norm)
                use = by_value("/workspace use ")
                assert set(use) == {current, other_quoted}, use
                assert use[current].get("active") is True, use[current]
                assert "active" not in use[other_quoted], use[other_quoted]
                assert set(use[other_quoted]) == {
                    "value", "label", "detail"}, use[other_quoted]

                before_dir = (str(rt.work_dir), rt.session_id)

                # P2 修复：remove/rename 的候选是操作目标，不是当前设置，
                # 任何行都不得带 active；无 subcommand 也不得伪造 active。
                before_files = _file_state(work)
                for negative_text in ("/workspace remove ",
                                      "/workspace rename "):
                    negative = by_value(negative_text)
                    assert set(negative) == {current, other_quoted}, negative
                    assert not any("active" in row
                                   for row in negative.values()), negative_text
                top_level = rows("/workspace ")
                assert top_level, top_level
                assert not any("active" in row for row in top_level), top_level
                assert rows("/workspace nope ") == []
                # 只读：不执行/不切换工作区/不写盘/不建会话。
                assert (str(rt.work_dir), rt.session_id) == before_dir
                assert _file_state(work) == before_files
                assert rt.session_mgr.list_sessions() == []

                # 当前 work_dir 不在候选：不伪造 active（只改声明，不碰 work_dir）。
                write_config(
                    work, "deeparche.toml",
                    _TOML + f"\n[workspace.'{other_norm}']\n"
                            "name = \"其他工作区\"\n",
                    encoding="utf-8")
                before_files = _file_state(work)
                ghost = by_value("/workspace use ")
                assert set(ghost) == {other_quoted}, ghost
                assert not any("active" in row for row in ghost.values()), ghost

                # 只读：不执行 /workspace、不切换工作区、不写盘、不建会话。
                assert (str(rt.work_dir), rt.session_id) == before_dir
                assert rt.work_dir == str(work)
                assert _file_state(work) == before_files
                assert rt.session_mgr.list_sessions() == []
        finally:
            if rt is not None:
                rt.close()
            shutil.rmtree(work, ignore_errors=True)
            shutil.rmtree(other, ignore_errors=True)
    print("✅ P2 /workspace use active（当前 work_dir 标记；不在候选不伪造；"
          "work_dir/写盘/会话不变）")


def test_command_candidates_pending_no_side_effects():
    """pending 会话调用候选只读：不物化会话/不写 sys_command/不落盘。"""
    from deeparche.product.api import ProductRuntime
    from deeparche.tests._test_bootstrap import scoped_user_config

    with scoped_user_config(prefix="contract_active_pending_home_"):
        work = Path(tempfile.mkdtemp(prefix="contract_active_pending_ws_"))
        write_config(work, "deeparche.toml", _TOML, encoding="utf-8")
        rt = None
        try:
            with _fake_provider():
                rt = ProductRuntime(
                    provider="fake", api_key="k", work_dir=str(work),
                    sandbox_mode="passthrough", load_env=False)
                att = rt.attach("observer")
                sessions_dir = Path(rt.session_mgr.sessions_dir)

                def snapshot():
                    if not sessions_dir.exists():
                        return []
                    return sorted(str(path.relative_to(sessions_dir))
                                  for path in sessions_dir.rglob("*"))

                before_files = snapshot()
                before_events = len(rt.components.context.events)
                for text in ("/approval mode ", "/approval mode ma"):
                    assert rt.command_candidates(
                        att.attachment_id, text)["candidates"], text
                assert snapshot() == before_files
                assert len(rt.components.context.events) == before_events
                assert rt.session_mgr.list_sessions() == []
        finally:
            if rt is not None:
                rt.close()
            shutil.rmtree(work, ignore_errors=True)
    print("✅ pending 会话候选只读（无会话目录/无 sys_command/不物化）")


def test_command_candidates_full_token_spans():
    """U4：command.candidates 使用完整 raw + cursor；span 覆盖完整 raw token。"""
    from deeparche.core.command_grammar import quote_token
    from deeparche.product.api import ProductRuntime
    from deeparche.tests._test_bootstrap import scoped_user_config

    with scoped_user_config(prefix="contract_candidates_span_home_"):
        work = Path(tempfile.mkdtemp(prefix="contract_candidates_span_ws_"))
        ws = work / "中文 工作区" / "dir with space"
        ws.mkdir(parents=True)
        ws_norm = os.path.realpath(str(ws))
        write_config(
            work, "deeparche.toml",
            _TOML + f"\n[workspace.'{ws_norm}']\nalias = \"旧 别名 项目\"\n",
            encoding="utf-8")
        rt = None
        try:
            with _fake_provider():
                rt = ProductRuntime(
                    provider="fake", api_key="k", work_dir=str(work),
                    sandbox_mode="passthrough", load_env=False)
                att = rt.attach("observer")
                expected = quote_token(ws_norm)
                assert expected.startswith('"'), expected

                base = "/workspace use "
                start = len(base)
                text = base + expected
                end = len(text)

                def values(payload):
                    return [row["value"] for row in payload["candidates"]]

                # cursor 在末尾（默认）：完整 token span。
                p_end = rt.command_candidates(att.attachment_id, text)
                assert p_end["mode"] == "args"
                assert p_end["command"] == "/workspace"
                assert (p_end["token_start"], p_end["token_end"]) == (
                    start, end), p_end
                assert p_end["raw_prefix"] == expected, p_end
                assert p_end["prefix"] == ws_norm, p_end
                assert expected in values(p_end), values(p_end)

                # cursor 在 token 中间（含中文/路径空格）：span 仍到完整 token 末尾。
                zh_at = expected.index("中文")
                offset = zh_at + len("中文")
                cursor = start + offset
                prefix_mid = expected[1:offset]
                p_mid = rt.command_candidates(
                    att.attachment_id, text, cursor=cursor)
                assert (p_mid["token_start"], p_mid["token_end"]) == (
                    start, end), p_mid
                assert p_mid["raw_prefix"] == text[start:cursor], p_mid
                assert p_mid["prefix"] == prefix_mid, p_mid
                assert "中" in p_mid["prefix"]
                if "\\" in ws_norm:
                    assert "\\" in p_mid["raw_prefix"]
                    assert "\\" in p_mid["prefix"]
                assert expected in values(p_mid), values(p_mid)

                # cursor 在 token 起点：prefix 空，span 仍完整。
                p_start = rt.command_candidates(
                    att.attachment_id, text, cursor=start)
                assert (p_start["token_start"], p_start["token_end"]) == (
                    start, end), p_start
                assert p_start["prefix"] == "" and p_start["raw_prefix"] == ""
                assert expected in values(p_start), values(p_start)

                # 单引号完整 token。
                single = base + f"'{ws_norm}'"
                p_single = rt.command_candidates(att.attachment_id, single)
                assert (p_single["token_start"], p_single["token_end"]) == (
                    start, len(single)), p_single
                assert p_single["raw_prefix"] == f"'{ws_norm}'", p_single
                assert p_single["prefix"] == ws_norm, p_single
                assert expected in values(p_single), values(p_single)

                # 未闭合引号：仍返回完整 token span 与 cursor 前 prefix。
                unclosed = base + expected[:-1]
                p_un = rt.command_candidates(att.attachment_id, unclosed)
                assert (p_un["token_start"], p_un["token_end"]) == (
                    start, len(unclosed)), p_un
                assert p_un["raw_prefix"] == expected[:-1], p_un
                assert p_un["prefix"] == ws_norm, p_un
                assert expected in values(p_un), values(p_un)
                p_un_mid = rt.command_candidates(
                    att.attachment_id, unclosed, cursor=cursor)
                assert (p_un_mid["token_start"],
                        p_un_mid["token_end"]) == (
                    start, len(unclosed)), p_un_mid
                assert p_un_mid["prefix"] == prefix_mid, p_un_mid

                # 多 token：cursor 在第一个参数词中间/末尾，span 不吞后续 token。
                rename_base = "/workspace rename "
                rename_text = f'{rename_base}{expected} "新 别名"'
                r_start = len(rename_base)
                r_end = r_start + len(expected)
                p_multi = rt.command_candidates(
                    att.attachment_id, rename_text,
                    cursor=r_start + offset)
                assert (p_multi["token_start"], p_multi["token_end"]) == (
                    r_start, r_end), p_multi
                assert p_multi["prefix"] == prefix_mid, p_multi
                assert expected in values(p_multi), values(p_multi)
                p_multi_end = rt.command_candidates(
                    att.attachment_id, rename_text, cursor=r_end)
                assert (p_multi_end["token_start"],
                        p_multi_end["token_end"]) == (
                    r_start, r_end), p_multi_end
                assert p_multi_end["prefix"] == ws_norm, p_multi_end
                assert expected in values(p_multi_end), values(p_multi_end)
        finally:
            if rt is not None:
                rt.close()
            shutil.rmtree(work, ignore_errors=True)
    print("✅ command.candidates 完整 raw token span（引号/反斜杠/中文/空格/"
          "多token/未闭合/光标中间与末尾）")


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
    """Snapshot 单一契约：尾页 transport 字段 + view_epoch/latest_seq，无 version。"""
    from dataclasses import fields

    import deeparche.product.api as api_pkg
    from deeparche.product.api import SessionRef, Snapshot

    ref = SessionRef("/w", "s", 1)
    snap = Snapshot(ref, 0, {}, "t")
    assert snap.before_cursor is None and snap.has_more is False
    assert snap.view_epoch == 0 and snap.latest_seq == 0
    names = [f.name for f in fields(Snapshot)]
    assert names[:4] == ["session_ref", "cursor", "state", "ts"]
    assert names[4:6] == ["before_cursor", "has_more"]
    assert names[-2:] == ["view_epoch", "latest_seq"]
    assert "version" not in names
    # P4：旧 EventBatch 已删除（事件页统一 PageResult/EventPageMeta）。
    assert not hasattr(api_pkg, "EventBatch")
    print("✅ Snapshot 单一契约（before_cursor/has_more/view_epoch/latest_seq；无 version）")


def test_readonly_docs_capability_matrix_surface():
    """OUT-000730：CONTRACT/README/feature_tree 文档化只读能力矩阵/限制/示例。"""
    package = code_dir / "deeparche"
    root = code_dir.parent
    package_readme = package / "README.md"
    arch = package / "ARCHITECTURE.md"
    root_readme = root / "README.md"
    feature_trees = [
        package / "docs" / "feature_tree.html",
        root / "docs" / "feature_tree.html",
    ]
    contracts = {
        "CONTRACT": CONTRACT.read_text(encoding="utf-8"),
        "integration": INTEGRATION.read_text(encoding="utf-8"),
        "package README": package_readme.read_text(encoding="utf-8"),
        "root README": root_readme.read_text(encoding="utf-8"),
        "ARCHITECTURE": arch.read_text(encoding="utf-8"),
    }
    for name, text in contracts.items():
        for token in (
            "session.read", "SessionReadHandle", "read_only_live_unavailable",
            "live=False", "read_only", "跨进程", "子代理",
        ):
            assert token in text, f"{name} 缺少只读契约术语: {token}"
    for name in ("CONTRACT", "integration", "ARCHITECTURE"):
        for token in (
            "能力矩阵", "runtime_attached", "read_only_unsupported",
            "writer lease",
        ):
            assert token in contracts[name], (
                f"{name} 缺少只读能力矩阵/限制术语: {token}")
    for path in feature_trees:
        assert path.is_file(), path
        text = path.read_text(encoding="utf-8")
        for token in (
            "session.read", "SessionReadHandle", "read_only_live_unavailable",
            "live=False", "能力矩阵", "跨进程", "子代理",
        ):
            assert token in text, f"{path.name} 缺少只读契约术语: {token}"
    print("✅ 只读会话视图文档矩阵（CONTRACT/README/ARCH/feature_tree）一致")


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
        test_event_targets_full_journal_source,
        test_command_candidates_sessions_resume_view,
        test_event_candidates_full_rows_cache,
        test_command_candidates_sessions_ttl_cache,
        test_command_candidates_agents_api_live,
        test_command_candidates_agents_api_settings_snapshot,
        test_agent_candidates_api_cli_live_parity,
        test_command_candidates_business_commands_real_data,
        test_command_candidates_approval_mode_active,
        test_command_candidates_active_p1_state_commands,
        test_command_candidates_command_owned_extensions,
        test_command_candidates_workspace_use_active,
        test_command_candidates_pending_no_side_effects,
        test_command_candidates_full_token_spans,
        test_approval_presenter_compat,
        test_runtime_min_smoke_mock_llm,
        test_cli_import_guard,
        test_cli_channel_no_private_command_bypass,
        test_cli_exception_categories,
        test_cli_import_guard_synthetic,
        test_readonly_docs_capability_matrix_surface,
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
