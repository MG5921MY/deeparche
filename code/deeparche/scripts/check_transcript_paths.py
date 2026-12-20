#!/usr/bin/env python3
"""转录路径守卫（Phase B 2026-10-23；Phase B/C 2026-11-19 强化）。

锁住单一时间线架构的机械边界：
1. `orch/session.py::load_window`（含 `_load_unbounded`）纯读：不写盘、不读
   `messages_log`、不调用 `repair_dangling`/`load_events`（恢复只允许显式
   `recover_window()`）、不从 `build_messages` 回填；公开 `load`/`recover`
   入口不得复活；
2. `orch/transcript.py` 只做事件派生，不调用模型序列化器；
3. 命令/边界/标题不再直接 `messages_log.append`（缓存由 transcript 派生）；
4. `CRITICAL_KINDS` 事实（含 turn；不含 sys_internal/历史别名）；
5. 生产代码禁止 `load_events`；`DisplayProjector.project` 只允许当前
   `ContextManager.events`（有界窗口/显式 UNBOUNDED）与显式白名单；
6. subagent 持久化禁止 `full_msgs`/全量 `messages_log`——`persist_turn`
   只接受尾页变量；
7. 生产代码禁止 `ContextManager.from_events`（仅测试/export 允许）——
   生产恢复只允许 durable 边界入口 `from_branch`/`from_window`/
   `from_unbounded`。

运行：python scripts/check_transcript_paths.py
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

PKG = Path(__file__).resolve().parent.parent

#: 生产层（测试/脚本/示例不在此守卫的“生产代码”范围）。
PRODUCTION_LAYERS = ("core", "llm", "orch", "product", "builtin",
                     "api", "cli", "protocols")

#: `DisplayProjector.project(...)` 的允许参数（file 相对路径 → 允许集合）。
#: `current_events(ctx)` = 产品命令层的当前 ContextWindow（含显式 UNBOUNDED）。
_ALLOWED_PROJECT_ARGS = {
    "current_events(ctx)": None,          # 任意生产文件：当前 Context 窗口
    "_ctx.events": {"orch/runtime.py"},   # 平台 runtime：当前 Context
    "evs": {"orch/session.py"},           # _load_unbounded：显式 UNBOUNDED
    "events": {"product/orch/revert.py",
               "product/orch/session_branch.py",
               "orch/sqlite_session.py"},  # 当前 Context 内存/新分支路径
    # SQLite 后端 load_window：显式 UNBOUNDED/分支可见集 + 窗口 tail 页
    # （与 File 后端 _load_unbounded/_load_branch/窗口尾页同语义）。
    "tail_events": {"orch/sqlite_session.py"},
}



def _fail(msg: str) -> None:
    print(f"❌ {msg}")


def _method_defs() -> dict:
    src = (PKG / "orch" / "session.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    out: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef):
            out.setdefault(node.name, ast.get_source_segment(src, node) or "")
    return out


def _call_names(source: str) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Call):
            continue
        fn = node.func
        names.add(fn.id if isinstance(fn, ast.Name)
                  else fn.attr if isinstance(fn, ast.Attribute) else "")
    return names


def _production_files() -> list[Path]:
    out: list[Path] = []
    for layer in PRODUCTION_LAYERS:
        layer_dir = PKG / layer
        if layer_dir.is_dir():
            out.extend(sorted(layer_dir.rglob("*.py")))
    return out


def _rel(path: Path) -> str:
    return str(path.relative_to(PKG)).replace("\\", "/")


def _call_name(call: ast.Call) -> str:
    fn = call.func
    if isinstance(fn, ast.Name):
        return fn.id
    if isinstance(fn, ast.Attribute):
        return fn.attr
    return ""


def check_no_production_load_events() -> int:
    """生产代码禁止 `load_events`（完整读取只允许 recovery/test/export）。"""
    bad: list[str] = []
    for path in _production_files():
        src = path.read_text(encoding="utf-8")
        for node in ast.walk(ast.parse(src)):
            if isinstance(node, ast.Call) and _call_name(node) == "load_events":
                bad.append(f"{_rel(path)}:{node.lineno} 调用 load_events")
            elif isinstance(node, ast.ImportFrom):
                if any(alias.name == "load_events" for alias in node.names):
                    bad.append(f"{_rel(path)}:{node.lineno} 导入 load_events")
    if bad:
        _fail("生产代码出现全量 load_events：" + "；".join(bad))
        return 1
    print("✅ 生产代码无 load_events（全量读取仅 recovery/test/export）")
    return 0


def _scan_production_from_events(rel: str, source: str) -> list[str]:
    """源码内 `ContextManager.from_events` 调用/导入（生产禁令）。

    只针对 `ContextManager`：`TimelineIndex.from_events` 是不同类的只读
    索引构造，不属于本禁令（按接收者名/限定名精确判定，不按方法名扫）。
    """
    tree = ast.parse(source)
    ctx_names = {"ContextManager"}
    for node in ast.walk(tree):
        if (isinstance(node, ast.ImportFrom)
                and node.module == "deeparche.core.context"):
            for alias in node.names:
                if alias.name == "ContextManager":
                    ctx_names.add(alias.asname or alias.name)
    problems: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            fn = node.func
            if isinstance(fn, ast.Name) and fn.id == "from_events":
                problems.append(f"{rel}:{node.lineno} 调用 from_events")
            elif isinstance(fn, ast.Attribute) and fn.attr == "from_events":
                receiver = fn.value
                if (isinstance(receiver, ast.Name)
                        and receiver.id in ctx_names):
                    problems.append(
                        f"{rel}:{node.lineno} 调用 "
                        f"ContextManager.from_events")
                elif (isinstance(receiver, ast.Attribute)
                      and receiver.attr == "ContextManager"):
                    problems.append(
                        f"{rel}:{node.lineno} 调用 "
                        f"ContextManager.from_events")
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if (alias.name == "from_events"
                        or alias.asname == "from_events"):
                    problems.append(
                        f"{rel}:{node.lineno} 导入 from_events")
    return problems


def _path_label(path: Path) -> str:
    try:
        return _rel(path)
    except ValueError:
        return str(path)


def check_no_production_from_events(files: list[Path] | None = None) -> int:
    """生产代码禁止 `ContextManager.from_events`（测试/export 专用入口）。

    `files` 仅供负向控制/自证注入（默认扫描 PRODUCTION_LAYERS）。
    """
    bad: list[str] = []
    targets = _production_files() if files is None else list(files)
    for path in targets:
        src = path.read_text(encoding="utf-8")
        bad.extend(_scan_production_from_events(_path_label(path), src))
    if bad:
        _fail("生产代码出现 ContextManager.from_events：" + "；".join(bad))
        return 1
    print("✅ 生产代码无 ContextManager.from_events（仅测试/export 允许）")
    return 0


def check_display_project_bounded() -> int:
    """`DisplayProjector.project` 只允许当前 ContextWindow/显式白名单。"""
    bad: list[str] = []
    for path in _production_files():
        src = path.read_text(encoding="utf-8")
        rel = _rel(path)
        for node in ast.walk(ast.parse(src)):
            if not isinstance(node, ast.Call):
                continue
            fn = node.func
            if not isinstance(fn, ast.Attribute) or fn.attr != "project":
                continue
            if not node.args:
                bad.append(f"{rel}:{node.lineno} project() 缺少事件源")
                continue
            arg = ast.unparse(node.args[0])
            # 独立于类名别名的兜底：任何 project(...) 的实参出现全量来源。
            low = arg.lower()
            if any(tok in low for tok in (
                    "loaded", "journal", "load_events", "iter_events",
                    "full", "all_")):
                bad.append(f"{rel}:{node.lineno} project({arg}) 含全量来源")
                continue
            allowed = _ALLOWED_PROJECT_ARGS.get(arg)
            if arg == "current_events(ctx)" or (
                    allowed is not None and rel in allowed):
                continue
            value = fn.value
            if not (isinstance(value, ast.Name)
                    and value.id == "DisplayProjector"):
                # 非 DisplayProjector.project：由全量来源兜底判据覆盖。
                continue
            bad.append(
                f"{rel}:{node.lineno} DisplayProjector.project({arg}) "
                "不是当前 ContextWindow")
    if bad:
        _fail("展示投影出现完整 journal/loaded events：" + "；".join(bad))
        return 1
    print("✅ DisplayProjector.project 只作用于当前 ContextWindow/显式白名单")
    return 0


def check_subagent_no_full_messages() -> int:
    """subagent 持久化不得构造 full_msgs/全量 messages_log。"""
    path = PKG / "orch" / "subagent_sessions.py"
    src = path.read_text(encoding="utf-8")
    tree = ast.parse(src)
    problems: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id == "full_msgs":
            problems.append(f"{_rel(path)}:{node.lineno} 使用 full_msgs")
        if (isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "project"):
            problems.append(
                f"{_rel(path)}:{node.lineno} 直接调用 project（应走页尾）")
    persist_calls = [
        node for node in ast.walk(tree)
        if isinstance(node, ast.Call) and _call_name(node) == "persist_turn"]
    if not persist_calls:
        problems.append(f"{_rel(path)} 缺少 persist_turn 落盘调用")
    for call in persist_calls:
        keywords = {kw.arg: kw.value for kw in call.keywords if kw.arg}
        value = keywords.get("messages_log")
        if not (isinstance(value, ast.Name)
                and value.id in ("tail_msgs", "_tail_msgs")):
            problems.append(
                f"{_rel(path)}:{call.lineno} persist_turn.messages_log "
                "必须是尾页变量（tail_msgs）")
    if problems:
        _fail("subagent 全量持久化残留：" + "；".join(problems))
        return 1
    print("✅ subagent 持久化只用尾页（无 full_msgs/全量 messages_log）")
    return 0


def check_load_pure() -> int:
    methods = _method_defs()
    banned = [name for name in ("load", "recover") if name in methods]
    if banned:
        _fail("公开全量入口不得存在：" + "、".join(f"`{n}`" for n in banned))
        return 1
    body = (methods.get("load_window", "") + "\n\n"
            + methods.get("_load_unbounded", ""))
    if not body:
        _fail("缺少 load_window/_load_unbounded 读取入口")
        return 1
    problems = []
    calls = _call_names(body)
    for name in ("repair_dangling", "load_events"):
        if name in calls:
            problems.append(f"`{name}()`")
    for token in ("write_text", "messages_log",
                  "build_messages", "_ui_messages_from_events"):
        if token in body:
            problems.append(f"`{token}`")
    if problems:
        _fail("load_window 必须是纯读的事件投影，发现：" + "、".join(problems))
        return 1
    print("✅ load_window 纯读（无写盘/无 messages_log/无 load_events）")
    return 0


def check_transcript_no_model() -> int:
    src = (PKG / "orch" / "transcript.py").read_text(encoding="utf-8")
    for node in ast.walk(ast.parse(src)):
        if not isinstance(node, ast.Call):
            continue
        fn = node.func
        name = (fn.id if isinstance(fn, ast.Name)
                else fn.attr if isinstance(fn, ast.Attribute) else "")
        if name == "build_messages":
            _fail("orch/transcript.py 不得调用 build_messages（模型序列化器另路）")
            return 1
    print("✅ transcript 不调用模型序列化器")
    return 0


def check_no_second_writer() -> int:
    files = [
        PKG / "product" / "orch" / "command_audit.py",
        PKG / "product" / "orch" / "turn_boundary.py",
        PKG / "product" / "orch" / "auto_title.py",
    ]
    bad = []
    for path in files:
        src = path.read_text(encoding="utf-8")
        if "messages_log.append" in src or "messages_log.extend" in src:
            bad.append(str(path.relative_to(PKG)))
    if bad:
        _fail("发现第二写者（messages_log.append/extend）：" + "、".join(bad))
        return 1
    print("✅ 命令/边界/标题无第二写者")
    return 0


def check_no_cost_writer() -> int:
    """B++：loop 不得再以 set_last_usage 独立写 cost；usage 必须进 assistant 事件。"""
    src = (PKG / "core" / "loop.py").read_text(encoding="utf-8")
    for node in ast.walk(ast.parse(src)):
        if not isinstance(node, ast.Call):
            continue
        fn = node.func
        name = (fn.id if isinstance(fn, ast.Name)
                else fn.attr if isinstance(fn, ast.Attribute) else "")
        if name == "set_last_usage":
            _fail("core/loop.py 仍有独立 cost 写者 set_last_usage")
            return 1
    if "sys_request" not in src:
        _fail("core/loop.py 缺少 sys_request 发送前落盘")
        return 1
    ctx_src = (PKG / "core" / "context.py").read_text(encoding="utf-8")
    if "ACTION_BARRIERS" not in ctx_src:
        _fail("缺少 ACTION_BARRIERS 小表")
        return 1
    print("✅ 无独立 cost 写者；sys_request/ACTION_BARRIERS 在位")
    return 0


def check_no_legacy_wal() -> int:
    """M1.1b：旧生成级 WAL/SessionJournal 兼容面不得复活。"""
    import re
    bad = []
    for path in list((PKG / "orch").rglob("*.py")) + list(
            (PKG / "product").rglob("*.py")):
        src = path.read_text(encoding="utf-8")
        if ("class SessionJournal" in src or "_make_journal" in src
                or "append_stored_message" in src):
            bad.append(str(path.relative_to(PKG)))
            continue
        if re.search(r"(?<!event_)journal\\s*=", src):
            bad.append(str(path.relative_to(PKG)))
        for token in ("journal.append_user", "journal.feed(",
                      "journal.turn_end(", "journal.append_cost("):
            if token in src:
                bad.append(str(path.relative_to(PKG)))
                break
    if bad:
        _fail("旧 WAL/SessionJournal 残留：" + "、".join(sorted(set(bad))))
        return 1
    print("✅ 无旧生成级 WAL/SessionJournal 兼容面")
    return 0


def check_critical_kinds() -> int:
    sys.path.insert(0, str(PKG.parent))
    from deeparche.orch.event_journal import CRITICAL_KINDS

    want = {"epoch", "turn", "sys_revert", "sys_branch", "sys_reset",
            "sys_recovery", "sys_command", "sys_turn_meta",
            "sys_context_window"}
    if set(CRITICAL_KINDS) != want:
        _fail(f"CRITICAL_KINDS 漂移：{sorted(CRITICAL_KINDS)} != {sorted(want)}")
        return 1
    if "sys_internal" in CRITICAL_KINDS:
        _fail("sys_internal 不得整类 critical")
        return 1
    print("✅ CRITICAL_KINDS 事实（turn 在内；sys_internal/历史别名在外）")
    return 0


def main() -> int:
    failed = 0
    for fn in (check_load_pure, check_transcript_no_model,
               check_no_second_writer, check_no_cost_writer,
               check_no_legacy_wal, check_critical_kinds,
               check_no_production_load_events, check_display_project_bounded,
               check_subagent_no_full_messages,
               check_no_production_from_events):
        failed += fn()
    if failed:
        print(f"\n转录路径守卫失败：{failed} 项")
        return 1
    print("\n✅ 转录路径守卫全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
