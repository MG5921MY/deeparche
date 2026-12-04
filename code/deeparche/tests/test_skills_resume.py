"""Skill 工具化与压缩视图回滚测试（2026-08-24 重写——注入废弃）。

2026-08-24（用户定稿——注入移除）：技能目录不再注入（persistent/一次性
均废弃）——技能可见性 = skill 工具族（tools 参数常驻）——模型主动检索。

覆盖：
1. 发现/锚定（.deeparche/skills 默认扫 / .skills 声明后扫 / work_dir 解析）
2. 路径告知（load_skill 基准目录说明 + 文件清单）
3. skill 工具族注册（list/search/get/count——location 可见——shell 直查通道）
4. search 关键词检索（名称/描述匹配）
5. typed CompactionEvent 投影（压缩视图回滚——摘要保留——Revert 分支）
"""

import os
import sys
import tempfile
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._test_bootstrap import setup_stdout  # 任务E单源

from deeparche.core.context import ContextManager
from deeparche.core.tools import ToolRegistry
from deeparche.builtin.skills import SkillManager
from deeparche.builtin.skills import register_skill_tools
from deeparche.product.orch import paths as product_paths


def _make_skill_dir(root: Path) -> Path:
    """构建一个测试 Skill 目录（含 SKILL.md）。"""
    skill_dir = root / "my-skill"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: my-skill\ndescription: 测试技能\n---\n技能内容：先调查再判断。",
        encoding="utf-8",
    )
    return root


def _write_skill(root: Path, name: str, desc: str) -> Path:
    """写一个最小技能（SKILL.md——name/description/正文）。"""
    d = root / name
    d.mkdir(parents=True, exist_ok=True)
    p = d / "SKILL.md"
    p.write_text(
        f"---\nname: {name}\ndescription: {desc}\n---\n{name} 正文",
        encoding="utf-8")
    return p


def test_discover_uses_work_dir():
    """相对目录按 work_dir 解析（2026-08-14 生产就绪——cwd 耦合修复）。

    2026-08-16 更新（发现机制明确化）：默认锚定为 .deeparche/skills；
    .skills 裸目录不再默认扫——需 directories 显式声明（追加）。
    2026-08-24：SkillManager 构造不再接收 registry（工具注册独立）。
    2026-09-12（S3 平台零约定）：目录全部显式传入——产品默认目录
    （SKILL_DIRS）由装配方传入；本测试经 product_paths 单源引用。
    """
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp) / "project"
        # 锚定目录（默认扫）
        skill_dir = work / ".deeparche" / "skills" / "s1"
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_text(
            "---\nname: s1\ndescription: 测试技能\n---\n内容",
            encoding="utf-8")
        # 裸目录 .skills（默认不扫——用户声明才扫）
        bare = work / ".skills" / "s2"
        bare.mkdir(parents=True)
        (bare / "SKILL.md").write_text(
            "---\nname: s2\ndescription: 裸目录技能\n---\n内容",
            encoding="utf-8")
        cwd_now = os.getcwd()
        os.chdir(tmp)  # CWD 远离项目目录
        try:
            mgr = SkillManager(directories=list(product_paths.SKILL_DIRS),
                               work_dir=str(work))
            discovered = mgr.discover()
            assert any(s.name == "s1" for s in discovered), \
                "work_dir 项目 .deeparche/skills 锚定应被发现（与 CWD 无关）"
            assert not any(s.name == "s2" for s in discovered), \
                ".skills 裸目录默认不扫"
            # 显式声明恢复 .skills（追加）
            mgr3 = SkillManager(directories=[".skills"], work_dir=str(work))
            assert any(s.name == "s2" for s in mgr3.discover()), \
                ".skills 显式声明后应被发现"
            # 默认 work_dir="." 回归：CWD 下的锚定仍发现
            os.chdir(str(work))
            mgr2 = SkillManager(directories=list(product_paths.SKILL_DIRS),
                                work_dir=".")
            assert any(s.name == "s1" for s in mgr2.discover())
        finally:
            os.chdir(cwd_now)
    print("✅ skills 锚定+声明（.deeparche/skills 默认扫 / .skills 声明后扫 / work_dir 解析）")


