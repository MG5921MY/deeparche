#!/usr/bin/env python3
"""文件工具**能力增强**回归（2026-10-03——批 2 第 1 组：grep 域）。

覆盖（每项对应"减少 LLM 往返"的设计意图）：
1. 上下文行：before/after 输出 `文件-行号-内容`，命中行仍 `文件:行号:内容`；
2. context=N 等价于同时设 before/after；显式 before/after 优先；
3. 多行匹配：multiline=true 命中跨行结构；默认（false）不命中；
4. 字面量：literal=true 按字面量（正则元字符不再解释）；
5. exclude：文件名排除（同 include 语法）；
6. 稳定排序：多文件/多命中按（路径, 行号）有序，两次调用结果一致；
7. 不可解码文件：**可见计数跳过**（不搜替换字符）；
8. 默认行为不变：不传新参数 ⇒ 输出格式与旧实现一致（无 `--`、无上下文行）。

运行：python tests/test_file_tools_enhanced.py
"""

import os
import sys
import tempfile
from pathlib import Path

code_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, code_dir)
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: F401,E402

from deeparche.builtin.file_tools import register_file_tools  # noqa: E402
from deeparche.core.errors import ToolError  # noqa: E402
from deeparche.core.tools import ToolRegistry  # noqa: E402


def _reg(work_dir, **cfg) -> ToolRegistry:
    r = ToolRegistry()
    register_file_tools(r, str(work_dir), file_config=cfg)
    return r


def _grep(reg, **args) -> str:
    try:
        out = reg.execute("grep", args)
    except ToolError as exc:
        raise AssertionError(f"unexpected ToolError: {exc}") from exc
    return out if isinstance(out, str) else out.get("text", "")


def test_context_lines_format():
    """上下文行：命中 `:`、上下文 `-`（省掉"grep 后再 read"的一轮往返）。"""
    with tempfile.TemporaryDirectory() as t:
        (Path(t) / "a.txt").write_text("l1\nl2\nHIT\nl4\nl5\n", encoding="utf-8")
        reg = _reg(t)
        out = _grep(reg, path=".", pattern="HIT", before=1, after=1)
        lines = out.splitlines()
        assert "a.txt:3:1:HIT" in lines, out
        assert "a.txt-2-l2" in lines, out
        assert "a.txt-4-l4" in lines, out
        assert len([x for x in lines if not x.startswith(("...", "[搜索"))]) == 3, out
        print("✅ 上下文行：命中与上下文分别用 `:` / `-`")


def test_context_param_and_precedence():
    """context=N 同时设前后；显式 before/after 优先。"""
    with tempfile.TemporaryDirectory() as t:
        (Path(t) / "a.txt").write_text("l1\nl2\nHIT\nl4\nl5\n", encoding="utf-8")
        reg = _reg(t)
        out = _grep(reg, path=".", pattern="HIT", context=2)
        assert "a.txt-1-l1" in out and "a.txt-5-l5" in out, out
        out2 = _grep(reg, path=".", pattern="HIT", context=2, before=0, after=1)
        assert "a.txt-1-l1" not in out2, out2      # before 显式 0 ⇒ 不带前置上下文
        assert "a.txt:3:1:HIT" in out2, out2
        print("✅ context 语义 + 显式 before/after 优先")


def test_multiline_matching():
    """跨行匹配：multiline=true 命中；默认逐行不命中（实测旧实现永不命中）。"""
    with tempfile.TemporaryDirectory() as t:
        (Path(t) / "page.html").write_text("<div>\n</div>\n", encoding="utf-8")
        reg = _reg(t)
        off = _grep(reg, path=".", pattern="<div>\n</div>")
        assert "No matches found" in off, off
        on = _grep(reg, path=".", pattern="<div>\n</div>", multiline=True)
        assert "page.html:1:" in on, on
        print("✅ 多行匹配：默认关（现状不变）、显式开即可跨行")


