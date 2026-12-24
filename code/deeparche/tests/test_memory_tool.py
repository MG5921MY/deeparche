#!/usr/bin/env python3
"""memory 工具（会话记忆）行为测试——state-only（InMemory，默认不落盘）。

覆盖（PLAN-000483 / OUT-000821）：
- 工具 schema/description 固定（不随 limits/环境变化）；
- save（新建 uuid4 hex / 更新 revision+1 / 无 id 必须已存在 / type 缺省 fact）；
- read / forget（硬删除）/ search（ASCII + CJK bigram / 空 / 无命中 / score floor）；
- state_getter 会话切换隔离；getter 异常回退内存；
- 并发 save 用工具层锁包住 read-modify-write（无丢更新）；
- 状态损坏/写失败 fail-visible；不自动注入。

运行：python tests/test_memory_tool.py
"""

import os
import re
import sys
import threading

code_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, code_dir)
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402,F401

from deeparche.builtin.limits import ToolLimits  # noqa: E402
from deeparche.builtin.memory_tool import register_memory_tool  # noqa: E402
from deeparche.core.state import InMemoryStateStore  # noqa: E402
from deeparche.core.tools import ToolRegistry  # noqa: E402

_ID_RE = re.compile(r"已保存记忆: ([0-9a-f]{32}) （revision=1）")


def _tool(*, store=None, limits=None):
    reg = ToolRegistry()
    getter = (lambda: store) if store is not None else None
    register_memory_tool(reg, state_getter=getter, limits=limits)
    return reg.get("memory")


def _save(fn, **kwargs):
    text = fn(action="save", **kwargs)
    m = _ID_RE.search(text)
    assert m, text
    return m.group(1)


def test_schema_static_and_fixed():
    """schema/description 固定：不同 limits/注册实例完全一致。"""
    d1 = _tool(limits=ToolLimits())
    d2 = _tool(limits=ToolLimits(memory_search_limit=1, memory_snippet_chars=1))
    assert d1.description == d2.description, "工具描述必须固定"
    assert d1.parameters == d2.parameters, "工具 schema 必须固定"
    props = d1.parameters["properties"]
    assert set(props) == {"action", "query", "type", "limit", "id",
                          "title", "description", "body"}, props
    assert d1.parameters["required"] == []
    assert d1.read_only is False and d1.risk_level == "low"
    print("✅ memory schema/description 固定（参数集 + 无环境动态化）")


def test_save_read_update_and_state_shape():
    """新建 uuid4 hex / revision；更新 revision+1 且保留 created_at。"""
    store = InMemoryStateStore()
    fn = _tool(store=store).fn
    mid = _save(fn, title="标题", description="摘要", body="正文 alpha")
    assert re.fullmatch(r"[0-9a-f]{32}", mid), mid
    data = store.read("memory")
    entry = data["entries"][mid]
    assert entry["revision"] == 1 and entry["type"] == "fact", entry
    assert entry["source"] == "model" and data["seq"] == 1, data
    created = entry["created_at"]
    text = fn(action="read", id=mid)
    assert "正文 alpha" in text and "revision: 1" in text, text
    out = fn(action="save", id=mid, body="正文 beta")
    assert out == f"已更新记忆: {mid} （revision=2）", out
    entry = store.read("memory")["entries"][mid]
    assert entry["revision"] == 2 and entry["body"] == "正文 beta", entry
    assert entry["created_at"] == created and entry["title"] == "标题", entry
    assert store.read("memory")["seq"] == 1, "更新不得递增 seq"
    print("✅ memory save/read/update（uuid4 hex / revision+1 / created_at 保留）")


def test_save_id_rules_and_required_content():
    """无内容拒绝；有 id 但不存在拒绝（不静默新建）；非法 action 可见。"""
    store = InMemoryStateStore()
    fn = _tool(store=store).fn
    assert "错误" in fn(action="save")
    assert ("错误: 记忆不存在: missing （新条目请省略 id）"
            == fn(action="save", id="missing", body="x"))
    assert store.read("memory") is None, "拒绝路径不得写状态"
    assert "非法操作" in fn(action="bogus")
    print("✅ memory save 内容/id 规则 + 非法 action（可见错误、零写入）")


