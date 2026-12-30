"""编排运行时测试（A′4 2026-09-12 底座卓越）。

覆盖：
- SessionRuntime.open（新会话）/ run（消费 + 落盘 + 成本 sink 自动记账）
- 续接：open(session_id) 单源恢复（消息/system/checkpoint/成本）+ 恢复后
  继续运行（sink 随 rebuild 复制——记账不丢）
- run_agent_once 一行版
存储用内存 SessionStore（协议实现——显式注入，平台零约定）。
"""

import sys
import tempfile
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._test_bootstrap import setup_stdout  # 任务E单源


class MemoryStore:
    """事件真源测试存储（P4 复核选项 A）：包装真实 FileSessionStore。

    平台不再提供 save 兜底——测试后端也必须走 events.jsonl + save_index。
    """

    def __init__(self) -> None:
        import tempfile
        from pathlib import Path

        from deeparche.orch.session import FileSessionStore
        self._store = FileSessionStore(
            sessions_dir=Path(tempfile.mkdtemp(prefix="mem_store_")) / "sessions")
        self.sessions_dir = self._store.sessions_dir
        self.saved_index: list[tuple[str, dict]] = []

    def save_index(self, session_id: str, **kw) -> None:
        self.saved_index.append((session_id, dict(kw)))
        from deeparche.tests.support.context_fixture import prompt_spec_dict
        kw.setdefault("system_spec",
                      prompt_spec_dict(str(kw.get("system_prompt") or "")))
        self._store.save_index(session_id, **kw)

    def open_journal(self, session_id: str, *, read_only: bool = False,
                     lease=None):
        """存储端口（Phase 0.5）：包装层委托真实 File 后端。"""
        return self._store.open_journal(
            session_id, read_only=read_only, lease=lease)

    def load_window(self, session_id: str) -> dict | None:
        return self._store.load_window(session_id)

    def load_window_at(self, session_id: str, target_seq: int) -> dict | None:
        return self._store.load_window_at(session_id, target_seq)

    def recover_window(self, session_id: str) -> dict | None:
        return self._store.recover_window(session_id)

    def list_sessions(self) -> list:
        return self._store.list_sessions()

    def delete(self, session_id: str) -> bool:
        return self._store.delete(session_id)

    def set_name(self, session_id: str, name: str) -> bool:
        return self._store.set_name(session_id, name)

    def reserve_sid(self, session_id: str) -> bool:
        return self._store.reserve_sid(session_id)

    def acquire_writer(self, session_id: str, owner_id: str):
        return self._store.acquire_writer(session_id, owner_id)

    def release_writer(self, session_id: str, owner_id: str) -> None:
        return self._store.release_writer(session_id, owner_id)

    def writer_lease(self, session_id: str):
        return self._store.writer_lease(session_id)

    def close(self) -> None:
        self._store.close()


class ScriptLLM:
    """脚本 LLM：首调用工具（word_count），工具结果后出文本。"""

    def stream(self, messages, tools=None, capabilities=None):
        from deeparche.core.types import StreamEvent, Usage
        tool_seen = any(m.get("role") == "tool" for m in messages)
        if not tool_seen:
            yield StreamEvent(type="tool_call", tool_call={
                "id": "c1", "name": "word_count",
                "arguments": {"text": "agents need context tools loop"}})
        else:
            yield StreamEvent(type="text", delta="统计完成。")
        yield StreamEvent(type="done", usage=Usage(
            input_tokens=100, output_tokens=10, cache_read_tokens=40))

    def complete(self, *a, **k):
        return ("ok", None, None, None, None)


def make_components(work: str):
    """注入 mock 的完整组件（build_agent 一级注入——不触网）。"""
    from deeparche.core.tools import ToolRegistry
    from deeparche.orch.bootstrap import BuildConfig, build_agent

    def register_tools(registry: ToolRegistry) -> None:
        @registry.register(name="word_count", description="统计词数",
                           parameters={"type": "object", "properties": {
                               "text": {"type": "string"}}})
        def word_count(text: str) -> str:
            return f"word_count={len((text or '').split())}"

    return build_agent(BuildConfig(
        work_dir=work, api_key="", llm=ScriptLLM(),
        register_tools=register_tools, max_turns=4))


