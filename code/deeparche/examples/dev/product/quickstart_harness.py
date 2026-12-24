"""
Quickstart：渠道/宿主控制器（product.harness——唯一渠道公共 PyAPI）

分工：
- 服务/WebUI/批处理面 → `product.api.ProductRuntime`（见 quickstart_headless.py）；
- 渠道/CLI/宿主控制器 → `deeparche.product.harness`（本示例）。

本示例只经 `deeparche.product.harness` 公共面演示句柄生命周期：

    HarnessService(work_dir, runtime_factory=...)
    session.create() / session.resume(SessionRef) / session.open(SessionRef)
    turn.run(..., on_event=...)          # DisplayEvent 回调（增量渲染通道）
    command.execute(handle, "/sessions") # 同一命令注册表/审计
    session.close(handle)                # 释放 writer lease + 关闭 runtime

说明：
- 临时 work_dir + 临时 HOME：不读/写真实 `~/.deeparche`，无网络（Mock-safe）；
- `runtime_factory` 注入 `ProductRuntime` + `MockLLM`（必要支持面）；
  生产把 factory 换成真实 runtime 构造即可；缺省 factory 也走同一
  `ProductRuntime` 单源（见 CONTRACT.md §产品·harness）；
- 会话/队列/审批/命令仍是同一 `ProductRuntime` 单源：本示例不建第二
  session/queue；
- `HarnessService` 是进程生命周期 facade（公共面没有 `service.close`）：
  每个 `SessionHandle` 用 `session.close` 释放，流/驱动器各自 `close()`。

运行方式：
    python code/deeparche/examples/dev/product/quickstart_harness.py
"""

import os
import sys
import tempfile
from pathlib import Path

try:
    sys.stdout.reconfigure(errors="replace")
    sys.stderr.reconfigure(errors="replace")
except (AttributeError, ValueError):
    pass

from deeparche.core.types import StreamEvent as SE, Usage
from deeparche.product.api import ProductRuntime  # 仅用于 runtime_factory 注入
from deeparche.product.harness import (
    HarnessService,
    SessionHandle,
    SessionRef,
)

_FAKE_TOML = """\
[providers.mock]
name = "Mock"
base_url = "https://mock.local"
api_key = "${MOCK_KEY}"
protocol = "compatible"
models = ["mock-model"]
default_model = "mock-model"

# 演示路径不触发自动标题的额外模型调用（零 API/零网络）。
[model_calls.title]
enabled = false
"""


class MockLLM:
    """演示替身（无 Key 路径——事件与真实一致）。"""

    def stream(self, messages, tools=None, capabilities=None):
        yield SE(type="text", delta="（harness 演示）渠道控制器生命周期已跑通。")
        yield SE(type="done", usage=Usage(input_tokens=48, output_tokens=12))

    def complete(self, messages, tools=None, capabilities=None):
        return ("（harness 演示）", None, None, None, None)


def make_runtime(ref: SessionRef, *, restore: bool) -> ProductRuntime:
    """`HarnessService(runtime_factory=...)` 注入缝。

    harness 只消费"已初始化 runtime"：factory 收到稳定 `SessionRef` 与
    open/resume 意图（`restore`），据此构造/配置 runtime——不复制产品恢复逻辑。
    """
    return ProductRuntime(
        provider="mock",
        llm=MockLLM(),
        work_dir=ref.work_dir,
        session_id=ref.session_id or None,
        restore_product_state=bool(restore),
        load_env=False,
        sandbox_mode="passthrough",
    )


def render_event(ev) -> None:
    """消费一个 DisplayEvent（任意前端按自己的方式渲染）。"""
    kind = getattr(ev, "type", "")
    if kind == "text":
        print(f"  [text] {ev.delta or ''}")
    elif kind == "tool_call":
        print(f"  [tool] {ev.tool_name}({ev.tool_arguments})")
    elif kind in ("warn", "error"):
        print(f"  [{kind}] {ev.delta}")


def emit(text: str, level: str = "info") -> None:
    """命令反馈通道（任意：日志/SSE/WebSocket——此处打印）。"""
    print(f"  [{level}] {text}")


