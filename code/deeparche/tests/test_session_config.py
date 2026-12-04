# -*- coding: utf-8 -*-
"""会话配置解析/合并测试（2026-09-13 配置加载语义重设计——用户批准）。

覆盖：
- toml 层解析（节内读取 + 域默认）；
- 类型/范围校验（错误文案含 节.键）；
- 有效配置优先级：显式 > 智能体预设 > toml > 域默认；
- DEFAULTS 只保留脚手架（数值默认值单源=域代码）。
"""
import sys
import tempfile
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._config_fixture import write_config
from deeparche.tests._test_bootstrap import setup_stdout  # 任务E单源

from deeparche.product.orch.config import (
    DEFAULTS,
    SessionConfig,
    SessionOverrides,
    load_config,
    resolve_effective_session,
    resolve_session_config,
)


def test_defaults_and_scaffolding():
    """域默认解析 + DEFAULTS 脚手架（数值默认不重复声明）。"""
    s = resolve_session_config(None)
    assert s == SessionConfig(), s
    assert s.display_event_page_size == 100
    assert s.display_event_page_cache_pages == 3
    # DEFAULTS：保留空容器脚手架；不再重复数值默认（域代码单源）
    # 2026-10-11：新增 `goal` 节（全局目标默认值走声明配置——用户裁定 C）
    assert set(DEFAULTS) == {"cost", "mcp", "skills", "prompts", "goal"}, DEFAULTS
    assert DEFAULTS["cost"] == {"presets": {}}
    assert DEFAULTS["mcp"] == {"servers": []}
    assert DEFAULTS["skills"] == {"directories": []}
    # 注释版配置清单：DEFAULTS 源码中保留键名文档（不读代码即可查）
    src = (Path(code_dir) / "deeparche" / "product" / "orch" / "config.py").read_text(
        encoding="utf-8")
    for key in ("max_turns", "soft_ratio", "tail_tokens", "history_max",
                "event_page_size", "event_page_cache_pages",
                "input_price", "tool_timeout"):
        assert key in src, f"DEFAULTS 注释清单应包含 {key}"
    print("✅ 域默认 + DEFAULTS 脚手架（含注释版配置清单）")


def test_toml_section_reads():
    """节内读取（agent/compaction/display）——不使用 flatten。"""
    toml = {
        "agent": {"max_turns": 7, "doom_loop_warn_threshold": 4,
                  "doom_loop_force_end_threshold": 8, "provider": "mimo"},
        "compaction": {"soft_ratio": 0.4, "hard_ratio": 0.7,
                       "force_ratio": 0.95, "tail_tokens": 4096},
        "display": {"verbose": True, "history_max": 42,
                    "event_page_size": 250, "event_page_cache_pages": 5},
    }
    s = resolve_session_config(toml)
    assert s.max_turns == 7 and s.agent_provider == "mimo"
    assert (s.doom_loop_warn_threshold, s.doom_loop_force_end_threshold) == (4, 8)
    assert (s.compact_soft, s.compact_hard, s.compact_force, s.compact_tail) == (
        0.4, 0.7, 0.95, 4096)
    assert s.display_verbose is True and s.display_history_max == 42
    assert s.display_event_page_size == 250
    assert s.display_event_page_cache_pages == 5
    print("✅ toml 节内读取（agent/compaction/display）")


def test_validation_errors():
    """类型/范围校验：错误文案含 节.键（CLI/服务面同源）。"""
    def _expect(toml, fragment):
        try:
            resolve_session_config(toml)
        except ValueError as exc:
            assert fragment in str(exc), f"期望文案含 {fragment!r}: {exc}"
        else:
            raise AssertionError(f"应报错：{toml}")

    _expect({"agent": {"max_turns": -1}}, "[agent].max_turns")
    _expect({"agent": {"max_turns": "5"}}, "[agent].max_turns")
    _expect({"agent": "bad"}, "[agent]")
    _expect({"compaction": {"soft_ratio": 0.9, "hard_ratio": 0.5}},
            "[compaction]")
    _expect({"compaction": {"tail_tokens": -1}}, "[compaction].tail_tokens")
    _expect({"display": {"history_max": 0}}, "[display].history_max")
    _expect({"display": {"verbose": "yes"}}, "[display].verbose")
    for bad in (0, -1, 1001):
        _expect({"display": {"event_page_size": bad}},
                "[display].event_page_size")
    for bad in (0, -1, 17):
        _expect({"display": {"event_page_cache_pages": bad}},
                "[display].event_page_cache_pages")
    _expect({"display": {"event_page_size": "100"}},
            "[display].event_page_size")
    _expect({"display": {"event_page_cache_pages": "3"}},
            "[display].event_page_cache_pages")
    print("✅ 类型/范围校验（节.键 文案）")


def test_priority_overrides_preset_toml_default():
    """优先级：显式 > 智能体预设 > toml > 域默认。"""
    class _Preset:
        max_turns = 30

    toml = {"agent": {"max_turns": 7}}
    # 1) 域默认
    assert resolve_effective_session(None).max_turns == 0
    # 2) toml
    assert resolve_effective_session(toml).max_turns == 7
    # 3) 智能体预设 > toml
    assert resolve_effective_session(toml, preset=_Preset()).max_turns == 30
    # 4) 显式 > 智能体预设 > toml
    assert resolve_effective_session(
        toml, preset=_Preset(),
        overrides=SessionOverrides(max_turns=5)).max_turns == 5
    # 显式未指定（None）不覆盖；0 是有效值（0=不限制）
    assert resolve_effective_session(
        toml, preset=_Preset(),
        overrides=SessionOverrides(compact_soft=0.6)).max_turns == 30
    assert resolve_effective_session(
        toml, overrides=SessionOverrides(max_turns=0)).max_turns == 0
    # 覆盖值同样过校验
    try:
        resolve_effective_session(toml, overrides=SessionOverrides(max_turns=-3))
    except ValueError:
        pass
    else:
        raise AssertionError("显式覆盖负数应报错")
    print("✅ 优先级（显式 > 智能体预设 > toml > 域默认）")


def test_example_template_display_defaults():
    """当前示例模板可解析，且 [display] 新键默认 100/3。"""
    import tomllib

    from deeparche.product.assets import example_assets as ea

    path = ea.locate_by_name("deeparche.example.toml")
    assert path is not None, "示例模板未找到"
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    display = data.get("display") or {}
    assert display.get("event_page_size") == 100, display
    assert display.get("event_page_cache_pages") == 3, display
    s = resolve_session_config(data)
    assert s.display_event_page_size == 100
    assert s.display_event_page_cache_pages == 3
    print("✅ 示例模板可解析，[display] 默认 100/3")


def test_load_config_layers_still_work():
    """四层合并仍生效（DEFAULTS 脚手架 + 用户/仓库/本地覆盖）。"""
    work = tempfile.mkdtemp(prefix="cfg_")
    write_config(work, "deeparche.toml",
        '[agent]\nmax_turns = 12\n', encoding="utf-8")
    cfg = load_config(work)
    assert (cfg.get("agent") or {}).get("max_turns") == 12
    assert "mcp" in cfg and "skills" in cfg  # 脚手架仍在
    print("✅ 四层合并（装载 + 覆盖）")


if __name__ == "__main__":
    setup_stdout()
    test_defaults_and_scaffolding()
    test_toml_section_reads()
    test_validation_errors()
    test_priority_overrides_preset_toml_default()
    test_example_template_display_defaults()
    test_load_config_layers_still_work()
    print("✅ 会话配置测试全部通过")
