"""热重载管理器测试（2026-08-24——tools 级轮询；2026-11-30 P2b always-on）。

覆盖：
1. **探测实时 + 应用挂轮次边界**（轮询只标记 → `apply_pending` 应用）
2. refresh_all 立即刷新生效源（不依赖轮询等待）
3. 间隔下限（防过频无效消耗——1s）
4. 失败容错（refresh 异常不阻断其余/下次重试）
5. always-on：无源管理器仍存在、明确 no sources（不静默成功）
6. 配置矩阵：trigger / sources_mode（extend|replace）/ sources=[] / 旧键 fail
7. 源只有 tools/mcp：tools 用 ToolSourceManager 聚合（user/agent/channel）
"""

import sys
import tempfile
import time
import warnings
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._test_bootstrap import setup_stdout  # 任务E单源

from deeparche.product.orch.hot_reload import HotReloadManager
from deeparche.core.tools import CommandDef, ToolRegistry


def test_poll_marks_then_boundary_applies():
    """轮询**只标记**（探测实时）· **应用挂轮次边界**（2026-10-13 时机改造）。

    用户 2026-10-13 裁定：探测保持实时（5s 轮询——感知不因回合长度延迟），但
    **应用**统一落在回合边界（`apply_pending`——由
    `turn_boundary.flush_turn_boundary` 调用）⇒ 避免回合进行中换 tools
    （"本轮 schema vs 执行"窗口不一致：模型已按旧 schema 生成 tool_calls）。

    本断言钉住三条：
    ① 签名变化 ⇒ **只入 pending、不立即 refresh**；
    ② `apply_pending()` ⇒ 应用（registry 传入 + 视图回填回调 + pending 清空）；
    ③ 应用后基准已更新 ⇒ **不重复标记**。
    """
    with tempfile.TemporaryDirectory() as tmp:
        p = Path(tmp) / "skill.md"
        p.write_text("a", encoding="utf-8")
        refreshed = []
        view_rebuilds = []
        mgr = HotReloadManager(interval=1.0, allowed=["tools"],
                               on_refresh=lambda: view_rebuilds.append(1))
        reg = ToolRegistry()

        def _sig():
            return p.stat().st_mtime

        def _refresh(registry):
            refreshed.append(registry)

        mgr.bind_registry(reg)
        mgr.register("tools", _sig, _refresh)
        mgr.start()
        try:
            time.sleep(1.2)  # 首轮无变化——不触发
            assert not refreshed and not mgr.pending(), "无变化不得触发"
            time.sleep(0.05)
            p.write_text("b", encoding="utf-8")  # 变化
            # **去抖**：首次轮询只记候选——不得立即标记
            time.sleep(1.2)
            assert not mgr.pending(), "去抖失败：首次见到新签名即标记"
            # 连续第二次一致 ⇒ 标记（**仍不应用**——应用在轮次边界）
            deadline = time.time() + 4
            while not mgr.pending() and time.time() < deadline:
                time.sleep(0.2)
            assert mgr.pending() == ["tools"], f"应标记待应用：{mgr.pending()}"
            assert not refreshed, "探测阶段**不得**立即 refresh（时机改造）"
            applied = mgr.apply_pending()        # 轮次边界应用
            assert applied == ["tools"], applied
            assert refreshed, "应触发 refresh"
            # 刷新在**副本**上进行 ⇒ refresh 收到的是副本实例；原对象**不被触碰**
            _seen = refreshed[-1]
            assert isinstance(_seen, type(reg)) and _seen is not reg, \
                "刷新应在副本上进行（原对象不被触碰——并发修复）"
            assert view_rebuilds, "应用后应触发视图回填回调"
            assert not mgr.pending(), "应用后 pending 应清空"
            time.sleep(1.3)                      # 基准已更新 ⇒ 不重复
            assert not mgr.pending(), "同签名不得重复标记"
        finally:
            mgr.stop()
    print("✅ 轮询标记 + 边界应用（探测不立即 refresh；应用后不重复标记）")


def test_refresh_all_immediate():
    """refresh_all 立即刷新生效源（不依赖轮询等待——显式触发）。"""
    calls = []
    mgr = HotReloadManager(interval=60.0, allowed=["tools", "mcp"])
    reg = ToolRegistry()

    def _sig():
        return "s"

    def _r1(registry):
        calls.append("tools")

    def _r2(registry):
        calls.append("mcp")

    mgr.bind_registry(reg)
    mgr.register("tools", _sig, _r1)
    mgr.register("mcp", _sig, _r2)
    mgr.refresh_all(reg)
    assert calls == ["mcp", "tools"], calls
    print("✅ refresh_all 立即刷新生效源（按源名排序——不依赖轮询）")


def test_interval_floor():
    """间隔下限 1s（防过频无效轮询消耗）。"""
    mgr = HotReloadManager(interval=0.1)
    assert mgr._interval == 1.0, f"下限 1s: {mgr._interval}"
    mgr2 = HotReloadManager(interval=5.0)
    assert mgr2._interval == 5.0
    print("✅ 间隔下限（0.1→1.0 强制——5.0 保持）")


def test_refresh_error_tolerant():
    """refresh 异常容错（不阻断其余源——下次变化重试）。"""
    calls = []
    mgr = HotReloadManager(interval=60.0, allowed=["tools", "mcp"])
    reg = ToolRegistry()
    seq = {"n": 0}

    def _sig():
        return seq["n"]

    def _r_bad(registry):
        raise RuntimeError("boom")

    def _r_ok(registry):
        calls.append("ok")

    mgr.bind_registry(reg)
    mgr.register("mcp", _sig, _r_bad)
    mgr.register("tools", _sig, _r_ok)
    seq["n"] = 1  # 变化
    mgr.refresh_all(reg)  # bad 异常被吞——ok 正常执行
    assert calls == ["ok"], calls
    # refresh_all 无条件刷新（显式触发——不依赖签名比较——防重复由轮询
    # _poll 的基准比较负责——测试 1 已覆盖）
    mgr.refresh_all(reg)
    assert calls == ["ok", "ok"], "refresh_all 无条件刷新（显式触发语义）"
    print("✅ 失败容错（单源异常不阻断——refresh_all 无条件显式刷新）")


