"""文件工具集测试——read 目录 / file_grep / file_glob（内置实现 + 安全性）。"""

import os
import sys
import tempfile
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._test_bootstrap import setup_stdout  # 任务E单源


def setup_workdir():
    """构造测试工作区：a.py（含关键词）、sub/b.txt、.git/x.py（应跳过）。"""
    work = tempfile.mkdtemp(prefix="test_files_")
    (Path(work) / "a.py").write_text("line1\nkeyword here\nline3\n", encoding="utf-8")
    (Path(work) / "sub").mkdir()
    (Path(work) / "sub" / "b.txt").write_text("nothing here\n", encoding="utf-8")
    (Path(work) / ".git").mkdir()
    (Path(work) / ".git" / "x.py").write_text("keyword in git\n", encoding="utf-8")
    (Path(work) / ".env").write_text("API_KEY=secret keyword\n", encoding="utf-8")  # 敏感文件
    return work


def get_tools(work):
    from deeparche.core.tools import ToolRegistry
    from deeparche.builtin.file_tools import register_file_tools

    reg = ToolRegistry()
    register_file_tools(reg, work)
    return {name: reg._tools[name].fn for name in ("file_read", "file_grep", "file_glob")}


def test_read_directory():
    """file_read 目录 → 条目列表（子目录 / 后缀）。"""
    work = setup_workdir()
    fns = get_tools(work)
    out = fns["file_read"](".")
    assert "sub/" in out, "子目录应带 / 后缀"
    assert "a.py" in out
    assert "b.txt" not in out, "不递归（b.txt 在 sub 内）"
    assert ".git/" in out, "目录显式列举应包含隐藏目录"
    assert ".env" in out, "目录显式列举不应应用 skip_files"


def test_read_file_paging():
    """file_read 文件分页（2026-09-13：页脚给总行数与续读 offset）。"""
    work = setup_workdir()
    fns = get_tools(work)
    full = fns["file_read"]("a.py")
    assert "keyword here" in full
    assert "[共 3 行——已显示 1-3 行（文件末尾）" in full, full
    out = fns["file_read"]("a.py", offset=2, limit=1)
    assert "keyword here" in out, out      # 行号前缀（2026-10-03 默认开）
    assert "[共 3 行——已显示 2-2 行；继续读取：offset=3" in out, out
    # limit<=0 = 全部行（0=不限 平台语义）
    out_all = fns["file_read"]("a.py", limit=0)
    assert "line1" in out_all and "line3" in out_all
    # 越界 offset 可见提示（不静默）
    assert "超出文件末尾" in fns["file_read"]("a.py", offset=99)


def test_grep_limits_and_visible_skip():
    """file_grep：超限文件跳过可见计数 / 单行省略标记 / max_results=0 不限。"""
    work = setup_workdir()
    fns = get_tools(work)
    # 极端小的 max_file_bytes → 全部文件跳过（可见计数——不再静默）
    out = fns["file_grep"](".", "keyword", max_file_bytes=10)
    assert "跳过" in out and "max_file_bytes" in out, out
    # 长行可见省略标记（行上限 2026-10-19 已放宽至 1000 ⇒ 造一条更长的行）
    (Path(work) / "long.txt").write_text("keyword " + "z" * 1500 + "\n",
                                         encoding="utf-8")
    out2 = fns["file_grep"](".", "keyword", include="*.txt",
                            max_file_bytes=0)
    assert " …" in out2, f"单行超长应有可见省略标记: {out2[-120:]}"
    # max_results=0（不限）→ 全部命中可见
    (Path(work) / "m1.py").write_text("keyword\n", encoding="utf-8")
    (Path(work) / "m2.py").write_text("keyword\n", encoding="utf-8")
    out3 = fns["file_grep"](".", "keyword", include="*.py", max_results=0)
    assert "m1.py" in out3 and "m2.py" in out3 and "a.py" in out3, out3
    # 最大 1 条 → 分页页脚（继续 offset）；不伪造 total
    out4 = fns["file_grep"](".", "keyword", include="*.py", max_results=1)
    assert "本页已满" in out4 and "offset=1" in out4, out4
    # offset 生效：第二页换一条命中（页脚可继续）
    out5 = fns["file_grep"](".", "keyword", include="*.py",
                            max_results=1, offset=1)
    assert "本页已满" in out5 and "offset=2" in out5, out5
    assert out4.splitlines()[0] != out5.splitlines()[0], (out4, out5)


