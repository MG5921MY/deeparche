#!/usr/bin/env python3
"""F8/S2 后台声明式取消测试（2026-09-19）。

协议（core/tools.py）：
    ToolDef.cancel_factory(args) -> CancelSlot（可调用=取消）
    submit 时求值 → 作 BackgroundRunner 级联回调；执行期经
    bind_cancel_slot 协作交换（contextvar 槽——工具取槽 bind 终止器）。

覆盖：
1. CancelSlot 语义（bind/调用/unbind/幂等/异常吞没）；
2. loop 后台接线：声明工具收到槽（cancel_callback 非空）；未声明不传
   （行为与先前一致）——含 factory 收到 args；
3. shell 真实进程：不取消持续运行 → 取槽取消 → 进程终止（时间证据）；
4. schema 不泄漏（list_schemas 无 cancel_factory/CancelSlot）。

运行：python tests/test_background_cancel.py
"""

import json
import sys
import tempfile
import threading
import time
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402,F401

from deeparche.core.background import BackgroundRunner  # noqa: E402
from deeparche.core.context import ContextManager  # noqa: E402
from deeparche.core.loop import AgentLoop  # noqa: E402
from deeparche.core.tools import (  # noqa: E402
    CancelSlot,
    ToolRegistry,
    bind_cancel_slot,
)
from deeparche.core.types import StreamEvent as SE  # noqa: E402


def test_cancel_slot_semantics():
    """CancelSlot：未绑定调用=no-op；绑定后触发终止器；unbind 复位；异常吞没。"""
    fired: list[int] = []
    slot = CancelSlot()
    slot()  # 未绑定——不应抛
    slot.bind(lambda: fired.append(1))
    slot()
    assert fired == [1], fired
    slot.unbind()
    slot()
    assert fired == [1], "unbind 后调用应 no-op"

    def _boom():
        raise RuntimeError("killer 失败")

    slot.bind(_boom)
    slot()  # best-effort——不应向上抛
    print("✅ CancelSlot 语义（幂等/no-op/unbind/异常吞没）")


def test_loop_bg_cancel_wiring():
    """loop 后台接线：声明→槽回调；未声明→None（行为不变）；factory 收 args。"""
    seen_args: list[dict] = []

    def _factory(args: dict):
        seen_args.append(dict(args))
        slot = CancelSlot()
        slot.bind(lambda: None)  # 立即绑定（本测试不需要真实资源）
        return slot

    reg = ToolRegistry()
    reg.add(name="bg_decl", description="声明取消的后台工具",
            parameters={"type": "object", "properties": {"x": {"type": "integer"}}},
            fn=lambda x=0: (time.sleep(0.3) or f"decl-{x}"),
            background=True, cancel_factory=_factory)
    reg.add(name="bg_plain", description="未声明取消的后台工具",
            parameters={"type": "object", "properties": {}},
            fn=lambda: (time.sleep(0.3) or "plain"), background=True)

    class _ScriptLLM:
        def __init__(self) -> None:
            self.turn = 0
            self.seen: list[str] = []

        def stream(self, messages, tools=None, capabilities=None):
            self.turn += 1
            self.seen.append(str(messages))
            if self.turn == 1:
                yield SE(type="tool_call", tool_call={
                    "id": "c1", "name": "bg_decl", "arguments": {"x": 7}})
                yield SE(type="tool_call", tool_call={
                    "id": "c2", "name": "bg_plain", "arguments": {}})
                yield SE(type="done")
            else:
                yield SE(type="text", delta="注入确认")
                yield SE(type="done")

    runner = BackgroundRunner()
    script_llm = _ScriptLLM()
    loop = AgentLoop(llm=script_llm, context=ContextManager(system_message="sys"),
                     tools=reg, background_runner=runner)
    events = list(loop.run_stream("启动"))
    assert any(e.type == "done" for e in events)
    assert seen_args == [{"x": 7}], f"factory 应收到本次调用参数: {seen_args}"

    tasks = [runner._tasks[f"bg-{i}"] for i in (1, 2)]
    assert isinstance(tasks[0].cancel_callback, CancelSlot), \
        "声明工具应获得槽作级联回调"
    assert tasks[1].cancel_callback is None, "未声明工具不应有级联回调（行为不变）"
    # 后台结果均已注入（0.3s 完成——未被误取消；注入为上下文消息——
    # 与 test_background 同判定面：模型末轮提示词）
    injected = script_llm.seen[-1]
    assert "decl-7" in injected and "plain" in injected, injected
    print("✅ loop 接线（声明→槽/未声明→None/factory 收参/真实完成注入）")


