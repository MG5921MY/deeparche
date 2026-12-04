"""
用户工具配置级加载器（2026-08-18 v2——tool.toml 目录包方案）。

设计（方案 B 定稿——对齐 agent.toml 设计语言；维护显式声明哲学）：
- 来源：toml `[tools] paths`（两级来源——本地级/用户级——任意层可声明——合并生效；
  2026-10-03 起"仓库级 toml"已移除；与 `[hooks] paths` 同属配置驱动发现
  （hooks 为单基准加载——2026-08-19 注释修正））
- spec 格式：`"tools/my-tool/tool.toml"`（manifest 路径——**仅 .toml**——
  旧 .py 形式已移除——统一格式校验——开发阶段零生产投入无迁移提示）
- 路径解析链（**相对 toml 所在目录——2026-08-18 修正**）：paths 写在哪个
  toml 层——该层目录解析（配置自包含——拷贝配置即用）：
    ① work_dir（= 装配工作目录——第一基准；2026-10-03 起"仓库级 toml"已移除）
    ② 本地级配置目录（./.deeparche/——本地级 toml 所在）
    ③ 用户级配置目录（~/.deeparche/ 或 %APPDATA%/deeparche——用户级 toml 所在）
    绝对路径直接用；~ 前缀展开（os.path.expanduser）
    POSIX 下相对 spec 的 `\\` 规范为 `/`（Windows 风格可移植配置）；
    绝对 Windows 盘符路径在非 Windows 环境按"未找到"处理
    全部不存在 → ToolPathNotFound（显式列出全部尝试位置；2026-11-17
    OUT-000307——load_tool_registrars 警告并跳过该 spec，其余继续加载）
- manifest（tool.toml）：字段契约与校验**单源**——
    `product/manifest/loader.py::load_manifest`（批 C1 2026-09-22 统一收口：
    tool/agent 同契约；坏 TOML/缺 entry/name 非法/enabled 非法 → fail-visible）
- 加载：entry 相对 manifest 目录解析 → importlib 按文件路径加载（单文件
  即工具；辅助模块同目录相对导入——包内组织）
- 重载语义（2026-09-15）：每次加载清理本包目录模块缓存 + 同名顶层模块
  缓存 + 本包 __pycache__（.pyc 校验键=源 mtime 秒+大小——同秒同长度的
  快速编辑会命中陈旧字节码）——entry 与辅助模块改动都真实生效（配合
  热重载签名覆盖包内 *.py——见 app._tools_sig）
- 合约（W0-1 2026-10-06）：注册函数签名
  `register(registry, *, work_dir, tools_config=None) -> None`——文件内复用 register 装饰器/add
  ——registry 与 work_dir 均由装配处注入（回调注入——用户文件零 import）；
  work_dir = 装配期工作目录（与内置工具族 `register_generic_tools(registry,
  work_dir, ...)` 同源同义——见规范文档 12 第 4 节）——工具 fn 只能收到模型
  参数（core/tools.py 唯一调用入口），装配期事实必须注册期捕获
- 校验：函数必须可调用；实例化/调用由装配处执行（build_agent 第 1 步）
- **失败可见**：spec 格式/TOML 解析/manifest 字段/entry 加载 → ValueError
  （显式声明的代码资产静默失效最坏）；manifest 路径全部候选不存在 →
  ToolPathNotFound（load_tool_registrars 明确 RuntimeWarning 并跳过该
  spec——一个不可用工具包不阻断整个启动，2026-11-17 OUT-000307）
- 缓存红线：静态装配期注册——tools 字节会话内稳定——运行期动态注册禁止
- 安全说明（文档明示）：工具 = 执行用户代码——与用户自己写程序等价。

设计规范：docs/协议规范/12_用户工具扩展规范.md（14 节）。
"""

from __future__ import annotations

import hashlib
import importlib.util
import itertools
import os
import shutil
import sys
import threading
import warnings
from pathlib import Path
from typing import Any, Callable

from deeparche.product.manifest import ManifestPack, load_manifest
from deeparche.product.tools.namespace import package_ref_from_source

