#!/usr/bin/env python3
"""术语/语义守卫的自测（**红/绿**——2026-10-13 加"子代理语义"判据）。

为什么必须自测（不是"跑一次绿就行"）：本守卫含**豁免逻辑**（否定式 / 纠正记录 /
禁止清单）——豁免写歪 ⇒ 违规再也抓不到（**假绿**）；豁免写严 ⇒ 正常文档被误判
（噪音，最后被人关掉）。两侧都要钉住。

覆盖：
1. 真仓库绿（A 类禁止 + B 类必须 + reasoning 判据）；
2. **红**：裸的旧语义陈述（"子代理是简化版实例"）⇒ 检出；
3. **绿**：否定式 / 纠正记录 / 禁止清单 ⇒ **不**检出（豁免逻辑本身被锁）；
4. **红**：B 类——关键位置缺准确表述 ⇒ 检出；
5. **--public**：真仓库绿并显式 SKIP 私有 `.tasks` 原则文件；
6. **--public**：只跳过私有文件，公开必需文件缺失仍红；默认模式仍要求私有文件。

运行：python tests/test_terminology_guard.py
"""

import contextlib
import importlib.util
import io
import sys
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._test_bootstrap import scratch_path, setup_stdout  # noqa: E402

_GUARD = code_dir / "deeparche" / "scripts" / "check_terminology.py"


def _load_guard():
    spec = importlib.util.spec_from_file_location("_chk_terminology", _GUARD)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _probe(body: str) -> list[str]:
    """把探针写进**钉扎的**临时目录，跑 A 类判据（不污染仓库树）。

    `scratch_path`（显式钉扎到 `.tmp/scratch/`）——**不用 `tempfile.mkdtemp`**：
    本机 TEMP 不可用时会**兜底到 cwd**（仓库根），触发 `run_all_tests` 的污染守卫
    ⇒ 并发的其它套件被一起判红（2026-10-13 实测一次假失败；
    见 `.tasks/EXPERIENCE/探针临时根必须显式钉扎-20261012.md`）。
    """
    mod = _load_guard()
    tmp = Path(scratch_path("term_guard_")) / "probe.py"
    tmp.write_text(body, encoding="utf-8")
    return mod.check_subagent_semantics(tmp)


def _private_required_available(mod) -> bool:
    """私有树是否具备 B 类 `.tasks/` 必需文件（公开树没有）。"""
    repo_root = mod.ROOT.parent.parent
    return all(
        (repo_root / rel).is_file()
        for rel in mod.SUBAGENT_REQUIRED_FILES
        if rel.startswith(".tasks/")
    )


def test_real_tree_is_green():
    """真仓库必须无违规（直接跑守卫入口——A 类 + B 类 + reasoning 判据全过）。

    调 `main()` 而不是重写一遍扫描逻辑：**入口即被测面**（重写一份等于测另一样东西）。
    公开树（无 `.tasks/` 原则文件）走**显式 public 分支**：仍检查 A 类与公开 B 类
    必需文件；私有树继续执行完整默认断言（不弱化）。
    """
    mod = _load_guard()
    if not _private_required_available(mod):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = mod.main(["--public"])
        text = out.getvalue()
        assert rc == 0, f"公开树应绿（守卫入口返回 {rc}）：{text[-2000:]}"
        assert "SKIP: B 类私有必需文件 .tasks/EXPERIENCE/" in text, text
        print("✅ 公开树：无私有 .tasks 原则文件 ⇒ 显式 --public（其余关键位置仍检查）")
        return
    rc = mod.main()
    assert rc == 0, f"真仓库应绿（守卫入口返回 {rc}）"
    print("✅ 真仓库绿（reasoning + 子代理语义 A/B 两类）")


def test_red_bare_old_semantics():
    """裸的旧语义陈述必须被检出（这是 2026-10-13 实际踩过的表述形态）。"""
    got = _probe("# 子代理是简化版实例，只保留必要能力\nX = 1\n")
    assert got and "简化" in got[0], got
    got2 = _probe("# 子代理工具集恒排除 subagent 族——防递归\nX = 1\n")
    assert got2 and "防递归" in got2[0], got2
    got3 = _probe("# 子代理与主代理视图共享同一状态（协作价值）\nX = 1\n")
    assert got3 and "共享同一" in got3[0], got3
    print("✅ 红：裸旧语义陈述三类均检出（简化 / 防递归 / 共享同一状态）")