def test_on_refresh_and_error_callbacks():
    """2026-09-14：on_refresh 视图回填回调 + on_error 可见告警。

    背景：loop.tools 是过滤副本——refresh 只改 master，必须回调重建视图，
    否则热重载静默无效；失败此前全静默。
    """
    events = []
    errors = []
    mgr = HotReloadManager(
        interval=60.0, allowed=["tools", "mcp"],
        on_refresh=lambda: events.append("view"),
        on_error=lambda name, exc: errors.append((name, str(exc))))
    reg = ToolRegistry()

    def _sig():
        return "s"

    def _ok(registry):
        pass

    def _bad(registry):
        raise RuntimeError("boom")

    mgr.bind_registry(reg)
    mgr.register("tools", _sig, _ok)
    mgr.register("mcp", _sig, _bad)
    mgr.refresh_all(reg)
    assert events == ["view"], f"刷新成功后应回调视图重建: {events}"
    assert errors and errors[-1][0] == "mcp", f"失败应上报告警: {errors}"
    # 全部失败 → 不回调视图重建（避免无意义重建）
    events.clear()
    errors.clear()
    mgr2 = HotReloadManager(
        interval=60.0, allowed=["mcp"],
        on_refresh=lambda: events.append("x"),
        on_error=lambda name, exc: errors.append((name, str(exc))))
    mgr2.bind_registry(reg)
    mgr2.register("mcp", _sig, _bad)
    mgr2.refresh_all(reg)
    assert not events and errors, (events, errors)
    print("✅ on_refresh/on_error 回调（视图回填 + 失败可见）")


def test_tools_source_signature_and_refresh():
    """tools 源（P2b）：ToolSourceManager 聚合用户工具——签名覆盖包内 *.py；
    刷新注销改名旧工具（scope="user" 归属——此前无写入点=死条件）。

    0.15.0 现场冒烟暴露：签名只看 tool.toml（改 entry 不触发）；注销
    恒不匹配（改名/删除残留旧定义）。
    """
    from deeparche.product.orch.app import _hot_reload_sources
    from deeparche.product.tools.registry import ToolSourceManager

    with tempfile.TemporaryDirectory() as tmp:
        pkg = Path(tmp) / "tools" / "probe"
        pkg.mkdir(parents=True)
        spec = "tools/probe/tool.toml"
        (pkg / "tool.toml").write_text(
            '[tool]\nname = "probe"\nprefix = true\ntools = ["x"]\ncommands = []\nconfig_requires = []\nentry = "entry.py:register"\n',
            encoding="utf-8")
        (pkg / "entry.py").write_text(
            'def register(registry, *, work_dir, tools_config=None):\n'
            '    registry.add(name="x", description="探针",\n'
            '                 fn=lambda: "v1", read_only=True)\n',
            encoding="utf-8")
        (pkg / "README.md").write_text("doc\n", encoding="utf-8")

        tool_sources = ToolSourceManager()
        sources = _hot_reload_sources(
            tool_sources, {"mgr": None}, {"paths": [spec]}, tmp, [])
        assert set(sources) == {"tools", "mcp"}, sorted(sources)
        sig_fn, refresh_fn = sources["tools"]

        reg = ToolRegistry()
        refresh_fn(reg)  # 初次装载（与轮询刷新同一路径）
        assert reg.has("probe__x"), "初次装载应注册 probe_x"
        assert reg._tools["probe__x"].scope == "user", "应盖归属戳记"

        base = sig_fn()
        time.sleep(0.05)
        (pkg / "README.md").write_text("doc v2\n", encoding="utf-8")
        assert sig_fn() == base, "README 不触发（粒度=包内 *.py）"

        time.sleep(0.05)
        (pkg / "tool.toml").write_text(
            '[tool]\nname = "probe"\nprefix = true\ntools = ["y"]\ncommands = []\n'
            'config_requires = []\nentry = "entry.py:register"\n',
            encoding="utf-8")
        (pkg / "entry.py").write_text(
            'def register(registry, *, work_dir, tools_config=None):\n'
            '    registry.add(name="y", description="探针",\n'
            '                 fn=lambda: "v2", read_only=True)\n',
            encoding="utf-8")
        assert sig_fn() != base, "entry.py 改动应触发签名变化"
        refresh_fn(reg)
        assert reg.has("probe__y"), "新工具应注册"
        assert not reg.has("probe__x"), "改名旧工具应被注销（归属戳记）"
        assert reg.execute("probe__y", {}) == "v2"
    print("✅ tools 源（manager 聚合 + 签名粒度 + 归属注销——改名不残留）")


def test_no_separate_agent_hooks_or_skills_sources():
    """P2b：源只有 tools/mcp；agent/user_tools/skills/hooks 不再是源。"""
    from deeparche.product.orch.app import _hot_reload_sources
    from deeparche.product.tools.registry import ToolSourceManager

    with tempfile.TemporaryDirectory() as tmp:
        sources = _hot_reload_sources(
            ToolSourceManager(), {"mgr": None}, {}, tmp, [])
        assert set(sources) == {"tools", "mcp"}, sorted(sources)
        for old in ("agent", "user_tools", "skills", "hooks"):
            assert old not in sources, f"{old} 不得再是热重载源"
    print("✅ 源集合只有 tools/mcp（agent/user_tools/skills/hooks 已删除）")


