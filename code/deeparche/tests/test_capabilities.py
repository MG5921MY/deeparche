"""家族规模化能力测试（2026-09-15——A5 快照/变更 + 分页 + MCP lazy）。

覆盖：
- C1 分页助手（切片/计数头/续查页脚/预算保底/空集）
- C2 能力快照与通知（capabilities 模块：读写/对比/摘要截断/取走清空）
- C3 SkillManager 基线语义（首扫不记变更；discover diff 聚合；take_pending）
- C4 MCP 分页与变更（mcp_list/mcp_changes + 聚合表）
- C5 MCP lazy（超阈值不注册 → mcp_find 检索 → 激活走同一注册路径）
- C8 单实例快照读写（覆盖写/startup_sync/sync_snapshot；无固定 tmp 残留）
- C9 缺失/损坏/旧快照容错（不阻断会话加载）
- C10 32 线程并发 save/load（0 warning；最终 JSON 完整）
- C11 16/32 进程并发 save/load（spawn；0 warning；最终 JSON 完整）
- C12 锁超时有界（不挂死、告警后跳过本次写）
- C13 目标文件短暂占用时 replace_with_retry 最终成功（Windows 实测）
- C14 进程退出/被强杀后锁可重新获取
"""

import json
import multiprocessing
import os
import sys
import tempfile
import threading
import time
import warnings
from pathlib import Path
from types import SimpleNamespace

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402

from deeparche.builtin.paging import paginate, render_page  # noqa: E402
from deeparche.builtin.limits import ToolLimits  # noqa: E402
from deeparche.core.tools import ToolRegistry  # noqa: E402
from deeparche.core.types import MCPServerConfig  # noqa: E402
from deeparche.builtin.mcp import (  # noqa: E402
    MCPManager,
    register_mcp_tools,
    _render_mcp_changes,
    _render_mcp_servers,
)
from deeparche.builtin.skills import SkillManager, register_skill_tools  # noqa: E402
from deeparche.core.file_lock import FileLock  # noqa: E402
from deeparche.product.orch import capabilities  # noqa: E402


def test_c1_paging_helper():
    """C1 分页助手：切片/计数头/续查页脚/预算保底/空集。"""
    items = [f"item-{i}" for i in range(10)]
    page, total, off = paginate(items, top=3, offset=4)
    assert page == ["item-4", "item-5", "item-6"] and total == 10 and off == 4
    page2, total2, off2 = paginate(items, top=0, offset=0)
    assert page2 == items and off2 == 0, "top=0 = 全部一页"
    page3, _t, off3 = paginate(items, top=3, offset=99)
    assert page3 == [] and off3 == 10, "offset 越界收敛"
    text = render_page(["a", "b"], total=5, offset=0, unit="个",
                       continue_hint="tool(offset={offset})")
    assert text.startswith("（共 5 个；本页 1–2）"), text
    assert text.endswith("继续：tool(offset=2)"), text
    last = render_page(["e"], total=5, offset=4, unit="个",
                       continue_hint="tool(offset={offset})")
    assert "继续：" not in last, "最后一页无页脚"
    empty = render_page([], total=0, unit="个", empty_text="没有内容")
    assert empty == "没有内容"
    # 预算保底：先裁条目，页脚保留
    long_items = ["x" * 200 for _ in range(5)]
    out = render_page(long_items, total=5, offset=0, budget=300,
                      continue_hint="tool(offset={offset})")
    assert "继续：tool(offset=" in out, "页脚必须保底（不被裁）"
    assert "预算截断" in out
    print("✅ C1 分页助手（切片/计数头/页脚/保底/空集）")


