#!/usr/bin/env python3
"""memory 工具（三 scope 结构化记忆）行为测试——state-only（InMemory，默认不落盘）。

覆盖（PLAN-000526 / OUT-000891）：
- 工具 schema/description 固定（不随 limits/环境变化；含 scope 参数）；
- save（新建 uuid4 hex / 更新 revision+1 / 有 id 必须已存在 / type 缺省 fact）；
- read / forget（硬删除）/ search（ASCII + CJK bigram / 单字 CJK fallback /
  空 / 无命中 / score floor）；
- list（显式 action：scope/type/limit/offset 分页、完整元数据 + 有界 body_preview、
  total/has_more/next_offset 页脚、只读不写盘、损坏/缺 backend 可见）；
- 摘要/列表预览截断显式标记 + read 提示（保留 …，全文仍由 read）；
- scope=session/project/global 严格隔离（search/list 缺省 all；read/save/forget 显式单 scope）；
- 缺失 backend fail-visible；三 scope 对敏感样式假文本一致 save/read/search/update/forget；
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
from deeparche.builtin.memory_tool import (  # noqa: E402
    StateStoreRecordBackend,
    register_memory_tool,
)
from deeparche.core.state import InMemoryStateStore  # noqa: E402
from deeparche.core.tools import ToolRegistry  # noqa: E402

_ID_RE = re.compile(r"已保存记忆: ([0-9a-f]{32}) （revision=1）")


def _backend(store=None, getter=None):
    if getter is not None:
        return StateStoreRecordBackend(getter)
    return StateStoreRecordBackend((lambda: store) if store is not None else None)


def _tool(*, store=None, limits=None, backends=None):
    reg = ToolRegistry()
    if backends is None:
        backends = {"session": _backend(store=store)}
    register_memory_tool(reg, record_backends=backends, limits=limits)
    return reg.get("memory")


def _save(fn, **kwargs):
    kwargs.setdefault("scope", "session")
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
    assert set(props) == {"action", "scope", "query", "type", "limit", "offset",
                          "id", "title", "description", "body"}, props
    assert "list" in props["action"]["description"], props["action"]
    assert props["offset"]["type"] == "integer", props["offset"]
    assert d1.parameters["required"] == []
    assert d1.read_only is False and d1.risk_level == "low"
    print("✅ memory schema/description 固定（参数集 + list/offset + 无环境动态化）")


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
    text = fn(action="read", scope="session", id=mid)
    assert "正文 alpha" in text and "revision: 1" in text, text
    out = fn(action="save", scope="session", id=mid, body="正文 beta")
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
    assert "错误" in fn(action="save", scope="session")
    assert ("错误: 记忆不存在: missing （新条目请省略 id）"
            == fn(action="save", scope="session", id="missing", body="x"))
    assert store.read("memory") is None, "拒绝路径不得写状态"
    assert "非法操作" in fn(action="bogus")
    assert "错误" in fn(action="read", id="x"), "read 必须显式 scope"
    assert "错误" in fn(action="save", body="x"), "save 必须显式 scope"
    assert "错误" in fn(action="forget", id="x"), "forget 必须显式 scope"
    print("✅ memory save 内容/id/scope 规则 + 非法 action（可见错误、零写入）")


def test_type_normalized_and_filtered():
    """type 小写自由字符串（缺省 fact）；search 可按 type 过滤。"""
    fn = _tool().fn
    mid_fact = _save(fn, body="alpha fact body")
    mid_dec = _save(fn, type="Decision", body="alpha decision body")
    data = fn(action="read", scope="session", id=mid_dec)
    assert "type: decision" in data, data
    out_fact = fn(action="search", query="alpha", type="fact")
    assert mid_fact in out_fact and mid_dec not in out_fact, out_fact
    out_dec = fn(action="search", query="alpha", type="decision")
    assert mid_dec in out_dec and mid_fact not in out_dec, out_dec
    # 仅改 type 也是合法更新（仍需 revision+1）
    out = fn(action="save", scope="session", id=mid_fact, type="Note")
    assert out == f"已更新记忆: {mid_fact} （revision=2）", out
    assert "type: note" in fn(action="read", scope="session", id=mid_fact)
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
    out = fn(action="search", query="路径")
    assert "scope=session" in out and mid in out and "score=" in out, out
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


def test_search_shared_budget_footer_protection():
    """record search 同样走共享预算/页脚保护（budget=0 保持原行为）。"""
    store = InMemoryStateStore()
    lim = ToolLimits(result_budget=500, memory_footer_reserve=120,
                     memory_search_limit=0, memory_snippet_chars=1000)
    fn = _tool(store=store, limits=lim).fn
    for i in range(8):
        _save(fn, body=f"needle item {i} " + ("x" * 100))
    out = fn(action="search", query="needle", limit=0)
    assert len(out) <= 500, (len(out), out)
    assert "共 8 条" in out and "已显示 " in out, out
    assert "预算" in out and "裁剪" in out, out
    assert "limit=0 显示全部" in out, out
    shown = out.count("[scope=")
    assert 1 <= shown < 8, (shown, out)
    assert f"已显示 {shown} 条" in out, (shown, out)
    fn0 = _tool(store=store, limits=ToolLimits(
        result_budget=0, memory_footer_reserve=512)).fn
    out_all = fn0(action="search", query="needle", limit=0)
    assert "预算" not in out_all and "裁剪" not in out_all, out_all
    assert out_all.count("[scope=") == 8, out_all
    assert "共 8 条" not in out_all, "total==shown 不强制页脚"
    out_lim = fn0(action="search", query="needle", limit=2)
    assert "共 8 条" in out_lim and "已显示 2 条" in out_lim, out_lim
    assert "预算" not in out_lim, out_lim
    fn_err = _tool(store=store, limits=ToolLimits(
        result_budget=1, memory_footer_reserve=0)).fn
    out_err = fn_err(action="search", query="needle")
    assert "结果预算不足" in out_err and "共 8 条" in out_err, out_err
    assert "1 字符" in out_err, out_err
    print("✅ memory record search 共享预算/页脚保护 + 预算不足可见错误")


def test_forget_hard_delete():
    """forget 硬删除：read/search 不再可见；重复删除可见错误。"""
    store = InMemoryStateStore()
    fn = _tool(store=store).fn
    mid = _save(fn, body="needle to delete")
    assert mid in fn(action="search", query="needle")
    assert "已删除" in fn(action="forget", scope="session", id=mid)
    assert store.read("memory")["entries"] == {}, store.read("memory")
    assert "记忆不存在" in fn(action="read", scope="session", id=mid)
    assert "记忆不存在" in fn(action="forget", scope="session", id=mid)
    assert "记忆为空" in fn(action="search", query="needle")
    print("✅ memory forget 硬删除（读/搜不可见 + 重复删除错误）")


def test_concurrent_save_no_lost_updates():
    """并发 save：工具层锁包住 read-modify-write（20 线程无丢更新）。"""
    store = InMemoryStateStore()
    fn = _tool(store=store).fn
    ids: list[str] = []
    guard = threading.Lock()

    def worker(i: int) -> None:
        text = fn(action="save", scope="session", body=f"thread-{i} needle")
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
    """会话 backend getter 抛异常 ⇒ 回退内存（平台默认，不阻断）。"""
    def _boom():
        raise RuntimeError("state unavailable")

    fn = _tool(backends={"session": _backend(getter=_boom)}).fn
    mid = _save(fn, body="fallback needle")
    assert mid in fn(action="search", query="needle")
    print("✅ memory session backend getter 异常回退内存（工具可用）")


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
    out = fn(action="save", scope="session", body="needle")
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
    out = fn(action="save", scope="session", body="needle")
    assert "错误" in out and "格式非法" in out, out
    assert corrupt.writes == 0, "损坏状态不得被覆盖写"
    print("✅ memory 写失败/状态损坏 fail-visible（不静默覆盖）")


def test_session_switch_isolated():
    """会话切换（同一工具闭包换 getter 结果）⇒ 记忆隔离。"""
    stores = {"s1": InMemoryStateStore(), "s2": InMemoryStateStore()}
    current = {"id": "s1"}
    getter = lambda: stores[current["id"]]
    fn = _tool(backends={"session": _backend(getter=getter)}).fn
    m1 = _save(fn, body="session-one needle")
    current["id"] = "s2"
    assert "记忆为空" in fn(action="search", query="needle")
    m2 = _save(fn, body="session-two needle")
    assert m1 not in fn(action="search", query="needle")
    current["id"] = "s1"
    out = fn(action="search", query="needle")
    assert m1 in out and m2 not in out, out
    print("✅ memory 会话切换隔离（/new /fork 不串数据）")


def test_three_scope_isolation_and_backend_missing():
    """三 scope 严格隔离；search 缺省 all；缺 backend 可见报错无回退。"""
    stores = {
        "session": InMemoryStateStore(),
        "project": InMemoryStateStore(),
        "global": InMemoryStateStore(),
    }
    backends = {name: _backend(store=st) for name, st in stores.items()}
    fn = _tool(backends=backends).fn
    ms = _save(fn, scope="session", body="shared needle session")
    mp = _save(fn, scope="project", body="shared needle project")
    mg = _save(fn, scope="global", body="shared needle global")
    out_all = fn(action="search", query="shared needle")
    assert all(x in out_all for x in (ms, mp, mg)), out_all
    assert "scope=session" in out_all and "scope=project" in out_all \
        and "scope=global" in out_all, out_all
    out_p = fn(action="search", scope="project", query="shared")
    assert mp in out_p and ms not in out_p and mg not in out_p, out_p
    assert "shared needle project" not in fn(action="read", scope="session", id=mp)
    assert "shared needle project" in fn(action="read", scope="project", id=mp)
    assert "错误" in fn(action="read", scope="all", id=mp)
    assert "错误" in fn(action="save", scope="all", body="x")
    assert "错误" in fn(action="forget", scope="all", id=mp)
    assert "错误" in fn(action="search", scope="bogus", query="x")

    only_session = _tool().fn
    assert "未配置" in only_session(action="save", scope="project", body="x")
    assert "未配置" in only_session(action="search", scope="project", query="x")
    assert "未配置" in only_session(action="read", scope="global", id="x")
    assert "记忆为空" in only_session(action="search", query="x")
    print("✅ memory 三 scope 隔离 + 缺 backend fail-visible")


def test_three_scopes_accept_secret_like_text_without_content_filter():
    """三 scope save 统一：敏感样式假文本均可保存/读取/搜索/更新/删除（无内容过滤）。"""
    samples = (
        "password=hunter2",
        "api_key: abcdef123456",
        "-----BEGIN RSA PRIVATE KEY----- (example placeholder)",
        "Bearer abcdefghijklmnop",
        '{"password": "hunter2"}',
        "DATABASE_PASSWORD=example",
    )
    stores = {
        "session": InMemoryStateStore(),
        "project": InMemoryStateStore(),
        "global": InMemoryStateStore(),
    }
    backends = {name: _backend(store=st) for name, st in stores.items()}
    fn = _tool(backends=backends).fn
    saved: dict[str, list[tuple[str, str]]] = {}
    for scope in ("session", "project", "global"):
        created: list[tuple[str, str]] = []
        token = f"{scope}needle"
        for idx, sample in enumerate(samples):
            out = fn(action="save", scope=scope,
                     title=f"title {sample} {scope}-{idx}",
                     description=f"desc {sample}",
                     body=f"body {sample} {token}")
            assert "拒绝" not in out and "敏感凭据" not in out, out
            m = _ID_RE.search(out)
            assert m, out
            mid = m.group(1)
            created.append((mid, sample))
            rendered = fn(action="read", scope=scope, id=mid)
            assert sample in rendered and f"scope: {scope}" in rendered, rendered
        searched = fn(action="search", scope=scope, query=token, limit=0)
        assert all(mid in searched for mid, _ in created), searched
        first_id = created[0][0]
        out = fn(action="save", scope=scope, id=first_id,
                 body=f"updated {samples[-1]} {token}")
        assert out == f"已更新记忆: {first_id} （revision=2）", out
        rendered = fn(action="read", scope=scope, id=first_id)
        assert samples[-1] in rendered and "revision: 2" in rendered, rendered
        saved[scope] = created
    for scope in ("session", "project", "global"):
        for other in ("session", "project", "global"):
            if other == scope:
                continue
            first_id = saved[scope][0][0]
            assert "记忆不存在" in fn(action="read", scope=other, id=first_id)
            out = fn(action="search", scope=other, query=f"{scope}needle")
            assert first_id not in out and "无匹配" in out, out
    for scope in ("session", "project", "global"):
        for mid, _ in saved[scope]:
            assert fn(action="forget", scope=scope, id=mid) == f"记忆已删除: {mid}"
        assert stores[scope].read("memory")["entries"] == {}
    assert "错误" in fn(action="save", scope="global")
    assert stores["global"].read("memory")["entries"] == {}
    only_session = _tool().fn
    assert "未配置" in only_session(action="save", scope="project", body="x")
    print("✅ 三 scope 敏感样式假文本一致 save/read/search/update/forget"
          "（无内容过滤 + 隔离 + 结构/缺 backend fail-visible）")


def _entry(mid, *, updated_at=1.0, entry_type="fact", title="",
           description="", body="", source="model", created_at=None,
           revision=1):
    return {
        "id": mid,
        "revision": revision,
        "type": entry_type,
        "title": title,
        "description": description,
        "body": body,
        "created_at": updated_at if created_at is None else created_at,
        "updated_at": updated_at,
        "source": source,
    }


def test_list_scope_type_metadata_and_wildcards():
    """list：默认 all、单 scope、type 无需 query、完整元数据/预览、* 非通配。"""
    stores = {
        "session": InMemoryStateStore(),
        "project": InMemoryStateStore(),
        "global": InMemoryStateStore(),
    }
    backends = {name: _backend(store=st) for name, st in stores.items()}
    lim = ToolLimits(memory_snippet_chars=24)
    fn = _tool(backends=backends, limits=lim).fn
    ms = _save(fn, scope="session", title="会话", description="d-s",
               body="short session")
    mp = _save(fn, scope="project", type="Decision", title="决策",
               description="d-p", body="password=hunter2")
    long_body = "记" + ("x" * 80) + " TAIL-PREVIEW-MARKER"
    mg = _save(fn, scope="global", title="长", description="d-g",
               body=long_body)
    out = fn(action="list")
    for mid in (ms, mp, mg):
        assert mid in out, out
    assert "scope=session" in out and "scope=project" in out \
        and "scope=global" in out, out
    for field in ("type=", "revision=", "title:", "description:",
                  "source:", "created_at:", "updated_at:", "body_preview:"):
        assert field in out, (field, out)
    assert "source: model" in out, out
    out_p = fn(action="list", scope="project")
    assert mp in out_p and ms not in out_p and mg not in out_p, out_p
    assert "password=hunter2" in out_p, "list 无内容过滤"
    out_dec = fn(action="list", type="DECISION")
    assert mp in out_dec and ms not in out_dec and mg not in out_dec, out_dec
    assert "无 type=nonexistent 的记忆" in fn(action="list",
                                               type="nonexistent")
    assert "…" in out, out
    assert f"[摘要已截断；用 read {mg} 查看全文]" in out, out
    assert "TAIL-PREVIEW-MARKER" not in out, out
    assert "TAIL-PREVIEW-MARKER" in fn(action="read", scope="global", id=mg)
    assert "摘要已截断" not in out_p, out_p
    assert "无 type=* 的记忆" in fn(action="list", type="*")
    assert "无匹配" in fn(action="search", query="*")
    assert "记忆为空" in _tool().fn(action="list")
    print("✅ memory list scope/type/完整元数据/预览/* 非通配/空")


def test_list_sort_pagination_and_invalid_offset():
    """list：排序 updated_at desc,id asc；默认 limit 复用；offset 分页/越界/非法。"""
    store = InMemoryStateStore()
    entries = {
        "id-c": _entry("id-c", updated_at=300.0, title="C"),
        "id-a": _entry("id-a", updated_at=200.0, title="A"),
        "id-b": _entry("id-b", updated_at=200.0, title="B"),
        "id-d": _entry("id-d", updated_at=100.0, title="D"),
    }
    store.write("memory", {"seq": 4, "entries": entries})
    fn = _tool(store=store,
               limits=ToolLimits(memory_search_limit=2)).fn
    out = fn(action="list")
    assert "共 4 条记忆" in out and "已显示 2 条" in out, out
    assert "has_more=true" in out and "next_offset=2" in out, out
    assert "offset=2 继续" in out, out
    assert "id-c" in out and "id-a" in out, out
    assert out.index("id-c") < out.index("id-a"), out
    assert "id-b" not in out and "id-d" not in out, out
    out2 = fn(action="list", limit=2, offset=2)
    assert "id-b" in out2 and "id-d" in out2, out2
    assert "id-a" not in out2 and "id-c" not in out2, out2
    assert out2.index("id-b") < out2.index("id-d"), out2
    assert "has_more=false" in out2 and "next_offset=无" in out2, out2
    assert "已显示 2 条" in out2, out2
    out3 = fn(action="list", limit=2, offset=3)
    assert "id-d" in out3 and "id-c" not in out3, out3
    assert "已显示 1 条" in out3 and "has_more=false" in out3, out3
    out_all = fn(action="list", limit=0, offset=1)
    assert "id-a" in out_all and "id-b" in out_all and "id-d" in out_all, \
        out_all
    assert "id-c" not in out_all, out_all
    assert "共 4 条记忆" in out_all and "已显示 3 条" in out_all, out_all
    assert "has_more=false" in out_all and "limit=0 显示全部" in out_all, \
        out_all
    out_over = fn(action="list", limit=1, offset=99)
    assert "offset=99" in out_over and "超出记忆总数 4 条" in out_over, \
        out_over
    assert "当前页无条目" in out_over and "共 4 条记忆" in out_over, out_over
    assert "has_more=false" in out_over, out_over
    for bad in (-1, True, False, "1", 1.5, None):
        out_bad = fn(action="list", offset=bad)
        assert "错误" in out_bad and "offset" in out_bad, (bad, out_bad)
        assert "id-c" not in out_bad, (bad, out_bad)
    print("✅ memory list 排序/默认 limit/offset 分页/越界/非法 offset")


def test_list_readonly_corrupt_missing_backend_and_budget():
    """list：只读不写盘、损坏/缺 backend 可见、共享预算/页脚保护。"""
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
    out = fn(action="list")
    assert "错误" in out and "格式非法" in out, out
    assert corrupt.writes == 0, "损坏状态不得被覆盖写"

    class _SpyStore:
        def __init__(self):
            self.inner = InMemoryStateStore()
            self.writes = 0

        def read(self, key):
            return self.inner.read(key)

        def write(self, key, data):
            self.writes += 1
            self.inner.write(key, data)

        def delete(self, key):
            return False

        def keys(self):
            return []

    spy = _SpyStore()
    fn = _tool(store=spy).fn
    mid = _save(fn, body="readonly needle")
    snapshot = spy.read("memory")
    spy.writes = 0
    out = fn(action="list")
    assert mid in out and "readonly needle" in out, out
    assert spy.writes == 0, "list 只读不得写盘"
    assert spy.read("memory") == snapshot

    only_session = _tool().fn
    assert "未配置" in only_session(action="list", scope="project")
    assert "未配置" in only_session(action="list", scope="global")
    assert "非法 scope" in only_session(action="list", scope="bogus")

    store = InMemoryStateStore()
    lim = ToolLimits(result_budget=500, memory_footer_reserve=120,
                     memory_search_limit=0, memory_snippet_chars=1000)
    fn_b = _tool(store=store, limits=lim).fn
    for i in range(8):
        _save(fn_b, body=f"list budget item {i} " + ("x" * 100))
    out_b = fn_b(action="list", limit=0)
    assert len(out_b) <= 500, (len(out_b), out_b)
    assert "共 8 条记忆" in out_b and "已显示 " in out_b, out_b
    assert "预算" in out_b and "裁剪" in out_b, out_b
    assert "has_more=true" in out_b and "next_offset=" in out_b, out_b
    shown = out_b.count("[scope=")
    assert 1 <= shown < 8, (shown, out_b)
    assert f"已显示 {shown} 条" in out_b, (shown, out_b)
    fn_b0 = _tool(store=store, limits=ToolLimits(
        result_budget=0, memory_footer_reserve=512,
        memory_search_limit=0, memory_snippet_chars=1000)).fn
    out_b0 = fn_b0(action="list", limit=0)
    assert "预算" not in out_b0 and "裁剪" not in out_b0, out_b0
    assert out_b0.count("[scope=") == 8, out_b0
    assert "has_more=false" in out_b0 and "next_offset=无" in out_b0, out_b0
    fn_berr = _tool(store=store, limits=ToolLimits(
        result_budget=1, memory_footer_reserve=0,
        memory_search_limit=0)).fn
    out_err = fn_berr(action="list", limit=0)
    assert "结果预算不足" in out_err and "共 8 条记忆" in out_err, out_err
    assert "1 字符" in out_err, out_err
    print("✅ memory list 只读不写盘/损坏缺 backend/预算页脚保护")


def test_cjk_single_char_fallback_and_multi_char_bm25_unchanged():
    """单字 CJK fallback（确定性/limit/snippet/无命中）+ 多字 BM25 不回归。"""
    fn = _tool().fn
    m_ji = _save(fn, title="记忆", body="记住这个问题")
    m_bao = _save(fn, body="报告要简洁")
    m_other = _save(fn, body="路径校验")
    out_ji = fn(action="search", query="记")
    assert m_ji in out_ji and m_bao not in out_ji \
        and m_other not in out_ji, out_ji
    assert "score=" in out_ji and "记" in out_ji, out_ji
    out_bao = fn(action="search", query="报")
    assert m_bao in out_bao and m_ji not in out_bao \
        and m_other not in out_bao, out_bao
    assert "无匹配" in fn(action="search", query="罕")
    assert m_other in fn(action="search", query="路径")

    # 共享单字 fallback：出现次数降序 + 长度升序 + key 升序；score>0 确定
    store_f = InMemoryStateStore()
    store_f.write("memory", {"seq": 3, "entries": {
        "b": _entry("b", body="记记"),
        "a": _entry("a", body="记"),
        "c": _entry("c", body="xx记yy记zz"),
    }})
    fn_f = _tool(store=store_f, limits=ToolLimits(
        memory_search_limit=10, memory_snippet_chars=100)).fn
    out_f = fn_f(action="search", query="记", limit=0)
    assert out_f.index("] b ") < out_f.index("] c ") \
        < out_f.index("] a "), out_f
    assert "[scope=session] b score=2.000" in out_f, out_f
    assert "[scope=session] c score=2.000" in out_f, out_f
    assert "[scope=session] a score=1.000" in out_f, out_f
    assert "记" in out_f, out_f
    assert fn_f(action="search", query=" 记 ", limit=0) == out_f
    out_f_lim = fn_f(action="search", query="记", limit=1)
    assert "[scope=session] b score=2.000" in out_f_lim, out_f_lim
    assert "] c " not in out_f_lim and "] a " not in out_f_lim, out_f_lim
    assert "共 3 条相关记忆" in out_f_lim and "已显示 1 条" in out_f_lim, \
        out_f_lim
    assert "无匹配" in fn_f(action="search", query="罕")

    # 多字中文/ASCII 仍走原 BM25（顺序/score/floor/limit 回归基线）
    store_bm = InMemoryStateStore()
    store_bm.write("memory", {"seq": 4, "entries": {
        "k1": _entry("k1", body="路径校验 路径 规则 alpha beta"),
        "k2": _entry("k2", body="路径校验 alpha"),
        "k3": _entry("k3", body="路径 alpha beta beta"),
        "k4": _entry("k4", body="完全无关"),
    }})
    fn_bm = _tool(store=store_bm, limits=ToolLimits(
        memory_snippet_chars=200)).fn
    expected = {
        "路径校验": (["k2", "k1"], ["1.835", "1.541"]),
        "路径": (["k1", "k2", "k3"], ["0.432", "0.375", "0.375"]),
        "alpha beta": (["k3", "k1"], ["1.402", "0.840"]),
        "alpha": (["k2", "k3", "k1"], ["0.375", "0.375", "0.285"]),
    }
    for query, (ids, scores) in expected.items():
        got = fn_bm(action="search", query=query, limit=0)
        positions = [got.index(f"] {mid} ") for mid in ids]
        assert positions == sorted(positions), (query, got)
        assert "k4" not in got, (query, got)
        for mid, score in zip(ids, scores):
            assert f"] {mid} score={score} " in got, (query, mid, got)
        limited = fn_bm(action="search", query=query, limit=2)
        assert fn_bm(action="search", query=query, limit=2) == limited
        if len(ids) > 2:
            assert "共 3 条相关记忆" in limited, (query, limited)
            assert "已显示 2 条" in limited, (query, limited)
        else:
            assert "共 2 条相关记忆" not in limited, (query, limited)
    print("✅ 单字 CJK fallback（memory + shared）+ 多字 BM25 不回归")


def test_truncation_marker_search_and_list_with_read_hint():
    """search/list 预览被裁显式标记 + read 提示；全文仍由 read；旧页脚保持。"""
    lim = ToolLimits(memory_snippet_chars=24)
    fn = _tool(limits=lim).fn
    tail = "TAIL-UNIQUE-92731"
    mid = _save(fn, title="长摘要",
                body="HEAD 记 " + ("x" * 80) + " " + tail)
    out_search = fn(action="search", query="记")
    assert mid in out_search and "…" in out_search, out_search
    assert f"[摘要已截断；用 read {mid} 查看全文]" in out_search, out_search
    assert tail not in out_search, out_search
    full = fn(action="read", scope="session", id=mid)
    assert tail in full, full
    out_list = fn(action="list")
    assert mid in out_list and "body_preview:" in out_list, out_list
    assert "…" in out_list, out_list
    assert f"[摘要已截断；用 read {mid} 查看全文]" in out_list, out_list
    assert tail not in out_list, out_list
    assert tail in fn(action="read", scope="session", id=mid)
    short = _tool(limits=lim).fn
    short_id = _save(short, body="短正文")
    short_out = short(action="list")
    assert short_id in short_out and "摘要已截断" not in short_out, short_out
    assert "…" not in short_out, short_out

    fn2 = _tool(limits=ToolLimits(memory_search_limit=2,
                                  memory_snippet_chars=24)).fn
    for i in range(5):
        _save(fn2, body=f"needle {i} " + ("y" * 60) + " tail")
    limited = fn2(action="search", query="needle", limit=2)
    assert "共 5 条相关记忆" in limited and "已显示 2 条" in limited, limited
    assert "摘要已截断；用 read " in limited, limited
    all_in = fn2(action="search", query="needle", limit=0)
    assert "共 5 条相关记忆" not in all_in, all_in
    assert all_in.count("[scope=") == 5, all_in
    assert "摘要已截断；用 read " in all_in, all_in
    print("✅ 摘要截断显式标记 + read 提示（search/list；全文仍 read；页脚保持）")


def test_search_empty_query_hint_and_star_not_wildcard():
    """search 空 query 可见错误并提示 action=list；* 不做通配。"""
    fn = _tool().fn
    mid = _save(fn, body="alpha fact")
    out = fn(action="search", query="  ")
    assert "错误" in out and '查看全部请用 action="list"' in out, out
    out_star = fn(action="search", query="*")
    assert "无匹配" in out_star and mid not in out_star, out_star
    assert "无 type=* 的记忆" in fn(action="list", type="*")
    print("✅ search 空 query 提示 action=list + * 非通配")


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
        test_search_shared_budget_footer_protection,
        test_forget_hard_delete,
        test_concurrent_save_no_lost_updates,
        test_state_getter_failure_falls_back_memory,
        test_write_and_corrupt_state_fail_visible,
        test_session_switch_isolated,
        test_three_scope_isolation_and_backend_missing,
        test_three_scopes_accept_secret_like_text_without_content_filter,
        test_list_scope_type_metadata_and_wildcards,
        test_list_sort_pagination_and_invalid_offset,
        test_list_readonly_corrupt_missing_backend_and_budget,
        test_cjk_single_char_fallback_and_multi_char_bm25_unchanged,
        test_truncation_marker_search_and_list_with_read_hint,
        test_search_empty_query_hint_and_star_not_wildcard,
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
