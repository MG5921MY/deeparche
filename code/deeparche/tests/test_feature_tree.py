#!/usr/bin/env python3
"""
功能实现树测试（2026-08-16——生成器 + 校验器防回归）。

背景：手工文档树 48 小时即漂移（orch/hooks_loader.py 缺失未更新）——
本套件锁定：①生成器渲染包含全部事实段（模块树/命令/工具/配置键/
Mermaid）；②校验器能抓漂移（生成区被手工改动 → 退出码 1）。
运行：python tests/test_feature_tree.py
"""

import os
import sys
from functools import lru_cache
from pathlib import Path

code_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, code_dir)
sys.path.insert(0, str(Path(code_dir) / "deeparche" / "scripts"))
from deeparche.tests._test_bootstrap import setup_stdout  # 任务E单源

import gen_feature_tree  # noqa: E402
import check_feature_tree  # noqa: E402

# 生成器在一次测试进程内面对的是**不可变源码树**；render/render_html 会
# 重复调用 collect_* 一百余次。只在测试进程缓存（不改生成器行为），
# 漂移测试只修改 ARCH/HTML 目标文件，不修改源码树。
_COLLECTOR_NAMES = (
    "collect_modules", "collect_commands", "collect_builtin_tools",
    "collect_cli_args", "collect_config_keys", "collect_public_api",
    "collect_tests",
)
_UNCACHED_COLLECTORS = {
    _name: getattr(gen_feature_tree, _name) for _name in _COLLECTOR_NAMES
}
for _name in _COLLECTOR_NAMES:
    _fn = _UNCACHED_COLLECTORS[_name]
    setattr(gen_feature_tree, _name, lru_cache(maxsize=1)(_fn))

# CLI import 守卫必须调用**未缓存的真实 collector**；保留显式引用，
# 防止 render/render_html 预热缓存后使守卫退化为恒真。
_UNCACHED_COLLECT_CLI_ARGS = _UNCACHED_COLLECTORS["collect_cli_args"]


def test_render_contains_fact_sections():
    """渲染结果含全部事实段（模块树/命令/工具/配置键/Mermaid）。"""
    body = gen_feature_tree.render()
    assert "### 分层模块树" in body, "缺模块树段"
    assert "### 接入点总览" in body, "缺接入点段"
    assert "#### 业务命令" in body and "/agent" in body, "缺命令表"
    assert "#### 模型可见工具" in body, "缺工具表"
    tool_section = body.split("#### 模型可见工具", 1)[1].split("####", 1)[0]
    for name in ("read", "write", "edit", "grep", "glob"):
        assert f"| `{name}` |" in tool_section, f"工具表缺 canonical 名: {name}"
    for legacy in ("file_read", "file_write", "file_edit", "file_grep", "file_glob"):
        assert f"| `{legacy}` |" not in tool_section, f"工具表仍含旧名: {legacy}"
    assert "#### 配置键" in body and "[providers" in body, "缺配置键树"
    assert "#### 环境变量" in body and "DACH_CONFIG_FILE" in body, "缺环境变量"
    assert "### Mermaid" in body and "graph LR" in body, "缺 Mermaid 依赖图"
    assert "mindmap" in body, "缺 Mermaid 模块树 mindmap"
    assert "classDef c_core" in body, "缺层配色（阶段 2 classDef）"
    assert "hooks_loader.py" in body, "漂移模块未入树（hooks_loader）"
    assert "auth.py" in body, "漂移模块未入树（cli/auth）"
    print("✅ 渲染含全部事实段（模块树/命令/工具/配置键/Mermaid）")