def test_c2_snapshot_and_notices():
    """C2 能力快照与通知：读写/对比/摘要截断/取走清空。"""
    work = Path(tempfile.mkdtemp(prefix="caps_"))

    # 假家族管理器（duck-typing：snapshot/apply_snapshot/take_pending）
    class FakeMgr:
        def __init__(self):
            self.applied = None
            self.pending = []

        def snapshot(self):
            return {"a": "h1"}

        def apply_snapshot(self, prev):
            self.applied = prev
            return []

        def take_pending(self):
            out = self.pending
            self.pending = []
            return out

    sk = FakeMgr()
    mcp = FakeMgr()
    assert capabilities.load_snapshot(work) == {}
    capabilities.save_snapshot(work, {"version": 1, "skills": {"a": "h1"}})
    assert capabilities.load_snapshot(work)["skills"] == {"a": "h1"}
    capabilities.startup_sync(work, sk, mcp)
    assert sk.applied == {"a": "h1"}, sk.applied
    snap = capabilities.load_snapshot(work)
    assert snap.get("skills") == {"a": "h1"}, snap
    # 损坏快照 → 空（不阻断）
    capabilities.capabilities_snapshot_path(work).write_text("{bad",
                                                            encoding="utf-8")
    assert capabilities.load_snapshot(work) == {}
    # 摘要截断（>5 个名字 → "等"；计数保留）
    entries = [{"name": f"n{i}", "action": "added"} for i in range(8)]
    line = capabilities._summarize(entries)
    assert "+8（n0, n1, n2, n3, n4 等）" == line, line
    # take_notices：取走清空 + 文案
    sk.pending = [{"name": "a", "action": "added"}]
    mcp.pending = []
    lines = capabilities.take_notices(sk, mcp)
    assert len(lines) == 1, lines
    _k, _t = lines[0]                      # 结构化返回：[(kind, text)]
    assert _k == "skills" and "技能库已更新" in _t, lines
    assert capabilities.take_notices(sk, mcp) == [], "取走应清空"
    print("✅ C2 能力快照与通知（读写/对比/摘要截断/取走清空）")


def test_c3_skills_baseline_and_changes():
    """C3 技能基线：首扫不记变更；discover diff 聚合；pending 取走清空。"""
    root = Path(tempfile.mkdtemp(prefix="skbase_"))

    def _mk(name, desc):
        d = root / name
        d.mkdir(parents=True, exist_ok=True)
        (d / "SKILL.md").write_text(
            f"---\nname: {name}\ndescription: {desc}\n---\n内容",
            encoding="utf-8")

    _mk("a", "d-a")
    _mk("b", "d-b")
    mgr = SkillManager([str(root)])
    mgr.discover()
    assert mgr.changes_total() == 0 and mgr.take_pending() == [], \
        "首扫=基线——不记变更（防启动泛滥）"
    _mk("c", "d-c")
    (root / "a" / "SKILL.md").write_text(
        "---\nname: a\ndescription: d-a2\n---\n", encoding="utf-8")
    mgr.discover()
    pend = mgr.take_pending()
    actions = {e["name"]: e["action"] for e in pend}
    assert actions == {"c": "added", "a": "updated"}, actions
    assert mgr.take_pending() == [], "取走清空"
    mgr.discover()  # 无变化 → 不新增
    assert mgr.changes_total() == 2, mgr.changes_total()
    print("✅ C3 技能基线/变更聚合/取走清空")


def test_c7_turn_boundary_refreshes_skills_before_notices():
    """P1（2026-11-30）：回合边界**先 `refresh_if_changed` 再 `take_notices`**。

    没有 skill 工具调用时，磁盘变化也必须在本回合边界被发现并通知；且刷新
    产生的 pending 必须由同一次 `take_notices` 取走（顺序反了 ⇒ 通知滞后一轮）。
    """
    import time

    from deeparche.product.orch.turn_boundary import flush_turn_boundary

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "skills"
        (root / "a").mkdir(parents=True)
        (root / "a" / "SKILL.md").write_text(
            "---\nname: a\ndescription: d-a\n---\n正文", encoding="utf-8")
        mgr = SkillManager([str(root)], work_dir=str(root))
        mgr.discover()

        time.sleep(0.05)
        (root / "b").mkdir()
        (root / "b" / "SKILL.md").write_text(
            "---\nname: b\ndescription: d-b\n---\n正文", encoding="utf-8")

        comps = SimpleNamespace(skill_manager=mgr, mcp_manager=None)
        lines = flush_turn_boundary(components=comps)
        assert [k for k, _ in lines] == ["notice"], lines
        _kind, text = lines[0]
        assert "技能库已更新" in text and "b" in text, lines
        assert mgr.take_pending() == [], \
            "刷新必须先于 take_notices（同边界取走，不重复通知）"
    print("✅ C7 回合边界先刷新再通知（无 skill 调用也可见）")