def test_location_and_base_dir():
    """路径告知（2026-08-16——kilo 概念提取）：load_skill 含基准目录说明 +
    文件清单（模型可 shell 直查/执行技能脚本）；普通 .md 技能无目录级说明。"""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        # SKILL.md 型技能（含 scripts/ 资源）
        pkg = root / "pkg-skill"
        pkg.mkdir(parents=True)
        (pkg / "SKILL.md").write_text(
            "---\nname: pkg-skill\ndescription: 带脚本的技能\n---\n"
            "运行 scripts/run.py 完成任务。", encoding="utf-8")
        (pkg / "scripts").mkdir()
        (pkg / "scripts" / "run.py").write_text("print('ok')", encoding="utf-8")
        (pkg / "references").mkdir()
        (pkg / "references" / "notes.md").write_text("参考内容", encoding="utf-8")
        # 根目录文档（非 SKILL.md——2026-09-15 口径收紧后**不再注册**为技能）
        (root / "plain-doc.md").write_text(
            "---\nname: plain-doc\ndescription: 根目录文档\n---\n纯文本内容。",
            encoding="utf-8")
        mgr = SkillManager(directories=[str(root)], work_dir=str(root))
        mgr.discover()
        # SKILL.md 型：基准目录说明 + 文件清单（目录可见——shell 直查通道）
        loaded = mgr.load_skill("pkg-skill")
        assert "Base directory for this skill:" in loaded, loaded
        assert "relative to this base directory" in loaded
        assert "<skill_files>" in loaded and "run.py" in loaded, loaded
        assert "notes.md" in loaded, "资源文件（references/）应在资源清单可见"
        assert "scripts" in loaded and "run.py" in loaded  # 子目录资源（绝对路径）
        # 非 SKILL.md 文件不注册为技能（对齐 docs/extending.md 约定）
        assert not any(s.name == "plain-doc" for s in mgr.list_skills()), \
            "根目录 .md 文档不应注册为技能（2026-09-15 口径收紧）"
    print("✅ 路径告知（基准目录说明 + 文件清单 + 资源可见 + 非 SKILL.md 不注册）")


def test_skill_tools_registered():
    """skill 工具族注册（2026-08-24——list/search/get/count——工具化）。

    技能可见性 = 工具描述（tools 参数常驻——永不压缩丢失——无注入）。
    - skill_list：名称+描述+location（shell 直查通道）
    - skill_search：关键词检索
    - skill_get：详情（load_skill 委托）
    - skill_count：数量
    """
    with tempfile.TemporaryDirectory() as tmp:
        root = _make_skill_dir(Path(tmp))
        other = root / "other-skill"
        other.mkdir(parents=True)
        (other / "SKILL.md").write_text(
            "---\nname: other-skill\ndescription: 另一个技能\n---\n内容",
            encoding="utf-8")
        reg = ToolRegistry()
        mgr = SkillManager(directories=[str(root)], work_dir=str(root))
        mgr.discover()
        register_skill_tools(reg, mgr)
        # 4 工具全部注册
        for name in ("skill_list", "skill_search", "skill_get", "skill_count"):
            assert reg.has(name), f"{name} 应已注册"
        # skill_list：默认全部——含名称+描述+location
        lst = reg.get("skill_list").fn()
        assert "my-skill" in lst and "测试技能" in lst, lst
        assert "other-skill" in lst, lst
        assert "location:" in lst, f"location 可见（shell 直查通道）: {lst}"
        # top 限制
        lst1 = reg.get("skill_list").fn(top=1)
        assert lst1.count("- ") == 1, f"top=1 只列 1 个: {lst1}"
        # skill_search：关键词命中
        hit = reg.get("skill_search").fn(query="测试")
        assert "my-skill" in hit and "other-skill" not in hit, hit
        miss = reg.get("skill_search").fn(query="不存在")
        assert "没有找到" in miss, miss
        # skill_get：详情委托 load_skill
        detail = reg.get("skill_get").fn(name="my-skill")
        assert "技能内容" in detail, detail
        # skill_count
        assert reg.get("skill_count").fn() == "已注册技能数量: 2", \
            reg.get("skill_count").fn()
        # 工具描述 = 稳定契约（2026-09-15：**不含数量/名单**——数据经调用）
        desc = reg.get("skill_list").description
        assert "my-skill" not in desc and "other-skill" not in desc, \
            f"描述不应含技能名（数据经调用）：{desc[:150]}"
        assert "skill_search" in desc, f"描述应含使用引导：{desc[:150]}"
        # 计数/名册经调用返回（计数头 + 分页）
        lst_all = reg.get("skill_list").fn()
        assert lst_all.startswith("（共 2 个；本页 1–2）"), lst_all[:60]
        assert "my-skill" in lst_all and "other-skill" in lst_all
        # 变更查询工具（A5）
        assert reg.has("skill_changes")
    print("✅ skill 工具族（list/search/get/count/changes——描述无数据——分页+引导）")


