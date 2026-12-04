#!/usr/bin/env python3
"""运行期能力面单源守卫（T-B · 2026-10-15）—— 声明驱动的「能力 × 面」接线覆盖。

背景（为什么需要）：
- 2026-10-15 的工作区切换修复暴露了三处**快照式引用**（`command_ctx` 真源 /
  `args.work_dir` / `task_env` 元组），**全靠人工排查**才发现 —— 若将来新增第四处
  同类快照，缺陷会复现，而测试未必红。
- 历史上「实现齐全、只在某一面被调用」的静默失效反复出现（见
  `check_single_source.py` 的 S1/S2/S3：服务面曾永久丢后台结果、永不写能力快照、
  永不续跑）。

⇒ 本守卫把「运行期可切换能力 × 各展示面是否**真的可达**」变成**声明 + 机械核对**：
新增一条运行期能力（或新增一个面）若漏接线，这里**当场红** —— 不再依赖人工记忆。

判据（声明单源 = 本文件 `RUNTIME_CAPABILITIES`；**AST 级**核对 —— 不做文本正则，
避免注释/文档字符串误伤）：

  CM1 声明自洽：`runtime_switchable` 的能力必须声明 `true_source` 与 `wiring_hook`；
                非运行期切换的能力必须至少有一个入口（`cli_command` 或 `cli_flag`）。
  CM2 命令在册：声明了 `cli_command` 的能力，该命令必须在 `product/api/commands.py`
                以 `CommandDef("<cmd>", …)` 注册。
  CM3 参数在册：声明了 `cli_flag` 的能力，该参数必须在 `product/cli/main.py` 以
                `add_argument("<flag>", …)` 出现。
  CM4 面接线**形态**：声明 `faces` 含某面 ⇒ 该面必须**存在**注入 `wiring_hook`
                的那句赋值（cli：`command_ctx.<hook> = …` 的 AST Assign；
                service：`overrides.setdefault("<hook>", self.<hook>)` 的 AST Call）。
                ⚠ 这是**形态存在性**，不是**可达性**——实测把右值换成 `None`（能力
                实际已死）它**仍绿**；"值对不对"由行为级测试兜
                （`tests/test_rebind_wiring.py`）。它能挡的是"接线被删/被注错对象"，
                这正是历史上真实发生过的两种形态（`rebind_sandbox` 曾注给
                `context` 而非 `command_ctx` ⇒ 死代码）。
  CM5 真源单点：运行期重建必须走**单源构造 + 派生**（禁止「副本字段清单」）：
                cli     → 有 `_build_command_ctx(` + `command_ctx.__dict__.update(` +
                          `_sync_repl_refs(`
                service → 有 `from deeparche.product.orch.reload import reload_workspace`
  CM6 禁快照  ：已收敛的「快照式引用」形态不得回潮（`product/**` 的 **AST 符号**，
                非注释/字符串）：`task_env`（入口一次性解包的元组快照）。
                ⚠ 只锁**这一处已知形态**；"第四处未知快照"的通用检测是研究级、未做。
  CM7 共享步骤：**两面必须共同走到同一批共享步骤**（`SHARED_STEPS` 声明单源；
                判定含**一层同文件辅助函数**的有界传递——见 `calls_reaching`）——
                A2 只护"已知能力 × 已知面"，CM7 才护"**新增共享关切只接一面**"
                这条最危险的漂移（历史上 S1/S2/S3 三次静默失效都是它）。

扩展方式（这是本守卫的**主要价值**）：新增一条运行期可切换能力（如 provider / model /
审批展示方 / agent 预设）时，在 `RUNTIME_CAPABILITIES` 追加一条即可 —— CM1–CM4 自动
开始核对「命令/参数/面接线」，漏一处当场红。**新增第 N 个展示面**同理：把面加进
`FACES` 并补 `faces=`/面接线核对分支。**新增一条"两面都要走的共享步骤"**
（配置/权限/指令/技能/MCP/预设/沙箱…）⇒ 在 `SHARED_STEPS` 追加一条即可。

红证（手工）：
- 删掉 `product/cli/main.py` 的 `command_ctx.reload_workspace = …` ⇒ **CM4 红**；
- 把 `task_env` 当变量名用回（任一处）⇒ **CM6 红**；
- 把 `_do_assemble`（或 `_assemble_workspace`）里的 `assemble_session(...)`
  调用去掉 ⇒ **CM7 红**。

用法：
    python scripts/check_capability_matrix.py                 # 扫本包 code/deeparche
    python scripts/check_capability_matrix.py --root <目录>    # 扫指定目录（红证/自测用）
退出码：0 = 全绿；1 = 违规（逐条打印 文件/判据/原因）。
挂接：`run_all_tests.py`（显式清单）。
"""