def test_literal_mode():
    """字面量：正则元字符按字面处理。"""
    with tempfile.TemporaryDirectory() as t:
        (Path(t) / "code.py").write_text("f(x) = 1\n", encoding="utf-8")
        reg = _reg(t)
        as_regex = _grep(reg, path=".", pattern="f(x)")       # 正则：捕获组 ⇒ 不匹配 f(x)
        assert "No matches found" in as_regex, as_regex
        as_literal = _grep(reg, path=".", pattern="f(x)", literal=True)
        assert "code.py:1:" in as_literal, as_literal
        print("✅ 字面量：免手工转义（省一次失败重试）")


def test_exclude_and_include_multi():
    """exclude 生效；include 多值（花括号）仍可用。"""
    with tempfile.TemporaryDirectory() as t:
        (Path(t) / "a.js").write_text("needle\n", encoding="utf-8")
        (Path(t) / "a.min.js").write_text("needle\n", encoding="utf-8")
        (Path(t) / "b.ts").write_text("needle\n", encoding="utf-8")
        reg = _reg(t)
        out = _grep(reg, path=".", pattern="needle", exclude="*.min.js")
        assert "a.js:1:" in out and "b.ts:1:" in out, out
        assert "a.min.js" not in out, out
        out2 = _grep(reg, path=".", pattern="needle", include="*.{js,ts}")
        assert "a.js:1:" in out2 and "b.ts:1:" in out2, out2
        print("✅ exclude + include 多值（一次搜完多类文件）")


def test_stable_sorting():
    """结果稳定排序（路径 casefold + 行号）——两次调用逐字节一致。"""
    with tempfile.TemporaryDirectory() as t:
        (Path(t) / "zz.txt").write_text("hit\n", encoding="utf-8")
        (Path(t) / "aa.txt").write_text("hit\nhit\n", encoding="utf-8")
        reg = _reg(t)
        first = _grep(reg, path=".", pattern="hit")
        second = _grep(reg, path=".", pattern="hit")
        assert first == second, (first, second)
        body = [ln for ln in first.splitlines() if not ln.startswith("[搜索")]
        order = [ln.split(":")[0] for ln in body]
        assert order == ["aa.txt", "aa.txt", "zz.txt"], order
        print("✅ 稳定排序：可复现、可稳定引用")


def test_unreadable_files_counted_not_silent():
    """不可解码文件**可见计数跳过**（旧实现用替换字符搜索 ⇒ 静默失真）。"""
    with tempfile.TemporaryDirectory() as t:
        (Path(t) / "good.txt").write_text("needle\n", encoding="utf-8")
        (Path(t) / "gbk.txt").write_bytes("needle 中文\n".encode("gbk"))
        reg = _reg(t)                                  # 未声明 text_encodings
        out = _grep(reg, path=".", pattern="needle")
        assert "good.txt:1:" in out, out
        assert "不可解码" in out and "text_encodings" in out, out
        # 声明后即可搜到该文件（保真读）
        reg2 = _reg(t, text_encodings=["gbk"])
        out2 = _grep(reg2, path=".", pattern="needle")
        assert "gbk.txt:1:1:needle 中文" in out2, out2
        print("✅ 不可解码：计数 + 指路；声明编码后可搜（保真）")


def test_default_behavior_unchanged():
    """默认参数 = 旧行为（无 `--`、无上下文行、格式 `path:line:content`）。"""
    with tempfile.TemporaryDirectory() as t:
        (Path(t) / "a.txt").write_text("x\nhit\ny\n", encoding="utf-8")
        reg = _reg(t)
        out = _grep(reg, path=".", pattern="hit")
        body = [ln for ln in out.splitlines() if not ln.startswith("[搜索")]
        assert body == ["a.txt:2:1:hit"], out      # 结果主体不变（元信息行为新增）
        assert "--" not in out, out
        print("✅ 默认行为不变（向后兼容）")


def test_read_line_numbers_default_on():
    """read 行号默认开、可显式关（行号仅供定位，勿写进 old_string）。"""
    with tempfile.TemporaryDirectory() as t:
        (Path(t) / "a.txt").write_text("alpha\nbeta\n", encoding="utf-8")
        reg = _reg(t)
        on = reg.execute("read", {"path": "a.txt"})
        assert "     1\talpha" in on, on
        assert "     2\tbeta" in on, on
        off = reg.execute("read", {"path": "a.txt", "line_numbers": False})
        assert off.startswith("alpha"), off
        print("✅ read：行号默认开 + 可显式关")


