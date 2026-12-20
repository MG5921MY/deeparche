"""文件工具集测试——read 目录 / grep / glob（内置实现 + 安全性）。"""

import os
import shutil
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
    return {name: reg._tools[name].fn for name in ("read", "grep", "glob")}


def test_read_directory():
    """read 目录 → 条目列表（子目录 / 后缀）。"""
    work = setup_workdir()
    fns = get_tools(work)
    out = fns["read"](".")
    assert "sub/" in out, "子目录应带 / 后缀"
    assert "a.py" in out
    assert "b.txt" not in out, "不递归（b.txt 在 sub 内）"
    assert ".git/" in out, "目录显式列举应包含隐藏目录"
    assert ".env" in out, "目录显式列举不应应用 skip_files"


def test_read_file_paging():
    """read 文件分页（2026-09-13：页脚给总行数与续读 offset）。"""
    work = setup_workdir()
    fns = get_tools(work)
    full = fns["read"]("a.py")
    assert "keyword here" in full
    assert "[共 3 行——已显示 1-3 行（文件末尾）" in full, full
    out = fns["read"]("a.py", offset=2, limit=1)
    assert "keyword here" in out, out      # 行号前缀（2026-10-03 默认开）
    assert "[共 3 行——已显示 2-2 行；继续读取：offset=3" in out, out
    # limit<=0 = 全部行（0=不限 平台语义）
    out_all = fns["read"]("a.py", limit=0)
    assert "line1" in out_all and "line3" in out_all
    # 越界 offset 可见提示（不静默）
    assert "超出文件末尾" in fns["read"]("a.py", offset=99)


def test_grep_limits_and_visible_skip():
    """grep：超限文件跳过可见计数 / 单行省略标记 / max_results=0 不限。"""
    work = setup_workdir()
    fns = get_tools(work)
    # 极端小的 max_file_bytes → 全部文件跳过（可见计数——不再静默）
    out = fns["grep"](".", "keyword", max_file_bytes=10)
    assert "跳过" in out and "max_file_bytes" in out, out
    # 长行可见省略标记（行上限 2026-10-19 已放宽至 1000 ⇒ 造一条更长的行）
    (Path(work) / "long.txt").write_text("keyword " + "z" * 1500 + "\n",
                                         encoding="utf-8")
    out2 = fns["grep"](".", "keyword", include="*.txt",
                            max_file_bytes=0)
    assert " …" in out2, f"单行超长应有可见省略标记: {out2[-120:]}"
    # max_results=0（不限）→ 全部命中可见
    (Path(work) / "m1.py").write_text("keyword\n", encoding="utf-8")
    (Path(work) / "m2.py").write_text("keyword\n", encoding="utf-8")
    out3 = fns["grep"](".", "keyword", include="*.py", max_results=0)
    assert "m1.py" in out3 and "m2.py" in out3 and "a.py" in out3, out3
    # 最大 1 条 → 分页页脚（继续 offset）；不伪造 total
    out4 = fns["grep"](".", "keyword", include="*.py", max_results=1)
    assert "本页已满" in out4 and "offset=1" in out4, out4
    # offset 生效：第二页换一条命中（页脚可继续）
    out5 = fns["grep"](".", "keyword", include="*.py",
                            max_results=1, offset=1)
    assert "本页已满" in out5 and "offset=2" in out5, out5
    assert out4.splitlines()[0] != out5.splitlines()[0], (out4, out5)


def test_grep_basic_and_skip():
    """grep：匹配 + 跳过 .git 目录与 .env 敏感文件。"""
    work = setup_workdir()
    fns = get_tools(work)
    out = fns["grep"](".", "keyword")
    assert "a.py:2:1:keyword here" in out, out   # 命中行含列号（2026-10-03）
    assert ".git" not in out, "应跳过 .git"
    assert ".env" not in out, "应跳过 .env 敏感文件（密钥不进上下文）"
    # include 过滤
    out2 = fns["grep"](".", "keyword", include="*.txt")
    assert "No matches" in out2 or "b.txt" not in out2, "include=*.txt 不应匹配 py"
    # 花括号真展开（2026-08-19 C16 修复：{ts,tsx} 此前被 split(",") 拆坏——
    # 组内逗号永不匹配——现为真展开）
    (Path(work) / "c.txt").write_text("keyword here\n", encoding="utf-8")
    out_b = fns["grep"](".", "keyword", include="*.{py,txt}")
    assert "a.py" in out_b and "c.txt" in out_b, f"花括号展开应命中 py+txt: {out_b}"
    # 逗号 + 花括号组合（顶层逗号分隔——花括号组内逗号不拆）
    out_c = fns["grep"](".", "keyword", include="*.py, *.{txt,md}")
    assert "a.py" in out_c and "c.txt" in out_c, f"组合过滤应命中: {out_c}"
    # 非法正则
    out3 = fns["grep"](".", "[")
    assert "非法正则" in out3


