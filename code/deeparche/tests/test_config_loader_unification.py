#!/usr/bin/env python3
"""配置加载统一（PLAN-000505 / OUT-000848）测试。

覆盖：
1. env 核心：read_env_values 纯读取（不写 os.environ、只读当前 source .env、
   不跨层合并/不向上扫描）；load_env 复用同一解析器；effective_env 覆盖语义；
2. EnvPolicy：missing=warn/error/ignore；headers 延迟模板；provenance sidecar
   （literal/env/mixed/missing/template/default；不返回 secret 值）；
3. typed env：仅 schema-aware 已知字段且 env-origin；字面类型错误仍 fail；
4. load_config：默认 warn、env 映射、provenance 不进 data/不写盘；
5. default 探测：统一 load_config(cwd, env=effective, missing="ignore")；
6. permissions / workspaces / state_watch / manifests 迁移；
7. ConfigManager.set_env_ref：冲突结构化、零写入、shared_refs/previous_ref/
   process_env_present、备份/回读/整体回滚；unset cleanup_env；
8. auth 复用同一 env-ref helper（无第二套 write_env 实现）；
9. raw TOML allowlist 静态守卫。

运行：python code/deeparche/tests/test_config_loader_unification.py
"""

from __future__ import annotations

import ast
import inspect
import json
import os
import sys
import tempfile
import warnings
from pathlib import Path
from unittest import mock

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))

from deeparche.tests._test_bootstrap import (  # noqa: E402
    assert_raises,
    scratch_path,
    scoped_user_config,
    setup_stdout,
)
from deeparche.tests._config_fixture import write_config  # noqa: E402


def _work(prefix: str) -> Path:
    return Path(scratch_path(prefix))


def _at(data, path):
    cur = data
    for key in path:
        cur = cur[key]
    return cur


def _assert_typed(cfg, entries):
    for path, expected in entries:
        got = _at(cfg, path)
        if isinstance(expected, bool):
            assert got is expected, (path, got, expected)
        elif isinstance(expected, int):
            assert type(got) is int and got == expected, (path, got, expected)
        else:
            assert type(got) is float and got == expected, (path, got, expected)


def test_env_core_read_and_load_share_parser_no_mutation():
    from deeparche.product.orch.env import (
        effective_env,
        load_env,
        read_env_values,
    )

    with scoped_user_config(prefix="cfg_unify_env_home_") as home:
        work = _work("cfg_unify_env_work_")
        parent = work.parent
        # 父目录 .env 不得被向上扫描
        (parent / ".env").write_text("PARENT_ONLY=1\n", encoding="utf-8")
        write_config(work, "deeparche.toml", "[display]\nverbose = false\n")
        write_config(work, ".env",
                     "# comment\n\nDUP=first\nDUP=second\nEMPTY=\n"
                     "LOCAL_ONLY=local\n")
        write_config(home, ".env", "USER_ONLY=user\nLOCAL_ONLY=user\n")
        os.environ["LOCAL_ONLY"] = "system"
        os.environ["SYSTEM_ONLY"] = "sys"
        os.environ.pop("DUP", None)
        os.environ.pop("EMPTY", None)
        os.environ.pop("USER_ONLY", None)
        os.environ.pop("PARENT_ONLY", None)
        try:
            values = read_env_values(str(work))
            assert values == {"DUP": "second", "EMPTY": "", "LOCAL_ONLY": "local"}, values
            assert "USER_ONLY" not in values, "不得合并 user .env"
            assert "PARENT_ONLY" not in values, "不得向上扫描"
            assert os.environ.get("LOCAL_ONLY") == "system", "read_env_values 不得写 os.environ"
            assert "DUP" not in os.environ and "EMPTY" not in os.environ

            eff = effective_env(str(work))
            assert eff["LOCAL_ONLY"] == "local", "source .env 覆盖 os.environ"
            assert eff["SYSTEM_ONLY"] == "sys", "未覆盖键回落 os.environ"
            assert "USER_ONLY" not in eff and "PARENT_ONLY" not in eff
            assert os.environ.get("LOCAL_ONLY") == "system", "effective_env 不得写 os.environ"

            load_env(str(work))
            assert os.environ["LOCAL_ONLY"] == "local"
            assert os.environ["DUP"] == "second"
            assert os.environ["EMPTY"] == ""
            assert "USER_ONLY" not in os.environ
            assert "PARENT_ONLY" not in os.environ
        finally:
            for key in ("LOCAL_ONLY", "SYSTEM_ONLY", "DUP", "EMPTY",
                        "USER_ONLY", "PARENT_ONLY"):
                os.environ.pop(key, None)
    print("✅ env 核心：read_env_values 纯读取/只读 source/无向上扫描；load_env 同解析器")


def test_resolve_env_tree_policies_provenance_and_headers():
    from deeparche.orch.providers import (
        EnvPolicy,
        ValueProvenance,
        resolve_env_tree,
    )

    assert EnvPolicy(missing="ignore").missing == "ignore"
    with assert_raises(ValueError):
        EnvPolicy(missing="bogus")
    env = {"A": "1", "B": "x", "BOOL": "true", "FLOAT": "1.5", "INT": "7"}
    node = {
        "literal": "plain",
        "env": "${A}",
        "mixed": "v-${B}-${A}",
        "missing": "${NOPE}",
        "headers": {"Authorization": "Bearer ${A}", "X": "static"},
        "list": ["${A}", "lit"],
    }
    prov: dict = {}
    with warnings.catch_warnings(record=True) as got:
        warnings.simplefilter("always")
        out = resolve_env_tree(node, where="配置", env=env, missing="warn",
                               provenance=prov)
    assert out["literal"] == "plain"
    assert out["env"] == "1"
    assert out["mixed"] == "v-x-1"
    assert out["missing"] == "${NOPE}", "warn 保留原样"
    assert out["headers"] == node["headers"], "headers 延迟模板不解析"
    assert out["list"] == ["1", "lit"]
    assert any("NOPE" in str(w.message) and "保留原样" in str(w.message)
               for w in got), [str(w.message) for w in got]
    assert prov["literal"] == ValueProvenance("literal", (), True)
    assert prov["env"] == ValueProvenance("env", ("A",), True)
    assert prov["mixed"] == ValueProvenance("mixed", ("B", "A"), True)
    assert prov["missing"] == ValueProvenance("missing", ("NOPE",), False)
    assert prov["headers"].kind == "template" and prov["headers"].resolved is False
    assert prov["headers"].env_refs == ("A",)
    assert prov["headers.Authorization"].kind == "template"
    assert prov["headers.Authorization"].env_refs == ("A",)
    assert prov["headers.X"].kind == "template"
    assert prov["list[0]"].kind == "env"
    assert prov["list[1]"].kind == "literal"
    # env-derived 仅 env/mixed/missing；literal/template 不标隐私
    assert prov["env"].env_derived and prov["mixed"].env_derived
    assert prov["missing"].env_derived
    assert not prov["literal"].env_derived
    assert not prov["headers"].env_derived
    assert not ValueProvenance("default", (), True).env_derived
    # 不返回 secret 值（provenance 只含变量名）
    assert "1" not in repr(prov["env"].env_refs)

    # missing=error 抛 ValueError；ignore 静默保留
    with assert_raises(ValueError) as ctx:
        resolve_env_tree({"k": "${NOPE}"}, env=env, missing="error")
    assert "NOPE" in str(ctx.value)
    with warnings.catch_warnings(record=True) as got2:
        warnings.simplefilter("always")
        out2 = resolve_env_tree({"k": "${NOPE}"}, env=env, missing="ignore")
    assert out2 == {"k": "${NOPE}"} and not got2

    # env 映射只读该映射（不双读 os.environ）
    os.environ["A"] = "os-value"
    os.environ["ONLY_OS"] = "os-only"
    try:
        out3 = resolve_env_tree(
            {"a": "${A}", "b": "${ONLY_OS}"}, env={"A": "map-value"},
            missing="ignore")
        assert out3["a"] == "map-value"
        assert out3["b"] == "${ONLY_OS}", "env 映射未含的键不得回落 os.environ"
    finally:
        os.environ.pop("A", None)
        os.environ.pop("ONLY_OS", None)
    print("✅ EnvPolicy/provenance：warn/error/ignore + headers 模板 + env 映射单源")


def test_typed_env_only_env_origin_and_literal_errors_fail():
    from deeparche.orch.providers import resolve_env_tree
    from deeparche.product.orch.config import (
        CONFIG_FIELD_TYPES,
        load_config,
        resolve_session_config,
    )

    env = {"B": "false", "I": "42", "F": "1.5", "BAD_B": "yes",
           "BAD_I": "4.2", "BAD_F": "nan"}
    out = resolve_env_tree(
        {"display": {"verbose": "${B}", "history_max": "${I}",
                     "input_history_lock_timeout": "${F}"}},
        env=env, typed=CONFIG_FIELD_TYPES)
    assert out["display"]["verbose"] is False
    assert out["display"]["history_max"] == 42
    assert out["display"]["input_history_lock_timeout"] == 1.5
    for var, path, node in (
            ("BAD_B", "display.verbose", {"display": {"verbose": "${BAD_B}"}}),
            ("BAD_I", "display.history_max",
             {"display": {"history_max": "${BAD_I}"}}),
            ("BAD_F", "display.input_history_lock_timeout",
             {"display": {"input_history_lock_timeout": "${BAD_F}"}})):
        try:
            resolve_env_tree(node, env=env, typed=CONFIG_FIELD_TYPES)
            raise AssertionError(f"非法 typed env 应失败: {var}")
        except ValueError as exc:
            assert path in str(exc), (path, exc)
            assert env[var] not in str(exc), "错误不得回显值"

    # 字面量不做类型转换；字面类型错误仍由下游 fail-visible
    lit = resolve_env_tree({"display": {"verbose": "false"}},
                           env=env, typed=CONFIG_FIELD_TYPES)
    assert lit["display"]["verbose"] == "false", "字面量不得被 typed env 转换"
    with assert_raises(ValueError):
        resolve_session_config({"display": {"verbose": "false"}})

    # load_config：env-origin typed 生效；字面量保持原样
    work = _work("cfg_unify_typed_")
    write_config(work, "deeparche.toml",
                 '[display]\nverbose = "${V_BOOL}"\nhistory_max = "${V_INT}"\n'
                 '[providers.p]\nbase_url = "https://x.invalid"\n'
                 'api_key = "${V_KEY}"\ntimeout = "${V_TIMEOUT}"\n')
    cfg = load_config(str(work), env={"V_BOOL": "true", "V_INT": "12",
                                      "V_KEY": "k", "V_TIMEOUT": "12.5"},
                      missing="ignore")
    assert cfg["display"]["verbose"] is True
    assert cfg["display"]["history_max"] == 12
    assert cfg["providers"]["p"]["timeout"] == 12.5
    assert cfg.provenance["display.verbose"].kind == "env"
    assert cfg.provenance["display.verbose"].env_refs == ("V_BOOL",)

    work2 = _work("cfg_unify_typed_lit_")
    write_config(work2, "deeparche.toml",
                 '[display]\nverbose = "true"\n'
                 '[providers.p]\nbase_url = "https://x.invalid"\n'
                 'api_key = "k"\ntimeout = "12.5"\n')
    cfg2 = load_config(str(work2), env={}, missing="ignore")
    assert cfg2["display"]["verbose"] == "true"
    assert cfg2.provenance["display.verbose"].kind == "literal"
    with assert_raises(ValueError):
        resolve_session_config(cfg2)
    from deeparche.orch.providers import load_providers
    with assert_raises(ValueError):
        load_providers(cfg2)
    print("✅ typed env：仅 env-origin 已知字段转换；字面类型错误仍 fail-visible")


