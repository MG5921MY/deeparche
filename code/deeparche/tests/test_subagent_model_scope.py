#!/usr/bin/env python3
"""T3 provider/model 白黑名单测试（2026-10-05）。

覆盖：
- `parse_subagent_policy` 二选一（同时给 ⇒ ValueError，装配期 fail-visible）
- `_check_model_allowed`：白名单内放行 / 外拒绝（含**可 tomllib.loads 解析**的
  toml 片段）/ 黑名单反向 / 通配符 `provider/*` `*/model` / **继承父免检**
- 未配名单 ⇒ 全开放（缺省行为逐字节不变）
"""

import sys
import tomllib
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._test_bootstrap import setup_stdout  # 导入即钉扎临时根（.tmp/scratch/）
from deeparche.tests.support.subagent_fixture import with_assembler

from deeparche.core.background import BackgroundRunner  # noqa: E402
from deeparche.core.context import ContextManager  # noqa: E402
from deeparche.core.loop import AgentLoop  # noqa: E402
from deeparche.core.tools import ToolRegistry  # noqa: E402
from deeparche.orch.subagent import (  # noqa: E402
    SubAgentConfig, SubAgentDeps, SubAgentManager, SubAgentPolicy,
)
from deeparche.orch.subagent_config import parse_subagent_policy  # noqa: E402


class _Adapter:
    model = "mimo-v2.5"


class _LLM:
    adapter = _Adapter()


class _ParentLoop:
    llm = _LLM()
    compaction = None


class _Spec:
    """最小 ProviderSpec 桩（id/models 为名单匹配所需）。"""

    def __init__(self, pid="mimo", models=("mimo-v2.5",)):
        self.id = pid
        self.models = tuple(models)
        self.api_key = "${K}"
        self.default_model = self.models[0] if self.models else ""
        self.protocol = "compatible"
        self.base_url = "https://x"
        self.append_suffix = True


def _mgr(subagent_cfg=None, active_spec=None, **policy_kw):
    """测试用管理器。`policy_kw` 覆盖 `SubAgentPolicy` 字段（S2：
    enabled/max_depth/depth 等创建闸字段同样可覆盖）。"""
    reg = ToolRegistry()
    reg.add(name="file_read", description="读",
            parameters={"type": "object", "properties": {},
                        "required": []},
            fn=lambda: "x", read_only=True, risk_level="low")
    loop = AgentLoop(llm=_LLM(), context=ContextManager("父"), tools=reg)
    mgr = SubAgentManager(
        with_assembler(parent_loop=loop, parent_registry=reg,
                     background_runner=BackgroundRunner(),
                     toml_config={"subagent": subagent_cfg or {}},
                     active_spec=active_spec or _Spec()),
        SubAgentPolicy(configs={"all": SubAgentConfig(name="all", description="全")},
                       max_concurrent=2, max_total=10, max_turns_max=0,
                       **policy_kw))
    return mgr


# ---------------------------------------------------------------- 装配期互斥

def test_parse_mutual_exclusion():
    """model_allowlist 与 model_denylist 同时给 ⇒ ValueError（fail-visible）。"""
    try:
        parse_subagent_policy({"model_allowlist": ["mimo/*"],
                               "model_denylist": ["x/*"]})
    except ValueError as exc:
        assert "只能二选一" in str(exc), exc
        print(f"✅ 装配期互斥：ValueError —— {str(exc)[:48]}…")
        return
    raise AssertionError("同时配置应 fail-visible（ValueError）")


def test_parse_list_shape_fail_visible():
    """非字符串列表 ⇒ ValueError（不静默）。"""
    try:
        parse_subagent_policy({"model_allowlist": "mimo/*"})
    except ValueError as exc:
        assert "必须是字符串列表" in str(exc), exc
        print("✅ 名单形状非法 ⇒ ValueError（不静默）")
        return
    raise AssertionError("非法形状应 fail-visible")


def test_parse_default_empty():
    """未配名单 ⇒ **返回 dict 键集不变**（既有契约不破——名单消费走配置读取）。"""
    p = parse_subagent_policy({})
    assert "model_allowlist" not in p and "model_denylist" not in p, p
    assert p["max_turns_max"] == 0 and p["allow_model_change"] is True, p
    print("✅ 未配名单 ⇒ 返回 dict 键集不变（既有契约不破）")


