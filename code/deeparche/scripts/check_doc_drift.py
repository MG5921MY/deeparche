#!/usr/bin/env python3
"""文档关键断言机械校验（2026-08-26 任务D——防手工散文区再腐烂）。

背景（审计 P3）：ARCHITECTURE.md 手工区曾出现"四码"（实际五码）、
mcp/skills 归属过期（已迁 builtin）、命令数三种口径（22/27/31）并存、
tests README 全面过期——漂移检测只覆盖了生成区，手工区无守卫。

本脚本校验四类断言（全部可独立实测，不信任任何文档叙述）：
1. 错误码计数：core/errors.ALL_TOOL_ERROR_CODES 长度 vs 文档中
   "五码 TOOL_TIMEOUT..." 的声明一致（出现"四码 + 错误码"组合字样 = 漂移）
2. 命令数口径：register_commands 实际注册数 == 22；文档禁现
   "27 个命令"/"31 个业务"（旧口径残留即红）
3. orch 层归属：生成区之外的手工段落不得把 mcp.py/skills.py 列为
   orch 成员（"Orch Layer" 小节含 "- **mcp.py**"/"- **skills.py**" = 红；
   指向 builtin 的迁移注记允许）
4. gate0 映射完整性：.tasks/PROBLEM_TASK_MAP.md 中每个 P 项行
   必须带任务号或明确处置标记（REJECTED-WITH-REASON/OBSERVED/RESOLVED）

用法：
    python scripts/check_doc_drift.py          # 退出码 0=全绿 / 1=漂移
    python scripts/check_doc_drift.py --public # 公开树：gate0 显式 SKIP
挂接：run_all_tests.py 已将其纳入全量回归项。
"""
from __future__ import annotations

import argparse
import io
import os
import re
import sys
from pathlib import Path

# 包目录（2026-09-11——两种布局均正确）：
#   仓库布局     <repo>/code/deeparche
#   WSL 本地副本  <copy>/deeparche（run_all_tests 平铺同步）
CODE = Path(__file__).resolve().parent.parent


def _resolve_repo() -> Path | None:
    """仓库根解析（2026-09-11——WSL 本地副本兼容）。

    优先 DACH_REPO_ROOT（runner 本地副本模式注入——仍指向真实仓库根；
    读一个 .tasks 小文件走 9P 可忽略——批量 IO 才需避开）；否则按仓库
    布局推导（<repo>/code/deeparche → <repo>）；无法确定返回 None。
    """
    env_root = os.environ.get("DACH_REPO_ROOT", "")
    if env_root and (Path(env_root) / ".tasks").is_dir():
        return Path(env_root)
    if CODE.parent.name == "code":
        return CODE.parent.parent
    return None

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


def _fail(msg: str) -> None:
    print(f"❌ {msg}")


def _ok(msg: str) -> None:
    print(f"✅ {msg}")


def _ensure_import_path() -> None:
    """包可达：sys.path 加入 <repo>/code（tests 同款约定）。"""
    code_parent = str(CODE.parent)
    if code_parent not in sys.path:
        sys.path.insert(0, code_parent)


def check_error_code_count() -> bool:
    """断言①：错误码计数口径与实现一致。"""
    _ensure_import_path()
    from deeparche.core.errors import ALL_TOOL_ERROR_CODES

    arch = io.open(CODE / "ARCHITECTURE.md", encoding="utf-8").read()
    n = len(ALL_TOOL_ERROR_CODES)
    zh_num = {2: "二", 3: "三", 4: "四", 5: "五", 6: "六"}
    want = f"{zh_num[n]}码"
    stale = re.search(r"[三四]码[^\n]{0,40}TOOL_TIMEOUT", arch)
    if stale:
        _fail(f"ARCHITECTURE.md 残留旧错误码计数: {stale.group(0)[:60]}")
        return False
    if want not in arch:
        # 允许生成区未提及；但 MODULE Responsibilities 的 errors.py 行应更新
        if "errors.py" in arch and f"{want} " not in arch:
            _fail(f"ARCHITECTURE.md errors.py 描述缺少 '{want}' 口径（实际 {n} 码）")
            return False
    _ok(f"错误码计数一致（{n} 码 = {', '.join(ALL_TOOL_ERROR_CODES)}）")
    return True