def test_type_normalized_and_filtered():
    """type 小写自由字符串（缺省 fact）；search 可按 type 过滤。"""
    fn = _tool().fn
    mid_fact = _save(fn, body="alpha fact body")
    mid_dec = _save(fn, type="Decision", body="alpha decision body")
    data = fn(action="read", id=mid_dec)
    assert "type: decision" in data, data
    out_fact = fn(action="search", query="alpha", type="fact")
    assert mid_fact in out_fact and mid_dec not in out_fact, out_fact
    out_dec = fn(action="search", query="alpha", type="decision")
    assert mid_dec in out_dec and mid_fact not in out_dec, out_dec
    # 仅改 type 也是合法更新（仍需 revision+1）
    out = fn(action="save", id=mid_fact, type="Note")
    assert out == f"已更新记忆: {mid_fact} （revision=2）", out
    assert "type: note" in fn(action="read", id=mid_fact)
    print("✅ memory type 归一（小写/缺省 fact）+ search 类型过滤")


def test_search_ascii_cjk_empty_and_no_hit():
    """search：ASCII / CJK bigram / 空 query / 无命中 / 空记忆。"""
    fn = _tool().fn
    assert "记忆为空" in fn(action="search", query="alpha")
    assert "错误" in fn(action="search", query="  ")
    mid = _save(fn, title="路径校验", body="教训：路径要校验")
    assert mid not in fn(action="search", query="path-check"), "英文查询不应命中中文"
    assert mid in fn(action="search", query="路径"), "CJK bigram 应命中"
    assert mid in fn(action="search", query="校验")
    assert "无匹配" in fn(action="search", query="不存在词汇xyz")
    print("✅ memory search ASCII/CJK/空/无命中/空记忆")


def test_search_score_floor_filters_weak_hits():
    """相对分数下限：只命中一个常见词的弱相关条目不返回。"""
    fn = _tool().fn
    strong = _save(fn, body="alpha beta")
    _save(fn, body="beta only")
    _save(fn, body="gamma")
    _save(fn, body="delta")
    out = fn(action="search", query="alpha beta")
    assert strong in out, out
    assert "beta only" not in out, out
    print("✅ memory search 相对分数下限（弱相关被过滤）")


def test_search_limit_and_footer():
    """search limit：默认/显式截断，页脚给总条数。"""
    fn = _tool().fn
    for i in range(5):
        _save(fn, body=f"needle item {i}")
    out = fn(action="search", query="needle", limit=2)
    assert "已显示 2 条" in out and "共 5 条" in out, out
    all_out = fn(action="search", query="needle", limit=0)
    assert out.count("[") >= 2 and all_out.count("needle") >= 5, all_out
    print("✅ memory search limit + 总数页脚（limit=0 不限）")


def test_forget_hard_delete():
    """forget 硬删除：read/search 不再可见；重复删除可见错误。"""
    store = InMemoryStateStore()
    fn = _tool(store=store).fn
    mid = _save(fn, body="needle to delete")
    assert mid in fn(action="search", query="needle")
    assert "已删除" in fn(action="forget", id=mid)
    assert store.read("memory")["entries"] == {}, store.read("memory")
    assert "记忆不存在" in fn(action="read", id=mid)
    assert "记忆不存在" in fn(action="forget", id=mid)
    assert "记忆为空" in fn(action="search", query="needle")
    print("✅ memory forget 硬删除（读/搜不可见 + 重复删除错误）")


def test_concurrent_save_no_lost_updates():
    """并发 save：工具层锁包住 read-modify-write（20 线程无丢更新）。"""
    store = InMemoryStateStore()
    fn = _tool(store=store).fn
    ids: list[str] = []
    guard = threading.Lock()

    def worker(i: int) -> None:
        text = fn(action="save", body=f"thread-{i} needle")
        m = _ID_RE.search(text)
        with guard:
            ids.append(m.group(1) if m else f"MISSING:{text}")

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(ids) == 20 and len(set(ids)) == 20, ids
    assert not [i for i in ids if i.startswith("MISSING")], ids
    data = store.read("memory")
    assert len(data["entries"]) == 20 and data["seq"] == 20, data
    out = fn(action="search", query="needle", limit=0)
    assert all(i in out for i in ids), "并发写入的条目必须全部可检索"
    print("✅ memory 并发 save 无丢更新（20/20 条目 + seq=20）")


