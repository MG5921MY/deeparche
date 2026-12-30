#!/usr/bin/env python3
"""memory_docs 工具（project/global Markdown 只读记忆）行为测试。

覆盖（PLAN-000526 / OUT-000891）：
- 固定 schema：action=search/read（默认 search）、scope=project/global、
  query/path/limit；无 session/save/forget/form/id/title/description/body；
- search：project/global 默认 all、scope 隔离、CJK/ASCII、单字 CJK 共享
  fallback、score floor、limit/页脚、命中 `[scope=...] 根相对路径:行号 score=...`
  + snippet、摘要截断显式标记 + read 提示；
- read：显式 scope + 根相对 path；返回 Markdown；不存在/越界/损坏可见失败；
- 安全剪枝：隐藏目录/文件、.git、二进制 NUL、超大、越界 symlink；
- 根不存在/未配置 backend 的可见语义；不自动注入。

运行：python tests/test_memory_docs_tool.py
"""

import os
import sys
import tempfile
from pathlib import Path

code_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, code_dir)
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402,F401

from deeparche.builtin.limits import ToolLimits  # noqa: E402
from deeparche.builtin.memory_docs_tool import register_memory_docs_tool  # noqa: E402
from deeparche.core.tools import ToolRegistry  # noqa: E402


def _roots(tmp: str) -> dict[str, Path]:
    base = Path(tmp)
    project = base / "project_memory" / "documents"
    global_ = base / "global_memory" / "documents"
    project.mkdir(parents=True)
    global_.mkdir(parents=True)
    return {"project": project, "global": global_}


def _tool(roots=None, limits=None):
    reg = ToolRegistry()
    register_memory_docs_tool(reg, doc_roots=roots, limits=limits)
    return reg.get("memory_docs")


def _write(path: Path, content: str | bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, bytes):
        path.write_bytes(content)
    else:
        path.write_text(content, encoding="utf-8", newline="\n")
    return path


def test_schema_static_and_read_only():
    tmp = tempfile.mkdtemp(prefix="mdocs_schema_")
    roots = _roots(tmp)
    d1 = _tool(roots, ToolLimits())
    d2 = _tool(roots, ToolLimits(memory_search_limit=1, memory_snippet_chars=1))
    assert d1.description == d2.description, "描述必须固定"
    assert d1.parameters == d2.parameters, "schema 必须固定"
    props = set(d1.parameters["properties"])
    assert props == {"action", "scope", "query", "path", "limit"}, props
    assert not ({"session", "save", "forget", "form", "id", "title",
                 "description", "body"} & props), props
    assert d1.parameters["required"] == []
    assert d1.read_only is True and d1.writes_local is False
    assert d1.risk_level == "low"
    for value in (d1.description, str(d1.parameters)):
        assert tmp not in value, "schema/description 不得泄漏注入路径"
    print("✅ memory_docs schema/description 固定（只读 + 无 session/save/forget）")


def test_search_scopes_and_read():
    tmp = tempfile.mkdtemp(prefix="mdocs_search_")
    roots = _roots(tmp)
    _write(roots["project"] / "notes" / "design.md",
           "# 设计\n路径校验很重要\n\n第二段 needle project")
    _write(roots["global"] / "prefs.md", "偏好：全局约定 needle global\n")
    fn = _tool(roots).fn
    out_all = fn(action="search", query="needle")
    assert "scope=project" in out_all and "notes/design.md" in out_all, out_all
    assert "scope=global" in out_all and "prefs.md" in out_all, out_all
    assert "score=" in out_all and "needle" in out_all, out_all
    assert str(roots["project"]) not in out_all, "locator 必须是根相对路径"
    out_p = fn(action="search", scope="project", query="needle")
    assert "notes/design.md" in out_p and "prefs.md" not in out_p, out_p
    out_g = fn(action="search", scope="global", query="needle")
    assert "prefs.md" in out_g and "notes/design.md" not in out_g, out_g
    # read：显式 scope + 根相对 path；返回 Markdown 原文
    text_p = fn(action="read", scope="project", path="notes/design.md")
    assert "路径校验很重要" in text_p and "needle project" in text_p, text_p
    text_g = fn(action="read", scope="global", path="prefs.md")
    assert "全局约定" in text_g, text_g
    assert "错误" in fn(action="read", path="prefs.md"), "read 必须显式 scope"
    assert "错误" in fn(action="read", scope="project")
    assert "错误" in fn(action="read", scope="session", path="prefs.md")
    assert "错误" in fn(action="search", scope="session", query="needle")
    print("✅ memory_docs project/global search + read + 显式 scope")