from __future__ import annotations

import ast
import sys
from dataclasses import dataclass
from pathlib import Path

# Windows 控制台默认 GBK——emoji 会 UnicodeEncodeError（与 check_dependencies 同惯例）。
if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

PKG_ROOT = Path(__file__).resolve().parents[1]          # code/deeparche
CLI_MAIN = ("product", "cli", "main.py")
API_RUNTIME = ("product", "api", "runtime.py")
COMMANDS = ("product", "api", "commands.py")

#: 展示面清单（新增面时在此登记，并补 `RuntimeCapability.faces` 与 CM4 核对分支）。
FACES = ("cli", "service")


@dataclass(frozen=True)
class SharedStep:
    """一条**两面必须共同走到**的共享步骤（A3——护"共享步骤漂移面"）。

    `RuntimeCapability` 护的是"已知能力 × 已知面"；本表护的是**另一件事**：
    "新增一条共享关切（配置/权限/指令/技能/MCP/预设/沙箱…）时，两面是否都接上了"。
    历史上 `check_single_source.py` 的 S1/S2/S3 三次静默失效都属于这一类
    （服务面曾永久丢后台结果 / 永不写能力快照 / 永不续跑）——**都是"只接了一面"**。

    - `slug`   步骤 id（稳定、唯一）。
    - `why`    为什么必须同源（人读）。
    - `callee` 可接受的**被调符号名**（服务面常以本地别名导入，故是集合）。
    - `cli_func` / `service_func` 两面各自应在其中调用它的**函数名**。
    """

    slug: str
    why: str
    callee: tuple[str, ...]
    cli_func: str
    service_func: str


#: 两面共享步骤（**声明单源**——新增共享关切时在此登记一条，漏接一面当场红）。
SHARED_STEPS: tuple[SharedStep, ...] = (
    SharedStep(
        slug="config_load",
        why="配置加载（两级 + 来源唯一）——两面的配置来源必须同一条链",
        callee=("load_config",),
        cli_func="_do_assemble",
        service_func="_assemble_workspace",
    ),
    SharedStep(
        slug="session_defaults",
        why="会话级配置解析单点（域默认 ← toml ← 预设 ← 显式覆盖）",
        callee=("resolve_session_config",),
        cli_func="_do_assemble",
        service_func="_assemble_workspace",
    ),
    SharedStep(
        slug="env_load",
        why="来源层 .env 加载（供应商凭证）——两面同源；服务面经别名导入",
        callee=("load_env", "_load_env"),
        cli_func="_do_assemble",
        service_func="_assemble_workspace",
    ),
    SharedStep(
        slug="assemble_session",
        why="装配底层单源（`assembly.py`）——**启动 = 切换**同一段代码的依据",
        callee=("assemble_session",),
        cli_func="_do_assemble",
        service_func="_assemble_workspace",
    ),
)

#: 已收敛、禁止回潮的快照式引用符号（CM6——AST 符号，非注释/字符串）。
FORBIDDEN_SNAPSHOT_NAMES = frozenset({"task_env"})


@dataclass(frozen=True)
class RuntimeCapability:
    """一条运行期可切换能力的声明（能力面的**单源**）。

    字段即协议：
    - `slug`       能力 id（稳定、唯一）。
    - `title`      人读名（与 /help、文档一致）。
    - `cli_command` 斜杠命令入口（"" = 无）。
    - `cli_flag`   启动参数入口（"" = 无）。
    - `runtime_switchable` 可否**运行期**切换（True ⇒ 必须有 wiring_hook + true_source）。
    - `true_source` **真源**（唯一）——**文档字段，不是判据**：CM1 只核对"非空"，
      机械核对的是 `true_source` 里描述的那套机制**在代码里存在**（见 CM5）。
    - `faces`      声明「支持运行期切换」的展示面（CM4 按面机械核对可达）。
    - `wiring_hook` 面接线钩子名（CommandContext 上被注入的能力钩子）。
    - `notes`      备注（同源入口、边界等）。
    """

    slug: str
    title: str
    cli_command: str
    cli_flag: str
    runtime_switchable: bool
    true_source: str
    faces: tuple[str, ...]
    wiring_hook: str
    notes: str = ""