def test_edit_near_miss_hint_and_receipt():
    """edit 未命中 ⇒ 最近似行提示（**仅提示**）；命中 ⇒ 变更摘要回执。"""
    with tempfile.TemporaryDirectory() as t:
        p = Path(t) / "a.py"
        original = "def foo():\n    return 1\n"
        p.write_text(original, encoding="utf-8")
        reg = _reg(t)
        miss = reg.execute("edit", {"path": "a.py", "old_string": "def fooo()",
                                         "new_string": "def bar():"})
        assert "最接近" in miss, miss
        assert p.read_text(encoding="utf-8") == original, "近错提示**不得**自动应用改动"
        ok = reg.execute("edit", {"path": "a.py", "old_string": "return 1",
                                       "new_string": "return 2"})
        # 路径与中文括号之间有一个空格（双击路径不连带括号）
        assert ok.startswith("Replaced in a.py （第 2 行起 "), ok
        assert "     2\t" in ok, ok
        print("✅ edit：近错提示仅提示 + 成功回执摘要")


def test_write_edit_receipt_reports_old_and_new_size():
    """覆盖 write/edit 回执 = 原 size → 实际写入 encoded bytes（4B → 11B）。

    根因守卫：`TextFile` 是操作前快照，成功回执不得再用 `tf.label`（旧 size）。
    新建提示、read 页脚、近错提示保持原口径（不出现"原 → 新"）。
    """
    with tempfile.TemporaryDirectory() as t:
        a = Path(t) / "a.txt"
        a.write_bytes(b"abcd")                       # 4B
        reg = _reg(t)
        w = reg.execute("write", {"path": "a.txt", "content": "hello world"})
        assert "原 4B → 新 11B" in w, w
        assert a.read_bytes() == b"hello world", a.read_bytes()

        b = Path(t) / "b.txt"
        b.write_bytes(b"abcd")                       # 4B
        miss = reg.execute("edit", {"path": "b.txt", "old_string": "zzz",
                                    "new_string": "hello world"})
        assert "4B" in miss and "原 " not in miss, miss   # 近错提示仍是旧 size
        assert b.read_bytes() == b"abcd", b.read_bytes()

        e = reg.execute("edit", {"path": "b.txt", "old_string": "abcd",
                                 "new_string": "hello world"})
        assert "原 4B → 新 11B" in e, e
        assert b.read_bytes() == b"hello world", b.read_bytes()

        n = reg.execute("write", {"path": "new.txt", "content": "abcd"})
        assert "（新建：utf-8 · LF）" in n and "原 " not in n, n

        r = reg.execute("read", {"path": "b.txt"})
        assert "11B" in r, r[-160:]                 # read 页脚 = 当前 size
        print("✅ write/edit 回执：原 4B → 新 11B；新建/read/近错提示不变")


def test_edit_multi_match_reports_lines():
    """多匹配 ⇒ 回出现行号（模型据此扩大 old_string）。"""
    with tempfile.TemporaryDirectory() as t:
        (Path(t) / "a.txt").write_text("dup\ndup\n", encoding="utf-8")
        reg = _reg(t)
        out = reg.execute("edit", {"path": "a.txt", "old_string": "dup",
                                        "new_string": "DUP"})
        assert "found 2 times" in out and "1" in out and "2" in out, out
        print("✅ edit：多匹配回现行号")


def test_grep_case_default_exact_and_smart():
    """大小写：**默认对齐 rg（敏感）**；显式 case=smart 才智能（元信息回显状态）。"""
    with tempfile.TemporaryDirectory() as t:
        (Path(t) / "a.txt").write_text("Needle\n", encoding="utf-8")
        reg = _reg(t)
        default = reg.execute("grep", {"path": ".", "pattern": "needle"})
        assert "No matches found" in default, default          # 默认敏感（对齐 rg）
        assert "大小写=精确" in default, default
        smart = reg.execute("grep", {"path": ".", "pattern": "needle",
                                          "case": "smart"})
        assert "a.txt:1:" in smart, smart                      # 全小写 pattern ⇒ 忽略大小写
        assert "大小写=智能(忽略大小写)" in smart, smart
        sensitive = reg.execute("grep", {"path": ".", "pattern": "Needle",
                                             "case": "smart"})
        assert "大小写=智能(按敏感)" in sensitive, sensitive    # 含大写 ⇒ 按敏感
        print("✅ grep：默认敏感（对齐 rg）+ smart 显式开启 + 元信息回显")