def test_search_cjk_line_number_and_limit_footer():
    tmp = tempfile.mkdtemp(prefix="mdocs_lines_")
    roots = _roots(tmp)
    content = "第一行\n\n第二段 路径校验\n命中行 alpha beta\n\n后续\n"
    _write(roots["project"] / "a.md", content)
    for i in range(4):
        _write(roots["project"] / f"many{i}.md", f"needle item {i}\n")
    fn = _tool(roots).fn
    out = fn(action="search", scope="project", query="路径")
    assert "scope=project" in out and "a.md:3" in out, out
    out_line = fn(action="search", scope="project", query="beta")
    assert "a.md:4" in out_line, out_line
    out_lim = fn(action="search", scope="project", query="needle", limit=2)
    assert "共 4 条" in out_lim and "已显示 2 条" in out_lim, out_lim
    out_all = fn(action="search", scope="project", query="needle", limit=0)
    assert out_all.count("many") >= 4, out_all
    assert "无匹配" in fn(action="search", query="不存在的词xyz")
    print("✅ memory_docs CJK / 命中行号 / limit 页脚")


def test_read_containment_and_errors():
    tmp = tempfile.mkdtemp(prefix="mdocs_contain_")
    roots = _roots(tmp)
    _write(roots["project"] / "ok.md", "ok content")
    outside = _write(Path(tmp) / "outside.md", "outside secret")
    _write(roots["project"] / "bin.md", b"needle\x00binary")
    _write(roots["project"] / "bad.md", b"\xff\xfe\x00")
    _write(roots["project"] / "note.txt", "not markdown")
    fn = _tool(roots).fn
    assert "错误" in fn(action="read", scope="project", path="../outside.md")
    assert "错误" in fn(action="read", scope="project",
                       path=str(outside))
    assert "错误" in fn(action="read", scope="project", path="missing.md")
    assert "错误" in fn(action="read", scope="project", path="note.txt")
    assert "错误" in fn(action="read", scope="project", path="bin.md")
    assert "错误" in fn(action="read", scope="project", path="bad.md")
    assert "ok content" in fn(action="read", scope="project", path="ok.md")
    # symlink 越界：read 可见越界错误；search 跳过
    link = roots["project"] / "link.md"
    symlink_ok = True
    try:
        os.symlink(outside, link)
    except OSError:
        symlink_ok = False
    if symlink_ok:
        out_link = fn(action="read", scope="project", path="link.md")
        assert "错误" in out_link and "越界" in out_link, out_link
        out_search = fn(action="search", scope="project", query="outside")
        assert "link.md" not in out_search, out_search
    print("✅ memory_docs read containment / 损坏可见失败 / 越界 symlink")


def test_search_prunes_hidden_git_binary_oversize():
    tmp = tempfile.mkdtemp(prefix="mdocs_prune_")
    roots = _roots(tmp)
    _write(roots["project"] / "ok.md", "needle ok")
    _write(roots["project"] / ".hidden" / "secret.md", "needle hidden")
    _write(roots["project"] / ".git" / "config.md", "needle git")
    _write(roots["project"] / ".dot.md", "needle dot")
    _write(roots["project"] / "bin.md", b"needle\x00binary")
    _write(roots["project"] / "big.md", "needle " + ("x" * 500))
    _write(roots["project"] / "note.txt", "needle text")
    _write(roots["project"] / "sub.md", "needle markdown")
    _write(roots["project"] / "other.markdown", "needle markdown-ext")
    lim = ToolLimits(memory_docs_file_max_bytes=200)
    fn = _tool(roots, lim).fn
    out = fn(action="search", scope="project", query="needle")
    assert "ok.md" in out and "sub.md" in out and "other.markdown" in out, out
    for forbidden in (".hidden", ".git", ".dot.md", "bin.md", "big.md",
                      "note.txt"):
        assert forbidden not in out, f"应剪枝 {forbidden}: {out}"
    assert "错误" in fn(action="read", scope="project", path="big.md")
    print("✅ memory_docs 安全剪枝（隐藏/.git/二进制/超大/非 md）+ .markdown")


def test_search_roots_missing_empty_and_unconfigured():
    tmp = tempfile.mkdtemp(prefix="mdocs_empty_")
    missing = {"project": Path(tmp) / "no_such_project",
               "global": Path(tmp) / "no_such_global"}
    fn = _tool(missing).fn
    assert "为空" in fn(action="search", query="x")
    assert "为空" in fn(action="search", scope="project", query="x")
    bare = _tool(None).fn
    assert "为空" in bare(action="search", query="x")
    assert "未配置" in bare(action="search", scope="project", query="x")
    assert "未配置" in bare(action="read", scope="project", path="a.md")
    # search 无 query 可见错误
    assert "错误" in bare(action="search", query="  ")
    assert "非法操作" in bare(action="forget", scope="project")
    print("✅ memory_docs 根不存在按空 / 未配置 backend 可见报错 / 非法操作")