def test_html_deterministic_and_complete():
    """HTML 架构文档：确定性、6 层、全部模块 data-key、表格 thead、编辑级视觉。"""
    import re
    html1 = gen_feature_tree.render_html()
    html2 = gen_feature_tree.render_html()
    assert html1 == html2, "HTML 渲染必须确定（无时间戳/随机——漂移校验前提）"
    assert "<title>DeepArche 功能实现树</title>" in html1, "缺标题"
    assert "tree-data" in html1 and "application/json" in html1, "缺数据内嵌"
    assert "六层依赖" in html1 and "五层依赖" not in html1, "依赖标题未更新"
    assert "<svg" not in html1 and "viewBox" not in html1, "依赖图不得再用固定 SVG"
    assert html1.count("data-dep-layer=") == 6, "应渲染 6 个层卡片"
    assert 'data-search="' not in html1, "模块按钮不得复制全文 data-search"
    assert 'id="no-results"' in html1 and "无匹配" in html1, "缺无结果状态"
    assert "e.key === \"Escape\"" in html1, "缺 Esc 清空"
    assert "data-search-section" in html1, "缺搜索分区"
    assert "tree-layer-order" not in html1 and "draggable=" not in html1, \
        "层拖拽排序未移除"
    assert html1.count('class="layer-toggle"') == 6, "应有 6 个层折叠按钮"
    expected_groups = {
        (m[1].split("/", 1)[0] if "/" in m[1] else "根模块")
        for m in gen_feature_tree.collect_modules()
        if m[0] == "product"
    }
    assert html1.count('class="group-toggle"') == len(expected_groups), \
        "子包组数量应与模块树派生一致"
    assert html1.count('class="layer-body hidden"') == 6, "层默认应全部折叠"
    assert html1.count('class="group-body hidden"') == len(expected_groups), \
        "子包组默认应全部折叠"
    for group in sorted(expected_groups):
        assert f'class="group-name">{group}</span>' in html1, f"缺子包组: {group}"
    assert 'id="detail-path"' in html1, "缺完整路径节点"
    assert 'id="copy-path"' in html1, "缺复制路径按钮"
    assert "#module=" in html1 and "hashchange" in html1, "缺 hash 深链入口"
    assert html1.count('aria-expanded="false"') >= 6, "默认层应折叠"

    buttons = re.findall(
        r'<button class="module" data-key="([^"]+)">([^<]+)</button>', html1)
    expected = len(gen_feature_tree.collect_modules())
    assert len(buttons) == expected, (
        f"模块按钮应为 {expected}，实际 {len(buttons)}")
    for key, name in buttons:
        assert "/" in key, f"模块 data-key 应为 layer/name: {key}"
        assert name == key.split("/", 1)[1], f"按钮名必须只是路径: {key} / {name}"

    assert html1.count("<thead>") == 5, "5 个接入点表格都应有 thead"
    assert html1.count('scope="col"') >= 10, "表头缺 scope=col"
    for label in ("命令", "说明", "工具", "参数", "变量", "定义处", "符号", "来源模块"):
        assert label in html1, f"缺表头列名: {label}"

    # 编辑级视觉基线：无渐变/强阴影/模糊/入场动画；暖纸 + 衬线标题。
    for forbidden in ("linear-gradient", "radial-gradient", "box-shadow",
                      "backdrop-filter", "animation:"):
        assert forbidden not in html1, f"视觉基线禁止: {forbidden}"
    for required in ("--paper:", "--ink:", "--accent:", "ui-serif", "prefers-reduced-motion"):
        assert required in html1, f"编辑级视觉缺: {required}"
    assert "grid-template-columns:var(--nav-w) minmax(0,1fr) 214px" in html1
    assert "@media(max-width:860px)" in html1
    print(f"✅ HTML 架构文档（确定性/6 层/{expected} data-key/thead/视觉基线）")


