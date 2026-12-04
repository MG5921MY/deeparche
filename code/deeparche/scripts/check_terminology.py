"""术语/语义一致性检查——防止双名称与**语义漂移**导致维护性崩塌。

## 一、reasoning/thinking（原始判据）

依据：ARCHITECTURE.md「术语约束」
- 统一事件契约：事件类型一律 "reasoning"（数据层 Turn.part 同为 "reasoning"）
- "thinking" 仅允许出现在：
  1. 协议源字段（Anthropic thinking / thinking_delta / thinking 参数）
  2. 兼容输入层（loop 接受第三方 "thinking" 事件并归一）
  3. 协议配置类 ThinkingConfig
  4. 非契约的内部变量名（thinking_buf 等局部变量）

## 二、子代理语义（2026-10-13 加——用户点名）

依据：`.tasks/EXPERIENCE/子代理完整主代理实例原则-20260819.md`（用户定稿·最高优先级）。
**准确表述**：**子代理 = 另一个完整的主代理实例**——与主代理同一套装配与实现、
**能力与主代理相同**；它与主代理的**唯一区别是驱动通道**（由另一个主代理经
`subagent` 工具启动并操控 ⇒ 在父侧呈现为一次普通工具调用）。

为什么必须机械守卫：该语义**被反复理解错**，且错误表述**直接导致错误实现**——
2026-10-13 实测：旧注释"master 与子代理视图共享同一状态…协作价值"被当成设计依据
引用，于是"子代理的会话级工具状态落进父会话"被写成"有意设计/已知边界"
（详见 `.tasks/DONE/审计-未推送提交-20261013/报告.md`）。

两类断言：
- **A 禁止**：把子代理描述成"能力的简化 / 裁剪 / 共享"的旧语义词 ⇒ 红
  （否定式放行——"非能力裁剪"是在**否定**旧语义，不是违规）；
- **B 必须**：关键位置必须写出准确表述"另一个完整的主代理实例" ⇒ 缺即红
  （防被改歪或删除）。

用法：
    python code/deeparche/scripts/check_terminology.py
    python code/deeparche/scripts/check_terminology.py --public
"""

import argparse
import re
import sys
from pathlib import Path

# Windows 控制台默认 GBK，无法输出 emoji/中文（UnicodeEncodeError）。
# 统一将 stdout 切换为 UTF-8，保证跨平台可用。
if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

ROOT = Path(__file__).resolve().parent.parent

# 契约点模式：这些位置出现 "thinking" 即为违规
CONTRACT_PATTERNS = [
    (r'event\.type\s*==\s*"thinking"', "事件类型判断（应为 reasoning）"),
    (r'type="thinking"', "事件产出（应为 reasoning）"),
    (r'\btype: "thinking"', "数据类型标注（应为 reasoning）"),
    (r'\bon_thinking\b', "事件接口方法（应为 on_reasoning）"),
    (r'\brenderer\.thinking_', "渲染方法（应为 reasoning_*）"),
    (r'history\.add\("thinking"', "历史条目类型（应为 reasoning）"),
]

# 允许出现 "thinking" 的上下文（协议源字段/兼容层/协议配置类）
#
# 2026-10-12（B3 修复）：此前含**裸项** `'"thinking"'`——判定是"行内包含即整行豁免"
# （见 `check_file`），而契约模式 `type="thinking"` 恰好含这六个字符 ⇒ 该契约点
# **必然被豁免、形同虚设**。实测（`.tmp/scratch/probe_b_group_impact.py`）：去掉裸项后
# 全仓仅剩**守卫脚本自身的模式定义行**命中（产品代码零违规）⇒ 现改为**精确到协议
# 上下文**，并把守卫脚本自身排除（见 `main`）。
ALLOWED_CONTEXTS = [
    "thinking_delta",          # Anthropic 协议源字段
    "ThinkingConfig",          # 协议配置类
    "thinking=",               # 协议参数传递
    "thinking 参数",            # 中文注释描述协议参数
    "thinking blocks",         # Anthropic 协议块
    "thinking_budget",         # 协议字段
    "interleaved-thinking",    # Anthropic 能力声明
    # 兼容输入层：loop 接受第三方 "thinking" 事件
    '"reasoning", "thinking")',
    'in ("reasoning", "thinking")',
    "第三方 LLM",               # 相关注释
]