#: 进程级加载锁（S1 2026-11-30——并行子代理装配）。
#: `sys.modules`/`sys.path` 是进程全局状态；同一进程内并行子实例会同时进入
#: `registrar_from_pack`。串行化**加载窗口**（模块缓存清理 + sys.path 窗口 +
#: exec_module）即可消除 `_dach_tool_` 删除竞态与 helpers 跨包污染；注册函数
#: 调用（装配）仍在锁外并行执行。RLock 允许 entry 内部再次触发加载。
_LOAD_LOCK = threading.RLock()
#: entry 模块名唯一序号（每次真实 import 都换名——不再复用同一 `_dach_tool_`
#: 模块名；同一 entry 只保留最新模块，见 `_MODULE_NAMES`）。
_MODULE_SEQ = itertools.count(1)
#: entry key -> 已加载注册函数缓存 `(包内 *.py 内容指纹, registrar)`。
#: 并行子实例（同配置工具包）只 import 一次；包内任一 *.py 变化（内容指纹变）
#: 才会重新执行 entry（热重载真实性保持）。
_REGISTRAR_CACHE: dict[tuple[str, str], tuple[str, Callable[..., Any]]] = {}
#: entry key -> 当前模块名（重复加载时移除上一代模块，避免 sys.modules 累积）。
_MODULE_NAMES: dict[tuple[str, str], str] = {}


def _pack_py_fingerprint(pkg_dir_path: Path) -> str | None:
    """包内全部 `*.py` 的内容指纹（缓存键；失败返回 None = 本次不缓存）。"""
    digest = hashlib.sha256()
    try:
        files = sorted(pkg_dir_path.rglob("*.py"))
    except OSError:
        return None
    for path in files:
        try:
            rel = path.relative_to(pkg_dir_path).as_posix()
            data = path.read_bytes()
        except OSError:
            return None
        digest.update(rel.encode("utf-8"))
        digest.update(b"\0")
        digest.update(data)
        digest.update(b"\0")
    return digest.hexdigest()


class ToolPathNotFound(ValueError):
    """工具 manifest 路径未找到（全部候选均不存在）。

    与普通 ValueError 区分（2026-11-17 OUT-000307）：`load_tool_registrars`
    捕获本异常后**警告并跳过该 spec**——一个不可用工具包不阻断整个启动；
    spec 格式非法、坏 TOML、坏 entry / entry 函数缺失等仍 fail-visible。
    """


def _is_windows_drive_absolute(path: str) -> bool:
    r"""`C:\…` / `C:/…` 形式的 Windows 绝对盘符路径（跨平台判定）。"""
    return (len(path) >= 3 and path[0].isalpha() and path[1] == ":"
            and path[2] in "\\/")


def resolve_tool_path(spec: str, work_dir: str,
                      extra_dirs: list[str] | None = None) -> Path:
    """解析工具 spec 路径（相对 toml 所在目录——链覆盖两级配置目录）。

    语义（2026-08-18 修正——用户指出）：paths 写在哪个 toml 层——该层
    目录解析（配置自包含）。链 = [work_dir（装配工作目录）, 本地级, 用户级]——
    多层都写 paths 且同名文件存在于多层目录时按链顺序（罕见——文档注明）。

    Args:
        spec: 工具 spec（"路径/tool.toml"——纯路径无冒号）
        work_dir: 运行锚点（= 装配工作目录——第一基准）
        extra_dirs: 其余配置层目录（本地级 .deeparche/、用户级 ~/.deeparche/）

    Returns:
        解析后的 manifest 文件路径

    Raises:
        ToolPathNotFound: 全部基准均不存在（ValueError 子类——显式列出
            尝试位置；上层据此警告并跳过）
    """
    return _resolve_tool_path(spec, work_dir, extra_dirs,
                              windows=(os.name == "nt"))