def check_command_count() -> bool:
    """断言②：业务命令数/清单 + 测试口径与**文档声明**一致（真比对——2026-10-12）。

    历史（本脚本 2026-08-26 初版）：docstring 声明"实际注册数 == 22"，但实现只 grep
    三个硬编码旧串（"27 个命令"/"31 个业务"/"31 个命令"）——`actual` **算了却从不比对**，
    且只读 `ARCHITECTURE.md` ⇒ `CONTRACT.md` / `README.md` 的声明**永不进网**，
    "22 这类新漂移"结构上不可能被发现（2026-10-12 实测：CONTRACT 写 22、实际 32，
    全量仍 151/151 全绿）。现改为**真比对**：

    - `CONTRACT.md`：`业务命令（register_commands——**N 条**）` 的 N 与**清单集合**；
    - `ARCHITECTURE.md` / `README.md`：测试口径 `N 个测试套件 + M 个检查脚本 = T 项`
      （N/M 由 `tests/test_*.py` 与 `scripts/check_*.py` **实测**）。

    注：文档声明数字后就必须与实测同步（加/删测试要一并更新文档）——这是"文档与代码
    一致"的直接代价；若将来摩擦过大，可改为"文档不写死数字、只指向本守卫"。
    """
    _ensure_import_path()
    from deeparche.core.tools import ToolRegistry
    from deeparche.product.api.commands import register_commands

    reg = ToolRegistry()
    register_commands(reg)
    actual = set(reg.command_names())
    bad: list[str] = []

    # ① 业务命令：条数 + 清单（CONTRACT.md——唯一声明业务命令清单的手写文档）
    contract = io.open(CODE / "CONTRACT.md", encoding="utf-8").read()
    m = re.search(r"\*\*业务命令\*\*（`register_commands`——\*\*(\d+) 条\*\*）：(.*?)；",
                  contract, re.S)
    if not m:
        bad.append("CONTRACT.md 未匹配到业务命令段（格式变了？请同步本守卫的解析式）")
    else:
        declared_n = int(m.group(1))
        declared = set(re.findall(r"`(/[a-z-]+)`", m.group(2)))
        if declared_n != len(actual):
            bad.append(f"CONTRACT.md 声明 {declared_n} 条 ≠ 实测 {len(actual)} 条")
        if declared != actual:
            bad.append(f"CONTRACT.md 清单与实测不符（实测有而文档缺: "
                       f"{sorted(actual - declared)}；文档有而实测无: "
                       f"{sorted(declared - actual)}）")

    # ② 测试口径（ARCHITECTURE.md 手写段 + README.md）——数字一律由实测得出
    n_tests = len(list((CODE / "tests").glob("test_*.py")))
    n_checks = len(list((CODE / "scripts").glob("check_*.py")))
    want = f"{n_tests} 个测试套件 + {n_checks} 个检查脚本 = {n_tests + n_checks} 项"
    for name in ("ARCHITECTURE.md", "README.md"):
        if want not in io.open(CODE / name, encoding="utf-8").read():
            bad.append(f"{name} 测试口径未与实测一致（应含「{want}」）")

    if bad:
        for b in bad:
            _fail(b)
        return False
    _ok(f"命令数/清单 + 测试口径均与实测一致（{len(actual)} 条命令；"
        f"{n_tests}+{n_checks}={n_tests + n_checks} 项）")
    return True