def test_green_exemptions():
    """豁免逻辑：否定式 / 纠正记录 / 禁止清单 ⇒ 不检出（防误判噪音）。"""
    cases = [
        "# 子代理**不是**简化版实例——能力与主代理相同\n",
        "# 子代理语义（更正）：旧表述「共享同一状态」已废弃\n",
        "# 禁止表述：简化版 / 防递归 / 环境共享 / 能力裁剪\n",
        "# 管理工具族排除 —— **不是**能力裁剪（子代理与主代理同一套能力）\n",
        "# 准确表述：子代理 = 另一个完整的主代理实例，能力与主代理相同\n",
    ]
    for body in cases:
        got = _probe(body)
        assert not got, f"应豁免却检出：{body!r} → {got}"
    print("✅ 绿：否定式 / 更正记录 / 禁止清单 / 准确表述均豁免")


def test_red_required_phrase_missing():
    """B 类：关键位置缺准确表述 ⇒ 检出（防被改歪或删除）。"""
    mod = _load_guard()
    root = Path(scratch_path("term_req_"))
    # 文件全缺 ⇒ 每个关键位置一条
    got = mod.check_subagent_required(root)
    assert len(got) == len(mod.SUBAGENT_REQUIRED_FILES), got
    # 建齐但**不含**准确表述 ⇒ 仍红
    for rel in mod.SUBAGENT_REQUIRED_FILES:
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("# 子代理相关说明（未写准确表述）\n", encoding="utf-8")
    got2 = mod.check_subagent_required(root)
    assert len(got2) == len(mod.SUBAGENT_REQUIRED_FILES), got2
    # 写齐准确表述 ⇒ 绿
    for rel in mod.SUBAGENT_REQUIRED_FILES:
        (root / rel).write_text(
            f"# 子代理 = {mod.SUBAGENT_REQUIRED_PHRASE}\n", encoding="utf-8")
    assert mod.check_subagent_required(root) == []
    print(f"✅ 红：B 类关键位置缺「{mod.SUBAGENT_REQUIRED_PHRASE}」⇒ 检出；补齐 ⇒ 绿")


def test_real_tree_public_mode_green():
    """--public：真仓库公共面绿，且显式 SKIP 私有 `.tasks` 原则文件。"""
    mod = _load_guard()
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        rc = mod.main(["--public"])
    text = out.getvalue()
    assert rc == 0, f"真仓库 public 模式应绿（守卫入口返回 {rc}）：{text[-2000:]}"
    private_rel = ".tasks/EXPERIENCE/子代理完整主代理实例原则-20260819.md"
    assert f"SKIP: B 类私有必需文件 {private_rel}" in text, text
    assert "私有 .tasks 原则文件 SKIP（public 模式）" in text, text
    print("✅ --public：真仓库绿，私有 .tasks 原则文件显式 SKIP")


def test_public_mode_does_not_skip_public_required():
    """--public：只跳过私有 .tasks 文件；公开必需文件缺失仍红，默认模式仍查私有。"""
    mod = _load_guard()
    root = Path(scratch_path("term_public_"))
    for rel in mod.SUBAGENT_REQUIRED_FILES:
        if rel.startswith(".tasks/"):
            continue
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            f"# 子代理 = {mod.SUBAGENT_REQUIRED_PHRASE}\n", encoding="utf-8")

    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        got = mod.check_subagent_required(root, public=True)
    text = out.getvalue()
    assert got == [], got
    assert "SKIP: B 类私有必需文件 .tasks/EXPERIENCE/" in text, text

    # 同一合成树：默认模式仍要求私有原则文件 ⇒ 红一条
    got_default = mod.check_subagent_required(root)
    assert len(got_default) == 1, got_default
    assert ".tasks/EXPERIENCE/子代理完整主代理实例原则-20260819.md" in got_default[0], got_default

    # public 不跳过公开必需文件：删一个公开文件 ⇒ 仍红
    (root / "code/deeparche/docs/extending.md").unlink()
    got_missing = mod.check_subagent_required(root, public=True)
    assert len(got_missing) == 1, got_missing
    assert "code/deeparche/docs/extending.md" in got_missing[0], got_missing
    print("✅ --public：仅私有文件 SKIP（公开缺失仍红；默认模式仍查私有文件）")


TESTS = [test_real_tree_is_green, test_red_bare_old_semantics,
         test_green_exemptions, test_red_required_phrase_missing,
         test_real_tree_public_mode_green,
         test_public_mode_does_not_skip_public_required]


def main() -> int:
    setup_stdout()
    failures = []
    for test in TESTS:
        try:
            test()
        except Exception as exc:  # noqa: BLE001
            failures.append(test.__name__)
            print(f"❌ {test.__name__}: {type(exc).__name__}: {exc}")
    if failures:
        print(f"\n术语守卫自测失败 {len(failures)}/{len(TESTS)} ❌：{failures}")
        return 1
    print(f"\n术语/语义守卫自测全部通过 ✅（{len(TESTS)} 项）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