def _fake_mcp_manager(threshold=0):
    reg = ToolRegistry()
    mgr = MCPManager(reg, limits=ToolLimits(mcp_lazy_threshold=threshold,
                                            mcp_list_page_size=2))
    register_mcp_tools(reg, mgr)

    class FakeInfo:
        def __init__(self, n):
            self.name = n
            self.description = f"tool {n}"
            self.parameters = {"type": "object", "properties": {}}

    def _attach(name, n_tools):
        cfg = MCPServerConfig(name=name, command=["x"])
        session = SimpleNamespace(config=cfg, close=lambda: None,
                                  call_tool=lambda n, k: f"ok:{n}")
        mgr._servers[name] = cfg
        mgr._clients[name] = session
        mgr._tools[name] = [FakeInfo(f"t{i}") for i in range(n_tools)]
        return cfg

    return mgr, reg, _attach, FakeInfo


def test_c4_mcp_pagination_and_changes():
    """C4 MCP 分页与变更（mcp_list/mcp_changes + 聚合表）。"""
    mgr, reg, _attach, _ = _fake_mcp_manager()
    _attach("s1", 3)
    _attach("s2", 1)
    mgr._has_baseline = True
    out = _render_mcp_servers(mgr)
    assert out.startswith("（共 2 个服务器；本页 1–2）"), out[:60]
    detail = _render_mcp_servers(mgr, server="s1", top=2)
    assert detail.startswith("（共 3 个工具；本页 1–2）"), detail[:60]
    assert "继续：mcp_list(server='s1', offset=2, top=2)" in detail, detail
    mgr._record_change("s1", "added")
    mgr._record_change("s1", "updated")   # 聚合：count=2
    out2 = _render_mcp_changes(mgr)
    assert "共 1 条" in out2 and "×2" in out2, out2
    assert len(mgr.take_pending()) == 1 and mgr.take_pending() == []
    print("✅ C4 MCP 分页/变更聚合/取走清空")


def test_c5_mcp_lazy_find_activate():
    """C5 MCP lazy：超阈值不注册 → mcp_find 检索 → 激活（同一注册路径）。"""
    thr = 2
    mgr, reg, _attach, FakeInfo = _fake_mcp_manager(threshold=thr)
    # 模拟 start_server 的 lazy 分支（不启动真实进程）
    _attach("big", 3)                     # 3 > 2 → lazy
    cfg = mgr._servers["big"]
    mgr._lazy["big"] = {f"t{i}": FakeInfo(f"t{i}") for i in range(3)}
    mgr._has_baseline = True
    mgr._ensure_lazy_tools()
    assert reg.has("mcp_find"), "存在 lazy 服务器 → 注入 mcp_find"
    assert not reg.has("mcp__big__t0"), "lazy 工具不注册独立 ToolDef"
    # mcp_list 显示未激活计数
    assert "3 个未激活" in _render_mcp_servers(mgr), _render_mcp_servers(mgr)
    # 检索（不激活）
    dry = reg.get("mcp_find").fn(query="t1", activate=False)
    assert "big/t1" in dry and not reg.has("mcp__big__t1"), dry
    # 检索 + 激活（默认）→ 走同一注册路径；MCP 工具不写入 ToolDef.permission
    out = reg.get("mcp_find").fn(query="t1")
    assert "已激活 1 个" in out and reg.has("mcp__big__t1"), out
    assert reg.get("mcp__big__t1").permission is None, \
        "MCP 工具不写入 ToolDef.permission（审批走 permissions.toml）"
    # 再检索 → 无匹配（已移出 lazy）
    assert "没有匹配" in reg.get("mcp_find").fn(query="t1"), "激活后移出 lazy"
    # 阈值 0 = 禁用（默认开放——工具照常注册）
    mgr2, reg2, _attach2, _ = _fake_mcp_manager(threshold=0)
    _attach2("small", 5)
    assert mgr2._lazy == {}, "阈值 0 → 不进入 lazy（默认开放）"
    print("✅ C5 MCP lazy（find→激活单路径/无 per-tool 覆盖/阈值 0 默认禁用）")