def test_grep_status_line_reports_filter_and_cap():
    """元信息行回显过滤与上限（含 no_ignore 绕过状态）——"没搜到"≠"不存在"。"""
    default_frag = ("过滤=默认｜ignore/hidden/skip_dirs/skip_files 生效｜"
                    "结果可能不完整｜关闭过滤可能显著增加结果｜可 retry no_ignore=true")
    no_ignore_frag = "过滤=no_ignore｜ignore/hidden 已绕过｜skip_dirs/skip_files 仍生效"
    with tempfile.TemporaryDirectory() as t:
        (Path(t) / "a.txt").write_text("x\n", encoding="utf-8")
        reg = _reg(t)
        st = reg.execute("grep", {"path": ".", "pattern": "x"})
        assert default_frag in st, st
        assert "上限=1000" in st and "命中=1" in st, st
        assert "过滤=默认(ignore+SKIP_DIRS)" not in st, st
        bypass = reg.execute("grep", {"path": ".", "pattern": "x",
                                           "no_ignore": True})
        assert no_ignore_frag in bypass, bypass
        assert "可能显著增加" not in bypass, bypass
        empty = reg.execute("grep", {"path": ".", "pattern": "absent"})
        assert "No matches found" in empty and default_frag in empty, empty
        print("✅ grep：元信息行（过滤/上限/命中；空结果同口径）")


def test_grep_column_and_summary_modes():
    """列号（1-based）+ `files_only` / `count_only`（省 token 的汇总形态）。"""
    with tempfile.TemporaryDirectory() as t:
        (Path(t) / "a.txt").write_text("xx hit yy\n", encoding="utf-8")
        (Path(t) / "b.txt").write_text("hit\nhit\n", encoding="utf-8")
        reg = _reg(t)
        hit = reg.execute("grep", {"path": ".", "pattern": "hit"})
        assert "a.txt:1:4:xx hit yy" in hit, hit            # 列号 = 起始位置 + 1
        files = reg.execute("grep", {"path": ".", "pattern": "hit",
                                          "files_only": True})
        default_frag = ("过滤=默认｜ignore/hidden/skip_dirs/skip_files 生效｜"
                        "结果可能不完整｜关闭过滤可能显著增加结果｜可 retry no_ignore=true")
        assert "只列文件" in files and "a.txt" in files and "b.txt" in files, files
        assert "大小写=精确" in files and default_frag in files, files
        assert "命中=" in files and "上限=" in files and "offset=0" in files, files
        counts = reg.execute("grep", {"path": ".", "pattern": "hit",
                                           "count_only": True})
        assert "b.txt:2" in counts and "只报计数" in counts, counts
        assert "大小写=精确" in counts and default_frag in counts, counts
        bypass = reg.execute("grep", {"path": ".", "pattern": "HIT",
                                           "files_only": True, "no_ignore": True,
                                           "case": "smart"})
        assert ("过滤=no_ignore｜ignore/hidden 已绕过｜"
                "skip_dirs/skip_files 仍生效") in bypass, bypass
        assert "大小写=智能(按敏感)" in bypass, bypass
        print("✅ grep：列号 + files_only/count_only（含大小写/过滤/命中/offset 状态）")


def test_descriptions_match_filter_semantics():
    """描述契约：no_ignore 说明 hidden/skip_dirs；read 目录指向 glob。"""
    with tempfile.TemporaryDirectory() as t:
        reg = _reg(t)
        read_desc = reg.get("read").description
        assert "不应用 .gitignore/skip_dirs/hidden" in read_desc, read_desc
        assert "glob" in read_desc, read_desc
        for name in ("grep", "glob"):
            desc = reg.get(name).parameters["properties"]["no_ignore"]["description"]
            assert "不跳过隐藏项" in desc and "skip_dirs" in desc, (name, desc)
        print("✅ 描述：no_ignore hidden/skip_dirs + read 目录语义")