def test_typed_env_extended_runtime_sections_env_origin():
    from deeparche.core.tools import ToolRegistry
    from deeparche.orch.bootstrap import build_mcp_server_config
    from deeparche.orch.providers import load_cost_presets, load_providers
    from deeparche.orch.subagent_config import parse_subagent_policy
    from deeparche.product.orch.app import make_mcp_manager, make_skill_manager
    from deeparche.product.orch.cache_keeper import resolve_cache_config
    from deeparche.product.orch.checkpoint import resolve_snapshot_settings
    from deeparche.product.orch.config import (
        SupervisorSettings,
        load_config,
        resolve_supervisor_settings,
    )
    from deeparche.product.orch.sandbox_policy import resolve_sandbox_limits

    work = _work("cfg_unify_typed_rt_")
    write_config(work, "deeparche.toml", r"""
[supervisor]
timeout_s = "${SUP_T}"
startup_grace_s = "${SUP_G}"
max_restarts = "${SUP_R}"
backoff_base_s = "${SUP_B}"

[snapshot]
enabled = "${SNAP_EN}"
max_file_size = "${SNAP_SIZE}"
max_files = "${SNAP_FILES}"
max_total_bytes = "${SNAP_TOTAL}"
stage_timeout_s = "${SNAP_STAGE}"
gitignore = "${SNAP_GI}"

[skills]
scan_depth = "${SK_DEPTH}"

[subagent]
enabled = "${SUB_EN}"
max_depth = "${SUB_DEPTH}"
allow_model_change = "${SUB_AMC}"
max_concurrent = "${SUB_CONC}"
max_total = "${SUB_TOTAL}"
wait_timeout = "${SUB_WAIT}"
wait_timeout_ms = "${SUB_MS}"
max_turns_max = "${SUB_MT}"

[mcp]
auto_reconnect = "${MCP_RC}"
reconnect_backoff_max = "${MCP_BACKOFF}"
lazy_threshold = "${MCP_LAZY}"

[[mcp.servers]]
name = "srv"
command = ["echo"]
timeout = "${MS_T}"
tool_timeout = "${MS_TT}"

[sandbox]
timeout_s = "${SB_T}"
pids_limit = "${SB_P}"

[cache]
keepalive = "smart"
ttl_s = "${CACHE_TTL}"
interval_s = "${CACHE_INT}"
interval_ratio = "${CACHE_RATIO}"
window_s = "${CACHE_WIN}"
budget_ratio = "${CACHE_BUD}"
min_recompute_savings = "${CACHE_SAVE}"
min_hit_ratio = "${CACHE_HIT}"
max_pings = "${CACHE_PINGS}"
max_ping_output_tokens = "${CACHE_OUT}"
min_interval_s = "${CACHE_MIN}"

[providers.p]
base_url = "https://x.invalid"
api_key = "k"
default_model = "mimo-v2.6-pro"
append_suffix = "${PROV_APPEND}"
timeout = "${PROV_T}"
max_retries = "${PROV_R}"

[providers.p.prompt_cache.breakpoints]
system = "${PROV_BP}"

[providers.p.cache]
ttl_s = "${PC_TTL}"
interval_s = "${PC_INT}"
interval_ratio = "${PC_RATIO}"
window_s = "${PC_WIN}"
budget_ratio = "${PC_BUD}"
min_recompute_savings = "${PC_SAVE}"
min_hit_ratio = "${PC_HIT}"
max_pings = "${PC_PINGS}"
max_ping_output_tokens = "${PC_OUT}"
min_interval_s = "${PC_MIN}"

[cost.presets.demo]
input_price = "${COST_IN}"
output_price = "${COST_OUT}"
reasoning_price = "${COST_REASON}"
cache_read_price = "${COST_CACHE}"
cache_write_price = "${COST_CACHEW}"

[[cost.presets.demo.overrides]]
when = { ctx_over = "${COST_CTX}", days = ["${COST_DAY}"] }
input_price = "${COST_O_IN}"
""")
    env = {
        "SUP_T": "75.5", "SUP_G": "90", "SUP_R": "4", "SUP_B": "0.25",
        "SNAP_EN": "false", "SNAP_SIZE": "1024", "SNAP_FILES": "50",
        "SNAP_TOTAL": "4096", "SNAP_STAGE": "15", "SNAP_GI": "false",
        "SK_DEPTH": "2",
        "SUB_EN": "true", "SUB_DEPTH": "4", "SUB_AMC": "false",
        "SUB_CONC": "2", "SUB_TOTAL": "10", "SUB_WAIT": "30.5",
        "SUB_MS": "1500", "SUB_MT": "8",
        "MCP_RC": "false", "MCP_BACKOFF": "12.5", "MCP_LAZY": "7",
        "MS_T": "45", "MS_TT": "500",
        "SB_T": "120", "SB_P": "64",
        "CACHE_TTL": "300", "CACHE_INT": "45", "CACHE_RATIO": "0.75",
        "CACHE_WIN": "2400", "CACHE_BUD": "0.4", "CACHE_SAVE": "0.002",
        "CACHE_HIT": "0.7", "CACHE_PINGS": "7", "CACHE_OUT": "2",
        "CACHE_MIN": "15",
        "PROV_APPEND": "false", "PROV_T": "33.5", "PROV_R": "5",
        "PROV_BP": "false",
        "PC_TTL": "600", "PC_INT": "120", "PC_RATIO": "0.6",
        "PC_WIN": "1800", "PC_BUD": "0.3", "PC_SAVE": "0.004",
        "PC_HIT": "0.9", "PC_PINGS": "9", "PC_OUT": "3",
        "PC_MIN": "20",
        "COST_IN": "0.5", "COST_OUT": "1.5", "COST_REASON": "1.5",
        "COST_CACHE": "0.1", "COST_CACHEW": "0.6",
        "COST_CTX": "100000", "COST_DAY": "3", "COST_O_IN": "0.4",
    }
    cfg = load_config(str(work), env=env, missing="ignore")
    _assert_typed(cfg, [
        (("supervisor", "timeout_s"), 75.5),
        (("supervisor", "startup_grace_s"), 90.0),
        (("supervisor", "max_restarts"), 4),
        (("supervisor", "backoff_base_s"), 0.25),
        (("snapshot", "enabled"), False),
        (("snapshot", "max_file_size"), 1024),
        (("snapshot", "max_files"), 50),
        (("snapshot", "max_total_bytes"), 4096),
        (("snapshot", "stage_timeout_s"), 15),
        (("snapshot", "gitignore"), False),
        (("skills", "scan_depth"), 2),
        (("subagent", "enabled"), True),
        (("subagent", "max_depth"), 4),
        (("subagent", "allow_model_change"), False),
        (("subagent", "max_concurrent"), 2),
        (("subagent", "max_total"), 10),
        (("subagent", "wait_timeout"), 30.5),
        (("subagent", "wait_timeout_ms"), 1500),
        (("subagent", "max_turns_max"), 8),
        (("mcp", "auto_reconnect"), False),
        (("mcp", "reconnect_backoff_max"), 12.5),
        (("mcp", "lazy_threshold"), 7),
        (("mcp", "servers", 0, "timeout"), 45.0),
        (("mcp", "servers", 0, "tool_timeout"), 500.0),
        (("sandbox", "timeout_s"), 120),
        (("sandbox", "pids_limit"), 64),
        (("cache", "ttl_s"), 300.0),
        (("cache", "interval_s"), 45.0),
        (("cache", "interval_ratio"), 0.75),
        (("cache", "window_s"), 2400.0),
        (("cache", "budget_ratio"), 0.4),
        (("cache", "min_recompute_savings"), 0.002),
        (("cache", "min_hit_ratio"), 0.7),
        (("cache", "max_pings"), 7),
        (("cache", "max_ping_output_tokens"), 2),
        (("cache", "min_interval_s"), 15.0),
        (("providers", "p", "append_suffix"), False),
        (("providers", "p", "timeout"), 33.5),
        (("providers", "p", "max_retries"), 5),
        (("providers", "p", "prompt_cache", "breakpoints", "system"), False),
        (("providers", "p", "cache", "ttl_s"), 600.0),
        (("providers", "p", "cache", "interval_s"), 120.0),
        (("providers", "p", "cache", "interval_ratio"), 0.6),
        (("providers", "p", "cache", "window_s"), 1800.0),
        (("providers", "p", "cache", "budget_ratio"), 0.3),
        (("providers", "p", "cache", "min_recompute_savings"), 0.004),
        (("providers", "p", "cache", "min_hit_ratio"), 0.9),
        (("providers", "p", "cache", "max_pings"), 9),
        (("providers", "p", "cache", "max_ping_output_tokens"), 3),
        (("providers", "p", "cache", "min_interval_s"), 20.0),
        (("cost", "presets", "demo", "input_price"), 0.5),
        (("cost", "presets", "demo", "output_price"), 1.5),
        (("cost", "presets", "demo", "reasoning_price"), 1.5),
        (("cost", "presets", "demo", "cache_read_price"), 0.1),
        (("cost", "presets", "demo", "cache_write_price"), 0.6),
        (("cost", "presets", "demo", "overrides", 0,
          "when", "ctx_over"), 100000),
        (("cost", "presets", "demo", "overrides", 0,
          "when", "days", 0), 3),
        (("cost", "presets", "demo", "overrides", 0,
          "input_price"), 0.4),
    ])
    assert cfg.provenance["supervisor.timeout_s"].env_refs == ("SUP_T",)
    assert cfg.provenance["providers.p.cache.ttl_s"].kind == "env"
    assert cfg.provenance[
        "cost.presets.demo.overrides[0].when.ctx_over"].env_refs == ("COST_CTX",)

    sup = resolve_supervisor_settings(cfg)
    assert sup == SupervisorSettings(
        timeout_s=75.5, startup_grace_s=90.0, max_restarts=4,
        backoff_base_s=0.25), sup

    snap = resolve_snapshot_settings(cfg)
    assert (snap.enabled, snap.max_file_size, snap.max_files,
            snap.max_total_bytes, snap.stage_timeout_s,
            snap.gitignore) == (False, 1024, 50, 4096, 15, False)

    assert make_skill_manager(str(work), cfg).scan_depth == 2

    policy = parse_subagent_policy(cfg["subagent"])
    assert policy == {
        "enabled": True, "max_depth": 4, "allow_model_change": False,
        "max_concurrent": 2, "max_total": 10, "wait_timeout": 30.5,
        "wait_timeout_ms": 1500, "max_turns_max": 8}, policy

    mgr = make_mcp_manager(ToolRegistry(), cfg.get("tools"), str(work),
                           cfg.get("mcp"))
    assert mgr._auto_reconnect is False
    assert mgr._reconnect_backoff_max == 12.5
    srv = build_mcp_server_config(cfg["mcp"]["servers"][0])
    assert (srv.timeout, srv.tool_timeout) == (45.0, 500.0)

    cg = resolve_cache_config(cfg, "other")
    assert (cg.keepalive, cg.ttl_s, cg.interval_s, cg.interval_ratio,
            cg.window_s, cg.budget_ratio, cg.min_recompute_savings,
            cg.min_hit_ratio, cg.max_pings, cg.max_ping_output_tokens,
            cg.min_interval_s) == (
        "smart", 300.0, 45.0, 0.75, 2400.0, 0.4, 0.002, 0.7,
        7, 2, 15.0), cg
    cp = resolve_cache_config(cfg, "p")
    assert (cp.ttl_s, cp.interval_s, cp.interval_ratio, cp.window_s,
            cp.budget_ratio, cp.min_recompute_savings, cp.min_hit_ratio,
            cp.max_pings, cp.max_ping_output_tokens,
            cp.min_interval_s) == (
        600.0, 120.0, 0.6, 1800.0, 0.3, 0.004, 0.9, 9, 3, 20.0), cp

    spec = load_providers(cfg)["p"]
    assert spec.append_suffix is False
    assert spec.timeout == 33.5 and spec.max_retries == 5
    assert spec.prompt_cache["breakpoints"]["system"] is False

    assert resolve_sandbox_limits(cfg) == {
        "timeout": 120, "pids_limit": 64}

    pricing = load_cost_presets(cfg)["demo"]
    assert (pricing.input_price, pricing.output_price,
            pricing.reasoning_price, pricing.cache_read_price,
            pricing.cache_write_price) == (0.5, 1.5, 1.5, 0.1, 0.6)
    ov = pricing.overrides[0]
    assert (ov.ctx_over, ov.days, ov.input_price) == (100000, (3,), 0.4)
    print("✅ typed env 扩容：supervisor/snapshot/cache/provider.cache/mcp/"
          "sandbox/subagent/cost/models-call 运行面生效")


