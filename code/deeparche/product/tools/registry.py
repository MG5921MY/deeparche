"""
产品工具管理器/注册器（S3 2026-09-12——平台零约定 + 产品默认接线）。

角色：
- 本模块 = **产品内部工具管理器/注册器**（不是工具本身）；
- `packs/` = **产品内置工具包**（真正的产品工具）；
- 用户工具包 = **产品外部工具**，与 packs 同一 `tool.toml` +
  `entry.py:register` 契约；
- `builtin/registry.py` + `builtin/*` = 平台工具管理器/平台通用工具。

职责：在平台通用工具（builtin.register_generic_tools）之上注入产品约定：
- memory 三 scope record backends + memory_docs 文档根（project/global）
- 文件工具默认 skip_dirs/ignore_files 加入本地级目录（extend 语义——
  用户 skip_dirs_mode=replace 时尊重用户显式覆盖）
- 工具超预算输出默认落盘目录（<work_dir>/.deeparche/tmp）
- [tools] 配置 → ToolLimits 单点映射（默认值单源 builtin/limits.py）
- 产品内建工具包（packs——2026-09-18）：P2 扫描 packs/*/tool.toml 注册

展示层只需调用本注册器（product.agent 门面与 CLI 共用）；需要平台零约定
的消费者直接使用 builtin.register_generic_tools。
"""

from __future__ import annotations

import json
import os
import threading
import warnings
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping

from deeparche.builtin.limits import ToolLimits
from deeparche.core.file_lock import FileLock, FileLockError
from deeparche.core.state import InMemoryStateStore
from deeparche.product.orch import paths

# 产品内建工具包根（P2 扫描面——product/tools/packs/*/tool.toml；仅一层、
# sorted——顺序确定）。测试可 monkeypatch 本常量注入临时 packs 目录。
PACKS_DIR = Path(__file__).resolve().parent / "packs"

TOOLS_CONFIG_ENV = "DACH_TOOLS_CONFIG"


def goal_pack_enabled(*, registry: Any = None,
                      tools_config: dict | None = None) -> bool:
    """goal 能力是否启用：总闸 + 实际注册面（pack 未装载 = 不在注册表）。

    能力门属于工具/能力层，不进入 goal 生命周期；goal pack off 不是 goal
    状态变化，不能借 GoalLifecycle/goal.json 表达。
    """
    if isinstance(tools_config, dict) and tools_config.get("product_packs") is False:
        return False
    if registry is not None:
        names = set(getattr(registry, "names", ()) or ())
        find_command = getattr(registry, "find_command", None)
        return "goal_status" in names or bool(
            callable(find_command) and find_command("/goal") is not None)
    return True


# ToolLimits 字段 → `[tools.<tool>]` 子表/键的唯一映射。根 `[tools]` 只保留
# result_truncate_limit / change_log_max 两个跨工具预算。
_LIMIT_SOURCES: dict[str, tuple[str, str]] = {
    "read_default_lines": ("file", "read_default_lines"),
    "read_footer_reserve": ("file", "read_footer_reserve"),
    "grep_max_results": ("file", "grep_max_results"),
    "grep_file_max_bytes": ("file", "grep_file_max_bytes"),
    "grep_line_max_chars": ("file", "grep_line_max_chars"),
    "glob_max_results": ("file", "glob_max_results"),
    "webfetch_timeout_s": ("webfetch", "timeout_s"),
    "webfetch_max_bytes": ("webfetch", "max_bytes"),
    "webfetch_hard_max_bytes": ("webfetch", "hard_max_bytes"),
    "webfetch_max_chars": ("webfetch", "max_chars"),
    "webfetch_max_redirects": ("webfetch", "max_redirects"),
    "webfetch_max_body_bytes": ("webfetch", "max_body_bytes"),
    "webfetch_block_private_addresses": ("webfetch", "block_private_addresses"),
    "webfetch_allowed_private_hosts": ("webfetch", "allowed_private_hosts"),
    "shell_default_timeout_s": ("shell", "default_timeout_s"),
    "shell_error_detail_chars": ("shell", "error_detail_chars"),
    "websearch_timeout_s": ("websearch", "timeout_s"),
    "websearch_max_bytes": ("websearch", "max_bytes"),
    "websearch_max_results": ("websearch", "max_results"),
    "websearch_max_chars": ("websearch", "max_chars"),
    "websearch_snippet_chars": ("websearch", "snippet_chars"),
    "media_max_base64_mb": ("media", "media_max_base64_mb"),
    "repo_map_token_budget": ("repo_map", "token_budget"),
    "repo_map_max_files": ("repo_map", "max_files"),
    "repo_map_max_file_bytes": ("repo_map", "max_file_bytes"),
    "skill_file_list_max": ("skill", "file_list_max"),
    "skill_name_list_max": ("skill", "name_list_max"),
    "mcp_list_page_size": ("mcp", "list_page_size"),
    "mcp_lazy_threshold": ("mcp", "lazy_threshold"),
    "persistent_max_tokens": ("persistent", "max_tokens"),
    "persistent_total_max_tokens": ("persistent", "total_max_tokens"),
    "subagent_session_limit": ("subagent", "session_limit"),
    "subagent_list_limit": ("subagent", "list_limit"),
    "tools_audit_page_size": ("goal", "audit_page_size"),
    "model_info_page_size": ("model_info", "page_size"),
    "todo_list_limit": ("todo", "list_limit"),
    "memory_search_limit": ("memory", "search_limit"),
    "memory_snippet_chars": ("memory", "snippet_chars"),
    "memory_docs_file_max_bytes": ("memory", "file_max_bytes"),
    "memory_footer_reserve": ("memory", "footer_reserve"),
}