def test_mcp_source_failure_is_visible():
    """mcp 源：manager 未装配/聚合失败必须**抛错**（不静默成成功）。"""
    from deeparche.core.tools import ToolRegistry
    from deeparche.product.orch.app import _hot_reload_sources
    from deeparche.product.tools.registry import ToolSourceManager

    with tempfile.TemporaryDirectory() as tmp:
        sources = _hot_reload_sources(
            ToolSourceManager(), {"mgr": None}, {}, tmp, [])
        assert "mcp" in sources, sorted(sources)
        try:
            sources["mcp"][1](ToolRegistry())
        except RuntimeError as exc:
            assert "未装配" in str(exc), exc
        else:
            raise AssertionError("MCP 管理器缺失未 fail-visible")

        class _FailMgr:
            def __init__(self):
                self._registry = ToolRegistry()
                self.prepared = 0

            @property
            def registry(self):
                return self._registry

            def prepare_reconcile_configs(
                    self, global_servers, agent_servers, *, agent_scope,
                    build, parallel=True):
                assert agent_scope.startswith("agent:"), agent_scope
                self.prepared += 1
                raise RuntimeError("boom")

        fm = _FailMgr()
        original = fm.registry
        sources2 = _hot_reload_sources(
            ToolSourceManager(), {"mgr": fm}, {}, tmp, [])
        work = ToolRegistry()
        try:
            sources2["mcp"][1](work)
        except RuntimeError as exc:
            assert "MCP 聚合同步失败（事务）" in str(exc), exc
            assert "boom" in str(exc), exc
        else:
            raise AssertionError("MCP 聚合失败未 fail-visible")
        assert fm.prepared == 1, "MCP 刷新必须走事务 prepare 入口"
        assert fm.registry is original, "失败后 manager 不得触碰原注册表"
    print("✅ mcp 源失败可见（未装配/事务失败均抛错，不静默）")


def test_always_on_manager_no_sources():
    """always-on + replace+[]：管理器仍存在、可查询；明确 no sources。"""
    reg = ToolRegistry()
    mgr = HotReloadManager(interval=60.0, trigger="auto", allowed=[])
    mgr.bind_registry(reg)
    mgr.start()
    try:
        assert mgr._thread is None, "无源不应启动轮询线程"
        assert mgr.allowed_sources() == [], mgr.allowed_sources()
        report = mgr.reload(None)
        assert report.summary() == "热重载：no sources（无可用热重载源）", \
            report.summary()
        explicit = mgr.reload(["tools"])
        assert "tools" in explicit.skipped, explicit
        assert "no sources" in explicit.skipped["tools"], explicit.skipped
        assert mgr.apply_pending() == []
    finally:
        mgr.stop()
    print("✅ always-on 无源管理器（存在可查询；no sources 明确可见）")


def test_stop_idempotent():
    """stop 幂等（多次调用安全——线程终止）。"""
    mgr = HotReloadManager(interval=1.0)
    mgr.start()
    mgr.stop()
    mgr.stop()  # 幂等
    assert mgr._thread is None
    print("✅ stop 幂等")


def test_turn_boundary_applies_hot_reload():
    """**接线锁**：`flush_turn_boundary` 应用待变更（2026-10-13 时机改造）。

    应用时机落在**回合边界**（用户裁定），而回合边界的**单源**是
    `turn_boundary.flush_turn_boundary`（A2/A3 收尾时建成——CLI 与服务面共享）。
    本断言钉住"该函数确实调了 `hot_reload_manager.apply_pending()`"——防回潮
    （否则探测到的变更永远停在 pending，热更新静默失效）。
    """
    from deeparche.product.orch.turn_boundary import flush_turn_boundary

    class _Hot:
        def __init__(self) -> None:
            self.called = 0

        def apply_pending(self) -> list[str]:
            self.called += 1
            return ["tools"]

    class _Components:
        hot_reload_manager = _Hot()

    lines = flush_turn_boundary(components=_Components())
    assert _Components.hot_reload_manager.called == 1, "回合边界未应用待变更"
    # 结构化行：`apply` = **机制提示**（不落盘、不按用户消息渲染——2026-10-13）
    assert [k for k, _ in lines] == ["apply"], lines
    assert any("tools" in t for _, t in lines), lines
    print("✅ 回合边界应用热重载（flush_turn_boundary → apply_pending 接线）")


def test_registry_snapshot_restore_inplace():
    """`ToolRegistry.snapshot/restore` —— **原地**回退（热重载兜底基础）。

    为什么需要（与 `clone()` 的分工）：热重载刷新某源若**中途失败**，注册表会停在
    "半新半旧"；`clone()` 返回**新实例**（视图构建用）无法写回**同一对象**，而
    `loop.tools` 与既有视图持有的是同一份引用 ⇒ 必须有"原地恢复"的数据来源。
    用户裁定：失败 ⇒ **回退内存旧版本**（磁盘文件不动）。
    """
    from deeparche.core.tools import ToolRegistry

    reg = ToolRegistry()
    reg._tools["x"] = object()
    reg._commands["c"] = object()
    snap = reg.snapshot()
    # 模拟"刷新到一半"：旧条目被清、新条目已进
    reg._tools.clear()
    reg._commands.clear()
    reg._tools["y"] = object()
    reg.restore(snap)                      # 回退（**同一对象**被恢复）
    assert set(reg._tools) == {"x"}, reg._tools
    assert set(reg._commands) == {"c"}, reg._commands
    # 快照是"取时点"的内容——后续变化不影响已取的快照
    assert set(snap["tools"]) == {"x"}, snap
    print("✅ ToolRegistry 原地快照/回退（对象身份不变；磁盘文件不动）")


