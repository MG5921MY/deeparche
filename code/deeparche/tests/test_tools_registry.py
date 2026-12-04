#!/usr/bin/env python3
"""
工具注册表测试套件（2026-08-13 生产就绪——register/add 一致化）。

覆盖：
- register 装饰器：重复注册 → stderr 告警 + 新定义生效（与 add 语义一致）
- add：重复注册告警回归、fn 缺省报错
- unregister/unregister_scope 行为
- 并发注册（锁保护——docstring 声明"所有修改操作锁保护"）
- 命令管理（2026-08-25 分离注册重建）：add_command 幂等替换 / find_command
  精确+别名+大小写 / list_commands 去重排序 / command_names 补全单源
- 双视图洁净性（2026-08-25）：ToolDef 无 meta / list_schemas 零命令零 meta /
  clone 零命令（命令是 REPL 全局层——智能体/子代理视图纯净）

运行：python tests/test_tools_registry.py
"""

import contextlib
import io
import os
import sys
import threading

code_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, code_dir)
from deeparche.tests._test_bootstrap import setup_stdout  # 导入即钉扎临时根（.tmp/scratch/）

from deeparche.core.tools import CommandDef, ToolRegistry


def test_register_duplicate_warns():
    """register 重复注册 → stderr 告警 + 覆盖生效（与 add 一致）。

    背景（2026-08-13 生产就绪）：此前 register 装饰器直接写 _tools——
    无锁、无重复告警（同名覆盖静默——与 add 的告警语义不一致、
    与类 docstring 线程安全声明矛盾）。
    """
    reg = ToolRegistry()
    stderr = io.StringIO()
    with contextlib.redirect_stderr(stderr):

        @reg.register(name="dup", description="第一版")
        def f1() -> str:
            return "v1"

        @reg.register(name="dup", description="第二版")
        def f2() -> str:
            return "v2"

    assert "重复注册" in stderr.getvalue() and "dup" in stderr.getvalue(), \
        f"重复注册应有 stderr 告警: {stderr.getvalue()!r}"
    assert reg.get("dup").fn() == "v2", "覆盖生效（新定义）"
    # 首次注册不告警
    stderr2 = io.StringIO()
    with contextlib.redirect_stderr(stderr2):
        reg.add(name="fresh", description="d", fn=lambda: "x")
    assert "重复注册" not in stderr2.getvalue()
    print("✅ register 重复注册告警（与 add 一致 + 覆盖生效 + 首次注册不告警）")


def test_add_semantics_regression():
    """add 语义回归：fn 缺省报错、重复告警、unregister。"""
    reg = ToolRegistry()
    try:
        reg.add(name="no_fn", description="d")
        assert False, "add 无 fn 应报错"
    except ValueError:
        pass
    reg.add(name="a", description="d", fn=lambda: "1")
    stderr = io.StringIO()
    with contextlib.redirect_stderr(stderr):
        reg.add(name="a", description="d", fn=lambda: "2")
    assert "重复注册" in stderr.getvalue()
    assert reg.unregister("a") is True
    assert reg.get("a") is None
    assert reg.unregister("a") is False
    print("✅ add 语义回归（fn 必填/重复告警/unregister）")


def test_concurrent_registration():
    """并发注册不同名工具（锁保护——10 线程 × 10 个无丢失无崩溃）。"""
    reg = ToolRegistry()

    def worker(n):
        for i in range(10):
            reg.add(name=f"t{n}_{i}", description="d", fn=lambda: "x")

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(10)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(reg.names) == 100, f"并发注册应无丢失: {len(reg.names)}"
    print("✅ 并发注册（锁保护——100 个无丢失）")


