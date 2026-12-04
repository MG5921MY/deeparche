"""会话内「回合间续跑」的**统一入口**（2026-10-11 用户裁定）。

为什么要这个模块（架构约束，用户原话）：

> goal tools 的能力应当**收束到 goal tools 内部**，不能直接和别的相互依赖，避免为某个功能
> 单开实现；正确的实现是**为其作为某类功能实现统一入口**，然后这个 tools 通过这个入口
> 实现需要的功能。

⇒ 本模块提供「回合间续跑」这一类功能的 **通用契约 + 注册点 + 注入实现**：

- **来源（provider）能力自持**：自己判断"要不要续跑、注入什么、间隔多久"——例如
  `product/tools/packs/goal/goal_continuation.py` 注册 `GoalContinuationProvider`；
- **CLI / REPL 只问入口**（`request_continuation`）**并用通用注入实现**
  （`inject_continuation`）⇒ **不认识 goal**，也不为任何来源写特例分支；
- **注入恒走 user 通道**（`inject_persistent(level="user")` ⇒ user 前缀、system 零触碰、
  缓存稳定）；`replace_marker` 由 provider 给出 ⇒ 每轮**替换不堆叠**（通用入口只做机械替换）。

分层：本模块在**产品层**（`product/orch/`）——"回合间续跑"是产品语义（平台零约定）；
`orch/turn.py` 等平台模块不感知本模块。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Protocol


@dataclass(frozen=True)
class Continuation:
    """一次「回合间继续」的请求（**来源无关**的通用契约）。"""

    #: 来源标识（展示/审计用，如 `"goal"`）
    source: str
    #: 注入内容（走 user 前缀——具体文案由来源自己渲染）
    text: str
    #: 可见说明（CLI 打印用；缺省用 source）
    reason: str = ""
    #: 起下一回合前的等待秒数（0 = 不等待；节奏由来源决定）
    interval_s: float = 0.0
    #: 起下一回合时作为"用户输入"的文本（缺省由调用方兜底）
    user_input: str = ""
    #: 替换标记（每轮替换不堆叠的唯一判据；空 = 只追加一次、不替换）
    replace_marker: str = ""
    #: 是否把 `text` 注入持久段。goal 的块由 `goal_projection.reconcile`
    #: **唯一写入**，自动续跑只负责驱动下一回合 ⇒ goal 来源设 False。
    inject: bool = True
    #: 间隔期被 Ctrl+C 中断时由来源执行的自持动作（goal => paused + 终止块）；
    #: 通用入口不认识具体来源，只负责调用。
    on_interrupt: Callable[[], None] | None = None


class ContinuationProvider(Protocol):
    """续跑来源契约（**能力自持**：判断与渲染都在来源自己的模块里）。"""

    def next_continuation(self, *, work_dir: str, context: Any, session_id: str = "",
                          cost_total: float | None = None,
                          inject_messages: dict | None = None,
                          ) -> Continuation | None:
        """返回本次续跑请求；`None` = 本来源当前不需要续跑。

        `cost_total`：**会话累计成本**快照（**中性透传**——来源若需按成本记账/判定
        可用它，例如 goal 的"续跑即记一轮"）；缺省 `None` = 调用方无该信息。
        `session_id`：本次续跑所属会话（来源若需会话级状态则据此解析）；空串 = 无。
        `inject_messages`：`[prompts].inject_messages` **生效表**（D2 2026-10-16）
        ——来源渲染注入文本时若含模型可见文案（如 goal 的目标段），据此覆盖；
        `None` = 未配置 ⇒ 来源用内置默认。**中性透传**：入口不解释它，
        也不自己读配置（真源是装配期解析结果，由面侧显式传入）。
        """
        ...

    def on_user_activity(self, *, work_dir: str, context: Any,
                         session_id: str = "",
                         cost_total: float | None = None,
                         reason: str = "") -> str:
        """用户新输入/命令/待办出现时的来源钩子（可选实现）。

        通用入口只负责询问；来源自行决定暂停等自持动作并返回可见提示。
        B7：goal 在 auto_continue 模式下收到该钩子 ⇒ paused，不自动 resume。
        """
        ...


_PROVIDERS: dict[str, ContinuationProvider] = {}


def register_provider(name: str, provider: ContinuationProvider) -> None:
    """注册续跑来源（**幂等**——同名覆盖；由**能力面自己的注册函数**调用）。

    为什么注册点在这里而不是让 CLI 认识各来源：这样"新来源"只需实现契约 + 注册，
    CLI/REPL 零改动 ⇒ 不为某个功能单开实现（用户裁定的核心）。
    """
    if name:
        _PROVIDERS[str(name)] = provider


def unregister_provider(name: str) -> bool:
    """注销来源（能力面关闭/总闸关时对称清理——避免"来源在、能力不在"的悬空面）。"""
    return _PROVIDERS.pop(str(name), None) is not None


def providers() -> list[str]:
    """已注册来源名（展示/诊断用；不含来源内部状态）。"""
    return sorted(_PROVIDERS)


def request_continuation(*, work_dir: str, context: Any, session_id: str = "",
                         cost_total: float | None = None,
                         inject_messages: dict | None = None) -> Continuation | None:
    """**询问各来源**：首个返回非 `None` 的即本次续跑请求（无 ⇒ `None`）。

    为什么"首个即胜"：续跑是**单线**动作（一次只起一个回合）；多来源同时请求时按注册名
    排序决定（同名覆盖 ⇒ 顺序可控），不做"合并多来源"的隐式行为。
    来源内部异常**冒泡**（fail-visible——不静默吞掉，避免"续跑莫名不生效"）。
    `cost_total` 原样透传给来源（中性信息；来源自己决定怎么用）。
    `session_id`：本次续跑**属于哪个会话**（调用方知道；来源若需会话级状态则据此解析
    ——如 goal 的"当前目标"。空串 ⇒ 来源按"无会话上下文"处理）。
    `inject_messages`：注入文案生效表（D2 2026-10-16）——**原样透传**给来源
    （来源渲染模型可见文案时据此覆盖；本入口不解释、不读配置）。
    """
    for name in sorted(_PROVIDERS):
        got = _PROVIDERS[name].next_continuation(
            work_dir=work_dir, context=context, session_id=session_id,
            cost_total=cost_total, inject_messages=inject_messages)
        if got is not None:
            return got
    return None


def notify_user_activity(*, work_dir: str, context: Any, session_id: str = "",
                         cost_total: float | None = None,
                         reason: str = "") -> list[str]:
    """通知各来源“用户有新输入/命令/待办”（通用入口，不解释具体来源）。

    返回可见提示列表；来源异常转成一条提示，不阻断用户输入处理。
    """
    notices: list[str] = []
    for name in sorted(_PROVIDERS):
        hook = getattr(_PROVIDERS[name], "on_user_activity", None)
        if not callable(hook):
            continue
        try:
            msg = hook(work_dir=work_dir, context=context,
                       session_id=session_id, cost_total=cost_total,
                       reason=reason)
        except Exception as exc:                                 # noqa: BLE001
            notices.append(f"[提示] 续跑来源 {name} 处理用户输入失败："
                           f"{type(exc).__name__}: {exc}")
            continue
        if msg:
            notices.append(str(msg))
    return notices


def next_turn_input(*, work_dir: str, context: Any, session_id: str = "",
                    cost_total: float | None = None,
                    interval_wait: bool = True,
                    on_notice: Callable[[str], None] | None = None,
                    inject_messages: dict | None = None) -> str | None:
    """**回合间续跑的通用驱动件**（2026-10-13——单源）。

    做四件事（**不认识任何具体来源**——goal 等来源自持判断与渲染）：

    1. **问入口**：`request_continuation`（首个返回非 None 的来源即胜）；
    2. **按来源给的节奏等待**（`interval_wait=True` 时；`interval_s` 秒，可见提示
       经 `on_notice`，等待期 Ctrl+C ⇒ 调用来源 `on_interrupt` 并返回 `None`）；
    3. **可选注入**：`inject_continuation`（`inject=False` 的来源由
       `goal_projection.reconcile` 唯一写入目标块；不产生第二份 active 块）；
    4. **返回**来源给的"用户输入"文本（调用方据此**起下一回合**）。

    Args:
        work_dir / context / session_id / cost_total: 透传给来源（见 `request_continuation`）
        interval_wait: 是否执行"节奏等待"。交互面（CLI REPL）为 `True`（可见节奏 +
            可中断）；**服务面为 `False`**——它的"下一次驱动"本身就是间隔，
            在回合处理内 sleep 只会拖长调用方的等待。
        on_notice: 展示回调（节奏提示 + 注入内容文本）；None = 静默。
        inject_messages: 注入文案生效表（D2 2026-10-16——`[prompts].inject_messages`
            解析结果）。**中性透传**给来源（见 `request_continuation`）；由面侧
            从装配产物取（`getattr(components, "inject_messages", None)`），
            本入口**不读配置**（真源唯一）。

    Returns:
        下一回合的输入文本；`None` = 本次不续跑（无来源请求 / 等待被中断 / 来源异常）。
    """
    import time as _time

    try:
        cont = request_continuation(work_dir=work_dir, context=context,
                                    session_id=session_id, cost_total=cost_total,
                                    inject_messages=inject_messages)
    except Exception as exc:                                     # noqa: BLE001
        if on_notice is not None:
            on_notice(f"[提示] 续跑来源异常，已跳过本次续跑："
                      f"{type(exc).__name__}: {exc}")
        return None
    if cont is None:
        return None
    if interval_wait and cont.interval_s and cont.interval_s > 0:
        if on_notice is not None:
            on_notice(f"⏱ {cont.reason or cont.source}：{cont.interval_s:g}s 后继续"
                      f"（Ctrl+C 暂停当前续跑）")
        try:
            _time.sleep(float(cont.interval_s))
        except KeyboardInterrupt:
            # 间隔期是**真实暂停点**：来源自持暂停动作（goal => paused +
            # 终止块），通用入口只调用回调、不认识 goal。
            note = "（已中断续跑——回到等待输入）"
            cb = getattr(cont, "on_interrupt", None)
            if callable(cb):
                try:
                    cb()
                    note = "（已中断续跑——目标已暂停）"
                except Exception as exc:                         # noqa: BLE001
                    note = f"（已中断续跑；暂停动作失败：{type(exc).__name__}: {exc}）"
            if on_notice is not None:
                on_notice(note)
            return None
    inject_continuation(context, cont)
    if on_notice is not None and cont.text:
        on_notice(str(cont.text))
    return cont.user_input or "（继续）"


def inject_continuation(context: Any, cont: Continuation) -> None:
    """把续跑内容注入会话上下文（**通用实现——手动/自动共用同一条路径**）。

    - 有 `replace_marker` ⇒ 先按标记移除旧段（每轮替换、不堆叠），再注入；
    - 无标记 ⇒ 直接注入（追加）。
    注入级别恒为 `user`（用户通道语义 + 缓存稳定：system 字节零触碰）。

    **来源标记**（2026-10-14 用户裁定统一）：注入文本经
    `system_notice.wrap("continuation", …)` —— 续跑同样走 user 通道，模型必须能
    区分"系统下发的续跑"与用户发言（否则可能把它当成用户的新要求 ⇒ 认知偏差）。
    """
    text = str(cont.text or "")
    if cont.inject and text:
        marker = str(cont.replace_marker or "")
        if marker:
            context.remove_persistent(lambda t: marker in str(t))
        from deeparche.product.orch.system_notice import wrap

        context.inject_persistent(wrap("continuation", text), level="user")
    # 2026-10-17（存储 role 体系）：**续跑发生**进转录（用户可见、模型不可见）。
    # 记的是**事件**而非注入文本——注入是持久前缀、每轮**替换不堆叠**
    # （`replace_marker`）⇒ 逐轮记文本会得到 N 条几乎相同的记录（刷屏）。
    # 价值：审计能回答"**为什么有一轮没有我输入**"——自主行为最该可审计。
    # `inject=False` 的来源（goal 投影已由 goal_projection 写入）仍需审计。
    from deeparche.product.orch.internal_events import queue

    queue("continuation", f"续跑触发（来源: {cont.source or 'unknown'}）",
          source=str(cont.source or ""), reason=str(cont.reason or ""))


__all__ = [
    "Continuation", "ContinuationProvider",
    "register_provider", "unregister_provider", "providers",
    "request_continuation", "notify_user_activity", "inject_continuation",
    "next_turn_input",
]
