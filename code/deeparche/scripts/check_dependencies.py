#!/usr/bin/env python3
"""
DeepArche 模块化架构的依赖检查器。

验证以下规则：
- Core 层不依赖其他层
- LLM 层只依赖 Core
- Orch 层只依赖 Core + LLM
- CLI 层可依赖所有层
- 不存在循环依赖

平台纯度守卫（S1 2026-09-12——ratchet 白名单，配合"平台/产品分层重构"）：
- 平台层（core/llm/orch/builtin）零 `.deeparche` 字面量（约定只属于产品层）；
- 平台层不得 import `deeparche.product`；
- 产品子域方向：product/orch ↛ product.api/product.cli/product.host/product.process；
  product/api ↛ product.cli/product.host/product.process；
  product/channels ↛ product.api/product.host/product.process（渠道只经 harness）；
  product/harness ↛ product.process；
  product/host 只允许 product.api（低层 owner/display，不得 harness/orch/
  channels/cli/process/tools/manifest/agents/assets）；
  product/process ↛ product.cli/product.host。
现状违规以 `purity_whitelist.json` 冻结（每条必须与实测一致）；随重构搬迁
逐条缩小，清空即边界达成。
"""

import ast
import json
import re
import sys
from pathlib import Path
from collections import defaultdict
from typing import Any

# Windows 控制台默认 GBK，无法输出 emoji（UnicodeEncodeError）。
# 统一将 stdout 切换为 UTF-8，保证跨平台可用。
if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

# 层依赖规则（2026-08-05 四层架构：core → llm → orch → api → cli/tui）
# 2026-08-16：TUI 归档（code/archived/tui——冻结重设计；发行包不含）
# 2026-09-12：平台/产品分层重构——平台=core/llm/orch/builtin（零约定）；
#   产品=product（可用全平台）；api/cli 已收编进 product（S2）——
#   保留规则条目仅为历史兼容（对应目录不存在时自动跳过）
LAYER_RULES = {
    "core": set(),  # 无依赖
    "llm": {"core"},  # 仅 Core
    # orch（平台·通用编排）：依赖 core+llm——**不得**依赖 product/builtin
    "orch": {"core", "llm"},
    # api（展示服务层）：消费 core 事件/过滤 + llm 适配 + orch 动作——
    # 不依赖 cli/tui/builtin（展示注入经 CommandContext 回调——反向依赖禁止）
    "api": {"core", "llm", "orch"},
    "cli": {"core", "llm", "orch", "builtin", "api"},  # 所有层 + api
    "builtin": {"core"},  # 平台通用工具——仅 Core（约定工具归 product/tools）
    # protocols（**接入入口**协议包，2026-10-14）：只依赖 core。
    # **非 harness 内核**——内核链不得依赖它（它不在任何内核层的 allowed
    # 集合里 ⇒ 本表判定自动拦截）；供 builtin / product 使用。
    "protocols": {"core"},
    # product（产品层，S2/S3 落地）：可用全平台 + **接入入口协议包**
    # （`protocols`：非 LLM 模型协议入口——2026-10-14 批2）
    "product": {"core", "llm", "orch", "builtin", "protocols"},
}

# 平台层（纯度守卫范围）
PLATFORM_LAYERS = ("core", "llm", "orch", "builtin")
WHITELIST_FILE = Path(__file__).parent / "purity_whitelist.json"