def tools_subtable(tools_config: dict | None, name: str) -> dict:
    """取一个 `[tools.<name>]` 子表；缺失 = 空表。"""
    raw = (tools_config or {}).get(name)
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        warnings.warn(
            f"[tools.{name}] 必须是配置表；实际 {type(raw).__name__}——按空表处理",
            RuntimeWarning, stacklevel=3)
        return {}
    return raw


def tool_process_env(tools_config: dict | None) -> dict[str, str]:
    """构造进程型工具的静态配置子集（file + code_index + 运行键）。

    不传完整 `[tools]`：避免把 websearch/provider 等无关 secret 复制到
    所有进程工具的环境。code_index 所需配置仍在自己的子表内。
    """
    src = tools_config or {}
    subset: dict[str, Any] = {}
    for name in ("file", "code_index"):
        value = src.get(name)
        if isinstance(value, dict):
            subset[name] = value
    for key in ("result_truncate_limit", "output_dump_dir", "change_log_max"):
        if key in src:
            subset[key] = src[key]
    env = dict(os.environ)
    env[TOOLS_CONFIG_ENV] = json.dumps(
        subset, ensure_ascii=False, separators=(",", ":"))
    return env


def process_tools_config() -> dict:
    """进程入口读取装配期 `[tools]` 快照；缺失/损坏 ⇒ 空表。"""
    raw = os.environ.get(TOOLS_CONFIG_ENV)
    if not raw:
        return {}
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def product_tools_config(tools_config: dict | None) -> dict:
    """注入产品约定的 `[tools.file]` 默认（不覆盖用户显式 replace 语义）。

    - 先经 `config_compose.resolve_file_tools_config` 统一新旧字段/模式归一；
    - skip_dirs：本地级目录名加入跳过集（用户 replace 时完全由用户接管）；
    - ignore_files：产品默认 `.gitignore` + `.deeparcheignore`，按 extend /
      replace 组合（用户显式 replace 时完全由用户接管）。
    """
    from deeparche.product.orch.config_compose import resolve_file_tools_config

    cfg = resolve_file_tools_config(tools_subtable(tools_config, "file"))
    if cfg.get("skip_dirs_mode") != "replace":
        extra = list(cfg.get("skip_dirs") or [])
        if paths.LOCAL_DIR not in extra:
            extra.append(paths.LOCAL_DIR)
        cfg["skip_dirs"] = extra
    return cfg


def resolve_text_encodings(tools_config: dict | None) -> tuple[str, ...]:
    """解析 `[tools.file].text_encodings` → 规范 codec 元组（产品解析单点）。

    编码策略的唯一真源仍是 `builtin/file_io.py`（`normalize_text_encodings`
    在 `resolve_file_tools_config` 内校验/归一）；本函数只把**解析结果**交给
    builtin 消费者（repo_map/skills）——builtin 不读 TOML、不反查 `[tools.file]`。
    """
    return tuple(product_tools_config(tools_config).get("text_encodings") or ())


def build_tool_limits(tools_config: dict | None) -> ToolLimits:
    """完整 `[tools]` dict → ToolLimits（单点映射；默认值单源 ToolLimits）。"""
    import dataclasses

    cfg = tools_config or {}
    overrides: dict[str, Any] = {}
    for f in dataclasses.fields(ToolLimits):
        if f.name == "result_budget":
            raw, source = cfg.get("result_truncate_limit"), "tools.result_truncate_limit"
        elif f.name == "change_log_max":
            raw, source = cfg.get("change_log_max"), "tools.change_log_max"
        else:
            spec = _LIMIT_SOURCES.get(f.name)
            if spec is None:
                continue
            table, key = spec
            raw = tools_subtable(cfg, table).get(key)
            source = f"tools.{table}.{key}"
        if raw is None:
            continue
        if f.type == "bool":
            # 仅接受真实 bool 或 "true"/"false"（忽略空白/大小写）；不得落入 int(raw)
            if isinstance(raw, bool):
                overrides[f.name] = raw
                continue
            if isinstance(raw, str):
                norm = raw.strip().casefold()
                if norm == "true":
                    overrides[f.name] = True
                    continue
                if norm == "false":
                    overrides[f.name] = False
                    continue
            warnings.warn(
                f"[{source}]={raw!r} 非法——回退默认 {f.default}",
                RuntimeWarning, stacklevel=3)
        elif f.type in ("tuple[str, ...]", "list[str]"):
            # 仅接受 list/tuple；逐项必须 str（非 str 项告警丢弃）；结果 tuple[str, ...]
            if isinstance(raw, (list, tuple)):
                items: list[str] = []
                for i, item in enumerate(raw):
                    if isinstance(item, str):
                        items.append(item)
                    else:
                        warnings.warn(
                            f"[{source}] 第 {i} 项={item!r} 非字符串——已忽略",
                            RuntimeWarning, stacklevel=3)
                overrides[f.name] = tuple(items)
            else:
                warnings.warn(
                    f"[{source}]={raw!r} 非法（需要字符串列表）——"
                    f"回退默认 {f.default}",
                    RuntimeWarning, stacklevel=3)
        elif f.type in ("float", "int"):
            try:
                overrides[f.name] = float(raw) if f.type == "float" else int(raw)
            except (TypeError, ValueError):
                warnings.warn(
                    f"[{source}]={raw!r} 非法——回退默认 {f.default}",
                    RuntimeWarning, stacklevel=3)
        else:
            warnings.warn(
                f"[{source}]={raw!r} 未知字段类型 {f.type!r}——"
                f"回退默认 {f.default}",
                RuntimeWarning, stacklevel=3)
    return dataclasses.replace(ToolLimits(), **overrides)


