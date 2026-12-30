#!/usr/bin/env python3
"""
指令发现/渲染/文件监视测试套件（2026-08-14 生产就绪）。

覆盖：
- user_config_dir 平台感知（Windows %APPDATA% / POSIX ~/.config）——
  任务 4 回归：AGENTS.md 与 toml 目录单源
- discover_instruction_files：向上遍历项目 AGENTS.md + 全局合并
- render_instructions：渲染格式 + 缺失文件跳过
- FileWatcher：变更提醒注入（一次性）

运行：python tests/test_instructions.py
"""

import os
import sys
import tempfile
from pathlib import Path

code_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, code_dir)
from deeparche.tests._test_bootstrap import setup_stdout  # 导入即钉扎临时根（.tmp/scratch/）

from deeparche.product.orch.instructions import (
    WorkspaceContextState,
    candidate_instruction_files,
    discover_instruction_files,
    render_instructions,
)
from deeparche.product.orch.config import user_config_dir


def test_user_config_dir_platform_aware():
    """user_config_dir 平台感知（Windows %APPDATA% / POSIX ~/.config）。

    背景（2026-08-14 生产就绪）：此前 instructions 硬编码 ~/.config——

    Windows 下 toml 在 %APPDATA%/deeparche/ 而 AGENTS.md 在
    ~/.config/deeparche/（两个位置）——用户级指令静默不发现。修复：
    提取 user_config_dir 单源（toml 与 AGENTS.md 共用）。

    2026-08-14（WSL 实测）：按平台分支测试——Windows 仿真（os.name 补丁）
    在 POSIX 上不可行（pathlib 平台 flavour 在类定义期求值——运行时补丁
    无效），POSIX 分支用 HOME 覆盖测真实 ~/.config 路径。
    """
    import deeparche.product.orch.instructions as ins
    import deeparche.product.orch.config as cfg

    if sys.platform == "win32":
        # Windows（2026-08-15 v3：~/.deeparche 命名统一——Path.home() 读
        # USERPROFILE；旧路径 %APPDATA%\deeparche 仍作为读取源）
        tmp = tempfile.mkdtemp(prefix="test_cfgdir_")
        cfg_dir = Path(tmp) / ".deeparche"
        cfg_dir.mkdir(parents=True)
        (cfg_dir / "AGENTS.md").write_text("# 用户指令", encoding="utf-8")

        old_profile = os.environ.get("USERPROFILE")
        old_appdata = os.environ.get("APPDATA")
        os.environ["USERPROFILE"] = str(tmp)
        os.environ.pop("APPDATA", None)  # 隔离旧路径影响
        try:
            assert cfg.user_config_dir() == cfg_dir
            files = discover_instruction_files(str(Path(tmp) / "proj"))
            assert any(".deeparche" in str(f) and f.name == "AGENTS.md" for f in files), \
                f"~/.deeparche/AGENTS.md 应被发现: {files}"
        finally:
            if old_profile is None:
                os.environ.pop("USERPROFILE", None)
            else:
                os.environ["USERPROFILE"] = old_profile
            if old_appdata is None:
                os.environ.pop("APPDATA", None)
            else:
                os.environ["APPDATA"] = old_appdata

        # 真实平台路径合理性（Windows 上应为 %USERPROFILE%\.deeparche）
        d = user_config_dir()
        assert "deeparche" in str(d)
    else:
        # POSIX（~/.deeparche——v3；HOME 覆盖隔离，不碰真实家目录）
        tmp = Path(tempfile.mkdtemp(prefix="test_cfgdir_"))
        cfg_dir = tmp / ".deeparche"
        cfg_dir.mkdir(parents=True)
        (cfg_dir / "AGENTS.md").write_text("# 用户指令", encoding="utf-8")
        old_home = os.environ.get("HOME")
        os.environ["HOME"] = str(tmp)
        try:
            assert cfg.user_config_dir() == cfg_dir
            files = discover_instruction_files(str(tmp / "proj"))
            assert any(".deeparche" in str(f) and f.name == "AGENTS.md" for f in files), \
                f"~/.deeparche/AGENTS.md 应被发现: {files}"
        finally:
            if old_home is None:
                os.environ.pop("HOME", None)
            else:
                os.environ["HOME"] = old_home
        assert "deeparche" in str(cfg.user_config_dir())
    print("✅ user_config_dir v3（~/.deeparche 统一——AGENTS.md 与 toml 目录单源）")


