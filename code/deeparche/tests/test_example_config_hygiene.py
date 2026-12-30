#!/usr/bin/env python3
"""配置示例卫生守卫（OUT-000327）。

当前模板 `examples/config/*.example.toml` 只承载当前事实；`HISTORY.md`
只承载历史时间线。本守卫机械检查：

1. 每个当前模板可 `tomllib` 解析，且首行有 HISTORY 指针；
2. 当前模板无 ISO 日期 / 旧 section / 旧权限字段 / 历史叙事标记；
3. HISTORY.md 存在、不是 TOML、未注册为示例资产；
4. `init --examples all` 不复制 HISTORY；`config_info` 当前答案不含 HISTORY；
5. 当前资产集合完整（5 个当前资产），HISTORY 不进入 init/current 查询。

不检查产品文档全库——只约束 `examples/config` 的资产边界。
"""

from __future__ import annotations

import os
import re
import sys
import tempfile
import tomllib
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
sys.path.insert(0, str(Path(__file__).parent))

from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402,F401

_FAKE_HOME = tempfile.mkdtemp(prefix="out327_home_")
os.environ["HOME"] = _FAKE_HOME
os.environ["USERPROFILE"] = _FAKE_HOME
os.environ["APPDATA"] = _FAKE_HOME

from deeparche.core.tools import ToolRegistry  # noqa: E402
from deeparche.product.assets import example_assets as ea  # noqa: E402
from deeparche.product.orch.actions.config import init_config  # noqa: E402
from deeparche.product.orch.config import resolve_bootstrap_target  # noqa: E402
from deeparche.product.tools.registry import register_product_tools  # noqa: E402

CONFIG_DIR = code_dir / "deeparche" / "examples" / "config"
TEMPLATES = sorted(CONFIG_DIR.glob("*.example.toml"))
POINTER = "# 历史/迁移/旧键说明：见同目录 HISTORY.md"
DATE_RE = re.compile(r"\b20\d{2}-[01]\d-[0-3]\d\b")
OLD_SECTION_RE = re.compile(r"\[(?:profiles|global|runtime|safety)(?:\.[^\]]*)?\]")
OLD_FIELD_RE = re.compile(r"builtin_deny|permissions\.local|\b[a-z0-9_]+_(?:extend|replace)\b")
NARRATIVE_RE = re.compile(r"此前|已删除|已废弃|已移除|迁移|兼容|旧|无别名")
RECALL_NARRATIVE_RE = re.compile(r"\[tools\.recall\]|\brecall\b", re.IGNORECASE)
OLD_DEFAULT_NARRATIVE_RE = re.compile(
    r"原[^\n]{0,24}(?:recall|memory|memory_docs)[^\n]{0,16}默认"
    r"|原[^\n]{0,12}默认[^\n]{0,24}(?:recall|memory|memory_docs)"
    r"|原[^\n]{0,12}默认[^\n]{0,16}\d+\s*/\s*\d+",
    re.IGNORECASE)
NARRATIVE_PATTERNS = (
    ("历史叙事", NARRATIVE_RE),
    ("recall 旧键", RECALL_NARRATIVE_RE),
    ("旧默认对比", OLD_DEFAULT_NARRATIVE_RE),
)
OLD_FILE_TOOL_RE = re.compile(
    r"file_(?:read|write|edit|grep|glob)\b|\bfile_\*")
V1_ORIGINAL = (
    "# 统一记忆能力表：四键服务 memory / memory_docs 两工具；原 [tools.recall] 节与键\n"
    "# 已移除，作为未知键忽略（不告警、无别名）；共享默认 10/400（原 recall 默认\n"
    "# 50/1000）。"
)


def _narrative_hits(text: str) -> list[str]:
    hits: list[str] = []
    for label, pattern in NARRATIVE_PATTERNS:
        hits.extend(f"{label}:{m}" for m in pattern.findall(text))
    return hits


def _body(text: str) -> str:
    """去掉首行 HISTORY 指针后的正文（指针本身含“迁移/旧”，是唯一白名单）。"""
    lines = text.splitlines()
    assert lines and lines[0] == POINTER, f"首行缺 HISTORY 指针: {lines[:1]}"
    return "\n".join(lines[1:])