def test_search():
    """search 关键词检索（2026-08-24 多词支持——分词 OR + 相关性排序）。

    模型常一次输入多个词（同义/近义）——整串匹配必然失败——修正为分词
    OR 语义（任一命中）+ 命中词数降序（多词命中的技能更相关排前）。
    """
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)

        def _skill(name: str, desc: str) -> None:
            d = root / name
            d.mkdir(parents=True)
            (d / "SKILL.md").write_text(
                f"---\nname: {name}\ndescription: {desc}\n---\n{name[0].upper()}",
                encoding="utf-8")

        _skill("alpha", "数据处理技能")
        _skill("beta", "数据分析技能")
        _skill("gamma", "图像识别视觉处理")
        mgr = SkillManager(directories=[str(root)], work_dir=str(root))
        mgr.discover()
        # 单词命中
        hits = mgr.search("数据")
        assert {s.name for s in hits} == {"alpha", "beta"}, \
            [s.name for s in hits]
        # 大小写不敏感
        hits2 = mgr.search("ALPHA")
        assert {s.name for s in hits2} == {"alpha"}, [s.name for s in hits2]
        # 多词 OR（用户场景："image 图片 视觉"——任一命中——gamma 命中）
        hits3 = mgr.search("image 图片 视觉 多模态")
        assert {s.name for s in hits3} == {"gamma"}, \
            f"多词任一命中应找到 gamma: {[s.name for s in hits3]}"
        # 多词相关性排序：命中 2 词的技能排前（alpha 命中"数据+处理"——
        # beta 命中"数据+分析"——gamma 命中"图像"）
        hits4 = mgr.search("数据 处理 分析")
        names4 = [s.name for s in hits4]
        assert "alpha" in names4 and "beta" in names4, names4
        assert names4[0] == "alpha", \
            f"命中词数多的应排前（alpha=数据+处理=2 词）: {names4}"
        # 中文逗号分隔（分词支持标点）
        hits5 = mgr.search("图像,视觉")
        assert {s.name for s in hits5} == {"gamma"}, \
            f"标点分词: {[s.name for s in hits5]}"
        # 空查询 = 全量；无命中 = 空
        assert mgr.search("") == mgr.list_skills()
        assert mgr.search("xyz") == []
        assert mgr.count() == 3
    print("✅ search 多词检索（分词 OR/相关性排序/标点分词/大小写不敏感）")


def test_refresh_if_changed_signature():
    """P1（2026-11-30）：`SKILL.md` 路径+mtime 签名——变化才 `discover`。

    覆盖：未变不重扫；新增/描述变化/删除都触发；变更进入 pending（回合边界
    通知的输入）。skills 不再依赖 `[tools] hot_reload`。
    """
    import time

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "skills"
        p_a = _write_skill(root, "a", "d-a")
        mgr = SkillManager([str(root)], work_dir=str(root))
        mgr.discover()
        assert mgr.take_pending() == [], "首扫=基线（不产生待推送）"

        assert mgr.refresh_if_changed() is False, "签名未变不得重新发现"
        assert mgr.take_pending() == [], "未变不得产生待推送"

        _write_skill(root, "b", "d-b")
        assert mgr.refresh_if_changed() is True
        assert {s.name for s in mgr.list_skills()} == {"a", "b"}
        assert {e["name"]: e["action"] for e in mgr.take_pending()} == \
            {"b": "added"}

        time.sleep(0.05)                 # 确保 mtime 与上一次不同
        p_a.write_text(
            "---\nname: a\ndescription: d-a2\n---\n正文", encoding="utf-8")
        assert mgr.refresh_if_changed() is True
        assert {s.name: s.description for s in mgr.list_skills()}["a"] == "d-a2"
        assert {e["name"]: e["action"] for e in mgr.take_pending()} == \
            {"a": "updated"}

        import shutil
        shutil.rmtree(root / "b")
        assert mgr.refresh_if_changed() is True
        assert {s.name for s in mgr.list_skills()} == {"a"}
        assert {e["name"]: e["action"] for e in mgr.take_pending()} == \
            {"b": "removed"}
        assert mgr.refresh_if_changed() is False, "删除后签名已更新——不重扫"
    print("✅ refresh_if_changed（SKILL.md 路径+mtime；增/删/改可见；未变不扫）")