def test_discover_anchored_and_render():
    """cwd 锚定发现（无向上遍历——2026-08-16 明确化）+ 渲染 + 显式追加。"""
    tmp = tempfile.mkdtemp(prefix="test_ins_")
    root = Path(tmp)
    (root / "AGENTS.md").write_text("# 根指令", encoding="utf-8")
    deep = root / "a" / "b"
    deep.mkdir(parents=True)
    # 子目录启动：不读上级 AGENTS.md（无向上遍历——此前会读到根）
    files = discover_instruction_files(str(deep))
    assert not any(f.resolve() == (root / "AGENTS.md").resolve() for f in files), \
        "不应向上遍历加载根 AGENTS.md"
    # cwd 锚定：启动目录本身的 AGENTS.md 被加载
    (deep / "AGENTS.md").write_text("# 深层指令", encoding="utf-8")
    files2 = discover_instruction_files(str(deep))
    assert any(f.resolve() == (deep / "AGENTS.md").resolve() for f in files2), \
        f"cwd/AGENTS.md 应被发现: {[str(f) for f in files2]}"
    # 显式追加（toml [agent] instructions_files——相对 work_dir 解析）
    extra = deep / "docs" / "约定.md"
    extra.parent.mkdir(parents=True)
    extra.write_text("# 显式约定", encoding="utf-8")
    files3 = discover_instruction_files(str(deep), extra_files=["docs/约定.md"])
    assert any(f.resolve() == extra.resolve() for f in files3), "显式声明应追加到锚定之后"
    rendered = render_instructions(files3)
    assert "Instructions from:" in rendered and "深层指令" in rendered
    # 缺失文件跳过（不崩溃）
    out = render_instructions([Path(tmp) / "不存在.md"])
    assert out == ""
    print("✅ 指令发现（cwd 锚定 + 无向上遍历 + 显式追加）+ 渲染（格式/缺失跳过）")


def test_instructions_extra_files_arbitrary_and_tilde():
    """P7.7c：任意 .md 显式文件、~ 展开、相对/绝对、缺失、去重。"""
    tmp = Path(tempfile.mkdtemp(prefix="test_ins_extra_"))
    work = tmp / "work"
    work.mkdir()
    (work / "AGENTS.md").write_text("# 锚定", encoding="utf-8")
    (work / "CLAUDE.md").write_text("# CLAUDE 约定", encoding="utf-8")
    docs = work / "docs"
    docs.mkdir()
    (docs / "约定.md").write_text("# 项目文档约定", encoding="utf-8")
    absolute = tmp / "absolute.md"
    absolute.write_text("# 绝对文件", encoding="utf-8")
    home = tmp / "home"
    (home / ".deeparche").mkdir(parents=True)
    user_file = home / ".deeparche" / "USER.md"
    user_file.write_text("# 用户自定义", encoding="utf-8")

    old_home = os.environ.get("HOME")
    old_profile = os.environ.get("USERPROFILE")
    old_appdata = os.environ.get("APPDATA")
    os.environ["HOME"] = str(home)
    os.environ["USERPROFILE"] = str(home)
    os.environ.pop("APPDATA", None)
    try:
        files = discover_instruction_files(str(work), extra_files=[
            "CLAUDE.md", "docs/约定.md", str(absolute),
            "~/.deeparche/USER.md", "AGENTS.md", "missing.md",
            "CLAUDE.md",
        ])
        paths = [p.resolve() for p in files]
        assert (work / "AGENTS.md").resolve() in paths
        assert (work / "CLAUDE.md").resolve() in paths
        assert (docs / "约定.md").resolve() in paths
        assert absolute.resolve() in paths
        assert user_file.resolve() in paths, paths
        assert not any(p.name == "missing.md" for p in files)
        assert len([p for p in paths
                    if p == (work / "CLAUDE.md").resolve()]) == 1, \
            "显式重复文件应去重"
        assert len([p for p in paths
                    if p == (work / "AGENTS.md").resolve()]) == 1, \
            "锚定与显式声明重复应去重"
        rendered = render_instructions(files)
        assert "CLAUDE 约定" in rendered and "用户自定义" in rendered
        assert "项目文档约定" in rendered and "绝对文件" in rendered

        # 未声明的 CLAUDE.md 不自动发现。
        undeclared = discover_instruction_files(str(work))
        assert not any(p.name == "CLAUDE.md" for p in undeclared), \
            "未声明的非默认指令文件不得自动加载"
        # 相对路径仍按 work_dir；绝对路径不变。
        rel = discover_instruction_files(str(work), extra_files=["CLAUDE.md"])
        assert any(p.resolve() == (work / "CLAUDE.md").resolve()
                   for p in rel), rel
        abs_only = discover_instruction_files(str(work), extra_files=[
            str(absolute)])
        assert any(p == absolute for p in abs_only), abs_only
    finally:
        for key, old in (("HOME", old_home), ("USERPROFILE", old_profile),
                         ("APPDATA", old_appdata)):
            if old is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = old
    print("✅ instructions_files：任意名/~ 展开/相对/绝对/缺失/去重")