def test_c6_inject_messages_override():
    """C6（D2 2026-10-16）：技能/MCP 通知文案**可配** + 未配置**逐字节不变**。

    这两行是**唯一**告诉模型"工具面变了、该用哪个查询工具"的通道 ⇒ 措辞必须
    可由 `[prompts].inject_messages` 改写（`{summary}` 由本模块填聚合摘要）。
    期望值写死字面量（改造前生产输出的快照）——模板化的翻车点是拼接处的空格
    与换行，只有整串 `==` 查得出。
    """
    class FakeMgr:
        def __init__(self, pend):
            self.pend = list(pend)

        def take_pending(self):
            out, self.pend = self.pend, []
            return out

    pend = [{"name": "probe", "action": "added"}]
    expect = [
        ("skills", "技能库已更新：+1（probe）——需要时用 "
                   "skill_search / skill_list 查看"),
        ("mcp", "MCP 已更新：+1（probe）——需要时用 mcp_list / mcp_find 查看"),
    ]
    assert capabilities.take_notices(FakeMgr(pend), FakeMgr(pend)) == expect, \
        capabilities.take_notices(FakeMgr(pend), FakeMgr(pend))
    # 空串 = 内置默认（与 shell_notes / global_rules 同约定）；他键不影响本表
    assert capabilities.take_notices(
        FakeMgr(pend), FakeMgr(pend),
        {"skills_updated": "", "mcp_updated": ""}) == expect
    assert capabilities.take_notices(
        FakeMgr(pend), FakeMgr(pend), {"goal_inject": "x"}) == expect
    # 覆盖生效：占位 `{summary}` 由消费方填（覆盖方只改措辞，不重算摘要）
    assert capabilities.take_notices(
        FakeMgr(pend), FakeMgr(pend),
        {"skills_updated": "SK {summary}",
         "mcp_updated": "MC {summary}"}) == [
        ("skills", "SK +1（probe）"), ("mcp", "MC +1（probe）")]
    # 只覆盖一族 ⇒ 另一族仍走内置默认（逐族独立，不连带失效）
    assert capabilities.take_notices(
        FakeMgr(pend), FakeMgr(pend),
        {"skills_updated": "SK {summary}"}) == [
        ("skills", "SK +1（probe）"), expect[1]]
    print("✅ C6 注入文案可配（覆盖生效 + 未覆盖逐字节不变 + 逐族独立）")


# ============================================================
# R2（PLAN-000464）：并发与边界回归——仅测试侧，不改生产语义。
# ============================================================

def _snapshot_payload(tag: str, index: int, iteration: int) -> dict:
    """并发写者的完整快照载荷（字段间可交叉校验——证明是某一次完整写入）。"""
    return {
        "version": 1,
        "skills": {"probe": f"{tag}-{index}", "iteration": iteration},
        "mcp": {"probe": f"{tag}-{index}-mcp"},
    }


def _assert_complete_snapshot(work: Path, tag: str, writers: int,
                              iterations: int) -> dict:
    """最终快照必须是**某个写者的一次完整写入**（非半 JSON、非拼接）。"""
    path = capabilities.capabilities_snapshot_path(work)
    assert path.is_file(), f"快照文件不存在：{path}"
    data = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(data, dict), data
    assert data.get("version") == 1, data
    skills = data.get("skills")
    mcp = data.get("mcp")
    assert isinstance(skills, dict) and isinstance(mcp, dict), data
    probe = skills.get("probe")
    assert isinstance(probe, str) and probe.startswith(f"{tag}-"), data
    index_txt = probe[len(tag) + 1:]
    assert index_txt.isdigit() and 0 <= int(index_txt) < writers, data
    assert mcp.get("probe") == f"{probe}-mcp", data
    iteration = skills.get("iteration")
    assert isinstance(iteration, int) and 0 <= iteration < iterations, data
    return data