def test_templates_parse_current_only():
    assert len(TEMPLATES) == 5, TEMPLATES
    for p in TEMPLATES:
        text = p.read_text(encoding="utf-8")
        tomllib.loads(text)                 # 当前模板必须可解析
        body = _body(text)
        assert not DATE_RE.search(body), f"{p.name} 含 ISO 日期"
        assert not OLD_SECTION_RE.search(body), f"{p.name} 含旧 section"
        assert not OLD_FIELD_RE.search(body), f"{p.name} 含旧权限字段"
        hits = _narrative_hits(body)
        assert not hits, f"{p.name} 含历史叙事标记: {hits}"


def test_history_narrative_guard_rejects_v1_and_passes_current():
    """历史叙事守卫负向自测：V1 原文必须命中；当前模板/历史功能语义放行。"""
    assert _narrative_hits(V1_ORIGINAL), "守卫未捕获 V1 历史叙事原文"
    for sample in (
        "原 [tools.recall] 节与键已移除",
        "已移除",
        "无别名",
        "共享默认 10/400（原 recall 默认 50/1000）",
        "原默认 50/1000",
    ):
        assert _narrative_hits(sample), f"负向样例未命中：{sample!r}"
    for sample in (
        "输出历史最大条目数",
        "请求投影历史与事件历史",
        "费用历史快照",
        "历史展示",
    ):
        assert not _narrative_hits(sample), f"当前历史功能语义被误伤：{sample!r}"

    deeparche = (CONFIG_DIR / "deeparche.example.toml").read_text(encoding="utf-8")
    memory_block = deeparche.split("[tools.memory]", 1)[1].split("\n[", 1)[0]
    assert not _narrative_hits(memory_block), _narrative_hits(memory_block)
    for key in ("search_limit", "snippet_chars", "file_max_bytes",
                "footer_reserve"):
        assert key in memory_block, key
    assert "recall" not in memory_block.casefold()
    for p in TEMPLATES:
        assert not _narrative_hits(_body(p.read_text(encoding="utf-8"))), p.name
    print("✅ 历史叙事守卫：V1 原文负向命中；当前模板/历史功能语义放行")


ACTIVE_KEY_FLOORS = {
    # 可选外部副作用段（MCP/workspace/Feishu/agents.directories/skills.directories）
    # 默认注释，故 active 键为 163；下面另有显式“不可再出现”守卫。
    "deeparche.example.toml": 163,
    "permissions.example.toml": 3,
    "agent.example.toml": 3,
    "tool.example.toml": 5,
    "channel.example.toml": 4,
}

#: 三个中性模板的 active 集合（其余字段必须注释；floor 之外再锁语义）。
REQUIRED_ACTIVE = {
    "agent.example.toml": {"agent.name", "agent.description", "agent.mode"},
    "tool.example.toml": {
        "tool.name", "tool.tools", "tool.description", "tool.entry",
        "tool.commands",
    },
    "channel.example.toml": {
        "channel.name", "channel.description", "channel.source",
        "channel.enabled",
    },
}

#: 不得激活的字段（前缀匹配——任何子键都算命中）。
FORBIDDEN_ACTIVE_PREFIXES = {
    "agent.example.toml": (
        "agent.execution_mode", "agent.max_turns", "agent.persistent",
        "agent.temperature", "agent.top_p", "agent.stop",
        "agent.frequency_penalty", "agent.presence_penalty",
        "agent.extra_body", "agent.extra_kwargs",
        "hooks", "mcp", "prompts", "model_calls", "skills", "tools",
    ),
    "tool.example.toml": (
        "tool.prefix", "tool.config_requires", "tool.enabled",
    ),
    "channel.example.toml": (
        "channel.capabilities", "channel.entry", "channel.tools",
        "channel.start_hint",
    ),
}

#: 示例正文不得出现的产品/角色特定词（active 值 + 注释都算推荐）。
PRODUCT_SPECIFIC_TOKENS = ("reviewer", "hello")