# ---------------------------------------------------------------- 名单语义

def test_allowlist_and_toml_snippet():
    """白名单内放行 / 外拒绝；拒绝提示含可 tomllib.loads 的片段。"""
    mgr = _mgr({"model_allowlist": ["mimo/mimo-v2.5", "deepseek/*"]})
    assert mgr._check_model_allowed("mimo", "mimo-v2.5") is None, "精确命中应放行"
    assert mgr._check_model_allowed("deepseek", "deepseek-v3") is None, "provider/* 应放行"
    r = mgr._check_model_allowed("mimo", "mimo-v9")
    assert r and "不在允许范围" in r, r
    snippet = r.split("可粘贴配置：\n", 1)[1]
    parsed = tomllib.loads(snippet)                     # **机械可验**
    assert "model_allowlist" in parsed["subagent"], parsed
    print("✅ 白名单：内放行 / 外拒绝（片段可 tomllib.loads 解析）")


def test_denylist_reverse():
    """黑名单：列表外全放行；命中拒绝（片段可解析）。"""
    mgr = _mgr({"model_denylist": ["expensive/*"]})
    assert mgr._check_model_allowed("mimo", "mimo-v2.5") is None, "列表外应放行"
    r = mgr._check_model_allowed("expensive", "big-model")
    assert r and "在禁止范围" in r, r
    assert "model_denylist" in tomllib.loads(
        r.split("可粘贴配置：\n", 1)[1])["subagent"]
    print("✅ 黑名单：列表外放行 / 命中拒绝")


def test_wildcard_star_model():
    """通配符 `*/model`（任意供应商该模型）。"""
    mgr = _mgr({"model_allowlist": ["*/mimo-v2.5"]})
    assert mgr._check_model_allowed("any-prov", "mimo-v2.5") is None, "*/model 应放行"
    assert mgr._check_model_allowed("any-prov", "other") is not None, "其他应拒绝"
    print("✅ 通配符 `*/model`")


def test_inherit_parent_exempt():
    """**继承父免检**：与父当前模型同名 ⇒ 放行（即使不在白名单）。"""
    mgr = _mgr({"model_allowlist": ["deepseek/*"]})   # 父模型 mimo-v2.5 不在名单
    assert mgr._check_model_allowed("mimo", "mimo-v2.5") is None, \
        "父自身用着的模型不得被误拒"
    print("✅ 继承父免检（父模型 mimo-v2.5 不在名单仍放行）")


def test_no_lists_means_open():
    """未配名单 ⇒ 全开放（缺省行为逐字节不变）。"""
    mgr = _mgr(None)
    assert mgr._check_model_allowed("any", "any-model") is None
    assert mgr._check_model_allowed_for(None, None, None, None, None) is None
    print("✅ 未配名单 ⇒ 全开放（缺省路径不变）")


def test_chain_end_insertion():
    """优先级链末尾：运行期显式模型过名单；**纯继承（全 None）免检**。

    0.50.0 D24：类型配置不再指定模型——这里是 subagent 调用参数 model
    （运行期显式选择）过名单。
    """
    mgr = _mgr({"model_allowlist": ["deepseek/*"]})
    cfg = SubAgentConfig(name="all", description="全")
    # 运行期 model 显式且非父模型 ⇒ 过名单（mimo 不在 deepseek/*）⇒ 拒绝
    assert mgr._check_model_allowed_for(
        None, "mimo-v9", cfg, None, None) is not None
    # 全 None（继承父）⇒ 免检
    assert mgr._check_model_allowed_for(None, None, None, None, None) is None
    print("✅ 链末尾插入：运行期模型过名单（非父模型）；纯继承免检")


if __name__ == "__main__":
    for fn in (test_parse_mutual_exclusion, test_parse_list_shape_fail_visible,
               test_parse_default_empty, test_allowlist_and_toml_snippet,
               test_denylist_reverse, test_wildcard_star_model,
               test_inherit_parent_exempt, test_no_lists_means_open,
               test_chain_end_insertion):
        fn()
    print("T3 provider/model 白黑名单测试全部通过 ✅")
