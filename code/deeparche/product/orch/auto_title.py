"""会话自动命名（S2 2026-09-23——通道 C `title` Spec；2026-10-13 接线根治）。

目标：解决「会话列表只有 id」——首条消息后自动命名，**CLI/服务面/各展示层一致受益**
（命名落 `SessionStore.name`——各端列表读同一字段）。

**触发（硬门禁——S0 决策，勿偏离）**：
- **仅**「该会话首条用户消息」成功处理后触发 **一次**；
- 已有 name（含 `/name` 手动）→ **跳过**（不调用、不覆盖——手动永不被自动覆盖）；
- 之后任何轮次**禁止**再自动改名（`session.checkpoint["title_attempted"]` 标记）；
- 并发/重放/恢复会话不重复触发（进程内锁 + 标记先写 + 用户消息计数 + 名存在判定）。

**接线（2026-10-13 根治——用户报障"CLI 下自动命名失效"）**：
本模块**不再**由各展示面各自调用，改为**装配注入**到平台回合函数：

```
assembly.py  →  BuildConfig.after_turn = make_after_turn(model_calls)
                ↓（build_agent 带进 AgentComponents）
orch/turn.run_turn  →  回合收尾后调用 after_turn(session=…, messages_log=…,
                                                session_id=…, session_mgr=…)
```

⇒ 凡经 `run_turn` 的面（**CLI 交互 / `--task` / `--exec` / 服务面**）**自动具备**。
此前只有服务面（`product/api/runtime.py`）显式调用一次，CLI 三条回合路径**全漏**
⇒ 功能在 CLI **完全失效**（而单测只覆盖本模块的判定逻辑，测不出"根本没人调它"）。
这是本项目反复踩过的**接线漂移**类（见 `.tasks/EXPERIENCE/多前端接线同源检查-20260913.md`）
⇒ 根治方式是"接到所有面共用的函数上"，而不是"每个面都记得调一次"。

**输入**：首条用户文本（截断）+ 首条助手**文本**摘要（截断）——**禁止**密钥/
工具结果堆入（只取 content 字段）。

**输出**：`{"title": "…"}`（通道 C 强制 JSON）→ 规范化（单行/去包裹引号/限长）；
非法/超长 → 空 → **不改名**（fallback=""——保持 id/旧名）。

**成本**：通道 C 独立行（`SystemModelCallService.cost_lines()["title"]`——不并入
主会话成本串）。

**开关**：通道 C `[model_calls.title]`（默认开——配置即开关）；原 CLI
`--auto-title` 参数已删除（C4 2026-09-24）——不再走平台旧路径
`orch/title.py`（该模块保留给子代理命名）。
"""

from __future__ import annotations

import atexit
import re
import threading
import warnings
from typing import Any, Callable

from deeparche.core.context import (
    BackgroundOperationToken,
    SessionMutationBusy,
    SessionWriteFenced,
)

TITLE_SPEC = "title"
#: 后台派生归属（PLAN-000455 T2）：token owner 与事件 background_owner 同源。
TITLE_OWNER = "model_calls.title"
TITLE_MAX_CHARS = 48        # 输出长度上限（超长 → 截断规范化；2026-10-19：24→48）
TITLE_INPUT_MAX = 500       # 首条用户文本截断
SUMMARY_MAX = 200           # 助手摘要截断

# 进程内触发锁（并发保护——跨进程由标记 + 名存在判定兜底）
_SCHEDULE_LOCK = threading.Lock()

#: 待完成的命名线程（**进程退出前有界等待**——见 `_flush_pending_titles`）
_PENDING: list[threading.Thread] = []
#: 退出等待上限（秒）：单回合面（`--task`/`--exec`）跑完即退出，守护线程会被直接
#: 杀掉 ⇒ 标题永远写不进库（2026-10-13 实测：`--task` 新建会话 `name=''`）。
#: 有界：只在**确实有命名在飞**时才等（无命名则零成本），且最多等这么久。
EXIT_JOIN_TIMEOUT_S = 5.0