def test_typed_env_extended_runtime_sections_literal_errors():
    from deeparche.core.tools import ToolRegistry
    from deeparche.orch.providers import load_cost_presets
    from deeparche.orch.subagent_config import parse_subagent_policy
    from deeparche.product.orch.app import make_mcp_manager, make_skill_manager
    from deeparche.product.orch.cache_keeper import resolve_cache_config
    from deeparche.product.orch.checkpoint import resolve_snapshot_settings
    from deeparche.product.orch.config import (
        load_config,
        resolve_supervisor_settings,
    )
    from deeparche.product.orch.hot_reload import resolve_config as resolve_reload
    from deeparche.product.orch.sandbox_policy import resolve_sandbox_limits

    work = _work("cfg_unify_typed_rt_lit_")
    write_config(work, "deeparche.toml", r"""
[supervisor]
timeout_s = "75.5"
max_restarts = "4"

[snapshot]
enabled = "true"
max_files = "many"
stage_timeout_s = "bad"

[skills]
scan_depth = "two"

[subagent]
enabled = "false"
max_depth = "4"

[mcp]
auto_reconnect = "false"
reconnect_backoff_max = "not-a-number"

[sandbox]
timeout_s = "120.5"
pids_limit = "64.5"

[cache]
keepalive = "smart"
ttl_s = "300"
max_pings = "7"

[providers.p]
base_url = "https://x.invalid"
api_key = "k"

[providers.p.prompt_cache.breakpoints]
system = "false"

[providers.p.cache]
ttl_s = "600"
max_pings = "9"

[cost.presets.demo]
input_price = "0.5"
output_price = "1.5"
reasoning_price = "1.5"
cache_read_price = "0.1"

[[cost.presets.demo.overrides]]
when = { ctx_over = "1000" }
input_price = "0.4"

[tools]
default_async = "false"
hot_reload_interval = "fast"
""")
    cfg = load_config(str(work), env={}, missing="ignore")
    for path in (
            ("supervisor", "timeout_s"), ("snapshot", "enabled"),
            ("skills", "scan_depth"), ("subagent", "max_depth"),
            ("mcp", "auto_reconnect"), ("mcp", "reconnect_backoff_max"),
            ("sandbox", "timeout_s"), ("cache", "ttl_s"),
            ("cache", "max_pings"), ("providers", "p", "cache", "ttl_s"),
            ("providers", "p", "prompt_cache", "breakpoints", "system"),
            ("cost", "presets", "demo", "input_price"),
            ("tools", "default_async"), ("tools", "hot_reload_interval")):
        got = _at(cfg, path)
        assert type(got) is str, (path, got)
    assert cfg.provenance["supervisor.timeout_s"].kind == "literal"
    assert cfg.provenance["providers.p.cache.ttl_s"].kind == "literal"

    with assert_raises(ValueError):
        resolve_supervisor_settings(cfg)
    with assert_raises(ValueError):
        resolve_cache_config(cfg, "other")
    with assert_raises(ValueError):
        resolve_cache_config(cfg, "p")
    with assert_raises(ValueError):
        make_mcp_manager(ToolRegistry(), cfg.get("tools"), str(work),
                         cfg.get("mcp"))
    with assert_raises(ValueError):
        resolve_reload(cfg["tools"])
    with assert_raises(ValueError):
        resolve_sandbox_limits(cfg)
    with assert_raises(ValueError):
        parse_subagent_policy(cfg["subagent"])
    with assert_raises(ValueError):
        make_skill_manager(str(work), cfg)
    with assert_raises(ValueError):
        load_cost_presets(cfg)
    with warnings.catch_warnings(record=True) as got:
        warnings.simplefilter("always")
        snap = resolve_snapshot_settings(cfg)
    assert snap.enabled is True and snap.max_files == 0
    assert any("[snapshot]" in str(w.message) for w in got), (
        [str(w.message) for w in got])
    print("✅ typed env 字面类型错误：保持原样并由下游 fail-visible（含可见告警）")


def test_typed_env_models_and_model_calls_env_origin():
    from deeparche.orch.model_config import resolve_model_config
    from deeparche.product.orch.agent_config import validate_model_calls_table
    from deeparche.product.orch.config import load_config
    from deeparche.product.orch.model_calls.discriminator import parse_band
    from deeparche.product.orch.model_calls.service import SystemModelCallService

    work = _work("cfg_unify_typed_mc_")
    write_config(work, "deeparche.toml", r"""
[models."mimo-v2.6-pro"]
thinking = "${MD_THINK}"
max_output_tokens = "${MD_OUT}"
context_window = "${MD_CTX}"
video_fps = "${MD_FPS}"
temperature = "${MD_TEMP}"
top_p = "${MD_TOPP}"
frequency_penalty = "${MD_FP}"
presence_penalty = "${MD_PP}"

[model_calls.reviewer]
enabled = "${MC_ENABLED}"
no_response_timeout_s = "${MC_TIMEOUT}"
max_tokens = "${MC_MAX}"
max_retries = "${MC_RETRY}"
thinking = "${MC_THINK}"
uncertain_band = ["${MC_LOW}", "${MC_HIGH}"]

[model_calls.title]
enabled = "${MCT_ENABLED}"
no_response_timeout_s = "${MCT_TIMEOUT}"
max_tokens = "${MCT_MAX}"
max_retries = "${MCT_RETRY}"
thinking = "${MCT_THINK}"
""")
    env = {
        "MD_THINK": "false", "MD_OUT": "4096", "MD_CTX": "1048576",
        "MD_FPS": "2.5", "MD_TEMP": "0.2", "MD_TOPP": "0.9",
        "MD_FP": "0.1", "MD_PP": "0.3",
        "MC_ENABLED": "true", "MC_TIMEOUT": "30.5", "MC_MAX": "4096",
        "MC_RETRY": "2", "MC_THINK": "false",
        "MC_LOW": "0.2", "MC_HIGH": "0.8",
        "MCT_ENABLED": "false", "MCT_TIMEOUT": "15.5", "MCT_MAX": "512",
        "MCT_RETRY": "1", "MCT_THINK": "true",
    }
    cfg = load_config(str(work), env=env, missing="ignore")
    _assert_typed(cfg, [
        (("models", "mimo-v2.6-pro", "thinking"), False),
        (("models", "mimo-v2.6-pro", "max_output_tokens"), 4096),
        (("models", "mimo-v2.6-pro", "context_window"), 1048576),
        (("models", "mimo-v2.6-pro", "video_fps"), 2.5),
        (("models", "mimo-v2.6-pro", "temperature"), 0.2),
        (("models", "mimo-v2.6-pro", "top_p"), 0.9),
        (("models", "mimo-v2.6-pro", "frequency_penalty"), 0.1),
        (("models", "mimo-v2.6-pro", "presence_penalty"), 0.3),
        (("model_calls", "reviewer", "enabled"), True),
        (("model_calls", "reviewer", "no_response_timeout_s"), 30.5),
        (("model_calls", "reviewer", "max_tokens"), 4096),
        (("model_calls", "reviewer", "max_retries"), 2),
        (("model_calls", "reviewer", "thinking"), False),
        (("model_calls", "title", "enabled"), False),
        (("model_calls", "title", "no_response_timeout_s"), 15.5),
        (("model_calls", "title", "max_tokens"), 512),
        (("model_calls", "title", "max_retries"), 1),
        (("model_calls", "title", "thinking"), True),
    ])
    band = cfg["model_calls"]["reviewer"]["uncertain_band"]
    assert band == [0.2, 0.8] and all(type(x) is float for x in band), band
    assert cfg.provenance["models.mimo-v2.6-pro.context_window"].kind == "env"
    assert cfg.provenance["model_calls.reviewer.max_tokens"].kind == "env"
    assert cfg.provenance[
        "model_calls.reviewer.uncertain_band[0]"].kind == "env"

    mcfg = resolve_model_config("mimo-v2.6-pro", cfg, {})
    assert mcfg["thinking"] is False
    assert mcfg["max_output_tokens"] == 4096
    assert mcfg["context_window"] == 1048576
    assert mcfg["video_fps"] == 2.5
    sampling = mcfg["sampling"]
    assert (sampling.temperature, sampling.top_p,
            sampling.frequency_penalty,
            sampling.presence_penalty) == (0.2, 0.9, 0.1, 0.3)

    validate_model_calls_table(cfg["model_calls"])
    assert parse_band(band) == (0.2, 0.8)
    svc = SystemModelCallService(
        str(work), include_user=False, config_override=cfg["model_calls"])
    assert svc.is_enabled("reviewer") is True
    assert svc.is_enabled("title") is False
    assert svc._resolve_limits(
        svc.spec("reviewer"), cfg["model_calls"]["reviewer"]) == (
        30.5, 4096, 2)
    assert svc._resolve_limits(
        svc.spec("title"), cfg["model_calls"]["title"]) == (15.5, 512, 1)
    print("✅ typed env 扩容：models.*（含点号模型名）/model_calls.* 生效")


def test_typed_env_models_and_model_calls_literal_errors():
    from deeparche.orch.model_config import resolve_model_config
    from deeparche.product.orch.agent_config import validate_model_calls_table
    from deeparche.product.orch.config import load_config
    from deeparche.product.orch.model_calls.discriminator import parse_band
    from deeparche.product.orch.model_calls.service import SystemModelCallService

    work = _work("cfg_unify_typed_mc_lit_")
    write_config(work, "deeparche.toml", r"""
[models."mimo-v2.6-pro"]
video_fps = "fast"
thinking = "false"
context_window = "1048576"

[model_calls.reviewer]
enabled = "true"
no_response_timeout_s = "30.5"
max_tokens = "4096"
max_retries = "2"
thinking = "false"
uncertain_band = ["low", "0.8"]
""")
    cfg = load_config(str(work), env={}, missing="ignore")
    for path in (
            ("models", "mimo-v2.6-pro", "video_fps"),
            ("models", "mimo-v2.6-pro", "thinking"),
            ("models", "mimo-v2.6-pro", "context_window"),
            ("model_calls", "reviewer", "enabled"),
            ("model_calls", "reviewer", "max_tokens"),
            ("model_calls", "reviewer", "max_retries"),
            ("model_calls", "reviewer", "no_response_timeout_s"),
            ("model_calls", "reviewer", "thinking")):
        assert type(_at(cfg, path)) is str, (path, _at(cfg, path))
    assert cfg.provenance["models.mimo-v2.6-pro.video_fps"].kind == "literal"

    with assert_raises(ValueError):
        resolve_model_config("mimo-v2.6-pro", cfg, {})
    with assert_raises(ValueError):
        validate_model_calls_table(cfg["model_calls"])
    with assert_raises(ValueError):
        parse_band(cfg["model_calls"]["reviewer"]["uncertain_band"])
    svc = SystemModelCallService(
        str(work), include_user=False, config_override=cfg["model_calls"])
    with assert_raises(ValueError):
        svc._resolve_limits(
            svc.spec("reviewer"), cfg["model_calls"]["reviewer"])
    print("✅ typed env 字面类型：models/model_calls 保持原样并 fail-visible")