def test_resolve_config_validation():
    """配置矩阵 + **fail-visible**（P2b：trigger/sources_mode/extend/replace）。"""
    from deeparche.product.orch.hot_reload import (
        VALID_SOURCES,
        VALID_SOURCES_MODES,
        VALID_TRIGGERS,
        resolve_config,
    )

    assert VALID_SOURCES == ("tools", "mcp"), VALID_SOURCES
    assert VALID_SOURCES_MODES == ("extend", "replace"), VALID_SOURCES_MODES
    assert VALID_TRIGGERS == ("auto", "manual"), VALID_TRIGGERS

    d = resolve_config({})
    assert d == {"trigger": "auto", "sources_mode": "extend",
                 "configured": [], "sources": ["tools", "mcp"],
                 "interval": 5.0}, d
    # extend：内置基线 + 声明（声明 mcp 已在基线内 ⇒ 去重）
    d2 = resolve_config({"hot_reload_trigger": "manual",
                         "hot_reload_sources": ["mcp"],
                         "hot_reload_interval": 9})
    assert d2["trigger"] == "manual" and d2["sources"] == ["tools", "mcp"], d2
    assert d2["interval"] == 9.0, d2
    # replace：只用声明；[] = 无源（显式关闭）
    assert resolve_config({"hot_reload_sources_mode": "replace"})["sources"] == []
    assert resolve_config({
        "hot_reload_sources_mode": "replace",
        "hot_reload_sources": ["mcp"]})["sources"] == ["mcp"]
    assert resolve_config({
        "hot_reload_sources_mode": "replace",
        "hot_reload_sources": ["tools"]})["sources"] == ["tools"]
    # 旧键 fail-visible（0 兼容——不读、不迁移、不静默忽略）
    for legacy in ({"hot_reload": True},
                   {"hot_reload": False},
                   {"hot_reload_mode": "manual"}):
        try:
            resolve_config(legacy)
        except ValueError:
            pass
        else:
            raise AssertionError(f"旧键未 fail-visible：{legacy}")
    # 未知/旧 source 名、非法枚举、非法类型 fail-visible
    for _bad in ({"hot_reload_sources": ["skills"]},
                 {"hot_reload_sources": ["user_tools"]},
                 {"hot_reload_sources": ["agent"]},
                 {"hot_reload_sources": ["hooks"]},
                 {"hot_reload_sources": ["nope"]},
                 {"hot_reload_sources": "tools"},
                 {"hot_reload_trigger": "sometimes"},
                 {"hot_reload_sources_mode": "all"},
                 {"hot_reload_interval": "abc"}):
        try:
            resolve_config(_bad)
        except ValueError:
            pass
        else:
            raise AssertionError(f"非法配置未报错（应 fail-visible）：{_bad}")
    print("✅ 热重载配置矩阵（extend/replace/[]/旧键/非法 source 全 fail-visible）")


def test_skills_not_hot_reload_source():
    """P1/P2b：真实 SkillManager 在场时源集**不得**产出 skills 源。

    skills 由 `SkillManager.refresh_if_changed` 独立懒刷新（skill_*/`/skills`/
    回合边界）——不属于 tools hot_reload（工具 schema 不变）。
    """
    from deeparche.builtin.skills import SkillManager
    from deeparche.product.orch.app import _hot_reload_sources
    from deeparche.product.tools.registry import ToolSourceManager

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "skills"
        (root / "a").mkdir(parents=True)
        (root / "a" / "SKILL.md").write_text(
            "---\nname: a\ndescription: d-a\n---\n内容", encoding="utf-8")
        mgr = SkillManager([str(root)], work_dir=str(root))
        mgr.discover()
        sources = _hot_reload_sources(
            ToolSourceManager(), {"mgr": None}, {}, tmp, [])
        assert "skills" not in sources, sorted(sources)
        assert set(sources) == {"tools", "mcp"}, sorted(sources)
        # 源集构建后 skills 仍由 manager 独立懒刷新
        (root / "b").mkdir()
        (root / "b" / "SKILL.md").write_text(
            "---\nname: b\ndescription: d-b\n---\n内容", encoding="utf-8")
        assert mgr.refresh_if_changed() is True
        assert {s.name for s in mgr.list_skills()} == {"a", "b"}
        assert "skills" not in sources, sorted(sources)
    print("✅ skills 不在工具热重载源（真实 manager 在场；仍独立懒刷新）")


def test_reload_rolls_back_on_failure():
    """`reload` **逐源快照回退**（失败 ⇒ 内存旧版本；一源失败不影响其余）。"""
    from deeparche.core.tools import ToolRegistry
    from deeparche.product.orch.hot_reload import HotReloadManager

    reg = ToolRegistry()
    reg.add(name="keep", description="d", parameters={}, fn=lambda: "")
    mgr = HotReloadManager(interval=60.0, allowed=["tools", "mcp"])
    mgr.bind_registry(reg)

    def _sig():
        return "s"

    def _bad(registry):
        registry._tools.clear()          # 模拟"刷新到一半"：清空后失败
        raise RuntimeError("探针失败")

    def _ok(registry):
        registry.add(name="new", description="d", parameters={}, fn=lambda: "")

    mgr.register("mcp", _sig, _bad)
    mgr.register("tools", _sig, _ok)
    rep = mgr.reload(None)
    assert "mcp" in rep.failed, rep
    # 失败 ⇒ **丢弃副本** ⇒ 原对象**从未被触碰**
    assert rep.rolled_back == ["mcp"], rep
    assert "keep" in reg._tools, f"原对象不应被失败源触碰：{sorted(reg._tools)}"
    assert rep.ok == ["tools"] and "new" in reg._tools, (rep, sorted(reg._tools))
    print("✅ reload 副本刷新（失败丢副本=零成本回退 + 原对象零触碰；一源失败不影响其余）")