def test_cli_args_ast_help():
    """CLI help 走 AST（不 import main）；16 参数且期望的 help 恢复。"""
    import sys
    # 守卫必须面对真实 collector：先清缓存，再用缓存包装触发一次
    # **cache miss**（证明 collector 真执行），然后显式调用 uncached
    # 原始 collector 做 import guard 与实际断言。
    cached = gen_feature_tree.collect_cli_args
    cached.cache_clear()
    before = "deeparche.product.cli.main" in sys.modules
    miss_rows = cached()
    miss_info = cached.cache_info()
    assert miss_info.misses == 1, f"collect_cli_args 未发生 cache miss: {miss_info}"
    assert miss_info.currsize == 1, miss_info
    rows = _UNCACHED_COLLECT_CLI_ARGS()
    after = "deeparche.product.cli.main" in sys.modules
    assert after == before, "collect_cli_args 不得 import CLI 主模块"
    assert miss_rows == rows, "cache miss 结果与 uncached collector 不一致"
    # 其他 collector 的缓存仍然有效（性能优化不因本守卫回退）。
    gen_feature_tree.collect_modules()
    gen_feature_tree.collect_modules()
    assert gen_feature_tree.collect_modules.cache_info().hits >= 1
    assert len(rows) == 16, f"CLI 参数应为 16，实际 {len(rows)}"
    help_map = dict(rows)
    assert help_map["--task"] == "执行任务步骤后退出（可重复——与 --exec 按 argv 顺序全部执行）"
    assert "启动即执行命令" in help_map["--exec"]
    assert len(help_map["--exec"]) > 80, "collect_cli_args 仍截断了 --exec"
    assert '--exec "/cost"' in help_map["--exec"], help_map["--exec"]
    assert "工作目录" in help_map["--work-dir"]
    assert "config init/auth" in help_map["--target"]
    assert "config init --target local" in help_map["--allow-shadow"]
    assert help_map["--version"] == "显示版本并退出"
    assert "恢复精确会话" in help_map["--session"]
    for flag in ("--max-output-tokens", "--thinking-effort",
                 "--context-window", "--sandbox", "--approval-presenter",
                 "--verbose", "--history-max", "--compact-soft",
                 "--compact-hard", "--compact-force", "--compact-tail",
                 "--compact-tail-turns", "--replay",
                 "--supervise-timeout", "--supervise-startup-grace",
                 "--supervise-max-restarts", "--supervise-backoff",
                 "--session-id"):
        assert flag not in help_map, f"已删除 flag 仍在 CLI 表: {flag}"
    html = gen_feature_tree.render_html()
    import html as _html
    assert "执行任务步骤后退出" in html, "HTML CLI 表未恢复 --task help"
    assert '--exec "/cost"' in _html.unescape(html), "HTML CLI 表截断了 --exec"
    assert 'class="cli-table"' in html, "缺 CLI 专用表格 class"
    assert '<tr data-key="cli:0"><td><code>--version</code></td><td>显示版本并退出</td></tr>' in html, \
        "--version help 未进入 HTML"

    body = gen_feature_tree.render()
    lines = body.splitlines()
    assert not any(x.startswith("| `--sandbox`") for x in lines)
    assert not any(x.startswith("| `--approval-presenter`") for x in lines)
    assert any(x.startswith("| `--target`") for x in lines)
    cli_exec = next(x for x in lines if x.startswith("| `--exec`"))
    assert "&lt;id&gt;" in cli_exec, cli_exec
    assert gen_feature_tree._md_summary("x" * 130).endswith("…")
    in_cli = False
    for line in lines:
        if line.startswith("#### CLI 参数"):
            in_cli = True
            continue
        if in_cli:
            if not line.startswith("|"):
                break
            assert line.replace(r"\|", "").count("|") == 3, line
    print("✅ CLI help AST + Markdown 转义（16 参数 / 全 help / 3 列）")


def test_checker_detects_drift():
    """校验器抓漂移：手工改动生成区 → 退出码 1；恢复 → 0。"""
    arch = gen_feature_tree.ARCH_FILE
    original = arch.read_text(encoding="utf-8")
    try:
        # 注入漂移：生成区尾部加一行
        tampered = original.replace(
            gen_feature_tree.MARK_END,
            "\n[漂移注入——手工改动生成区]\n" + gen_feature_tree.MARK_END)
        arch.write_text(tampered, encoding="utf-8")
        assert check_feature_tree.main() == 1, "漂移应被检出（退出码 1）"
    finally:
        arch.write_text(original, encoding="utf-8")
    assert check_feature_tree.main() == 0, "恢复后应一致（退出码 0）"
    print("✅ 校验器抓漂移（手工改动生成区检出 → 恢复后一致）")


def test_checker_detects_package_html_drift():
    """OUT-000324：包内 feature_tree.html 过期必须被 checker 检出。"""
    package = check_feature_tree.PACKAGE_HTML_FILE
    original = package.read_text(encoding="utf-8")
    try:
        package.write_text(original + "\n<!-- drift -->\n", encoding="utf-8")
        assert check_feature_tree.main() == 1, "包内 HTML 漂移应被检出"
    finally:
        package.write_text(original, encoding="utf-8")
    assert check_feature_tree.main() == 0, "恢复后应一致"
    print("✅ 包内 HTML 漂移被检出并恢复")


if __name__ == "__main__":
    tests = [
        test_render_contains_fact_sections,
        test_html_deterministic_and_complete,
        test_cli_args_ast_help,
        test_checker_detects_drift,
        test_checker_detects_package_html_drift,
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
        print(f"\n功能实现树测试: {len(tests) - failed}/{len(tests)} 通过，{failed} 失败")
        sys.exit(1)
    print(f"\n功能实现树测试全部通过 ✅（{len(tests)} 项）")