def test_optional_external_side_effects_default_off():
    """F18：可选外部副作用段默认不进入 active 配置。"""
    data = tomllib.loads(
        (CONFIG_DIR / "deeparche.example.toml").read_text(encoding="utf-8"))
    assert "workspace" not in data, "workspace 示例必须默认注释"
    assert "agents" not in data, "[agents] directories 必须默认注释"
    assert "skills" not in data, "[skills] directories 必须默认注释"
    assert "mcp" not in data, "MCP 示例必须默认注释"
    assert "supervisor" not in data, "[supervisor] 示例必须默认注释"
    assert "feishu_notify" not in data.get("tools", {}), \
        "Feishu targets 必须默认注释"
    text = (CONFIG_DIR / "deeparche.example.toml").read_text(encoding="utf-8")
    assert "/reload" in text, "示例应记录 always-on /reload（P2b）"
    assert "@playwright/mcp@0.0.86" in text, "MCP 示例 pin 必须为 0.0.86"
    assert "0.0.38" not in text, "不得残留旧 Playwright MCP pin"
    print("✅ F18：MCP/workspace/Feishu/agents/skills 默认关闭；pin 0.0.86")


def _flatten_keys(data, prefix=""):
    out = {}
    for k, v in data.items():
        path = f"{prefix}.{k}" if prefix else k
        out.update(_flatten_keys(v, path) if isinstance(v, dict) else {path: v})
    return out


def test_current_keys_and_no_pseudo_keys():
    """三个中性模板：active 集合精确 + 必需/禁用字段语义断言。

    只降 floor 不够：示例仍可能重新长回非中性推荐。本守卫同时锁定：
    - agent active = name/description/mode；tool = name/tools/description/
      entry/commands；channel = name/description/source/enabled=false；
    - 可选副作用/策略/能力段必须注释；
    - 正文不得出现产品/角色特定词（reviewer/hello）。
    """
    for p in TEMPLATES:
        text = p.read_text(encoding="utf-8")
        data = tomllib.loads(text)
        flat = _flatten_keys(data)
        n = len(flat)
        assert n >= ACTIVE_KEY_FLOORS[p.name], (
            f"{p.name} active key 缩水：{n} < {ACTIVE_KEY_FLOORS[p.name]}")
        required = REQUIRED_ACTIVE.get(p.name)
        if required is None:
            continue
        assert set(flat) == required, (
            f"{p.name} active 集合必须为 {sorted(required)}；实际 {sorted(flat)}")
        for prefix in FORBIDDEN_ACTIVE_PREFIXES.get(p.name, ()):
            hits = [k for k in flat
                    if k == prefix or k.startswith(prefix + ".")]
            assert not hits, f"{p.name} 不得激活 {prefix}：{hits}"
        body = _body(text).casefold()
        for token in PRODUCT_SPECIFIC_TOKENS:
            assert token not in body, f"{p.name} 含产品特定词: {token}"

    agent = tomllib.loads(
        (CONFIG_DIR / "agent.example.toml").read_text(encoding="utf-8"))
    assert agent["agent"]["mode"] == "all"
    assert agent["agent"]["name"] != "reviewer"
    tool = tomllib.loads(
        (CONFIG_DIR / "tool.example.toml").read_text(encoding="utf-8"))
    assert isinstance(tool["tool"]["tools"], list) and tool["tool"]["tools"]
    assert isinstance(tool["tool"]["commands"], list)
    channel = tomllib.loads(
        (CONFIG_DIR / "channel.example.toml").read_text(encoding="utf-8"))
    assert channel["channel"]["enabled"] is False
    assert "capabilities" not in channel["channel"]

    for a, section in ea.all_sections():
        names = {k.name for k in section.keys}
        assert "X_mode" not in names, (a.pkg_rel, section.name, names)
        assert "replace" not in names, (a.pkg_rel, section.name, names)
    print("✅ 三个中性模板：active 3/5/4 + 必需/禁用字段 + 无 X_mode/replace 伪键")


def test_default_example_has_no_active_shell_allow():
    """默认 permissions 示例：五条显式文件工具 allow；不授予命令免审批。"""
    text = (CONFIG_DIR / "permissions.example.toml").read_text(encoding="utf-8")
    active_shell_allow = re.findall(
        r'^\s*\{\s*action\s*=\s*"shell_execute"[^}]*effect\s*=\s*"allow"',
        text, re.MULTILINE)
    assert not active_shell_allow, active_shell_allow
    assert not OLD_FILE_TOOL_RE.search(text), (
        f"permissions 当前模板含旧文件工具名: "
        f"{OLD_FILE_TOOL_RE.findall(text)}")
    active_actions = re.findall(
        r'^\s*\{\s*action\s*=\s*"([^"]+)"', text, re.MULTILINE)
    assert active_actions == ["read", "write", "edit", "grep", "glob"], (
        active_actions)
    for action in active_actions:
        assert re.search(
            rf'^\s*\{{\s*action\s*=\s*"{action}"[^}}]*effect\s*=\s*"allow"',
            text, re.MULTILINE), action
    print("✅ 默认示例：五条显式文件工具 allow；无 active shell allow")