def test_schema_hints_entry():
    """schema 扩展入口（2026-08-18 P2——官方新支持特性注入）：
    register/add 均支持 schema_hints（顶层键并入 + properties 属性级并入）；
    None = 零回归（原 schema 原样）；list_schemas 输出含扩展。"""
    reg = ToolRegistry()

    # ① register 装饰器 + schema_hints（属性级 pattern/minLength + 顶层键）
    @reg.register(
        name="search",
        description="搜索",
        schema_hints={
            "properties": {"q": {"pattern": "^[a-z]+$", "minLength": 2}},
            "additionalProperties": False,
        },
    )
    def search(q: str) -> str:
        """搜索。
        Args:
            q: 关键词
        """
        return q

    schema = reg.get("search").parameters
    assert schema["properties"]["q"]["type"] == "string", "推断基础字段保留"
    assert schema["properties"]["q"]["pattern"] == "^[a-z]+$", "属性级扩展并入"
    assert schema["properties"]["q"]["minLength"] == 2
    assert schema["additionalProperties"] is False, "顶层键并入"
    assert schema["required"] == ["q"]
    # list_schemas 输出含扩展（模型可见）
    schemas = reg.list_schemas()
    search_schema = [s for s in schemas
                     if s["function"]["name"] == "search"][0]
    params = search_schema["function"]["parameters"]
    assert params["properties"]["q"]["pattern"] == "^[a-z]+$"

    # ② add 路径同语义
    reg2 = ToolRegistry()
    reg2.add(name="echo", description="回显",
             parameters={"type": "object",
                         "properties": {"items": {"type": "array"}}},
             fn=lambda **kw: "x",
             schema_hints={"properties": {"items": {"minItems": 1, "maxItems": 10}}})
    assert reg2.get("echo").parameters["properties"]["items"]["minItems"] == 1

    # ③ None = 零回归（原 schema 原样——不崩不复制）
    reg3 = ToolRegistry()

    @reg3.register(name="plain", description="plain")
    def plain(x: int) -> str:
        return str(x)

    p = reg3.get("plain").parameters
    assert p["type"] == "object" and p["required"] == ["x"], p
    assert p["properties"]["x"]["type"] == "integer", p
    # schema_hints 字段本身默认为 None（ToolDef 默认）
    assert reg3.get("plain").schema_hints is None
    print("✅ schema_hints 入口（register/add/顶层+属性级合并/None 零回归/list_schemas 透出）")


def test_command_def_management():
    """命令管理（2026-08-25 分离注册重建——CommandDef 用户通道）。

    覆盖：
    - add_command 注册 + 同名替换（幂等——防重复装配/热重载）
    - find_command 精确命中（含 / 前缀）——别名解析——大小写不敏感
    - list_commands 按 name 去重排序（别名不重复计入）
    - command_names 含别名（Tab 补全单源）
    """
    reg = ToolRegistry()
    calls = []

    def h1(ctx, arg):
        calls.append(("h1", arg))

    def h2(ctx, arg):
        calls.append(("h2", arg))

    reg.add_command(CommandDef("/tools", "工具列表", h1))
    # 同名替换（幂等——不抛错——新定义生效）
    reg.add_command(CommandDef("/tools", "工具列表v2", h2, aliases=("/t",)))
    assert reg.find_command("/tools").help == "工具列表v2"
    assert reg.find_command("/t").help == "工具列表v2"
    assert reg.find_command("/TOOLS x").help == "工具列表v2", "大小写不敏感 + 参数截断"
    assert reg.find_command("/nope") is None, "未命中返回 None"
    assert reg.find_command("") is None

    # handler 调用（ctx duck typing——不依赖 api 类型）
    reg.find_command("/tools").handler("fake_ctx", "arg1")
    reg.find_command("/t").handler("fake_ctx", "arg2")
    assert calls == [("h2", "arg1"), ("h2", "arg2")], calls

    # list_commands 去重（同名命令 + 别名只计一次——按 name 排序）
    reg.add_command(CommandDef("/agents", "智能体", lambda ctx, arg: None))
    names = [c.name for c in reg.list_commands()]
    assert names == ["/agents", "/tools"], names
    # command_names 含别名
    assert reg.command_names() == ["/agents", "/t", "/tools"], reg.command_names()
    print("✅ 命令管理（add_command 幂等替换 / find_command 精确+别名+大小写 / list_commands 去重排序 / command_names 补全）")