def test_skill_read_paths_lazy_refresh_and_schema_stable():
    """P1：skill_list/search/count/get 与 `/skills` **读取前刷新**；schema 不变。

    不经过 hot_reload/`/reload`（P0 已知命令面缺陷与本任务无关）——直接经
    `register_skill_tools` 注册的读取路径验证磁盘变化立即可见；同时锁定
    工具 schema 字节零变化（描述/参数不含动态数据）。
    """
    import json as _json
    import time

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "skills"
        _write_skill(root, "a", "d-a")
        reg = ToolRegistry()
        mgr = SkillManager([str(root)], work_dir=str(root))
        mgr.discover()
        register_skill_tools(reg, mgr)
        before = _json.dumps(reg.list_schemas(), ensure_ascii=False,
                             sort_keys=True).encode("utf-8")

        # skill_list 前刷新：新增 b 立即可见
        _write_skill(root, "b", "d-b")
        lst = reg.get("skill_list").fn()
        assert "b" in lst and "d-b" in lst, lst

        # skill_search 前刷新：b 描述变化立即可检索
        time.sleep(0.05)
        (root / "b" / "SKILL.md").write_text(
            "---\nname: b\ndescription: 新描述\n---\n正文", encoding="utf-8")
        hit = reg.get("skill_search").fn(query="新描述")
        assert "b" in hit, hit

        # skill_count / skill_get 前刷新：新增 c 立即可见
        _write_skill(root, "c", "d-c")
        assert reg.get("skill_count").fn() == "已注册技能数量: 3", \
            reg.get("skill_count").fn()
        assert "c 正文" in reg.get("skill_get").fn(name="c")

        # /skills（命令面同源）：新增 d 后 list 与 count 均可见
        _write_skill(root, "d", "d-d")
        seen: list[str] = []

        class _Ctx:
            def emit(self, text, level="info"):
                seen.append(text)

        handler = reg.find_command("/skills").handler
        assert handler(_Ctx(), "").ok, "无参 /skills 应成功"
        assert any("d" in line and "d-d" in line for line in seen), seen
        seen.clear()
        assert handler(_Ctx(), "count").ok, "/skills count 应成功"
        assert any("已注册技能：4 个" in line for line in seen), seen

        # /skills show 前刷新：新增 e 后详情可见
        _write_skill(root, "e", "d-e")
        seen.clear()
        assert handler(_Ctx(), "show e").ok, "/skills show 应成功"
        assert any("e 正文" in line for line in seen), seen

        after = _json.dumps(reg.list_schemas(), ensure_ascii=False,
                            sort_keys=True).encode("utf-8")
        assert after == before, "技能数据变化不得改变工具 schema 字节"
    print("✅ 读取前懒刷新（list/search/count/get + /skills）；schema 字节不变")


def test_typed_compaction_projection():
    """公共 typed CompactionEvent 投影（取代旧 _build_view_turns 视图）。"""
    from deeparche.core.context import ContextManager
    from deeparche.core.types import Part, Turn

    c = ContextManager("SYS")
    c.add_user("问题1")
    c.add_assistant(Turn(role="assistant", parts=[Part(type="text", text="回复1")]))
    c.add_user("问题2")
    c.add_assistant(Turn(role="assistant", parts=[Part(type="text", text="回复2")]))
    c.add_user("问题3")
    c.add_assistant(Turn(role="assistant", parts=[Part(type="text", text="回复3")]))
    recent_id = c.turns[4].event_id  # 问题3
    last_old_id = c.turns[-1].event_id
    summary = "摘要内容"
    c.apply_compaction({"summary": summary, "source": "model",
                        "tail_start_id": recent_id,
                        "pinned_ids": [], "prefix_ids": [], "index": 1})
    texts = [x.text or "" for x in c.turns]
    assert any("摘要内容" in x for x in texts), texts
    assert any("问题3" in x for x in texts), texts
    assert not any("问题1" in x for x in texts), texts
    # RevertEvent 回到压缩前 → 旧内容恢复（事件分支）
    c.apply_revert(last_old_id)
    texts2 = [x.text or "" for x in c.turns]
    assert any("问题1" in x for x in texts2), texts2
    print("✅ typed CompactionEvent 投影（摘要保留 / 压缩前截断 / Revert 分支）")