def test_current_examples_have_no_legacy_file_tool_names():
    """当前模板与 dev 示例不得出现旧文件工具名/通配。"""
    for p in TEMPLATES:
        body = _body(p.read_text(encoding="utf-8"))
        hits = OLD_FILE_TOOL_RE.findall(body)
        assert not hits, f"{p.name} 含旧文件工具名: {hits}"
    examples = code_dir / "deeparche" / "examples"
    paths = (sorted((examples / "dev").rglob("*.py"))
             + sorted((examples / "dev").rglob("*.toml")))
    checked = 0
    for p in paths:
        if "__pycache__" in p.parts:
            continue
        hits = OLD_FILE_TOOL_RE.findall(p.read_text(encoding="utf-8"))
        assert not hits, f"{p.relative_to(examples)} 含旧文件工具名: {hits}"
        checked += 1
    assert checked >= 10, checked
    print(f"✅ 当前模板/示例无旧文件工具名（{checked} 个 dev 文件）")


def test_history_is_not_asset_and_not_copied():
    history = CONFIG_DIR / "HISTORY.md"
    assert history.is_file(), history
    assert history.read_text(encoding="utf-8").lstrip().startswith("# DeepArche 配置历史")
    assert not history.name.endswith(".toml")
    assert all(a.pkg_rel != "examples/config/HISTORY.md" for a in ea.assets())
    assert ea.locate_by_name("HISTORY.md") is None
    assert all("HISTORY" not in str(t) for _a, t in ea.init_targets(Path(".")))
    assert "HISTORY.md" not in ea.pkg_rel_of("config")

    with tempfile.TemporaryDirectory(prefix="out327_init_") as td:
        resolved = resolve_bootstrap_target(td, "local", interactive=False)
        init_config(resolved, examples=("all",), emit=lambda *_a, **_k: None)
        produced = list(Path(resolved.directory).rglob("HISTORY.md"))
        assert not produced, produced
        # 当前资产全部生成（工具包是目录资产，按 index_file 判定）
        for a in ea.assets():
            assert (Path(resolved.directory) / a.target).exists(), a.target


def test_history_entries_and_public_boundary():
    """HISTORY 保留配置变更时间线，且不暴露内部工单 ID。"""
    text = (CONFIG_DIR / "HISTORY.md").read_text(encoding="utf-8")
    assert "2026-11-17" in text
    assert "2026-12-19" in text
    assert "2026-12-29" in text
    assert "[tools.memory]\n# 统一记忆能力表" not in text, "HISTORY 不得复制当前模板"
    for mapping in ("`file_read` → `read`", "`file_write` → `write`",
                    "`file_edit` → `edit`", "`file_grep` → `grep`",
                    "`file_glob` → `glob`"):
        assert mapping in text, mapping
    for needle in ("media_exts_mode", "ignore_files_mode", "replace",
                   "[tools.recall]", "[tools.memory]", "search_limit",
                   "snippet_chars", "file_max_bytes", "footer_reserve",
                   "documents/", ".state/memory.json"):
        assert needle in text, needle
    for internal in ("OUT-", "PLAN-", "REVIEW-", "DEC-", "REPORT-"):
        assert internal not in text, internal
    print("✅ HISTORY 含 11-17 / 12-19 / 2026-12-29 变更；无内部工单 ID")


RETIRED_COMMENT_RE = re.compile(
    r"\[session\]"
    r"|\bwal_fsync\b"
    r"|\bjournal_reasoning\b"
    r"|\bwal_max_bytes\b"
    r"|/persistent[^\n]*\b(?:update|drop)\b"
    r"|/approval\s+(?:full|reviewer|manual|config)\b"
    r"|/skills\s+get\b"
    r"|/config\s+get\b"
    r"|/todo\s+(?:update|delete|done)\b"
    r"|\bgoal_done\b"
)