def test_runtime_run_and_persist():
    """打开→运行→落盘（消息 + 成本 sink 自动记账）。"""
    from deeparche.orch.runtime import SessionRuntime

    work = tempfile.mkdtemp(prefix="dach_rt_")
    store = MemoryStore()
    comp = make_components(work)
    rt = SessionRuntime.open(comp, store)
    result = rt.run("统计这句话的词数")
    assert result.final_content, "应有最终文本"
    sid = rt.session_id
    saved = store.load_window(sid)
    from deeparche.product.orch.transcript_view import messages_from_transcript
    assert saved and messages_from_transcript(saved["transcript"]), "会话应落盘"
    cost = saved.get("cost_data") or {}
    total = cost.get("total") or {}
    assert total.get("input_tokens", 0) > 0, f"sink 应自动记账: {total}"
    # 第二轮（同一实例）
    n_before = len(rt.messages_log)
    rt.run("再来一轮")
    assert len(rt.messages_log) > n_before, "多轮消息应累积"
    assert messages_from_transcript(store.load_window(sid)["transcript"]), "每轮均应落盘"
    print(f"✅ SessionRuntime：运行/多轮/落盘（成本 {total.get('input_tokens')} in）")


def test_runtime_resume_single_source():
    """续接：单源恢复（消息/system/checkpoint/成本）+ 恢复后继续运行。"""
    from deeparche.orch.runtime import SessionRuntime

    work = tempfile.mkdtemp(prefix="dach_rt2_")
    store = MemoryStore()
    comp = make_components(work)
    rt = SessionRuntime.open(comp, store)
    rt.run("第一次")
    sid = rt.session_id
    cost_before = comp.cost_tracker.total.input_tokens
    msgs_before = len(rt.messages_log)

    # 新组件（模拟新进程）载入：旧运行实例先按自己的 root owner 释放租约
    # （同会话同时仅一份运行——旧实例不释放则新实例取租约必须 busy）。
    store.release_writer(sid, rt.root_owner)
    comp2 = make_components(work)
    rt2 = SessionRuntime.open(comp2, store, sid)
    assert rt2.session_id == sid
    assert len(rt2.messages_log) == msgs_before, "消息应恢复"
    assert rt2.components.cost_tracker.total.input_tokens == cost_before, \
        "成本应原地恢复"
    assert rt2.components.loop._usage_sink is not None, \
        "rebuild 后 sink 应保留（记账不丢）"
    rt2.run("继续")
    assert comp2.cost_tracker.total.input_tokens > cost_before, \
        "恢复后继续运行应继续记账"
    print(f"✅ SessionRuntime 续接单源（恢复 {msgs_before} 条 + 成本 {cost_before} in）")


def test_run_agent_once():
    """一行版：打开 + 一轮（新建会话并入 store）。"""
    from deeparche.orch.runtime import run_agent_once

    work = tempfile.mkdtemp(prefix="dach_rt3_")
    store = MemoryStore()
    comp = make_components(work)
    result = run_agent_once("你好", components=comp, session_mgr=store)
    assert result.final_content
    assert store.saved_index, "run_agent_once 应落盘（save_index）"
    print("✅ run_agent_once：装配→运行→落盘→成本 一行完成")


def test_third_party_store_without_window_interfaces_fails_fast():
    """Phase A：第三方 SessionStore 缺 load_window/recover_window ⇒
    构造期 TypeError（无 recover/load 静默回退）。"""
    from types import SimpleNamespace
    from deeparche.orch.runtime import SessionRuntime

    class _NoWindow:
        def save_index(self, *a, **k):
            return None

        def load(self, *a, **k):
            raise AssertionError("不得回退到全量 load")

        def recover(self, *a, **k):
            raise AssertionError("不得回退到 recover")

    comp = SimpleNamespace(session=SimpleNamespace(session_id="s"))
    try:
        SessionRuntime(comp, _NoWindow(), session_id="s")
    except TypeError as exc:
        assert "load_window" in str(exc), exc
        print("✅ 第三方 store 缺 load_window/recover_window → fail-fast")
    else:
        raise AssertionError("缺窗口接口的 store 未被拒绝")
if __name__ == "__main__":
    tests = [
        test_runtime_run_and_persist,
        test_runtime_resume_single_source,
        test_run_agent_once,
        test_third_party_store_without_window_interfaces_fails_fast,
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
        print(f"\n运行时测试: {len(tests) - failed}/{len(tests)} 通过")
        sys.exit(1)
    print(f"\n运行时测试全部通过 ✅（{len(tests)} 项）")