def test_reload_preserves_command_surface():
    """P0 回归（RES-000093 / P2a）：`/reload` 后命令面必须仍可用。"""
    reg = ToolRegistry()
    reg.add(name="keep_tool", description="d", fn=lambda: "v1")
    reg.add_command(CommandDef("/keep", "保留命令", lambda ctx, arg: None,
                               aliases=("/keep-alias",)))
    mgr = HotReloadManager(interval=60.0, allowed=["tools"])
    mgr.bind_registry(reg)

    def _sig():
        return "s"

    def _refresh(work):
        work.unregister("keep_tool")
        work.add(name="fresh_tool", description="d", fn=lambda: "v2")
        work.add_command(CommandDef("/added", "新命令", lambda ctx, arg: None))

    mgr.register("tools", _sig, _refresh)
    rep = mgr.reload(["tools"])
    assert rep.ok == ["tools"], rep
    assert reg.names == ["fresh_tool"], reg.names
    assert reg.find_command("/keep") is not None, "reload 后旧命令丢失"
    assert reg.find_command("/keep-alias") is not None, "reload 后别名丢失"
    assert reg.find_command("/added") is not None, "reload 新增命令未接管"
    # 关键回归：reload 后命令仍可被 CLI 解析（非未知命令）
    assert reg.find_command("/keep").handler is not None

    # 失败源：副本丢弃 ⇒ 命令面保持（不受失败刷新中的 clear 影响）
    def _bad(work):
        work._commands.clear()
        work._tools.clear()
        raise RuntimeError("探针失败")

    mgr2 = HotReloadManager(interval=60.0, allowed=["tools"])
    mgr2.bind_registry(reg)
    mgr2.register("tools", _sig, _bad)
    rep2 = mgr2.reload(["tools"])
    assert "tools" in rep2.failed, rep2
    assert reg.find_command("/keep") is not None
    assert reg.find_command("/added") is not None
    assert reg.names == ["fresh_tool"], reg.names
    print("✅ /reload 命令面保留（P0 回归；失败刷新不影响命令面）")


def test_manual_mode_no_thread_and_source_boundary():
    """manual 档**不启线程**（零后台开销）+ 生效源集合是**硬边界**。"""
    from deeparche.core.tools import ToolRegistry
    from deeparche.product.orch.hot_reload import HotReloadManager

    reg = ToolRegistry()
    mgr = HotReloadManager(interval=1.0, trigger="manual",
                           allowed=["tools"])
    mgr.bind_registry(reg)
    mgr.register("tools", lambda: "s", lambda r: None)
    mgr.register("mcp", lambda: "m", lambda r: None)
    mgr.start()
    assert mgr._thread is None, "manual 档不得启动轮询线程"
    assert mgr.allowed_sources() == ["tools"], mgr.allowed_sources()
    rep = mgr.reload(["tools", "mcp", "nope"])
    assert rep.ok == ["tools"], rep
    assert "mcp" in rep.skipped and "nope" in rep.skipped, rep
    assert "不在生效源集合内" in rep.skipped["mcp"], rep.skipped
    assert "非法源" in rep.skipped["nope"], rep.skipped
    print("✅ manual 档不启线程 + 源集合硬边界（集合外/非法源带原因）")


def test_registry_never_shows_partial_state():
    """读方在刷新期间**绝不**观测到中间态（**确定性判据**——不依赖竞态）。"""
    from deeparche.core.tools import ToolRegistry
    from deeparche.product.orch.hot_reload import HotReloadManager

    n_tools = 20
    reg = ToolRegistry()
    for i in range(n_tools):
        reg.add(name=f"t{i}", description="d", parameters={}, fn=lambda: "")
    mgr = HotReloadManager(interval=60.0, allowed=["tools"])
    mgr.bind_registry(reg)

    observed: list[int] = []

    def _refresh(work):                  # 批量变更：清空 → （期间读原面）→ 重填
        work._tools.clear()
        observed.append(len(reg.list_schemas()))
        for i in range(n_tools):
            work.add(name=f"t{i}", description="d", parameters={}, fn=lambda: "")
        observed.append(len(reg.list_schemas()))

    mgr.register("tools", lambda: "sig", _refresh)
    rep = mgr.reload(["tools"])
    assert rep.ok == ["tools"], rep
    assert observed == [n_tools, n_tools], (
        f"刷新期间读方观测到 {observed}（应只见完整旧面 {n_tools}）"
        f"——副本刷新 / 一次替换未生效")
    # 接管后：新面（内容等价）+ 原对象身份不变
    assert len(reg.list_schemas()) == n_tools, "接管后应为完整新面"
    print("✅ 读方零中间态（刷新途中读原面=完整旧面；接管后=完整新面）")


def test_hot_reload_applied_inject_messages():
    """D2（2026-10-16）：热重载应用文案**可配** + 未配置**逐字节不变**。

    可配的**只有文案**：`wrap("hot_reload", ...)` 的 marker 是**协议**——面按它把
    该行归因为系统通知（并以系统样式而非"用户消息"呈现）⇒ 不在配置面内。
    期望值写死字面量（含 marker）：这条同时锁住"文案可改"与"marker 不可改"。
    """
    from deeparche.product.orch.turn_boundary import flush_turn_boundary

    class _Hot:
        def apply_pending(self) -> list[str]:
            return ["tools", "mcp"]

    class _Components:
        hot_reload_manager = _Hot()

    expect = ('<system_notice kind="hot_reload">\n'
              '工具面已应用变更：tools, mcp（下一回合生效）\n'
              '</system_notice>')
    got = flush_turn_boundary(components=_Components())[0][1]
    assert got == expect, f"\n got={got!r}\nwant={expect!r}"
    # 空串 = 内置默认；他键不影响本行
    assert flush_turn_boundary(
        components=_Components(),
        inject_messages={"hot_reload_applied": ""})[0][1] == expect
    assert flush_turn_boundary(
        components=_Components(),
        inject_messages={"goal_inject": "x"})[0][1] == expect
    # 覆盖生效：`{names}` 由消费方填（覆盖方只改措辞，不知道本次应用了哪些源）
    over = flush_turn_boundary(
        components=_Components(),
        inject_messages={"hot_reload_applied": "RL {names}"})[0][1]
    assert over == ('<system_notice kind="hot_reload">\n'
                    'RL tools, mcp\n'
                    '</system_notice>'), over
    assert "hot_reload" in over, "wrap marker 是协议——覆盖文案不得改变它"
    print("✅ 热重载应用文案可配（hot_reload_applied 覆盖生效 + 未覆盖逐字节不变）")