def _flush_pending_titles() -> None:
    """进程退出前**有界等待**未完成的命名（覆盖"单回合即退出"的面）。

    为什么需要：命名走 `daemon=True` 线程（不阻塞交互）——但 `--task`/`--exec`
    这类**单回合**面在回合结束后立刻退出，守护线程被解释器直接杀掉 ⇒ 标题请求
    有去无回、会话永远只有 id。**单源修法**（不做逐面接线）：在本模块注册退出钩子
    ⇒ 凡用到本功能的面自动受益。
    成本边界：无待完成线程 ⇒ 零等待；有 ⇒ 最多 `EXIT_JOIN_TIMEOUT_S` 秒。

    **退出钩子不得因异常而崩**（2026-10-17）：用户在**退出阶段再按 Ctrl+C** 会让
    `join()` 内部的 `lock.acquire()` 抛 `KeyboardInterrupt`（`BaseException`，不被
    `except Exception` 拦）⇒ CPython 打印
    `Exception ignored in atexit callback: <function _flush_pending_titles …>` +
    一段 traceback（**噪音**），且**后续待命名线程不再被等待**（标题更可能丢）。
    中断即**放弃等待**——有界语义不变（本来最多等 `EXIT_JOIN_TIMEOUT_S`）。
    """
    for t in list(_PENDING):
        if t.is_alive():
            try:
                t.join(EXIT_JOIN_TIMEOUT_S)
            except BaseException:              # noqa: BLE001 —— 含 Ctrl+C
                break
    _PENDING.clear()


atexit.register(_flush_pending_titles)


def normalize_title(raw: Any) -> str:
    """标题规范化（`{"title": …}` → 单行/去包裹引号/限长；非法 → ""）。"""
    if isinstance(raw, dict):
        raw = raw.get("title")
    text = str(raw or "").strip()
    if not text:
        return ""
    text = re.sub(r"\s+", " ", text).strip()          # 单行（去换行/多空白）
    text = text.strip("\"'“”‘’《》〈〉")               # 去包裹引号/书名号
    if len(text) > TITLE_MAX_CHARS:
        text = text[:TITLE_MAX_CHARS].rstrip()        # 超长 → 截断（可读优先）
    return text


def _user_messages(messages_log: Any) -> list[dict]:
    """**真人**用户消息（2026-10-17：排除系统通知）。

    通知存 `role=user` + `kind`（模型必须可见 ⇒ role 不能改）——它不是发言。
    此前通知计入 ⇒ `len(users) != 1` ⇒ **自动命名永不触发**。
    """
    return [m for m in (messages_log or [])
            if isinstance(m, dict) and m.get("role") == "user"
            and not m.get("kind")]


def _first_assistant_text(messages_log: Any) -> str:
    for m in (messages_log or []):
        if not isinstance(m, dict) or m.get("role") != "assistant":
            continue
        content = m.get("content")
        if isinstance(content, str) and content.strip():
            return content
    return ""


def session_name(*, session_mgr: Any, session_id: str, session: Any = None) -> str:
    """会话名（**存储为真源**——运行时 session 对象可能未同步 meta.name）。

    手动 `/name` 与自动命名都落 SessionStore；判定/竞态兜底一律读存储。
    读存储失败 ⇒ 退回内存 `session.name`（仍保守——不因此误判"无名"而覆盖手动名）。
    """
    sid = str(session_id or "")
    if sid and session_mgr is not None:
        try:
            loader = getattr(session_mgr, "load_window", None)
            if not callable(loader):
                raise TypeError(
                    "SessionStore 必须实现 load_window(session_id)")
            data = loader(sid) or {}
            try:
                meta = data.get("meta") if isinstance(data, dict) else None
                name = str(getattr(meta, "name", "") or "").strip()
                if name:
                    return name
            finally:
                archive = (data.get("event_archive")
                           if isinstance(data, dict) else None)
                if archive is not None:
                    try:
                        archive.close()
                    except Exception:      # noqa: BLE001 —— 读名失败不阻断
                        pass
        except Exception:  # noqa: BLE001 —— 读存储失败退回内存值（仍保守）
            pass
    return str(getattr(session, "name", "") or "").strip()