def resolve_dump_dir(tools_config: dict | None, work_dir: str,
                     explicit: str | Path | None = None) -> str | None:
    """解析落盘目录（产品约定：默认 <work_dir>/.deeparche/tmp）。

    - explicit 非 None → 直接用（库/测试注入）；
    - [tools] output_dump_dir 显式空串 → None（禁用落盘——可见截断回退）；
    - 配置相对路径按 work_dir 解析；未配置 → 产品默认目录。
    """
    cfg = tools_config or {}
    if explicit is not None:
        return str(explicit)
    if cfg.get("output_dump_dir") == "":
        return None
    raw = cfg.get("output_dump_dir")
    if raw:
        p = Path(raw)
        return str(p if p.is_absolute() else Path(work_dir) / p)
    return str(paths.tools_tmp_dir(work_dir))


# ============================================================
# 工具源聚合（P2a 2026-11-30——hot_reload tools 源的 manager 级基础）
# ============================================================

#: 可变工具根 owner（静态内置包不是可变根——不进 manager，见 DEC-000104 H2）
TOOL_SOURCE_OWNERS: tuple[str, ...] = ("user", "agent", "channel")


@dataclass(frozen=True)
class ToolSourceRoot:
    """一个可变工具根的聚合记录（owner/scope 是查找与归属的唯一键）。

    - `owner`：`user` / `agent` / `channel`；静态内置包**不是**可变根。
    - `scope`：`user`；`agent:<name>`；`channel:<name>`（安装/卸载生命周期
      仍归 channel，本记录只做聚合镜像）。
    - `roots`：该 scope 的根路径（tool.toml / pack 根目录）——诊断与默认
      签名用；实际加载仍走 product/tools 统一 pack 链。
    - `signature_fn` / `refresh_fn`：装配注入的活回调（`_hot_reload_sources`
      为 user/agent 注入）；None = 只有声明、无可刷新内容（如 channel 生命周期
      仍归 ProductRuntime，只做聚合镜像）。
    """

    owner: str
    scope: str
    roots: tuple[str, ...] = ()
    signature_fn: Any = None
    refresh_fn: Any = None


class ToolSourceRefreshError(RuntimeError):
    """聚合刷新失败（已回滚到刷新前快照——命令面同样回滚）。"""

    def __init__(self, scope: str, cause: BaseException) -> None:
        self.scope = str(scope)
        self.cause = cause
        super().__init__(
            f"工具源聚合刷新失败（{self.scope}；已回滚）: "
            f"{type(cause).__name__}: {cause}")


def _validate_tool_scope(owner: str, scope: str) -> tuple[str, str]:
    """校验 owner/scope 归属（fail-visible——不允许未声明的第二类 owner）。"""
    name = str(owner or "").strip()
    value = str(scope or "").strip()
    if name not in TOOL_SOURCE_OWNERS:
        raise ValueError(
            f"工具源 owner 非法 {name!r}——只允许 {TOOL_SOURCE_OWNERS}"
            "（静态内置包不是可变工具根）")
    if name == "user":
        if value != "user":
            raise ValueError(f"用户工具源 scope 必须为 'user'，实际 {value!r}")
    else:
        prefix = f"{name}:"
        if not value.startswith(prefix) or value == prefix:
            raise ValueError(
                f"{name} 工具源 scope 必须为 {prefix}<name>，实际 {value!r}")
    return name, value


def tool_root_signature(roots: Iterable[str]) -> tuple:
    """工具根稳定签名（文件 mtime/size + 目录内 pack 文件；单源）。"""
    entries: list[tuple] = []
    for raw in roots:
        p = Path(str(raw)).expanduser()
        try:
            if p.is_file():
                st = p.stat()
                entries.append((str(p), st.st_mtime_ns, st.st_size))
            elif p.is_dir():
                for f in sorted(p.rglob("*")):
                    if not f.is_file():
                        continue
                    if f.name not in ("tool.toml", "agent.toml") and \
                            f.suffix != ".py":
                        continue
                    st = f.stat()
                    entries.append((str(f), st.st_mtime_ns, st.st_size))
            else:
                entries.append((str(p), None, None))
        except OSError:
            entries.append((str(p), None, None))
    return tuple(entries)