def test_scan_depth_explicit():
    """扫描深度**显式**（2026-10-16）：默认只扫第一层——合集包算**一个**技能。

    此前 `_scan_directory` 用 `os.walk` **无深度约束**（隐含设计）⇒ 合集包
    （一个技能内含数十个子技能，如 `html-anything/next/src/lib/templates/
    skills/*`）被**平铺**成数十个独立技能——用户"合集算一个"的期望被拒绝。
    且 `docs/extending.md` 早写的约定是 `<技能目录>/<skill-name>/SKILL.md`
    （一层）——实现与文档不一致。
    """
    import tempfile
    from pathlib import Path

    from deeparche.builtin.skills import SkillManager

    def _write(path: Path, name: str, desc: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"---\nname: {name}\ndescription: {desc}\n---\n\n正文\n",
                        encoding="utf-8")

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "skills"
        _write(root / "collection-a" / "SKILL.md", "collection-a", "合集自身")
        _write(root / "collection-a" / "deep" / "SKILL.md", "deep-child", "第二层")
        _write(root / "collection-a" / "deep" / "more" / "SKILL.md",
               "more-child", "第三层")
        _write(root / "single-b" / "SKILL.md", "single-b", "普通技能")
        _write(root / ".hidden" / "SKILL.md", "hidden-skill", "隐藏目录")

        def names(depth: int) -> set:
            mgr = SkillManager([str(root)], work_dir=str(root), scan_depth=depth)
            mgr.discover()
            return {s.name for s in mgr.list_skills()}

        # **默认值**必须单独断言（不传 scan_depth）——否则"默认"被改掉
        # 也抓不到（红证实测暴露：只传显式档位时，改默认值测试仍全绿）
        mgr_default = SkillManager([str(root)], work_dir=str(root))
        mgr_default.discover()
        default_names = {s.name for s in mgr_default.list_skills()}
        assert default_names == {"collection-a", "single-b"}, \
            f"**默认**（不传 scan_depth）必须只扫第一层: {default_names}"

        d1 = names(1)
        assert d1 == {"collection-a", "single-b"}, f"depth=1 只扫第一层: {d1}"
        d2 = names(2)
        assert d2 == {"collection-a", "deep-child", "single-b"}, f"N=2 层: {d2}"
        d0 = names(0)
        assert d0 == {"collection-a", "deep-child", "more-child", "single-b"}, \
            f"0=不限（递归全树）: {d0}"
        for got in (d1, d2, d0):
            assert "hidden-skill" not in got, f"隐藏目录恒不扫: {got}"
    print("✅ 扫描深度显式（默认一层 / N 层 / 0=不限 / 隐藏恒不扫）")


def test_skill_pagination_and_defaults():
    """分页与默认开放（2026-09-15——`skill_name_list_max`=默认页大小，0=不限）。

    - 默认（0）：skill_list/search 一次返回全部 + 计数头；
    - 配置页大小（如 2）：默认分批 + 续查页脚（可直接用于下一页）；
    - 显式 top=0：仍取全部（默认开放 ≠ 不可调）；
    - 描述始终不含数据（字节稳定）。
    """
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        for i in range(5):
            d = root / f"sk{i}"
            d.mkdir(parents=True)
            (d / "SKILL.md").write_text(
                f"---\nname: sk{i}\ndescription: 技能{i}（数据分析）\n---\n内容",
                encoding="utf-8")
        from deeparche.builtin.limits import ToolLimits

        # 默认 0 = 不限
        reg0 = ToolRegistry()
        mgr0 = SkillManager(directories=[str(root)], work_dir=str(root),
                            limits=ToolLimits())
        mgr0.discover()
        register_skill_tools(reg0, mgr0)
        out0 = reg0.get("skill_list").fn()
        assert out0.startswith("（共 5 个；本页 1–5）"), out0[:60]
        assert out0.count("- ") == 5, out0

        # 配置页大小 2 → 默认分批 + 续查页脚
        reg2 = ToolRegistry()
        mgr2 = SkillManager(directories=[str(root)], work_dir=str(root),
                            limits=ToolLimits(skill_name_list_max=2))
        mgr2.discover()
        register_skill_tools(reg2, mgr2)
        p1 = reg2.get("skill_list").fn()
        assert p1.startswith("（共 5 个；本页 1–2）"), p1[:60]
        assert "继续：skill_list(offset=2, top=2)" in p1, p1
        p2 = reg2.get("skill_list").fn(offset=2)
        assert p2.startswith("（共 5 个；本页 3–4）"), p2[:60]
        p3 = reg2.get("skill_list").fn(offset=4)
        assert p3.startswith("（共 5 个；本页 5–5）"), p3[:60]
        assert "继续：" not in p3, "最后一页无续查页脚"
        # 跨页拼装 = 全量且不重不漏
        names = []
        for off in (0, 2, 4):
            for line in reg2.get("skill_list").fn(offset=off).splitlines():
                if line.startswith("- "):
                    names.append(line.split(":")[0])
        assert len(names) == 5 and len(set(names)) == 5, names
        # 显式 top=0 仍取全部（默认开放）
        p_all = reg2.get("skill_list").fn(top=0)
        assert p_all.count("- ") == 5 and "继续：" not in p_all, p_all[:80]
        # 检索同样分页 + 命中计数
        s1 = reg2.get("skill_search").fn(query="数据分析")
        assert s1.startswith("（共 5 个；本页 1–2）"), s1[:60]
        # 描述不含数据（稳定契约）
        assert "sk0" not in reg2.get("skill_list").description
    print("✅ 分页与默认开放（0=不限；配置页大小分批；top=0 全量；描述无数据）")