def test_grep_basic_and_skip():
    """file_grep：匹配 + 跳过 .git 目录与 .env 敏感文件。"""
    work = setup_workdir()
    fns = get_tools(work)
    out = fns["file_grep"](".", "keyword")
    assert "a.py:2:1:keyword here" in out, out   # 命中行含列号（2026-10-03）
    assert ".git" not in out, "应跳过 .git"
    assert ".env" not in out, "应跳过 .env 敏感文件（密钥不进上下文）"
    # include 过滤
    out2 = fns["file_grep"](".", "keyword", include="*.txt")
    assert "No matches" in out2 or "b.txt" not in out2, "include=*.txt 不应匹配 py"
    # 花括号真展开（2026-08-19 C16 修复：{ts,tsx} 此前被 split(",") 拆坏——
    # 组内逗号永不匹配——现为真展开）
    (Path(work) / "c.txt").write_text("keyword here\n", encoding="utf-8")
    out_b = fns["file_grep"](".", "keyword", include="*.{py,txt}")
    assert "a.py" in out_b and "c.txt" in out_b, f"花括号展开应命中 py+txt: {out_b}"
    # 逗号 + 花括号组合（顶层逗号分隔——花括号组内逗号不拆）
    out_c = fns["file_grep"](".", "keyword", include="*.py, *.{txt,md}")
    assert "a.py" in out_c and "c.txt" in out_c, f"组合过滤应命中: {out_c}"
    # 非法正则
    out3 = fns["file_grep"](".", "[")
    assert "非法正则" in out3


def test_glob_basic():
    """file_glob：模式匹配 + 跳过 .git/.env。"""
    work = setup_workdir()
    fns = get_tools(work)
    out = fns["file_glob"]("**/*.py")
    assert "a.py" in out
    assert ".git" not in out, "应跳过 .git"
    out2 = fns["file_glob"]("**/*.txt")
    assert "b.txt" in out2
    out3 = fns["file_glob"]("**/*.rs")
    assert "未找到文件" in out3
    # .env 敏感文件不出现在搜索结果
    out4 = fns["file_glob"]("*")
    assert ".env" not in out4, "应跳过 .env"


def test_workspace_boundary():
    """安全性：工作区外访问管控在安全策略层（工具内不再拒绝——执行前审批）。

    设计说明（对齐 Codex permission-in-call-layer）：工具内守卫已移除，
    外部路径由 SafetyPolicy 判定（external_path_default，默认 confirm）。
    工具本身对工作区外路径正常规范化（读取由调用方审批后放行）。
    """
    work = setup_workdir()
    fns = get_tools(work)
    # 工具不再硬拒工作区外路径（规范化后尝试读取——不存在/无匹配时按结果处理）
    out = fns["file_grep"]("../../outside", "x")
    assert "Error" in out or "No files" in out or "No matches" in out, \
        f"工作区外路径规范化后按结果处理: {out}"


def test_tools_config_extension():
    """toml [tools] 扩展：skip_dirs/skip_files/readonly_paths/ignore_files。"""
    from deeparche.core.tools import ToolRegistry
    from deeparche.builtin.file_tools import register_file_tools

    work = tempfile.mkdtemp(prefix="test_cfg_")
    (Path(work) / "vendor").mkdir()
    (Path(work) / "vendor" / "v.py").write_text("keyword here\n", encoding="utf-8")
    (Path(work) / "keep.py").write_text("keyword here\n", encoding="utf-8")
    (Path(work) / "secret.json").write_text("keyword here\n", encoding="utf-8")
    # .deeparcheignore：忽略 vendor/ 与 *.tmp
    (Path(work) / ".deeparcheignore").write_text("vendor/\n*.tmp\n", encoding="utf-8")

    cfg = {"skip_dirs": ["generated"], "skip_files": ["secret.json"],
           "readonly_paths": ["config/private.toml"], "ignore_files": [".gitignore", ".deeparcheignore"]}
    (Path(work) / "generated").mkdir()
    (Path(work) / "generated" / "g.py").write_text("keyword here\n", encoding="utf-8")

    reg = ToolRegistry()
    register_file_tools(reg, work, file_config=cfg)
    fns = {n: reg._tools[n].fn for n in ("file_grep", "file_glob", "file_write")}

    # skip_files 扩展：secret.json 被跳过
    out = fns["file_grep"](".", "keyword")
    assert "secret.json" not in out, "toml skip_files 应生效"
    assert "keep.py" in out
    # skip_dirs 扩展：generated 被跳过
    assert "generated" not in out, "toml skip_dirs 应生效"
    # ignore_files：.deeparcheignore 的 vendor/ 被忽略
    assert "vendor" not in out, ".deeparcheignore 应生效"
    # readonly_paths 扩展：写保护（2026-08-26 C2：保护拒绝经哨兵——
    # 文案进异常消息；直调 fn 收到 ToolError，经 registry 包装则结构化）
    from deeparche.core.errors import ToolError as _TE
    def _expect_protected(make_call, tag):
        try:
            got = make_call()
        except _TE as exc:
            assert "readonly" in str(exc), f"{tag} 应含 readonly 文案: {exc}"
        else:
            assert isinstance(got, str) and "readonly" in got, \
                f"{tag} 应为保护文本: {got!r}"
    _expect_protected(lambda: fns["file_write"]("config/private.toml", "y=2"),
                      "toml readonly_paths")