def check_file(path: Path) -> list[str]:
    """检查单个文件，返回违规列表。"""
    issues = []
    try:
        content = path.read_text(encoding="utf-8")
    except Exception:
        return issues
    for line_no, line in enumerate(content.splitlines(), 1):
        if "thinking" not in line.lower():
            continue
        # 契约模式检查
        for pattern, desc in CONTRACT_PATTERNS:
            if re.search(pattern, line):
                # 排除允许上下文
                if any(allow in line for allow in ALLOWED_CONTEXTS):
                    continue
                rel = path.relative_to(ROOT)
                issues.append(f"  ❌ {rel}:{line_no} [{desc}]: {line.strip()[:90]}")
    return issues


# ============================================================
# 子代理语义（2026-10-13）——见模块 docstring §二
# ============================================================

#: A 类：旧语义表述（**全局唯一含义**——不需要上下文判定）
SUBAGENT_FORBIDDEN_ALWAYS = (
    "防递归",              # 旧：管理族排除 ≠ 防递归（嵌套由 effective policy + max_depth 决定）
    "环境共享",            # 旧：已废除——子代理从配置链解析自己
    "镜像 finalize_turn",  # 旧：消息组装已单源（同一实现，不是"镜像"）
    "简化版子代理",
    "子代理简化版",
)
#: A 类：**需子代理语境**才判的表述（同词在别处有正当用法：`webfetch` 的"正则简化"、
#: `file_tools` 的"单行展示裁剪"、`todo_snapshot` 与工具面"共享同一份状态"）
SUBAGENT_FORBIDDEN_IN_CONTEXT = ("简化", "裁剪", "共享同一状态", "共享同一份")
#: 子代理语境标记
SUBAGENT_CONTEXT = ("子代理", "子智能体", "subagent", "SubAgent")
#: 否定标记（紧邻被禁词**左侧**出现 ⇒ 该行在**否定**旧语义，放行）
SUBAGENT_NEGATIONS = ("非", "不", "无", "勿", "禁")
#: **整行豁免**标记：该行在"说明旧语义是错的/已被更正"（不是违规本身）。
#: 为什么需要：纠正记录（CHANGELOG「更正」段、原则文档 §五 的"旧表述→正确表述"表、
#: 本守卫在文档里列出的禁止清单）**必须**写出旧词——那是"描述违规"，不是"违规"。
SUBAGENT_LINE_EXEMPT = (
    "禁止", "不得", "不要", "不表示", "不是", "并非", "旧语义", "旧注释", "旧表述",
    "更正", "⚠️", "❌",
)
#: 一行内出现 ≥ 2 个不同的被禁表述 ⇒ 判为"禁止清单/对照表"（不是违规陈述）
SUBAGENT_LIST_THRESHOLD = 2
#: **自身载体**：守卫脚本（模式定义）与其自测（红例夹具）**必然**写出被禁字样——
#: 那是"描述违规"，不是"违规"（同 `CONTRACT_PATTERNS` 的自排除纪律）
SUBAGENT_SELF_CARRIERS = ("check_terminology.py", "test_terminology_guard.py")

#: B 类：关键位置必须含的准确表述（相对**仓库根**）
SUBAGENT_REQUIRED_PHRASE = "另一个完整的主代理实例"
SUBAGENT_REQUIRED_FILES = (
    "code/deeparche/orch/subagent.py",
    "code/deeparche/docs/extending.md",
    "docs/协议规范/13_子代理执行器协议.md",
    ".tasks/EXPERIENCE/子代理完整主代理实例原则-20260819.md",
)


def _is_negated(line: str, phrase: str) -> bool:
    """被禁词左侧紧邻处是否是否定词（`非能力裁剪` / `不继承…` ⇒ 放行）。"""
    idx = line.find(phrase)
    while idx != -1:
        left = line[max(0, idx - 2):idx]
        if not any(neg in left for neg in SUBAGENT_NEGATIONS):
            return False
        idx = line.find(phrase, idx + 1)
    return True


def _rel(path: Path) -> str:
    """相对仓库包根展示（树外路径——自测探针——原样给绝对路径）。"""
    try:
        return str(path.relative_to(ROOT))
    except ValueError:
        return str(path)