# ============================================================
# 声明单源（能力面 × 面的唯一权威）
# ============================================================
RUNTIME_CAPABILITIES: tuple[RuntimeCapability, ...] = (
    RuntimeCapability(
        slug="work_dir",
        title="工作目录（切工作区 = 重装配 + 新会话）",
        cli_command="/cd",
        cli_flag="--work-dir",
        runtime_switchable=True,
        true_source=("command_ctx.work_dir（CLI——REPL/命令层每轮取的真源）/"
                     "ProductRuntime.work_dir（服务面）；切换序列单源 "
                     "product/orch/reload.py"),
        faces=("cli", "service"),
        wiring_hook="reload_workspace",
        notes=("`/workspace use` 与 `/cd` 同源（actions/cwd.py::switch_and_report）；"
               "`args.work_dir` 是**派生副本**（工具闭包/沙箱锚），"
               "重建时必须随真源同步"),
    ),
    RuntimeCapability(
        slug="sandbox",
        title="沙箱模式",
        cli_command="/sandbox",
        cli_flag="",
        runtime_switchable=True,
        true_source=("command_ctx.sandbox_mode + 执行器（CLI 经 ctx_ref / 服务面 "
                     "self.sandbox）；构造单源 sandbox_policy.build_sandbox"),
        faces=("cli", "service"),
        wiring_hook="rebind_sandbox",
    ),
)


# ============================================================
# AST 判定助手（纯函数——便于红证/自测）
# ============================================================

def _first_str_arg(node: ast.Call) -> str | None:
    """调用表达式的第一个位置实参是字符串字面量 ⇒ 返回它（否则 None）。"""
    if node.args and isinstance(node.args[0], ast.Constant) \
            and isinstance(node.args[0].value, str):
        return node.args[0].value
    return None


def command_names(tree: ast.AST | None) -> set[str]:
    """`CommandDef("<cmd>", …)` 注册的命令名集合。"""
    out: set[str] = set()
    if tree is None:
        return out
    for node in ast.walk(tree):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                and node.func.id == "CommandDef"):
            name = _first_str_arg(node)
            if name:
                out.add(name)
    return out


def argparse_flags(tree: ast.AST | None) -> set[str]:
    """`…add_argument("<flag>", …)` 声明的 CLI 参数集合。"""
    out: set[str] = set()
    if tree is None:
        return out
    for node in ast.walk(tree):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr == "add_argument"):
            flag = _first_str_arg(node)
            if flag:
                out.add(flag)
    return out


def assigns_attr(obj: str, attr: str, tree: ast.AST | None) -> bool:
    """存在 `obj.attr = …` 赋值（CM4 cli 面钩子注入形态）。"""
    if tree is None:
        return False
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign):
            continue
        for target in node.targets:
            if (isinstance(target, ast.Attribute) and target.attr == attr
                    and isinstance(target.value, ast.Name)
                    and target.value.id == obj):
                return True
    return False


def setdefault_with(mapping: str, key: str, tree: ast.AST | None) -> bool:
    """存在 `mapping.setdefault("<key>", …)` 调用（CM4 服务面钩子注入形态）。"""
    if tree is None:
        return False
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not (isinstance(func, ast.Attribute) and func.attr == "setdefault"
                and isinstance(func.value, ast.Name) and func.value.id == mapping):
            continue
        if node.args and isinstance(node.args[0], ast.Constant) \
                and node.args[0].value == key:
            return True
    return False


def calls_in_func(tree: ast.AST | None, func_name: str) -> set[str]:
    """某函数**体内**被调用的符号名集合（`Name.id` / `Attribute.attr`）。

    函数不存在 ⇒ 空集（调用方据此判红——"契约声明的调用者不见了"也是违规）。
    """
    out: set[str] = set()
    if tree is None:
        return out
    for node in ast.walk(tree):
        if not (isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                and node.name == func_name):
            continue
        for sub in ast.walk(node):
            if not isinstance(sub, ast.Call):
                continue
            f = sub.func
            if isinstance(f, ast.Name):
                out.add(f.id)
            elif isinstance(f, ast.Attribute):
                out.add(f.attr)
    return out