def test_tools_config_replace_mode():
    """replace 模式：完全覆盖内置（教学演示可搜索 .env 等）。"""
    from deeparche.core.tools import ToolRegistry
    from deeparche.builtin.file_tools import register_file_tools

    work = tempfile.mkdtemp(prefix="test_cfg_")
    (Path(work) / ".env").write_text("SECRET=keyword here\n", encoding="utf-8")
    (Path(work) / "main.py").write_text("keyword here\n", encoding="utf-8")

    # replace：skip_files 清空内置 → .env 可被搜索（教学场景）
    reg = ToolRegistry()
    register_file_tools(reg, work, file_config={
        "skip_files": [], "skip_files_mode": "replace",
    })
    fns = {n: reg._tools[n].fn for n in ("file_grep", "file_write")}
    out = fns["file_grep"](".", "keyword")
    assert ".env" in out, "replace 清空后 .env 应可搜索"

    # replace：readonly_paths 覆盖 → .env 可写（教学演示）
    reg2 = ToolRegistry()
    register_file_tools(reg2, work, file_config={
        "readonly_paths": [], "readonly_paths_mode": "replace",
    })
    out2 = reg2._tools["file_write"].fn(".env", "x=1")
    assert "readonly" not in out2, "replace 清空后 .env 应可写"

    # extend 默认仍保护 .env（回归——哨兵形态适配）
    from deeparche.core.errors import ToolError as _TE2
    reg3 = ToolRegistry()
    register_file_tools(reg3, work)
    try:
        out3 = reg3._tools["file_write"].fn(".env", "x=1")
        assert "readonly" in out3, f"extend 默认应保护 .env: {out3!r}"
    except _TE2 as exc:
        assert "readonly" in str(exc), f"extend 默认应保护 .env: {exc}"


def test_glob_empty_state_and_pure_paths():
    """D2：仅空结果提示过滤/绕过；非空保持纯路径；offset 超界保持既有提示。"""
    work = tempfile.mkdtemp(prefix="glob_empty_")
    (Path(work) / "only.py").write_text("x\n", encoding="utf-8")
    fns = get_tools(work)

    empty = fns["file_glob"]("**/*.rs")
    assert empty.startswith("未找到文件"), empty
    assert "ignore/SKIP_DIRS/hidden" in empty and "no_ignore=true" in empty, empty
    assert fns["file_glob"]("**/*.rs", no_ignore=True) == "未找到文件"

    over = fns["file_glob"]("*.py", offset=99)
    assert "offset=99 超出结果" in over, over

    paths = fns["file_glob"]("*.py", max_results=0)
    assert paths == "only.py", paths      # 非空：纯路径，不带状态行/提示


def test_ignore_patterns():
    """gitignore 语法解析：注释/目录/否定/锚定/跨层。

    2026-10-03：语义迁至**单源** `deeparche.builtin.ignore_rules`（旧私有
    `_load_ignore_patterns`/`_is_ignored` 已删除）——本用例保留等价断言，
    更完整的语义矩阵见 `tests/test_ignore_rules.py`。
    """
    from deeparche.builtin.ignore_rules import load_ignore_rules

    work = tempfile.mkdtemp(prefix="test_ign_")
    (Path(work) / ".deeparcheignore").write_text(
        "# 注释\nnode_modules\nbuild/\n*.log\n!keep.log\n", encoding="utf-8")
    rules = load_ignore_rules(work, (".deeparcheignore",))
    assert rules.is_ignored("node_modules/x.js")
    assert rules.is_ignored("a/build/out.js")
    assert rules.is_ignored("logs/err.log")
    assert not rules.is_ignored("logs/keep.log"), "否定模式应恢复"
    assert not rules.is_ignored("src/main.py")