def test_typed_env_tools_fields_and_limits():
    from deeparche.product.orch.config import load_config
    from deeparche.product.orch.hot_reload import resolve_config as resolve_reload
    from deeparche.product.tools.registry import build_tool_limits

    specs = [
        ("tools", "default_async", "T_ASYNC", "false", False),
        ("tools", "result_truncate_limit", "T_TRUNC", "12345", 12345),
        ("tools", "change_log_max", "T_CHANGE", "9", 9),
        ("tools", "product_packs", "T_PACKS", "false", False),
        ("tools", "hot_reload_interval", "T_HOT", "2.5", 2.5),
        ("tools.file", "read_default_lines", "TF_READ", "123", 123),
        ("tools.file", "read_footer_reserve", "TF_FOOTER", "45", 45),
        ("tools.file", "grep_max_results", "TF_GREP", "55", 55),
        ("tools.file", "grep_file_max_bytes", "TF_GREPBYTES", "600", 600),
        ("tools.file", "grep_line_max_chars", "TF_GREPLINE", "70", 70),
        ("tools.file", "glob_max_results", "TF_GLOB", "80", 80),
        ("tools.webfetch", "timeout_s", "TWF_T", "12.5", 12.5),
        ("tools.webfetch", "max_bytes", "TWF_MAX", "1000", 1000),
        ("tools.webfetch", "hard_max_bytes", "TWF_HARD", "2000", 2000),
        ("tools.webfetch", "max_chars", "TWF_CHARS", "300", 300),
        ("tools.webfetch", "max_redirects", "TWF_REDIR", "4", 4),
        ("tools.webfetch", "max_body_bytes", "TWF_BODY", "500", 500),
        ("tools.webfetch", "block_private_addresses", "TWF_BLOCK", "false", False),
        ("tools.websearch", "timeout_s", "TWS_T", "11.5", 11.5),
        ("tools.websearch", "max_bytes", "TWS_MAX", "900", 900),
        ("tools.websearch", "max_results", "TWS_RES", "6", 6),
        ("tools.websearch", "max_chars", "TWS_CHARS", "700", 700),
        ("tools.websearch", "snippet_chars", "TWS_SNIP", "120", 120),
        ("tools.shell", "default_timeout_s", "TSH_T", "300.5", 300.5),
        ("tools.shell", "error_detail_chars", "TSH_ERR", "1500", 1500),
        ("tools.media", "media_max_base64_mb", "TM_MB", "25", 25),
        ("tools.repo_map", "no_ignore", "TRM_IGNORE", "false", False),
        ("tools.repo_map", "token_budget", "TRM_TOK", "4096", 4096),
        ("tools.repo_map", "max_files", "TRM_FILES", "300", 300),
        ("tools.repo_map", "max_file_bytes", "TRM_BYTES", "1024", 1024),
        ("tools.skill", "file_list_max", "TSK_FILE", "33", 33),
        ("tools.skill", "name_list_max", "TSK_NAME", "44", 44),
        ("tools.mcp", "list_page_size", "TMCP_PAGE", "12", 12),
        ("tools.mcp", "lazy_threshold", "TMCP_LAZY", "5", 5),
        ("tools.persistent", "max_tokens", "TP_MAX", "2048", 2048),
        ("tools.persistent", "total_max_tokens", "TP_TOTAL", "4096", 4096),
        ("tools.subagent", "session_limit", "TSUB_SESS", "77", 77),
        ("tools.subagent", "list_limit", "TSUB_LIST", "66", 66),
        ("tools.goal", "audit_page_size", "TG_AUDIT", "88", 88),
        ("tools.model_info", "page_size", "TMI_PAGE", "99", 99),
        ("tools.todo", "list_limit", "TTODO_LIST", "111", 111),
        ("tools.memory", "search_limit", "TMEM_SEARCH", "8", 8),
        ("tools.memory", "snippet_chars", "TMEM_SNIP", "222", 222),
        ("tools.memory", "file_max_bytes", "TMEM_FILE", "1048576", 1048576),
        ("tools.memory", "footer_reserve", "TMEM_FOOTER", "77", 77),
        ("tools.code_index", "top_k", "TCI_TOPK", "7", 7),
        ("tools.code_index", "batch", "TCI_BATCH", "16", 16),
        ("tools.code_index", "chunk_lines", "TCI_LINES", "40", 40),
        ("tools.code_index", "chunk_overlap", "TCI_OVERLAP", "8", 8),
        ("tools.code_index", "max_file_bytes", "TCI_BYTES", "512000", 512000),
        ("tools.code_index", "max_chunks", "TCI_CHUNKS", "5000", 5000),
        ("tools.code_index", "dimension", "TCI_DIM", "1536", 1536),
        ("tools.code_index", "timeout_s", "TCI_TIMEOUT", "25.5", 25.5),
        ("tools.code_index", "lock_timeout_s", "TCI_LOCK", "42.5", 42.5),
        ("tools.code_index", "min_score", "TCI_SCORE", "0.35", 0.35),
        ("tools.feishu_notify", "timeout_s", "TFN_T", "12.5", 12.5),
        ("tools.feishu_notify", "max_chars", "TFN_CHARS", "3900", 3900),
        ("tools.feishu_notify", "max_file_bytes", "TFN_FILE", "1000", 1000),
        ("tools.feishu_notify", "max_image_bytes", "TFN_IMG", "2000", 2000),
        ("tools.feishu_notify", "max_opus_bytes", "TFN_OPUS", "3000", 3000),
        ("tools.feishu_notify", "max_video_bytes", "TFN_VID", "4000", 4000),
    ]
    env = {var: raw for _sec, _key, var, raw, _val in specs}
    by_sec: dict[str, list[tuple[str, str]]] = {}
    expected = []
    for sec, key, var, _raw, val in specs:
        by_sec.setdefault(sec, []).append((key, var))
        expected.append(((*sec.split("."), key), val))
    lines = []
    for sec, items in by_sec.items():
        lines.append(f"[{sec}]")
        for key, var in items:
            lines.append(f'{key} = "${{{var}}}"')
        lines.append("")
    lines.append(r"""
[tools.feishu_notify.targets.team]
kind = "chat"
id = "oc_demo"
label = "Team"
enabled = "${FT_TEAM}"

[tools.feishu_notify.targets."ops.eu"]
kind = "chat"
id = "oc_ops"
label = "Ops"
enabled = "${FT_OPS}"
""")
    env.update({"FT_TEAM": "false", "FT_OPS": "true"})
    expected.extend([
        (("tools", "feishu_notify", "targets", "team", "enabled"), False),
        (("tools", "feishu_notify", "targets", "ops.eu", "enabled"), True),
    ])
    work = _work("cfg_unify_typed_tools_")
    write_config(work, "deeparche.toml", "\n".join(lines))
    cfg = load_config(str(work), env=env, missing="ignore")
    _assert_typed(cfg, expected)
    assert cfg["tools"]["default_async"] is False
    assert cfg["tools"]["product_packs"] is False
    assert cfg.provenance["tools.webfetch.timeout_s"].kind == "env"
    assert cfg.provenance[
        "tools.webfetch.block_private_addresses"].kind == "env"
    assert cfg["tools"]["webfetch"]["block_private_addresses"] is False
    assert cfg.provenance[
        "tools.feishu_notify.targets.ops.eu.enabled"].kind == "env"

    lim = build_tool_limits(cfg["tools"])
    assert (lim.result_budget, lim.read_default_lines, lim.read_footer_reserve,
            lim.grep_max_results, lim.grep_file_max_bytes,
            lim.grep_line_max_chars, lim.glob_max_results) == (
        12345, 123, 45, 55, 600, 70, 80)
    assert (lim.webfetch_timeout_s, lim.webfetch_max_bytes,
            lim.webfetch_hard_max_bytes, lim.webfetch_max_chars,
            lim.webfetch_max_redirects, lim.webfetch_max_body_bytes) == (
        12.5, 1000, 2000, 300, 4, 500)
    assert lim.webfetch_block_private_addresses is False
    assert lim.webfetch_allowed_private_hosts == ()
    assert (lim.websearch_timeout_s, lim.websearch_max_bytes,
            lim.websearch_max_results, lim.websearch_max_chars,
            lim.websearch_snippet_chars) == (11.5, 900, 6, 700, 120)
    assert (lim.shell_default_timeout_s,
            lim.shell_error_detail_chars) == (300.5, 1500)
    assert lim.media_max_base64_mb == 25
    assert (lim.repo_map_token_budget, lim.repo_map_max_files,
            lim.repo_map_max_file_bytes) == (4096, 300, 1024)
    assert (lim.skill_file_list_max, lim.skill_name_list_max) == (33, 44)
    assert (lim.mcp_list_page_size, lim.mcp_lazy_threshold) == (12, 5)
    assert (lim.persistent_max_tokens,
            lim.persistent_total_max_tokens) == (2048, 4096)
    assert (lim.subagent_session_limit,
            lim.subagent_list_limit) == (77, 66)
    assert (lim.tools_audit_page_size, lim.model_info_page_size,
            lim.todo_list_limit, lim.memory_search_limit,
            lim.memory_snippet_chars, lim.memory_docs_file_max_bytes,
            lim.memory_footer_reserve, lim.change_log_max) == (
        88, 99, 111, 8, 222, 1048576, 77, 9)
    assert resolve_reload(cfg["tools"])["interval"] == 2.5

    pack_dir = (code_dir / "deeparche" / "product" / "tools" / "packs"
                / "feishu_notify")
    sys.path.insert(0, str(pack_dir))
    try:
        from feishu_targets import parse_targets
    finally:
        sys.path.remove(str(pack_dir))
    targets = parse_targets(cfg["tools"]["feishu_notify"])
    assert targets["team"].enabled is False
    assert targets["ops.eu"].enabled is True

    lit_work = _work("cfg_unify_typed_tools_lit_")
    write_config(lit_work, "deeparche.toml", r"""
[tools]
default_async = "false"
hot_reload_interval = "fast"
result_truncate_limit = "12"
change_log_max = "9"
product_packs = "false"

[tools.webfetch]
timeout_s = "slow"
max_bytes = "12x"

[tools.repo_map]
no_ignore = "false"

[tools.code_index]
lock_timeout_s = "42.5"

[tools.feishu_notify.targets.team]
kind = "chat"
id = "oc_demo"
label = "Team"
enabled = "false"
""")
    lit = load_config(str(lit_work), env={}, missing="ignore")
    for path in (
            ("tools", "default_async"), ("tools", "hot_reload_interval"),
            ("tools", "result_truncate_limit"), ("tools", "change_log_max"),
            ("tools", "product_packs"), ("tools", "webfetch", "timeout_s"),
            ("tools", "webfetch", "max_bytes"),
            ("tools", "repo_map", "no_ignore"),
            ("tools", "code_index", "lock_timeout_s"),
            ("tools", "feishu_notify", "targets", "team", "enabled")):
        assert type(_at(lit, path)) is str, (path, _at(lit, path))
    assert lit.provenance["tools.webfetch.timeout_s"].kind == "literal"
    with assert_raises(ValueError):
        resolve_reload(lit["tools"])
    with warnings.catch_warnings(record=True) as got:
        warnings.simplefilter("always")
        build_tool_limits(lit["tools"])
    msgs = " ".join(str(w.message) for w in got)
    assert "tools.webfetch.timeout_s" in msgs, msgs
    assert "tools.webfetch.max_bytes" in msgs, msgs
    sys.path.insert(0, str(pack_dir))
    try:
        from feishu_targets import parse_targets
        from feishu_transport import FeishuError
    finally:
        sys.path.remove(str(pack_dir))
    with assert_raises(FeishuError):
        parse_targets(lit["tools"]["feishu_notify"])
    print("✅ typed env 扩容：tools 全字段/limits/feishu target；字面错误可见")


def test_typed_env_webfetch_ssrf_config():
    from deeparche.product.orch.config import load_config
    from deeparche.product.tools.registry import build_tool_limits

    work = _work("cfg_unify_ssrf_bool_")
    write_config(work, "deeparche.toml", r"""
[tools.webfetch]
block_private_addresses = "${TWF_SSRF}"
""")
    cfg = load_config(str(work), env={"TWF_SSRF": " true "}, missing="ignore")
    assert cfg["tools"]["webfetch"]["block_private_addresses"] is True
    assert cfg.provenance[
        "tools.webfetch.block_private_addresses"].kind == "env"
    assert build_tool_limits(
        cfg["tools"]).webfetch_block_private_addresses is True
    cfg = load_config(str(work), env={"TWF_SSRF": "false"}, missing="ignore")
    assert cfg["tools"]["webfetch"]["block_private_addresses"] is False
    assert build_tool_limits(
        cfg["tools"]).webfetch_block_private_addresses is False

    for bad in ("yes", "1", "0", "on"):
        with assert_raises(ValueError) as raised:
            load_config(str(work), env={"TWF_SSRF": bad}, missing="ignore")
        assert bad not in str(raised.value), str(raised.value)

    lit_work = _work("cfg_unify_ssrf_lit_")
    write_config(lit_work, "deeparche.toml", r"""
[tools.webfetch]
block_private_addresses = false
allowed_private_hosts = ["${TWF_HOST}", "10.0.0.0/8"]
""")
    lit = load_config(str(lit_work), env={"TWF_HOST": "localhost"},
                      missing="ignore")
    assert lit["tools"]["webfetch"]["block_private_addresses"] is False
    assert lit["tools"]["webfetch"]["allowed_private_hosts"] == [
        "localhost", "10.0.0.0/8"]
    assert lit.provenance[
        "tools.webfetch.allowed_private_hosts[0]"].kind == "env"
    lim = build_tool_limits(lit["tools"])
    assert lim.webfetch_block_private_addresses is False
    assert isinstance(lim.webfetch_block_private_addresses, bool)
    assert lim.webfetch_allowed_private_hosts == ("localhost", "10.0.0.0/8")
    assert isinstance(lim.webfetch_allowed_private_hosts, tuple)

    whole_work = _work("cfg_unify_ssrf_whole_")
    write_config(whole_work, "deeparche.toml", r"""
[tools.webfetch]
allowed_private_hosts = "${TWF_LIST}"
""")
    whole = load_config(
        str(whole_work), env={"TWF_LIST": "localhost,10.0.0.0/8"},
        missing="ignore")
    assert whole["tools"]["webfetch"]["allowed_private_hosts"] == \
        "localhost,10.0.0.0/8"
    with warnings.catch_warnings(record=True) as got:
        warnings.simplefilter("always")
        whole_lim = build_tool_limits(whole["tools"])
    msgs = " ".join(str(w.message) for w in got)
    assert "tools.webfetch.allowed_private_hosts" in msgs, msgs
    assert whole_lim.webfetch_allowed_private_hosts == ()
    assert isinstance(whole_lim.webfetch_allowed_private_hosts, tuple)

    with warnings.catch_warnings(record=True) as got:
        warnings.simplefilter("always")
        miss = load_config(str(lit_work), env={}, missing="warn")
    assert miss["tools"]["webfetch"]["allowed_private_hosts"] == [
        "${TWF_HOST}", "10.0.0.0/8"]
    assert any("TWF_HOST" in str(w.message) for w in got), \
        [str(w.message) for w in got]
    import deeparche.builtin.webfetch_tool as wf
    with warnings.catch_warnings(record=True) as got:
        warnings.simplefilter("always")
        policy = wf._compile_ssrf_policy(
            True, miss["tools"]["webfetch"]["allowed_private_hosts"])
    assert policy.trusted_host_exact == frozenset()
    assert any("${TWF_HOST}" in str(w.message) for w in got), \
        [str(w.message) for w in got]
    print("✅ typed env webfetch SSRF：env bool/非法 fail-visible/literal 透传/"
          "list 元素 env/整表 env 回退 ()")