class ToolSourceManager:
    """tools manager 的可变源聚合入口（P2a——不是第二张 ToolRegistry）。

    职责：
    - 聚合 **user tools + active agent tools + channel tool roots** 三类可变根；
    - owner/scope 唯一（`user` / `agent:<name>` / `channel:<name>`），
      静态内置包不纳入；
    - `signature()` 提供 manager 级变化签名；
    - `refresh(registry)` 在**调用方持有的唯一注册表**上按 user→agent→channel
      顺序应用注入的 refresh 回调；任一失败 ⇒ `restore()` 快照（工具+命令
      一起回滚）后抛 `ToolSourceRefreshError`。

    边界：
    - 本类**不创建/不持有** ToolRegistry（不形成第二套工具存储）；
    - channel 的 install/uninstall 生命周期仍归 `ProductRuntime`，这里只
      镜像其 root 账本（`set_channel_roots`/`uninstall_channel_root`）；
    - active agent 切换用 `set_active_agent`（旧 `agent:<old>` 记录整体移除；
      注入的回调按"当前 active agent"语义保留，scope 跟随切换）。
    """

    def __init__(self) -> None:
        self._roots: dict[str, ToolSourceRoot] = {}
        self._lock = threading.Lock()

    # ---- 聚合写入 ------------------------------------------------------
    def register_root(self, root: ToolSourceRoot) -> None:
        """登记/替换一个 owner/scope 记录（同 scope 幂等替换）。"""
        owner, scope = _validate_tool_scope(root.owner, root.scope)
        record = ToolSourceRoot(
            owner=owner, scope=scope,
            roots=tuple(str(p) for p in (root.roots or ())),
            signature_fn=root.signature_fn, refresh_fn=root.refresh_fn)
        with self._lock:
            self._roots[scope] = record

    def unregister_scope(self, scope: str) -> bool:
        """按 scope 移除记录（返回是否命中）。"""
        with self._lock:
            return self._roots.pop(str(scope), None) is not None

    def remove_owner(self, owner: str) -> int:
        """移除某 owner 的全部记录（返回移除数）。"""
        name = str(owner)
        with self._lock:
            scopes = [s for s, r in self._roots.items() if r.owner == name]
            for scope in scopes:
                del self._roots[scope]
            return len(scopes)

    def set_user_roots(self, specs: Iterable[Any], *,
                       signature_fn: Any = None,
                       refresh_fn: Any = None) -> None:
        """登记 user 工具根（`[tools] paths` 清单；空清单也保留 user scope）。"""
        self.register_root(ToolSourceRoot(
            owner="user", scope="user",
            roots=tuple(str(s) for s in (specs or ())),
            signature_fn=signature_fn, refresh_fn=refresh_fn))

    def set_active_agent(self, name: str, *,
                         roots: Iterable[Any] | None = None,
                         signature_fn: Any = None,
                         refresh_fn: Any = None) -> None:
        """把 agent 聚合切到当前 active preset（旧 agent scope 整体移除）。

        - `roots=None` ⇒ 沿用当前 agent 记录的 roots（同 agent 重建时保持）；
        - 回调缺省 ⇒ 沿用当前 agent 记录的回调（回调语义 = "当前 active
          agent"——切换后由同一装配闭包解析新 active 状态）；
        - `name` 为空 ⇒ 清空全部 agent 记录（无激活预设）。
        """
        active = str(name or "").strip()
        with self._lock:
            previous = [r for r in self._roots.values() if r.owner == "agent"]
            old = previous[0] if len(previous) == 1 else None
            if not active:
                for scope in [r.scope for r in previous]:
                    del self._roots[scope]
                return
            scope = f"agent:{active}"
            keep_roots = (old.roots if roots is None and old is not None
                          else tuple(str(p) for p in (roots or ())))
            keep_sig = (signature_fn if signature_fn is not None
                        else (old.signature_fn if old is not None else None))
            keep_refresh = (refresh_fn if refresh_fn is not None
                            else (old.refresh_fn if old is not None else None))
            for old_scope in [r.scope for r in previous]:
                del self._roots[old_scope]
            self._roots[scope] = ToolSourceRoot(
                owner="agent", scope=scope, roots=keep_roots,
                signature_fn=keep_sig, refresh_fn=keep_refresh)

    def install_channel_root(self, name: str, root: Any, *,
                             signature_fn: Any = None,
                             refresh_fn: Any = None) -> str:
        """镜像一个已安装 channel 的 tool root（生命周期仍由 channel 负责）。"""
        channel = str(name or "").strip()
        if not channel:
            raise ValueError("channel 名称不能为空")
        scope = _validate_tool_scope("channel", f"channel:{channel}")[1]
        with self._lock:
            old = self._roots.get(scope)
            self._roots[scope] = ToolSourceRoot(
                owner="channel", scope=scope, roots=(str(root),),
                # 缺省回调沿用同 channel 记录（账本镜像更新不清 P2b 回调）。
                signature_fn=(signature_fn if signature_fn is not None
                              else (old.signature_fn if old is not None
                                    else None)),
                refresh_fn=(refresh_fn if refresh_fn is not None
                            else (old.refresh_fn if old is not None else None)))
        return scope

    def uninstall_channel_root(self, name: str) -> bool:
        """移除 channel root 镜像（不触碰 channel 的独立 registry）。"""
        return self.unregister_scope(f"channel:{str(name or '').strip()}")

    def set_channel_roots(self, roots: Mapping[str, Any]) -> None:
        """用当前 channel 账本整体替换 channel 聚合（安装/卸载/重装配单点）。

        同 channel 的注入回调（若有）随记录保留；未出现的 channel 记录移除。
        """
        desired: dict[str, Any] = {}
        for name, root in (roots or {}).items():
            channel = str(name or "").strip()
            if channel:
                desired[f"channel:{channel}"] = root
        with self._lock:
            previous = {scope: record for scope, record in self._roots.items()
                        if record.owner == "channel"}
            for scope in list(previous):
                del self._roots[scope]
            for scope, root in desired.items():
                old = previous.get(scope)
                self._roots[scope] = ToolSourceRoot(
                    owner="channel", scope=scope, roots=(str(root),),
                    signature_fn=(old.signature_fn if old is not None
                                  else None),
                    refresh_fn=(old.refresh_fn if old is not None else None))

    # ---- 读面 ----------------------------------------------------------
    def roots(self, owner: str | None = None) -> tuple[ToolSourceRoot, ...]:
        """按 owner 顺序（user→agent→channel）返回聚合记录（scope 排序）。"""
        with self._lock:
            records = list(self._roots.values())
        if owner is not None:
            name = str(owner)
            records = [r for r in records if r.owner == name]
        order = {name: i for i, name in enumerate(TOOL_SOURCE_OWNERS)}
        return tuple(sorted(records,
                            key=lambda r: (order.get(r.owner, 99), r.scope)))

    def owner_scopes(self) -> dict[str, tuple[str, ...]]:
        """owner → scopes 投影（诊断/测试；空 owner 不出现）。"""
        out: dict[str, list[str]] = {}
        for record in self.roots():
            out.setdefault(record.owner, []).append(record.scope)
        return {name: tuple(scopes) for name, scopes in out.items()}

    def get(self, scope: str) -> ToolSourceRoot | None:
        with self._lock:
            return self._roots.get(str(scope))

    # ---- 变化检测 / 应用 ----------------------------------------------
    def signature(self) -> tuple:
        """manager 级签名（owner/scope/roots + 各根变化值；顺序确定）。"""
        snapshot = []
        for record in self.roots():
            sig_fn = record.signature_fn
            sig = (sig_fn() if callable(sig_fn)
                   else tool_root_signature(record.roots))
            snapshot.append((record.owner, record.scope, record.roots, sig))
        return tuple(snapshot)

    def refresh(self, registry: Any, *, owners: Iterable[str] | None = None,
                ) -> list[str]:
        """在调用方注册表上按聚合顺序应用 refresh 回调（失败整体回滚）。

        Returns:
            实际执行 refresh 的 scope 列表（无回调的声明记录不产生动作）。
        """
        allowed = None if owners is None else {str(o) for o in owners}
        targets = [r for r in self.roots()
                   if callable(r.refresh_fn)
                   and (allowed is None or r.owner in allowed)]
        if not targets:
            return []
        from deeparche.product.tools.namespace import (
            attach_package_catalog, clone_package_catalog,
        )

        snapshot = registry.snapshot()
        catalog_snapshot = clone_package_catalog(registry)
        applied: list[str] = []
        for record in targets:
            try:
                record.refresh_fn(registry)
            except Exception as exc:                         # noqa: BLE001
                registry.restore(snapshot)
                if catalog_snapshot is not None:
                    attach_package_catalog(registry, catalog_snapshot)
                raise ToolSourceRefreshError(record.scope, exc) from exc
            applied.append(record.scope)
        return applied


