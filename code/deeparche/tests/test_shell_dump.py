# -*- coding: utf-8 -*-
"""shell 工具输出超限落盘测试（2026-09-13 收敛：统一 output_store）。

覆盖：
- store_preview 单元语义（小输出原样/大输出落盘+预览+路径/未配置可见截断）；
- 产品注册器默认接线（真实 shell 命令大输出 → .deeparche/tmp）；
- 模型可读回完整内容（引用路径 → file_read 同款语义）。
"""
import glob
import os
import shutil
import sys
import tempfile
from pathlib import Path

# 跨平台路径（Windows/WSL 通用——基于 __file__ 相对定位）
sys.path.insert(0, str(Path(__file__).parent.parent.parent))
from deeparche.tests._test_bootstrap import setup_stdout  # 任务E单源

from deeparche.builtin.output_store import store_preview
from deeparche.core.tools import ToolRegistry


def test_shell_output_dump():
    """shell 输出超限 → 写入工作区临时文件 + 预览/路径标记（统一落盘单源）。

    截断不再丢信息——大输出模型可通过 file_read 读取完整内容
    （kilo tool-output-store 同款语义；2026-09-13 收敛到 output_store）。
    """
    work = tempfile.mkdtemp(prefix="dump_")
    try:
        # 单元：store_preview（小输出原样/大输出写文件+预览）
        # dump_dir 显式传入（平台零约定——目录由装配方注入；产品传 .deeparche/tmp）
        small = "x" * 500
        assert store_preview(small, "shell", None, 20000) == small
        big = "line-" + "y" * 30000
        dump_dir = os.path.join(work, ".deeparche", "tmp")
        r = store_preview(big, "shell", dump_dir, 20000, work)
        assert "完整内容已保存" in r and ".deeparche/tmp/shell-" in r, r[:150]
        assert len(r) <= 20000, "预览+引用应受预算约束（引用不被截断）"
        files = glob.glob(os.path.join(work, ".deeparche", "tmp", "shell-*.txt"))
        assert len(files) == 1, files
        assert open(files[0], encoding="utf-8").read() == big, "完整内容应写入"
        # 未配置 dump_dir → 可见截断（无落盘）
        r2 = store_preview(big, "shell", None, 20000)
        assert "truncated" in r2 and "完整内容已保存" not in r2, r2[:150]

        # 集成：真实 shell 命令大输出（产品注册器默认接线 → .deeparche/tmp）
        reg = ToolRegistry()
        from deeparche.product.tools.registry import register_product_tools
        register_product_tools(reg, work_dir=work)
        # 用临时 Python 脚本生成 60000 字符输出（跨平台：pwsh / sh 均可执行；
        # `{1..60000}` 是 bash 扩展，Linux /bin/sh 只输出一个 y）。
        # （2026-10-19：结果预算已放宽至 50000 ⇒ 造更大输出才触达落盘路径）
        emit = os.path.join(work, "emit_big_output.py")
        with open(emit, "w", encoding="utf-8") as fh:
            fh.write("import sys\nsys.stdout.write('y' * 60000)\n")
        cmd = f'"{sys.executable}" "{emit}"'
        if sys.platform == "win32":
            # PowerShell 以引号字符串开头会被解析为表达式——需调用运算符。
            cmd = f"& {cmd}"
        out = reg.execute("shell_execute", {"command": cmd})
        text = out if isinstance(out, str) else str(out)
        assert "完整内容已保存" in text, f"集成路径应写文件: {text[:150]}"
        # 模型可读（file_read 读回完整内容）
        marker = "完整内容已保存：`"
        start = text.index(marker) + len(marker)
        rel = text[start:text.index("`", start)]
        full = open(os.path.join(work, rel.replace("/", os.sep)),
                    encoding="utf-8").read()
        assert len(full) >= 30000, f"完整内容可读: {len(full)}"
    finally:
        shutil.rmtree(work, ignore_errors=True)
    print("✅ shell 输出超限落盘（预览+路径+完整可读——统一 output_store）")


def test_store_preview_head_tail():
    """shell 专用 head+tail 预览：构建错误在尾部时不丢关键上下文。"""
    work = tempfile.mkdtemp(prefix="dump_ht_")
    try:
        dump_dir = os.path.join(work, ".deeparche", "tmp")
        text = "HEAD-" + ("h" * 30000) + "-TAIL"
        preview = store_preview(
            text, "shell", dump_dir, 4000, work, preview_mode="head_tail",
        )
        assert "HEAD-" in preview and "-TAIL" in preview, preview[:200]
        assert len(preview) <= 4000, len(preview)
        assert "完整内容已保存" in preview, preview[:200]
        print("✅ store_preview head+tail（头尾均保留 + 预算内）")
    finally:
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    setup_stdout()
    test_shell_output_dump()
    test_store_preview_head_tail()