def test_typed_env_manifest_extended_fields():
    from deeparche.orch.bootstrap import build_mcp_server_config
    from deeparche.product.manifest.loader import load_manifest
    from deeparche.product.orch.agent_config import validate_model_calls_table
    from deeparche.product.tools.namespace import build_unit_from_pack

    tool_pkg = _work("cfg_unify_manifest_tool_ext_")
    tool_pkg.mkdir(parents=True, exist_ok=True)
    tool_toml = tool_pkg / "tool.toml"
    tool_toml.write_text(
        '[tool]\nname = "demo"\ndescription = "d"\n'
        'entry = "entry.py:register"\ntools = ["demo_tool"]\n'
        'prefix = "${MPREFIX}"\n', encoding="utf-8")
    pack = load_manifest(tool_toml, env={"MPREFIX": "true"})
    assert pack.section["prefix"] is True
    unit = build_unit_from_pack(pack, source="user", priority=1)
    assert unit.prefix is True
    tool_toml.write_text(
        '[tool]\nname = "demo"\ndescription = "d"\n'
        'entry = "entry.py:register"\ntools = ["demo_tool"]\n'
        'prefix = "true"\n', encoding="utf-8")
    lit_pack = load_manifest(tool_toml, env={})
    assert lit_pack.section["prefix"] == "true"
    with assert_raises(ValueError):
        build_unit_from_pack(lit_pack, source="user", priority=1)

    chan_pkg = _work("cfg_unify_manifest_chan_ext_")
    chan_pkg.mkdir(parents=True, exist_ok=True)
    chan_toml = chan_pkg / "channel.toml"
    chan_toml.write_text(
        '[channel]\nname = "demo"\ndescription = "d"\n'
        'enabled = "${CH_EN}"\n'
        '[channel.capabilities]\n'
        'text = "${CAP_TEXT}"\nimage = "${CAP_IMG}"\n'
        'stream = "${CAP_STREAM}"\napproval_modal = "${CAP_MODAL}"\n'
        'queue_edit = "${CAP_EDIT}"\ntool_select = "${CAP_SELECT}"\n'
        'session_switch = "${CAP_SWITCH}"\n', encoding="utf-8")
    chan_env = {
        "CH_EN": "true", "CAP_TEXT": "false", "CAP_IMG": "true",
        "CAP_STREAM": "false", "CAP_MODAL": "true", "CAP_EDIT": "false",
        "CAP_SELECT": "true", "CAP_SWITCH": "false",
    }
    chan_pack = load_manifest(chan_toml, env=chan_env)
    _assert_typed(chan_pack.data, [
        (("channel", "enabled"), True),
        (("channel", "capabilities", "text"), False),
        (("channel", "capabilities", "image"), True),
        (("channel", "capabilities", "stream"), False),
        (("channel", "capabilities", "approval_modal"), True),
        (("channel", "capabilities", "queue_edit"), False),
        (("channel", "capabilities", "tool_select"), True),
        (("channel", "capabilities", "session_switch"), False),
    ])
    assert chan_pack.data["channel"]["capabilities"]["tool_select"] is True
    chan_toml.write_text(
        '[channel]\nname = "demo"\ndescription = "d"\n'
        '[channel.capabilities]\ntext = "false"\n', encoding="utf-8")
    chan_lit = load_manifest(chan_toml, env={})
    assert chan_lit.data["channel"]["capabilities"]["text"] == "false"

    agent_pkg = _work("cfg_unify_manifest_agent_ext_")
    agent_pkg.mkdir(parents=True, exist_ok=True)
    agent_toml = agent_pkg / "agent.toml"
    agent_toml.write_text(r"""
[agent]
name = "demo"
description = "d"
persistent = "${AG_PERSIST}"
max_turns = "${AG_MAX}"
temperature = "${AG_TEMP}"
top_p = "${AG_TOP_P}"
frequency_penalty = "${AG_FP}"
presence_penalty = "${AG_PP}"

[model_calls.reviewer]
enabled = "${AMC_ENABLED}"
no_response_timeout_s = "${AMC_TIMEOUT}"
max_tokens = "${AMC_MAX}"
max_retries = "${AMC_RETRIES}"
thinking = "${AMC_THINK}"
uncertain_band = ["${AMC_LOW}", "${AMC_HIGH}"]

[[mcp.servers]]
name = "srv"
command = ["echo"]
timeout = "${SRV_T}"
tool_timeout = "${SRV_TT}"
""", encoding="utf-8")
    agent_env = {
        "AG_PERSIST": "false", "AG_MAX": "12", "AG_TEMP": "0.3",
        "AG_TOP_P": "0.9", "AG_FP": "0.1", "AG_PP": "0.2",
        "AMC_ENABLED": "true", "AMC_TIMEOUT": "20.5", "AMC_MAX": "2048",
        "AMC_RETRIES": "2", "AMC_THINK": "false",
        "AMC_LOW": "0.2", "AMC_HIGH": "0.8",
        "SRV_T": "45", "SRV_TT": "500",
    }
    agent_pack = load_manifest(agent_toml, env=agent_env)
    _assert_typed(agent_pack.data, [
        (("agent", "persistent"), False),
        (("agent", "max_turns"), 12),
        (("agent", "temperature"), 0.3),
        (("agent", "top_p"), 0.9),
        (("agent", "frequency_penalty"), 0.1),
        (("agent", "presence_penalty"), 0.2),
        (("model_calls", "reviewer", "enabled"), True),
        (("model_calls", "reviewer", "no_response_timeout_s"), 20.5),
        (("model_calls", "reviewer", "max_tokens"), 2048),
        (("model_calls", "reviewer", "max_retries"), 2),
        (("model_calls", "reviewer", "thinking"), False),
        (("mcp", "servers", 0, "timeout"), 45.0),
        (("mcp", "servers", 0, "tool_timeout"), 500.0),
    ])
    mc_band = agent_pack.data["model_calls"]["reviewer"]["uncertain_band"]
    assert mc_band == [0.2, 0.8] and all(
        type(x) is float for x in mc_band), mc_band
    validate_model_calls_table(agent_pack.data["model_calls"])
    srv = build_mcp_server_config(agent_pack.data["mcp"]["servers"][0])
    assert (srv.timeout, srv.tool_timeout) == (45.0, 500.0)

    agent_toml.write_text(r"""
[agent]
name = "demo"
description = "d"
persistent = "true"
max_turns = "12"
temperature = "0.3"
top_p = "0.9"
frequency_penalty = "0.1"
presence_penalty = "0.2"

[model_calls.reviewer]
enabled = "true"
no_response_timeout_s = "20.5"
max_tokens = "2048"
max_retries = "2"
thinking = "false"
uncertain_band = ["0.2", "0.8"]

[[mcp.servers]]
name = "srv"
command = ["echo"]
timeout = "45"
tool_timeout = "500"
""", encoding="utf-8")
    agent_lit = load_manifest(agent_toml, env={})
    for path in (
            ("agent", "persistent"), ("agent", "max_turns"),
            ("agent", "temperature"), ("model_calls", "reviewer", "enabled"),
            ("model_calls", "reviewer", "max_tokens"),
            ("mcp", "servers", 0, "timeout"),
            ("mcp", "servers", 0, "tool_timeout")):
        got = _at(agent_lit.data, path)
        assert isinstance(got, (str, list)), (path, got)
    with assert_raises(ValueError):
        validate_model_calls_table(agent_lit.data["model_calls"])
    print("✅ typed env 扩容：manifest tool.prefix/channel.capabilities/"
          "agent.model_calls/mcp.servers typed；字面错误可见")


def test_load_config_provenance_sidecar_and_defaults():
    from deeparche.orch.providers import ValueProvenance
    from deeparche.product.orch.config import ResolvedConfig, load_config
    from deeparche.product.orch import env as env_mod

    work = _work("cfg_unify_prov_")
    write_config(
        work, "deeparche.toml",
        '[display]\nverbose = "${V_BOOL}"\nhistory_max = 5\n'
        '[providers.p]\nbase_url = "https://x.invalid"\n'
        'api_key = "${V_KEY}"\n'
        '[providers.p.headers]\nAuthorization = "Bearer ${V_KEY}"\n'
        '[tools.feishu_notify]\nwebhook = "https://h/${V_MIX}"\n'
        'app_id = "${V_MISSING}"\n'
        '[prompts]\n')
    os.environ.pop("V_BOOL", None)
    os.environ.pop("V_KEY", None)
    os.environ.pop("V_MIX", None)
    os.environ.pop("V_MISSING", None)
    orig_load_env = env_mod.load_env

    def boom_load_env(*_a, **_k):
        raise AssertionError("load_config 不得调用 load_env")

    env_mod.load_env = boom_load_env
    try:
        with warnings.catch_warnings(record=True) as got:
            warnings.simplefilter("always")
            cfg = load_config(str(work),
                              env={"V_BOOL": "true", "V_KEY": "secret-value",
                                   "V_MIX": "mix"},
                              missing="warn")
    finally:
        env_mod.load_env = orig_load_env
    assert isinstance(cfg, ResolvedConfig) and isinstance(cfg, dict)
    assert cfg.source_layer == "local"
    assert cfg["display"]["verbose"] is True
    assert cfg["providers"]["p"]["api_key"] == "secret-value"
    assert cfg["providers"]["p"]["headers"]["Authorization"] == "Bearer ${V_KEY}"
    assert cfg["tools"]["feishu_notify"]["webhook"] == "https://h/mix"
    assert cfg["tools"]["feishu_notify"]["app_id"] == "${V_MISSING}"
    assert any("V_MISSING" in str(w.message) for w in got)
    assert "V_BOOL" not in os.environ and "V_KEY" not in os.environ

    prov = cfg.provenance
    assert prov["display.verbose"] == ValueProvenance("env", ("V_BOOL",), True)
    assert prov["display.history_max"] == ValueProvenance("literal", (), True)
    assert prov["providers.p.api_key"] == ValueProvenance("env", ("V_KEY",), True)
    assert prov["providers.p.headers"].kind == "template"
    assert prov["providers.p.headers.Authorization"].kind == "template"
    assert prov["tools.feishu_notify.webhook"] == ValueProvenance(
        "mixed", ("V_MIX",), True)
    assert prov["tools.feishu_notify.app_id"] == ValueProvenance(
        "missing", ("V_MISSING",), False)
    assert prov["prompts"] == ValueProvenance("literal", (), True)
    # 默认值来源（文件未提供）
    assert prov["goal.max_rounds"] == ValueProvenance("default", (), True)
    assert prov["mcp.servers"] == ValueProvenance("default", (), True)
    assert prov["cost.presets"] == ValueProvenance("default", (), True)
    # provenance 不进 data/序列化；不返回 secret 值
    assert "provenance" not in cfg
    assert all(not isinstance(v, ValueProvenance) for v in cfg.values())
    dumped = json.dumps(cfg, ensure_ascii=False)
    assert "provenance" not in dumped and "secret-value" not in repr(prov)
    assert not hasattr(dict(cfg), "provenance")
    assert not hasattr(cfg.copy(), "provenance")
    print("✅ load_config provenance sidecar：env/mixed/missing/template/literal/default；不进 data")