def test_frontmatter_block_scalars():
    """frontmatter **YAML 块标量**（2026-10-12 增强）。

    背景：此前只解析单行 `key: value`——用户技能目录 里 4 个技能的 description
    用了块标量（`|` / `>-` / `>`），被解析成**标记本身** ⇒ `skill_search` 无法按描述
    匹配它们。锁定：`>` 折叠空格、`|` 保留换行、`-` 去尾换行、块结束于非缩进行、
    块后仍能解析后续键、单行值不回归。
    """
    from deeparche.builtin.skills import parse_frontmatter

    fm, body = parse_frontmatter(
        "---\nname: a\ndescription: >-\n  line one\n  line two\nversion: 1\n---\nBODY")
    assert fm["name"] == "a", fm
    assert fm["description"] == "line one line two", repr(fm["description"])
    assert fm["version"] == "1", fm            # 块后仍能解析后续键
    assert body == "BODY", body

    fm2, _ = parse_frontmatter(
        "---\nname: b\ndescription: |\n  first\n  second\n---\nx")
    assert fm2["description"] == "first\nsecond", repr(fm2["description"])

    fm3, _ = parse_frontmatter("---\nname: c\ndescription: 普通描述\n---\nx")
    assert fm3["description"] == "普通描述", fm3
    fm4, _ = parse_frontmatter("---\nname: d\n---\nx")
    assert fm4.get("description", "") == "", fm4
    print("✅ frontmatter 块标量（折叠/保留/去尾换行/后续键/单行不回归）")


def test_empty_description_warns():
    """空描述 ⇒ **可见告警**（skill_search 无法按描述匹配——不静默退化）。"""
    import warnings as _w
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        d = root / "nodesc"
        d.mkdir(parents=True)
        (d / "SKILL.md").write_text("---\nname: nodesc\n---\n内容", encoding="utf-8")
        with _w.catch_warnings(record=True) as rec:
            _w.simplefilter("always")
            SkillManager(directories=[str(root)], work_dir=str(root)).discover()
        msgs = [str(x.message) for x in rec]
        assert any("description" in m for m in msgs), msgs
    print("✅ 空描述可见告警（不静默退化）")


def test_skill_get_skips_noise_dirs():
    """A3 回归（2026-10-16）：`skill_get` 资源清单**跳过噪声目录**。

    技能目录常含 `.git/` / `node_modules/` / `__pycache__/`（如从仓库克隆的
    合集包）——此前无过滤 ⇒ 全量进清单（污染模型视野 + 白花 stat）。
    """
    import tempfile
    from pathlib import Path as _P

    from deeparche.builtin.skills import SkillManager

    with tempfile.TemporaryDirectory() as tmp:
        root = _P(tmp) / "skills"
        sk = root / "demo"
        (sk / "scripts").mkdir(parents=True)
        (sk / "scripts" / "run.py").write_text("print(1)\n", encoding="utf-8")
        for noise in (".git", "node_modules", "__pycache__"):
            d = sk / noise
            d.mkdir(parents=True, exist_ok=True)
            (d / "junk.txt").write_text("noise\n", encoding="utf-8")
        (sk / "SKILL.md").write_text(
            "---\nname: demo\ndescription: 演示\n---\n\n正文\n",
            encoding="utf-8")

        mgr = SkillManager([str(root)], work_dir=str(root))
        mgr.discover()
        text = mgr.load_skill("demo")
        assert "run.py" in text, f"真实资源必须在清单里:\n{text[-400:]}"
        for noise in (".git", "node_modules", "__pycache__", "junk.txt"):
            assert noise not in text, \
                f"噪声目录内容不得进清单（{noise}）:\n{text[-400:]}"
    print("✅ A3 skill_get 跳噪声目录（真实资源可见 · 噪声不进清单）")