def test_glob_absolute_wildcard_split():
    """绝对 pattern 拆分（第三小修批次）：`**` 可用 / `[` 目录名不误判 / 越界拒绝。

    背景：第二轮复审修复"首个通配符段拆分"曾把 `[` 视为通配符起点——
    data[1] 这类 Windows 合法目录名被拆成 dir=data + pattern=[1]/*.py
    （字符类匹配目录 "1"——查询失效）。修正：仅 `*`/`?` 触发拆分。
    """
    from deeparche.core.tools import ToolRegistry
    from deeparche.builtin.file_tools import register_file_tools

    work = tempfile.mkdtemp(prefix="test_abswild_")
    (Path(work) / "top.py").write_text("", encoding="utf-8")
    (Path(work) / "sub").mkdir()
    (Path(work) / "sub" / "deep.py").write_text("", encoding="utf-8")
    (Path(work) / "data[1]").mkdir()
    (Path(work) / "data[1]" / "f.py").write_text("", encoding="utf-8")
    outside = tempfile.mkdtemp(prefix="test_abswild_out_")
    (Path(outside) / "o.txt").write_text("", encoding="utf-8")

    reg = ToolRegistry()
    register_file_tools(reg, work)
    fn = reg._tools["file_glob"].fn
    abs_work = os.path.abspath(work)

    # 绝对 ** 组合（第二轮复审修复项——回归守护）
    out = fn(pattern=os.path.join(abs_work, "**", "*.py"))
    assert "top.py" in out and "deep.py" in out, out
    # `[` 目录名（第三小修批次——回归修复项）
    out2 = fn(pattern=os.path.join(abs_work, "data[1]", "*.py"))
    assert "f.py" in out2, f"data[1] 目录应字面匹配: {out2}"
    # 绝对越界拒绝
    # 2026-08-26 C2：越界拒绝经 ToolError 哨兵（SANDBOX_BLOCKED）——
    # 直调 fn 收到异常（文案进 message）；经 registry/parallel 包装则为
    # 结构化字典结果。两种形态均合法——按实际到达路径断言。
    from deeparche.core.errors import SANDBOX_BLOCKED as _SB, ToolError as _TE
    try:
        out3 = fn(pattern=os.path.join(outside, "*.txt"))
    except _TE as exc:
        assert exc.code == _SB, f"越界拒绝应携带 SANDBOX_BLOCKED: {exc.code}"
        assert "超出工作区" in str(exc)
    else:
        assert isinstance(out3, str), f"非哨兵路径应返回文本: {out3!r}"
        assert "o.txt" not in out3 and ("Error" in out3 or out3 == "未找到文件")
    # 相对 ** 不误伤
    out4 = fn(pattern="**/*.py")
    assert "top.py" in out4 and "deep.py" in out4


def test_glob_offset_paging():
    """file_glob：稳定排序 + offset 分页；满页给续页；不超页无 footer。"""
    work = setup_workdir()
    fns = get_tools(work)
    for name in ("g1.py", "g2.py", "g3.py"):
        (Path(work) / name).write_text("x\n", encoding="utf-8")
    first = fns["file_glob"]("*.py", max_results=2)
    assert "a.py" in first and "g1.py" in first and "g2.py" not in first, first
    assert "本页已满" in first and "offset=2" in first, first
    second = fns["file_glob"]("*.py", max_results=2, offset=2)
    assert "g2.py" in second and "g3.py" in second and "a.py" not in second, second
    allp = fns["file_glob"]("*.py", max_results=0)
    assert "本页已满" not in allp, allp


def test_read_directory_paging():
    """file_read 目录：offset 1-based / limit 页大小 / total 与继续 offset。"""
    work = tempfile.mkdtemp(prefix="read_dir_")
    for name in ("d1.txt", "d2.txt", "d3.txt"):
        (Path(work) / name).write_text("x\n", encoding="utf-8")
    fns = get_tools(work)
    page = fns["file_read"](".", offset=1, limit=2)
    assert "共 3 项——已显示 1-2 项；继续读取：offset=3" in page, page
    page2 = fns["file_read"](".", offset=3, limit=2)
    assert "已显示 3-3 项（目录末尾）" in page2, page2
    assert "d3.txt" in page2 and "d1.txt" not in page2, page2