def test_instruction_files_hardening():
    """0.43.1 P2-5：仅 .md + 大小上限 + NUL/二进制拒绝 + 可见 warn。"""
    import warnings
    from deeparche.product.orch.instructions import (
        MAX_INSTRUCTION_FILE_BYTES, discover_instruction_files,
        render_instructions)

    tmp = Path(tempfile.mkdtemp(prefix="test_ins_hard_"))
    work = tmp / "work"
    work.mkdir()
    (work / "AGENTS.md").write_text("# 锚定", encoding="utf-8")
    valid = work / "valid.md"
    valid.write_text("# 有效", encoding="utf-8")
    non_md = work / "notes.txt"
    non_md.write_text("secret", encoding="utf-8")
    big = work / "big.md"
    big.write_bytes(b"x" * (MAX_INSTRUCTION_FILE_BYTES + 1))
    binary = work / "binary.md"
    binary.write_bytes(b"abc\x00def")

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        files = discover_instruction_files(
            str(work), extra_files=["notes.txt", "valid.md"])
        assert any(p.name == "valid.md" for p in files)
        assert not any(p.name == "notes.txt" for p in files)
        rendered = render_instructions([valid, non_md, big, binary])
    assert "有效" in rendered
    assert "secret" not in rendered and "abc" not in rendered
    messages = [str(w.message) for w in caught]
    assert any("仅接受 .md" in m for m in messages), messages
    assert any("上限" in m for m in messages), messages
    assert any("NUL" in m for m in messages), messages
    print("✅ instructions_files 硬化（.md/大小/NUL/warn；.md 路径仍可用）")