# 产品 → 平台契约面白名单（B4 2026-09-12——纪律 2 机械保障：ratchet）：
# product 只允许 import 下列平台模块（前缀匹配——子模块同源）；需要新的
# 平台依赖时：先扩契约（CONTRACT.md + 本清单）再使用——不得绕过内部。
# 清单=当前真实导入面（实测收集）；新增即失败（比"事后审计"可靠）。
PRODUCT_PLATFORM_ALLOWED = (
    # 2026-10-19：原子替换**有界重试**单源（`replace_with_retry`）。产品面
    # 三处原子写（审批总线 / 配置写入 / 工具状态）此前各写裸 `os.replace`
    # ⇒ Windows 瞬时占用让整次写入失败（审批总线实测 3 次 flake）。
    # 重试逻辑只能在 core（orch/builtin 共同可见的唯一层）⇒ 扩契约。
    "deeparche.core.approval",   # M1.2c：审批端口协议（产品 service 实现）
    "deeparche.core.atomic",
    # 2026-12-07：输入历史跨进程锁复用 core OS 锁原语（session 租约同源）。
    "deeparche.core.file_lock",
    "deeparche.core.background",
    # S3 2026-09-24：产品摘要适配器实现 Summarizer 协议（SystemModelSummarizer
    # ——压缩摘要单源；CONTRACT.md 已列 Summarizer 为稳定面）
    "deeparche.core.call_grant",   # M1.3a：运行期工具调用授权（scope 拥有）
    "deeparche.core.call_lease",   # M1.3b：资源/生命周期租约（scope 拥有）
    "deeparche.core.tool_host",    # P6.1：独立进程工具宿主（scope 拥有）
    "deeparche.orch.supervisor",   # P6.2：本地 supervisor（产品 CLI 托管）
    "deeparche.core.compaction",
    "deeparche.core.context",
    "deeparche.core.command_grammar",  # OUT-420：slash 语法纯数据/lexer/parser
    "deeparche.core.environment",   # OUT-000316：命令面审批取当前 shell 名
    # OUT-000342 Phase 2：展示页读取复用有界事件窗口纯契约（EventPage/
    # EventCursor/EventArchive/validate_page_limit——core 零 IO）。
    "deeparche.core.event_window",
    "deeparche.core.request_cleanup",
    "deeparche.core.hooks",
    # D2 2026-10-16：用户通道**注入文案**单源（`inject_text` + 键集）——产品
    # 侧（assembly 的子代理指引段 / capabilities / goal / turn_boundary）要读
    # 生效文案就必须能引用它（键集单源在平台，产品只传值，不读配置）。
    "deeparche.core.inject_texts",
    "deeparche.core.invariants",
    "deeparche.core.loop",
    "deeparche.core.media",
    "deeparche.core.permission",
    # 2026-10-21（Phase 2）：常驻进程表收口——CLI / ProductRuntime 退出时
    # 调 `stop_all_processes(work_dir)`；进程生命周期单源在 core.process。
    "deeparche.core.process",
    "deeparche.core.sandbox",
    "deeparche.core.state",   # 工具状态存储协议（product/tools/_state 实现它）
    "deeparche.core.tools",
    # PLAN-000401：工具执行耗时纯投影（EventLog → ToolTiming）；产品展示面
    # （transcript_view / Snapshot / history_page）读取同源 timing，不新增
    # 第二测量源。
    "deeparche.core.tool_timing",
    "deeparche.core.types",
    "deeparche.llm.adapter",
    "deeparche.llm.fallback",  # 批 A 2026-09-18：产品装配注入 FallbackLLM 链
    "deeparche.llm.pricing",
    # 2026-10-16：**连接层默认值单源**（`DEFAULT_TIMEOUT_S` 等）——通道 C 单次
    # 调用要"超时取单源"就必须能读到它（此前 product 侧各写一份 30/90，
    # 与连接层 120s 三处不一致；见 .tasks 对"无背书常量"的审计纪律）。
    "deeparche.llm.constants",
    "deeparche.builtin.command_surface",  # OUT-000316：命令面 parser（产品审批注入）
    "deeparche.builtin.file_tools",
    # PLAN-000371 P1：`[tools.file] text_encodings` 的校验/归一单源在
    # builtin.file_io（产品解析配置后调用纯能力，builtin 不读 TOML）。
    "deeparche.builtin.file_io",
    # 2026-10-14：ignore 语义单源（code_index 扫描与文件工具**同源**——此前
    # code_index 自持一套目录名跳过 ⇒ 第二套扫描语义）
    "deeparche.builtin.ignore_rules",
    "deeparche.builtin.limits",
    "deeparche.builtin.output_store",  # 批3：packs 接入统一落盘（CONTRACT 已承诺）
    "deeparche.builtin.mcp",
    "deeparche.builtin.model_info_tool",
    "deeparche.builtin.persistent_tool",
    "deeparche.builtin.recall_tool",
    "deeparche.builtin.registry",
    "deeparche.builtin.shell_manual",
    "deeparche.builtin.shell_tool",
    "deeparche.builtin.skills",
    "deeparche.builtin.subagent_tool",
    # 0.44.0：产品从 [tools.websearch] 构造 provider，builtin 只接收对象
    "deeparche.builtin.websearch_tool",
    # W-UI10 2026-09-29：计划面板投影（todo 状态单源——CONTRACT.md 已承诺）
    "deeparche.builtin.todo_tool",
    "deeparche.orch.approval",
    "deeparche.orch.bootstrap",
    "deeparche.orch.messages",
    "deeparche.orch.model_config",
    "deeparche.orch.model_descriptor",   # PROP-000038：展示面模型语义单源
    "deeparche.orch.providers",
    "deeparche.orch.resume",
    "deeparche.orch.runtime",
    "deeparche.orch.service",
    # PLAN-000453 Phase 1（2026-12-16）：平台通用存储公开面——
    # SessionMetaWrite/SessionStateWrite/SessionDerivedWrite/SessionSnapshot/
    # EventWrite/EventTransform/SessionLayout/SessionStorageInspection/
    # ImportStats、derive_session_identity/derive_session_fork/
    # validate_session_id、session_layout/inspect_session_storage/
    # validate_session_storage/repair_meta_cache、write_session_snapshot/
    # update_session_meta/read_staged_snapshot/rewrite_staged_session；
    # SQLite migration import（create_import_staging/write_import_snapshot/
    # append_import_events/validate_import_staging/finalize_import）只在
    # SqliteSessionStore；File 明确不支持。产品不得接触 sqlite3/PRAGMA/
    # session.db 物理表/SQL。
    "deeparche.orch.session",
    # PLAN-000446 Phase 2：产品默认会话后端（make_session_store 构造单源）；
    # CONTRACT.md 已将 SqliteSessionStore 列为稳定面。
    "deeparche.orch.sqlite_session",
    # RES-089：跨进程 writable 会话租约（产品 CLI/API/SessionStore 消费）。
    "deeparche.orch.session_lock",
    "deeparche.orch.event_journal",
    # P1 Wave 0.5：装配/首轮/resume/new 共用会话 journal attach 单入口。
    "deeparche.orch.session_journal",
    "deeparche.orch.session_assembler",
    "deeparche.orch.subagent",
    # 0.50.0 P1：`[model_calls]` section 级合并单源（`merge_model_call_sections`
    # ——产品 agent_config 与平台 subagent 共用，避免第二套合并实现）。
    "deeparche.orch.subagent_config",
    "deeparche.orch.tool_families",
    "deeparche.orch.turn",
    # 2026-10-23（Phase B）：transcript 中性记录 + 缓存——产品展示映射
    # （transcript_view）与 resume/revert 计数共用同一事件派生投影。
    "deeparche.orch.transcript",
    # M1.1：会话级所有权边界（product 装配持有 scope 引用）
    "deeparche.orch.scope",
    # P3 2026-10-22：子代理机械装配迁 product assembler——FileWatcher 是
    # CONTRACT.md 已承诺的稳定面（平台·orch）；产品装配层需直接构造它。
    "deeparche.orch.watcher",
    # 2026-10-14 批2：判别型协议接入（product 消费——产品专属映射留 product）
    "deeparche.protocols.decision",
    # PLAN-000453 Phase 3（OUT-000734）：协议入口正则此前漏 protocols——
    # code_index pack 使用向量协议入口（EmbeddingClient/VectorError）。
    "deeparche.protocols.vector",
)