def _builtin_package_registrar(
        name: str, context: dict[str, Any]):
    """把 builtin 分组注册器适配为 RegistrationUnit 的 registrar。"""
    from deeparche.builtin.registry import register_builtin_package

    def _register(target: Any, *, work_dir: str,
                  tools_config: dict | None = None) -> None:
        register_builtin_package(
            name, target, work_dir, tools_config=tools_config, **context)

    return _register


def inspect_builtin_packages() -> list[dict[str, Any]]:
    """只读包描述（供 catalog/诊断面使用；不注册、不读配置）。"""
    from deeparche.builtin.registry import BUILTIN_PACKAGES
    return [
        {"package_ref": f"builtin:{spec.name}",
         "source": f"builtin/{spec.name}",
         "namespace": spec.name,
         "tools": list(spec.tools),
         "commands": list(spec.commands),
         "config_requires": list(spec.config_requires)}
        for spec in BUILTIN_PACKAGES
    ]


#: record 跨进程锁有界等待（秒；超时可见——不静默跳过）
_MEMORY_RECORD_LOCK_TIMEOUT_S = 2.0
#: 按锁文件绝对路径共享的进程内 RLock（同进程多实例先在此串行）
_MEMORY_RECORD_LOCKS: dict[str, threading.RLock] = {}
_MEMORY_RECORD_LOCKS_GUARD = threading.Lock()


def _memory_record_rlock(lock_path: Path) -> threading.RLock:
    key = str(lock_path.resolve())
    with _MEMORY_RECORD_LOCKS_GUARD:
        lock = _MEMORY_RECORD_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _MEMORY_RECORD_LOCKS[key] = lock
        return lock


class _MemoryRecordBackend:
    """memory record backend（ToolStateStore + 锁 + 原子 RMW 支撑）。

    - session：动态 `store_getter`（`ToolStateStore` 经现有 session getter；
      None/异常 ⇒ 进程内内存默认，不阻断）；
    - project/global：固定 `ToolStateStore` + 跨进程 `FileLock` + 进程内
      RLock（同一锁文件路径共享）+ 有界等待（超时可见）。
    """

    def __init__(self, *, store: Any = None,
                 store_getter: Any = None,
                 lock_path: Path | None = None,
                 lock_timeout: float = _MEMORY_RECORD_LOCK_TIMEOUT_S) -> None:
        self._store = store
        self._store_getter = store_getter
        self._lock_path = Path(lock_path) if lock_path is not None else None
        self._lock_timeout = float(lock_timeout)
        self._memory = InMemoryStateStore()
        self._thread_lock = threading.Lock()

    def _resolve_store(self) -> Any:
        if self._store is not None:
            return self._store
        if self._store_getter is not None:
            try:
                got = self._store_getter()
            except Exception:                                    # noqa: BLE001
                got = None
            if got is not None:
                return got
        return self._memory

    def read(self) -> Any | None:
        return self._resolve_store().read("memory")

    def write(self, data: dict) -> None:
        self._resolve_store().write("memory", data)

    @contextmanager
    def locked(self):
        if self._lock_path is None:
            with self._thread_lock:
                yield
            return
        with _memory_record_rlock(self._lock_path):
            lock = FileLock(self._lock_path, timeout=self._lock_timeout)
            try:
                lock.acquire()
            except FileLockError as exc:
                raise RuntimeError(
                    f"记忆状态锁获取失败：{self._lock_path}：{exc}") from exc
            try:
                yield
            finally:
                lock.release()


