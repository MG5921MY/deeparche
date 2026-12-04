"""家族规模化能力测试（2026-09-15——A5 快照/变更 + 分页 + MCP lazy）。

覆盖：
- C1 分页助手（切片/计数头/续查页脚/预算保底/空集）
- C2 能力快照与通知（capabilities 模块：读写/对比/摘要截断/取走清空）
- C3 SkillManager 基线语义（首扫不记变更；discover diff 聚合；take_pending）
- C4 MCP 分页与变更（mcp_list/mcp_changes + 聚合表）
- C5 MCP lazy（超阈值不注册 → mcp_find 检索 → 激活走同一注册路径）
"""

import sys
import tempfile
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


if __name__ == "__main__":
    setup_stdout()
    for fn in (test_c1_paging_helper,
               test_c2_snapshot_and_notices,
               test_c3_skills_baseline_and_changes,
               test_c7_turn_boundary_refreshes_skills_before_notices,
               test_c4_mcp_pagination_and_changes,
               test_c5_mcp_lazy_find_activate,
               test_c6_inject_messages_override):
        fn()
    print("家族规模化能力测试通过 ✅")
