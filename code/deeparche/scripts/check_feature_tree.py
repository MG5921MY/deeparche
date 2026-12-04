#!/usr/bin/env python3
"""
功能实现树漂移检测器（2026-08-16——方案 B 校验器）。

背景：手工文档树 48 小时即漂移（orch/hooks_loader.py 缺失未更新）——
本校验器把"树与代码一致"变成回归检查：重新渲染生成区并与
ARCHITECTURE.md 对比，不一致即失败（提示运行 gen_feature_tree.py
--write 同步）。挂全量回归（run_all_tests.ps1）。

用法：python scripts/check_feature_tree.py（退出码 0 = 一致；1 = 漂移）
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

# 同目录生成器复用（渲染 = 单一事实源——校验器不重复实现采集逻辑）
sys.path.insert(0, str(Path(__file__).resolve().parent))

from gen_feature_tree import (  # noqa: E402
    ARCH_FILE,
    MARK_END,
    MARK_START,
    render,
    render_html,
)

# HTML 全景页：仓库根 + 包内副本都必须一致（OUT-000324）。
# DACH_REPO_ROOT（2026-09-11——runner 本地副本模式注入）：副本平铺布局下
# 路径推导会指向错误位置（静默跳过校验）——有环境变量时以它为准。
_repo_root_env = os.environ.get("DACH_REPO_ROOT", "")
HTML_FILE = (
    Path(_repo_root_env) / "docs" / "feature_tree.html"
    if _repo_root_env
    else ARCH_FILE.parent.parent.parent / "docs" / "feature_tree.html"
)
PACKAGE_HTML_FILE = ARCH_FILE.parent / "docs" / "feature_tree.html"


def main() -> int:
    failed = 0
    if not ARCH_FILE.exists():
        print(f"❌ 架构文档不存在: {ARCH_FILE}")
        return 1
    content = ARCH_FILE.read_text(encoding="utf-8")
    if MARK_START not in content or MARK_END not in content:
        print(f"❌ 生成区标记缺失（{MARK_START} / {MARK_END}）: {ARCH_FILE}")
        return 1
    start = content.index(MARK_START) + len(MARK_START)
    end = content.index(MARK_END)
    current = content[start:end].strip()
    expected = render().strip()
    if current != expected:
        failed = 1
        cur_lines, new_lines = current.splitlines(), expected.splitlines()
        for i in range(max(len(cur_lines), len(new_lines))):
            c = cur_lines[i] if i < len(cur_lines) else "<缺失>"
            n = new_lines[i] if i < len(new_lines) else "<缺失>"
            if c != n:
                print("❌ 功能实现树已漂移（代码与文档生成区不一致）")
                print(f"   首个差异（生成区第 {i + 1} 行）:")
                print(f"      文档: {c[:100]}")
                print(f"      代码: {n[:100]}")
                print("   修复: python scripts/gen_feature_tree.py --write")
                break
    else:
        print("✅ 功能实现树与代码一致（无漂移）")

    # HTML 全景页：根与包内副本都校验（同源确定性渲染）
    html_expected = render_html()
    for html_file in (HTML_FILE, PACKAGE_HTML_FILE):
        if not html_file.exists():
            if html_file == PACKAGE_HTML_FILE:
                failed = 1
                print(f"❌ 包内 HTML 全景页缺失: {html_file}")
                print("   修复: python scripts/gen_feature_tree.py --html "
                      "code/deeparche/docs/feature_tree.html")
            else:
                print(f"ℹ️ 未生成 HTML 全景页（{html_file}——可选输出）")
            continue
        html_current = html_file.read_text(encoding="utf-8")
        if html_current != html_expected:
            failed = 1
            print(f"❌ HTML 全景页已漂移: {html_file}")
            print("   修复: python scripts/gen_feature_tree.py --html "
                  f"{html_file}")
        else:
            print(f"✅ HTML 全景页与代码一致: {html_file}")
    return failed


if __name__ == "__main__":
    sys.exit(main())