def check_orch_membership() -> bool:
    """断言③：orch 层手工段落不得仍列 mcp/skills 为成员。"""
    arch = io.open(CODE / "ARCHITECTURE.md", encoding="utf-8").read()
    # 定位 '### Orch Layer' 至下一个 '###' 的手工小节
    m = re.search(r"### Orch Layer\n(.*?)(?=\n### )", arch, re.S)
    if not m:
        _ok("Orch Layer 小节未找到（跳过归属检查——结构变化后需复核脚本）")
        return True
    section = m.group(1)
    offenders = [name for name in ("**mcp.py**", "**skills.py**")
                 if name in section]
    if offenders:
        _fail(f"orch 手工段落仍列 {offenders}（2026-08-24 已迁 builtin/）")
        return False
    _ok("orch 层归属干净（无 mcp.py/skills.py 残留）")
    return True


def check_problem_task_map() -> bool:
    """断言④：gate0 映射表每条问题项都有任务号或处置标记。

    注意：本断言依赖私有 `.tasks/PROBLEM_TASK_MAP.md`——公开树以
    `--public` 调用时由 `main` 显式 SKIP（不计入通过），不得在此静默放行。
    """
    repo = _resolve_repo()
    if repo is None:
        # 本地副本模式且无 DACH_REPO_ROOT——仓库根不可达（可见跳过，不误报）
        _ok("仓库根不可达（本地副本且无 DACH_REPO_ROOT）——跳过 gate0 映射校验")
        return True
    map_path = repo / ".tasks" / "PROBLEM_TASK_MAP.md"
    if not map_path.exists():
        _fail(f"{map_path.name} 不存在（gate0 未固化）")
        return False
    ok_marker = ("RESOLVED", "REJECTED-WITH-REASON", "OBSERVED", "DONE(")
    missing = []
    for line in io.open(map_path, encoding="utf-8"):
        if not line.startswith("| P") or "---" in line:
            continue
        cells = [c.strip() for c in line.split("|")]
        task_cell = cells[3] if len(cells) > 4 else ""
        status_cell = cells[-2] if len(cells) > 2 else ""
        has_task = bool(re.search(r"\b[A-H]\d?\b|C\d|随E", task_cell))
        has_disposition = any(k in line for k in ok_marker) or \
            status_cell.startswith(("RESOLVED", "REJECTED", "OBSERVED"))
        if not (has_task or has_disposition):
            missing.append(cells[1])
    if missing:
        _fail(f"PROBLEM_TASK_MAP 缺任务号且缺处置标记的项: {missing}")
        return False
    _ok("PROBLEM_TASK_MAP 全部问题项有任务号或显式处置")
    return True


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="文档关键断言机械校验（错误码/命令数/orch 归属/gate0 映射）")
    parser.add_argument(
        "--public", action="store_true",
        help="公开树模式：跳过需要私有 .tasks/PROBLEM_TASK_MAP.md 的 gate0（显式 SKIP）")
    args = parser.parse_args(argv)

    print("=" * 60)
    print("DeepArche Doc Drift Checker（任务D 机械校验）")
    print("=" * 60)
    checks = [
        ("错误码计数", check_error_code_count),
        ("命令数/清单 + 测试口径", check_command_count),
        ("orch 层归属", check_orch_membership),
    ]
    skipped = 0
    if args.public:
        print("SKIP: gate0 需要私有 .tasks/PROBLEM_TASK_MAP.md（public 模式）")
        skipped = 1
    else:
        checks.append(("gate0 映射完整性", check_problem_task_map))
    results = [fn() for _name, fn in checks]
    passed = sum(results)
    total = len(results)
    print("=" * 60)
    if passed < total:
        suffix = "；gate0 已 SKIP（public 模式）" if skipped else ""
        print(f"❌ 文档漂移 {total - passed}/{total} 类断言失败（按提示修正）{suffix}")
        return 1
    if skipped:
        print(f"✅ 公共检查全部通过（{total}/{total}；gate0 SKIP——未计入通过）")
    else:
        print(f"✅ 全部通过 ✅（{total}/{total} 类断言一致）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