def register_builtin_packages(
        registry: Any, work_dir: str, *,
        policy: Any = None,
        tools_config: dict | None = None,
        websearch_provider: Any = None,
        media_exts: frozenset | None = None,
        sandbox_runner: Any = None,
        dump_dir: str | None = None,
        limits: ToolLimits | None = None,
        state_getter: Any = None,
        memory_backends: Mapping[str, Any] | None = None,
        memory_doc_roots: Mapping[str, Any] | None = None,
        process_owner: str | None = None,
        permission_rules: Any = None,
        persistent_context_getter: Any = None,
        emit: Any = None,
        strict: bool = False) -> list[str]:
    """把 builtin 逻辑包装配为统一 admission 单元。

    只负责 builtin 层内可由产品完整接线的包；subagent/skills/mcp/model_info
    由装配回调在激活点注册（它们依赖运行期 manager），不在这里伪造管理器。
    """
    from deeparche.builtin.registry import BUILTIN_PACKAGES, register_global_commands
    from deeparche.product.tools.namespace import (
        PRIORITY_INTERNAL,
        PackageAdmissionPlan,
        RegistrationUnit,
    )
    from deeparche.product.tools.policy import PolicySpec

    cfg = tools_config or {}
    global_policy = PolicySpec.from_tools_config(cfg)
    spec_policy = policy if policy is not None else global_policy
    # 编码策略 = `[tools.file].text_encodings` 单源（product 解析后显式注入；
    # builtin 不读 TOML / 不反查 file 子表）。
    text_encodings = resolve_text_encodings(cfg)
    context = {
        "websearch_provider": websearch_provider,
        "media_exts": media_exts,
        "sandbox_runner": sandbox_runner,
        "dump_dir": dump_dir,
        "limits": limits,
        "state_getter": state_getter,
        "memory_backends": dict(memory_backends or {}),
        "memory_doc_roots": dict(memory_doc_roots or {}),
        "process_owner": process_owner,
        "permission_rules": permission_rules,
        "persistent_context_getter": persistent_context_getter,
        "emit": emit,
        "text_encodings": text_encodings,
    }
    units = []
    managed = {"file", "shell", "process", "web", "repo_map", "todo",
               "memory", "persistent"}
    for spec in BUILTIN_PACKAGES:
        name = spec.name
        if name not in managed:
            continue
        if name == "persistent" and persistent_context_getter is None:
            continue
        tools = list(spec.tools)
        if name == "web" and websearch_provider is None:
            tools = [t for t in tools if t != "web_search"]
        unit_context = dict(context)
        units.append(RegistrationUnit(
            namespace=name,
            owner_key=name,
            source=f"builtin/{name}",
            package_ref=f"builtin:{name}",
            priority=PRIORITY_INTERNAL,
            tools=tools,
            commands=list(spec.commands),
            config_requires=list(spec.config_requires),
            registrar=_builtin_package_registrar(name, unit_context),
        ))
    plan = PackageAdmissionPlan(registry, policy=spec_policy)
    plan.plan(units)
    added = plan.register(registry, work_dir=work_dir, tools_config=cfg,
                          strict=strict)
    from deeparche.product.tools.namespace import apply_notices
    apply_notices(registry, plan.notices)
    # /tools /notices 是全局用户命令，不属于任何可禁用工具包。
    register_global_commands(registry)
    return sorted(added)


def register_tool_pack_root(
        registry: Any, root: str | Path, *,
        source_prefix: str,
        work_dir: str,
        priority: int | None = None,
        tools_config: dict | None = None,
        config_scope: str = "scoped",
        origin: str = "builtin",
        policy: Any = None,
        catalog: Any = None,
        strict: bool = False) -> list[str]:
    """通用工具 pack 根加载（product packs 与 channel tools 共用）。

    职责边界：本函数只负责把**固定目录根**下的 `tool.toml` 清单包接入
    既有统一链（发现 → manifest 校验 → registrar 加载 → RegistrationPlan
    → 原子注册）。不引入第二套 scanner/parser/loader/plan。

    Args:
        registry: 目标注册表（产品全量 registry / 渠道 master）
        root: pack 根目录（其下一层 `<pack>/tool.toml`）
        source_prefix: 来源标签前缀（如 "product_packs" / "channel:<channel-name>"）
        work_dir: 装配期工作目录（工具注册契约透传）
        priority: 注册优先级（None = PRIORITY_INTERNAL）
        tools_config: scoped 配置视图来源
        config_scope: "scoped" | "all"（与 RegistrationPlan 同语义）
        origin: ScanRoot 来源标签（product=builtin；channel=declared）

    Returns:
        本次实际新增的工具名（sorted；空 = 无 pack/全部被拒绝）。
    """
    from deeparche.product.manifest import ScanRoot, discover_manifests
    from deeparche.product.orch.tools_loader import registrar_from_pack
    from deeparche.product.tools.namespace import (
        PRIORITY_INTERNAL,
        PackageAdmissionPlan,
        RuntimeNotice,
        apply_notices,
        build_unit_from_pack,
        package_ref_from_source,
    )
    from deeparche.product.tools.policy import PolicySpec

    base = Path(root)
    if not base.is_dir():
        return []
    # policy 已由调用方按 effective config 计算时，tools_config 可能只是该
    # pack 根的配置视图（例如渠道 config），不是根 `[tools]` 表——不再重复
    # 按根 [tools] 顶层 schema 解析。
    spec_policy = (policy if policy is not None
                   else PolicySpec.from_tools_config(tools_config))
    units = []
    for pack in discover_manifests(
            "tool", [ScanRoot(base, origin)],
            name_must_equal_dir=True, on_error="raise"):
        source = f"{source_prefix}/{pack.name}"
        try:
            ref = package_ref_from_source(source, pack.name)
        except ValueError as exc:
            apply_notices(registry, [RuntimeNotice(
                "error", "config_invalid", source,
                f"非法 PackageRef——跳过该包: {exc}")])
            continue
        if ref is not None and not spec_policy.admit_package(ref):
            # 策略拒绝不 import/执行 entry；仍保留 manifest 单元供 catalog
            # 记录 disabled 状态（plan 在 validate 前短路）。
            try:
                unit = build_unit_from_pack(
                    pack, source=source,
                    priority=(PRIORITY_INTERNAL if priority is None else priority),
                    registrar=None)
            except ValueError as exc:
                apply_notices(registry, [RuntimeNotice(
                    "error", "config_invalid", source, str(exc))])
                continue
            units.append(unit)
            continue
        registrar = registrar_from_pack(pack)
        if registrar is None:
            # enabled=false：loader 已判定，安静跳过
            continue
        try:
            unit = build_unit_from_pack(
                pack, source=source,
                priority=(PRIORITY_INTERNAL if priority is None else priority),
                registrar=registrar)
        except ValueError as exc:
            apply_notices(registry, [RuntimeNotice(
                "error", "config_invalid", source, str(exc))])
            continue
        units.append(unit)
    plan = PackageAdmissionPlan(
        registry, policy=spec_policy,
        catalog=catalog)
    plan.plan(units)
    added = plan.register(registry, work_dir=work_dir,
                          tools_config=tools_config,
                          config_scope=config_scope, strict=strict)
    apply_notices(registry, plan.notices)
    return sorted(added)