# ---------------------------------------------------------------------------
# 产品 → 平台边界守卫（PLAN-000453 Phase 3 / OUT-000734）。
#
# 风险分层（报告见 REPORT-000781）：
#   hard（立即 fail）：
#     1) 未授权平台模块 / 顶层 `from deeparche import X` 的 X 未登记；
#     2) product import 平台 `_` 私有符号；
#     3) product 直接 sqlite3 / 会话物理文件（session.db/events.jsonl/
#        session.json）直写 / PRAGMA / 会话表 SQL；
#     4) 公开存储 API 模块（locked modules）的符号级契约外符号。
#   soft（只输出 inventory，不阻断）：
#     其余历史 product→platform 导入（253/151 口径）按模块分类计数；
#     不建立 253 符号全量硬白名单（避免白名单掩盖 P1）。
# ---------------------------------------------------------------------------

#: 平台层模块前缀（product 可经 PRODUCT_PLATFORM_ALLOWED 契约面访问）。
PRODUCT_PLATFORM_LAYERS = ("core", "llm", "orch", "builtin", "protocols")

#: 顶层 `deeparche` 公共面允许 product 导入的符号（`import deeparche` 本身允许）。
PRODUCT_TOP_LEVEL_SYMBOLS = frozenset({"__version__"})

#: 公开存储 API 模块的符号级契约（locked modules——PLAN-000453 Phase 1/3）。
#: 与 CONTRACT.md「Phase 1 公共存储 API 实现补充」一致；不在表内的符号视为
#: 未登记私有面（product 不得导入）。新增公开 API 必须同步此表 + CONTRACT。
PRODUCT_PLATFORM_SYMBOL_CONTRACTS = {
    "deeparche.orch.session": frozenset({
        "CloneStorageResult", "EventTransform", "EventWrite",
        "FileSessionStore", "ImportStats", "SessionCloneError",
        "SessionDerivedWrite", "SessionEntry", "SessionFork",
        "SessionIdentity", "SessionIndexUnsupported", "SessionLayout",
        "SessionMetaWrite", "SessionScanResult", "SessionScanSkip",
        "SessionSnapshot", "SessionSnapshotWrite", "SessionStateWrite",
        "SessionStorageInspection", "UNSET", "copy_session_entries",
        "derive_session_fork", "derive_session_identity", "new_session_id",
        "rebuild_cost_data", "remove_session_entries", "validate_session_id",
    }),
    # SQLite 迁移 import 能力经实例方法使用；原始常量/物理 schema 不向产品暴露。
    "deeparche.orch.sqlite_session": frozenset({"SqliteSessionStore"}),
    "deeparche.orch.session_lock": frozenset({
        "SessionBusy", "SessionLeaseError", "SessionLeaseLost",
        "lease_is_held",
    }),
    "deeparche.orch.event_journal": frozenset({
        "EventLogCorrupt", "EventNotFoundError",
    }),
}

#: 平台会话物理文件名（product 不得直接构造/写入；旧 0.50.10 只读解析除外）。
PRODUCT_SESSION_PHYSICAL_FILES = ("events.jsonl", "session.json", "session.db")

#: 会话表/物理 SQL（大写 SQL 动词 + 表名/物理文件；只匹配真实语句形态，
#: 不误伤产品错误文案/旧格式解析文档中的普通英文词）。
PRODUCT_SESSION_SQL_RE = re.compile(
    r"(?s)(?:\bPRAGMA\s+[A-Za-z_]+"
    r"|\bSELECT\b.{0,400}?\bFROM\s+"
    r"(?:session_meta|session_state|session_derived|events)\b"
    r"|\b(?:INSERT|REPLACE)\s+(?:OR\s+\w+\s+)?INTO\s+"
    r"(?:session_meta|session_state|session_derived|events)\b"
    r"|\bDELETE\s+FROM\s+"
    r"(?:session_meta|session_state|session_derived|events)\b"
    r"|\bUPDATE\s+"
    r"(?:session_meta|session_state|session_derived|events)\s+SET\b"
    r"|\b(?:CREATE|DROP|ALTER)\s+(?:TABLE|INDEX|VIEW|TRIGGER|UNIQUE\s+INDEX)\b"
    r".{0,200}?\b(?:session_meta|session_state|session_derived|events)\b)")

# 层间环白名单（ratchet——S3 阶段三 2026-09-12 清空）：
# 平台已零产品依赖（bootstrap/turn/persist/subagent 全部回调注入，
# .deeparche 字面量清零）——orch→product 边消失，层间环自然消解。
# 此后新增层间环直接失败。
CYCLE_WHITELIST = []

# 示例契约面守卫（0.7 2026-09-13——product.orch 收敛的机械保障）：
# examples/**/*.py 不得 import 产品内部子系统（第三方经公共面使用产品）：
# 公共面 = `deeparche.product`（包公共面）与 `deeparche.product.api`。
EXAMPLES_FORBIDDEN_PRODUCT = (
    "deeparche.product.orch",
    "deeparche.product.cli",
    "deeparche.product.tools",
    "deeparche.product.agent",
)


def _ast_product_imports(text: str) -> list[str]:
    """AST 提取 `deeparche.product...` import 目标（忽略注释/文档字符串）。"""
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return []
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module \
                and node.module.startswith("deeparche.product"):
            found.append(node.module)
        elif isinstance(node, ast.Import):
            found.extend(alias.name for alias in node.names
                         if alias.name.startswith("deeparche.product"))
    return found


def _ast_references_name(text: str, name: str) -> bool:
    """AST 检查代码是否 import/引用符号（docstring/注释中的说明不算依赖）。"""
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return name in text
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id == name:
            return True
        if isinstance(node, ast.alias) and node.name == name:
            return True
    return False