#: 旧审批键静态守卫（T3 2026-12-25）：只扫活跃模板，不进入运行时。
#: 旧键 `[approval].enabled` 运行时作为未知键忽略（不读取/不告警/不报错）；
#: 本守卫只防“旧键回流活跃模板”，不承诺任何运行时拒绝行为。
SECTION_HEADER_RE = re.compile(r"^\s*#*\s*\[([^\]]+)\]\s*$")
LEGACY_APPROVAL_KEY_RE = re.compile(r"^\s*#*\s*enabled\s*=")
LEGACY_APPROVAL_GUARD_MSG = (
    "发现旧审批键 [approval].enabled：{path}:{line}\n"
    "当前唯一键是 [approval].tool_confirmation；运行时不会读取旧键"
    "（作为未知键忽略，不警告、不报错）。\n"
    "守卫原因：T1/T2 重命名迁移——防止旧键回流入活跃模板。\n"
    "该旧键当前未被赋予新语义：请删除或移入 HISTORY.md。\n"
    "若未来旧键被赋予新语义，应关闭本守卫并记录决策。"
)


def _legacy_approval_key_hits(text: str) -> list[tuple[int, str]]:
    """返回 `[approval]` 节内 `enabled` 旧键的 (行号, 原文)——含注释示例。"""
    hits: list[tuple[int, str]] = []
    section = ""
    for lineno, raw in enumerate(text.splitlines(), 1):
        header = SECTION_HEADER_RE.match(raw)
        if header:
            section = header.group(1).strip().casefold()
            continue
        if section == "approval" and LEGACY_APPROVAL_KEY_RE.match(raw):
            hits.append((lineno, raw.strip()))
    return hits


def test_active_templates_have_no_legacy_approval_key():
    """静态守卫：活跃配置模板不得回流 [approval].enabled（不扫 HISTORY）。"""
    assert _legacy_approval_key_hits("[approval]\nenabled = true\n"), \
        "守卫未命中旧键样例"
    assert not _legacy_approval_key_hits(
        "[model_calls.reviewer]\nenabled = true\n"), \
        "守卫不得越界到其他节的 enabled"
    assert not _legacy_approval_key_hits(
        "#   [approval]\n#   tool_confirmation = true\n"), \
        "守卫不得误报当前键"
    history = CONFIG_DIR / "HISTORY.md"
    assert history.is_file() and history.suffix == ".md", history
    for p in sorted(CONFIG_DIR.glob("*.toml")):
        hits = _legacy_approval_key_hits(p.read_text(encoding="utf-8"))
        assert not hits, "\n".join(
            LEGACY_APPROVAL_GUARD_MSG.format(
                path=p.relative_to(code_dir), line=lineno)
            for lineno, _raw in hits)
    print("✅ 活跃模板旧审批键守卫（只扫 examples/config/*.toml；HISTORY 不扫描）")


def _retired_comment_hits(text: str) -> list[str]:
    return RETIRED_COMMENT_RE.findall(text)


def _runtime_command_errors(text: str, known: set[str]) -> list[str]:
    block = text.split("# runtime 命令", 1)
    if len(block) != 2:
        return ["缺 runtime 命令注释块"]
    block = block[1].split("# CLI 本地", 1)[0]
    cmds = set(re.findall(r"/([a-z][a-z0-9_-]*)", block))
    errors: list[str] = []
    if "notices" not in cmds:
        errors.append("runtime 命令清单缺 /notices")
    if "reload" in cmds and not re.search(
            r"#\s*/reload[^\n]*(?:hot_reload|always-on|条件)", block):
        errors.append("/reload 未标注 always-on/hot_reload 条件")
    unknown = sorted(c for c in cmds
                     if c not in known and c not in {"notices", "reload", "tools"})
    if unknown:
        errors.append(f"runtime 清单含未注册/已删除命令：{unknown}")
    return errors


def test_comment_level_current_template_guard():
    """OUT-000428：注释级 retired token 命中；HISTORY/首行指针白名单。"""
    pointer = POINTER
    negative_samples = [
        "[session]\n",
        "wal_fsync = \"interval\"\n",
        "journal_reasoning = true\n",
        "wal_max_bytes = 1048576\n",
        "/persistent list|show|add|update|drop\n",
        "/approval full\n",
        "/approval config\n",
        "/skills get demo\n",
        "/config get display.verbose\n",
        "/todo done t1\n",
        "goal_done = \"x\"\n",
    ]
    for sample in negative_samples:
        assert _retired_comment_hits(sample), f"负向样例未命中：{sample!r}"
    assert not _retired_comment_hits(pointer)
    history = (CONFIG_DIR / "HISTORY.md").read_text(encoding="utf-8")
    assert _retired_comment_hits(history), "HISTORY 应保留历史（但不得被模板扫描）"
    for p in TEMPLATES:
        hits = _retired_comment_hits(_body(p.read_text(encoding="utf-8")))
        assert not hits, f"{p.name} 注释仍有 retired token：{hits}"
    print("✅ 注释级 retired token 守卫（当前模板无命中；HISTORY/指针白名单）")