def check_subagent_semantics(path: Path) -> list[str]:
    """子代理语义表述检查（A 类禁止——单文件）。"""
    issues: list[str] = []
    try:
        content = path.read_text(encoding="utf-8")
    except Exception:
        return issues
    rel = _rel(path)
    for line_no, line in enumerate(content.splitlines(), 1):
        if any(mark in line for mark in SUBAGENT_LINE_EXEMPT):
            continue                      # 该行在"说明旧语义是错的"（纠正/禁止清单）
        hits = [p for p in SUBAGENT_FORBIDDEN_ALWAYS
                if p in line and not _is_negated(line, p)]
        if any(ctx in line for ctx in SUBAGENT_CONTEXT):
            hits += [p for p in SUBAGENT_FORBIDDEN_IN_CONTEXT
                     if p in line and not _is_negated(line, p)]
        if not hits:
            continue
        if len(set(hits)) >= SUBAGENT_LIST_THRESHOLD:
            continue                      # 一行列了多个被禁词 ⇒ 禁止清单/对照表
        issues.append(
            f"  ❌ {rel}:{line_no} [子代理旧语义表述 {hits[0]!r}——"
            f"准确表述：{SUBAGENT_REQUIRED_PHRASE}]：{line.strip()[:80]}")
    return issues


def check_subagent_required(repo_root: Path, *, public: bool = False) -> list[str]:
    """B 类：关键位置必须含准确表述（缺即红——防被改歪/删除）。

    `public=True`（公开树模式）只跳过私有 `.tasks/` 下的原则文件，并打印
    SKIP 原因；其余公开必需文件仍逐项检查（缺/歪照常红）。
    """
    issues: list[str] = []
    for rel in SUBAGENT_REQUIRED_FILES:
        if public and rel.startswith(".tasks/"):
            print(f"SKIP: B 类私有必需文件 {rel}（public 模式不检查 .tasks）")
            continue
        target = repo_root / rel
        if not target.is_file():
            issues.append(f"  ❌ {rel}: 文件不存在（子代理语义关键位置）")
            continue
        if SUBAGENT_REQUIRED_PHRASE not in target.read_text(encoding="utf-8"):
            issues.append(
                f"  ❌ {rel}: 缺准确表述 {SUBAGENT_REQUIRED_PHRASE!r}"
                f"（子代理语义必须显式写出——见 ARCHITECTURE.md / EXPERIENCE 原则文档）")
    return issues


def main(argv: list[str] | None = None) -> int:
    """入口。返回 0=通过，1=存在违规。"""
    parser = argparse.ArgumentParser(
        description="术语/语义一致性检查（reasoning 统一 + 子代理语义）")
    parser.add_argument(
        "--public", action="store_true",
        help="公开树模式：仅私有 .tasks 必需文件显式 SKIP（其余照常检查）")
    args = parser.parse_args(argv)

    issues: list[str] = []
    self_path = Path(__file__).resolve()
    # 仓库根 = code/deeparche → code → <repo>（B 类要查包外的协议文档与 .tasks 原则文档）
    repo_root = ROOT.parent.parent
    for py_file in ROOT.rglob("*.py"):
        if "__pycache__" in str(py_file):
            continue
        # 跳过守卫脚本自身：其 `CONTRACT_PATTERNS` **必然**写出违规字样
        # （如 `type="thinking"`）——那是"描述违规"，不是"违规"（2026-10-12 B3）
        if py_file.resolve() == self_path:
            continue
        issues.extend(check_file(py_file))
        if py_file.name not in SUBAGENT_SELF_CARRIERS:
            issues.extend(check_subagent_semantics(py_file))
    # 子代理语义（A 类）也扫**包内文档**（`code/deeparche/**/*.md`——契约与指南是
    # 读者最先看到的地方；.py 里的旧注释正是错误认知的来源，文档同理）
    for md_file in ROOT.rglob("*.md"):
        if "__pycache__" in str(md_file):
            continue
        issues.extend(check_subagent_semantics(md_file))
    # 子代理语义（B 类）：关键位置必须写出准确表述（防被改歪/删除）
    issues.extend(check_subagent_required(repo_root, public=args.public))

    if issues:
        print("术语/语义一致性检查：存在违规 ✗")
        for issue in issues:
            print(issue)
        guidance = ("\n修复指引：reasoning 见 ARCHITECTURE.md「术语约束」；"
                    "子代理语义见 docs/extending.md §9")
        if not args.public:
            guidance += " 与 .tasks/EXPERIENCE/子代理完整主代理实例原则-20260819.md"
        print(guidance + "。")
        return 1
    checked = sum(1 for rel in SUBAGENT_REQUIRED_FILES
                  if not (args.public and rel.startswith(".tasks/")))
    suffix = "；私有 .tasks 原则文件 SKIP（public 模式）" if args.public else ""
    print("术语/语义一致性检查：通过 ✅（reasoning 统一；thinking 仅协议源字段/兼容层；"
          f"子代理语义准确——{checked} 个关键位置均含"
          f"「{SUBAGENT_REQUIRED_PHRASE}」{suffix}）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