def test_b5_iter_skill_files_depth_single_source():
    """B5（2026-10-16）：技能遍历**深度单源**（发现与热重载签名共用）。

    此前签名用 `rglob("SKILL.md")` 全树递归、不读 `scan_depth` ⇒
    `scan_depth=1` 时发现只认第一层、签名统计全树 ⇒ 改深层文件触发
    **无意义重载**且 docstring 声明失真。
    """
    import tempfile
    from pathlib import Path as _P

    from deeparche.builtin.skills import iter_skill_files

    with tempfile.TemporaryDirectory() as tmp:
        root = _P(tmp) / "skills"
        (root / "a").mkdir(parents=True)
        (root / "a" / "SKILL.md").write_text("x", encoding="utf-8")
        (root / "a" / "deep").mkdir()
        (root / "a" / "deep" / "SKILL.md").write_text("y", encoding="utf-8")
        (root / "b").mkdir()
        (root / "b" / "SKILL.md").write_text("z", encoding="utf-8")

        assert len(iter_skill_files(str(root), 1)) == 2, "depth=1 只第一层（a/b）"
        assert len(iter_skill_files(str(root), 2)) == 3, "depth=2 含第二层"
        assert len(iter_skill_files(str(root), 0)) == 3, "depth=0 全树"
        # 排序确定（跨平台发现顺序稳定）
        assert iter_skill_files(str(root), 1) == sorted(iter_skill_files(str(root), 1))
    print("✅ B5 技能遍历深度单源（1/2/0 三档 + 排序确定）")


def test_f1_resources_relative_skipdirs():
    """F1 回归（2026-10-16）：噪声目录判定用**相对层级名**。

    缺陷形态（审计实证）：谓词用 `p.parts`（**绝对路径的全部祖先段**）⇒ 技能
    目录的任一祖先名为 `build`/`dist`/`venv`/`node_modules`… 时，`<skill_files>`
    清单被**静默清空**（模型看不到任何资源文件，且无任何提示）。
    `builtin/file_tools` 自身口径是"**skip_dirs 只看工作区相对段**"。
    """
    import tempfile
    from pathlib import Path as _P

    from deeparche.builtin.skills import SkillManager

    with tempfile.TemporaryDirectory() as tmp:
        # 祖先目录名**恰好**是 SKIP_DIRS 成员（旧实现会误伤整份清单）
        root = _P(tmp) / "build" / "skills"
        sk = root / "demo"
        (sk / "scripts").mkdir(parents=True)
        (sk / "scripts" / "run.py").write_text("print(1)\n", encoding="utf-8")
        (sk / "SKILL.md").write_text(
            "---\nname: demo\ndescription: 演示\n---\n\n正文\n",
            encoding="utf-8")

        mgr = SkillManager([str(root)], work_dir=str(root))
        mgr.discover()
        text = mgr.load_skill("demo")
        assert "run.py" in text, (
            f"祖先目录名撞 SKIP_DIRS 不得清空资源清单（相对段语义）:\n{text[-400:]}")
    print("✅ F1 资源清单噪声判定用相对层级名（祖先名撞 SKIP_DIRS 不误伤）")


def test_f4_iter_resource_files_bounded():
    """F4 回归（2026-10-16）：`iter_resource_files` 有界收集 + 噪声不下钻。

    此前 `directory.rglob("*")`：① 噪声目录**先下钻再过滤**（白走）；
    ② 上限只在**收集完全部条目后**截断 ⇒ 全量 `stat`（"高性能"红线）。
    """
    import tempfile
    from pathlib import Path as _P

    from deeparche.builtin.skills import iter_resource_files

    with tempfile.TemporaryDirectory() as tmp:
        base = _P(tmp) / "demo"
        (base / "scripts").mkdir(parents=True)
        (base / "SKILL.md").write_text("x", encoding="utf-8")
        (base / "scripts" / "a.py").write_text("a", encoding="utf-8")
        (base / "scripts" / "b.py").write_text("b", encoding="utf-8")
        for noise in (".git", "node_modules"):
            d = base / noise
            d.mkdir(parents=True)
            (d / "junk").write_text("n", encoding="utf-8")

        entries, total = iter_resource_files(base, 0)
        names = sorted(p.name for p in entries)
        assert names == ["a.py", "b.py"], f"噪声目录不得进入: {names}"
        assert total == 2, f"总数须排除噪声目录: {total}"

        # 有界收集：entries 受 cap 限制，total 仍为全量（"如实陈述"前提）
        entries1, total1 = iter_resource_files(base, 1)
        assert len(entries1) == 1, "cap=1 只收集 1 条（内存有界）"
        assert total1 == 2, "总数不受 cap 影响（仍能如实报告）"
    print("✅ F4 资源清单有界收集（噪声不下钻 · cap 有界 · 总数保留）")