def test_glob_no_ignore():
    """glob 的 `no_ignore`（与 grep 同语义——被忽略目录里的文件可显式找回）。"""
    with tempfile.TemporaryDirectory() as t:
        ws = Path(t)
        (ws / ".gitignore").write_text("skipme/\n", encoding="utf-8")
        (ws / "skipme").mkdir()
        (ws / "skipme" / "x.py").write_text("", encoding="utf-8")
        (ws / "ok.py").write_text("", encoding="utf-8")
        reg = _reg(ws)
        default = reg.execute("glob", {"pattern": "**/*.py"})
        assert "ok.py" in default and "skipme" not in default, default
        assert "过滤=默认｜" in default, default
        forced = reg.execute("glob", {"pattern": "**/*.py", "no_ignore": True})
        assert "skipme/x.py" in forced.replace("\\", "/"), forced
        assert ("过滤=no_ignore｜ignore/hidden 已绕过｜"
                "skip_dirs/skip_files 仍生效") in forced, forced
        assert "可能显著增加" not in forced, forced
        print("✅ glob：no_ignore 显式绕过 + 过滤状态单行")


def test_hidden_skipped_by_default():
    """隐藏文件/目录**默认跳过**（对齐 rg）；`no_ignore=true` 一并放开。"""
    with tempfile.TemporaryDirectory() as t:
        ws = Path(t)
        (ws / ".hidden").mkdir()
        (ws / ".hidden" / "h.py").write_text("needle\n", encoding="utf-8")
        (ws / ".dotfile.txt").write_text("needle\n", encoding="utf-8")
        (ws / "open.py").write_text("needle\n", encoding="utf-8")
        reg = _reg(ws)
        out = reg.execute("grep", {"path": ".", "pattern": "needle"})
        assert "open.py" in out, out
        assert ".hidden" not in out and ".dotfile" not in out, out
        forced = reg.execute("grep", {"path": ".", "pattern": "needle",
                                          "no_ignore": True})
        assert ".hidden/h.py" in forced.replace("\\", "/"), forced
        assert ".dotfile.txt" in forced, forced
        print("✅ 隐藏：默认跳过（对齐 rg）+ no_ignore 放开")


def test_walk_loop_guard():
    """环防护：符号链接成环不致遍历死循环（无权限建链接则跳过）。"""
    with tempfile.TemporaryDirectory() as t:
        ws = Path(t)
        (ws / "sub").mkdir()
        (ws / "a.txt").write_text("needle\n", encoding="utf-8")
        try:
            os.symlink(ws, ws / "sub" / "loop", target_is_directory=True)
        except (OSError, NotImplementedError, AttributeError):
            print("⏭  环防护：本机无权限创建符号链接——跳过（实现已就绪）")
            return
        reg = _reg(ws)
        out = reg.execute("grep", {"path": ".", "pattern": "needle"})
        assert "a.txt" in out, out
        print("✅ 环防护：符号链接成环未致死循环")


if __name__ == "__main__":
    tests = [
        test_context_lines_format,
        test_context_param_and_precedence,
        test_multiline_matching,
        test_literal_mode,
        test_exclude_and_include_multi,
        test_stable_sorting,
        test_unreadable_files_counted_not_silent,
        test_default_behavior_unchanged,
        test_read_line_numbers_default_on,
        test_edit_near_miss_hint_and_receipt,
        test_write_edit_receipt_reports_old_and_new_size,
        test_edit_multi_match_reports_lines,
        test_grep_case_default_exact_and_smart,
        test_grep_status_line_reports_filter_and_cap,
        test_grep_column_and_summary_modes,
        test_descriptions_match_filter_semantics,
        test_glob_no_ignore,
        test_hidden_skipped_by_default,
        test_walk_loop_guard,
    ]
    failed = 0
    for fn in tests:
        try:
            fn()
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"❌ {fn.__name__}: {type(exc).__name__}: {exc}")
    print(f"\n{'全部通过' if not failed else f'{failed} 项失败'} —— {len(tests)} 项")
    sys.exit(1 if failed else 0)