def test_tools_clean_boundaries():
    """双视图洁净性（2026-08-25 分离注册重建——硬契约）。

    覆盖：
    - ToolDef 无 meta 字段（core 零 meta——list_schemas 纯三字段）
    - list_schemas 零命令零 meta（模型视图 = 纯工具）
    - clone 零命令（智能体/子代理视图纯净——命令是 REPL 全局层）
    - 工具与命令独立存在（命令可无对应工具——工具可无对应命令）
    """
    reg = ToolRegistry()
    reg.add(name="file_read", description="读文件", fn=lambda: "ok")
    cancel = lambda _args: None  # noqa: E731 - 只验证字段拷贝身份
    reg.add(name="shell_execute", description="shell", fn=lambda: "ok",
            cancel_factory=cancel)
    reg.add_command(CommandDef("/tools", "工具列表", lambda ctx, arg: None))
    reg.add_command(CommandDef("/pure-cmd", "无对应工具的纯命令", lambda ctx, arg: None))

    # ToolDef 无 meta（字段删除——2026-08-25）
    tool = reg.get("file_read")
    assert not hasattr(tool, "meta"), "ToolDef 不应有 meta 字段"

    # list_schemas 零命令零 meta（模型视图 = 纯工具——缓存红线：字节稳定）
    schemas = reg.list_schemas()
    assert len(schemas) == 2, f"命令不应进模型视图: {schemas}"
    schema = schemas[0]
    assert list(schema.keys()) == ["type", "function"], schema
    assert list(schema["function"].keys()) == ["name", "description", "parameters"], schema
    assert "meta" not in str(schema), "模型视图零 meta"

    # clone 零命令（命令不随视图切换/子代理拷贝）
    cloned = reg.clone()
    assert len(cloned.list_commands()) == 0, "clone 不应拷命令（命令是 REPL 全局层）"
    assert len(cloned.list_schemas()) == 2
    assert cloned.get("shell_execute").cancel_factory is cancel, \
        "clone 必须拷贝 cancel_factory（REAL-05）"

    # 命令独立存在（无对应工具——纯用户入口）
    assert reg.find_command("/pure-cmd") is not None
    assert reg.get("pure-cmd") is None, "命令不是工具"
    print("✅ 双视图洁净性（ToolDef 无 meta / list_schemas 零命令零 meta / clone 零命令 / 命令独立存在）")


def test_clone_copy_commands_roundtrip():
    """P2a（2026-11-30）：`clone(copy_commands=True)` 使快照可接管命令面。

    P0 缺陷根因：热重载用默认 clone（零命令）刷新后 `restore(snapshot())`
    把原注册表 `_commands` 替换为空 ⇒ `/reload` 后命令面清空。本用例钉住：
    - 默认 clone 仍零命令（既有双视图契约不变）；
    - copy_commands=True 的副本快照可原子恢复工具 + 命令（含新增命令）；
    - 快照缺 `commands` 键时 restore **保留**当前命令面（防误清空）。
    """
    reg = ToolRegistry()
    reg.add(name="old_tool", description="旧", fn=lambda: "old")
    reg.add_command(CommandDef("/old", "旧命令", lambda ctx, arg: None))
    reg.add_command(CommandDef("/alias", "别名", lambda ctx, arg: None,
                               aliases=("/old-alias",)))

    # 既有契约：默认 clone 仍是纯工具视图
    assert reg.clone().command_names() == [], "默认 clone 不应拷命令"

    work = reg.clone(copy_commands=True)
    assert work.find_command("/old") is not None
    assert work.find_command("/old-alias") is not None, "别名必须随命令复制"
    work.unregister("old_tool")
    work.add(name="new_tool", description="新", fn=lambda: "new")
    work.add_command(CommandDef("/new", "新命令", lambda ctx, arg: None))
    reg.restore(work.snapshot())
    assert reg.names == ["new_tool"], reg.names
    assert reg.find_command("/old") is not None, "旧命令不得因工具刷新丢失"
    assert reg.find_command("/alias") is not None
    assert reg.find_command("/new") is not None, "刷新新增命令应被接管"

    # 快照缺 commands 键 = 不拥有命令面——restore 保留当前命令
    tools_only = reg.snapshot()
    tools_only.pop("commands")
    reg.restore(tools_only)
    assert reg.find_command("/old") is not None, "缺键快照不得清空命令面"
    assert reg.find_command("/new") is not None
    print("✅ clone(copy_commands=True)/restore（命令面原子保留；缺键不清空）")