def calls_reaching(tree: ast.AST | None, func_name: str,
                   depth: int = 2) -> set[str]:
    """`func_name` 体内**可达**的被调符号（含一层同文件辅助函数）。

    为什么要有界传递（2026-10-16 实测触发）：把 CLI 的 `load_env` + `load_config`
    收成单源序列 `_load_config_ready()` 后，CM7 立即红——它原本只查**直接**调用。
    但封装的语义仍是"两面都走到了共享步骤" ⇒ 应放行**一层**同文件辅助。

    为什么仍能抓缺陷：展开从**声明的调用者**出发 ⇒ 若 `_do_assemble` 不再调用
    `_load_config_ready`（接线被删），直接集里就没有它 ⇒ 展开也到不了共享符号 ⇒
    **照样红**。`depth` 有界（默认 2）避免"深层链条把缺失藏起来"。
    """
    out = calls_in_func(tree, func_name)
    if depth <= 1:
        return out
    for name in list(out):
        out |= calls_in_func(tree, name)      # 同文件辅助函数的一层展开
    return out


def has_call(tree: ast.AST | None, name: str) -> bool:
    """存在裸名调用 `name(...)`。"""
    if tree is None:
        return False
    for node in ast.walk(tree):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                and node.func.id == name):
            return True
    return False


def has_dict_update(obj: str, tree: ast.AST | None) -> bool:
    """存在 `obj.__dict__.update(...)` 调用（原地更新真源形态）。"""
    if tree is None:
        return False
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if (isinstance(func, ast.Attribute) and func.attr == "update"
                and isinstance(func.value, ast.Attribute)
                and func.value.attr == "__dict__"
                and isinstance(func.value.value, ast.Name)
                and func.value.value.id == obj):
            return True
    return False


def imports_from(tree: ast.AST | None, module: str, name: str) -> bool:
    """存在 `from <module> import <name>`。"""
    if tree is None:
        return False
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == module \
                and any(alias.name == name for alias in node.names):
            return True
    return False


def symbol_names(tree: ast.AST | None) -> set[str]:
    """模块内出现的 AST 符号名（`Name.id` / `Attribute.attr`——不含注释/字符串）。"""
    out: set[str] = set()
    if tree is None:
        return out
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            out.add(node.id)
        elif isinstance(node, ast.Attribute):
            out.add(node.attr)
    return out


# ============================================================
# 主检查
# ============================================================

