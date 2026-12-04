#!/usr/bin/env python3
"""
plan_writer 专用计划工具测试（2026-08-25——路径受限——智能体级）。

覆盖：
- 路径硬约束：正常写入（自动建目录 + 补 .md）/ ../ 逃逸拒绝 / 非计划目录
  拒绝 / 文件名剥路径（只取最后段）
- plan_read 回读 / plan_list 列出
- risk_level 与只读标注（plan_write=medium 审批链；read/list=low 只读）

运行：python tests/test_plan_writer.py
"""

import os
import sys
import tempfile
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._test_bootstrap import setup_stdout  # 导入即钉扎临时根（.tmp/scratch/）

from deeparche.core.tools import ToolRegistry

# plan_writer 工具目录（agents/plan/tools/plan_writer——智能体级专用）
PLAN_WRITER_DIR = (Path(__file__).parent.parent / "product" / "agents"
                   / "plan" / "tools" / "plan_writer")


def _load(work_dir: str) -> ToolRegistry:
    """加载 plan_writer 工具（**基准显式传入**——不依赖进程 cwd）。

    2026-10-19 修：此前靠 `os.chdir(临时目录)` + `work_dir=os.getcwd()`，而工具
    侧当时忽略 work_dir、内部读 `Path.cwd()`（现已修为用注入值）。两侧都改成
    显式传参后，本用例不再需要 chdir，也不受仓库根内容影响。
    """
    from deeparche.product.orch.tools_loader import load_tool_registrars
    reg = ToolRegistry()
    from deeparche.product.tools.namespace import make_user_registrar_group
    regs = load_tool_registrars(
        [str(PLAN_WRITER_DIR / "tool.toml")], str(PLAN_WRITER_DIR))
    make_user_registrar_group(regs)(
        reg, work_dir=work_dir, tools_config={})
    return reg


def test_plan_writer_path_guard():
    """路径硬约束（2026-08-25——唯一写通道——仅 .deeparche/plans/ 下）。"""
    with tempfile.TemporaryDirectory() as d:
        reg = _load(d)
        assert reg.has("plan_write") and reg.has("plan_read") and reg.has("plan_list")
        # 1. 正常写入（自动建目录 + 自动补 .md）
        out = reg.get("plan_write").fn(filename="my_plan", content="# 计划\n1. 调研")
        assert "已写入" in out and "my_plan.md" in out, out
        target = Path(d) / ".deeparche" / "plans" / "my_plan.md"
        assert target.exists(), "计划文件应落盘"
        assert target.read_text(encoding="utf-8") == "# 计划\n1. 调研"
        # 2. plan_read 回读
        out2 = reg.get("plan_read").fn(filename="my_plan.md")
        assert "# 计划" in out2, out2
        # 3. plan_list 列出
        out3 = reg.get("plan_list").fn()
        assert "my_plan.md" in out3, out3
        # 4. ../ 逃逸防护（剥路径——只取最后段——落点锁定计划目录内）
        out4 = reg.get("plan_write").fn(
            filename="../../evil.md", content="x")
        assert "已写入" in out4 and "evil.md" in out4, out4
        assert not (Path(d) / "evil.md").exists(), "逃逸文件不应落到工作区根"
        assert (Path(d) / ".deeparche" / "plans" / "evil.md").exists(), \
            "剥路径后应落在计划目录内"
        # 绝对路径同样剥段（/tmp/evil → 计划目录内——不越界）
        out4b = reg.get("plan_write").fn(
            filename=os.path.join(os.path.dirname(d), "abs_evil.md"), content="x")
        assert "已写入" in out4b and "abs_evil.md" in out4b, out4b
        # 5. 文件名剥路径（a/b/../c → c.md——不越界）
        out5 = reg.get("plan_write").fn(
            filename="a/b/../c", content="ok")
        assert "已写入" in out5 and "c.md" in out5, out5
        assert (Path(d) / ".deeparche" / "plans" / "c.md").exists()
        # 6. 空内容拒绝
        out6 = reg.get("plan_write").fn(filename="x", content="  ")
        assert "错误" in out6, out6
        # 7. 风险标注（写 = medium 审批链——读/列 = 只读）
        assert reg.get("plan_write").risk_level == "medium"
        assert reg.get("plan_read").read_only is True
        assert reg.get("plan_list").read_only is True
    print("✅ plan_writer 路径硬约束（正常写/剥路径防逃逸/回读/列表/风险标注）")


if __name__ == "__main__":
    test_plan_writer_path_guard()
    print("\nplan_writer 测试全部通过 ✅")