def test_replace_scope_atomic():
    """P1：`replace_scope` 只替换目标 scope，失败回滚，跨源同名仍告警。"""
    reg = ToolRegistry()
    reg.add(name="keep", description="保留", fn=lambda: "keep")
    reg.add(name="mcp__srv__old", description="旧", fn=lambda: "old",
            scope="mcp__srv")
    reg.add_command(CommandDef("/keep", "保留命令", lambda ctx, arg: None))

    seen = []
    stderr = io.StringIO()
    with contextlib.redirect_stderr(stderr):
        reg.replace_scope(
            "mcp__srv",
            lambda target: (seen.append(target),
                            target.add(name="mcp__srv__new", description="新",
                                       fn=lambda: "new", scope="mcp__srv")))
    assert seen == [reg], "注册函数必须收到同一注册表"
    assert set(reg.names) == {"keep", "mcp__srv__new"}, reg.names
    assert reg.find_command("/keep") is not None, "scope 替换不得触碰命令面"
    assert "重复注册" not in stderr.getvalue(), stderr.getvalue()

    snap = reg.snapshot()

    def _boom(target):
        target.add(name="mcp__srv__half", description="半态",
                   fn=lambda: "", scope="mcp__srv")
        raise RuntimeError("boom")

    try:
        reg.replace_scope("mcp__srv", _boom)
    except RuntimeError as exc:
        assert "boom" in str(exc)
    else:
        raise AssertionError("replace_scope 失败必须抛出")
    assert set(reg.names) == set(snap["tools"]) == {"keep", "mcp__srv__new"}, \
        "失败必须恢复该 scope 替换前内容（不得留半态）"

    # 真正的跨源同名冲突：目标 scope 清理后，注册同名 global 工具仍 warning。
    stderr2 = io.StringIO()
    with contextlib.redirect_stderr(stderr2):
        reg.replace_scope(
            "mcp__other",
            lambda target: target.add(name="keep", description="冲突",
                                      fn=lambda: "x", scope="mcp__other"))
    assert "重复注册" in stderr2.getvalue(), \
        f"跨源同名冲突必须仍可见（不得全局静默）: {stderr2.getvalue()!r}"
    assert reg.get("keep").scope == "mcp__other"
    print("✅ replace_scope（目标 scope 原子替换 / 失败回滚 / 命令面零触碰 / 真冲突仍告警）")


if __name__ == "__main__":
    tests = [
        test_register_duplicate_warns,
        test_add_semantics_regression,
        test_concurrent_registration,
        test_schema_hints_entry,
        test_command_def_management,
        test_tools_clean_boundaries,
        test_clone_copy_commands_roundtrip,
        test_replace_scope_atomic,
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
        print(f"\n工具注册表测试: {len(tests) - failed}/{len(tests)} 通过，{failed} 失败")
        sys.exit(1)
    print(f"\n工具注册表测试全部通过 ✅（{len(tests)} 项）")