def test_config_file_max_bytes_small_and_zero():
    """配置驱动的 memory_docs 单文档上限：小上限跳过/read 失败；0=不限；默认 2MiB。"""
    from deeparche.product.tools.registry import build_tool_limits

    tmp = tempfile.mkdtemp(prefix="mdocs_cap_")
    roots = _roots(tmp)
    _write(roots["project"] / "small.md", "needle small")
    _write(roots["project"] / "big.md", "needle big " + ("x" * 500))
    small_lim = build_tool_limits({"memory": {"file_max_bytes": 100}})
    assert small_lim.memory_docs_file_max_bytes == 100
    fn_small = _tool(roots, small_lim).fn
    out_small = fn_small(action="search", scope="project", query="needle")
    assert "small.md" in out_small and "big.md" not in out_small, out_small
    read_small = fn_small(action="read", scope="project", path="big.md")
    assert "错误" in read_small and "上限" in read_small, read_small
    zero_lim = build_tool_limits({"memory": {"file_max_bytes": 0}})
    assert zero_lim.memory_docs_file_max_bytes == 0
    fn_zero = _tool(roots, zero_lim).fn
    out_zero = fn_zero(action="search", scope="project", query="needle")
    assert "small.md" in out_zero and "big.md" in out_zero, out_zero
    read_zero = fn_zero(action="read", scope="project", path="big.md")
    assert "needle big" in read_zero, read_zero
    default_lim = build_tool_limits({})
    assert default_lim.memory_docs_file_max_bytes == 2 * 1024 * 1024
    fn_default = _tool(roots, default_lim).fn
    out_default = fn_default(action="search", scope="project", query="needle")
    assert "big.md" in out_default and "small.md" in out_default, out_default
    print("✅ memory_docs file_max_bytes 配置生效（小上限跳过/read 失败；0 不限；默认 2MiB）")


def test_search_budget_footer_protection_and_zero_budget():
    """共享 renderer 预算/页脚保护（limit=0/大 snippet）+ budget=0 保持原行为。"""
    from deeparche.product.tools.registry import build_tool_limits

    tmp = tempfile.mkdtemp(prefix="mdocs_budget_")
    roots = _roots(tmp)
    for i in range(8):
        _write(roots["project"] / f"doc{i}.md",
               f"needle item {i} " + ("x" * 100))
    lim = build_tool_limits({
        "result_truncate_limit": 500,
        "memory": {"search_limit": 0, "snippet_chars": 1000,
                   "footer_reserve": 120},
    })
    assert lim.result_budget == 500 and lim.memory_footer_reserve == 120
    out = _tool(roots, lim).fn(action="search", scope="project", query="needle")
    assert len(out) <= 500, (len(out), out)
    assert "共 8 条" in out and "已显示 " in out, out
    assert "预算" in out and "裁剪" in out, out
    assert "limit=0 显示全部" in out, out
    shown = out.count("[scope=project]")
    assert 1 <= shown < 8, (shown, out)
    assert f"已显示 {shown} 条" in out, (shown, out)
    lim0 = ToolLimits(result_budget=0, memory_footer_reserve=512)
    fn0 = _tool(roots, lim0).fn
    out_all = fn0(action="search", scope="project", query="needle", limit=0)
    assert "预算" not in out_all and "裁剪" not in out_all, out_all
    assert out_all.count("[scope=project]") == 8, out_all
    assert "共 8 条" not in out_all, "total==shown 不强制页脚"
    out_lim = fn0(action="search", scope="project", query="needle", limit=2)
    assert "共 8 条" in out_lim and "已显示 2 条" in out_lim, out_lim
    assert "预算" not in out_lim, out_lim
    print("✅ memory_docs search 共享预算/页脚保护 + budget=0 保持原行为")