def test_runtime_command_comment_matches_registry():
    """OUT-000428：命令注释与当前注册表/本地 spec 同源。"""
    from deeparche.product.cli.commands import LOCAL_SPECS
    from deeparche.scripts.check_command_completion import build_command_registry

    with tempfile.TemporaryDirectory(prefix="out428_cmd_") as td:
        reg, _notes = build_command_registry(td)
        known = {c.name.lstrip("/") for c in reg.list_commands()}
        known |= {name.lstrip("/") for name in LOCAL_SPECS}
    text = (CONFIG_DIR / "deeparche.example.toml").read_text(encoding="utf-8")
    bad = _runtime_command_errors(text, known)
    assert not bad, bad
    # 负向：缺 /notices、旧名都要能被守卫发现
    assert _runtime_command_errors(
        text.replace(" /notices", ""), known), "缺 /notices 未命中"
    assert _runtime_command_errors(
        text.replace("/workspace", "/reload-old"), known), "旧命令未命中"
    print("✅ runtime 命令清单同源（/notices + /reload 条件标注）")


def test_examples_no_old_user_config_path_and_key_gates():
    """OUT-000428：examples 无旧路径；agent/subagent 不是 config/API_KEY 推断。"""
    examples = code_dir / "deeparche" / "examples"
    for p in sorted(examples.rglob("*.py")) + sorted(examples.rglob("*.example.toml")):
        text = p.read_text(encoding="utf-8")
        assert "~/.config/deeparche" not in text, p
    agent = (examples / "dev" / "product" / "quickstart_agent.py").read_text(
        encoding="utf-8")
    subagent = (examples / "dev" / "product" / "quickstart_subagent.py").read_text(
        encoding="utf-8")
    for name, src in (("agent", agent), ("subagent", subagent)):
        assert "resolve_api_key" in src and "load_providers" in src, name
        assert "bool(os.environ.get(\"API_KEY\"))" not in src, name
    assert "resolve_api_key" in (
        examples / "dev" / "product" / "quickstart_api.py").read_text(
            encoding="utf-8")
    print("✅ examples 旧路径零命中；agent/subagent 使用实际 provider key 门")


def test_config_info_current_has_no_history():
    with tempfile.TemporaryDirectory(prefix="out327_info_") as td:
        reg = ToolRegistry()
        register_product_tools(reg, work_dir=td)
        fn = reg.get("config_info").fn
        current = fn(topic="config")
        assert "HISTORY" not in current, current[:300]
        perms = fn(topic="permissions")
        assert "HISTORY" not in perms, perms[:300]
        assert "唯一规则表（active）" in perms, perms[:300]
        missing = fn(topic="history")
        assert "未命中" in missing and "不编造" in missing, missing[:300]
        # 当前节只来自当前模板
        current_sections = {s.name for _a, s in ea.all_sections()}
        assert "history" not in {s.lower() for s in current_sections}
        assert {"agent", "permissions", "subagent"} <= current_sections
        assert any(s.startswith("providers.") for s in current_sections)
    print("✅ 配置示例卫生：current-only / HISTORY 不入资产 / init 不复制 / config_info 不返回历史")


if __name__ == "__main__":
    setup_stdout()
    test_templates_parse_current_only()
    test_history_narrative_guard_rejects_v1_and_passes_current()
    test_current_keys_and_no_pseudo_keys()
    test_optional_external_side_effects_default_off()
    test_default_example_has_no_active_shell_allow()
    test_current_examples_have_no_legacy_file_tool_names()
    test_history_is_not_asset_and_not_copied()
    test_history_entries_and_public_boundary()
    test_comment_level_current_template_guard()
    test_active_templates_have_no_legacy_approval_key()
    test_runtime_command_comment_matches_registry()
    test_examples_no_old_user_config_path_and_key_gates()
    test_config_info_current_has_no_history()
    print("\n配置示例卫生测试全部通过 ✅")