def _resolve_tool_path(spec: str, work_dir: str,
                       extra_dirs: list[str] | None,
                       *, windows: bool) -> Path:
    """`resolve_tool_path` 的平台可注入实现（`windows=False` 供 POSIX 测试）。"""
    # v2（2026-08-18 方案 B）：spec 是纯 manifest 路径——无冒号成分——
    # 不做冒号拆分（v1 遗留曾拆 "路径.py:函数名"——Windows 盘符 C: 会被
    # rsplit(":", 1) 拆坏——实测发现）
    raw = spec
    expanded = os.path.expanduser(raw)
    if not windows:
        # 绝对 Windows 盘符路径在非 Windows 环境无法解析——按"未找到"处理
        # （上层跳过并警告；不抛平台相关的底层错误）。
        if _is_windows_drive_absolute(expanded):
            raise ToolPathNotFound(
                f"[tools] 文件不存在（Windows 绝对路径在非 Windows 环境不可用）: "
                f"{expanded}")
        # Windows 风格相对分隔符在 POSIX 按可移植配置处理
        # （`tools\my-tool\tool.toml` ≡ `tools/my-tool/tool.toml`）。
        expanded = expanded.replace("\\", "/")
    p = Path(expanded)
    if p.is_absolute():
        if p.exists():
            return p
        raise ToolPathNotFound(f"[tools] 文件不存在（绝对路径）: {p}")
    candidates = [Path(work_dir) / expanded]
    for d in extra_dirs or []:
        candidates.append(Path(d) / expanded)
    for cand in candidates:
        if cand.exists():
            return cand
    tried = "、".join(str(c) for c in candidates)
    raise ToolPathNotFound(
        f"[tools] 文件不存在——已尝试: {tried}"
        f"（相对 toml 所在目录：work_dir → 本地级 → 用户级；绝对/~ 路径可直接用）")


def stamp_user_scope(registrars: list) -> list:
    """注册器包装：把新注册工具盖上 scope="user"（2026-09-15——归属戳记）。

    为什么：热重载刷新按 `scope == "user"` 注销旧工具（app._tools_refresh）
    ——但全仓此前**没有**写入点（用户工具默认 scope="global"）——该注销
    恒不匹配：改名/删除的工具残留旧定义（静默陈旧）。与 agents.py 的
    `scope = "agent:<name>"` 同模式（注册后 diff 盖戳）。

    规则：只盖默认值（"global"）——用户在 register/add 显式声明的 scope
    （session/mcp/...）保持不变（显式元数据优先）。
    """
    def _wrap(reg_fn):
        def _stamped(registry, *args, **kwargs):
            # W0-1 2026-10-06：包装只盖归属戳——装配期事实（work_dir）
            # 原样透传，不改变注册函数调用契约
            before = set(registry.names)
            reg_fn(registry, *args, **kwargs)
            for name in set(registry.names) - before:
                td = registry._tools.get(name)
                if td is not None and td.scope == "global":
                    td.scope = "user"
        _stamped._dach_pack = getattr(reg_fn, "_dach_pack", None)
        return _stamped
    return [_wrap(reg) for reg in registrars]