def test_hot_reload_identity_in_system():
    """0.46：hot reload 身份固定 system 原位（新 epoch）。"""
    from deeparche.core.context import ContextManager, SystemPromptSpec
    from deeparche.product.orch.agents import (
        apply_identity_transition,
        wrap_agent_prompt,
    )

    class _Session:
        def __init__(self, spec):
            self.system_spec = spec
            self.system_message = spec.render()
            self.checkpoint = {}

        def _bind_system_spec(self, spec):
            self.system_spec = spec
            self.system_message = spec.render()

    class _Loop:
        def __init__(self, ctx):
            self.context = ctx

        def bind_context(self, ctx):
            self.context = ctx

    class _Preset:
        name = "hot"
        description = "热重载"
        path = None

    spec = SystemPromptSpec.from_sections({
        "identity": wrap_agent_prompt("旧倾向"),
        "environment": "ENV",
    })
    ctx = ContextManager("", spec=spec)
    session = _Session(spec)
    loop = _Loop(ctx)

    # system：identity 原位替换；不得写 user 注入
    apply_identity_transition(loop, ctx, session, _Preset(), "新倾向")
    assert "新倾向" in ctx.system_message and "旧倾向" not in ctx.system_message
    assert ctx.system_message.index("新倾向") < ctx.system_message.index("ENV")
    assert not [p for p in ctx.list_persistent() if "agent-prompt" in p["text"]]

    print("✅ hot reload identity：system 原位（无 user 锚点）")


def _mcp_source_with_fake(tmp: str, mgr: object):
    from deeparche.product.orch.app import _hot_reload_sources
    from deeparche.product.tools.registry import ToolSourceManager

    return _hot_reload_sources(
        ToolSourceManager(), {"mgr": mgr}, {}, tmp, [])["mcp"]


def test_mcp_refresh_uses_work_and_commits():
    """mcp 源：事务在 work 上注册，成功由 HotReloadManager 一次 restore 接管。"""
    from deeparche.product.orch.hot_reload import HotReloadManager

    class _Tx:
        def __init__(self, mgr):
            self.mgr = mgr
            self.aborted = False

        def stage(self):
            self.mgr.staged = True

        def commit(self, registry):
            self.mgr.commit_target = registry
            registry.unregister_scope("mcp__srv")
            registry.add(
                name="mcp__srv__new", description="新", fn=lambda: "new",
                scope="mcp__srv")
            return [("srv", True, "")]

        def abort(self):
            self.aborted = True

    class _Mgr:
        def __init__(self, original):
            self._registry = original
            self.staged = False
            self.commit_target = None
            self.tx = None

        @property
        def registry(self):
            return self._registry

        def prepare_reconcile_configs(
                self, global_servers, agent_servers, *, agent_scope,
                build, parallel=True):
            self.tx = _Tx(self)
            return self.tx

    original = ToolRegistry()
    original.add(name="keep", description="保留", fn=lambda: "keep")
    original.add(name="mcp__srv__old", description="旧", fn=lambda: "old",
                 scope="mcp__srv")
    mgr = _Mgr(original)
    with tempfile.TemporaryDirectory() as tmp:
        source = _mcp_source_with_fake(tmp, mgr)
    hot = HotReloadManager(interval=60.0, allowed=["mcp"])
    hot.bind_registry(original)
    hot.register("mcp", source[0], source[1])
    rep = hot.reload(["mcp"])
    assert rep.ok == ["mcp"], (rep.ok, rep.failed, rep.skipped)
    assert mgr.staged, "必须先 stage"
    assert mgr.commit_target is not original, "commit 目标必须是 work registry"
    assert not mgr.tx.aborted, "成功后不得 abort"
    assert mgr.registry is original, "manager 不得改绑到 work"
    assert set(original.names) == {"keep", "mcp__srv__new"}, original.names
    print("✅ mcp 刷新（work 目标 + 事务提交 + manager 保持 original）")


def test_mcp_refresh_failure_keeps_old_surface():
    """mcp 事务失败：abort 后原运行态/原注册表保持（旧工具面不变）。"""
    from deeparche.product.orch.hot_reload import HotReloadManager

    class _Tx:
        def __init__(self, mgr):
            self.mgr = mgr
            self.aborted = False

        def stage(self):
            self.mgr.staged = True

        def commit(self, registry):
            self.mgr.commit_target = registry
            registry.unregister_scope("mcp__srv")
            raise RuntimeError("restart boom")

        def abort(self):
            self.aborted = True

    class _Mgr:
        def __init__(self, original):
            self._registry = original
            self.staged = False
            self.commit_target = None
            self.tx = None

        @property
        def registry(self):
            return self._registry

        def prepare_reconcile_configs(
                self, global_servers, agent_servers, *, agent_scope,
                build, parallel=True):
            self.tx = _Tx(self)
            return self.tx

    original = ToolRegistry()
    original.add(name="keep", description="保留", fn=lambda: "keep")
    original.add(name="mcp__srv__old", description="旧", fn=lambda: "old",
                 scope="mcp__srv")
    mgr = _Mgr(original)
    with tempfile.TemporaryDirectory() as tmp:
        source = _mcp_source_with_fake(tmp, mgr)
        hot = HotReloadManager(interval=60.0, allowed=["mcp"])
        hot.bind_registry(original)
        hot.register("mcp", source[0], source[1])
        rep = hot.reload(["mcp"])
    assert "mcp" in rep.failed, rep
    assert rep.rolled_back == ["mcp"], rep
    assert mgr.tx.aborted, "失败必须 abort 事务"
    assert mgr.registry is original, mgr.registry
    assert set(original.names) == {"keep", "mcp__srv__old"}, \
        f"失败后旧工具面必须保持: {original.names}"
    print("✅ mcp 刷新失败（事务 abort；原运行态/旧工具面保持）")