def extract_imports(file_path: Path) -> list[str]:
    """从 Python 文件中提取所有 `deeparche.X` 导入（**from / import 两种形态**）。

    2026-10-12（B2 修复）：此前只匹配 `from deeparche.X import ...` ⇒ **漏
    `import deeparche.X`**；而同文件的纯度检查（`_count_imports_product`）两种形态
    都认 ⇒ 同文件两套口径。实测（`.tmp/scratch/probe_b_group_impact.py`）：补上
    import 形态后**新增捕获 0**（当前代码无裸 import 形式的跨层写法）。
    """
    imports = []
    try:
        content = file_path.read_text(encoding="utf-8")
        # 匹配: from deeparche.layer import ... / import deeparche.layer
        pattern = r"(?:from|import)\s+deeparche\.([a-z_]+)"
        matches = re.findall(pattern, content)
        imports.extend(matches)
    except Exception as e:
        print(f"Warning: Failed to read {file_path}: {e}")
    return imports


def check_layer_dependencies(root_dir: Path) -> tuple[bool, list[str]]:
    """检查该层内所有文件是否遵守依赖规则。"""
    violations = []
    
    for layer, allowed_deps in LAYER_RULES.items():
        layer_dir = root_dir / layer
        if not layer_dir.exists():
            continue
        
        # 检查该层内所有 Python 文件
        for py_file in layer_dir.rglob("*.py"):
            if py_file.name == "__init__.py":
                continue
            
            imports = extract_imports(py_file)
            for imported_layer in imports:
                # 允许同层内部导入
                if imported_layer == layer:
                    continue
                # 平台→product：由纯度守卫统一判定（含 ratchet 白名单）——
                # 层规则不重复报告（否则白名单需两处维护）
                if imported_layer == "product" and layer in PLATFORM_LAYERS:
                    continue
                if imported_layer not in allowed_deps:
                    rel_path = py_file.relative_to(root_dir)
                    violations.append(
                        f"  ❌ {rel_path}: imports '{imported_layer}' "
                        f"(allowed: {allowed_deps or 'none'})"
                    )
    
    return len(violations) == 0, violations


def load_purity_whitelist() -> dict:
    """加载平台纯度 ratchet 白名单（缺失/解析失败 = 空白名单——守卫全开）。"""
    empty = {"deeparche_literals": {}, "platform_imports_product": {}}
    if not WHITELIST_FILE.exists():
        return empty
    try:
        data = json.loads(WHITELIST_FILE.read_text(encoding="utf-8"))
        return {
            "deeparche_literals": dict(data.get("deeparche_literals") or {}),
            "platform_imports_product": dict(
                data.get("platform_imports_product") or {}),
        }
    except Exception as exc:
        print(f"Warning: 白名单解析失败（按空白名单处理）: {exc}")
        return empty


def _count_imports_product(text: str) -> int:
    """平台文件中 `import deeparche.product` 的次数（from/import 两种形态）。"""
    return len(re.findall(r"(?:from|import)\s+deeparche\.product\b", text))


def check_platform_purity(root_dir: Path,
                          whitelist: dict | None = None
                          ) -> tuple[bool, list[str]]:
    """平台纯度守卫：零 `.deeparche` 字面量 + 零 product 导入（ratchet）。

    规则：
    - 平台层（core/llm/orch/builtin）内 `.py` 的 `.deeparche` 出现次数必须
      **等于**白名单值——不在白名单=违规；少于白名单=过期条目（同样失败）。
    - 平台层不得 import `deeparche.product`（同白名单计数机制）。
    - 产品子域方向（product 存在时生效）：product/orch ↛ product.api /
      product.cli / product.host / product.process；product/api ↛ product.cli /
      product.host / product.process；product/channels ↛ product.api /
      product.host / product.process（渠道只经 harness）；product/harness ↛
      product.process；product/host 只允许 product.api（低层 owner/display）；
      product/process ↛ product.cli / product.host。host 出现
      `ProductRuntime` 或 `product.api.runtime/commands` 同样失败（低层守卫）。
    """
    wl = whitelist if whitelist is not None else load_purity_whitelist()
    lit_wl: dict = wl.get("deeparche_literals", {})
    imp_wl: dict = wl.get("platform_imports_product", {})
    problems: list[str] = []

    actual_lit: dict[str, int] = {}
    actual_imp: dict[str, int] = {}
    for layer in PLATFORM_LAYERS:
        layer_dir = root_dir / layer
        if not layer_dir.exists():
            continue
        for py_file in sorted(layer_dir.rglob("*.py")):
            if "__pycache__" in str(py_file):
                continue
            rel = py_file.relative_to(root_dir).as_posix()
            try:
                text = py_file.read_text(encoding="utf-8")
            except Exception:
                continue
            n_lit = text.count(".deeparche")
            if n_lit:
                actual_lit[rel] = n_lit
            n_imp = _count_imports_product(text)
            if n_imp:
                actual_imp[rel] = n_imp

    for rel, n in sorted(actual_lit.items()):
        allowed = int(lit_wl.get(rel, 0))
        if n > allowed:
            problems.append(
                f"  ❌ [平台零约定] {rel}: {n} 处 '.deeparche'（白名单 {allowed}）")
        elif n < allowed:
            problems.append(
                f"  ❌ [白名单过期] {rel}: 实测 {n} 处 '.deeparche' < 白名单 "
                f"{allowed}——请缩小白名单条目")
    for rel in sorted(lit_wl):
        if rel not in actual_lit:
            problems.append(
                f"  ❌ [白名单过期] {rel}: 已无 '.deeparche'——请移除白名单条目")

    for rel, n in sorted(actual_imp.items()):
        allowed = int(imp_wl.get(rel, 0))
        if n > allowed:
            problems.append(
                f"  ❌ [平台→产品] {rel}: {n} 处 'deeparche.product' 导入"
                f"（白名单 {allowed}）")
        elif n < allowed:
            problems.append(
                f"  ❌ [白名单过期] {rel}: 实测 {n} 处 product 导入 < 白名单 "
                f"{allowed}——请缩小白名单条目")
    for rel in sorted(imp_wl):
        if rel not in actual_imp:
            problems.append(
                f"  ❌ [白名单过期] {rel}: 已无 product 导入——请移除白名单条目")

    # 产品子域方向（product 尚不存在时跳过）
    product_dir = root_dir / "product"
    if product_dir.exists():
        for sub, forbidden in (
                ("orch", ("api", "cli", "host", "process")),
                ("api", ("cli", "host", "process")),
                ("channels", ("api", "host", "process")),
                ("harness", ("process",)),
                # host 只依赖低层 api（D6：harness -> host -> api）；
                # 其余产品子包一律禁止，且下方额外拦截 api.runtime/commands
                # 与 ProductRuntime 符号。
                ("host", ("agents", "assets", "channels", "cli", "harness",
                          "manifest", "orch", "process", "tools")),
                ("process", ("cli", "host"))):
            sub_dir = product_dir / sub
            if not sub_dir.exists():
                continue
            for py_file in sorted(sub_dir.rglob("*.py")):
                if "__pycache__" in str(py_file):
                    continue
                try:
                    text = py_file.read_text(encoding="utf-8")
                except Exception:
                    continue
                rel = py_file.relative_to(root_dir).as_posix()
                imports = _ast_product_imports(text)
                for target in forbidden:
                    prefix = f"deeparche.product.{target}"
                    if any(module == prefix or module.startswith(prefix + ".")
                           for module in imports):
                        problems.append(
                            f"  ❌ [产品子域方向] {rel}: 不得 import "
                            f"product.{target}")
                if sub == "host":
                    lower_api = ("deeparche.product.api.runtime",
                                 "deeparche.product.api.commands")
                    if any(module.startswith(lower_api)
                           for module in imports) \
                            or _ast_references_name(text, "ProductRuntime"):
                        problems.append(
                            f"  ❌ [host 低层守卫] {rel}: host 只允许 "
                            f"product.api.display/owner，不得 runtime/commands "
                            f"或 ProductRuntime")
                if sub == "channels" and _ast_references_name(
                        text, "ProductRuntime"):
                    problems.append(
                        f"  ❌ [channels 守卫] {rel}: channels 不得 import/"
                        f"引用 ProductRuntime（只经 harness 公共面）")

    return len(problems) == 0, problems


