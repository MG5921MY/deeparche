#!/usr/bin/env python3
"""归档面零残留守卫测试（2026-10-01）——守卫本身的**红/绿双向验证**。

覆盖：
- 合成树**绿**：无归档面、无残留 → `scan` 返回空；
- 合成树**红**：出现归档面的模块路径 → 命中（逐条带 file:line）；
- **在档自动放行**：face 目录存在（未归档/恢复演练）→ 即使正文有该 face 字样也不报；
- **白名单**：具名 + 理由命中 → 计入 `whitelisted`，不计入 `problems`；
- **仓库现状 = 绿**（真实树——归档验收条件）。

替代关系：本文件承接原 `tests/test_wiring_guard.py` 的位置（后者测的是随
`webui` 展示层归档而摘除的 `scripts/check_webui_wiring.py`——已一并删除，
恢复步骤见 `code/archived/webui/RESTORE.md` §2.2/§2.3）。

运行：python tests/test_face_residue_guard.py
"""

import os
import sys
import tempfile
from pathlib import Path

code_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, code_dir)
from deeparche.tests._test_bootstrap import setup_stdout  # 导入即钉扎临时根（.tmp/scratch/）

from deeparche.scripts.check_face_residue import (  # noqa: E402
    FACES,
    WHITELIST,
    _repo_root,
    scan,
)


def _tree(files: dict[str, str]) -> Path:
    """构造合成仓库树（键 = 相对路径，值 = 文本内容）。"""
    root = Path(tempfile.mkdtemp(prefix="face_residue_"))
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return root


def test_guard_green_on_clean_tree():
    """绿：无归档面、无残留 → 空。"""
    root = _tree({"code/pkg/mod.py": "import os\n", "docs/x.md": "# 无引用\n"})
    problems, whitelisted, in_place = scan(root)
    assert problems == [], problems
    assert whitelisted == [], whitelisted
    assert in_place == [], in_place              # 全部 face 目录都不存在 ⇒ 均按"已归档"检查
    print("✅ 守卫：干净树绿")


def test_guard_red_on_module_path():
    """红：归档面的模块路径出现在树内（可 import 的活引用）。"""
    root = _tree({
        "code/pkg/mod.py": "from deeparche.product.webui import serve\n",
        "code/archived/webui/RESTORE.md": "deeparche.product.webui 是归档面\n",
    })
    problems, _, _ = scan(root)
    # 一条源码行可同时命中 R1 的两种写法（模块路径 + 路径形态）——全在 mod.py:1
    assert len(problems) == 2, problems
    assert all("code/pkg/mod.py:1" in p for p in problems), problems
    assert any("deeparche.product.webui" in p for p in problems), problems
    print("✅ 守卫：模块路径残留被检出（archived/ 内不计）")


def test_guard_red_on_face_owned_artifacts():
    """红：face 专属运行时文件 / 守卫脚本 / 专属依赖名。"""
    root = _tree({
        "code/pkg/a.py": 'P = ".deeparche/webui.json"\n',
        "code/pkg/b.py": "# 由 check_webui_wiring 把关\n",
        "pyproject.toml": '# desktop = ["pywebview==6.2.1"]\n',
    })
    problems, _, _ = scan(root)
    joined = "\n".join(problems)
    assert "webui.json" in joined, joined
    assert "check_webui_wiring" in joined, joined
    assert "pywebview" in joined, joined
    assert len(problems) == 3, problems
    print("✅ 守卫：专属运行时文件/脚本/依赖名均被检出")


def test_guard_auto_passes_when_face_in_place():
    """在档自动放行：face 目录存在 ⇒ 未归档（恢复演练/恢复后无需改守卫）。"""
    root = _tree({
        "code/deeparche/product/webui/server.py": "# webui 实现\n",
        "code/deeparche/product/desktop/shell.py": "# desktop 实现\n",
        "code/deeparche/product/dsh/bridge.py": "# dsh 实现\n",
        "code/pkg/mod.py": "from deeparche.product.webui import serve\n",
        "code/pkg/mod2.py": "from deeparche.product.desktop import run\n",
    })
    problems, _, in_place = scan(root)
    assert problems == [], problems
    assert len(in_place) == len(FACES), in_place  # 全部 face 都在档 ⇒ 均放行
    print("✅ 守卫：face 在档 ⇒ 自动放行（恢复演练免改守卫）")


def test_guard_whitelist_requires_named_entry():
    """白名单：具名命中 → 计入 whitelisted（带理由），不计入 problems。"""
    root = _tree({
        "code/deeparche/CHANGELOG.md": "- 0.x：`deeparche.product.webui` 上线\n",
    })
    problems, whitelisted, _ = scan(root)
    assert problems == [], problems
    assert len(whitelisted) >= 1, whitelisted
    for line in whitelisted:
        assert "白名单" in line and "历史发行记录" in line, line
    print("✅ 守卫：白名单具名 + 理由（非隐形豁免）")


def test_guard_whitelists_knowledge_history_only():
    """知识库历史路径放行；当前架构路径仍红；白名单逐条有理由。"""
    root = _tree({
        "docs/private/knowledge/90-ARCHIVE/ledger.csv": "desktop pywebview\n",
        "docs/private/knowledge/30-DECISIONS/3001-task-era-decisions.md":
            "历史：product/webui 已归档\n",
        "docs/private/knowledge/95-DIVERGENCES.md":
            "分叉：product/webui 不存在\n",
        "docs/private/knowledge/20-ARCHITECTURE/2004-channels.md":
            "当前架构不得引用 product/webui\n",
    })
    problems, whitelisted, _ = scan(root)
    assert len(whitelisted) == 3, whitelisted
    assert all("白名单" in line and "只描述归档面历史" in line
               for line in whitelisted), whitelisted
    assert len(problems) == 1, problems
    assert "docs/private/knowledge/20-ARCHITECTURE/2004-channels.md:1" in problems[0]
    assert all(prefix and reason.strip() for prefix, reason in WHITELIST), \
        "白名单必须逐条具名 + 非空理由"
    print("✅ 守卫：知识库历史路径放行，当前架构路径仍红")


def test_guard_repo_is_green():
    """仓库现状绿（归档验收条件——真实树）。"""
    root = _repo_root()
    if root is None:
        print("⏭️ 跳过：无法确定仓库根（非 <repo>/code/deeparche 布局）")
        return
    problems, _, _ = scan(root)
    assert problems == [], problems
    print("✅ 守卫：仓库现状绿（归档面零残留）")


if __name__ == "__main__":
    tests = [
        test_guard_green_on_clean_tree,
        test_guard_red_on_module_path,
        test_guard_red_on_face_owned_artifacts,
        test_guard_auto_passes_when_face_in_place,
        test_guard_whitelist_requires_named_entry,
        test_guard_whitelists_knowledge_history_only,
        test_guard_repo_is_green,
    ]
    failed = 0
    for fn in tests:
        try:
            fn()
        except Exception as exc:  # noqa: BLE001 —— 运行器须跑完全部用例
            failed += 1
            import traceback
            print(f"❌ {fn.__name__} 失败: {exc}")
            traceback.print_exc()
    if failed:
        print(f"\n归档面残留守卫测试: {len(tests) - failed}/{len(tests)} 通过，{failed} 失败")
        sys.exit(1)
    print(f"\n归档面残留守卫测试全部通过 ✅（{len(tests)} 项）")