def test_load_config_missing_policies_and_no_env_mutation():
    from deeparche.product.orch.config import load_config

    work = _work("cfg_unify_policy_")
    write_config(work, "deeparche.toml",
                 '[providers.p]\nbase_url = "https://x.invalid"\n'
                 'api_key = "${POLICY_UNSET}"\n')
    os.environ.pop("POLICY_UNSET", None)
    with warnings.catch_warnings(record=True) as got:
        warnings.simplefilter("always")
        cfg = load_config(str(work), env={}, missing="warn")
    assert cfg["providers"]["p"]["api_key"] == "${POLICY_UNSET}"
    assert any("POLICY_UNSET" in str(w.message) for w in got)
    with assert_raises(ValueError):
        load_config(str(work), env={}, missing="error")
    with warnings.catch_warnings(record=True) as got2:
        warnings.simplefilter("always")
        cfg2 = load_config(str(work), env={}, missing="ignore")
    assert cfg2["providers"]["p"]["api_key"] == "${POLICY_UNSET}"
    assert not got2
    assert "POLICY_UNSET" not in os.environ
    print("✅ load_config 默认 warn；error/ignore 策略；不写 os.environ")


def test_permissions_env_resolution_and_effective_env():
    from deeparche.product.orch.approval import (
        build_rules,
        command_confirmation_enabled,
        tool_confirmation_enabled,
    )

    work = _work("cfg_unify_perm_")
    write_config(work, "permissions.toml",
                 '[approval]\ntool_confirmation = "${TOOL_CONFIRM}"\n'
                 'command_confirmation = "${CMD_CONFIRM}"\n')
    write_config(work, ".env",
                 "TOOL_CONFIRM=true\nCMD_CONFIRM=false\n")
    os.environ["TOOL_CONFIRM"] = "false"
    os.environ["CMD_CONFIRM"] = "true"
    try:
        assert tool_confirmation_enabled(work, include_user=False) is True
        assert command_confirmation_enabled(work, include_user=False) is False
        assert build_rules(str(work), include_user=False)["require_approval"] is True
        assert "TOOL_CONFIRM" in os.environ and os.environ["TOOL_CONFIRM"] == "false", (
            "有效 env 不得写 os.environ")
    finally:
        os.environ.pop("TOOL_CONFIRM", None)
        os.environ.pop("CMD_CONFIRM", None)

    # spy：permissions 面确实走 resolve_env_tree
    from deeparche.orch import providers as providers_mod
    orig = providers_mod.resolve_env_tree
    calls: list = []

    def spy(node, **kwargs):
        calls.append(kwargs)
        return orig(node, **kwargs)

    providers_mod.resolve_env_tree = spy
    try:
        assert tool_confirmation_enabled(work, include_user=False) is True
    finally:
        providers_mod.resolve_env_tree = orig
    assert calls and calls[0].get("env", {}).get("TOOL_CONFIRM") == "true", calls

    # 字面量类型错误仍 fail-visible
    work2 = _work("cfg_unify_perm_lit_")
    write_config(work2, "permissions.toml",
                 '[approval]\ntool_confirmation = "true"\n')
    with assert_raises(ValueError):
        tool_confirmation_enabled(work2, include_user=False)
    print("✅ permissions：effective env 解析 + typed bool + 字面类型错误 fail-visible")


def test_workspaces_env_resolution_path_keys_not_interpolated():
    from deeparche.product.orch.workspaces import entries_for

    with scoped_user_config(prefix="cfg_unify_ws_home_") as home:
        target = _work("cfg_unify_ws_target_")
        work = _work("cfg_unify_ws_work_")
        target.mkdir(parents=True, exist_ok=True)
        fwd = str(target).replace("\\", "/")
        user_toml = (
            f'[workspace]\ndefault = "{fwd}"\n'
            f'[workspace."{fwd}"]\nname = "${{WS_NAME}}"\n'
            'alias = "${WS_ALIAS}"\npinned = "${WS_PIN}"\n'
            '[workspace."${WS_PATH}"]\nname = "bad"\n'
        )
        (Path(home) / ".deeparche").mkdir(parents=True, exist_ok=True)
        (Path(home) / ".deeparche" / "deeparche.toml").write_text(
            user_toml, encoding="utf-8")
        (Path(home) / ".deeparche" / ".env").write_text(
            "WS_NAME=MySpace\nWS_ALIAS=ms\nWS_PIN=false\n"
            "WS_PATH=/should/not/interpolate\n", encoding="utf-8")
        os.environ["WS_NAME"] = "os-name"
        os.environ.pop("WS_ALIAS", None)
        os.environ.pop("WS_PIN", None)
        os.environ.pop("WS_PATH", None)
        from deeparche.orch import providers as providers_mod
        orig = providers_mod.resolve_env_tree
        calls: list = []

        def spy(node, **kwargs):
            calls.append(kwargs)
            return orig(node, **kwargs)

        providers_mod.resolve_env_tree = spy
        try:
            with warnings.catch_warnings(record=True) as got:
                warnings.simplefilter("always")
                entries = entries_for(str(work))
        finally:
            providers_mod.resolve_env_tree = orig
        assert calls, "workspaces 必须走 resolve_env_tree"
        try:
            assert len(entries) == 1, entries
            e = entries[0]
            assert e.name == "MySpace", "source .env 覆盖 os.environ"
            assert e.alias == "ms"
            assert e.pinned is False, "typed env bool 生效"
            assert e.source == "user"
            assert any("绝对路径" in str(w.message) for w in got), (
                "路径键不得插值（相对键告警跳过）")
            assert "WS_NAME" not in os.environ or os.environ["WS_NAME"] == "os-name"
        finally:
            for key in ("WS_NAME", "WS_ALIAS", "WS_PIN", "WS_PATH"):
                os.environ.pop(key, None)
    print("✅ workspaces：字段值走统一 resolver + typed pinned；路径键不插值；default 不入 entries")


def test_state_watch_user_only_env_resolution():
    from deeparche.product.harness.state_watch import StateWatchConfig
    from deeparche.product.orch.config import load_state_watch_config

    with scoped_user_config(prefix="cfg_unify_sw_home_") as home:
        work = _work("cfg_unify_sw_work_")
        write_config(work, "deeparche.toml",
                     "[state_watch]\nmax_subscriptions = 1\n")
        (Path(home) / ".deeparche").mkdir(parents=True, exist_ok=True)
        (Path(home) / ".deeparche" / "deeparche.toml").write_text(
            "[state_watch]\nmax_subscriptions = \"${SW_MAX}\"\n"
            "max_sessions = \"${SW_SESS}\"\npoll_interval_s = \"${SW_POLL}\"\n",
            encoding="utf-8")
        (Path(home) / ".deeparche" / ".env").write_text(
            "SW_MAX=17\nSW_SESS=9\nSW_POLL=0.125\n", encoding="utf-8")
        for key in ("SW_MAX", "SW_SESS", "SW_POLL"):
            os.environ.pop(key, None)
        from deeparche.orch import providers as providers_mod
        orig = providers_mod.resolve_env_tree
        calls: list = []

        def spy(node, **kwargs):
            calls.append(kwargs)
            return orig(node, **kwargs)

        providers_mod.resolve_env_tree = spy
        try:
            cfg = load_state_watch_config()
        finally:
            providers_mod.resolve_env_tree = orig
        assert calls, "state_watch 必须走 resolve_env_tree"
        try:
            assert cfg == StateWatchConfig(17, 9, 0.125), cfg
            assert "SW_MAX" not in os.environ
        finally:
            for key in ("SW_MAX", "SW_SESS", "SW_POLL"):
                os.environ.pop(key, None)

        # 字面量类型错误仍 fail-visible
        (Path(home) / ".deeparche" / "deeparche.toml").write_text(
            "[state_watch]\nmax_subscriptions = \"17\"\n", encoding="utf-8")
        with assert_raises(ValueError):
            load_state_watch_config()
    print("✅ state_watch：user-only source + effective env + typed int/float")


def test_manifest_env_resolution_headers_template_and_typed():
    from deeparche.orch import providers as providers_mod
    from deeparche.product.manifest.loader import ManifestError, load_manifest

    pkg = _work("cfg_unify_manifest_")
    pkg.mkdir(parents=True, exist_ok=True)
    manifest = pkg / "tool.toml"
    manifest.write_text(
        '[tool]\nname = "demo"\ndescription = "${MDESC}"\n'
        'entry = "entry.py:register"\nenabled = "${MENABLED}"\n'
        '[tool.headers]\nAuthorization = "Bearer ${MTOKEN}"\n',
        encoding="utf-8")
    os.environ["MDESC"] = "os-desc"
    os.environ["MTOKEN"] = "os-token"
    os.environ.pop("MENABLED", None)
    orig = providers_mod.resolve_env_tree
    calls: list = []

    def spy(node, **kwargs):
        calls.append(kwargs)
        return orig(node, **kwargs)

    providers_mod.resolve_env_tree = spy
    try:
        pack = load_manifest(manifest, env={"MDESC": "map-desc",
                                            "MENABLED": "false"})
    finally:
        providers_mod.resolve_env_tree = orig
        os.environ.pop("MDESC", None)
        os.environ.pop("MTOKEN", None)
    assert calls, "manifest loader 必须走 resolve_env_tree"
    assert pack.description == "map-desc", "env 映射单源（不读 os.environ）"
    assert pack.enabled is False, "typed env bool 生效"
    assert pack.section["headers"]["Authorization"] == "Bearer ${MTOKEN}", (
        "headers 保持延迟模板")
    assert pack.data["tool"]["description"] == "map-desc"

    # 缺失 env 默认 warn 保留原样；字面量类型错误 fail-visible
    with warnings.catch_warnings(record=True) as got:
        warnings.simplefilter("always")
        pack2 = load_manifest(manifest, env={"MENABLED": "true"})
    assert pack2.description == "${MDESC}"
    assert any("MDESC" in str(w.message) for w in got)
    manifest.write_text(
        '[tool]\nname = "demo"\ndescription = "d"\n'
        'entry = "entry.py:register"\nenabled = "false"\n',
        encoding="utf-8")
    with assert_raises(ManifestError):
        load_manifest(manifest, env={})
    print("✅ manifests：统一 env 解析 + headers 模板 + typed enabled + 字面类型错误 fail")