def _iter_platform_imports(text: str) -> list[tuple[int, str, tuple[str, ...]]]:
    """AST 提取 product→platform 导入：[(lineno, module, names)]。

    - `from deeparche[.x] import a, b` → 一条记录（module, names）；
    - `import deeparche.x.y` → 一条记录（module, ()）；
    - 相对导入（`from . import x`）不是平台面，跳过。
    """
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return []
    out: list[tuple[int, str, tuple[str, ...]]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if node.level or not module:
                continue
            if module != "deeparche" and not module.startswith("deeparche."):
                continue
            out.append((int(node.lineno), module,
                        tuple(alias.name for alias in node.names)))
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.startswith("deeparche."):
                    out.append((int(node.lineno), alias.name, ()))
    return out


def _platform_module_layer(module: str) -> str:
    """平台模块的层名（core/llm/orch/builtin/protocols）；非平台面返回空。"""
    parts = module.split(".")
    if len(parts) < 2 or parts[0] != "deeparche":
        return ""
    return parts[1] if parts[1] in PRODUCT_PLATFORM_LAYERS else ""


def check_product_contract(root_dir: Path,
                           allowed: tuple[str, ...] | None = None
                           ) -> tuple[bool, list[str]]:
    """产品 → 平台契约面守卫（AST 模块 + 公开存储符号契约）。

    规则：
    - product/**/*.py 中所有平台导入的目标模块必须命中
      PRODUCT_PLATFORM_ALLOWED（前缀匹配——子模块同源；包含 protocols）；
    - 顶层 `from deeparche import X` 只允许 PRODUCT_TOP_LEVEL_SYMBOLS；
    - 平台 `import *` 禁止（无法校验符号面）；
    - PRODUCT_PLATFORM_SYMBOL_CONTRACTS（公开存储 API 模块）内的导入符号
      必须命中该模块公开符号集（SQLite 原始常量/私有 helper 不在其列）。
    需要新的平台依赖/公开符号时**先扩本契约**（唯一权威；同步 CONTRACT.md）。
    """
    allow = allowed if allowed is not None else PRODUCT_PLATFORM_ALLOWED
    product_dir = root_dir / "product"
    problems: list[str] = []
    if not product_dir.exists():
        return True, problems
    for py_file in sorted(product_dir.rglob("*.py")):
        if "__pycache__" in str(py_file):
            continue
        try:
            text = py_file.read_text(encoding="utf-8")
        except Exception:
            continue
        rel = py_file.relative_to(root_dir).as_posix()
        for lineno, module, names in _iter_platform_imports(text):
            if module == "deeparche":
                for name in names:
                    if name == "*":
                        problems.append(
                            f"  ❌ [产品契约面] {rel}:{lineno}: 禁止 "
                            f"`from deeparche import *`（顶层符号面不可校验）")
                    elif name not in PRODUCT_TOP_LEVEL_SYMBOLS:
                        problems.append(
                            f"  ❌ [产品契约面] {rel}:{lineno}: 顶层符号 "
                            f"`{name}` 未登记——先扩契约"
                            f"（PRODUCT_TOP_LEVEL_SYMBOLS + CONTRACT.md）")
                continue
            layer = _platform_module_layer(module)
            if not layer:
                continue
            if not any(module == a or module.startswith(a + ".")
                       for a in allow):
                problems.append(
                    f"  ❌ [产品契约面] {rel}:{lineno}: `{module}` 不在契约清单"
                    f"——先扩契约（本文件 PRODUCT_PLATFORM_ALLOWED = 唯一清单；"
                    f"并同步 CONTRACT.md）")
                continue
            contract = PRODUCT_PLATFORM_SYMBOL_CONTRACTS.get(module)
            if contract is None:
                continue
            for name in names:
                if name == "*":
                    problems.append(
                        f"  ❌ [产品契约面] {rel}:{lineno}: 公开存储模块禁止 "
                        f"`import *`（`{module}`）")
                elif name not in contract:
                    problems.append(
                        f"  ❌ [存储符号契约] {rel}:{lineno}: `{module}.{name}`"
                        f" 不在公开符号集（原始常量/私有面不得由产品导入）")
    return len(problems) == 0, problems


def check_product_private_symbols(root_dir: Path) -> tuple[bool, list[str]]:
    """product import 平台 `_` 私有符号 → fail（不留新私有依赖）。"""
    product_dir = root_dir / "product"
    problems: list[str] = []
    if not product_dir.exists():
        return True, problems
    for py_file in sorted(product_dir.rglob("*.py")):
        if "__pycache__" in str(py_file):
            continue
        try:
            text = py_file.read_text(encoding="utf-8")
        except Exception:
            continue
        rel = py_file.relative_to(root_dir).as_posix()
        for lineno, module, names in _iter_platform_imports(text):
            if module == "deeparche" or not _platform_module_layer(module):
                continue
            for name in names:
                if name.startswith("_"):
                    problems.append(
                        f"  ❌ [产品私有符号] {rel}:{lineno}: 不得 import "
                        f"`{module}.{name}`（平台私有面；改用公开 API）")
    return len(problems) == 0, problems


def _expr_mentions_session_file(node: ast.AST, aliases: set[str]) -> bool:
    """表达式是否包含会话物理文件名（字面量或当前作用域别名）。"""
    for sub in ast.walk(node):
        if isinstance(sub, ast.Constant) and isinstance(sub.value, str):
            normalized = sub.value.replace("\\", "/")
            if any(normalized == name
                   or normalized.endswith("/" + name)
                   for name in PRODUCT_SESSION_PHYSICAL_FILES):
                return True
        if isinstance(sub, ast.Name) and sub.id in aliases:
            return True
    return False


def _session_file_aliases(body: list[ast.stmt]) -> set[str]:
    """作用域内绑定到会话物理文件的局部名（单层赋值传播）。"""
    aliases: set[str] = set()
    for stmt in body:
        if isinstance(stmt, ast.Assign):
            targets, value = stmt.targets, stmt.value
        elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
            targets, value = [stmt.target], stmt.value
        else:
            continue
        if _expr_mentions_session_file(value, aliases):
            for target in targets:
                if isinstance(target, ast.Name):
                    aliases.add(target.id)
    return aliases


def _mode_is_write(mode: Any) -> bool:
    return isinstance(mode, str) and any(ch in mode for ch in "wax+")


def _find_session_file_writes(
        body: list[ast.stmt], aliases: set[str]) -> list[tuple[int, str]]:
    """作用域内对会话物理文件的写操作：[(lineno, 描述)]。"""
    found: list[tuple[int, str]] = []
    for stmt in body:
        for node in ast.walk(stmt):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            args = list(node.args)
            kwargs = {kw.arg: kw.value for kw in node.keywords}

            def _const_text(value: Any) -> str:
                return value.value if isinstance(value, ast.Constant) else ""

            if isinstance(func, ast.Name) and func.id == "open" and args:
                mode_node = (args[1] if len(args) > 1
                             else kwargs.get("mode"))
                if _mode_is_write(_const_text(mode_node)) \
                        and _expr_mentions_session_file(args[0], aliases):
                    found.append((int(node.lineno), "open(..., write)"))
            elif isinstance(func, ast.Attribute) and func.attr == "open":
                receiver = func.value
                if isinstance(receiver, ast.Name) and receiver.id == "os":
                    if args and _expr_mentions_session_file(args[0], aliases):
                        found.append((int(node.lineno), "os.open(session file)"))
                else:
                    mode_node = (args[0] if args
                                 else kwargs.get("mode"))
                    if _mode_is_write(_const_text(mode_node)) \
                            and _expr_mentions_session_file(
                                receiver, aliases):
                        found.append((int(node.lineno), ".open(..., write)"))
            elif isinstance(func, ast.Attribute) \
                    and func.attr in ("write_text", "write_bytes"):
                if _expr_mentions_session_file(func.value, aliases):
                    found.append((int(node.lineno), f".{func.attr}()"))
    return found


def check_product_storage_guard(root_dir: Path) -> tuple[bool, list[str]]:
    """product 直接物理存储守卫（sqlite3/PRAGMA/会话表/File staging 直写）。

    旧 0.50.10 File **只读解析**（product/migrations/session_storage.py 的
    open("rb")/字段映射/备份搬运）保持合法；只有写操作/物理 SQL/sqlite3 直连失败。
    """
    product_dir = root_dir / "product"
    problems: list[str] = []
    if not product_dir.exists():
        return True, problems
    for py_file in sorted(product_dir.rglob("*.py")):
        if "__pycache__" in str(py_file):
            continue
        try:
            text = py_file.read_text(encoding="utf-8")
            tree = ast.parse(text)
        except Exception:
            continue
        rel = py_file.relative_to(root_dir).as_posix()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "sqlite3" \
                            or alias.name.startswith("sqlite3."):
                        problems.append(
                            f"  ❌ [产品物理存储] {rel}:{node.lineno}: "
                            f"不得 import sqlite3（改用平台存储 API）")
            elif isinstance(node, ast.ImportFrom) \
                    and (node.module or "") == "sqlite3":
                problems.append(
                    f"  ❌ [产品物理存储] {rel}:{node.lineno}: "
                    f"不得 from sqlite3 import（改用平台存储 API）")
            elif isinstance(node, ast.Constant) \
                    and isinstance(node.value, str):
                if PRODUCT_SESSION_SQL_RE.search(node.value):
                    problems.append(
                        f"  ❌ [产品物理存储] {rel}:{node.lineno}: "
                        f"会话表/PRAGMA SQL 不得由产品直写")
        module_aliases = _session_file_aliases(tree.body)
        for lineno, what in _find_session_file_writes(
                tree.body, module_aliases):
            problems.append(
                f"  ❌ [产品物理存储] {rel}:{lineno}: {what} 会话物理文件（session.db/events.jsonl/session.json）"
                f"（新格式只经平台 staging/finalize）")
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            aliases = module_aliases | _session_file_aliases(node.body)
            for lineno, what in _find_session_file_writes(node.body, aliases):
                problems.append(
                    f"  ❌ [产品物理存储] {rel}:{lineno}: {what} 会话物理文件（session.db/events.jsonl/session.json）"
                    f"（新格式只经平台 staging/finalize）")
    return len(problems) == 0, problems


def check_purity_whitelist_empty(
        whitelist: dict | None = None) -> tuple[bool, list[str]]:
    """purity_whitelist 必须为空（不得用例外掩盖 P1 边界违规）。"""
    current = whitelist if whitelist is not None else load_purity_whitelist()
    problems: list[str] = []
    for key, entries in current.items():
        if entries:
            problems.append(
                f"  ❌ [纯度白名单非空] {key}: {len(entries)} 条——"
                f"不得以白名单掩盖平台/产品边界违规")
    return len(problems) == 0, problems


def product_platform_import_inventory(root_dir: Path) -> dict:
    """product→platform 历史导入 inventory（soft/ratchet；只报告不阻断）。

    口径：unique (module, symbol) 对；`import module` 记 symbol="（模块）"。
    分类仅按平台层/公开存储契约模块分桶，不建立 253 符号全量硬白名单。
    """
    product_dir = root_dir / "product"
    inventory = {
        "product_files": 0,
        "import_pairs": 0,
        "platform_modules": 0,
        "private_symbols": 0,
        "categories": {},
    }
    if not product_dir.exists():
        return inventory
    pairs: set[tuple[str, str]] = set()
    modules: set[str] = set()
    files = 0
    for py_file in sorted(product_dir.rglob("*.py")):
        if "__pycache__" in str(py_file):
            continue
        files += 1
        try:
            text = py_file.read_text(encoding="utf-8")
        except Exception:
            continue
        for _lineno, module, names in _iter_platform_imports(text):
            if module == "deeparche" or not _platform_module_layer(module):
                continue
            modules.add(module)
            if names:
                for name in names:
                    pairs.add((module, name))
            else:
                pairs.add((module, "（模块）"))
    categories: dict[str, int] = {}
    for module, _name in pairs:
        if module in PRODUCT_PLATFORM_SYMBOL_CONTRACTS:
            category = "storage-contract"
        elif module.startswith("deeparche.protocols"):
            category = "protocol"
        else:
            category = _platform_module_layer(module) or "other"
        categories[category] = categories.get(category, 0) + 1
    inventory.update({
        "product_files": files,
        "import_pairs": len(pairs),
        "platform_modules": len(modules),
        "private_symbols": sum(
            1 for _module, name in pairs if name.startswith("_")),
        "categories": dict(sorted(categories.items())),
    })
    return inventory


def check_examples_contract(root_dir: Path) -> tuple[bool, list[str]]:
    """示例契约面守卫（0.7——examples 只走公共面）。

    规则：examples/**/*.py 中 `deeparche.product...` 导入不得命中内部子系统
    （EXAMPLES_FORBIDDEN_PRODUCT——前缀匹配）；允许 `deeparche.product`
    包公共面与 `deeparche.product.api` 服务面，平台面不受限。
    """
    examples_dir = root_dir / "examples"
    problems: list[str] = []
    if not examples_dir.exists():
        return True, problems
    pattern = re.compile(
        r"^\s*(?:from|import)\s+(deeparche\.product(?:\.[a-zA-Z0-9_]+)*)",
        re.M)
    for py_file in sorted(examples_dir.rglob("*.py")):
        if "__pycache__" in str(py_file):
            continue
        try:
            text = py_file.read_text(encoding="utf-8")
        except Exception:
            continue
        for target in set(pattern.findall(text)):
            if any(target == f or target.startswith(f + ".")
                   for f in EXAMPLES_FORBIDDEN_PRODUCT):
                rel = py_file.relative_to(root_dir).as_posix()
                problems.append(
                    f"  ❌ [示例契约面] {rel}: `{target}` 是产品内部——"
                    f"请经公共面（deeparche.product / deeparche.product.api）")
    return len(problems) == 0, problems


def detect_circular_dependencies(root_dir: Path) -> tuple[bool, list[str]]:
    """检测模块之间的循环依赖。"""
    # 构建依赖图
    graph = defaultdict(set)
    
    for py_file in root_dir.rglob("*.py"):
        if "__pycache__" in str(py_file) or py_file.name == "__init__.py":
            continue
        
        try:
            module_name = str(py_file.relative_to(root_dir)).replace("\\", ".").replace("/", ".")[:-3]
            imports = extract_imports(py_file)
            for imported_layer in imports:
                # 简单检查：层级别的循环依赖
                current_layer = module_name.split(".")[0]
                if imported_layer == current_layer:
                    continue  # 同层允许
                graph[current_layer].add(imported_layer)
        except Exception:
            continue
    
    # 使用 DFS 检测环
    visited = set()
    rec_stack = set()
    cycles = []
    
    def has_cycle(node: str, path: list[str]) -> bool:
        visited.add(node)
        rec_stack.add(node)
        path.append(node)

        found = False
        for neighbor in graph.get(node, []):
            if neighbor not in visited:
                if has_cycle(neighbor, path):
                    found = True
                    break
            elif neighbor in rec_stack:
                cycle_start = path.index(neighbor)
                cycle = path[cycle_start:] + [neighbor]
                cycles.append(" → ".join(cycle))
                found = True
                break

        # 2026-08-16（检测器修复）：早退路径必须清理栈——此前发现环后
        # return True 留下脏 rec_stack/path，后续 DFS 在脏状态下
        # path.index(neighbor) 崩溃（ValueError: 'orch' is not in list——
        # 掩盖真实环报告）
        path.pop()
        rec_stack.remove(node)
        return found
    
    for node in graph:
        if node not in visited:
            has_cycle(node, [])
    
    return len(cycles) == 0, cycles


def main():
    """运行依赖检查。"""
    # 定位 deeparche 根目录
    script_dir = Path(__file__).parent
    deeparche_root = script_dir.parent
    
    print("=" * 60)
    print("DeepArche Dependency Checker")
    print("=" * 60)
    print(f"Checking: {deeparche_root}\n")
    
    # 检查层依赖
    print("Checking layer dependency rules...")
    layer_ok, layer_violations = check_layer_dependencies(deeparche_root)
    
    if layer_ok:
        print("  ✅ All layer dependencies are correct\n")
    else:
        print("  ❌ Layer dependency violations found:\n")
        for violation in layer_violations:
            print(violation)
        print()
    
    # 平台纯度守卫（ratchet 白名单——S1 2026-09-12）
    print("Checking platform purity (ratchet whitelist)...")
    purity_ok, purity_problems = check_platform_purity(deeparche_root)

    if purity_ok:
        print("  ✅ Platform purity OK（零未白名单 .deeparche / product 导入）\n")
    else:
        print("  ❌ Platform purity violations:\n")
        for problem in purity_problems:
            print(problem)
        print()

    # 产品 → 平台契约面守卫（B4 2026-09-12——清单外 import 即失败；
    # PLAN-000453 Phase 3：AST 模块 + 公开存储符号契约 + protocols 正则覆盖）
    print("Checking product→platform contract surface...")
    contract_ok, contract_problems = check_product_contract(deeparche_root)
    if contract_ok:
        print("  ✅ Product contract OK（产品只吃契约面模块/公开符号）\n")
    else:
        print("  ❌ Product contract violations:\n")
        for problem in contract_problems:
            print(problem)
        print()

    # 平台私有符号（product 不得新引入）
    print("Checking product→platform private symbols...")
    private_ok, private_problems = check_product_private_symbols(deeparche_root)
    if private_ok:
        print("  ✅ Product private symbols OK（无平台 `_` 私有依赖）\n")
    else:
        print("  ❌ Product private symbol violations:\n")
        for problem in private_problems:
            print(problem)
        print()

    # 产品直接物理存储（sqlite3/PRAGMA/会话表 SQL/新格式 File staging 直写）
    print("Checking product direct storage access...")
    storage_ok, storage_problems = check_product_storage_guard(deeparche_root)
    if storage_ok:
        print("  ✅ Product storage OK（无 sqlite3/物理 SQL/File staging 直写）\n")
    else:
        print("  ❌ Product direct storage violations:\n")
        for problem in storage_problems:
            print(problem)
        print()

    # 纯度白名单必须为空（不得用例外掩盖边界违规）
    print("Checking purity whitelist empty...")
    whitelist_ok, whitelist_problems = check_purity_whitelist_empty()
    if whitelist_ok:
        print("  ✅ Purity whitelist empty（无例外条目）\n")
    else:
        print("  ❌ Purity whitelist violations:\n")
        for problem in whitelist_problems:
            print(problem)
        print()

    # 历史 product→platform 导入 inventory（soft/ratchet：只报告不阻断）
    inventory = product_platform_import_inventory(deeparche_root)
    print("Product→platform import inventory (soft/ratchet):")
    print(f"  ℹ product files={inventory['product_files']} "
          f"unique pairs={inventory['import_pairs']} "
          f"platform modules={inventory['platform_modules']} "
          f"private symbols={inventory['private_symbols']}")
    if inventory["categories"]:
        print("  ℹ categories: " + ", ".join(
            f"{name}={count}"
            for name, count in inventory["categories"].items()))
    print()

    # 示例契约面守卫（0.7 2026-09-13——examples 只走公共面）
    print("Checking examples contract surface...")
    examples_ok, examples_problems = check_examples_contract(deeparche_root)
    if examples_ok:
        print("  ✅ Examples contract OK（示例只用公共面）\n")
    else:
        print("  ❌ Examples contract violations:\n")
        for problem in examples_problems:
            print(problem)
        print()

    # 检查循环依赖（层间环——白名单内为临时冻结，Block 3 拆除）
    print("Checking for circular dependencies...")
    circular_ok, cycles = detect_circular_dependencies(deeparche_root)

    def _allowed_cycle(cycle: str) -> bool:
        nodes = {n.strip() for n in cycle.split("→")}
        return any(nodes == set(allowed) for allowed in CYCLE_WHITELIST)

    blocked = [c for c in cycles if not _allowed_cycle(c)]
    frozen = [c for c in cycles if _allowed_cycle(c)]
    circular_ok = not blocked
    if frozen:
        print(f"  ⚠ 白名单环（临时冻结——待 Block 3 去耦）: {', '.join(frozen)}\n")
    if circular_ok:
        print("  ✅ No circular dependencies detected（白名单外）\n")
    else:
        print("  ❌ Circular dependencies detected:\n")
        for cycle in blocked:
            print(f"  ❌ {cycle}")
        print()
    
    # 内部工具 public_name 冲突（0.44.0 D——internal/internal 必须为 0）
    try:
        from deeparche.scripts.tool_conflicts import (
            collect_units, find_conflicts)
        _units = collect_units()
        _conflicts = find_conflicts(_units)
        tool_ok = not _conflicts
        if tool_ok:
            print(f"  ✅ 内部工具 public_name 无冲突（{len(_units)} 个单元）\n")
        else:
            print("  ❌ 内部工具 public_name 冲突:\n")
            for _c in _conflicts:
                print(f"  ❌ {_c}")
            print()
    except Exception as _exc:  # noqa: BLE001
        tool_ok = False
        print(f"  ❌ 工具冲突守卫失败: {_exc}\n")

    # 最终结果
    print("=" * 60)
    if (layer_ok and circular_ok and purity_ok and contract_ok
            and private_ok and storage_ok and whitelist_ok
            and examples_ok and tool_ok):
        print("✅ All dependency checks passed!")
        print("=" * 60)
        return 0
    else:
        print("❌ Dependency checks failed!")
        print("=" * 60)
        return 1


if __name__ == "__main__":
    sys.exit(main())
