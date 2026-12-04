#!/usr/bin/env python3
"""**落点单源**守卫（2026-10-01 建；2026-10-13 扩第二判据）。

判据一（work_dir 解析单源——机械 · AST，不做文本正则——正则会被注释/字符串误伤）：
`product/**` 内凡把 `work_dir=` 的**值**写成下面三类之一 ⇒ **红**：
  ① `os.getcwd()` / `Path.cwd()` 等 **cwd 调用**（默认来源必须经单一入口取）；
  ② **字符串字面量**（写死路径）；
  ③ **全大写模块常量**（如 `_REPO_ROOT` —— 写死点的常见形态）。
**唯一放行**：`resolve_work_dir(...)` 调用（`product/orch/config.py` 的单一入口）。
局部变量（`work_dir=work_dir`）、属性（`work_dir=cfg.work_dir`）、函数调用
（`work_dir=make_dir(...)`）**不判**——静态无法定性，且它们最终仍由入口决定。

判据二（**会话存储构造单源**——2026-10-13 加；同日扩实参形态）：
`product/**` 内不得**直接构造** `FileSessionStore(...)` ⇒ 唯一放行
`make_session_store(...)`（`product/orch/session_store.py`——它同时锚目录并装上
会话旁路产物名册）。**工厂本体**（`session_store.py`）豁免。
**实参形态**（F7 2026-10-13）：`make_session_store(X)` 的 `X` 若是
**字面量 / 全大写模块常量 / cwd 调用** ⇒ 同样红——换入口名挡不住"相对常量直传"
（那正是判据二要堵的缺陷形态；只判函数名等于把同一漏洞换个写法放行）。

为什么需要它：此前 work_dir 由各面各自决定（CLI=`os.getcwd()`、DSH 桥接=写死仓库根），
"谁说了算"没有契约、也无统一落点；本守卫把"只能经入口"变成**可机械核对**的事实。
判据二补的是一个**逃过判据一**的真实缺陷（2026-10-13 实测）：CLI 的会话存储传的是
**相对常量** `SESSIONS_DIR`（`Path(".deeparche")/"sessions"`）⇒ 锚 cwd，而服务面与
工具状态锚 work_dir ⇒ `--work-dir X`（X≠cwd）时会话落 cwd、工具状态落 X
（`/fork` 复制的源目录与状态真实落点不是同一个目录）。判据一只看 `work_dir=`
实参，**看不见**这种"路径常量直传"。

用法：
    python scripts/check_workdir_source.py                 # 扫本仓 code/deeparche
    python scripts/check_workdir_source.py --root <目录>   # 扫指定目录（守卫自测用）
退出码：0 = 无违规；1 = 有违规（逐条打印 文件:行:原因）。
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

#: 唯一放行的入口名（`product/orch/config.py`）
ENTRY = "resolve_work_dir"
#: 只扫这些子目录（产品面 + **产品示例面**；平台面由 check_dependencies 管分层）。
#: `examples/dev/product` 纳入（F7 2026-10-13）：产品示例是**对外契约面**
#: （`check_dependencies` 有 "Examples contract OK" 判据），且实测存在第二个
#: 会话存储构造点——不扫等于守卫有洞。
#: **平台示例（`examples/dev/platform`）不扫**：那里直接用 orch 的
#: `FileSessionStore` 是**文档化的平台用法**（`make_session_store` 是**产品**函数
#: ——平台面用它反而破坏分层教学语义）。
SCAN_SUBDIRS = ("product", "examples/dev/product")
#: cwd 取值的函数名（`os.getcwd()` / `Path.cwd()`）
CWD_FUNCS = ("getcwd", "cwd")

#: 判据二：会话存储类型名 / 唯一工厂名 / 工厂本体文件名（豁免直接构造）
STORE_CTOR = "FileSessionStore"
STORE_FACTORY = "make_session_store"
STORE_FACTORY_FILE = "session_store.py"


def _is_entry_call(node: ast.AST) -> bool:
    return (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
            and node.func.id == ENTRY)


def _is_cwd_call(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call):
        return False
    func = node.func
    if isinstance(func, ast.Attribute) and func.attr in CWD_FUNCS:
        return True
    if isinstance(func, ast.Name) and func.id in CWD_FUNCS:
        return True
    # os.path.abspath(os.getcwd()) 之类：递归看参数
    return any(_is_cwd_call(arg) for arg in node.args)


def _upper_name(node: ast.AST) -> str | None:
    """`NAME` 或 `mod.NAME`（属性名全大写）⇒ 返回该常量名（写死点的常见形态）。

    属性形态（`paths.SESSIONS_DIR` / `P.SESSIONS_DIR`）必须一并认——只认裸
    `Name` 等于给同一漏洞留后门（F7 实测：`make_session_store(paths.SESSIONS_DIR)`
    当时不被检出）。
    """
    if isinstance(node, ast.Name) and node.id.isupper():
        return node.id
    if (isinstance(node, ast.Attribute) and node.attr.isupper()
            and isinstance(node.value, ast.Name)):
        return f"{node.value.id}.{node.attr}"
    return None


def _reason(node: ast.AST) -> str | None:
    """返回值写入 `work_dir=` 的**违规原因**；合规/不判定返回 None。"""
    if _is_entry_call(node):
        return None
    if _is_cwd_call(node):
        return "work_dir=cwd() 直传 ⇒ 应经 resolve_work_dir()"
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return f"work_dir=字面量 {node.value!r} ⇒ 应经 resolve_work_dir()"
    const = _upper_name(node)
    if const:
        return f"work_dir=模块常量 {const} ⇒ 应经 resolve_work_dir()"
    return None


def _store_ctor_reason(node: ast.Call) -> str | None:
    """判据二：直接构造会话存储 ⇒ 违规原因（非该调用返回 None）。"""
    func = node.func
    name = func.id if isinstance(func, ast.Name) else (
        func.attr if isinstance(func, ast.Attribute) else "")
    if name != STORE_CTOR:
        return None
    return (f"直接构造 {STORE_CTOR} ⇒ 应经 {STORE_FACTORY}()"
            f"（会话存储构造单源：路径锚 + 旁路产物名册一次到位）")


def _anchor_reason(node: ast.AST) -> str | None:
    """判据二·实参形态：`make_session_store(X)` 的 `X` 是否**写死/锚 cwd**。

    F7（2026-10-13）：只判函数名挡不住"换个写法"——`make_session_store(SESSIONS_DIR)`
    （相对常量）照样锚 cwd。判据与判据一**同形**（字面量 / 全大写常量 / cwd 调用），
    只是被判定对象从 `work_dir=` 的实参换成工厂的实参。
    """
    if _is_cwd_call(node):
        return "会话目录锚 = cwd() 直传 ⇒ 应经 paths.sessions_dir(work_dir)"
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return (f"会话目录锚 = 字面量 {node.value!r}（相对路径锚 cwd）"
                f" ⇒ 应经 paths.sessions_dir(work_dir)")
    const = _upper_name(node)
    if const:
        return (f"会话目录锚 = 模块常量 {const}（写死点常见形态）"
                f" ⇒ 应经 paths.sessions_dir(work_dir)")
    return None


def _is_factory_call(node: ast.Call) -> bool:
    func = node.func
    name = func.id if isinstance(func, ast.Name) else (
        func.attr if isinstance(func, ast.Attribute) else "")
    return name == STORE_FACTORY


def scan_file(path: Path) -> list[str]:
    findings: list[str] = []
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except (SyntaxError, UnicodeDecodeError) as exc:
        return [f"{path}: 解析失败（{type(exc).__name__}）"]
    is_factory = path.name == STORE_FACTORY_FILE
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        if not is_factory:
            why2 = _store_ctor_reason(node)
            if why2:
                findings.append(f"{path}:{node.lineno}: {why2}")
        if _is_factory_call(node) and node.args:
            why3 = _anchor_reason(node.args[0])
            if why3:
                findings.append(f"{path}:{node.lineno}: {why3}")
        for kw in node.keywords:
            if kw.arg != "work_dir":
                continue
            why = _reason(kw.value)
            if why:
                findings.append(f"{path}:{node.lineno}: {why}")
    return findings


def scan_root(root: Path) -> list[str]:
    findings: list[str] = []
    targets: list[Path] = []
    for sub in SCAN_SUBDIRS:
        base = root / sub
        if base.is_dir():
            targets.extend(sorted(base.rglob("*.py")))
    for path in targets:
        findings.extend(scan_file(path))
    return findings


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    root = Path(__file__).resolve().parent.parent  # code/deeparche
    if "--root" in args:
        root = Path(args[args.index("--root") + 1]).resolve()
    findings = scan_root(root)
    if findings:
        print(f"❌ 落点单源违规 {len(findings)} 处"
              f"（唯一入口：{ENTRY}() / {STORE_FACTORY}()）")
        for line in findings:
            print(f"  {line}")
        return 1
    scanned = sum(1 for sub in SCAN_SUBDIRS
                  if (root / sub).is_dir()
                  for _ in (root / sub).rglob("*.py"))
    print(f"✅ 落点单源（扫 {scanned} 个文件；work_dir 入口 {ENTRY}()；"
          f"会话存储入口 {STORE_FACTORY}()）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