def run_turn(service: HarnessService, handle: SessionHandle,
             label: str) -> None:
    """同一 driver 入口：turn.run（on_event 透传 DisplayEvent）。"""
    events: list[str] = []

    def on_event(ev) -> None:
        events.append(str(getattr(ev, "type", "")))
        render_event(ev)

    result = service.turn.run(
        handle, "用一句话说明这个渠道控制器能做什么。", on_event=on_event)
    print(f"  {label} 最终内容: {result.final_content}")
    print(f"  {label} DisplayEvent 序列: {events}")
    status = service.turn.status(handle)
    depth = status.pending.page.depth if status.pending is not None else 0
    print(f"  {label} 队列状态: depth={depth} "
          f"in_flight={status.in_flight} driver={status.driver}")


def main() -> None:
    work = Path(tempfile.mkdtemp(prefix="quickstart_harness_"))
    home = Path(tempfile.mkdtemp(prefix="quickstart_harness_home_"))
    (work / ".deeparche").mkdir(parents=True, exist_ok=True)
    (work / ".deeparche" / "deeparche.toml").write_text(
        _FAKE_TOML, encoding="utf-8")
    os.environ.setdefault("MOCK_KEY", "mock")

    # 用户级配置隔离：示例不读/写真实 ~/.deeparche（临时 HOME）。
    saved = {key: os.environ.get(key)
             for key in ("HOME", "USERPROFILE", "APPDATA")}
    for key in saved:
        os.environ[key] = str(home)
    try:
        service = HarnessService(str(work), runtime_factory=make_runtime)

        # ---------- 1. create：只建内存 pending（首次 turn 才物化） ----------
        print("[1] session.create() —— 内部生成 session_id，controller 句柄")
        handle = service.session.create()
        print(f"    session_ref={handle.session_ref}")
        print(f"    attachment={handle.attachment.attachment_id} "
              f"role={handle.attachment.role} owner={handle.owner_id} "
              f"created={handle.created}")

        # ---------- 2. turn.run + on_event ----------
        print("\n[2] turn.run(handle, ..., on_event=...)")
        run_turn(service, handle, "create")

        # ---------- 3. command.execute（同一命令注册表/审计单源） ----------
        print("\n[3] command.execute(handle, \"/sessions\")")
        outcome = service.command.execute(handle, "/sessions", emit=emit)
        print(f"    ok={outcome.ok} status={outcome.status} "
              f"outputs={len(outcome.output)} "
              f"last_result={outcome.last_command_result}")

        # ---------- 4. resume：应用 checkpoint 配置快照 ----------
        sid = handle.session_ref.session_id
        service.session.close(handle)
        print(f"\n[4] session.close → session.resume({sid!r})")
        resumed = service.session.resume(SessionRef(str(work), sid))
        info = service.session.restore_info(resumed)
        print(f"    resume: source={info.source} restored={info.restored} "
              f"provider={info.active_provider}/{info.active_model}")
        run_turn(service, resumed, "resume")
        service.session.close(resumed)

        # ---------- 5. open：打开既有会话但不应用产品恢复语义 ----------
        print(f"\n[5] session.open({sid!r}) —— 不应用产品配置恢复")
        opened = service.session.open(SessionRef(str(work), sid))
        info2 = service.session.restore_info(opened)
        print(f"    open: source={info2.source} restored={info2.restored} "
              f"skipped={info2.restore_skipped_reason}")
        service.session.close(opened)

        # ---------- 6. 生命周期收口 ----------
        # HarnessService 没有 service.close（进程生命周期 facade）；
        # 每个 SessionHandle 必须 session.close 释放 writer lease；
        # turn.stream/drive 的流对象各自 close()（本示例未启动长流）。
        print("\n[6] 关闭完成：handle → session.close；service 随进程结束")
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    print("\n完成：渠道/宿主控制器只依赖 deeparche.product.harness 公共面。")
    print("生产要点：runtime_factory 换成真实 runtime；同一工作区/会话不建"
          "第二队列或审批总线；句柄关闭用 session.close。")


if __name__ == "__main__":
    main()