def _load_product_packs(registry: Any, tools_config: dict | None,
                        work_dir: str, *, policy: Any = None,
                        config_scope: str = "scoped",
                        strict: bool = False) -> None:
    """加载产品内建工具包（P2——2026-09-18 定稿；批 C1 走统一清单 loader）。

    与用户工具通道（`[tools] paths`）的关系：**双通道、同格式、同 loader**
    （统一 `product/manifest/loader.py` + `tools_loader`），但互不混入——
    packs 是产品资产（固定命名空间），用户 workdir **不扫描**
    （见 .tasks/REJECT/tools目录扫描注册通道.md）。

    work_dir（W0-1 2026-10-06）：装配期工作目录——随注册注入给包的
    `register(registry, *, work_dir)`（与用户 `[tools] paths` 通道**同一
    契约**）。此前 packs 拿不到任何装配期事实——只能让模型传工作目录
    参数或用进程 cwd（服务面自定义 work_dir 时的错误基准）。

    规则：
    - 总闸 `[tools] product_packs=false` → 全部不加载（默认 true）；
    - 单包 `tool.toml [tool].enabled=false` → 安静跳过该包（不 notice/warning）；
    - 仅扫描 `packs/*/tool.toml`（统一发现——一层、sorted 顺序确定）；
    - `name` 必须等于目录名（统一 loader 的 `name_must_equal_dir` 策略）；
    - 加载/注册失败 fail-visible（ManifestError/ValueError 上抛——不静默跳过）；
    - 同名冲突：注册表既有可见告警（后注册者覆盖——用户工具注册在本
      函数之后 → 用户显式工具优先，不静默被抢）。
    """
    cfg = tools_config or {}
    if not cfg.get("product_packs", True):
        return
    register_tool_pack_root(
        registry, PACKS_DIR, source_prefix="product_packs",
        work_dir=work_dir, tools_config=tools_config, policy=policy,
        config_scope=config_scope, origin="builtin", strict=strict)


def build_websearch_provider(tools_config: dict | None,
                             limits: ToolLimits | None = None) -> Any | None:
    """由 product 从 `[tools.websearch]` 构造唯一内置 provider。

    builtin 只接收 provider 对象，不再解释配置键；无 provider / 非法配置
    ⇒ `None`（不注册 web_search），错误可见。
    """
    cfg = tools_subtable(tools_config, "websearch")
    kind = str(cfg.get("provider") or "").strip().lower()
    if kind in ("", "none"):
        return None
    if kind != "searxng":
        warnings.warn(
            f"[tools.websearch] 不支持的 provider={kind!r}——"
            "0.44 仅内置 searxng；不注册 web_search",
            RuntimeWarning, stacklevel=3)
        return None
    base = str(cfg.get("searxng_url") or "").strip()
    if not base:
        warnings.warn(
            "[tools.websearch] provider=searxng 但缺少 searxng_url——"
            "不注册 web_search",
            RuntimeWarning, stacklevel=3)
        return None
    lim = limits or ToolLimits()
    try:
        from deeparche.builtin.websearch_tool import SearxngProvider
        return SearxngProvider(base, max_bytes=int(lim.websearch_max_bytes))
    except (TypeError, ValueError) as exc:
        warnings.warn(
            f"[tools.websearch] provider 配置非法——不注册 web_search: {exc}",
            RuntimeWarning, stacklevel=3)
        return None