def _assert_no_snapshot_tmp(work: Path) -> None:
    """不残留**固定** tmp（旧实现的 `.capabilities.snapshot.json.tmp`）。

    唯一 tmp（`.<name>.<rand>.tmp`）在正常路径也必须清理——并发跑完后
    扫描同目录，命中即失败（幸存者说明清理路径漏了）。
    """
    snap = capabilities.capabilities_snapshot_path(work)
    fixed = snap.with_name(f".{snap.name}.tmp")
    assert not fixed.exists(), f"固定 tmp 残留：{fixed}"
    leftovers = sorted(p.name for p in snap.parent.glob(f".{snap.name}.*.tmp"))
    assert not leftovers, f"唯一 tmp 残留：{leftovers}"


def _mp_snapshot_worker(work_dir: str, tag: str, index: int,
                        iterations: int, result_dir: str) -> None:
    """spawn 子进程 worker（**模块级**——Windows spawn 需要可 pickle）。

    每个子进程独立收集 `warnings`——父进程的 `catch_warnings` 看不到子进程
    告警；结果落盘（不依赖共享队列的时序）。
    """
    messages: list[str] = []
    errors: list[str] = []
    try:
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            for k in range(iterations):
                capabilities.save_snapshot(
                    work_dir, _snapshot_payload(tag, index, k))
                snap = capabilities.load_snapshot(work_dir)
                if not isinstance(snap, dict):
                    errors.append(f"load 返回值非 dict: {snap!r}")
        messages = [str(w.message) for w in caught]
    except BaseException as exc:  # noqa: BLE001 —— 子进程必须回报任何失败
        errors.append(f"{type(exc).__name__}: {exc}")
    try:
        out = Path(result_dir) / f"{tag}_{index:03d}.json"
        out.write_text(json.dumps({"index": index, "warnings": messages,
                                   "errors": errors},
                                  ensure_ascii=False), encoding="utf-8")
    except Exception:
        os._exit(3)


def _run_snapshot_processes(work: Path, n_procs: int, tag: str,
                            iterations: int) -> list[dict]:
    """spawn 起 `n_procs` 个进程并发 save/load，返回各进程结果。"""
    ctx = multiprocessing.get_context("spawn")
    result_dir = work / "_mp_results"
    result_dir.mkdir()
    procs = [
        ctx.Process(target=_mp_snapshot_worker,
                    args=(str(work), tag, i, iterations, str(result_dir)))
        for i in range(n_procs)
    ]
    for proc in procs:
        proc.start()
    try:
        for proc in procs:
            proc.join(timeout=180)
        alive = [p.pid for p in procs if p.is_alive()]
        assert not alive, f"{tag}: 子进程未退出：{alive}"
        bad = [(p.pid, p.exitcode) for p in procs if p.exitcode != 0]
        assert not bad, f"{tag}: 子进程退出码异常：{bad}"
        results = []
        for i in range(n_procs):
            res_path = result_dir / f"{tag}_{i:03d}.json"
            assert res_path.is_file(), f"{tag}: 缺少 worker 结果 {res_path}"
            results.append(json.loads(res_path.read_text(encoding="utf-8")))
        warnings_all = [w for r in results for w in r["warnings"]]
        errors_all = [e for r in results for e in r["errors"]]
        assert not errors_all, f"{tag}: worker 错误：{errors_all[:5]}"
        assert not warnings_all, \
            f"{tag}: 共 {len(warnings_all)} 条告警：{warnings_all[:5]}"
        return results
    finally:
        for proc in procs:
            if proc.is_alive():
                proc.terminate()
                proc.join(timeout=10)


def _mp_lock_holder_worker(work_dir: str, mode: str) -> None:
    """spawn 子进程持锁后：`exit` = `os._exit(0)`（不 release）；否则睡眠待杀。"""
    lock_path = capabilities.capabilities_snapshot_path(work_dir).with_name(
        capabilities._LOCK_FILENAME)
    lock = FileLock(lock_path, timeout=10.0)
    lock.acquire()
    (Path(work_dir) / "lock_ready").write_text(mode, encoding="utf-8")
    if mode == "exit":
        os._exit(0)
    time.sleep(60)