def should_attempt(*, session: Any, session_mgr: Any, session_id: str,
                   messages_log: Any) -> tuple[bool, str]:
    """触发判定（返回 (是否触发, 原因)——原因用于诊断与测试断言）。"""
    if session is None:
        return False, "no_session"
    checkpoint = getattr(session, "checkpoint", None)
    if not isinstance(checkpoint, dict):
        return False, "no_checkpoint"
    if checkpoint.get("title_attempted"):
        return False, "already_attempted"
    users = _user_messages(messages_log)
    if len(users) != 1:
        return False, f"not_first_user_message({len(users)})"
    if session_name(session_mgr=session_mgr, session_id=session_id, session=session):
        checkpoint["title_attempted"] = True      # 已有名（含手动）→ 跳过并标记
        return False, "already_named"
    return True, "first_user_message"


def _title_inputs(messages_log: Any) -> tuple[str, str]:
    users = _user_messages(messages_log)
    first = str(users[0].get("content") or "") if users else ""
    return (first[:TITLE_INPUT_MAX],
            _first_assistant_text(messages_log)[:SUMMARY_MAX])


def maybe_schedule_title(*, session: Any, session_mgr: Any, session_id: str,
                         messages_log: Any, model_calls: Any = None,
                         context: Any = None) -> bool:
    """触发判定 + 标记 + **异步**生成（回合收尾后调用——**唯一触发实现**）。

    PLAN-000455 T2（D2）：`title_attempted` 置位后、启动线程前**取得**
    `BackgroundOperationToken`；取得失败（active session mutation fence）
    或拿不到 token（无 Context）⇒ title best-effort 丢弃：不启动线程、
    不重试，`title_attempted` 保持 true，用户仍可 `/name`。

    Returns:
        是否已排入生成（False = 未触发/被 fence 丢弃——原因见 `should_attempt`）
    """
    try:
        ok, _reason = should_attempt(session=session, session_mgr=session_mgr,
                                     session_id=session_id,
                                     messages_log=messages_log)
    except Exception as exc:  # noqa: BLE001 —— 命名失败绝不影响回合
        warnings.warn(f"[model_calls.title] 触发判定异常（跳过命名）: "
                      f"{type(exc).__name__}: {exc}", RuntimeWarning, stacklevel=2)
        return False
    if not ok:
        return False
    with _SCHEDULE_LOCK:
        # 双检（并发：两个线程同时进入——标记先写，后到者见 already_attempted）
        ok, _reason = should_attempt(session=session, session_mgr=session_mgr,
                                     session_id=session_id,
                                     messages_log=messages_log)
        if not ok:
            return False
        session.checkpoint["title_attempted"] = True
    # D2：标记先写，再取得后台 token。无 Context/active fence ⇒ 丢弃
    # （不排队、不等待；token 失败不让主回合感知）。
    acquire = getattr(context, "acquire_background_token", None)
    if not callable(acquire):
        return False
    try:
        token = acquire(TITLE_OWNER)
    except SessionMutationBusy:
        return False
    first_text, summary = _title_inputs(messages_log)
    _thread = threading.Thread(target=_generate_title_bg,
                               args=(model_calls, session_mgr, session_id,
                                     first_text, summary, context),
                               kwargs={"background_token": token},
                               name="auto-title", daemon=True)
    _PENDING.append(_thread)
    _thread.start()
    return True


