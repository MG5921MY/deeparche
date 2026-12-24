#!/usr/bin/env python3
"""文件读写**保真**回归（2026-10-03——file_tools 根本修复批次）。

每条用例对应一个**实测过的缺陷**（`.tmp/_probe_ft.py` 复现原文见批次记录）：

1. 编码：GBK 文件编辑 ASCII 行 ⇒ 中文行**字节级不变**（旧实现整段变 U+FFFD）；
2. 编码：未知编码（未声明）⇒ **可见拒绝** + 指路 `[tools.file] text_encodings`；
3. 换行：LF 文件编辑后仍 LF；CRLF 文件编辑后仍 CRLF（且 `old_string` 用 LF 也能命中）；
4. BOM：utf-8-sig 文件编辑后仍带 BOM；UTF-16LE 文件读取正常且编辑保真；
5. 二进制：含 NUL 的文件 read/write/edit 三者都**可见拒绝**；
6. 新建：`write` 新文件 = UTF-8 + LF（无 BOM）；
7. glob：工作区**祖先段**含 skip_dirs 名（build）⇒ `**/*.py` 仍返回结果；
8. read：首行超预算的单行文件 ⇒ 返回受预算约束且带截断标记；
9. 落盘：原子写不留临时文件；页脚含编码/换行/大小事实；
10. 写入安全：目标不可保真（二进制）⇒ **拒绝覆盖**（原文一字不动）；
11. read：8KB 以上的 CJK 文件可读（2026-10-18 修复——编码探测把取样窗口
    当完整单元解码，`8192 % 3 == 2` 使 3 字节字符必然被截断 ⇒ 100% 误拒）；
12. read：取样窗口的**全部**截断偏移穷举（2/3/4 字节字符）都不误判；
13. 二进制：NUL 判定扫**全量**（窗口外 NUL 也拒绝）——2026-10-18 根本修复：
    此前 NUL 判定是独立函数且只在编码探测失败时被调用，而 **NUL 是合法 UTF-8
    字符** ⇒ 含 NUL 的合法 UTF-8 前缀被当文本读入；
14. 二进制：**BOM 优先于 NUL**（UTF-16/32 天然含大量 NUL，不得误判）——
    `sniff_text` 顺序（BOM → NUL → 编码探测）的**反向守卫**；
15. read：窗口内合法、窗口外非法 ⇒ 仍可见拒绝（全量裁决，不泄漏原始异常）。

运行：python tests/test_file_fidelity.py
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


def _call(reg: ToolRegistry, name: str, args: dict) -> dict:
    """调用工具并归一化（execute 直抛哨兵 / 并行面返回 dict 两种形态）。"""
    try:
        r = reg.execute(name, args)
    except ToolError as exc:
        return {"text": str(exc), "error_code": exc.code}
    if isinstance(r, dict):
        return {"text": r.get("text") or "", "error_code": r.get("error_code")}
    return {"text": r, "error_code": None}


def test_gbk_edit_keeps_chinese_bytes():
    """GBK 文件编辑 ASCII 行 ⇒ 中文字节**逐字节不变**（根因：读 replace + 写 UTF-8）。"""
    with tempfile.TemporaryDirectory() as t:
        p = Path(t) / "gbk.txt"
        original = "ascii_line\n中文内容\n第三行\n".encode("gbk")
        p.write_bytes(original)
        reg = _reg(t, text_encodings=["gbk"])
        out = _call(reg, "edit", {"path": "gbk.txt", "old_string": "ascii_line",
                                       "new_string": "ASCII_LINE"})
        assert "Replaced" in out["text"], out
        assert "原 27B → 新 27B" in out["text"], out["text"]   # 新 size = 实际 encoded bytes
        got = p.read_bytes()
        assert got.decode("gbk") == "ASCII_LINE\n中文内容\n第三行\n", got
        assert b"\xef\xbf\xbd" not in got, "不得出现替换字符（旧实现即此损坏）"
        print("✅ 编码：GBK 编辑保真（中文字节未变）")


def test_unknown_encoding_refused_with_hint():
    """未声明的非 UTF-8 编码 ⇒ 可见拒绝（不静默降级成替换字符）。"""
    with tempfile.TemporaryDirectory() as t:
        p = Path(t) / "gbk.txt"
        p.write_bytes("中文\n".encode("gbk"))
        reg = _reg(t)                      # 未声明 text_encodings
        out = _call(reg, "read", {"path": "gbk.txt"})
        assert out["error_code"], out
        assert "text_encodings" in out["text"], out
        # 声明后即可读（显式、可见）
        reg2 = _reg(t, text_encodings=["gbk"])
        ok = _call(reg2, "read", {"path": "gbk.txt"})
        assert "中文" in ok["text"], ok
        print("✅ 编码：未声明 ⇒ 可见拒绝 + 指路；声明后可用")


def test_text_encodings_policy_fail_visible():
    """`[tools.file] text_encodings` 必须是字符串数组；非法项 fail-visible。

    历史缺陷：file_tools 只做 `str(e)` 转换 —— 字符串会被逐字符迭代，非法
    codec 在 `sniff_text` 里被 `except LookupError: continue` 静默吞掉。
    现统一走 `normalize_text_encodings`（唯一策略入口）。
    """
    from deeparche.builtin.file_io import (
        normalize_text_encodings,
        sniff_text,
    )

    assert normalize_text_encodings(None) == ()
    assert normalize_text_encodings([]) == ()
    assert normalize_text_encodings(["GBK", " shift_jis "]) == (
        "gbk", "shift_jis")
    bad_values = (
        "gbk",                    # 字符串不是数组（不得逐字符迭代）
        1,                        # 非数组
        {"gbk": True},            # 映射不是数组
        ["gbk", 1],               # 项不是字符串
        ["gbk", ""],              # 空项必须明确拒绝
        ["no-such-codec"],        # 未知 codec
    )
    for bad in bad_values:
        try:
            normalize_text_encodings(bad)
        except ValueError as exc:
            assert "[tools.file]" in str(exc), (bad, exc)
        else:
            raise AssertionError(f"应 fail-visible: {bad!r}")
    # sniff_text 不得静默吞掉 LookupError
    try:
        sniff_text(b"abc", ("no-such-codec",))
    except ValueError as exc:
        assert "[tools.file]" in str(exc), exc
    else:
        raise AssertionError("sniff_text 应 fail-visible")
    # 直接调用 builtin（不经 product 配置解析）也必须拒绝非法输入
    with tempfile.TemporaryDirectory() as t:
        for bad in ("gbk", ["no-such-codec"]):
            try:
                _reg(t, text_encodings=bad)
            except ValueError as exc:
                assert "[tools.file]" in str(exc), (bad, exc)
            else:
                raise AssertionError(f"register_file_tools 应拒绝: {bad!r}")
    print("✅ text_encodings：字符串数组 + codec 校验 + 非法项可见拒绝")


def test_gbk_declared_still_readable():
    """合法 gbk 声明仍可读（策略校验不得误伤正常配置）。"""
    with tempfile.TemporaryDirectory() as t:
        p = Path(t) / "gbk.txt"
        p.write_bytes("中文内容\n".encode("gbk"))
        reg = _reg(t, text_encodings=["gbk"])
        out = _call(reg, "read", {"path": "gbk.txt"})
        assert not out["error_code"], out
        assert "中文内容" in out["text"], out
        assert "gbk" in out["text"], out["text"][-160:]
        print("✅ text_encodings：合法 gbk 声明可读（编码事实可见）")


def test_newline_preserved_both_ways():
    """LF 保持 LF；CRLF 保持 CRLF；且 old_string 用 LF 也能命中 CRLF 文件。"""
    with tempfile.TemporaryDirectory() as t:
        lf = Path(t) / "lf.txt"
        lf.write_bytes(b"a\nb\n")
        crlf = Path(t) / "crlf.txt"
        crlf.write_bytes(b"a\r\nb\r\n")
        reg = _reg(t)

        _call(reg, "edit", {"path": "lf.txt", "old_string": "b", "new_string": "B"})
        assert lf.read_bytes() == b"a\nB\n", lf.read_bytes()

        _call(reg, "edit", {"path": "crlf.txt", "old_string": "b", "new_string": "B"})
        assert crlf.read_bytes() == b"a\r\nB\r\n", crlf.read_bytes()
        print("✅ 换行：LF/CRLF 双向保持（跨平台不再漂移）")


def test_bom_and_utf16_roundtrip():
    """UTF-8 BOM 与 UTF-16LE 文件：读得对、写回保真（含 BOM 与换行）。"""
    with tempfile.TemporaryDirectory() as t:
        sig = Path(t) / "sig.txt"
        sig.write_bytes(b"\xef\xbb\xbfhello\nworld\n")
        u16 = Path(t) / "u16.txt"
        u16.write_bytes("第一行\n第二行\n".encode("utf-16-le"))
        u16.write_bytes(b"\xff\xfe" + "第一行\n第二行\n".encode("utf-16-le"))
        reg = _reg(t)

        r = _call(reg, "read", {"path": "sig.txt"})
        assert "hello" in r["text"], r["text"][:60]
        assert "\ufeff" not in r["text"], "BOM 不得泄漏进内容（行号前缀下仍须为纯文本）"
        _call(reg, "edit", {"path": "sig.txt", "old_string": "world",
                                 "new_string": "WORLD"})
        assert sig.read_bytes() == b"\xef\xbb\xbfhello\nWORLD\n", sig.read_bytes()

        r2 = _call(reg, "read", {"path": "u16.txt"})
        assert "第一行" in r2["text"], r2
        _call(reg, "edit", {"path": "u16.txt", "old_string": "第二行",
                                 "new_string": "改过了"})
        back = u16.read_bytes()
        assert back.startswith(b"\xff\xfe"), back[:4]             # BOM 保留
        assert back.decode("utf-16") == "第一行\n改过了\n", back.decode("utf-16")
        print("✅ BOM/UTF-16：读取正确 + 写回保真（BOM 与换行都留）")


def test_binary_refused_on_all_write_paths():
    """二进制文件（含 NUL）：read / write / edit 三者都可见拒绝。"""
    with tempfile.TemporaryDirectory() as t:
        blob = Path(t) / "blob.bin"
        payload = bytes(range(256)) * 4
        blob.write_bytes(payload)
        reg = _reg(t)
        for name, args in (
            ("read", {"path": "blob.bin"}),
            ("write", {"path": "blob.bin", "content": "x\n"}),
            ("edit", {"path": "blob.bin", "old_string": "a", "new_string": "b"}),
        ):
            out = _call(reg, name, args)
            assert out["error_code"], (name, out)
            assert "二进制" in out["text"], (name, out)
        assert blob.read_bytes() == payload, "二进制原文不得被任何写路径改动"
        print("✅ 二进制：三条路径全拒绝，原文零改动")


def test_new_file_is_utf8_lf():
    """新建文件 = UTF-8 + LF（三端一致；不随平台翻译成 CRLF）。"""
    with tempfile.TemporaryDirectory() as t:
        reg = _reg(t)
        out = _call(reg, "write", {"path": "new.txt", "content": "中文\n第二行\n"})
        assert "新建" in out["text"], out
        got = (Path(t) / "new.txt").read_bytes()
        assert got == "中文\n第二行\n".encode("utf-8"), got
        print("✅ 新建：UTF-8 + LF（无平台换行翻译）")


def test_write_receipt_reports_actual_encoded_bytes():
    """覆盖 write 回执的新 size = **实际 encoded bytes**（GBK/CRLF/BOM 都计入）。

    根因守卫：`TextFile.size` 是操作前快照；回执必须用 `write_text` 返回的
    真实字节数。字符数、UTF-8 口径、去掉 BOM/CRLF 的口径都不得冒充新 size。
    """
    with tempfile.TemporaryDirectory() as t:
        reg = _reg(t, text_encodings=["gbk"])

        gbk = Path(t) / "gbk.txt"
        gbk.write_bytes("中文".encode("gbk"))           # 4B（2 汉字 × 2）
        out = _call(reg, "write", {"path": "gbk.txt", "content": "汉字测试"})
        assert "原 4B → 新 8B" in out["text"], out["text"]   # 4 字符 = 8 bytes（非 4/12）
        assert gbk.read_bytes() == "汉字测试".encode("gbk"), gbk.read_bytes()

        crlf = Path(t) / "crlf.txt"
        crlf.write_bytes(b"a\r\n")                       # 3B
        out = _call(reg, "write", {"path": "crlf.txt", "content": "one\ntwo"})
        assert "原 3B → 新 8B" in out["text"], out["text"]   # CRLF 渲染计入（3+2+3）
        assert crlf.read_bytes() == b"one\r\ntwo", crlf.read_bytes()

        bom = Path(t) / "bom.txt"
        bom.write_bytes(b"\xef\xbb\xbfa")                # 4B（BOM 3 + 'a'）
        out = _call(reg, "write", {"path": "bom.txt", "content": "hi"})
        assert "原 4B → 新 5B" in out["text"], out["text"]   # BOM 计入
        assert bom.read_bytes() == b"\xef\xbb\xbfhi", bom.read_bytes()
        print("✅ write 回执：GBK/CRLF/BOM 新 size 均按实际 encoded bytes")


def test_ignore_file_uses_text_encodings():
    """ignore 文件与搜索目标共用 `text_encodings`；坏编码 fail-visible。"""
    from deeparche.builtin.file_io import FidelityError
    from deeparche.builtin.file_tools import list_tree

    with tempfile.TemporaryDirectory() as t:
        ws = Path(t)
        (ws / ".gitignore").write_bytes("忽略/\n".encode("gbk"))
        (ws / "忽略").mkdir()
        (ws / "忽略" / "x.py").write_text("needle\n", encoding="utf-8")
        (ws / "ok.py").write_text("needle\n", encoding="utf-8")

        # 未声明 ⇒ 装配 fail-visible（不放宽过滤、不暴露被 ignore 文件）。
        try:
            _reg(t)
        except FidelityError as exc:
            assert "text_encodings" in str(exc), exc
        else:
            raise AssertionError("未声明的 GBK ignore 应 fail-visible")

        # 声明后：grep 与 list_tree 都不再暴露被 ignore 文件。
        reg = _reg(t, text_encodings=["gbk"])
        out = _call(reg, "grep", {"path": ".", "pattern": "needle"})
        assert "ok.py" in out["text"], out
        assert "忽略" not in out["text"], out
        tree = list_tree(t, ignore_files=[".gitignore"],
                         text_encodings=("gbk",))
        assert all(entry["name"] != "忽略" for entry in tree["entries"]), tree
        print("✅ ignore 文件：声明编码后生效；坏编码 fail-visible（不暴露）")


def test_glob_survives_skip_named_ancestor():
    """工作区祖先段含 skip_dirs 名（build）⇒ glob 仍返回结果（旧实现返回空）。"""
    with tempfile.TemporaryDirectory() as t:
        ws = Path(t) / "build" / "app"
        ws.mkdir(parents=True)
        (ws / "a.py").write_text("x = 1\n", encoding="utf-8")
        (ws / "sub").mkdir()
        (ws / "sub" / "b.py").write_text("y = 2\n", encoding="utf-8")
        reg = _reg(str(ws))
        out = _call(reg, "glob", {"pattern": "**/*.py"})
        assert "未找到文件" not in out["text"], out
        assert "a.py" in out["text"] and "b.py" in out["text"], out
        # 真在 skip_dirs 目录内的文件仍应被跳过（未削弱过滤）
        (ws / "build_内").mkdir(exist_ok=True)
        d = ws / "dist"
        d.mkdir()
        (d / "c.py").write_text("z = 3\n", encoding="utf-8")
        out2 = _call(reg, "glob", {"pattern": "**/*.py"})
        assert "c.py" not in out2["text"], out2
        print("✅ glob：祖先段名不再误伤；真 skip 目录仍过滤")


def test_read_clips_oversized_first_line():
    """首行超预算 ⇒ 截断且可见（旧实现整行返回 10 万字符）。"""
    with tempfile.TemporaryDirectory() as t:
        big = Path(t) / "oneline.txt"
        big.write_text("A" * 100000 + "\n" + "B" * 10 + "\n", encoding="utf-8")
        reg = _reg(t)
        out = _call(reg, "read", {"path": "oneline.txt"})
        text = out["text"]
        assert len(text) < 60000, len(text)
        assert "截断" in text, text[-120:]
        print(f"✅ read：首行超预算被截断（{len(text)} 字符，含可见标记）")


def test_read_large_cjk_beyond_sniff_window():
    """8KB 以上的 CJK 文件必须可读（2026-10-18 修复：取样截断曾致 100% 误拒）。

    根因：编码探测只看开头 `_SNIFF_BYTES`(8192) 字节，却把它当**完整单元**
    strict 解码——`8192 % 3 == 2` ⇒ 3 字节 CJK 字符**必然**被切在中间 ⇒
    `UnicodeDecodeError` ⇒ 误报"不是 UTF-8 文本"。

    为什么旧用例测不出：2/4 字节字符因整除而幸免、BOM 文件走 BOM 分支而幸免、
    纯 ASCII 大文件（`test_read_clips_oversized_first_line`）无多字节字符——
    缺陷恰好只在"大 CJK 文件"这一个交集上（见 `.tmp/_probe_utf8_detect.py`）。

    ⚠️ 构造纪律（2026-10-18 教训）：**必须显式让截断点落在字符内部**。
    初版用 `"中文内容测试\n" * 1000` 这种"自然内容"，8192 恰好落在字符边界
    （19 字节/行 ⇒ `8192 = 19*431 + 3`，而第 4 个字符正好 3 字节）⇒ 回退到
    旧实现**依然通过**，守卫形同虚设。改用纯 3 字节字符序列：`8192 % 3 == 2`
    ⇒ **必然**截断在字符内。守卫的有效性用 `.tmp/_probe_guard_validity.py`
    （回退旧实现后必须失败）验证过。
    """
    with tempfile.TemporaryDirectory() as t:
        reg = _reg(t)
        base = "中" * 3000                                    # 9000B，必然截断
        cases = {
            "cjk.txt": base,
            "cjk_crlf.txt": "中\r\n" * 3000,
            "cjk_bom.txt": "\ufeff" + base,                   # BOM 分支幸免（对照）
            "cjk_pad.txt": "a" * 8191 + base,                 # 截断点紧跟 ASCII
        }
        for name, body in cases.items():
            (Path(t) / name).write_bytes(body.encode("utf-8"))
            out = _call(reg, "read", {"path": name, "limit": 1})
            assert not out["error_code"], (name, out["text"][:200])
            assert "中" in out["text"], (name, out)
        print("✅ 编码：8KB+ CJK 文件可读（取样截断不再误判）")


def test_sniff_window_truncation_offsets_exhaustive():
    """穷举取样窗口的全部截断偏移（2/3/4 字节字符 × 每个残缺位置）——都不得误判。

    这条是上面那条的**边界穷举**：误判只发生在"窗口边界落在多字节字符内部"
    时，而"内部"有 `len(raw) - 1` 种位置。穷举比单个用例更能防住未来把
    窗口大小改成非整除值时重新引入同一缺陷。
    """
    from deeparche.builtin.file_io import _SNIFF_BYTES, sniff_text
    w = _SNIFF_BYTES
    checked = 0
    for ch in ("\u4e2d", "\u00e9", "\U0001f600"):        # 3 / 2 / 4 字节
        raw = ch.encode("utf-8")
        for off in range(len(raw)):                      # 窗口尾留下 raw[:off+1]
            data = b"a" * (w - off - 1) + raw + (ch * 500).encode("utf-8")
            got = sniff_text(data).encoding
            assert got == "utf-8", (ch, off, data[:w][-4:].hex(" "), got)
            checked += 1
    assert checked == 9, checked                         # 3 字符 × (3+2+4-3) 偏移
    print(f"✅ 编码：取样窗口截断偏移穷举 {checked} 种全部不误判")


def test_nul_scan_is_whole_file_not_window():
    """NUL 判定必须扫**全量**——窗口外的 NUL 同样是二进制证据。

    2026-10-18 根本修复：此前 NUL 判定是**独立函数**（`sniff_binary`）且只在
    调用方的 `enc is None` 分支被调用，而 **NUL 是合法 UTF-8 字符** ⇒ 含 NUL 的
    文件只要是合法 UTF-8 前缀就被**当文本读入**（`b"a"*9000 + b"\\x00"` 即命中；
    窗口外的 NUL 连"窗口内判定"也看不到）。现 `sniff_text` 是**单一入口**，
    顺序（BOM → NUL → 编码探测）是函数内部不变量。

    三路径（read/write/edit）都必须拒绝且**原文零改动**。
    """
    with tempfile.TemporaryDirectory() as t:
        reg = _reg(t)
        cases = {
            "nul_in_window.bin": b"a" * 100 + b"\x00" + b"b" * 9000,      # 窗口内
            "nul_beyond_window.bin": b"a" * 9000 + b"\x00" + b"b" * 100,  # 窗口外
            "nul_only.bin": b"\x00" * 100,                                # 全 NUL
            "nul_after_cjk.bin": b"a" * 100 + "\u4e2d".encode("utf-8") + b"\x00",
        }
        for name, payload in cases.items():
            p = Path(t) / name
            p.write_bytes(payload)
            for tool, args in (
                ("read", {"path": name}),
                ("write", {"path": name, "content": "x\n"}),
                ("edit", {"path": name, "old_string": "a", "new_string": "b"}),
            ):
                out = _call(reg, tool, args)
                assert out["error_code"], (name, tool, out)
                assert "二进制" in out["text"], (name, tool, out["text"][:140])
            assert p.read_bytes() == payload, f"{name} 原文不得被任何写路径改动"
        print("✅ 二进制：NUL 全量判定（窗口外也拒绝，三路径原文零改动）")


def test_bom_outranks_nul_so_utf16_stays_readable():
    """BOM 优先于 NUL——UTF-16/32 文本**天然含大量 NUL**，不得被误判为二进制。

    这是 `sniff_text` 顺序（BOM → NUL → 编码探测）的**反向守卫**：若把 NUL 判定
    前置，本用例会失败。UTF-8 BOM 与 UTF-16LE 都要能读且写回保真。
    """
    with tempfile.TemporaryDirectory() as t:
        reg = _reg(t)
        cases = {
            "u16le.txt": b"\xff\xfe" + ("\u7b2c\u4e00\u884c\n" * 300).encode("utf-16-le"),
            "u16be.txt": b"\xfe\xff" + ("\u7b2c\u4e00\u884c\n" * 300).encode("utf-16-be"),
            "u32le.txt": b"\xff\xfe\x00\x00" + ("\u7b2c\u4e00\u884c\n" * 200).encode("utf-32-le"),
        }
        for name, payload in cases.items():
            p = Path(t) / name
            p.write_bytes(payload)
            assert b"\x00" in payload, f"{name} 构造必须含 NUL（否则本用例失去意义）"
            out = _call(reg, "read", {"path": name, "limit": 1})
            assert not out["error_code"], (name, out["text"][:200])
            assert "第" in out["text"], (name, out["text"][:120])
        print("✅ 二进制：BOM 优先于 NUL（UTF-16/32 含大量 NUL 仍可读）")


def test_broken_bytes_beyond_window_still_refused():
    """取样窗口内合法、窗口外非法 ⇒ 仍**可见拒绝**（全量裁决，不泄漏原始异常）。

    探测只保证"开头像 UTF-8"，整份字节的最终裁决在全量解码。旧实现在这里抛
    `UnicodeDecodeError`，被工具层兜成 "Error reading ...: 'utf-8' codec can't
    decode ..."——既不指路也不说明后果；现在统一走 FidelityError。
    """
    with tempfile.TemporaryDirectory() as t:
        p = Path(t) / "broken.txt"
        p.write_bytes(b"a" * 8191 + b"\xe4\xb8" + b"\xff\xff" + b"b" * 100)
        reg = _reg(t)
        out = _call(reg, "read", {"path": "broken.txt"})
        assert out["error_code"], out
        assert "无法解码" in out["text"], out["text"][:200]
        assert "text_encodings" in out["text"], out["text"][:200]
        print("✅ 编码：窗口外非法字节仍可见拒绝（含指路，不泄漏原始异常）")


def test_atomic_write_leaves_no_temp_and_reports_facts():
    """落盘原子性（不留 tmp）+ 页脚/结果给出编码/换行/大小事实。"""
    with tempfile.TemporaryDirectory() as t:
        p = Path(t) / "f.txt"
        p.write_bytes(b"one\ntwo\n")
        reg = _reg(t)
        out = _call(reg, "edit", {"path": "f.txt", "old_string": "two",
                                       "new_string": "TWO"})
        assert "utf-8" in out["text"] and "B" in out["text"], out
        leftovers = [n for n in os.listdir(t) if n.startswith(".f.txt.")]
        assert not leftovers, leftovers
        r = _call(reg, "read", {"path": "f.txt"})
        assert "utf-8" in r["text"] and "共 2 行" in r["text"], r["text"][-160:]
        print("✅ 落盘：无临时残留；元信息（编码/换行/大小）可见")


if __name__ == "__main__":
    tests = [
        test_gbk_edit_keeps_chinese_bytes,
        test_unknown_encoding_refused_with_hint,
        test_text_encodings_policy_fail_visible,
        test_gbk_declared_still_readable,
        test_newline_preserved_both_ways,
        test_bom_and_utf16_roundtrip,
        test_binary_refused_on_all_write_paths,
        test_new_file_is_utf8_lf,
        test_write_receipt_reports_actual_encoded_bytes,
        test_ignore_file_uses_text_encodings,
        test_glob_survives_skip_named_ancestor,
        test_read_clips_oversized_first_line,
        test_read_large_cjk_beyond_sniff_window,
        test_sniff_window_truncation_offsets_exhaustive,
        test_nul_scan_is_whole_file_not_window,
        test_bom_outranks_nul_so_utf16_stays_readable,
        test_broken_bytes_beyond_window_still_refused,
        test_atomic_write_leaves_no_temp_and_reports_facts,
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