def test_glob_pages_are_stable_and_disjoint():
    """file_glob：乱序创建 → 全量排序后分页；页并集 == 全量且无重。"""
    work = setup_workdir()
    fns = get_tools(work)
    for name in ("z9.py", "a2.py", "m5.py", "b1.py", "y8.py", "c3.py"):
        (Path(work) / name).write_text("", encoding="utf-8")
    full = fns["file_glob"]("*.py", max_results=0).splitlines()
    assert len(full) == len(set(full)) == 7, full  # a.py + 6
    seen: list[str] = []
    offset = 0
    for _ in range(10):
        page = fns["file_glob"]("*.py", max_results=2, offset=offset)
        body = [ln for ln in page.splitlines() if not ln.startswith("...")]
        seen.extend(body)
        if "本页已满" not in page:
            break
        offset += len(body)
    assert seen == full, (seen, full)
    assert len(seen) == len(set(seen)), "页并集不得重复"
    # 全量收集 → footer 如实给 total（不伪造）
    first = fns["file_glob"]("*.py", max_results=2, offset=0)
    assert "共 7 项" in first, first


def test_grep_pages_are_stable_and_disjoint():
    """file_grep：稳定候选顺序 + 行序；offset 页无重无漏。"""
    work = tempfile.mkdtemp(prefix="grep_pages_")
    for name in ("f3.txt", "f1.txt", "f2.txt"):
        (Path(work) / name).write_text("hit\nhit\nhit\n", encoding="utf-8")
    fns = get_tools(work)
    full = fns["file_grep"](".", "hit", include="*.txt", max_results=0)
    full_lines = [ln for ln in full.splitlines()
                  if "hit" in ln and not ln.startswith("[")]
    assert len(full_lines) == 9, full
    seen: list[str] = []
    offset = 0
    for _ in range(20):
        page = fns["file_grep"](".", "hit", include="*.txt",
                                max_results=2, offset=offset)
        body = [ln for ln in page.splitlines()
                if "hit" in ln and not ln.startswith("[")]
        seen.extend(body)
        if "本页已满" not in page:
            break
        offset += len(body)
    assert seen == full_lines, (seen, full_lines)
    assert len(seen) == len(set(seen)), "页并集不得重复"


def test_ignore_files_presence_roundtrip():
    """OUT-000317：ignore_files 空列表 presence 不被 truthiness 回退。"""
    from deeparche.core.tools import ToolRegistry
    from deeparche.builtin.file_tools import register_file_tools
    from deeparche.product.orch.config_compose import (
        resolve_file_tools_config,
    )

    work = tempfile.mkdtemp(prefix="test_ignore_presence_")
    (Path(work) / ".gitignore").write_text("ignored.txt\n", encoding="utf-8")
    (Path(work) / "ignored.txt").write_text("needle\n", encoding="utf-8")
    (Path(work) / "visible.txt").write_text("needle\n", encoding="utf-8")

    def grep(cfg):
        reg = ToolRegistry()
        register_file_tools(reg, work, file_config=cfg)
        return reg._tools["file_grep"].fn(".", "needle")

    default_cfg = resolve_file_tools_config({})
    assert default_cfg["ignore_files"] == [
        ".gitignore", ".deeparcheignore"]
    out = grep(default_cfg)
    assert "ignored.txt" not in out, out
    assert "visible.txt" in out, out

    extend_empty = resolve_file_tools_config({"ignore_files": []})
    assert extend_empty["ignore_files"] == [
        ".gitignore", ".deeparcheignore"]
    assert "ignored.txt" not in grep(extend_empty)

    replace_empty = resolve_file_tools_config({
        "ignore_files": [], "ignore_files_mode": "replace"})
    assert replace_empty["ignore_files"] == []
    out = grep(replace_empty)
    assert "ignored.txt" in out, "replace+[] 应清空 ignore 规则"
    assert "visible.txt" in out, out

    replace_user = resolve_file_tools_config({
        "ignore_files": [".cursorignore"], "ignore_files_mode": "replace"})
    assert replace_user["ignore_files"] == [".cursorignore"]

    mode_only = resolve_file_tools_config({"ignore_files_mode": "replace"})
    assert mode_only["ignore_files"] == []
    assert "ignored.txt" in grep(mode_only), "mode-only replace 应清空 ignore"

    # 直接调用 builtin（键缺失）仍用 builtin 默认
    assert "ignored.txt" not in grep({}), "builtin 缺省应加载 .gitignore"
    try:
        register_file_tools(ToolRegistry(), work,
                            file_config={"ignore_files": ".gitignore"})
        raise AssertionError("ignore_files 非数组应 fail-visible")
    except ValueError:
        pass
    print("✅ ignore_files presence（默认/extend []/replace []/mode-only/消费端）")


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    for fn in fns:
        fn()
        print(f"PASS: {fn.__name__}")
    print(f"全部 {len(fns)} 项测试通过")