def test_state_getter_failure_falls_back_memory():
    """state_getter 抛异常 ⇒ 回退内存（工具不因接线异常不可用）。"""
    def _boom():
        raise RuntimeError("state unavailable")

    reg = ToolRegistry()
    register_memory_tool(reg, state_getter=_boom)
    fn = reg.get("memory").fn
    mid = _save(fn, body="fallback needle")
    assert mid in fn(action="search", query="needle")
    print("✅ memory state_getter 异常回退内存（工具可用）")


def test_write_and_corrupt_state_fail_visible():
    """写失败/状态损坏 ⇒ 可见错误，不静默覆盖丢失条目。"""
    class _WriteFail:
        def read(self, key):
            return None

        def write(self, key, data):
            raise OSError("disk full")

        def delete(self, key):
            return False

        def keys(self):
            return []

    fn = _tool(store=_WriteFail()).fn
    out = fn(action="save", body="needle")
    assert "错误" in out and "写入失败" in out, out

    class _Corrupt:
        def __init__(self):
            self.writes = 0

        def read(self, key):
            return "not-a-dict"

        def write(self, key, data):
            self.writes += 1

        def delete(self, key):
            return False

        def keys(self):
            return []

    corrupt = _Corrupt()
    fn = _tool(store=corrupt).fn
    out = fn(action="save", body="needle")
    assert "错误" in out and "格式非法" in out, out
    assert corrupt.writes == 0, "损坏状态不得被覆盖写"
    print("✅ memory 写失败/状态损坏 fail-visible（不静默覆盖）")


def test_session_switch_isolated():
    """会话切换（同一工具闭包换 getter 结果）⇒ 记忆隔离。"""
    stores = {"s1": InMemoryStateStore(), "s2": InMemoryStateStore()}
    current = {"id": "s1"}
    reg = ToolRegistry()
    register_memory_tool(reg, state_getter=lambda: stores[current["id"]])
    fn = reg.get("memory").fn
    m1 = _save(fn, body="session-one needle")
    current["id"] = "s2"
    assert "记忆为空" in fn(action="search", query="needle")
    m2 = _save(fn, body="session-two needle")
    assert m1 not in fn(action="search", query="needle")
    current["id"] = "s1"
    out = fn(action="search", query="needle")
    assert m1 in out and m2 not in out, out
    print("✅ memory 会话切换隔离（/new /fork 不串数据）")


def test_no_auto_injection():
    """描述/schema 不随保存内容变化（记忆不自动注入）。"""
    d = _tool()
    before = (d.description, str(d.parameters))
    marker = "UNIQUE-MEMORY-MARKER-92731"
    _save(d.fn, body=marker)
    after = (d.description, str(d.parameters))
    assert before == after, "保存不得改变模型可见 schema/description"
    assert marker not in before[0] and marker not in before[1]
    print("✅ memory 不自动注入（schema 固定 + 正文不进描述）")


if __name__ == "__main__":
    setup_stdout()
    tests = [
        test_schema_static_and_fixed,
        test_save_read_update_and_state_shape,
        test_save_id_rules_and_required_content,
        test_type_normalized_and_filtered,
        test_search_ascii_cjk_empty_and_no_hit,
        test_search_score_floor_filters_weak_hits,
        test_search_limit_and_footer,
        test_forget_hard_delete,
        test_concurrent_save_no_lost_updates,
        test_state_getter_failure_falls_back_memory,
        test_write_and_corrupt_state_fail_visible,
        test_session_switch_isolated,
        test_no_auto_injection,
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
        print(f"\nmemory 工具测试: {len(tests) - failed}/{len(tests)} 通过，{failed} 失败")
        sys.exit(1)
    print(f"\nmemory 工具测试全部通过 ✅（{len(tests)} 项）")