def test_config_manager_set_env_ref_protocol():
    from deeparche.product.orch.config_manager import ConfigManager

    root = _work("cfg_unify_setref_")
    toml = root / "deeparche.toml"
    env = root / ".env"
    toml.write_text(
        '[providers.demo]\napi_key = "${OLD_KEY}"\n'
        '[other]\nref = "${NEW_KEY}"\n', encoding="utf-8")
    env.write_text("OLD_KEY=old\nOTHER=1\n", encoding="utf-8")
    mgr = ConfigManager(toml, kind="deeparche", new_mode=0o600)

    res = mgr.set_env_ref("providers.demo.api_key", "NEW_KEY", "secret-new",
                          env_path=env)
    assert res.ok and res.changed and res.verified, res
    assert res.previous_ref == "OLD_KEY", res
    assert res.config_ref == "${NEW_KEY}"
    assert res.shared_refs == ("other.ref",), res
    assert res.process_env_present is False
    assert res.backup_env and res.backup_config, res
    assert "secret-new" not in repr(res), "结果不得含 secret 值"
    assert "secret-new" not in toml.read_text(encoding="utf-8"), (
        "TOML 只写 ${KEY}，不得写明文 secret")
    assert "NEW_KEY=secret-new" in env.read_text(encoding="utf-8")
    assert "OLD_KEY=old" in env.read_text(encoding="utf-8")
    assert mgr.get("providers.demo.api_key") == "${NEW_KEY}"
    assert mgr.get("other.ref") == "${NEW_KEY}"

    # 同 key 同值幂等（不产生新备份）
    backups_before = sorted((root / "config_backup").rglob("*.bak.*"))
    res2 = mgr.set_env_ref("providers.demo.api_key", "NEW_KEY", "secret-new",
                           env_path=env)
    assert res2.ok and not res2.changed and res2.verified, res2
    assert res2.shared_refs == ("other.ref",)
    assert sorted((root / "config_backup").rglob("*.bak.*")) == backups_before

    # 同 key 异值：conflict 零写入
    before_toml = toml.read_bytes()
    before_env = env.read_bytes()
    res3 = mgr.set_env_ref("providers.demo.api_key", "NEW_KEY", "other-value",
                           env_path=env)
    assert not res3.ok and res3.conflict is not None
    assert res3.conflict.code == "env_key_conflict"
    assert res3.conflict.existing_kind == "different_value"
    assert "choose_new_env_key" in res3.conflict.retry_hints
    assert "explicit_overwrite" in res3.conflict.retry_hints
    assert res3.conflict.shared_refs == ("other.ref",)
    assert toml.read_bytes() == before_toml and env.read_bytes() == before_env
    assert sorted((root / "config_backup").rglob("*.bak.*")) == backups_before

    # overwrite=True 才覆盖 .env
    res4 = mgr.set_env_ref("providers.demo.api_key", "NEW_KEY", "other-value",
                           env_path=env, overwrite=True)
    assert res4.ok and res4.changed and res4.verified, res4
    assert "NEW_KEY=other-value" in env.read_text(encoding="utf-8")
    assert mgr.get("providers.demo.api_key") == "${NEW_KEY}"

    # 目标字段为字面量：显式写入覆盖为 ${KEY}，previous_ref=None
    toml.write_text('[providers.demo]\napi_key = "plain"\n', encoding="utf-8")
    res5 = mgr.set_env_ref("providers.demo.api_key", "NEW_KEY", "other-value",
                           env_path=env)
    assert res5.ok and res5.changed and res5.previous_ref is None, res5
    assert mgr.get("providers.demo.api_key") == "${NEW_KEY}"

    # process_env_present
    os.environ["PROC_KEY"] = "x"
    try:
        res6 = mgr.set_env_ref("providers.demo.api_key", "PROC_KEY", "proc-val",
                               env_path=env)
        assert res6.ok and res6.process_env_present is True, res6
    finally:
        os.environ.pop("PROC_KEY", None)

    # 非法输入 / 重复行 / 非法 TOML：结构化 conflict 零写入
    bad_key = mgr.set_env_ref("providers.demo.api_key", "1BAD", "v",
                              env_path=env)
    assert not bad_key.ok and bad_key.conflict.code == "env_key_invalid"
    for bad_value in ("", "a\nb", "a\x00b", " spaced ", 123):
        bad = mgr.set_env_ref("providers.demo.api_key", "NEW_KEY", bad_value,
                              env_path=env)
        assert not bad.ok and bad.conflict.code == "env_value_invalid", bad
    no_path = mgr.set_env_ref("providers.demo.api_key", "NEW_KEY", "v",
                              env_path=None)
    assert not no_path.ok and no_path.conflict.code == "env_path_invalid"
    dup_env = root / "dup.env"
    dup_env.write_text("DUP=1\nDUP=2\n", encoding="utf-8")
    dup = mgr.set_env_ref("providers.demo.api_key", "DUP", "3",
                          env_path=dup_env)
    assert not dup.ok and dup.conflict.code == "env_duplicate"
    assert dup_env.read_text(encoding="utf-8") == "DUP=1\nDUP=2\n"
    bad_toml = root / "bad.toml"
    bad_toml.write_text("[broken\n", encoding="utf-8")
    bad_mgr = ConfigManager(bad_toml, kind="deeparche")
    bad = bad_mgr.set_env_ref("providers.demo.api_key", "NEW_KEY", "v",
                              env_path=env)
    assert not bad.ok and bad.conflict.code == "config_invalid"
    assert bad_toml.read_text(encoding="utf-8") == "[broken\n"

    # generic config_write raw 保留 ${VAR}，不自动路由到 .env
    toml.write_text('[providers.demo]\napi_key = "old"\n', encoding="utf-8")
    env.write_text("KEEP=1\n", encoding="utf-8")
    raw_res = mgr.set("providers.demo.api_key", "${RAW_REF}")
    assert raw_res["verified"] and mgr.get("providers.demo.api_key") == "${RAW_REF}"
    assert env.read_text(encoding="utf-8") == "KEEP=1\n", "generic set 不得改 .env"

    # 写入失败整体回滚（.env 恢复、TOML 不变、错误不含 secret）
    toml.write_text('[providers.demo]\napi_key = "${OLD_KEY}"\n',
                    encoding="utf-8")
    env.write_text("OLD_KEY=old\n", encoding="utf-8")
    before_toml = toml.read_bytes()
    before_env = env.read_bytes()
    with mock.patch(
            "deeparche.product.orch.config_manager.upsert_toml_keys",
            side_effect=RuntimeError("boom")):
        failed = mgr.set_env_ref("providers.demo.api_key", "NEW_KEY",
                                 "secret-fail", env_path=env)
    assert not failed.ok and failed.conflict.code == "write_failed"
    assert "secret-fail" not in repr(failed)
    assert toml.read_bytes() == before_toml
    assert env.read_bytes() == before_env, ".env 必须回滚"
    print("✅ set_env_ref：冲突结构化/零写入/overwrite/shared_refs/previous_ref/"
          "process_env_present/备份回读/整体回滚")


def test_config_manager_unset_cleanup_env():
    from deeparche.product.orch.config_manager import ConfigManager

    root = _work("cfg_unify_unset_")
    toml = root / "deeparche.toml"
    env = root / ".env"
    base = '[providers.demo]\napi_key = "${KEY}"\n'
    toml.write_text(base, encoding="utf-8")
    env.write_text("KEY=secret\nOTHER=1\n", encoding="utf-8")
    mgr = ConfigManager(toml, kind="deeparche", new_mode=0o600)

    # 默认只删 TOML，保留 .env
    res = mgr.unset("providers.demo.api_key")
    assert res["ok"] and res["removed"] and res["previous_ref"] == "KEY"
    assert res["env_remaining"] is None
    assert "KEY=secret" in env.read_text(encoding="utf-8")
    assert mgr.get("providers.demo.api_key") is None

    # cleanup_env=True 且无 shared refs：删除 .env 同名行
    toml.write_text(base, encoding="utf-8")
    res2 = mgr.unset("providers.demo.api_key", cleanup_env=True,
                     env_path=env)
    assert res2["ok"] and res2["removed"] and res2["env_remaining"] is False
    assert res2["backup_env"]
    assert "KEY=" not in env.read_text(encoding="utf-8")
    assert "OTHER=1" in env.read_text(encoding="utf-8")

    # 仍有 shared refs：conflict 零写入
    toml.write_text(base + '[other]\nref = "${KEY}"\n', encoding="utf-8")
    env.write_text("KEY=secret\nOTHER=1\n", encoding="utf-8")
    before_toml = toml.read_bytes()
    before_env = env.read_bytes()
    res3 = mgr.unset("providers.demo.api_key", cleanup_env=True,
                     env_path=env)
    assert not res3["ok"] and res3["conflict"]["code"] == "env_shared_refs"
    assert res3["shared_refs"] == ("other.ref",)
    assert toml.read_bytes() == before_toml and env.read_bytes() == before_env

    # cleanup_env 需要显式 env_path
    with assert_raises(ValueError):
        mgr.unset("providers.demo.api_key", cleanup_env=True)

    # 字面量目标：只删 TOML，不动 .env
    toml.write_text('[providers.demo]\napi_key = "plain"\n', encoding="utf-8")
    env.write_text("KEY=secret\n", encoding="utf-8")
    res4 = mgr.unset("providers.demo.api_key", cleanup_env=True,
                     env_path=env)
    assert res4["ok"] and res4["removed"] and res4["previous_ref"] is None
    assert env.read_text(encoding="utf-8") == "KEY=secret\n"
    print("✅ unset：默认保留 .env；cleanup_env 仅无 shared refs 时删除；冲突零写入")


def test_config_manager_raw_crud_and_toml_only_backup_restore():
    from deeparche.product.orch.config_manager import ConfigManager

    root = _work("cfg_unify_rawcrud_")
    toml = root / "deeparche.toml"
    env = root / ".env"
    toml.write_text('[providers.p]\napi_key = "${K}"\n', encoding="utf-8")
    env.write_text("K=secret\n", encoding="utf-8")
    os.environ["K"] = "os-secret"
    try:
        mgr = ConfigManager(toml, kind="deeparche", new_mode=0o600)
        # load/get/keys 保持 raw ${VAR}，不读 .env/os.environ
        assert mgr.get("providers.p.api_key") == "${K}"
        assert mgr.load()["providers"]["p"]["api_key"] == "${K}"
        assert mgr.keys("providers.p") == ["api_key"]
        assert os.environ["K"] == "os-secret"
        # set 普通值 raw，不自动路由 secret 到 .env
        before_env = env.read_bytes()
        mgr.set("providers.p.api_key", "plain-secret")
        assert mgr.get("providers.p.api_key") == "plain-secret"
        assert env.read_bytes() == before_env
        # backup/restore 明确 TOML-only，不触碰 .env
        mgr.set("providers.p.api_key", "${K}")
        bak = mgr.backup()
        assert bak is not None
        mgr.set("providers.p.api_key", "changed")
        res = mgr.restore(bak)
        assert res["verified"] and mgr.get("providers.p.api_key") == "${K}"
        assert env.read_bytes() == before_env
        env_backup_dir = root / "config_backup" / "env"
        assert not env_backup_dir.exists() or not list(env_backup_dir.iterdir())
    finally:
        os.environ.pop("K", None)
    print("✅ ConfigManager raw CRUD：get/load/keys 保留 ${VAR}；set 不路由；"
          "backup/restore TOML-only")


def test_downstream_env_single_source_and_headers_deferred():
    from deeparche.orch.providers import (
        load_providers,
        resolve_api_key,
        resolve_headers,
    )
    from deeparche.product.orch.config import load_config

    work = _work("cfg_unify_downstream_")
    write_config(work, "deeparche.toml",
                 '[providers.p]\nbase_url = "https://x.invalid"\n'
                 'api_key = "${K}"\n'
                 '[providers.p.headers]\nAuthorization = "Bearer ${H}"\n')
    os.environ["K"] = "os-k"
    os.environ["H"] = "os-h"
    try:
        cfg = load_config(str(work), env={"K": "map-k"}, missing="ignore")
        assert cfg["providers"]["p"]["api_key"] == "map-k"
        assert cfg["providers"]["p"]["headers"]["Authorization"] == "Bearer ${H}"
        assert cfg.provenance["providers.p.headers"].kind == "template"
        spec = load_providers(cfg)["p"]
        assert spec.api_key == "map-k"
        # 已解析值不再读第二套 os.environ
        assert resolve_api_key(spec) == "map-k"
        # headers 延迟到使用点；可传同一 effective env 或读进程环境
        assert resolve_headers(spec) == {"Authorization": "Bearer os-h"}
        assert resolve_headers(spec, env={"H": "map-h"}) == {
            "Authorization": "Bearer map-h"}
        assert resolve_headers(spec, render=lambda h: h) == {
            "Authorization": "Bearer ${H}"}
        os.environ.pop("H")
        with assert_raises(ValueError):
            resolve_headers(spec)
    finally:
        os.environ.pop("K", None)
        os.environ.pop("H", None)
    print("✅ downstream env 单源：已解析值不二次读 env；headers 延迟模板/使用点解析")