def test_shell_background_cancel_real():
    """shell 声明后：后台长命令→取槽取消→进程组终止（真实进程+时间证据）。"""
    from deeparche.builtin.shell_tool import register_shell_tool

    work = tempfile.mkdtemp(prefix="bg_cancel_")
    reg = ToolRegistry()
    register_shell_tool(reg, work_dir=work)
    td = reg.get("shell_execute")
    assert td.cancel_factory is not None, "shell 应声明 cancel_factory"

    # 长命令用脚本文件（避免 -c 内嵌引号经 pwsh/cmd 解析歧义）；路径无空格
    # ——不加引号（pwsh -Command 包装对外层引号有再解析——实测带引号 ParserError）
    sleep_py = Path(work) / "_bg_sleep.py"
    sleep_py.write_text("import time\ntime.sleep(30)\n", encoding="utf-8")
    sleep_cmd = f"{sys.executable} {sleep_py}"
    slot = td.cancel_factory({"command": sleep_cmd})
    task_fn = bind_cancel_slot(td.fn, slot)
    box: list = []
    t0 = time.time()
    th = threading.Thread(
        target=lambda: box.append(task_fn(command=sleep_cmd, timeout=60)))
    th.daemon = True
    th.start()
    time.sleep(1.5)  # 让进程组起来（Windows pwsh/cmd 包装 + 子 python）
    assert th.is_alive(), "未取消时应仍在运行（30s 睡眠）"
    slot()  # 取槽取消（工具已 bind 进程组终止器）
    th.join(timeout=20)
    elapsed = time.time() - t0
    assert not th.is_alive(), "取消后应终止（communicate 返回）"
    assert elapsed < 15, f"应在远小于 30s 内终止，实际 {elapsed:.1f}s"
    assert box, box
    result = box[0]
    assert isinstance(result, (str, dict)), result
    text = result if isinstance(result, str) else result.get("text", "")
    # 被终止 → 取消/错误路径（进程组终止而非超时）
    assert "Error" in text, f"应呈终止/错误结果: {text[:200]}"
    if isinstance(result, dict):
        assert result.get("error_code") == "TOOL_CANCELLED", result
    print(f"✅ shell 真实取消（{elapsed:.1f}s 终止——进程组终止路径）")


def test_schema_no_cancel_factory_leak():
    """协议守卫：cancel_factory 不进 list_schemas（tools JSON 零泄漏）。"""
    from deeparche.builtin.shell_tool import register_shell_tool

    reg = ToolRegistry()
    register_shell_tool(reg, work_dir=".")
    td = reg.get("shell_execute")
    assert td.cancel_factory is not None
    blob = json.dumps(reg.list_schemas(), ensure_ascii=False)
    assert "cancel_factory" not in blob, "cancel_factory 泄漏进 tools JSON"
    assert "CancelSlot" not in blob, "CancelSlot 泄漏进 tools JSON"
    assert set(td.parameters["properties"]) == {"command", "timeout", "reason"}
    print("✅ schema 零泄漏（list_schemas 仅 name/description/parameters）")


if __name__ == "__main__":
    tests = [
        test_cancel_slot_semantics,
        test_loop_bg_cancel_wiring,
        test_shell_background_cancel_real,
        test_schema_no_cancel_factory_leak,
    ]
    failed = 0
    for fn in tests:
        try:
            fn()
        except Exception as exc:
            failed += 1
            import traceback
            print(f"❌ {fn.__name__} 失败: {exc}")
            traceback.print_exc()
    if failed:
        print(f"\n后台声明式取消测试: {len(tests) - failed}/{len(tests)} 通过，"
              f"{failed} 失败")
        sys.exit(1)
    print(f"\n后台声明式取消测试全部通过 ✅（{len(tests)} 项）")