def test_tools_package_refresh_commands_aliases_no_residue():
    """user 包热重载：tools+commands+aliases 经 RegistrationPlan 整包替换/退役。"""
    from deeparche.product.orch.hot_reload import HotReloadManager

    with tempfile.TemporaryDirectory() as tmp:
        pkg = Path(tmp) / "tools" / "probe"
        pkg.mkdir(parents=True)
        spec = "tools/probe/tool.toml"
        (pkg / "tool.toml").write_text(
            '[tool]\nname = "probe"\nprefix = true\ntools = ["x"]\n'
            'commands = ["/probe"]\nconfig_requires = []\n'
            'entry = "entry.py:register"\n', encoding="utf-8")
        (pkg / "entry.py").write_text(
            'from deeparche.core.tools import CommandDef\n'
            'def register(registry, *, work_dir, tools_config=None):\n'
            '    registry.add(name="x", description="v1", fn=lambda: "v1")\n'
            '    registry.add_command(CommandDef("/probe", "旧命令", '
            'lambda ctx, arg: None, aliases=("/p1",)))\n', encoding="utf-8")

        from deeparche.product.orch.app import _hot_reload_sources
        from deeparche.product.tools.registry import ToolSourceManager

        sources = _hot_reload_sources(
            ToolSourceManager(), {"mgr": None}, {"paths": [spec]}, tmp, [])
        reg = ToolRegistry()
        sources["tools"][1](reg)              # 初次装载（建立 catalog/scope）
        assert "probe__x" in reg.names
        assert reg.find_command("/probe") is not None
        assert reg.find_command("/p1") is not None

        hot = HotReloadManager(interval=60.0, allowed=["tools"])
        hot.bind_registry(reg)
        hot.register("tools", sources["tools"][0], sources["tools"][1])

        # 同包替换：tool/command/alias 全部换新；旧名不得残留。
        (pkg / "tool.toml").write_text(
            '[tool]\nname = "probe"\nprefix = true\ntools = ["y"]\n'
            'commands = ["/probe2"]\nconfig_requires = []\n'
            'entry = "entry.py:register"\n', encoding="utf-8")
        (pkg / "entry.py").write_text(
            'from deeparche.core.tools import CommandDef\n'
            'def register(registry, *, work_dir, tools_config=None):\n'
            '    registry.add(name="y", description="v2", fn=lambda: "v2")\n'
            '    registry.add_command(CommandDef("/probe2", "新命令", '
            'lambda ctx, arg: None, aliases=("/p2",)))\n', encoding="utf-8")
        rep = hot.reload(["tools"])
        assert rep.ok == ["tools"], (rep.ok, rep.failed)
        assert "probe__y" in reg.names and "probe__x" not in reg.names, reg.names
        assert reg.find_command("/probe") is None, "旧命令残留"
        assert reg.find_command("/p1") is None, "旧别名残留"
        assert reg.find_command("/probe2") is not None
        assert reg.find_command("/p2") is not None

        # 删除包：tools + commands + aliases 全部退役。
        (pkg / "tool.toml").unlink()
        (pkg / "entry.py").unlink()
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", RuntimeWarning)
            rep = hot.reload(["tools"])
        assert rep.ok == ["tools"], (rep.ok, rep.failed)
        assert "probe__y" not in reg.names, reg.names
        assert reg.find_command("/probe2") is None, "删除包后命令残留"
        assert reg.find_command("/p2") is None, "删除包后别名残留"
    print("✅ user 包刷新（同包替换/删除：tools+commands+aliases 无残留）")


def test_agent_package_refresh_commands_aliases_no_residue():
    """agent 包注册路径：同包替换/删除同样清 tools+commands+aliases。"""
    from deeparche.product.orch.tools_loader import load_tool_registrars
    from deeparche.product.tools.namespace import make_user_registrar_group

    with tempfile.TemporaryDirectory() as tmp:
        pkg = Path(tmp) / "agent-tools" / "probe"
        pkg.mkdir(parents=True)
        spec = "agent-tools/probe/tool.toml"
        (pkg / "tool.toml").write_text(
            '[tool]\nname = "probe"\nprefix = true\ntools = ["x"]\n'
            'commands = ["/aprobe"]\nconfig_requires = []\n'
            'entry = "entry.py:register"\n', encoding="utf-8")
        (pkg / "entry.py").write_text(
            'from deeparche.core.tools import CommandDef\n'
            'def register(registry, *, work_dir, tools_config=None):\n'
            '    registry.add(name="x", description="v1", fn=lambda: "v1")\n'
            '    registry.add_command(CommandDef("/aprobe", "旧", '
            'lambda ctx, arg: None, aliases=("/ap1",)))\n', encoding="utf-8")

        def _apply(reg):
            regs = load_tool_registrars(
                [spec], tmp, source_prefix="agent_tools/probe")
            make_user_registrar_group(
                regs, source_prefix="agent_tools/probe")(
                reg, work_dir=tmp, tools_config=None)

        reg = ToolRegistry()
        _apply(reg)
        assert "probe__x" in reg.names and reg.find_command("/ap1") is not None

        (pkg / "tool.toml").write_text(
            '[tool]\nname = "probe"\nprefix = true\ntools = ["y"]\n'
            'commands = ["/aprobe2"]\nconfig_requires = []\n'
            'entry = "entry.py:register"\n', encoding="utf-8")
        (pkg / "entry.py").write_text(
            'from deeparche.core.tools import CommandDef\n'
            'def register(registry, *, work_dir, tools_config=None):\n'
            '    registry.add(name="y", description="v2", fn=lambda: "v2")\n'
            '    registry.add_command(CommandDef("/aprobe2", "新", '
            'lambda ctx, arg: None, aliases=("/ap2",)))\n', encoding="utf-8")
        _apply(reg)
        assert "probe__y" in reg.names and "probe__x" not in reg.names, reg.names
        assert reg.find_command("/aprobe") is None
        assert reg.find_command("/ap1") is None
        assert reg.find_command("/aprobe2") is not None
        assert reg.find_command("/ap2") is not None

        (pkg / "tool.toml").unlink()
        (pkg / "entry.py").unlink()
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", RuntimeWarning)
            _apply(reg)
        assert "probe__y" not in reg.names, reg.names
        assert reg.find_command("/aprobe2") is None
        assert reg.find_command("/ap2") is None
    print("✅ agent 包注册路径（替换/删除：tools+commands+aliases 无残留）")