def test_f6_scan_depth_effective_value():
    """F6 回归（2026-10-16）：`SkillManager.scan_depth` 暴露**生效值**（单源）。

    此前热重载签名**重新解析** `[skills] scan_depth` 并自带 `try/except → 1`
    **静默兜底**，而 `make_skill_manager` 对同一键是**可见报错** ⇒ 同一个配置键
    两种错误策略（违反"语义一致"与"配置错误必须可见"）。
    """
    import tempfile
    from pathlib import Path as _P

    from deeparche.builtin.skills import SkillManager

    with tempfile.TemporaryDirectory() as tmp:
        root = _P(tmp) / "skills"
        root.mkdir(parents=True)
        for depth in (1, 3, 0):
            mgr = SkillManager([str(root)], work_dir=str(root), scan_depth=depth)
            assert mgr.scan_depth == depth, \
                f"必须暴露生效值（传入 {depth}，读到 {mgr.scan_depth}）"
    print("✅ F6 扫描深度暴露生效值（热重载签名不再重复解析配置）")


def test_skill_text_encodings_policy():
    """PLAN-000371 P2：SKILL.md 走 file_io；未声明 GBK 跳过并告警。

    覆盖直接 builtin 构造与 product `make_skill_manager` 注入两条路径；
    二进制/未声明编码不得以 U+FFFD 静默进入技能正文。
    """
    import warnings

    from deeparche.product.orch.app import make_skill_manager

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        skills = root / "skills"
        gbk_dir = skills / "gbk-skill"
        gbk_dir.mkdir(parents=True)
        (gbk_dir / "SKILL.md").write_bytes(
            "---\nname: gbk-skill\ndescription: 中文技能\n---\n"
            "技能正文中文".encode("gbk"))
        bin_dir = skills / "bin-skill"
        bin_dir.mkdir(parents=True)
        (bin_dir / "SKILL.md").write_bytes(
            b"---\nname: bin-skill\x00\ndescription: binary\n---\n")

        # 未声明：GBK 与二进制都跳过，且警告可见（不静默变乱码）
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            mgr = SkillManager([str(skills)], work_dir=str(root))
            assert mgr.discover() == [], "未声明编码的技能不得被发现"
            assert mgr.count() == 0
        msgs = [str(w.message) for w in caught]
        assert any("gbk-skill" in m and "跳过" in m for m in msgs), msgs
        assert any("bin-skill" in m and "跳过" in m for m in msgs), msgs

        # 直接 builtin：显式声明后可发现/加载，正文无替换字符
        mgr2 = SkillManager([str(skills)], work_dir=str(root),
                            text_encodings=("gbk",))
        assert [s.name for s in mgr2.discover()] == ["gbk-skill"]
        body = mgr2.load_skill("gbk-skill")
        assert "技能正文中文" in body, body
        assert "\ufffd" not in body, "不得出现替换字符（静默乱码）"

        # 非法 codec 直接构造也 fail-visible（唯一策略入口 file_io）
        try:
            SkillManager([str(skills)], text_encodings=("no-such-codec",))
        except ValueError as exc:
            assert "[tools.file]" in str(exc), exc
        else:
            raise AssertionError("SkillManager 应拒绝未知 codec")

        # product 注入：`[tools.file].text_encodings` -> make_skill_manager
        mgr3 = make_skill_manager(
            str(root),
            {"tools": {"file": {"text_encodings": ["gbk"]}},
             "skills": {"directories": [str(skills)]}})
        mgr3.discover()
        assert [s.name for s in mgr3.list_skills()] == ["gbk-skill"]
        assert "技能正文中文" in mgr3.load_skill("gbk-skill")
    print("✅ SkillManager 编码策略（file_io 真源 / 未声明跳过告警 / product 注入）")


if __name__ == "__main__":
    test_discover_uses_work_dir()
    test_location_and_base_dir()
    test_skill_tools_registered()
    test_search()
    test_refresh_if_changed_signature()
    test_skill_read_paths_lazy_refresh_and_schema_stable()
    test_typed_compaction_projection()
    test_scan_depth_explicit()
    test_skill_get_skips_noise_dirs()
    test_b5_iter_skill_files_depth_single_source()
    test_f1_resources_relative_skipdirs()
    test_f4_iter_resource_files_bounded()
    test_f6_scan_depth_effective_value()
    test_skill_text_encodings_policy()
    test_skill_pagination_and_defaults()
    test_frontmatter_block_scalars()
    test_empty_description_warns()
    print("\n全部 Skill 工具化测试通过 ✅")