def register_product_tools(
    registry: Any,
    work_dir: str,
    *,
    policy: Any = None,
    tools_config: dict | None = None,
    media_exts: frozenset | None = None,
    sandbox_runner: Any = None,
    dump_dir: str | Path | None = None,
    limits: ToolLimits | None = None,
    persistent_context_getter: Any = None,
    emit: Any = None,
    session_id_getter: Any = None,
    process_owner: str | None = None,
    permission_rules: Any = None,
    strict: bool = False,
) -> list[str]:
    """注册产品工具面（通用工具 + 约定接线）。

    Args:
        registry: 目标工具注册表
        work_dir: 工作目录（文件工具/仓库地图/默认约定目录基准；
            亦为 packs 与其后用户工具注册函数的装配期事实——
            register(registry, *, work_dir, tools_config=None)——W0-1 2026-10-06）
        policy: effective `[tools.policy]`（global + start agent 已合并）；
            None = 仅解析全局 `[tools.policy]`。
        tools_config: 完整 [tools] 普通 dict（产品默认经 product_tools_config 注入）
        media_exts: 媒体扩展名集合（file_read 媒体编码判定）
        sandbox_runner: 沙箱执行器（None = shell 直连）
        dump_dir: 超预算输出落盘目录（None = 解析 [tools] output_dump_dir
            → 默认 <work_dir>/.deeparche/tmp；空串=禁用）
        limits: 工具默认值（None = 由 [tools] 经 build_tool_limits 构建）
        persistent_context_getter: persistent 工具族的上下文取值器
            （2026-09-16 U2——注册面单源：CLI 与服务面同经本函数注册；
            延迟绑定闭包——装配后由调用方填充；None = 不注册——仅测试/裁剪面）
        emit: 反馈回调（persistent 通知；None = 静默）
        process_owner: 常驻进程归属（runtime/子代理；None = 工作区级不过滤）
        session_id_getter: **当前会话 id 的活取值**（延迟绑定 callable——会话中途
            `/new` `/sessions fork` `/sessions resume` 会换 id ⇒ 每次调用重新取）。**一次入参、全部
            会话级工具家族同源**（2026-10-13 修接线）：落点/命名由
            `product/tools/_state.py` 单源决定，本函数按家族分发（builtin 工具经
            参数注入、pack 经工具状态注册表）⇒ 调用方**只需回答"当前会话是谁"**，
            新增家族也只在本函数加一行。`None` = 不接线（工具退回内存＝默认不落盘）。

    Returns:
        **本次新增**的工具名列表（F3 2026-10-13）：子实例装配要"按子实例重注册产品
        工具面"，而 `ToolRegistry` 同名再注册会打印重复告警 ⇒ 调用方据本返回值先
        `unregister` 再注册。重建（`/sandbox`）时无新增 ⇒ 返回空表。
    """
    _before = set(registry.names)
    from deeparche.product.tools.policy import PolicySpec

    # 产品 pack 的状态变化也要即时投影到当前 context（goal 的 pack 注册契约
    # 只有 work_dir/tools_config，没有 context 注入位）。与 persistent 工具
    # 共用**同一活取值器**：延迟绑定，/new /sessions fork /sessions resume 后仍指向当前 context。
    registry.context_getter = persistent_context_getter
    # pack 注册契约没有注入位：session_view 的当前会话取值器挂在注册表实例
    registry._session_view_session_id_getter = session_id_getter

    root_cfg = dict(tools_config or {})
    global_policy = PolicySpec.from_tools_config(root_cfg)
    spec_policy = policy if policy is not None else global_policy
    file_cfg = product_tools_config(root_cfg)
    root_cfg["file"] = file_cfg
    # repo_map 的产品扫描默认（builtin 不硬编码 .deeparche 目录/文件名）；
    # 用户显式 replace 时完全接管 skip_dirs。
    repo_cfg = dict(root_cfg.get("repo_map") or {})
    repo_cfg.setdefault("ignore_files", [".gitignore", ".deeparcheignore"])
    if str(repo_cfg.get("skip_dirs_mode", "extend")) != "replace":
        repo_skip = list(repo_cfg.get("skip_dirs") or [])
        if ".deeparche" not in repo_skip:
            repo_skip.append(".deeparche")
        repo_cfg["skip_dirs"] = repo_skip
    root_cfg["repo_map"] = repo_cfg
    config_scope = str(root_cfg.get("config_scope") or "scoped")
    lim = limits if limits is not None else build_tool_limits(root_cfg)
    resolved_dump = resolve_dump_dir(root_cfg, work_dir, explicit=dump_dir)
    websearch_provider = build_websearch_provider(root_cfg, lim)
    if permission_rules is None:
        # 产品层注入同一 [permissions].rules（默认 pack + 用户规则）。
        from deeparche.product.orch.approval import build_rules
        _perm_cfg = build_rules(work_dir)
        permission_rules = _perm_cfg["rules"]

    # 会话级工具状态接线（**唯一分发点**）：入参只有"当前会话 id"，落点/命名
    # 由 `_state.session_state_getter` 单源决定 ⇒ 各面接线面收窄到一个问题。
    from deeparche.product.tools._state import ToolStateStore
    todo_state_getter = None
    memory_state_getter = None
    if session_id_getter is not None:
        from deeparche.product.tools._state import (
            register_tool_state,
            session_state_getter,
        )
        sessions_dir = paths.sessions_dir(work_dir)

        def _state_for(tool: str):
            return session_state_getter(sessions_dir, session_id_getter, tool=tool)

        # ① builtin 工具：经**注册函数参数**注入（builtin 不依赖产品层）
        todo_state_getter = _state_for("todo")
        memory_state_getter = _state_for("memory")
        # ② pack 工具：登记到**本注册表**（pack 的 register 契约无注入位 ⇒
        #    运行期按注册表实例取——子代理实例装配自己的注册表时各持一份）
        register_tool_state(registry, "goal", _state_for("goal"))

    # 统一记忆能力包：一次构建/注入 record backends（session/project/global）
    # 与 memory_docs 文档根（project/global）——builtin 不拼产品路径。
    project_memory_root = paths.memory_dir(work_dir)
    global_memory_root = paths.global_memory_dir()
    memory_backends = {
        "session": _MemoryRecordBackend(store_getter=memory_state_getter),
        "project": _MemoryRecordBackend(
            store=ToolStateStore(project_memory_root, tool="memory"),
            lock_path=paths.memory_lock_path(work_dir)),
        "global": _MemoryRecordBackend(
            store=ToolStateStore(global_memory_root, tool="memory"),
            lock_path=paths.global_memory_lock_path()),
    }
    memory_doc_roots = {
        "project": paths.memory_docs_dir(work_dir),
        "global": paths.global_memory_docs_dir(),
    }

    # builtin 逻辑包：统一 PackageAdmissionPlan；禁用包不 build、不占 namespace。
    register_builtin_packages(
        registry, work_dir,
        policy=spec_policy,
        tools_config=root_cfg,
        websearch_provider=websearch_provider,
        media_exts=media_exts,
        sandbox_runner=sandbox_runner,
        dump_dir=resolved_dump,
        limits=lim,
        state_getter=todo_state_getter,
        memory_backends=memory_backends,
        memory_doc_roots=memory_doc_roots,
        process_owner=process_owner,
        permission_rules=permission_rules,
        persistent_context_getter=persistent_context_getter,
        emit=emit,
        strict=strict,
    )
    # 产品内建工具包（P2 2026-09-18——总闸 [tools] product_packs；单包 enabled；
    # 用户工具在本函数之后注册——与 builtin 共用同一 catalog/plan。）
    _load_product_packs(registry, root_cfg, work_dir, policy=spec_policy,
                        config_scope=config_scope, strict=strict)
    from deeparche.product.tools.namespace import (
        record_runtime_package_catalog,
    )
    record_runtime_package_catalog(registry, root_cfg, policy=spec_policy)
    if emit is not None:
        for _notice in getattr(registry, "runtime_notices", []) or []:
            emit(_notice.format())
    # 返回本函数**本次新增**的工具名（子实例装配据此"先移除同名再重注册"——
    # 避免 `ToolRegistry` 的重复注册告警；F3 2026-10-13）
    return [n for n in registry.names if n not in _before]