def test_auth_reuses_set_env_ref_and_rollback():
    from deeparche.product.orch.config_manager import ConfigManager
    from deeparche.product.process import auth as auth_api

    root = _work("cfg_unify_auth_")
    cfg = root / ".deeparche"
    cfg.mkdir(parents=True, exist_ok=True)
    env = cfg / ".env"
    toml = cfg / "deeparche.toml"
    fields = {
        "name": "Demo", "base_url": "https://example.invalid",
        "api_key": "${DEMO_API_KEY}", "models": ["m"], "default_model": "m",
        "_key": "sk-secret",
    }
    orig = ConfigManager.set_env_ref
    calls: list = []

    def spy(self, *args, **kwargs):
        calls.append((args, kwargs))
        return orig(self, *args, **kwargs)

    ConfigManager.set_env_ref = spy
    try:
        rc = auth_api.commit_new_provider(
            "demo", fields, target="local", env_path=env, toml_path=toml,
            cfg_dir=cfg, note="test", emit=lambda *a, **k: None)
    finally:
        ConfigManager.set_env_ref = orig
    assert rc == 0
    assert calls, "auth 必须复用 ConfigManager.set_env_ref"
    assert calls[0][1].get("env_path") == env
    assert calls[0][1].get("overwrite") is True
    assert "DEMO_API_KEY=sk-secret" in env.read_text(encoding="utf-8")
    assert auth_api.ConfigManager(toml).get("providers.demo.api_key") == "${DEMO_API_KEY}"

    # reauth 复用 set_env_ref 且 TOML 逐字不变
    status = auth_api.provider_status(toml, "demo", env)
    before_toml = toml.read_bytes()
    calls.clear()
    ConfigManager.set_env_ref = spy
    try:
        rc2 = auth_api.commit_reauth(
            "demo", status, "sk-new", target="local", env_path=env,
            toml_path=toml, cfg_dir=cfg, note="test",
            emit=lambda *a, **k: None)
    finally:
        ConfigManager.set_env_ref = orig
    assert rc2 == 0 and calls
    assert toml.read_bytes() == before_toml
    assert "DEMO_API_KEY=sk-new" in env.read_text(encoding="utf-8")

    # auth.write_env 是薄包装（唯一实现在 env.write_env_value）
    from deeparche.product.orch import env as env_mod
    orig_write = env_mod.write_env_value
    seen: list = []

    def spy_write(path, key, value):
        seen.append((Path(path), key, value))
        return orig_write(path, key, value)

    env_mod.write_env_value = spy_write
    try:
        auth_api.write_env(env, "THIN_KEY", "thin-value")
    finally:
        env_mod.write_env_value = orig_write
    assert seen == [(env, "THIN_KEY", "thin-value")]
    assert "THIN_KEY=thin-value" in env.read_text(encoding="utf-8")
    print("✅ auth 复用 set_env_ref（new/reauth）；write_env 仅薄包装")


def test_raw_toml_allowlist_guard():
    from deeparche.product.orch import config as cfg_mod
    from deeparche.product.orch.config import load_config
    from deeparche.product.orch.config_manager import ConfigManager
    from deeparche.product.orch import env as env_mod

    pkg = Path(code_dir) / "deeparche"
    allow = {
        "orch/model_config.py::load_toml",
        "orch/approval.py::load_permission_config",
        "product/manifest/loader.py::load_manifest",
        "product/orch/config.py::load_config",
        "product/orch/config.py::load_state_watch_config",
        "product/orch/config_manager.py::ConfigManager.load",
        "product/orch/config_manager.py::ConfigManager.restore",
        "product/orch/config_write.py::parse_toml_literal",
        "product/orch/config_write.py::upsert_toml_keys",
        "product/orch/config_write.py::remove_toml_section",
        "product/process/auth.py::write_toml",
        "product/cli/repl.py::_FeishuTargetNameProjection.__call__",
        "product/assets/example_assets.py::_parse_value",
        "product/tools/packs/code_index/entry.py::_load_defaults",
        "product/tools/packs/code_index/entry.py::register",
        "product/tools/packs/workspace_scaffold/entry.py::_load_defaults",
        "product/tools/packs/workspace_scaffold/entry.py::_manifest_description",
        "product/tools/packs/feishu_notify/entry.py::_manifest_description",
        "product/tools/packs/feishu_notify/feishu_config.py::load_defaults",
        "product/orch/workspaces.py::_entries_from_toml",
    }

    def _is_toml_call(func: ast.AST) -> bool:
        if isinstance(func, ast.Name):
            return func.id == "load_toml"
        if isinstance(func, ast.Attribute):
            if func.attr == "load_toml":
                return True
            if func.attr in ("load", "loads"):
                base = func.value
                if isinstance(base, ast.Name) and base.id == "tomllib":
                    return True
        return False

    found: set[str] = set()
    for sub in ("orch", "product"):
        for path in sorted((pkg / sub).rglob("*.py")):
            rel = path.relative_to(pkg).as_posix()
            tree = ast.parse(path.read_text(encoding="utf-8"))
            stack: list[str] = []

            class Visitor(ast.NodeVisitor):
                def visit_FunctionDef(self, node):  # noqa: N802
                    stack.append(node.name)
                    self.generic_visit(node)
                    stack.pop()

                visit_AsyncFunctionDef = visit_FunctionDef

                def visit_ClassDef(self, node):  # noqa: N802
                    stack.append(node.name)
                    self.generic_visit(node)
                    stack.pop()

                def visit_Call(self, node):  # noqa: N802
                    if _is_toml_call(node.func):
                        found.add(f"{rel}::" + ".".join(stack))
                    self.generic_visit(node)

            Visitor().visit(tree)
    unexpected = sorted(found - allow)
    stale = sorted(allow - found)
    assert not unexpected, f"未登记的 raw TOML 读取：{unexpected}"
    assert not stale, f"allowlist 过期（已无调用）：{stale}"

    # default 探测：调用 load_config，不 raw load_toml / find_user_config / load_env
    def _calls(node) -> set[str]:
        if not isinstance(node, ast.AST):
            node = ast.parse(inspect.getsource(node))
        names: set[str] = set()
        for sub in ast.walk(node):
            if isinstance(sub, ast.Call):
                func = sub.func
                if isinstance(func, ast.Name):
                    names.add(func.id)
                elif isinstance(func, ast.Attribute):
                    names.add(func.attr)
        return names

    cfg_tree = ast.parse(inspect.getsource(cfg_mod))
    default_node = next(
        n for n in ast.walk(cfg_tree)
        if isinstance(n, ast.FunctionDef)
        and n.name == "_resolve_configured_default")
    default_calls = _calls(default_node)
    assert "load_config" in default_calls
    assert "load_toml" not in default_calls
    assert "find_user_config" not in default_calls
    assert "load_env" not in default_calls
    # load_config 不调用 load_env
    assert "load_env" not in _calls(load_config)
    # env 读取不向上扫描 / 不直接 find_user_config
    env_tree = ast.parse(inspect.getsource(env_mod))
    env_calls = {n.func.id for n in ast.walk(env_tree)
                 if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)}
    env_attrs = {n.attr for n in ast.walk(env_tree)
                 if isinstance(n, ast.Attribute)}
    assert "find_user_config" not in env_calls
    assert "parents" not in env_attrs
    # set_env_ref 必须显式 env_path（keyword-only 无默认）
    sig = inspect.signature(ConfigManager.set_env_ref)
    param = sig.parameters["env_path"]
    assert param.kind is inspect.Parameter.KEYWORD_ONLY
    assert param.default is inspect.Parameter.empty
    # load_config 签名
    sig2 = inspect.signature(load_config)
    assert sig2.parameters["env"].kind is inspect.Parameter.KEYWORD_ONLY
    assert sig2.parameters["missing"].default == "warn"
    print("✅ raw TOML allowlist 守卫：仅登记面读取；default 探测走统一 load_config")


def test_retired_recall_config_keys_ignored():
    """旧 `[tools.recall]` 配置键按未知键忽略：不告警/不映射/不解释。"""
    from deeparche.builtin.limits import ToolLimits
    from deeparche.product.orch.config import load_config
    from deeparche.product.tools.registry import build_tool_limits

    work = _work("cfg_unify_retired_recall_")
    write_config(work, "deeparche.toml", r"""
[tools.recall]
max_hits = 7
snippet_chars = 123
file_max_bytes = 999
footer_reserve = 11
""")
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        cfg = load_config(str(work), env={}, missing="ignore")
        lim = build_tool_limits(cfg.get("tools") or {})
    assert not caught, [str(w.message) for w in caught]
    assert not [name for name in dir(lim) if name.startswith("recall")]
    defaults = ToolLimits()
    assert (lim.memory_search_limit, lim.memory_snippet_chars,
            lim.memory_docs_file_max_bytes,
            lim.memory_footer_reserve) == (
        defaults.memory_search_limit, defaults.memory_snippet_chars,
        defaults.memory_docs_file_max_bytes, defaults.memory_footer_reserve)
    assert (defaults.memory_search_limit, defaults.memory_snippet_chars,
            defaults.memory_docs_file_max_bytes,
            defaults.memory_footer_reserve) == (10, 400, 2 * 1024 * 1024, 512)
    print("✅ 旧 [tools.recall] 键按未知键忽略（无告警/无映射）")


def test_memory_four_keys_literal_load_defaults_and_negative_clamp():
    """[tools.memory] 四键字面加载/默认单源/负值归一/0 语义。"""
    from deeparche.builtin.limits import ToolLimits
    from deeparche.product.orch.config import load_config
    from deeparche.product.tools.registry import build_tool_limits

    defaults = ToolLimits()
    assert (defaults.memory_search_limit, defaults.memory_snippet_chars,
            defaults.memory_docs_file_max_bytes,
            defaults.memory_footer_reserve) == (10, 400, 2 * 1024 * 1024, 512)
    assert build_tool_limits(None) == defaults
    work = _work("cfg_unify_memory_literal_")
    write_config(work, "deeparche.toml", r"""
[tools.memory]
search_limit = 12
snippet_chars = 345
file_max_bytes = 4096
footer_reserve = 66
""")
    cfg = load_config(str(work), env={}, missing="ignore")
    lim = build_tool_limits(cfg.get("tools") or {})
    assert (lim.memory_search_limit, lim.memory_snippet_chars,
            lim.memory_docs_file_max_bytes,
            lim.memory_footer_reserve) == (12, 345, 4096, 66)
    assert build_tool_limits(
        {"memory": {"footer_reserve": -7}}).memory_footer_reserve == 0
    assert ToolLimits(
        memory_footer_reserve=-7).memory_footer_reserve == 0
    assert build_tool_limits(
        {"memory": {"file_max_bytes": 0}}).memory_docs_file_max_bytes == 0
    print("✅ [tools.memory] 四键字面加载/默认单源/负值归一/0 语义")


TESTS = [
    test_env_core_read_and_load_share_parser_no_mutation,
    test_resolve_env_tree_policies_provenance_and_headers,
    test_typed_env_only_env_origin_and_literal_errors_fail,
    test_typed_env_extended_runtime_sections_env_origin,
    test_typed_env_extended_runtime_sections_literal_errors,
    test_typed_env_models_and_model_calls_env_origin,
    test_typed_env_models_and_model_calls_literal_errors,
    test_typed_env_tools_fields_and_limits,
    test_typed_env_webfetch_ssrf_config,
    test_typed_env_manifest_extended_fields,
    test_load_config_provenance_sidecar_and_defaults,
    test_load_config_missing_policies_and_no_env_mutation,
    test_permissions_env_resolution_and_effective_env,
    test_workspaces_env_resolution_path_keys_not_interpolated,
    test_state_watch_user_only_env_resolution,
    test_manifest_env_resolution_headers_template_and_typed,
    test_config_manager_set_env_ref_protocol,
    test_config_manager_unset_cleanup_env,
    test_config_manager_raw_crud_and_toml_only_backup_restore,
    test_downstream_env_single_source_and_headers_deferred,
    test_auth_reuses_set_env_ref_and_rollback,
    test_raw_toml_allowlist_guard,
    test_retired_recall_config_keys_ignored,
    test_memory_four_keys_literal_load_defaults_and_negative_clamp,
]


def main() -> int:
    setup_stdout()
    failed = 0
    for fn in TESTS:
        try:
            fn()
        except Exception as exc:  # noqa: BLE001
            failed += 1
            import traceback
            print(f"❌ {fn.__name__} 失败: {exc}")
            traceback.print_exc()
    if failed:
        print(f"\n配置加载统一测试: {len(TESTS) - failed}/{len(TESTS)} 通过，"
              f"{failed} 失败")
        return 1
    print(f"\n配置加载统一测试全部通过 ✅（{len(TESTS)} 项）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