def test_instruction_encoding_policy():
    """P3：GBK 指令配置后渲染；未配置 warn + 不注入替换字符。"""
    import warnings
    from deeparche.product.orch.instructions import (
        render_workspace_context,
    )

    tmp = Path(tempfile.mkdtemp(prefix="test_ins_enc_"))
    work = tmp / "work"
    work.mkdir()
    gbk = work / "AGENTS.md"
    gbk.write_bytes("# 银河编码测试\n项目约定：中文说明。\n".encode("gbk"))
    utf8 = work / "UTF8.md"
    utf8.write_text("# UTF-8 正常\n", encoding="utf-8")

    # 未配置：跳过并 warn，不把 U+FFFD 注入上下文。
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        out = render_instructions([gbk])
    assert out == "", out
    messages = [str(w.message) for w in caught]
    assert any("text_encodings" in m for m in messages), messages
    assert not any("\ufffd" in m for m in messages), messages

    # 配置 GBK：经 file_io 保真解码后渲染中文。
    rendered = render_instructions([gbk], text_encodings=("gbk",))
    assert "银河编码测试" in rendered and "中文说明" in rendered, rendered
    assert "\ufffd" not in rendered
    ctx_text = render_workspace_context([gbk], text_encodings=("gbk",))
    assert "银河编码测试" in ctx_text, ctx_text

    # WorkspaceContextState 传递编码策略（装配路径）。
    state = WorkspaceContextState(
        work_dir=str(work), files=[gbk, utf8],
        memory_docs_dir=tmp / "memory" / "documents",
        text_encodings=("gbk",))
    state_text = state.text()
    assert "银河编码测试" in state_text and "UTF-8 正常" in state_text
    state_none = WorkspaceContextState(
        work_dir=str(work), files=[gbk],
        memory_docs_dir=tmp / "memory" / "documents")
    assert "银河编码测试" not in state_none.text()

    # 缺失文件仍跳过；.md/大小/NUL 由既有硬化用例覆盖。
    assert render_instructions(
        [work / "missing.md"], text_encodings=("gbk",)) == ""
    print("✅ instructions 编码策略（GBK 配置后渲染；未配置 warn + 不注入）")


def test_instruction_replace_omits_anchors():
    """OUT-000311：instructions replace 不加载 user/cwd AGENTS 锚定。"""
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        (work / "AGENTS.md").write_text("cwd anchor", encoding="utf-8")
        (work / "only.md").write_text("only", encoding="utf-8")

        extended = candidate_instruction_files(
            str(work), extra_files=["only.md"], include_anchors=True)
        assert any(p.name == "AGENTS.md" for p in extended), extended
        assert any(p.name == "only.md" for p in extended), extended

        replaced = candidate_instruction_files(
            str(work), extra_files=["only.md"], include_anchors=False)
        assert [p.name for p in replaced] == ["only.md"], replaced
        assert discover_instruction_files(
            str(work), extra_files=["only.md"], include_anchors=False
        ) == [work / "only.md"]

        # replace + []：空集合；watcher 使用同一集合
        empty = candidate_instruction_files(
            str(work), extra_files=[], include_anchors=False)
        assert empty == []
        state = WorkspaceContextState(
            work_dir=str(work), files=empty,
            memory_docs_dir=work / "memory" / "documents")
        assert state.watch_paths() == [work / "memory" / "documents"]
    print("✅ instructions replace 不含 AGENTS 锚定；watcher 同步")


def test_file_watcher_reminder():
    """FileWatcher：文件变更 → 一次性提醒注入消息流。"""
    from deeparche.orch.watcher import FileWatcher

    tmp = tempfile.mkdtemp(prefix="test_fw_")
    f = Path(tmp) / "AGENTS.md"
    f.write_text("v1", encoding="utf-8")
    watcher = FileWatcher(paths=[f], context=None)
    # 无变化 → None
    assert watcher.before_llm_call(None, [{"role": "user", "content": "hi"}]) is None
    # 变更 → 提醒
    f.write_text("v2", encoding="utf-8")
    msgs = watcher.before_llm_call(None, [{"role": "user", "content": "hi"}])
    assert msgs is not None and "[文件提醒]" in msgs[-1]["content"]
    # 一次性（基线已更新）
    assert watcher.before_llm_call(None, [{"role": "user", "content": "hi"}]) is None
    print("✅ FileWatcher（变更提醒一次性注入）")


if __name__ == "__main__":
    tests = [
        test_user_config_dir_platform_aware,
        test_discover_anchored_and_render,
        test_instructions_extra_files_arbitrary_and_tilde,
        test_instruction_files_hardening,
        test_instruction_encoding_policy,
        test_instruction_replace_omits_anchors,
        test_file_watcher_reminder,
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
        print(f"\n指令测试: {len(tests) - failed}/{len(tests)} 通过，{failed} 失败")
        sys.exit(1)
    print(f"\n指令测试全部通过 ✅（{len(tests)} 项）")