def make_after_turn(model_calls: Any) -> Callable[..., None]:
    """**装配注入工厂**：返回平台 `BuildConfig.after_turn` 用的回调。

    由 `product/orch/assembly.py` 注入 ⇒ `orch/turn.run_turn` 在回合收尾后调用
    ⇒ **所有经 `run_turn` 的展示面自动具备**（不再各面自己调——那正是本功能
    2026-10-13 在 CLI 失效的原因）。
    """
    def _after_turn(*, session: Any, messages_log: Any, session_id: str,
                    session_mgr: Any, context: Any = None) -> None:
        # Phase B：先把事件派生 transcript 同步到展示缓存（单一写者=事件），
        # 再判定/生成标题（标题输入不再是独立消息流）。
        if context is not None and isinstance(messages_log, list):
            try:
                from deeparche.product.orch.transcript_view import (
                    refresh_messages_log)
                refresh_messages_log(context, messages_log)
            except Exception as exc:                         # noqa: BLE001
                warnings.warn(f"[transcript] 回合末刷新失败: {exc}",
                              RuntimeWarning, stacklevel=2)
        maybe_schedule_title(session=session, session_mgr=session_mgr,
                             session_id=session_id, messages_log=messages_log,
                             model_calls=model_calls, context=context)
    return _after_turn


def _generate_title_bg(model_calls: Any, session_mgr: Any, session_id: str,
                       first_text: str, summary: str,
                       context: Any = None, *,
                       background_token: BackgroundOperationToken) -> None:
    """后台生成（失败 → 不改名；可见告警由通道 C 落）。

    PLAN-000455 T2：`background_token` 贯穿 sidecall 的
    sys_request/sys_model_result（model_calls）与 sys_internal title；
    D3 在 `set_name` 前校验 token——token 失效 ⇒ 不 set_name、不 append、
    不 queue（任一步 SessionWriteFenced ⇒ 按 D2 丢弃，不重试）。
    """
    try:
        if model_calls is None:
            return
        if not model_calls.is_enabled(TITLE_SPEC):
            return
        value = model_calls.invoke(TITLE_SPEC, first_user_message=first_text,
                                   assistant_summary=summary,
                                   background_token=background_token)
        title = normalize_title(value)
        if not title:
            return                                  # fallback 空 → 保持 id/旧名
        sid = str(session_id or "")
        if not sid or session_mgr is None:
            return
        # 手动优先（竞态兜底：生成期间用户 /name → 不覆盖）
        if session_name(session_mgr=session_mgr, session_id=sid):
            return
        # D3：set_name 也是后台副作用——写入名称前必须校验 token；
        # stale ⇒ 不 set_name、不 append、不 queue（不重试）。
        validate = getattr(context, "validate_background_token", None)
        if not callable(validate) or not validate(background_token):
            return
        if session_mgr.set_name(sid, title):
            # 2026-10-17（用户裁定）：命名结果**给用户看、模型不可见** ⇒ 经
            # **内部事件通道**排队（回合边界统一落盘 + 展示）。此前用
            # `warnings.warn(..., stacklevel=2)` 播报**成功**：本函数在**后台
            # daemon 线程** ⇒ stderr 打 RuntimeWarning + **线程栈行**
            # （`threading.py self._target(...)`）+ Python 引号（观感像出错），
            # 且**不落转录**（违反 P1：模型/系统侧发生的事用户须能看见）。
            # Phase B：生成点即落事件（唯一真源；critical=True 保证存活）。
            append = getattr(context, "append_control", None)
            if callable(append):
                try:
                    append("sys_internal",
                           {"kind": "title", "text": f"会话已命名：{title}",
                            "title": title}, critical=True,
                           background_token=background_token)
                except (SessionWriteFenced, SessionMutationBusy):
                    # pre-check 后仍被 fence：事件拒绝、名字可能已写
                    # （契约冻结的 best-effort 边界）⇒ 不重试/不回滚/不 queue。
                    return
            # 队列只作边界展示（persisted=True ⇒ 边界不再二次落事件）。
            from deeparche.product.orch.internal_events import queue

            queue("title", f"会话已命名：{title}", title=title,
                  persisted=True)
    except (SessionWriteFenced, SessionMutationBusy):
        # D2：sidecall 任一步被会话栅栏拒绝 ⇒ 丢弃 title（不重试、不 queue、
        # 不写旧 timeline；主回合不受影响）。
        return
    except Exception as exc:  # noqa: BLE001 —— 命名失败绝不影响会话
        warnings.warn(f"[model_calls.title] 命名失败（保持原 id/名）: "
                      f"{type(exc).__name__}: {exc}", RuntimeWarning, stacklevel=2)