def test_hot_reload_is_product_pack_and_reload_always_on():
    """P4（D7）：hot_reload 由 product:hot_reload pack 提供；/reload 全局命令。"""
    from deeparche.product.api.commands import register_commands
    from deeparche.product.tools.namespace import package_catalog_snapshot
    from deeparche.product.tools.registry import register_product_tools

    with tempfile.TemporaryDirectory() as tmp:
        reg = ToolRegistry()
        register_product_tools(reg, work_dir=tmp, tools_config={})
        register_commands(reg)
        assert "hot_reload" in reg.names, "product:hot_reload pack 未被扫描"
        assert reg.get("hot_reload").scope == "global", \
            reg.get("hot_reload").scope
        entries = {e["package_ref"]: e for e in package_catalog_snapshot(reg)}
        assert entries["product:hot_reload"]["status"] == "enabled", entries
        assert entries["product:hot_reload"]["tools"] == ["hot_reload"], entries
        assert entries["product:hot_reload"]["commands"] == [], entries
        assert "builtin:hot_reload" not in entries, entries
        assert reg.find_command("/reload") is not None, "缺全局 /reload"

        class _Report:
            def summary(self):
                return "ok"

        class _Mgr:
            def reload(self, names=None):
                return _Report()

        from deeparche.product.tools.hot_reload_tool import attach
        attach(reg, _Mgr())
        assert reg.execute("hot_reload", {}) == "ok", "attach 后工具不可用"
    print("✅ hot_reload 是 product:hot_reload pack；/reload 全局注册；attach 后可用")


def test_reload_command_survives_disabled_pack():
    """/reload 不随 product_packs 总闸 / product:hot_reload policy 消失。"""
    from deeparche.product.api.commands import register_commands
    from deeparche.product.tools.registry import register_product_tools

    for cfg in ({"product_packs": False},
                {"policy": {"exclude_packages": ["product:hot_reload"]}}):
        with tempfile.TemporaryDirectory() as tmp:
            reg = ToolRegistry()
            register_product_tools(reg, work_dir=tmp, tools_config=cfg)
            register_commands(reg)
            assert "hot_reload" not in reg.names, (cfg, reg.names)
            assert reg.find_command("/reload") is not None, cfg
    print("✅ product_packs=false / exclude product:hot_reload：工具消失，/reload 仍在")


def test_retired_builtin_hot_reload_fail_visible():
    """旧 builtin:hot_reload 已删除（0 兼容——不做 alias）。"""
    from deeparche.builtin.registry import (
        BUILTIN_PACKAGE_BY_NAME,
        register_builtin_package,
    )
    from deeparche.product.tools.policy import PolicySpec

    assert "hot_reload" not in BUILTIN_PACKAGE_BY_NAME, BUILTIN_PACKAGE_BY_NAME
    try:
        register_builtin_package("hot_reload", ToolRegistry(), ".")
    except ValueError as exc:
        assert "未知 builtin package" in str(exc), exc
    else:
        raise AssertionError("旧 builtin hot_reload 未 fail-visible")
    try:
        PolicySpec.from_tools_config(
            {"policy": {"exclude_packages": ["builtin:hot_reload"]}})
    except ValueError as exc:
        assert "builtin:hot_reload" in str(exc), exc
        assert "product:hot_reload" in str(exc), exc
    else:
        raise AssertionError("旧 builtin:hot_reload 配置未 fail-visible")
    print("✅ 旧 builtin:hot_reload fail-visible（无 alias/双读/迁移）")


if __name__ == "__main__":
    test_poll_marks_then_boundary_applies()
    test_refresh_all_immediate()
    test_interval_floor()
    test_refresh_error_tolerant()
    test_on_refresh_and_error_callbacks()
    test_tools_source_signature_and_refresh()
    test_no_separate_agent_hooks_or_skills_sources()
    test_mcp_source_failure_is_visible()
    test_always_on_manager_no_sources()
    test_stop_idempotent()
    test_turn_boundary_applies_hot_reload()
    test_hot_reload_applied_inject_messages()
    test_registry_snapshot_restore_inplace()
    test_resolve_config_validation()
    test_skills_not_hot_reload_source()
    test_reload_rolls_back_on_failure()
    test_reload_preserves_command_surface()
    test_manual_mode_no_thread_and_source_boundary()
    test_registry_never_shows_partial_state()
    test_hot_reload_identity_in_system()
    test_mcp_refresh_uses_work_and_commits()
    test_mcp_refresh_failure_keeps_old_surface()
    test_tools_package_refresh_commands_aliases_no_residue()
    test_agent_package_refresh_commands_aliases_no_residue()
    test_hot_reload_is_product_pack_and_reload_always_on()
    test_reload_command_survives_disabled_pack()
    test_retired_builtin_hot_reload_fail_visible()
    print("\n全部热重载测试通过 ✅")