def registrar_from_pack(pack: ManifestPack) -> Callable[..., Any] | None:
    """清单包 → 注册函数（importlib 加载 entry——调用由装配处执行）。

    唯一 enabled 入口：`enabled=false` **安静返回 None**（不导入 entry、
    不 warning/notice）；调用方必须跳过 None。`enabled` 非法类型已由
    manifest loader fail-visible。

    拆出的原因（批 C1）：产品包通道（`product/tools/registry.py`）需先经
    loader 校验 `enabled`/`name≡目录名` 再加载——复用本函数即可避免二次
    解析同一清单（解析一次，多处复用）。

    并发（S1 2026-11-30）：模块加载窗口由进程级锁串行（`sys.modules`/
    `sys.path` 是全局状态）；同一 entry 的注册函数按**包内 *.py 内容指纹**
    缓存，并行子实例只 import 一次——源码变化（热重载）才重新执行 entry。

    Args:
        pack: 已经 `load_manifest` 校验的包（kind=tool——entry 已解析）

    Returns:
        注册函数（签名 `register(registry, *, work_dir, tools_config=None) -> None`
        ——回调注入；work_dir 由调用方按装配期事实传入）；disabled 返回 None。

    Raises:
        ValueError: entry 解析结果缺失 / 模块执行失败 / 函数不存在 / 不可调用
    """
    if not pack.enabled:
        return None
    entry_path = pack.entry_path
    func_name = pack.entry_func
    if entry_path is None or not func_name:
        raise ValueError(f"[tools] 清单 entry 解析结果缺失: {pack.path}")
    if not entry_path.exists():
        # 存在性在加载步骤校验（不在统一 loader——enabled=false 的包可跳过）
        raise ValueError(
            f"[tools] entry 文件不存在: {entry_path}（相对 manifest "
            f"目录解析——{pack.path}）")

    pkg_dir_path = entry_path.parent.resolve()
    _key = (str(entry_path), func_name)
    # S1（2026-11-30）：加载窗口整体进程级串行。锁覆盖缓存判定、模块缓存
    # 清理、sys.path 窗口与 exec_module——并行子实例不再互相删除模块/抢占
    # 同名 helper。注册函数调用在锁外，子实例装配仍并行。
    with _LOAD_LOCK:
        _fingerprint = _pack_py_fingerprint(pkg_dir_path)
        if _fingerprint is not None:
            _cached = _REGISTRAR_CACHE.get(_key)
            if _cached is not None and _cached[0] == _fingerprint:
                return _cached[1]

        # 模块缓存清理（2026-09-15 D2——entry 签名配套）：entry 每次
        # exec_module 全新执行，但辅助模块此前滞留 sys.modules 缓存——
        # 改了不生效=**假热重载**。清理两类：
        #   ① 本包目录内的模块（__file__ 归属——含 _dach_tool_* 自身，
        #      随后重建）；
        #   ② 与本包 *.py **同名**的顶层模块（跨包/全局同名冲突——加载
        #      窗口 sys.path 本包优先——让缓存也一致指向本包；"helpers"
        #      这类的全局首载获胜语义是热重载正确性的隐患）。
        # 只清这些（不触第三方/标准库/其他工具包）。缓存命中时跳过清理
        # （源未变，不存在假热重载）。
        _sibling_names = {f.stem for f in pkg_dir_path.glob("*.py")}
        # 2026-10-18（**性能根因修复**）：本循环遍历**全部 `sys.modules`**
        # （数千项），而 `registrar_from_pack` 每包调用一次（440 包）⇒ 原用
        # `Path(_mod_file).resolve()` 判断归属时，Windows 的 `resolve()` 会
        # **逐路径组件**调用 `_getfinalpathname` 系统调用 ⇒ 实测 **117,721 次
        # resolve = 46.1s**（占该测试 56s 的 **82%**）——这才是"改几行代码跑
        # 测试要十几分钟"的真因（与 MCP/并发/用户配置无关）。
        # 本用途只需"该模块是否在**本包目录**内"⇒ **纯字符串前缀比较**（零
        # 系统调用；`normpath` 为纯字符串运算）。语义等价：`resolve()` 曾用于
        # 消解符号链接/`..`，而这里两侧都来自同一进程的绝对路径，前缀判据已
        # 足够（且更宽松 ⇒ 不误删）。
        _pkg_prefix = str(pkg_dir_path) + os.sep
        _cwd = os.getcwd()
        for _mod_name in list(sys.modules):
            _mod = sys.modules.get(_mod_name)
            _mod_file = getattr(_mod, "__file__", None)
            _is_local = False
            if _mod_file:
                try:
                    _mf = str(_mod_file)
                    if not os.path.isabs(_mf):
                        _mf = os.path.join(_cwd, _mf)
                    _is_local = os.path.normpath(_mf).startswith(_pkg_prefix)
                except OSError:
                    _is_local = False
            _name_collides = ("." not in _mod_name
                              and _mod_name in _sibling_names)
            if _is_local or _name_collides:
                # 身份校验后再 pop：其他线程的普通 import 可能在 get 与
                # pop 之间替换同名项（不是本模块则不删）。
                if sys.modules.get(_mod_name) is _mod:
                    sys.modules.pop(_mod_name, None)

        # 字节码缓存清理（2026-09-15——热重载真实性）：.pyc 的校验键是
        # 源文件 mtime（秒）+ 大小——**同秒同长度**的快速编辑会命中陈旧
        # 字节码（改了不生效）。清本包 __pycache__（含子目录）——下次
        # 加载全新编译（工具包小，成本可忽略）。
        # 并发容错（2026-09-23——并行测试/多前端并发装配暴露）：rglob 遍历与
        # 删除可能撞上另一进程/线程正在清理同一目录（WinError 3 / FileNotFound
        # Error）——清理是**幂等优化**（不是正确性前提），失败即跳过（下次加载
        # 仍会重编译——Python 自身会处理陈旧 .pyc 之外的情况）。
        try:
            for _cache in list(pkg_dir_path.rglob("__pycache__")):
                shutil.rmtree(_cache, ignore_errors=True)
        except OSError:
            pass

        # 每次真实加载使用**唯一**模块名（S1）：旧实现按 entry 路径哈希复
        # 用同名模块，并行加载时一侧的失败清理会 `del` 掉另一侧刚放入的
        # 模块（KeyError `_dach_tool_...`）。唯一名 + 锁内身份校验消除该
        # 竞态；同一 entry 只保留最新一代模块（见下方 `_MODULE_NAMES`）。
        module_name = (f"_dach_tool_{abs(hash(str(entry_path)))}"
                       f"_{next(_MODULE_SEQ)}")
        spec_obj = importlib.util.spec_from_file_location(module_name, entry_path)
        if spec_obj is None or spec_obj.loader is None:
            raise ValueError(f"[tools] 无法加载模块: {entry_path}")
        module = importlib.util.module_from_spec(spec_obj)
        # 注册到 sys.modules（允许工具文件内部相对导入——包内辅助模块）
        sys.modules[module_name] = module
        # 2026-08-18（v2 方案 B——实测发现）：entry 的辅助模块（同目录
        # 相对导入——如 `import helpers`）需要包目录在 sys.path——加载
        # 窗口临时加入（try/finally 移除）。辅助模块经上方缓存清理后
        # 每次重载都会真正重新执行（2026-09-15 D2——此前滞留缓存=假热
        # 重载）；同名冲突仅限加载窗口——单文件工具包可接受。
        # 锁保证加载窗口内没有第二个工具加载器插入 sys.path。
        pkg_dir = str(entry_path.parent)
        sys.path.insert(0, pkg_dir)
        try:
            spec_obj.loader.exec_module(module)
        except Exception as exc:
            sys.modules.pop(module_name, None)
            raise ValueError(
                f"[tools] 模块执行失败 {entry_path}: {exc}") from exc
        finally:
            try:
                sys.path.remove(pkg_dir)
            except ValueError:
                pass

        fn = getattr(module, func_name, None)
        if fn is None:
            sys.modules.pop(module_name, None)
            raise ValueError(
                f"[tools] 注册函数不存在: {pack.entry!r}（{entry_path}）")
        if not callable(fn):
            sys.modules.pop(module_name, None)
            raise ValueError(
                f"[tools] {func_name} 必须可调用（注册函数——签名 "
                f"register(registry, *, work_dir) -> None）——实际: {fn!r}")
        _prev_module = _MODULE_NAMES.get(_key)
        if _prev_module is not None and _prev_module != module_name:
            sys.modules.pop(_prev_module, None)
        _MODULE_NAMES[_key] = module_name
        if _fingerprint is not None:
            _REGISTRAR_CACHE[_key] = (_fingerprint, fn)
        return fn


