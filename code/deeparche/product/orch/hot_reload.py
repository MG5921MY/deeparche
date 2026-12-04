"""热重载管理器（2026-08-24 建；2026-11-30 P2b 改为 always-on 配置）。

always-on（P2b——DEC-000104 H1-H6）
----------------------------------
| 配置 | 行为 |
|---|---|
| `hot_reload_trigger = "auto"`（默认） | 轮询探测（**去抖**）⇒ **轮次边界**应用（配置解析出的源） |
| `hot_reload_trigger = "manual"` | **不启线程**（零后台开销）；由工具 `hot_reload` / 命令 `/reload` 触发，**即时应用** |

管理器**总是创建**（无源也创建，可查询）；工具/命令**总是注册**。源由
`hot_reload_sources_mode`（extend / replace）与 `hot_reload_sources` 解析
（见 `resolve_config`——**唯一解析器**），旧 `hot_reload` / `hot_reload_mode`
键 fail-visible（0 兼容）。所有触发都走**唯一入口** `reload(names=None)` ⇒ 零分叉。

探测与应用分离（时机——用户 2026-10-13 裁定）
--------------------------------------------
探测保持**实时**（5s 轮询、感知不因回合长度延迟），但**应用**落在**轮次边界**
（`apply_pending`——由 `turn_boundary.flush_turn_boundary` 调用）：回合进行中换
tools 会让"本轮 schema 与执行"出现窗口不一致（模型已按旧 schema 生成 tool_calls）。

兜底（四层）
------------
1. **去抖**：连续两次轮询签名一致才认定变化 ⇒ 编辑器"先截断再写"不触发重载；
2. **逐源快照回退**：每源 refresh 前 `registry.snapshot()`，失败 ⇒ `restore(...)`
   ⇒ **回到内存旧版本**（**磁盘文件不动**——用户 2026-10-13 明确要求）；
3. **应用时机**：auto 档挂轮次边界（见上）；manual 档由调用方主动触发；
4. **可见性**：成功 ⇒ `on_refresh`（视图回填）+ 既有通知链；失败 ⇒ `on_error`
   可见（不静默）+ `ReloadReport.failed` 逐源详情（工具据此返回错误与信息）。

缓存红线
--------
refresh 只更新 `ToolRegistry`（tools 参数）——**不触碰** system/messages。

职责
----
- 源注册（signature_fn + refresh_fn——装配注入）
- 轮询调度（auto 档；间隔比较——变化标记）
- **统一应用入口**（`reload`——逐源快照回退）
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from typing import Any, Callable

# refresh 回调签名：refresh_fn(registry) -> None（registry 由装配执行时注入）
RefreshFn = Callable[[Any], None]
SignatureFn = Callable[[], Any]

#: 可热重载的**源**（取值域——与源注册名一致）。
#: 只有 manager 级源：tools（ToolSourceManager 聚合 user/active agent/channel）
#: 与 mcp（MCPManager 聚合 global/active agent）。
#: `skills` 是独立懒刷新（`SkillManager.refresh_if_changed`），不属于工具面
#: 热重载；`agent` / `user_tools` / `hooks` 不再作为源（DEC-000104）。
VALID_SOURCES = ("tools", "mcp")
#: 源集合模式：extend = 内置 tools/mcp + 声明；replace = 只用声明（空 = 无源）
VALID_SOURCES_MODES = ("extend", "replace")
#: 触发档（auto = 轮询探测 + 轮次边界应用；manual = 只由工具/命令触发）
VALID_TRIGGERS = ("auto", "manual")
#: 已删除的旧键（fail-visible——不读取、不迁移、不静默忽略）
LEGACY_KEYS = ("hot_reload", "hot_reload_mode")


@dataclass
class ReloadReport:
    """一次热重载的结果（**统一返回形状**——通知 / 工具 / 日志共用一份）。"""

    ok: list[str] = field(default_factory=list)
    failed: dict[str, str] = field(default_factory=dict)
    skipped: dict[str, str] = field(default_factory=dict)
    rolled_back: list[str] = field(default_factory=list)

    @property
    def changed(self) -> bool:
        return bool(self.ok)

    def summary(self) -> str:
        """一行摘要（通知与工具返回值共用——失败项带原因，不静默）。"""
        if not (self.ok or self.failed or self.skipped):
            return "热重载：no sources（无可用热重载源）"
        parts = []
        if self.ok:
            parts.append(f"已重载 {len(self.ok)} 项（{', '.join(self.ok)}）")
        if self.failed:
            _det = "；".join(f"{k}: {v}" for k, v in self.failed.items())
            parts.append(f"失败 {len(self.failed)} 项（{_det}）")
        if self.rolled_back:
            parts.append(f"已回退 {len(self.rolled_back)} 项到内存旧版本"
                         f"（{', '.join(self.rolled_back)}）")
        if self.skipped:
            _det = "；".join(f"{k}: {v}" for k, v in self.skipped.items())
            parts.append(f"跳过 {len(self.skipped)} 项（{_det}）")
        return "热重载：" + "；".join(parts)


def resolve_config(tools_cfg: Any) -> dict:
    """解析并**校验**热重载配置（**唯一解析器**——fail-visible，0 兼容）。

    配置形态（当前契约）：

    ```toml
    [tools]
    hot_reload_trigger = "auto"         # auto（轮询 + 回合边界应用）| manual
    hot_reload_sources_mode = "extend"  # extend（内置 + 声明）| replace（只用声明）
    hot_reload_sources = []             # 可选源名（tools / mcp）
    hot_reload_interval = 5             # 轮询间隔秒（auto 档；下限 1s）
    ```

    `extend` / `replace` 边界**只在这里**计算（不得有第二套逻辑）：

    - `extend + []` -> `["tools", "mcp"]`（内置基线）
    - `extend + ["mcp"]` -> `["tools", "mcp"]`（重复项去重）
    - `replace + ["tools"]` -> `["tools"]`
    - `replace + ["mcp"]` -> `["mcp"]`
    - `replace + []` -> `[]`（显式无源）

    Returns:
        `{"trigger": str, "sources_mode": str, "configured": list[str],
          "sources": list[str], "interval": float}`
        （`sources` = 解析后的**生效源集合**；`configured` = 原始声明）
    """
    cfg = dict(tools_cfg or {})
    legacy = sorted(k for k in LEGACY_KEYS if k in cfg)
    if legacy:
        raise ValueError(
            f"[tools] 已删除旧键 {legacy}——改用 hot_reload_trigger / "
            "hot_reload_sources_mode（0 兼容，不读取旧语义）")
    trigger = str(cfg.get("hot_reload_trigger", "auto") or "auto")
    if trigger not in VALID_TRIGGERS:
        raise ValueError(
            f"[tools] hot_reload_trigger 非法取值 {trigger!r}——"
            f"可选 {VALID_TRIGGERS}")
    sources_mode = str(cfg.get("hot_reload_sources_mode", "extend") or "extend")
    if sources_mode not in VALID_SOURCES_MODES:
        raise ValueError(
            f"[tools] hot_reload_sources_mode 非法取值 {sources_mode!r}——"
            f"可选 {VALID_SOURCES_MODES}")
    raw = cfg.get("hot_reload_sources", [])
    if raw is None:
        raw = []
    if isinstance(raw, str) or not isinstance(raw, (list, tuple)):
        raise ValueError(
            "[tools] hot_reload_sources 必须是源名数组（tools / mcp），"
            f"实际 {type(raw).__name__}")
    configured = [str(x) for x in raw]
    bad = [x for x in configured if x not in VALID_SOURCES]
    if bad:
        raise ValueError(
            f"[tools] hot_reload_sources 非法取值 {bad}——可选 {VALID_SOURCES}")
    if sources_mode == "extend":
        sources = list(VALID_SOURCES)
        for name in configured:
            if name not in sources:
                sources.append(name)
    else:
        sources = []
        for name in configured:
            if name not in sources:
                sources.append(name)
    try:
        interval = float(cfg.get("hot_reload_interval", 5) or 5)
    except (TypeError, ValueError) as exc:
        raise ValueError("[tools] hot_reload_interval 必须是数字") from exc
    return {"trigger": trigger, "sources_mode": sources_mode,
            "configured": configured, "sources": sources,
            "interval": interval}


class HotReloadManager:
    """工具源热重载管理器（always-on——`reload` 是唯一应用入口）。"""

    def __init__(self, interval: float = 5.0, *, trigger: str = "auto",
                 allowed: list[str] | None = None,
                 on_refresh: Callable[[], None] | None = None,
                 on_error: Callable[[str, Exception], None] | None = None) -> None:
        self._interval = max(1.0, float(interval))  # 下限 1s——防过频无效消耗
        self._trigger = str(trigger or "auto")      # auto | manual（manual 不启线程）
        if self._trigger not in VALID_TRIGGERS:
            raise ValueError(
                f"热重载 trigger 非法取值 {self._trigger!r}——"
                f"可选 {VALID_TRIGGERS}")
        # 生效源集合（空 = 无源——不是"全部"；解析由 resolve_config 单点完成）
        self._allowed = [str(x) for x in (allowed or [])]
        self._sources: dict[str, tuple[SignatureFn, RefreshFn]] = {}
        self._last_signatures: dict[str, Any] = {}
        # **待应用源**（时机改造——探测与应用分离）：轮询只**标记**，应用统一在
        # **轮次边界**（`apply_pending`——由 `turn_boundary.flush_turn_boundary` 调）。
        self._pending: set[str] = set()
        # **去抖**（用户 2026-10-13 裁定）：候选签名（首次见到的新签名）——
        # 连续两次轮询一致才认定"变化"⇒ 编辑器"先截断再写"不触发重载。
        self._candidate_sig: dict[str, Any] = {}
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        # 目标注册表（装配期 bind_registry——build_agent 后 registry 就绪）
        self._registry: Any = None
        # 2026-09-14：刷新后视图重建回调（loop.tools 是过滤副本——refresh
        # 只改 master；不回填则热重载静默无效）+ 失败告警回调（此前全静默）
        self._on_refresh = on_refresh
        self._on_error = on_error

    def bind_registry(self, registry: Any) -> None:
        """绑定目标注册表（装配期——build_agent 后 registry 就绪）。"""
        self._registry = registry

    def register(self, name: str, signature_fn: SignatureFn,
                 refresh_fn: RefreshFn) -> None:
        """注册工具源。

        Args:
            name: 源名（`tools` / `mcp`——`VALID_SOURCES` 取值域）
            signature_fn: 源签名（文件 mtime 列表/配置序列化——变化检测）
            refresh_fn: 刷新回调（签名 `(registry) -> None`——registry 由装配
                执行时注入——闭包可 import builtin）
        """
        self._sources[name] = (signature_fn, refresh_fn)
        try:
            self._last_signatures[name] = signature_fn()
        except Exception:
            self._last_signatures[name] = None  # 初始签名失败——下次比较兜底

    # ---- 生命周期 ------------------------------------------------------

    def start(self) -> None:
        """启动轮询线程（**manual 档不启动**——零后台开销；无源不启动；幂等）。"""
        if self._trigger != "auto":
            return
        if self._thread is not None or not self.allowed_sources():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._poll, name="hot-reload", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        """停止轮询（幂等——装配结束/会话关闭调用）。"""
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None

    # ---- 统一应用入口（三档共用） ---------------------------------------

    def allowed_sources(self) -> list[str]:
        """可热重载的源名（**生效源集合 ∩ 已注册**）。

        `replace + []` ⇒ `[]`（显式无源，不回退"全部已注册"）。
        """
        return sorted(n for n in self._allowed if n in self._sources)

    def reload(self, names: list[str] | None = None) -> ReloadReport:
        """**应用**（重载）指定源——always-on 唯一入口（2026-10-14 并发修复）。

        Args:
            names: 源名列表（tools / mcp）；`None` = 生效源集合内的全部源

        Returns:
            `ReloadReport`（成功 / 失败+原因 / 跳过+原因 / 已回退）

        **副本上刷新 + 一次替换**（2026-10-14 并发修复）：读方
        （`ToolRegistry.list_schemas` / `names` / `list_all`）**不加锁**（依赖"字典
        读取原子"）⇒ 若在原对象上逐条变更，并发读方会观测到**中间态**（MCP 源刷新
        含子进程 / 握手 ⇒ 窗口可达**秒级**，而 `list_schemas()` 正是每轮请求构建时
        调用）。故每源先取副本（`registry.clone()`），全部变更发生在副本上：

        - **成功** ⇒ `registry.restore(work.snapshot())` —— **一次替换**
          （读方从旧面**一次**切到新面，**永不**观测空 / 半态）；
        - **失败** ⇒ **丢弃副本**（原对象从未被触碰 ⇒ 零成本回退，记入 `rolled_back`）。

        副本必须 `clone(copy_commands=True)`（2026-11-30 P2a）：命令面与工具面
        同为注册表内容，默认 clone 不拷命令 ⇒ 成功 restore 会把空命令表写回
        （P0 实测 `/reload` 后 `/skills count` 被判未知命令）。带命令克隆使
        刷新期间的命令增删也与工具变更一起原子接管。

        一源失败**不影响**其余源（各自副本隔离）。失败经 `on_error` 可见（不静默）。
        """
        registry = self._registry
        targets, skipped = self._resolve_targets(names)
        report = ReloadReport(skipped=dict(skipped))
        if registry is None:
            for n in targets:
                report.skipped[n] = "注册表未绑定（装配未完成）"
            return report
        _clone = getattr(registry, "clone", None)
        _restore = getattr(registry, "restore", None)
        for name in targets:
            refresh_fn = self._sources[name][1]
            work = registry
            if callable(_clone):
                try:
                    # 命令面随副本：restore 才可原子接管命令增删（P0 修复）。
                    work = _clone(copy_commands=True)
                    # 包 catalog 是包替换（tools+commands+aliases）的事务
                    # 依据；clone 只复制工具/命令，不复制派生 catalog ⇒
                    # 刷新前给 work 一份独立 catalog，成功时随 work 一起提交。
                    from deeparche.product.tools.namespace import (
                        attach_package_catalog, clone_package_catalog,
                    )
                    catalog = clone_package_catalog(registry)
                    if catalog is not None:
                        attach_package_catalog(work, catalog)
                except Exception as exc:                         # noqa: BLE001
                    # 退化：原地刷新（**无中间态保护**）——必须**可见**，不静默
                    import warnings

                    work = registry
                    warnings.warn(
                        f"热重载：注册表副本创建失败（{name}）——本次在**原地**刷新，"
                        f"无中间态保护：{type(exc).__name__}: {exc}",
                        RuntimeWarning, stacklevel=2)
                    self._notify_error(name, exc)
            try:
                refresh_fn(work)
            except Exception as exc:                             # noqa: BLE001
                report.failed[name] = f"{type(exc).__name__}: {exc}"
                if work is not registry:
                    report.rolled_back.append(name)   # 丢副本 = 回退（原面未动）
                self._notify_error(name, exc)
            else:
                if work is not registry and callable(_restore):
                    try:
                        _restore(work.snapshot())         # **一次替换**（原子可见）
                        from deeparche.product.tools.namespace import (
                            attach_package_catalog, peek_package_catalog,
                        )
                        catalog = peek_package_catalog(work)
                        if catalog is not None:
                            attach_package_catalog(registry, catalog)
                        report.ok.append(name)
                    except Exception as exc:                     # noqa: BLE001
                        report.failed[name] = f"{type(exc).__name__}: {exc}"
                        self._notify_error(name, exc)
                else:
                    report.ok.append(name)
            finally:
                # 刷新后更新签名基准（防轮询重复触发同一变化）
                try:
                    self._last_signatures[name] = self._sources[name][0]()
                except Exception:                                # noqa: BLE001
                    pass
        if report.ok:
            self._notify_refresh()      # 视图回填（否则主循环看不到新面）
        return report

    def _resolve_targets(
            self, names: list[str] | None) -> tuple[list[str], dict[str, str]]:
        """解析目标源（**生效源集合是硬边界**——显式请求也需在内）。"""
        allowed = set(self.allowed_sources())
        if names is None:
            return sorted(allowed), {}
        targets: list[str] = []
        skipped: dict[str, str] = {}
        for raw in names:
            name = str(raw)
            if name not in VALID_SOURCES:
                skipped[name] = f"非法源（只允许 {VALID_SOURCES}）"
            elif name not in self._sources:
                skipped[name] = ("no sources（未配置热重载源）"
                                 if not self._sources else "未注册的源")
            elif name not in allowed:
                skipped[name] = ("不在生效源集合内"
                                 "（hot_reload_sources_mode / hot_reload_sources）")
            elif name not in targets:
                targets.append(name)
        return targets, skipped

    def refresh_all(self, registry: Any = None) -> None:
        """立即刷新生效源（显式触发；`reload` 的无条件版本）。

        通过 `None` 目标 ⇒ 走 `reload`（生效源集合；空集合 = 无源）。
        """
        if registry is not None:
            self._registry = registry
        self.reload(None)

    # ---- 结果与回调 ----------------------------------------------------

    def _notify_error(self, name: str, exc: Exception) -> None:
        if self._on_error is not None:
            try:
                self._on_error(name, exc)
            except Exception:                                    # noqa: BLE001
                pass

    def _notify_refresh(self) -> None:
        if self._on_refresh is not None:
            try:
                self._on_refresh()
            except Exception as exc:                             # noqa: BLE001
                self._notify_error("<view-rebuild>", exc)

    def pending(self) -> list[str]:
        """待应用源名快照（展示/诊断——顺序稳定）。"""
        return sorted(self._pending)

    def apply_pending(self, registry: Any = None) -> list[str]:
        """**应用**待变更源（**轮次边界**调用——时机改造）。

        探测保持实时（5s 轮询），**应用**统一落在回合边界 ⇒ 下一回合即用新工具面
        （避免回合进行中换 tools 的 schema/执行窗口不一致）。

        Returns:
            本次**成功应用**的源名（供调用方展示/通知）；失败源**保留在 pending**
            （下次边界重试）——失败经 `on_error` 可见（不静默）。
        """
        if registry is not None:
            self._registry = registry
        names = sorted(self._pending)
        if not names:
            return []
        report = self.reload(names)
        for name in report.ok:
            self._pending.discard(name)
        # 失败与跳过都**移出 pending**：失败已记录（避免每轮边界重复同一错误）；
        # 跳过（不在白名单/未注册）同样不再重试——配置变更本身会被签名感知。
        for name in list(report.failed) + list(report.skipped):
            self._pending.discard(name)
        return report.ok

    def _poll(self) -> None:
        """轮询循环（auto 档）：间隔比较签名——**标记**待应用（不立即刷新）。"""
        while not self._stop.wait(self._interval):
            for name, (sig_fn, _refresh_fn) in list(self._sources.items()):
                if name not in self._allowed:
                    continue        # 生效源集合外的源**不探测**（零无效开销）
                try:
                    sig = sig_fn()
                except Exception:
                    continue  # 签名计算失败——跳过本轮（容错）
                if sig != self._last_signatures.get(name):
                    # **去抖**（用户裁定）：连续两次轮询签名一致才认定变化
                    # ⇒ 编辑器"先截断再写"的半成品不触发重载。
                    if self._candidate_sig.get(name) != sig:
                        self._candidate_sig[name] = sig     # 首次见到：只记候选
                        continue
                    self._candidate_sig.pop(name, None)
                    # **只标记不应用**（时机改造）：应用挂轮次边界（`apply_pending`）
                    self._last_signatures[name] = sig
                    self._pending.add(name)
                else:
                    self._candidate_sig.pop(name, None)     # 回到原签名 ⇒ 清候选