def _wait_path_ready(path: Path, timeout: float = 120.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.exists():
            return
        time.sleep(0.02)
    raise AssertionError(f"子进程未在 {timeout:.0f}s 内就绪：{path}")


def test_c8_snapshot_single_instance_roundtrip():
    """C8 单实例读写：覆盖写 + startup_sync/sync_snapshot + 无固定 tmp 残留。"""
    class FakeMgr:
        def __init__(self, snap):
            self._snap = snap
            self.applied = None

        def snapshot(self):
            return dict(self._snap)

        def apply_snapshot(self, prev):
            self.applied = prev
            return []

    with tempfile.TemporaryDirectory(prefix="caps_single_") as tmp:
        work = Path(tmp)
        path = capabilities.capabilities_snapshot_path(work)
        assert capabilities.load_snapshot(work) == {}, "缺失快照必须返回 {}"

        first = {"version": 1, "skills": {"a": "h1"}}
        second = {"version": 1, "skills": {"a": "h1"}, "mcp": {"s": "t"}}
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            capabilities.save_snapshot(work, first)
            assert capabilities.load_snapshot(work) == first
            capabilities.save_snapshot(work, second)
            assert capabilities.load_snapshot(work) == second
        assert not caught, [str(w.message) for w in caught]
        assert json.loads(path.read_text(encoding="utf-8")) == second
        _assert_no_snapshot_tmp(work)

        sk = FakeMgr({"a": "h2"})
        mcp = FakeMgr({"s": "t2"})
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            capabilities.startup_sync(work, sk, mcp)
        assert not caught, [str(w.message) for w in caught]
        assert sk.applied == {"a": "h1"}, sk.applied      # 上次快照作为基线
        assert mcp.applied == {"s": "t"}, mcp.applied
        assert capabilities.load_snapshot(work) == {
            "version": 1, "skills": {"a": "h2"}, "mcp": {"s": "t2"}}

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            capabilities.sync_snapshot(work, FakeMgr({"a": "h3"}), mcp)
        assert not caught, [str(w.message) for w in caught]
        assert capabilities.load_snapshot(work) == {
            "version": 1, "skills": {"a": "h3"}, "mcp": {"s": "t2"}}
        # 锁文件存在不代表占用（FileLock 设计），不是 tmp 残留
        assert path.with_name(capabilities._LOCK_FILENAME).exists()
        _assert_no_snapshot_tmp(work)
    print("✅ C8 单实例读写（覆盖/startup_sync/sync_snapshot；无固定 tmp 残留）")


def test_c9_missing_or_malformed_snapshot_returns_empty():
    """C9 旧/损坏快照容错：任何解析失败都 → `{}`，不阻断；可被正常覆盖。"""
    with tempfile.TemporaryDirectory(prefix="caps_malformed_") as tmp:
        work = Path(tmp)
        path = capabilities.capabilities_snapshot_path(work)
        assert capabilities.load_snapshot(work) == {}
        path.parent.mkdir(parents=True, exist_ok=True)
        malformed = {
            "空文件": b"",
            "截断 JSON": b"{bad",
            "非 dict 数组": b"[1, 2]",
            "非 dict 标量": b"\"legacy\"",
            "非法 UTF-8": b"\xff\xfe\x00broken",
        }
        for label, raw in malformed.items():
            path.write_bytes(raw)
            assert capabilities.load_snapshot(work) == {}, label
        # 旧内容不迁移：可解析 dict 按原样返回（读路径不做 schema 迁移）；
        # 损坏/无法解析的旧产物一律 {}，不阻断会话加载。
        path.write_text('{"version": 0, "skills": {"old": "h"}}',
                        encoding="utf-8")
        assert capabilities.load_snapshot(work) == {
            "version": 0, "skills": {"old": "h"}}
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            capabilities.save_snapshot(work,
                                       _snapshot_payload("recover-bad", 0, 0))
        assert not caught, [str(w.message) for w in caught]
        snap = capabilities.load_snapshot(work)
        assert snap["skills"]["probe"] == "recover-bad-0", snap
        _assert_no_snapshot_tmp(work)
    print("✅ C9 旧/损坏快照容错（缺失/坏 JSON/非 dict/非法 UTF-8 → {}；可覆盖）")


def test_c10_threads_concurrent_save_load():
    """C10 32 线程并发 save/load：0 warning、最终 JSON 是某次完整写入。"""
    n_threads = 32
    iterations = 3
    tag = "thread"
    with tempfile.TemporaryDirectory(prefix="caps_threads_") as tmp:
        work = Path(tmp)
        errors: list[BaseException] = []

        def worker(i: int) -> None:
            try:
                for k in range(iterations):
                    capabilities.save_snapshot(
                        work, _snapshot_payload(tag, i, k))
                    loaded = capabilities.load_snapshot(work)
                    if not isinstance(loaded, dict):
                        raise AssertionError(f"load 非 dict: {loaded!r}")
            except BaseException as exc:  # noqa: BLE001 —— 聚合全部失败
                errors.append(exc)

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            threads = [threading.Thread(target=worker, args=(i,),
                                        name=f"caps-{i}")
                       for i in range(n_threads)]
            for th in threads:
                th.start()
            for th in threads:
                th.join(timeout=120)
        assert all(not th.is_alive() for th in threads), "线程未在 120s 内结束"
        assert not errors, [repr(e) for e in errors[:5]]
        assert not caught, [str(w.message) for w in caught[:5]]
        _assert_complete_snapshot(work, tag, n_threads, iterations)
        _assert_no_snapshot_tmp(work)
    print("✅ C10 32 线程并发 save/load（0 warning；最终 JSON 完整；无 tmp 残留）")


def test_c11_processes_concurrent_save_load():
    """C11 16/32 进程并发 save/load（spawn）：0 warning、最终 JSON 完整。

    每个进程一轮 save+load（同时起跑的突发场景——旧实现的固定 tmp 冲突
    正是在这一轮暴露）。**不**把每进程多轮写入纳入本断言：0.5s 有界锁
    在"32 进程 × 连续多轮"下会按设计告警跳过（best-effort），属另一语义，
    见 REPORT-000839 的边界测量。
    """
    iterations = 1
    for n_procs, tag in ((16, "proc16"), (32, "proc32")):
        with tempfile.TemporaryDirectory(prefix=f"caps_{tag}_") as tmp:
            work = Path(tmp)
            _run_snapshot_processes(work, n_procs, tag, iterations)
            _assert_complete_snapshot(work, tag, n_procs, iterations)
            _assert_no_snapshot_tmp(work)
    print("✅ C11 16/32 进程并发 save/load（spawn；0 warning；最终 JSON 完整）")


def test_c12_lock_timeout_bounded():
    """C12 锁超时有界：外部持锁时 save_snapshot 有界等待后告警跳过，不挂死。"""
    with tempfile.TemporaryDirectory(prefix="caps_lock_timeout_") as tmp:
        work = Path(tmp)
        path = capabilities.capabilities_snapshot_path(work)
        path.parent.mkdir(parents=True, exist_ok=True)
        blocker = FileLock(path.with_name(capabilities._LOCK_FILENAME),
                           timeout=1.0)
        blocker.acquire()
        try:
            started = time.monotonic()
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always")
                capabilities.save_snapshot(work,
                                           _snapshot_payload("locked", 0, 0))
            elapsed = time.monotonic() - started
            limit = capabilities._LOCK_TIMEOUT_S
            assert limit * 0.9 <= elapsed < limit + 5.0, \
                f"锁等待无界或异常：elapsed={elapsed:.2f}s limit={limit}s"
            messages = [str(w.message) for w in caught]
            assert len(messages) == 1 and "锁不可用" in messages[0], messages
            assert not path.exists(), "锁不可用时不得写入（跳过本次 best-effort）"
        finally:
            blocker.release()
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            capabilities.save_snapshot(work, _snapshot_payload("locked", 0, 0))
        assert not caught, [str(w.message) for w in caught]
        assert json.loads(path.read_text(encoding="utf-8"))["skills"]["probe"] \
            == "locked-0"
        _assert_no_snapshot_tmp(work)
    print("✅ C12 锁超时有界（告警后跳过、不挂死；释放后可正常写）")


def test_c13_replace_retry_transient_target_hold():
    """C13 目标短暂占用：Windows 真实持有目标文件期间 save 必须最终成功。"""
    if os.name != "nt":
        print("✅ C13 目标短暂占用（非 Windows 跳过——POSIX replace 原子恒成功）")
        return
    with tempfile.TemporaryDirectory(prefix="caps_hold_") as tmp:
        work = Path(tmp)
        path = capabilities.capabilities_snapshot_path(work)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"version": 1, "skills": {"seed": "h"}}),
                        encoding="utf-8")
        ready = threading.Event()
        released = threading.Event()

        def holder() -> None:
            fh = open(path, "rb")     # Windows：打开目标 ⇒ os.replace WinError 5
            ready.set()
            try:
                time.sleep(0.12)      # 覆盖 replace_with_retry 的退避窗口
            finally:
                fh.close()
                released.set()

        th = threading.Thread(target=holder, name="caps-hold", daemon=True)
        th.start()
        assert ready.wait(timeout=10), "占用线程未就绪"
        payload = _snapshot_payload("hold", 0, 0)
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            capabilities.save_snapshot(work, payload)
        th.join(timeout=10)
        assert released.is_set() and not th.is_alive(), "占用线程未释放"
        assert not caught, [str(w.message) for w in caught]
        assert json.loads(path.read_text(encoding="utf-8")) == payload
        _assert_no_snapshot_tmp(work)
    print("✅ C13 目标短暂占用时 replace_with_retry 最终成功（Windows 实测）")