def test_glob_basic():
    """glob：模式匹配 + 跳过 .git/.env。"""
    work = setup_workdir()
    fns = get_tools(work)
    out = fns["glob"]("**/*.py")
    assert "a.py" in out
    assert ".git" not in out, "应跳过 .git"
    out2 = fns["glob"]("**/*.txt")
    assert "b.txt" in out2
    out3 = fns["glob"]("**/*.rs")
    assert "未找到文件" in out3
    # .env 敏感文件不出现在搜索结果
    out4 = fns["glob"]("*")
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
    out = fns["grep"]("../../outside", "x")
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
    fns = {n: reg._tools[n].fn for n in ("grep", "glob", "write")}

    # skip_files 扩展：secret.json 被跳过
    out = fns["grep"](".", "keyword")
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
    _expect_protected(lambda: fns["write"]("config/private.toml", "y=2"),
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
    fns = {n: reg._tools[n].fn for n in ("grep", "write")}
    out = fns["grep"](".", "keyword")
    assert ".env" in out, "replace 清空后 .env 应可搜索"

    # replace：readonly_paths 覆盖 → .env 可写（教学演示）
    reg2 = ToolRegistry()
    register_file_tools(reg2, work, file_config={
        "readonly_paths": [], "readonly_paths_mode": "replace",
    })
    out2 = reg2._tools["write"].fn(".env", "x=1")
    assert "readonly" not in out2, "replace 清空后 .env 应可写"

    # extend 默认仍保护 .env（回归——哨兵形态适配）
    from deeparche.core.errors import ToolError as _TE2
    reg3 = ToolRegistry()
    register_file_tools(reg3, work)
    try:
        out3 = reg3._tools["write"].fn(".env", "x=1")
        assert "readonly" in out3, f"extend 默认应保护 .env: {out3!r}"
    except _TE2 as exc:
        assert "readonly" in str(exc), f"extend 默认应保护 .env: {exc}"


def test_glob_filter_status_lines():
    """DEC-000135：glob 所有结果末尾一行过滤状态（默认/空态/no_ignore/offset）。"""
    default = ("[过滤=默认｜ignore/hidden/skip_dirs/skip_files 生效｜"
               "结果可能不完整｜关闭过滤可能显著增加结果｜可 retry no_ignore=true]")
    default_empty = ("[过滤=默认｜ignore/hidden/skip_dirs/skip_files 生效｜"
                     "目标可能被过滤｜关闭过滤可能显著增加结果｜可 retry no_ignore=true]")
    no_ignore = "[过滤=no_ignore｜ignore/hidden 已绕过｜skip_dirs/skip_files 仍生效]"

    work = tempfile.mkdtemp(prefix="glob_status_")
    try:
        (Path(work) / "only.py").write_text("x\n", encoding="utf-8")
        (Path(work) / ".hidden.py").write_text("x\n", encoding="utf-8")
        fns = get_tools(work)

        nonempty = fns["glob"]("only.py", max_results=0)
        assert nonempty == f"only.py\n{default}", nonempty
        assert nonempty.splitlines()[-1] == default, "状态行应独占末尾一行"
        assert nonempty.count("[过滤=") == 1, "只允许一个状态行"

        empty = fns["glob"]("**/*.rs")
        assert empty == f"未找到文件 {default_empty}", empty
        assert fns["glob"]("**/*.rs", no_ignore=True) == (
            f"未找到文件 {no_ignore}")

        hidden = fns["glob"](".hidden.py")
        assert hidden == f"未找到文件 {default_empty}", hidden
        forced = fns["glob"](".hidden.py", no_ignore=True)
        assert forced == f".hidden.py\n{no_ignore}", forced
        assert "可能显著增加" not in forced, "no_ignore 不再重复资源增长提醒"

        over = fns["glob"]("*.py", offset=99)
        assert over == f"未找到文件（offset=99 超出结果） {default}", over
        over_no = fns["glob"]("*.py", offset=99, no_ignore=True)
        assert over_no == (
            f"未找到文件（offset=99 超出结果） {no_ignore}"), over_no

        for line in (default, default_empty, no_ignore):
            assert "\n" not in line, "状态必须是单行"
    finally:
        shutil.rmtree(work, ignore_errors=True)


def test_filter_status_survives_preview_truncation():
    """ASSESSMENT-000072：低预算/大结果 preview 仍保留末尾过滤状态行。"""
    from deeparche.core.tools import ToolRegistry
    from deeparche.builtin.file_tools import register_file_tools
    from deeparche.builtin.limits import ToolLimits

    default_frag = ("过滤=默认｜ignore/hidden/skip_dirs/skip_files 生效｜"
                    "结果可能不完整｜关闭过滤可能显著增加结果｜可 retry no_ignore=true")
    no_ignore_frag = "过滤=no_ignore｜ignore/hidden 已绕过｜skip_dirs/skip_files 仍生效"
    work = tempfile.mkdtemp(prefix="filter_preview_")
    try:
        for i in range(120):
            (Path(work) / f"f{i:03d}.py").write_text("needle\n", encoding="utf-8")
        reg = ToolRegistry()
        register_file_tools(
            reg, work, dump_dir=os.path.join(work, ".deeparche", "tmp"),
            limits=ToolLimits(result_budget=400))
        glob_out = reg._tools["glob"].fn("*.py", max_results=0)
        assert len(glob_out) <= 400, "preview 应受预算约束（测试前提）"
        assert default_frag in glob_out, glob_out
        assert "完整内容已保存" in glob_out, glob_out

        grep_out = reg._tools["grep"].fn(".", "needle")
        assert len(grep_out) <= 400, "preview 应受预算约束（测试前提）"
        assert default_frag in grep_out, grep_out
        assert "完整内容已保存" in grep_out, grep_out

        grep_no = reg._tools["grep"].fn(".", "needle", no_ignore=True)
        assert no_ignore_frag in grep_no, grep_no
        assert "可能显著增加" not in grep_no, "no_ignore 不再重复资源增长提醒"
    finally:
        shutil.rmtree(work, ignore_errors=True)


def test_filter_status_no_ignore_keeps_skip_boundaries():
    """no_ignore 只绕过 ignore/hidden；skip_dirs/skip_files 仍生效。"""
    no_ignore = "[过滤=no_ignore｜ignore/hidden 已绕过｜skip_dirs/skip_files 仍生效]"
    work = tempfile.mkdtemp(prefix="filter_boundary_")
    try:
        (Path(work) / ".gitignore").write_text("ignored/\n", encoding="utf-8")
        (Path(work) / "ignored").mkdir()
        (Path(work) / "ignored" / "i.py").write_text("needle\n", encoding="utf-8")
        (Path(work) / "node_modules").mkdir()
        (Path(work) / "node_modules" / "n.py").write_text("needle\n", encoding="utf-8")
        (Path(work) / ".env").write_text("needle\n", encoding="utf-8")
        (Path(work) / "keep.py").write_text("needle\n", encoding="utf-8")
        fns = get_tools(work)

        globbed = fns["glob"]("**/*.py", no_ignore=True)
        assert "ignored/i.py" in globbed.replace("\\", "/"), globbed
        assert "node_modules" not in globbed, "skip_dirs 不因 no_ignore 关闭"
        assert globbed.splitlines()[-1] == no_ignore, globbed

        env = fns["glob"](".env", no_ignore=True)
        assert env.startswith("未找到文件"), "skip_files 不因 no_ignore 关闭"
        assert "skip_dirs/skip_files 仍生效" in env, env

        grep = fns["grep"](".", "needle", no_ignore=True)
        assert "ignored/i.py" in grep.replace("\\", "/"), grep
        assert "node_modules" not in grep, "skip_dirs 不因 no_ignore 关闭"
        assert ".env" not in grep, "skip_files 不因 no_ignore 关闭"
        assert grep.splitlines()[-1].endswith(
            "过滤=no_ignore｜ignore/hidden 已绕过｜skip_dirs/skip_files 仍生效"
            "｜上限=1000｜命中=2｜offset=0]"), grep
    finally:
        shutil.rmtree(work, ignore_errors=True)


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
    fn = reg._tools["glob"].fn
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
    """glob：稳定排序 + offset 分页；满页给续页；不超页无 footer。"""
    work = setup_workdir()
    fns = get_tools(work)
    for name in ("g1.py", "g2.py", "g3.py"):
        (Path(work) / name).write_text("x\n", encoding="utf-8")
    first = fns["glob"]("*.py", max_results=2)
    assert "a.py" in first and "g1.py" in first and "g2.py" not in first, first
    assert "本页已满" in first and "offset=2" in first, first
    second = fns["glob"]("*.py", max_results=2, offset=2)
    assert "g2.py" in second and "g3.py" in second and "a.py" not in second, second
    allp = fns["glob"]("*.py", max_results=0)
    assert "本页已满" not in allp, allp


def test_read_directory_paging():
    """read 目录：offset 1-based / limit 页大小 / total 与继续 offset。"""
    work = tempfile.mkdtemp(prefix="read_dir_")
    for name in ("d1.txt", "d2.txt", "d3.txt"):
        (Path(work) / name).write_text("x\n", encoding="utf-8")
    fns = get_tools(work)
    page = fns["read"](".", offset=1, limit=2)
    assert "共 3 项——已显示 1-2 项；继续读取：offset=3" in page, page
    page2 = fns["read"](".", offset=3, limit=2)
    assert "已显示 3-3 项（目录末尾）" in page2, page2
    assert "d3.txt" in page2 and "d1.txt" not in page2, page2


def test_glob_pages_are_stable_and_disjoint():
    """glob：乱序创建 → 全量排序后分页；页并集 == 全量且无重。"""
    def _paths(text: str) -> list[str]:
        """去掉过滤状态行与续页/footer（分页断言只看路径序列）。"""
        return [ln for ln in text.splitlines()
                if not ln.startswith(("[过滤=", "..."))]

    work = setup_workdir()
    fns = get_tools(work)
    for name in ("z9.py", "a2.py", "m5.py", "b1.py", "y8.py", "c3.py"):
        (Path(work) / name).write_text("", encoding="utf-8")
    full = _paths(fns["glob"]("*.py", max_results=0))
    assert len(full) == len(set(full)) == 7, full  # a.py + 6
    seen: list[str] = []
    offset = 0
    for _ in range(10):
        page = fns["glob"]("*.py", max_results=2, offset=offset)
        body = _paths(page)
        seen.extend(body)
        if "本页已满" not in page:
            break
        offset += len(body)
    assert seen == full, (seen, full)
    assert len(seen) == len(set(seen)), "页并集不得重复"
    # 全量收集 → footer 如实给 total（不伪造）
    first = fns["glob"]("*.py", max_results=2, offset=0)
    assert "共 7 项" in first, first


def test_grep_pages_are_stable_and_disjoint():
    """grep：稳定候选顺序 + 行序；offset 页无重无漏。"""
    work = tempfile.mkdtemp(prefix="grep_pages_")
    for name in ("f3.txt", "f1.txt", "f2.txt"):
        (Path(work) / name).write_text("hit\nhit\nhit\n", encoding="utf-8")
    fns = get_tools(work)
    full = fns["grep"](".", "hit", include="*.txt", max_results=0)
    full_lines = [ln for ln in full.splitlines()
                  if "hit" in ln and not ln.startswith("[")]
    assert len(full_lines) == 9, full
    seen: list[str] = []
    offset = 0
    for _ in range(20):
        page = fns["grep"](".", "hit", include="*.txt",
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
        return reg._tools["grep"].fn(".", "needle")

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


def test_glob_brace_expansion():
    """PLAN-000427 T2：glob.pattern 支持 {a,b}（嵌套/绝对/相对 path）。"""
    work = tempfile.mkdtemp(prefix="glob_brace_")
    try:
        for name in ("one.ts", "two.tsx", "three.js",
                     "n.py", "n.txt", "n.md", "n.js",
                     "t1.txt", "t2.txt", "comma,name.txt"):
            (Path(work) / name).write_text("", encoding="utf-8")
        for sub in ("src", "test", "web"):
            (Path(work) / sub).mkdir()
        (Path(work) / "src" / "app.py").write_text("", encoding="utf-8")
        (Path(work) / "test" / "test_app.py").write_text("", encoding="utf-8")
        (Path(work) / "web" / "a.tsx").write_text("", encoding="utf-8")
        (Path(work) / "web" / "b.js").write_text("", encoding="utf-8")
        fns = get_tools(work)

        def paths(text):
            return [ln for ln in text.splitlines()
                    if not ln.startswith(("[过滤=", "..."))]

        simple = paths(fns["glob"]("*.{ts,tsx}", max_results=0))
        assert simple == ["one.ts", "two.tsx"], simple

        two_dirs = paths(fns["glob"]("{src,test}/**/*.py", max_results=0))
        assert two_dirs == ["src/app.py", "test/test_app.py"], two_dirs

        nested = paths(fns["glob"]("n.{py,{txt,md}}", max_results=0))
        assert nested == ["n.md", "n.py", "n.txt"], nested

        # 既有 glob 语义（`?` / `[]`）与 brace 组合仍生效
        char_class = paths(fns["glob"]("t[12].{txt,md}", max_results=0))
        assert char_class == ["t1.txt", "t2.txt"], char_class
        question = paths(fns["glob"]("t?.txt", max_results=0))
        assert question == ["t1.txt", "t2.txt"], question

        abs_brace = paths(fns["glob"](
            os.path.join(os.path.abspath(work), "*.{ts,tsx}"), max_results=0))
        assert abs_brace == ["one.ts", "two.tsx"], abs_brace

        rel_path = paths(fns["glob"]("*.{ts,tsx}", path="web",
                                          max_results=0))
        assert rel_path == ["web/a.tsx"], rel_path

        # 不引入逗号分隔 pattern：逗号是合法文件名字符
        comma = paths(fns["glob"]("comma,name.txt", max_results=0))
        assert comma == ["comma,name.txt"], comma

        empty = fns["glob"]("*.{rs,rsx}")
        assert empty.startswith("未找到文件 ["), empty
    finally:
        shutil.rmtree(work, ignore_errors=True)


def test_glob_brace_overlap_dedup_and_paging():
    """PLAN-000427 T2：重叠 brace 去重后再排序/分页（页无重、total 不虚高）。"""
    work = tempfile.mkdtemp(prefix="glob_brace_overlap_")
    try:
        for name in ("b.py", "a.py", "c.py"):
            (Path(work) / name).write_text("", encoding="utf-8")
        (Path(work) / "src").mkdir()
        (Path(work) / "src" / "m.py").write_text("", encoding="utf-8")
        fns = get_tools(work)

        def paths(text):
            return [ln for ln in text.splitlines()
                    if not ln.startswith(("[过滤=", "..."))]

        dup_root = paths(fns["glob"]("*.{py,py}", max_results=0))
        assert dup_root == ["a.py", "b.py", "c.py"], dup_root

        dup_dir = paths(fns["glob"]("{src,src}/**/*.py", max_results=0))
        assert dup_dir == ["src/m.py"], dup_dir

        first = fns["glob"]("*.{py,py}", max_results=1)
        assert "a.py" in first and "本页已满" in first, first
        assert "共 3 项" in first, "去重后 total 不得虚高"
        second = fns["glob"]("*.{py,py}", max_results=1, offset=1)
        assert "b.py" in second and "a.py" not in second, second
        third = fns["glob"]("*.{py,py}", max_results=1, offset=2)
        assert "c.py" in third and "本页已满" not in third, third
    finally:
        shutil.rmtree(work, ignore_errors=True)


def test_canonical_names_and_legacy_fail_visible():
    """R1：schema 只暴露五个 canonical 名；旧名 get/execute 均 fail-visible。"""
    from deeparche.core.tools import ToolRegistry
    from deeparche.builtin.file_tools import register_file_tools

    work = setup_workdir()
    try:
        reg = ToolRegistry()
        register_file_tools(reg, work)
        names = set(reg.names)
        assert {"read", "write", "edit", "grep", "glob"} <= names, names
        for legacy in ("file_read", "file_write", "file_edit",
                       "file_grep", "file_glob"):
            assert reg.get(legacy) is None, legacy
            try:
                reg.execute(legacy, {"path": "a.py"})
                assert False, f"旧名 {legacy} 必须 fail-visible"
            except KeyError as exc:
                assert legacy in str(exc), exc
    finally:
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    for fn in fns:
        fn()
        print(f"PASS: {fn.__name__}")
    print(f"全部 {len(fns)} 项测试通过")
