#!/usr/bin/env python3
"""装配链**单点写入**守卫：模型派生状态只允许在 `model_state.py` 写（2026-10-20）。

## 为什么需要它

装配链审计（`DONE/装配链审计与根治-20261020.md`）的根因是一句话：
**「装配产物有多个持有者，运行期变更点靠人手逐个更新；漏一个就静默不一致」**。
当时查出 7 处缺陷，其中 5 处形态相同——各处自己调 `rebuild_llm` / 自己写
`compaction.max_tokens` / 自己写 `loop.capabilities` / 自己写 `checkpoint`。

修法（S1）把它们收进 `product/orch/model_state.py` 的三个单点函数。
但**单点只是现状，不是约束**：下一个人照样可以绕过去自己写，而
`test_model_state_matrix.py` 只覆盖"走单点函数"的路径，**抓不到绕过**。

本守卫把"单点"变成机械判据：下列写入**只允许出现在 `model_state.py`**：

| 禁止的写法 | 说明 |
|---|---|
| `rebuild_llm(...)` 调用 | adapter/定价/连接层的重建唯一入口 |
| `X.compaction.max_tokens = ...` | 压缩窗口（H2） |
| `X.capabilities = ...`（任意对象） | 媒体门控（H3）；**构造期 `capabilities=` 关键字参数不算**（初次装配合法） |
| `X.checkpoint["provider"|"model"] = ...` | 会话级模型持久化（H6） |

生成期/装配期的**初始值**不受影响：本守卫只看**赋值语句**与 `rebuild_llm` 调用，
不看构造函数参数（`AgentLoop(capabilities=...)`、`CompactionPolicy(max_tokens=...)`
均合法）。

## 例外

同一行或上一行写 `# model-state-ok: <理由>` 即放行（当前零豁免——违规即真缺口）。

用法：python scripts/check_model_state_single_source.py [--root <目录>]
退出码：0 = 无违规；1 = 有违规（逐条打印 文件:行）。
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

#: 唯一允许**运行期**写"模型派生状态"的文件（相对包根）——单点
ALLOWED = Path("product") / "orch" / "model_state.py"
#: 允许**定义持有者本身**的文件：持有者的字段在平台层声明，构造期初值在那里赋
#: （`AgentLoop.__init__` 的 `self.capabilities = capabilities`）。运行期变更仍只许走单点。
ALLOWED_DEFINITIONS = {
    ALLOWED,
    Path("core") / "loop.py",       # `AgentLoop.capabilities` 字段定义与装配期初值
}
#: 扫描范围（包内层；tests/examples 不参与）
SCAN_DIRS = ("core", "llm", "orch", "builtin", "protocols", "product")
OPT_OUT = "# model-state-ok:"
CHECKPOINT_KEYS = {"provider", "model"}


def _is_compaction_max_tokens(node: ast.AST) -> bool:
    """`X.compaction.max_tokens`"""
    return (isinstance(node, ast.Attribute) and node.attr == "max_tokens"
            and isinstance(node.value, ast.Attribute)
            and node.value.attr == "compaction")


def _is_capabilities(node: ast.AST) -> bool:
    """任意对象的 `.capabilities`"""
    return isinstance(node, ast.Attribute) and node.attr == "capabilities"


def _is_checkpoint_subscript(node: ast.AST) -> bool:
    """`X.checkpoint["provider"|"model"]`"""
    if not isinstance(node, ast.Subscript):
        return False
    if not isinstance(node.value, ast.Attribute) or node.value.attr != "checkpoint":
        return False
    sl = node.slice
    return isinstance(sl, ast.Constant) and sl.value in CHECKPOINT_KEYS


def _violations(path: Path, text: str, tree: ast.AST) -> list[str]:
    lines = text.splitlines()
    out: list[str] = []

    def _allowed_by_comment(lineno: int) -> bool:
        window = lines[max(0, lineno - 2): lineno]
        return any(OPT_OUT in ln for ln in window)

    for node in ast.walk(tree):
        reason = ""
        if isinstance(node, ast.Call):
            fn = node.func
            name = fn.attr if isinstance(fn, ast.Attribute) else (
                fn.id if isinstance(fn, ast.Name) else "")
            if name == "rebuild_llm":
                reason = "rebuild_llm(...) 调用"
                lineno = node.lineno
        elif isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            lineno = node.lineno
            for t in targets:
                if _is_compaction_max_tokens(t):
                    reason = "compaction.max_tokens 赋值"
                elif _is_capabilities(t):
                    reason = "capabilities 赋值"
                elif _is_checkpoint_subscript(t):
                    reason = 'checkpoint["provider"/"model"] 赋值'
                if reason:
                    break
        if not reason:
            continue
        if _allowed_by_comment(lineno):
            continue
        out.append(
            f"{path}:{lineno}: {reason} —— 模型派生状态只允许在 "
            f"{ALLOWED.as_posix()} 内写（走 model_state 单点函数）")
    return out


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    root = Path(__file__).resolve().parent.parent
    if "--root" in args:
        root = Path(args[args.index("--root") + 1]).resolve()
    findings: list[str] = []
    scanned = 0
    for sub in SCAN_DIRS:
        base = root / sub
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*.py")):
            if "__pycache__" in path.parts:
                continue
            rel = path.relative_to(root)
            if rel in ALLOWED_DEFINITIONS:
                continue
            scanned += 1
            text = path.read_text(encoding="utf-8", errors="replace")
            try:
                tree = ast.parse(text)
            except SyntaxError as exc:
                findings.append(f"{path}: 解析失败（{exc.__class__.__name__}）")
                continue
            findings.extend(_violations(rel, text, tree))
    if findings:
        print(f"❌ 模型派生状态被绕过单点写入 {len(findings)} 处")
        for line in findings:
            print(f"  {line}")
        return 1
    print(f"✅ 模型派生状态单点写入（扫 {scanned} 个文件——无绕过 model_state 的写入）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