def test_search_budget_insufficient_visible_error():
    """极端预算/无可显示条目返回可见“结果预算不足”错误（含 total/budget）。"""
    tmp = tempfile.mkdtemp(prefix="mdocs_budget_err_")
    roots = _roots(tmp)
    for i in range(3):
        _write(roots["project"] / f"doc{i}.md",
               f"needle item {i} " + ("x" * 100))
    fn_tiny = _tool(roots, ToolLimits(
        result_budget=1, memory_footer_reserve=0)).fn
    out_tiny = fn_tiny(action="search", scope="project", query="needle")
    assert "结果预算不足" in out_tiny and "共 3 条" in out_tiny, out_tiny
    assert "1 字符" in out_tiny, out_tiny
    fn_reserve = _tool(roots, ToolLimits(
        result_budget=100, memory_footer_reserve=512)).fn
    out_reserve = fn_reserve(action="search", scope="project", query="needle")
    assert "结果预算不足" in out_reserve and "共 3 条" in out_reserve, out_reserve
    assert "100 字符" in out_reserve, out_reserve
    fn_tight = _tool(roots, ToolLimits(
        result_budget=120, memory_footer_reserve=40)).fn
    out_tight = fn_tight(action="search", scope="project", query="needle")
    assert "结果预算不足" in out_tight and "共 3 条" in out_tight, out_tight
    print("✅ memory_docs 预算不足可见错误（含 total/budget；reserve 占满/首条超限）")


def test_shared_cjk_single_char_and_truncation_marker():
    """共享单字 CJK fallback 命中/无命中 + 截断显式 read 提示 + 空 query/*。"""
    tmp = tempfile.mkdtemp(prefix="mdocs_cjk_")
    roots = _roots(tmp)
    _write(roots["project"] / "design.md",
           "路径校验很重要\n\n记住这个节点\n\n报告 alpha\n")
    _write(roots["project"] / "long.md",
           "记 " + ("x" * 200) + " TAIL-DOC-MARKER")
    _write(roots["global"] / "prefs.md", "偏好：全局约定\n")
    fn = _tool(roots).fn
    out_ji = fn(action="search", scope="project", query="记")
    assert "design.md:3" in out_ji and "score=" in out_ji, out_ji
    assert "记" in out_ji and "prefs.md" not in out_ji, out_ji
    out_bao = fn(action="search", scope="project", query="报")
    assert "design.md:5" in out_bao, out_bao
    assert "无匹配" in fn(action="search", scope="project", query="罕")
    out_multi = fn(action="search", scope="project", query="记住")
    assert "design.md:3" in out_multi, out_multi
    lim = ToolLimits(memory_snippet_chars=20)
    fn_small = _tool(roots, lim).fn
    out_trunc = fn_small(action="search", scope="project", query="记")
    assert "long.md" in out_trunc and "…" in out_trunc, out_trunc
    assert "[摘要已截断；用 read long.md 查看全文]" in out_trunc, out_trunc
    assert "TAIL-DOC-MARKER" not in out_trunc, out_trunc
    read_full = fn_small(action="read", scope="project", path="long.md")
    assert "TAIL-DOC-MARKER" in read_full, read_full
    out_empty = fn(action="search", query="  ")
    assert "错误" in out_empty, out_empty
    assert "list" not in out_empty, out_empty
    out_star = fn(action="search", query="*")
    assert "无匹配" in out_star and "design.md" not in out_star, out_star
    print("✅ memory_docs 共享单字 CJK fallback + 截断 read 提示 + 空 query/*")


def test_no_auto_injection_and_shared_format():
    tmp = tempfile.mkdtemp(prefix="mdocs_inject_")
    roots = _roots(tmp)
    marker = "UNIQUE-DOC-MARKER-81723"
    _write(roots["project"] / "doc.md", marker)
    tool = _tool(roots)
    out = tool.fn(action="search", scope="project", query="marker")
    assert marker in out, out
    assert marker not in tool.description
    assert marker not in str(tool.parameters)
    print("✅ memory_docs 不自动注入 + 结果含 scope/locator/line/score/snippet")


if __name__ == "__main__":
    setup_stdout()
    tests = [
        test_schema_static_and_read_only,
        test_search_scopes_and_read,
        test_search_cjk_line_number_and_limit_footer,
        test_read_containment_and_errors,
        test_search_prunes_hidden_git_binary_oversize,
        test_search_roots_missing_empty_and_unconfigured,
        test_config_file_max_bytes_small_and_zero,
        test_search_budget_footer_protection_and_zero_budget,
        test_search_budget_insufficient_visible_error,
        test_shared_cjk_single_char_and_truncation_marker,
        test_no_auto_injection_and_shared_format,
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
        print(f"\nmemory_docs 测试: {len(tests) - failed}/{len(tests)} 通过，{failed} 失败")
        sys.exit(1)
    print(f"\nmemory_docs 测试全部通过 ✅（{len(tests)} 项）")