def load_tool_registrars(
    specs: list[str],
    work_dir: str,
    extra_dirs: list[str] | None = None,
    *,
    policy: Any = None,
    source_prefix: str = "user_tools",
) -> list[Callable[..., Any]]:
    """按 spec 清单加载工具注册函数（顺序即注册顺序——paths 列表语义）。

    spec 指向 tool.toml manifest（v2——2026-08-18 方案 B）：
    - spec 必须以 .toml 结尾（旧 .py 形式已移除——统一格式校验）
    - 解析/字段校验走统一 loader（`product/manifest/loader.py`——单源；
      坏 TOML/缺 entry/name 非法/enabled 非法 → fail-visible）
    - entry 指向注册函数（importlib 加载——_dach_tool_ 前缀——辅助模块
      同目录相对导入——包内自包含）

    注册函数签名（合约——规范文档 12 第 4 节；W0-1 2026-10-06 统一）：
        def register(registry, *, work_dir, tools_config=None) -> None:
            ...   # 文件内复用 register 装饰器/add
    加载器只返回函数——**调用由装配处执行**（build_agent 第 1 步——
    registry 与 work_dir 同源注入——回调注入模式——用户文件零 import）。
    work_dir 语义 = **装配期工作目录**（CLI/服务面同一值——与内置工具族
    `register_generic_tools(registry, work_dir, ...)` 同源同义）；它不是
    本函数下面 Args 的 spec 解析基准（用户通道两值同源；智能体级通道
    ——agent.toml `[agent] tools`——由调用方另行给定，见 agents.py）。

    Args:
        specs: ["tools/my-tool/tool.toml", ...]（相对 toml 所在目录）
        work_dir: 工作目录（= 装配工作目录——第一基准）
        extra_dirs: 其余配置层目录（本地级/用户级——解析链扩展）
        policy: effective `[tools.policy]`（PolicySpec）；策略拒绝的包在
            `registrar_from_pack` **之前**过滤，entry 不 import。
        source_prefix: 内部 source 前缀（user_tools / agent_tools/<agent>），
            用于派生 PackageRef；不写入 tool.toml。

    Returns:
        注册函数列表（与 specs 同序；不可用 manifest 的 spec 被跳过——
        顺序按剩余有效项保持）

    Raises:
        ValueError: spec 格式非法 / 清单解析失败 / entry 缺失 /
            模块执行失败 / 函数不存在 / 不可调用——显式报错。
            manifest 路径未找到（ToolPathNotFound）**不向上抛**：
            明确 RuntimeWarning（含尝试位置）后跳过该 spec 继续加载。
    """
    registrars: list[Callable[..., Any]] = []
    for spec in specs:
        if not isinstance(spec, str) or not spec.endswith(".toml"):
            raise ValueError(
                f"[tools] spec 应指向 tool.toml manifest（如 "
                f"\"tools/my-tool/tool.toml\"）——实际: {spec!r}（旧 .py "
                f"形式已移除——统一 manifest 格式）")
        try:
            manifest = resolve_tool_path(spec, work_dir, extra_dirs)
        except ToolPathNotFound as exc:
            # 一个不可用工具包不阻断整个启动（2026-11-17 OUT-000307）：
            # 明确警告（含全部尝试位置）并继续加载其余 spec。
            # 坏 TOML / 坏 entry / 非法 spec 仍 fail-visible（不在本捕获内）。
            warnings.warn(
                f"[tools] 已跳过不可用工具包 {spec!r}: {exc}",
                RuntimeWarning, stacklevel=2)
            continue
        pack = load_manifest(manifest)   # 单源契约校验（fail-visible）
        source = f"{source_prefix}/{pack.name}"
        try:
            ref = package_ref_from_source(source, pack.name)
        except ValueError as exc:
            # 包名/agent 名与 PackageRef grammar 不兼容：只跳过该包并给出
            # 可见告警，不得让一次 agent 切换/启动整体崩溃。
            warnings.warn(
                f"[tools] 已跳过非法包引用 {source!r}: {exc}",
                RuntimeWarning, stacklevel=2)
            continue
        if (policy is not None and ref is not None
                and not policy.admit_package(ref)):
            # 策略拒绝在 import 前短路，但保留 manifest 单元供 catalog 显示
            # disabled（user/agent 来源层可见）；注册器永不执行。
            def _denied_registrar(*_a: Any, **_k: Any) -> None:
                raise RuntimeError(f"policy denied package: {ref}")
            _denied_registrar._dach_pack = pack
            registrars.append(_denied_registrar)
            continue
        _reg = registrar_from_pack(pack)
        if _reg is None:
            continue
        _reg._dach_pack = pack
        registrars.append(_reg)
    return registrars