def test_c14_lock_reacquired_after_process_exit_or_crash():
    """C14 子进程持锁后正常退出/被强杀：OS 释放锁，父进程可重新获取并写入。"""
    ctx = multiprocessing.get_context("spawn")
    for mode in ("exit", "terminate"):
        with tempfile.TemporaryDirectory(prefix=f"caps_lock_{mode}_") as tmp:
            work = Path(tmp)
            ready = work / "lock_ready"
            proc = ctx.Process(target=_mp_lock_holder_worker,
                               args=(str(work), mode))
            proc.start()
            try:
                _wait_path_ready(ready)
                if mode == "exit":
                    proc.join(timeout=120)
                    assert not proc.is_alive(), "持锁子进程未退出"
                    assert proc.exitcode == 0, f"退出码异常：{proc.exitcode}"
                else:
                    proc.terminate()
                    proc.join(timeout=30)
                    assert not proc.is_alive(), "持锁子进程未被强杀"
            finally:
                if proc.is_alive():
                    proc.terminate()
                    proc.join(timeout=30)
            lock_path = capabilities.capabilities_snapshot_path(work).with_name(
                capabilities._LOCK_FILENAME)
            started = time.monotonic()
            lock = FileLock(lock_path, timeout=5.0)
            lock.acquire()
            elapsed = time.monotonic() - started
            try:
                assert elapsed < 5.0, f"锁未随进程退出释放：{elapsed:.2f}s"
            finally:
                lock.release()
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always")
                capabilities.save_snapshot(work,
                                           _snapshot_payload("recover", 0, 0))
            assert not caught, [str(w.message) for w in caught]
            assert json.loads(
                capabilities.capabilities_snapshot_path(work)
                .read_text(encoding="utf-8"))["skills"]["probe"] == "recover-0"
            _assert_no_snapshot_tmp(work)
    print("✅ C14 进程退出/被强杀后锁可重新获取（OS 释放；随后写入成功）")


if __name__ == "__main__":
    setup_stdout()
    for fn in (test_c1_paging_helper,
               test_c2_snapshot_and_notices,
               test_c3_skills_baseline_and_changes,
               test_c7_turn_boundary_refreshes_skills_before_notices,
               test_c4_mcp_pagination_and_changes,
               test_c5_mcp_lazy_find_activate,
               test_c6_inject_messages_override,
               test_c8_snapshot_single_instance_roundtrip,
               test_c9_missing_or_malformed_snapshot_returns_empty,
               test_c10_threads_concurrent_save_load,
               test_c11_processes_concurrent_save_load,
               test_c12_lock_timeout_bounded,
               test_c13_replace_retry_transient_target_hold,
               test_c14_lock_reacquired_after_process_exit_or_crash):
        fn()
    print("家族规模化能力测试通过 ✅")