def _load(pkg: Path, parts: tuple[str, ...]) -> ast.AST | None:
    path = pkg.joinpath(*parts)
    if not path.is_file():
        return None
    return ast.parse(path.read_text(encoding="utf-8"))


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    pkg = PKG_ROOT
    if "--root" in args:
        pkg = Path(args[args.index("--root") + 1]).resolve()

    cli_tree = _load(pkg, CLI_MAIN)
    api_tree = _load(pkg, API_RUNTIME)
    cmd_tree = _load(pkg, COMMANDS)

    problems: list[str] = []
    for parts, tree in ((CLI_MAIN, cli_tree), (API_RUNTIME, api_tree),
                        (COMMANDS, cmd_tree)):
        if tree is None:
            problems.append(f"[缺文件] {'/'.join(parts)} 不存在——守卫无从核对")

    commands = command_names(cmd_tree)
    flags = argparse_flags(cli_tree)

    for cap in RUNTIME_CAPABILITIES:
        # CM1 声明自洽
        if cap.runtime_switchable and not cap.true_source.strip():
            problems.append(f"[CM1] {cap.slug}: 运行期能力必须声明 true_source")
        if cap.runtime_switchable and cap.faces and not cap.wiring_hook:
            problems.append(f"[CM1] {cap.slug}: 声明了面支持但缺 wiring_hook")
        if not cap.runtime_switchable and not (cap.cli_command or cap.cli_flag):
            problems.append(
                f"[CM1] {cap.slug}: 非运行期能力至少需要一个入口"
                f"（cli_command / cli_flag）")
        # CM2 命令在册
        if cap.cli_command and cap.cli_command not in commands:
            problems.append(
                f"[CM2] {cap.slug}: 命令 {cap.cli_command} 未在 "
                f"{'/'.join(COMMANDS)} 以 CommandDef 注册（可用：{sorted(commands)}）")
        # CM3 参数在册
        if cap.cli_flag and cap.cli_flag not in flags:
            problems.append(
                f"[CM3] {cap.slug}: 参数 {cap.cli_flag} 未在 "
                f"{'/'.join(CLI_MAIN)} 的 argparse 出现")
        # CM4 面接线
        for face in cap.faces:
            if face == "cli" and cap.wiring_hook \
                    and not assigns_attr("command_ctx", cap.wiring_hook, cli_tree):
                problems.append(
                    f"[CM4] {cap.slug}: cli 面未注入 {cap.wiring_hook}"
                    f"（缺 `command_ctx.{cap.wiring_hook} = …`）")
            elif face == "service" and cap.wiring_hook \
                    and not setdefault_with("overrides", cap.wiring_hook, api_tree):
                problems.append(
                    f"[CM4] {cap.slug}: service 面未注入 {cap.wiring_hook}"
                    f"（缺 `overrides.setdefault(\"{cap.wiring_hook}\", "
                    f"self.{cap.wiring_hook})`）")
            elif face not in FACES:
                problems.append(f"[CM4] {cap.slug}: 未知面 {face!r}（见 FACES）")

    # CM5 真源单点（单源构造 + 派生——禁「副本字段清单」）
    if cli_tree is not None:
        if not has_call(cli_tree, "_build_command_ctx"):
            problems.append("[CM5] cli 重装配未走单源构造 `_build_command_ctx(...)`")
        if not has_dict_update("command_ctx", cli_tree):
            problems.append(
                "[CM5] cli 重装配未原地更新真源 `command_ctx.__dict__.update(...)`")
        if not has_call(cli_tree, "_sync_repl_refs"):
            problems.append("[CM5] cli 未经 `_sync_repl_refs(...)` 派生副本")
    if api_tree is not None and not (
            imports_from(api_tree, "deeparche.product.orch.reload", "reload_workspace")
            or imports_from(api_tree, "deeparche.product.api", "reload_workspace")):
        problems.append(
            "[CM5] 服务面 reload_workspace 未委托序列单源 "
            "`product/orch/reload.py`（或 API 薄包装）")

    # CM7 两面共享步骤同源（A3——护"共享步骤漂移面"）
    for step in SHARED_STEPS:
        for face, tree_, fn in (("cli", cli_tree, step.cli_func),
                                ("service", api_tree, step.service_func)):
            got = calls_reaching(tree_, fn)
            if not got:
                problems.append(
                    f"[CM7] {step.slug}: {face} 面找不到声明的调用者函数 `{fn}()`"
                    f"（契约在 SHARED_STEPS 里——改名/删除都要同步）")
            elif not (set(step.callee) & got):
                problems.append(
                    f"[CM7] {step.slug}: {face} 面 `{fn}()` **未走共享步骤** "
                    f"{' / '.join(step.callee)}（{step.why}）")

    # CM6 禁快照回潮（AST 符号——注释/字符串不误伤）
    product_dir = pkg / "product"
    if product_dir.is_dir():
        for path in sorted(product_dir.rglob("*.py")):
            try:
                tree = ast.parse(path.read_text(encoding="utf-8"))
            except (OSError, SyntaxError):
                continue
            hit = symbol_names(tree) & FORBIDDEN_SNAPSHOT_NAMES
            if hit:
                rel = path.relative_to(pkg).as_posix()
                problems.append(
                    f"[CM6] {rel}: 快照形态回潮 {sorted(hit)}"
                    f"（应自 env/真源**逐次**取值，别在入口一次性固定）")

    if problems:
        print(f"❌ 运行期能力面单源守卫失败（{len(problems)} 处）：")
        for p in problems:
            print(f"  - {p}")
        return 1

    summary = " · ".join(
        f"{c.slug}[{'/'.join(c.faces)}]" for c in RUNTIME_CAPABILITIES)
    print(f"✅ 运行期能力面单源守卫通过（{len(RUNTIME_CAPABILITIES)} 条能力声明："
          f"{summary}；共享步骤 {len(SHARED_STEPS)} 条；判据 CM1–CM7）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
