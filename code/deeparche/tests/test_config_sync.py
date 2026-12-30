"""配置同步测试——用户可覆盖参数（thinking_efforts 等）在各使用点的一致性。

核心原则：同一 toml 键的所有读取点必须同源（统一解析入口 or 内置默认），
避免"配置了 A 处不认 B 处"的不同步问题。
（2026-09-13 配置加载语义重设计：参数默认值不再经 flatten_config 拍平
注入 argparse——会话级参数为显式覆盖层，有效值由装配层单点合并。）
"""

import io
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.core.environment import NO_WINDOW_FLAGS
from deeparche.tests._test_bootstrap import (  # 任务E单源
    install_completer_test_registry, scoped_user_config, scratch_path,
    setup_stdout)

install_completer_test_registry()


def _read_api_src() -> str:
    """读取 actions 包全部源码 + restore 单源（源码断言口径不变）。

    2026-09-14（"产品级单入口"）：恢复计划与 LLM 设置恢复迁至
    product/orch/restore.py——断言集合随之纳入（实现单源位置）。
    """
    files = sorted(API.glob("*.py")) + [RESTORE]
    return "\n".join(io.open(p, encoding="utf-8").read() for p in files)

MAIN = Path(code_dir) / "deeparche" / "product" / "cli" / "main.py"
# B3 2026-09-12：应用装配层（供应商/工具/预设等编排读取点已下沉）
APP = Path(code_dir) / "deeparche" / "product" / "orch" / "app.py"
# B3 2026-09-12：输入栈（补全器候选等——展示侧）
INPUT_STACK = Path(code_dir) / "deeparche" / "product" / "cli" / "input_stack.py"
# B3 2026-09-12：REPL 循环（/display 处理等）与显示模式状态单源
REPL = Path(code_dir) / "deeparche" / "product" / "cli" / "repl.py"
DISPLAY_STATE = Path(code_dir) / "deeparche" / "product" / "cli" / "display_state.py"
# 2026-08-05（api 层迁移）：业务命令动作集中到 api/commands.py——
# 配置读取点的源码断言随迁（同源原则不变：main 装配 + api 命令 + orch 解析）
# 2026-08-26（编排能力回归编排）：业务命令实现下沉 orch/actions——
# 源码断言随迁（api/commands.py 只剩 re-export 壳——断言实现单源位置）
# 2026-09-12（S3 按域拆分）：actions.py → actions/ 包（base/helpers/
# session/agent/revert）——源码断言读整个包（实现单源位置不变）
API = Path(code_dir) / "deeparche" / "product" / "orch" / "actions"
# 2026-09-14：恢复单源（build_restore_plan/restore_llm_settings）
RESTORE = Path(code_dir) / "deeparche" / "product" / "orch" / "restore.py"


def _read(*paths) -> str:
    return "\n".join(io.open(p, encoding="utf-8").read() for p in paths)


def test_thinking_efforts_readpoints_same_source():
    """thinking_efforts 的所有读取点经统一入口（resolve_model_config）解析。

    设计演进：/thinking 命令、补全器、/config、resume 恢复全部经
    _current_model_efforts()（内部 resolve_model_config）——模型级档位单一入口；
    argparse choices 保留 flat 直读（启动参数校验用全局列表）。
    """
    src = io.open(MAIN, encoding="utf-8").read()
    api_src = _read_api_src()
    # F25B：CLI 不再注册 --thinking-effort；档位事实来自配置/运行期命令。
    assert 'add_argument("--thinking-effort"' not in src
    # 统一入口使用点（repl/completer + api 命令 + resume + /config）
    assert (src + api_src).count("_current_model_efforts") >= 4, \
        "统一入口使用点应 >= 4 处"
    assert "_current_model_efforts" in api_src


def test_thinking_effort_readpoints():
    """thinking_effort 读取点（方案 A：CLI 显式 None 语义 + 模型配置权威）。"""
    src = io.open(MAIN, encoding="utf-8").read()
    app_src = io.open(APP, encoding="utf-8").read()
    repl_src = io.open(REPL, encoding="utf-8").read()
    api_src = _read_api_src()
    helpers_src = io.open(
        REPL.parent.parent / "orch" / "actions" / "helpers.py",
        encoding="utf-8").read()
    # F25B：--thinking-effort 已删除（不读 flat——[agent] 遗留键不再读取）
    assert 'add_argument("--thinking-effort"' not in src
    # 2026-10-20（装配链审计 F7）：档位读取点**收敛到单源** `actions/helpers`；
    # repl 只做委派（此前两处各自解析，且 repl 把回写后的 args 当显式覆盖——语义漂移）。
    assert '"thinking_effort"' in helpers_src or "thinking_effort" in helpers_src, \
        "思考档位读取点应在 actions/helpers（单源）"
    # E4（2026-12-09）：repl 不再直连 orch 档位解析——改由 harness caps
    # (`model_efforts`)；helpers 仍是命令面/运行时的档位单源。
    assert "_current_model_efforts" not in repl_src, \
        "repl 不得再直连 orch 档位解析（应读 harness caps.model_efforts）"
    assert "model_efforts" in repl_src, \
        "repl 档位读取点应迁到 harness caps.model_efforts"
    assert '/thinking 应更新 args' in src or 'ctx.thinking_effort = current' in api_src
    # 2026-09-14（恢复单源）：/sessions resume 与 --task 共用 restore_llm_settings——
    # 思考档位读取点在单源原语内（此前两处各自实现，多份 get 断言）
    assert 'checkpoint.get("thinking_effort")' in api_src, \
        "resume 应恢复会话级思考档位（单源原语）"
    assert "restore_llm_settings(" in api_src, "resume 恢复应走单源原语"
    # F20：旧 [agent]/[model]/[safety] 迁移提示已删除（零兼容）
    assert "_warn_legacy_config_keys" not in app_src


def test_efforts_override_flows_through():
    """toml 覆盖 thinking_efforts 后：补全器/校验/装配全部使用覆盖列表。"""
    from unittest.mock import patch
    from deeparche.llm.adapter import THINKING_EFFORTS

    # 1. completer：覆盖列表传给弹窗
    from prompt_toolkit.document import Document
    from deeparche.product.cli.main import DeepArcheCompleter

    c = DeepArcheCompleter(None, {}, lambda: "mimo", efforts=("low", "high"))
    items = list(c.get_completions(Document("/thinking "), None))
    assert [it.text for it in items] == ["low", "high"], "弹窗应显示覆盖列表"

    # 2. bootstrap 校验：覆盖列表外的档位拒绝（与 /thinking 命令同一列表语义）
    import tempfile
    from deeparche.orch.bootstrap import build_agent

    work = tempfile.mkdtemp(prefix="sync_")
    c2 = build_agent(api_key="sk-test", base_url="https://x/v1", model="m",
                     work_dir=work, thinking_effort="low", thinking_efforts=("low", "high"))
    assert c2.adapter.thinking.effort == "low"
    try:
        build_agent(api_key="sk-test", base_url="https://x/v1", model="m",
                    work_dir=work, thinking_effort="max", thinking_efforts=("low", "high"))
        assert False, "覆盖列表外的档位应拒绝"
    except ValueError:
        pass

    # 3. 内置默认仍完整（未覆盖时五档）
    assert THINKING_EFFORTS == ("low", "medium", "high", "xhigh", "max")


def test_provider_config_readpoints():
    """供应商配置键（provider/model）与会话配置入口同步（2026-09-13 重设计）。"""
    src = io.open(MAIN, encoding="utf-8").read()
    app_src = io.open(APP, encoding="utf-8").read()
    api_src = _read_api_src()
    runtime_src = io.open(
        Path(code_dir) / "deeparche" / "product" / "api" / "runtime.py",
        encoding="utf-8").read()
    # 展示层不再拍平配置（C4b 2026-09-24 命令面收束）：provider/model **平行 flag
    # 已删除**——运行期 /provider /model（同一 registry）；装配经配置链解析。
    for _flag in ("--provider", "--model", "--session-id", "--agent",
                  "--thinking", "--max-turns", "--auto-title"):
        assert f'add_argument("{_flag}"' not in src, \
            f"{_flag} 平行 flag 应已删除（改 /xxx 命令——C4b 命令面收束）"
    assert '"--exec", action=_AppendInvocationStep' in src, \
        "--exec 应接入 InvocationPlan（与 /xxx 同源）"
    assert '"--task", action=_AppendInvocationStep' in src, \
        "--task 应接入 InvocationPlan（可重复/保序）"
    # H1 修正（2026-09-25）：provider 曾硬置 None——[agent] provider 配置链
    # 被跳过（CLI 落到注册表第一个供应商）；恢复 argparse 时代 default 语义
    # （main.py 同源；服务面 default_provider 同一链）。
    assert "args.provider = session_defaults.agent_provider or None" in src, \
        "CLI 缺省供应商必须走 [agent] provider 配置链（C4b 回归守卫）"
    assert "args.model = None" in src, \
        "内部属性契约保留（None = 未显式——配置链解析）"
    assert "flatten" not in src and "flatten" not in runtime_src, \
        "展示层/服务面不应再使用 flatten_config"
    # 会话配置统一入口（CLI 与服务面同源）
    assert "resolve_session_config(toml_config)" in src, "CLI 应经统一解析入口"
    # T5：CLI 不再自建装配/覆盖对象——配置链由 Harness 会话生命周期解析。
    assert "assemble_session(" not in src, \
        "CLI 不得再直接装配（Harness session.create 单源）"
    assert "CliControl(" in src, "CLI 应经 Harness 控制面"
    assert "session_overrides" in runtime_src, "服务面应提供显式覆盖通道"
    # /provider 切换后 provider 同步（completer current_id 依赖——
    # 2026-08-05 显式契约：ctx.provider 字段——不再直接操作 args）
    assert "ctx.provider = spec.id" in api_src, "切换后应同步 ctx.provider（api）"
    # F20：旧 [model] 迁移提示已删除（零兼容）
    assert 'toml_config.get("model")' not in app_src


def test_tools_config_readpoints():
    """[tools] 配置读取点同步（main 装配 → register_file_tools）。"""
    src = io.open(MAIN, encoding="utf-8").read()
    app_src = io.open(APP, encoding="utf-8").read()  # B3：注册工厂下沉 app 层
    combined = src + app_src
    assert 'toml_config.get("tools", {})' in combined, "tools 配置应传入 register_file_tools"
    assert "tools_config=tools_cfg" in combined, "装配应传 tools_config"


def test_display_modes_sync():
    """/display 校验列表与补全候选**同一常量**（单源）。"""
    repl_src = io.open(REPL, encoding="utf-8").read()
    stack = io.open(INPUT_STACK, encoding="utf-8").read()
    state = io.open(DISPLAY_STATE, encoding="utf-8").read()
    # 词表单源（2026-10-03）：/display 的**校验**与**补全候选**都取
    # cli/display_state.DISPLAY_MODES——此前词表在补全器里另写一份
    assert "DISPLAY_MODES: tuple[str, ...] = (\"compact\", \"normal\", \"verbose\")" in state
    assert "display_state.apply_command" in repl_src, \
        "/display 判定/文案应走 display_state 单源"
    assert "DISPLAY_MODES" in stack, "补全候选应走常量（不再另写词表）"
    assert "set_display_mode" in state
    # C7（2026-10-16）：改**行为断言**——映射已收敛为单源函数
    # `display_state.preview_lines_for`。此前断言源码字面量
    # `mode == "compact"`（实现换成字典即红）——测的是**实现形态**而非行为，
    # 且约束了合法重构。
    from deeparche.product.cli.display_state import preview_lines_for
    assert preview_lines_for("compact") == 1
    assert preview_lines_for("normal") == 3
    assert preview_lines_for("verbose") == 999
    assert preview_lines_for("unknown") == 3      # 未知档位回 normal


def test_command_visibility_config_surface():
    """`[display.commands]` default/overrides 单源解析、校验与示例可发现。"""
    import tomllib

    from deeparche.product.orch.command_visibility import (
        CommandVisibilityPolicy)
    from deeparche.product.orch.config import resolve_session_config

    assert CommandVisibilityPolicy().default == "both"
    base = resolve_session_config(None)
    assert base.command_visibility.default == "both"
    assert dict(base.command_visibility.overrides) == {}

    cfg = resolve_session_config({"display": {"commands": {
        "default": "output",
        "overrides": {"/diff": "none", "/not-a-registered-command": "input"},
    }}})
    policy = cfg.command_visibility
    assert policy.default == "output"
    assert policy.visibility_for("/diff", "output") is False
    # 未知命令 override 保持 dormant：不报错、不影响其他命令。
    assert policy.visibility_for("/not-a-registered-command", "input") is True
    assert policy.visibility_for("/cost", "input") is False
    assert policy.visibility_for("/cost", "output") is True

    for raw, fragment in (
            ({"default": "all"}, "[display.commands].default"),
            ({"overrides": {"/x": "hidden"}},
             "[display.commands].overrides./x"),
            ({"overrides": "bad"}, "[display.commands].overrides"),
            ("bad", "[display.commands]")):
        try:
            resolve_session_config({"display": {"commands": raw}})
        except ValueError as exc:
            assert fragment in str(exc), (fragment, exc)
        else:
            raise AssertionError(f"非法 [display.commands] 未报错: {raw!r}")

    pkg = Path(code_dir) / "deeparche"
    example = pkg / "examples" / "config" / "deeparche.example.toml"
    text = example.read_text(encoding="utf-8")
    assert "[display.commands]" in text, "示例缺 [display.commands] 节"
    assert "[display.commands.overrides]" in text, "示例缺 overrides 节"
    data = tomllib.loads(text)
    parsed = resolve_session_config(data)
    assert parsed.command_visibility.default == "both"
    assert dict(parsed.command_visibility.overrides) == {}
    print("✅ [display.commands] 解析/校验/未知命令 dormant + 示例可发现")


def test_display_command_no_arg_valid_unknown():
    """A2：无参显示当前；合法档位切换；未知/多余参数可见错误且不改模式。"""
    from deeparche.product.cli import display_state

    old = display_state.DISPLAY_MODE
    try:
        display_state.set_display_mode("normal")
        ok, text = display_state.apply_command("")
        assert ok and "当前模式: normal" in text, text
        assert display_state.DISPLAY_MODE == "normal", display_state.DISPLAY_MODE

        ok, text = display_state.apply_command("compact")
        assert ok and "显示模式: compact" in text, text
        assert display_state.DISPLAY_MODE == "compact", display_state.DISPLAY_MODE
        assert display_state.PREVIEW_LINES == 1, display_state.PREVIEW_LINES

        ok, text = display_state.apply_command("verbose")
        assert ok and "显示模式: verbose" in text, text
        assert display_state.DISPLAY_MODE == "verbose", display_state.DISPLAY_MODE
        assert display_state.PREVIEW_LINES == 999, display_state.PREVIEW_LINES

        # A2=A：不新增 status；未知/多余参数必须可见报错且模式不变。
        for bad in ("bogus", "status", "compact normal"):
            ok, text = display_state.apply_command(bad)
            assert not ok, (bad, text)
            assert "未知显示模式" in text, (bad, text)
            assert display_state.DISPLAY_MODE == "verbose", (
                bad, display_state.DISPLAY_MODE)
    finally:
        display_state.set_display_mode(old)
    print("✅ /display：无参显示当前 / 合法切换 /未知参数可见报错（模式不变）")


def test_resolve_model_config_chain():
    """模型级配置（方案 A）：CLI 显式 > 具体模型 > "*" 通配 > 内置官方。"""
    from deeparche.orch.model_config import resolve_model_config

    cli = {"thinking": None, "thinking_effort": None,
           "max_output_tokens": None, "context_window": None}

    # 无 [models] 配置 → 内置官方（能力表/档位）
    cfg = resolve_model_config("deepseek-v4-pro", None, cli)
    assert cfg["thinking_efforts"] == ("low", "medium", "high", "max"), "ds 官方四档"
    assert cfg["max_output_tokens"] == 393216, "ds 官方输出 384K"
    assert cfg["context_window"] == 1048576, "ds 官方上下文 1M"
    # 未知模型 → 内置五档 + 无能力表（None/0）
    cfg_u = resolve_model_config("unknown-model", None, cli)
    assert cfg_u["thinking_efforts"] == ("low", "medium", "high", "xhigh", "max")
    assert cfg_u["max_output_tokens"] is None

    # "*" 通配默认
    toml = {"models": {"*": {"thinking_effort": "low", "max_output_tokens": 4096}}}
    cfg2 = resolve_model_config("my-model", toml, cli)
    assert cfg2["thinking_effort"] == "low" and cfg2["max_output_tokens"] == 4096

    # 具体模型覆盖通配
    toml2 = {"models": {
        "*": {"thinking_effort": "low", "max_output_tokens": 4096},
        "my-model": {"thinking_effort": "max"}}}
    cfg3 = resolve_model_config("my-model", toml2, cli)
    assert cfg3["thinking_effort"] == "max" and cfg3["max_output_tokens"] == 4096

    # CLI 显式最高
    toml3 = {"models": {"my-model": {"thinking_effort": "low"}}}
    cfg4 = resolve_model_config("my-model", toml3, {**cli, "thinking_effort": "high"})
    assert cfg4["thinking_effort"] == "high", "CLI 显式应覆盖模型配置"

    # CLI 档位不在模型档位 → 降级（配置值 > 列表首项）
    toml4 = {"models": {"mimo-v2.5-pro": {"thinking_efforts": ["low", "medium", "high"]}}}
    cfg5 = resolve_model_config("mimo-v2.5-pro", toml4, {**cli, "thinking_effort": "xhigh"})
    assert cfg5["thinking_effort"] in ("low", "medium", "high"), "xhigh 应降级"


def test_model_switch_follows_model_config():
    """/model 切换后参数跟随模型（thinking/effort/输出上限/上下文）。"""
    from deeparche.orch.model_config import resolve_model_config

    cli = {"thinking": None, "thinking_effort": "xhigh",
           "max_output_tokens": None, "context_window": None}
    # 切到 mimo-v2.5-pro：xhigh 不在官方三档 → 降级
    cfg = resolve_model_config("mimo-v2.5-pro", None, cli)
    assert cfg["thinking_effort"] in ("low", "medium", "high")
    # 切到 deepseek：官方四档，xhigh 仍降级
    cfg2 = resolve_model_config("deepseek-v4-pro", None, cli)
    assert cfg2["thinking_effort"] in ("low", "medium", "high", "max")
    # 模型级明确配置后切换生效
    toml = {"models": {"deepseek-v4-pro": {"thinking_effort": "max"}}}
    cfg3 = resolve_model_config("deepseek-v4-pro", toml, cli)
    assert cfg3["thinking_effort"] == "max"


def test_completer_efforts_dynamic():
    """/thinking 补全器：efforts_getter 动态（切换模型后列表更新）。"""
    from prompt_toolkit.document import Document
    from deeparche.product.cli.main import DeepArcheCompleter

    state = {"efforts": ("low", "medium", "high")}
    c = DeepArcheCompleter(None, {}, lambda: "mimo",
                           efforts_getter=lambda: state["efforts"])
    items = list(c.get_completions(Document("/thinking "), None))
    assert [it.text for it in items] == ["low", "medium", "high"]
    # 模拟切换模型后档位变化（ds 四档）
    state["efforts"] = ("low", "medium", "high", "max")
    items2 = list(c.get_completions(Document("/thinking "), None))
    assert [it.text for it in items2] == ["low", "medium", "high", "max"]


def test_inject_message_keys_three_way_sync():
    """D2（2026-10-16）：`[prompts].inject_messages` 键集**三处同源**。

    判据（防回潮——"新增键忘了同步"是本类改动最典型的漂移形态）：
    ① 键集单源 `INJECT_MESSAGE_KEYS` 的每个键在**示例 toml** 里都有条目
       （可发现性——用户看不到的配置面等于不存在）；
    ② 每个键在**代码里至少被消费一次**（`inject_text(..., "<key>", ...)`）
       ——否则是"声明了但没人读"的**死键**；
    ③ 代码里出现的键名必须 ⊆ 键集单源（防拼写漂移 ⇒ 覆盖静默不生效）。
    """
    import re as _re

    from deeparche.core.inject_texts import INJECT_MESSAGE_KEYS

    pkg = Path(code_dir) / "deeparche"
    toml = (pkg / "examples" / "config" / "deeparche.example.toml").read_text(
        encoding="utf-8")
    assert "inject_messages" in toml, "示例 toml 必须记录 [prompts].inject_messages"

    used: set[str] = set()
    for py in sorted(pkg.rglob("*.py")):
        if "tests" in py.parts:
            continue
        used.update(_re.findall(r'inject_text\([^,]+,\s*"([a-z_]+)"',
                                py.read_text(encoding="utf-8")))

    missing_doc = [k for k in INJECT_MESSAGE_KEYS if k not in toml]
    assert not missing_doc, f"示例 toml 缺这些键（不可发现）: {missing_doc}"
    missing_use = [k for k in INJECT_MESSAGE_KEYS if k not in used]
    assert not missing_use, f"这些键声明了但无人消费（死键）: {missing_use}"
    unknown = sorted(used - set(INJECT_MESSAGE_KEYS))
    assert not unknown, f"代码用了键集外的键（拼写漂移 ⇒ 静默不生效）: {unknown}"
    print(f"✅ D2 注入文案键集三处同源"
          f"（{len(INJECT_MESSAGE_KEYS)} 键：单源 / 示例 / 消费）")


def test_inject_messages_wiring_guard():
    """D2（2026-10-16）：装配/面侧**真的把生效表传到了各构造点**（机械守卫）。

    为什么需要（本卡的关键风险）：键集收编 + 消费点齐全 ≠ **配置生效**——只要
    有一个构造点漏传，用户配了就**静默不生效**（"键在、无人传值"）；而这种漏传
    没有运行时症状（回退内置默认），只能靠机械断言拦住。

    两条源码级判据（**新增构造点忘了传 ⇒ 红**）：

    ① 下表每个 (文件, 被调用者) 的**每一次**调用都必须带 `inject_messages=`
       关键字——新增一处构造（例如再起一个 `BackgroundRunner`）而不传即失败；
    ② 调用次数 ≥ 期望——接线被整段删掉（调用点消失）即失败；
    ③ **路径单一**：`[prompts].inject_messages` 的**读取点全仓唯一**
       （`product/orch/assembly.py` 一处）——面侧/平台自读 toml 即红
       （toml 是原始全局节，装配用的是并层结果 ⇒ 口径不一致）。

    豁免：`tests/**`（替身本就不传）、`examples/**`（教学最小面）、
    `scripts/**`（守卫自身/基准）。
    """
    import ast as _ast

    #: (相对 deeparche 包的路径, 被调用者名, 期望调用次数)
    #: 逐条对应"值从哪来"：平台构造点取 `cfg.inject_messages`（装配解析值）；
    #: 子代理层取本层生效表 `self._policy.inject_messages`；面侧取装配产物
    #: （`getattr(components, "inject_messages", None)`）后透传。
    wiring: list[tuple[str, str, int]] = [
        # —— 平台：主装配（值 = 装配解析结果）——
        ("orch/bootstrap.py", "AgentLoop", 1),
        ("orch/bootstrap.py", "build_loop", 1),
        # —— 子代理实例（P3 2026-10-22：机械装配迁 product assembler）——
        # 值 = 本层生效表（payload.policy.inject_messages），与相邻 policy 同容器。
        ("product/orch/assembly.py", "BackgroundRunner", 1),
        ("product/orch/assembly.py", "build_loop", 1),
        # —— 产品装配层：结果暴露 + 子代理策略 + 工具描述 ——
        ("product/orch/assembly.py", "AssemblyResult", 1),
        ("product/orch/assembly.py", "SubAgentPolicy", 1),
        ("product/orch/assembly.py", "build_tools_description", 1),
        # —— 产品：纯透传点（入口不解释、不读配置）——
        ("product/orch/turn_boundary.py", "take_notices", 1),
        ("product/orch/continuation.py", "request_continuation", 1),
        ("product/orch/app.py", "register_subagent_tool", 1),
        # —— 面侧：服务面/运行时的**唯一**回合边界接线 ——
        ("product/api/runtime.py", "flush_turn_boundary", 1),
        ("product/api/runtime.py", "next_turn_input", 1),
        # goal 块由 `goal_projection.reconcile` 唯一写入（不再在命令/续跑来源
        # 各自 render+inject）；`inject_messages` 由 projection 调用点透传。
    ]

    pkg = Path(code_dir) / "deeparche"

    def _callee_name(node: _ast.Call) -> str:
        f = node.func
        if isinstance(f, _ast.Name):
            return f.id
        if isinstance(f, _ast.Attribute):
            return f.attr
        return ""

    problems: list[str] = []
    for rel, callee, want in wiring:
        path = pkg / rel
        assert path.is_file(), f"接线守卫引用了不存在的文件: {rel}"
        tree = _ast.parse(path.read_text(encoding="utf-8"))
        calls = [n for n in _ast.walk(tree)
                 if isinstance(n, _ast.Call) and _callee_name(n) == callee]
        if len(calls) < want:
            problems.append(f"{rel}: `{callee}(...)` 调用点只有 {len(calls)} 处"
                            f"（期望 ≥{want}）——接线被删或改名")
            continue
        for node in calls:
            if not any(kw.arg == "inject_messages" for kw in node.keywords):
                problems.append(
                    f"{rel}:{node.lineno}: `{callee}(...)` 未传 "
                    f"`inject_messages=` —— 该注入点的文案配置**静默不生效**")

    # T5：CLI 不再自建回合边界接线（单一所有权在运行时 turn 路径）。
    for rel in ("product/cli/repl.py", "product/cli/tasks.py"):
        text = (pkg / rel).read_text(encoding="utf-8")
        for callee in ("flush_turn_boundary", "next_turn_input",
                       "_flush_turn_boundary"):
            assert callee not in text, (
                f"{rel} 不得再自建 `{callee}`（与运行时单源重复）")

    # 路径单一：读取点全仓唯一
    readers: set[str] = set()
    for py in sorted(pkg.rglob("*.py")):
        if {"tests", "examples", "scripts"} & set(py.parts):
            continue
        text = py.read_text(encoding="utf-8")
        if '["inject_messages"]' in text or '.get("inject_messages"' in text:
            readers.add(py.relative_to(Path(code_dir)).as_posix())
    if readers != {"deeparche/product/orch/assembly.py"}:
        problems.append(
            f"`[prompts].inject_messages` 读取点必须**全仓唯一**"
            f"（装配层）；实际 {sorted(readers)} —— 第二条读取路径会与"
            f"并层结果口径不一致（原始全局节 ≠ 生效表）")

    assert not problems, "接线守卫失败：\n  - " + "\n  - ".join(problems)
    print(f"✅ D2 注入文案接线守卫"
          f"（{len(wiring)} 个注入点全带值 · 读取点全仓唯一）")


def test_compaction_keys_config_surface():
    """`[compaction]` 决策键的**配置面完整性**（含 0.45 用户历史策略）。"""
    import ast as _ast

    from deeparche.product.orch.config import resolve_session_config

    # ① 配了就有值
    s = resolve_session_config({"compaction": {
        "economy_min_tokens": 0, "pinned_user_tokens": 10,
        "pinned_window_frac": 0.3, "tail_window_frac": 0.25,
        "tail_tokens": 0, "tail_turns": 0,
        "pinned_user_policy": "recent", "pinned_user_recent": 7}})
    assert (s.compact_economy_min_tokens, s.compact_pinned_user_tokens,
            s.compact_pinned_window_frac, s.compact_tail_window_frac) == (
        0, 10, 0.3, 0.25), s
    assert (s.compact_tail, s.compact_tail_turns,
            s.compact_pinned_user_policy, s.compact_pinned_user_recent) == (
        0, 0, "recent", 7), s

    # ② 非法值 ⇒ ValueError（含 节.键 与期望——CLI/服务面同源文案）
    # 2026-10-19：`pinned_window_frac = 0` 由「非法」变「合法（= 不限）」⇒ 从本表移除
    for bad, key in [(-1, "economy_min_tokens"), (-1, "pinned_user_tokens"),
                     (1.5, "tail_window_frac"),
                     (0, "tail_window_frac"), (2, "pinned_window_frac"),
                     (-1, "tail_tokens"), (-1, "tail_turns"),
                     ("sometimes", "pinned_user_policy")]:
        try:
            resolve_session_config({"compaction": {key: bad}})
        except ValueError as exc:
            assert key in str(exc), f"报错文案须含键名: {exc}"
        else:
            raise AssertionError(f"[compaction].{key} = {bad} 应可见报错")
    for policy, recent in (("all", 1), ("none", 1), ("recent", 0)):
        try:
            resolve_session_config({"compaction": {
                "pinned_user_policy": policy,
                "pinned_user_recent": recent}})
        except ValueError as exc:
            assert "pinned_user_recent" in str(exc), exc
        else:
            raise AssertionError(
                f"policy={policy} recent={recent} 应可见报错")
    # 类型错误同样可见（不是静默回退）
    try:
        resolve_session_config({"compaction": {"economy_min_tokens": "many"}})
    except ValueError as exc:
        assert "economy_min_tokens" in str(exc), exc
    else:
        raise AssertionError("非整数 economy_min_tokens 应可见报错")

    # ③ 可发现性（示例 toml + 顶部注释清单）
    pkg = Path(code_dir) / "deeparche"
    toml = (pkg / "examples" / "config" / "deeparche.example.toml").read_text(
        encoding="utf-8")
    cfg_src = (pkg / "product" / "orch" / "config.py").read_text(encoding="utf-8")
    for key in ("economy_min_tokens", "pinned_user_tokens",
                "pinned_window_frac", "tail_window_frac",
                "pinned_user_policy", "pinned_user_recent"):
        assert f"# {key} =" in toml, f"示例 toml 缺 `[compaction].{key}`（不可发现）"
        assert key in cfg_src, f"DEFAULTS 注释清单缺 `[compaction].{key}`"

    # ④ 装配透传（漏传 ⇒ 键静默无效）。产品装配走 `build_agent(**overrides)`
    #    （平台内部构造 BuildConfig）⇒ 判据落在带 compact_soft 的那次调用上。
    tree = _ast.parse((pkg / "product" / "orch" / "assembly.py").read_text(
        encoding="utf-8"))
    calls = [n for n in _ast.walk(tree)
             if isinstance(n, _ast.Call)
             and getattr(n.func, "id", getattr(n.func, "attr", "")) == "build_agent"
             and any(kw.arg == "compact_soft" for kw in n.keywords)]
    assert calls, "assembly.py 必须有一处 build_agent(compact_soft=…) 映射"
    for node in calls:
        got = {kw.arg for kw in node.keywords}
        missing = {"compact_economy_min_tokens", "compact_pinned_user_tokens",
                   "compact_pinned_window_frac",
                   "compact_tail_window_frac", "compact_pinned_user_policy",
                   "compact_pinned_user_recent"} - got
        assert not missing, (
            f"assembly.py:{node.lineno} 未透传 {sorted(missing)} ⇒ "
            "用户配了静默不生效")
    print("✅ [compaction] 决策键（配置生效 / 非法值可见报错 / 可发现 / 已透传）")


def test_compaction_defaults_literal_free_guard():
    """A（2026-10-16 审计）：5 个声明点**不得再写字面量**（机械防回潮）。

    判据（AST——不做文本正则，避免注释/文档字符串误伤）：
    ① 三处声明点（`orch/bootstrap.BuildConfig` / `SessionConfig` /
       `RuntimeConfig`）的压缩字段默认值必须是**名字引用**（`DEFAULT_*`）；
    ② `resolve_session_config` 里每个 `[compaction]` 数值键的兜底实参
       也必须是名字引用；
    ③ 上述文件里的这批数字**不再出现**为字面量默认值（双源漂移的形态）。
    """
    import ast as _ast

    FIELD_NAMES = {
        "compact_soft", "compact_hard", "compact_force", "compact_tail",
        "compact_tail_turns",
        "compact_pinned_user_policy", "compact_pinned_user_recent",
        "compact_economy_min_tokens", "compact_pinned_user_tokens",
        "compact_pinned_window_frac", "compact_tail_window_frac",
    }
    BATCH_KEYS = {
        "soft_ratio", "hard_ratio", "force_ratio", "tail_tokens", "tail_turns",
        "economy_min_tokens",
        "pinned_user_policy", "pinned_user_recent",
        "pinned_user_tokens", "pinned_window_frac", "tail_window_frac",
    }

    pkg = Path(code_dir) / "deeparche"
    problems: list[str] = []
    for rel in ("orch/bootstrap.py", "product/orch/config.py"):
        tree = _ast.parse((pkg / rel).read_text(encoding="utf-8"))
        for cls in [n for n in _ast.walk(tree) if isinstance(n, _ast.ClassDef)]:
            for node in cls.body:
                if not isinstance(node, _ast.AnnAssign):
                    continue
                name = getattr(node.target, "id", "")
                if name not in FIELD_NAMES or node.value is None:
                    continue
                # `= None` = "未指定"标记（覆盖层语义）——不是默认值声明
                if isinstance(node.value, _ast.Constant) \
                        and node.value.value is None:
                    continue
                if not isinstance(node.value, _ast.Name):
                    problems.append(
                        f"{rel}:{node.lineno} {cls.name}.{name} 默认值是字面量"
                        f"（应为 DEFAULT_* 引用）")
        # ② 解析器兜底实参
        for call in [n for n in _ast.walk(tree) if isinstance(n, _ast.Call)]:
            fname = getattr(call.func, "id", "")
            if fname not in ("_int_value", "_float_value", "_str_value") \
                    or len(call.args) < 4:
                continue
            section, key, default = call.args[0], call.args[1], call.args[3]
            if not (isinstance(section, _ast.Name)
                    and section.id == "compaction"
                    and isinstance(key, _ast.Constant)
                    and key.value in BATCH_KEYS):
                continue
            if not isinstance(default, _ast.Name):
                problems.append(
                    f"{rel}:{call.lineno} `{key.value}` 兜底值是字面量"
                    f"（应为 DEFAULT_* 引用）")

    assert not problems, "压缩默认值仍有字面量声明点：\n  - " + "\n  - ".join(problems)
    print("✅ A 压缩默认值 5 声明点无字面量（BuildConfig / SessionConfig / "
          "RuntimeConfig / 解析器兜底均为常量引用）")


def test_agent_max_parallel_tools_wiring():
    """A2⑥（2026-10-16）：`[agent] max_parallel_tools` 贯通检查。

    背景：`4` 此前在 `core/loop.AgentLoop.max_parallel_tools` 与
    `core/tools.ToolRegistry.execute_parallel(max_workers=)` 各写一份；本批收归
    单源 `core.tools.DEFAULT_MAX_PARALLEL_TOOLS`，并把旋钮提到 `[agent]` 域
    （参照 `doom_loop_*` 的贯通模板：`[agent]` → `SessionConfig` →
    `BuildConfig` → `build_loop` → `AgentLoop`）。

    判据：
    ① 解析：配了就有值；未配置 = 单源常量 4（**逐字不变**）；
    ② 非法值 ⇒ ValueError 可见报错（含键名；不静默回退）；
    ③ 可发现性：示例 toml 与 `DEFAULTS` 注释清单都记录本键；
    ④ **不得是死键**（机械拦）：`assembly.py` 的 `build_agent(…)` 与
       `orch/bootstrap.py` 的 `build_loop(max_parallel_tools=…)` 都必须透传。
    """
    import ast as _ast

    from deeparche.core.tools import DEFAULT_MAX_PARALLEL_TOOLS
    from deeparche.product.orch.config import resolve_session_config

    # ① 配了就生效 + 未配置不变
    s = resolve_session_config({"agent": {"max_parallel_tools": 8}})
    assert s.max_parallel_tools == 8, s.max_parallel_tools
    d = resolve_session_config(None)
    assert d.max_parallel_tools == DEFAULT_MAX_PARALLEL_TOOLS == 8, \
        d.max_parallel_tools

    # ② 非法值 ⇒ ValueError（含 节.键）
    for bad in (0, -1, "many", 1.5):
        try:
            resolve_session_config({"agent": {"max_parallel_tools": bad}})
        except ValueError as exc:
            assert "max_parallel_tools" in str(exc), exc
        else:
            raise AssertionError(f"[agent].max_parallel_tools = {bad!r} 应可见报错")

    # ③ 可发现性（示例 toml + DEFAULTS 顶部注释清单）
    pkg = Path(code_dir) / "deeparche"
    toml = (pkg / "examples" / "config" / "deeparche.example.toml").read_text(
        encoding="utf-8")
    cfg_src = (pkg / "product" / "orch" / "config.py").read_text(encoding="utf-8")
    assert "# max_parallel_tools =" in toml, \
        "示例 toml 缺 `[agent].max_parallel_tools`（不可发现）"
    assert "max_parallel_tools" in cfg_src, \
        "DEFAULTS 注释清单缺 `[agent].max_parallel_tools`"

    # ④ 装配透传（两跳都要查：漏任何一跳 = 配了静默不生效）
    def _calls_with_kw(rel: str, fname: str, kw: str) -> list:
        tree = _ast.parse((pkg / rel).read_text(encoding="utf-8"))
        return [n for n in _ast.walk(tree)
                if isinstance(n, _ast.Call)
                and getattr(n.func, "id", getattr(n.func, "attr", "")) == fname
                and any(k.arg == kw for k in n.keywords)]

    hops = (
        ("product/orch/assembly.py", "build_agent", "max_parallel_tools"),
        ("orch/bootstrap.py", "build_loop", "max_parallel_tools"),
    )
    for rel, fname, kw in hops:
        assert _calls_with_kw(rel, fname, kw), (
            f"{rel} 必须有一处 {fname}({kw}=…) 映射——"
            "漏传 ⇒ `[agent].max_parallel_tools` 配了静默不生效")
    print("✅ A2⑥ [agent] max_parallel_tools（解析 / 校验 / 可发现 / 两跳透传）")


def test_examples_event_only_smoke():
    """examples 冒烟守卫（P4 2026-10-22 事件真源）：

    ① examples 不得再调用已退役 manifest 写入（mgr.save/store.save/
       session_mgr.save）；
    ② 全量 import 无异常（import-only——无网络）；
    ③ quickstart_subagent 依赖的 `AssemblyResult.subagent_mgr` 字段仍存在；
    ④ examples/config/*.toml 可解析、无已不存在的 [session] 节、
       [tools] 键在当前识别集内。
    """
    import dataclasses
    import importlib

    from deeparche.product.orch.assembly import AssemblyResult
    from deeparche.product.orch.config import load_toml

    pkg = Path(code_dir) / "deeparche"
    root = pkg / "examples"
    # 负向断言清单（守卫自身符号表——允许出现）  # retired-symbol-allow
    bad_calls = ("mgr.save(", "store.save(", "session_mgr.save(")  # retired-symbol-allow
    mods: list[str] = []
    for p in sorted(root.rglob("*.py")):
        if p.name == "__init__.py":
            continue
        text = p.read_text(encoding="utf-8")
        for bad in bad_calls:
            assert bad not in text, f"{p.name} 仍调用已退役 manifest 写入：{bad}"
        rel = p.relative_to(pkg)
        mods.append("deeparche." + str(rel.with_suffix(""))
                    .replace("\\", ".").replace("/", "."))
    for m in mods:
        importlib.import_module(m)
    assert any(f.name == "subagent_mgr" for f in dataclasses.fields(AssemblyResult)), \
        "quickstart_subagent 依赖的 AssemblyResult.subagent_mgr 字段缺失"
    # 现行 [tools] 识别键（paths/过滤/媒体扩展/忽略规则/产品包总闸）
    _known_tools = {
        "paths", "policy", "product_packs",
        "default_async", "result_truncate_limit", "output_dump_dir", "config_scope",
        "change_log_max", "hot_reload_trigger", "hot_reload_sources_mode",
        "hot_reload_sources", "hot_reload_interval",
        "file", "media", "webfetch", "websearch", "repo_map", "shell",
        "persistent", "skill", "subagent", "mcp",
        "code_index", "goal", "feishu_notify", "model_info", "todo",
        "memory", "session_view",
    }
    for p in sorted((root / "config").glob("*.toml")):
        data = load_toml(p)
        assert "session" not in data, f"{p.name} 含已不存在的 [session] 节"
        _tools = data.get("tools") or {}
        assert set(_tools) <= _known_tools, (
            f"{p.name} [tools] 含未知键: {set(_tools) - _known_tools}")
    print(f"✅ examples 冒烟（{len(mods)} 模块 import + 事件单源 + "
          f"subagent_mgr + toml 键）")


def test_examples_no_network_mock_smoke():
    """OUT-000429：test workspace + 受控 env 跑 examples，不触真实网络/配置。

    根因不是 key 少清几个：子进程若继承 ambient env 且 cwd 指向仓库根，
    仍可能读取真实配置。这里把 cwd/home/tmp 全部锚到 scratch，只传
    allowlist env；key-gate 配置也写在独立 test workspace 中，不使用
    用户/仓库真实 `.deeparche`。
    """
    pkg = Path(code_dir) / "deeparche" / "examples" / "dev"
    safe = [
        "platform/quickstart_kernel.py",
        "platform/quickstart_core_kb.py",
        "platform/quickstart_orchestrator.py",
        "platform/quickstart_tool_simple.py",
        "product/quickstart_headless.py",
        "product/quickstart_api.py",
        "product/quickstart_resume.py",
        "product/quickstart_tool_product.py",
    ]
    blocked = ["product/quickstart_agent.py", "product/quickstart_subagent.py"]
    gate_toml = """\
[providers.out429-test]
name = "OUT429 Test"
base_url = "https://invalid.example"
api_key = "${OUT429_MISSING_KEY}"
protocol = "compatible"
models = ["out429-test-model"]
default_model = "out429-test-model"

[agent]
provider = "out429-test"
"""
    with scoped_user_config(prefix="examples_smoke_home_") as home:
        workspace = Path(scratch_path("examples_smoke_ws_"))
        safe_ws = workspace / "safe_ws"
        gate_ws = workspace / "gate_ws"
        tmp = workspace / "tmp"
        for path in (safe_ws, gate_ws, tmp):
            path.mkdir(parents=True, exist_ok=True)
        home_path = Path(home)
        gate_cfg = gate_ws / ".deeparche" / "deeparche.toml"
        gate_cfg.parent.mkdir(parents=True, exist_ok=True)
        gate_cfg.write_text(gate_toml, encoding="utf-8")

        # 受控 env：不从 os.environ 继承 provider key/配置覆盖；
        # 只保留 Python/Windows 启动所需的最小系统变量。
        base_keys = ("PATH", "SystemRoot", "SYSTEMROOT", "COMSPEC",
                     "PATHEXT", "WINDIR")
        env = {k: os.environ[k] for k in base_keys if k in os.environ}
        env.update({
            "HOME": str(home_path),
            "USERPROFILE": str(home_path),
            "APPDATA": str(home_path / "AppData"),
            "LOCALAPPDATA": str(home_path / "LocalAppData"),
            "TMP": str(tmp), "TEMP": str(tmp), "TMPDIR": str(tmp),
            "PYTHONPATH": str(code_dir),
            "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8",
            "DACH_ALLOW_NEWER_PY": "1",
        })
        assert not any(k.upper().endswith("_API_KEY") for k in env), env
        assert "API_KEY" not in env and "MOCK_KEY" not in env
        assert not (safe_ws / ".deeparche" / "deeparche.toml").exists()
        assert not (home_path / ".deeparche" / "deeparche.toml").exists()
        assert gate_cfg.is_file()

        def run(rel: str, cwd: Path):
            return subprocess.run(
                [sys.executable, str(pkg / rel)], cwd=cwd, env=env,
                capture_output=True, text=True, timeout=60, check=False,
                creationflags=NO_WINDOW_FLAGS)

        probe = subprocess.run(
            [sys.executable, "-c",
             "import os; from pathlib import Path; "
             "print(os.getcwd()); print(Path.home()); "
             "print(os.environ.get('TEMP', ''))"],
            cwd=safe_ws, env=env, capture_output=True, text=True,
            timeout=30, check=False, creationflags=NO_WINDOW_FLAGS)
        assert probe.returncode == 0, probe.stderr[-800:]
        lines = probe.stdout.splitlines()
        assert len(lines) >= 3, probe.stdout
        assert Path(lines[0]).resolve() == safe_ws.resolve()
        assert Path(lines[1]).resolve() == home_path.resolve()
        assert Path(lines[2]).resolve() == tmp.resolve()

        for rel in safe:
            proc = run(rel, safe_ws)
            assert proc.returncode == 0, (
                f"{rel} 无 key Mock 失败 rc={proc.returncode}\n"
                f"stdout={proc.stdout[-800:]}\nstderr={proc.stderr[-800:]}")
            if rel.endswith("quickstart_api.py"):
                assert "mock" in (proc.stdout + proc.stderr).lower(), (
                    "quickstart_api 在 test workspace 未走 Mock 路径")
        for rel in blocked:
            proc = run(rel, gate_ws)
            assert proc.returncode != 0, f"{rel} 无 key 不应启动"
            blob = (proc.stdout + proc.stderr).lower()
            assert ("无实际 api key" in blob or "未配置任何供应商" in blob
                    or "未配置供应商" in blob or "provider" in blob), (
                f"{rel} 无 key 未明确报错：{proc.stdout[-400:]}{proc.stderr[-400:]}")
    print(f"✅ examples no-network smoke（{len(safe)} mock-safe + "
          f"{len(blocked)} key-gate；test workspace + 受控 env）")


def test_retired_symbols_guard_catches_session_mgr_save():
    """守卫补盲负向测试：旧 /new 落盘形态必须被捕获；白名单行放行。

    本函数故意包含退役符号样例——符号行均带 `# retired-symbol-allow`。
    """
    from deeparche.scripts.check_retired_symbols import scan_text

    _sample = 'ctx.session_mgr.save("s1", "default", [])'  # retired-symbol-allow
    hits = scan_text(_sample, "sample.py")
    assert hits, "守卫必须捕获旧 /new 落盘形态"  # retired-symbol-allow
    _allowed = "session_mgr.save(  # retired-symbol-allow"
    hits2 = scan_text(_allowed, "sample.py")
    assert not hits2, f"白名单行不得命中：{hits2}"
    _legacy = "_legacy_save = getattr(session_mgr, 'save', None)"  # retired-symbol-allow
    hits3 = scan_text(_legacy, "sample.py")
    assert hits3, "守卫必须捕获兜底残留"  # retired-symbol-allow
    print("✅ 退役符号守卫补盲（旧 save 形态 + 兜底 + 白名单）")


def test_cleanup_config_surface():
    """PLAN-000073：`[context.cleanup]` 配置面完整性（解析/校验/可发现/透传）。"""
    import ast as _ast

    from deeparche.product.orch.config import resolve_session_config

    s = resolve_session_config({"context": {"cleanup": {
        "enabled": False,
        "manual_categories": ["media"],
        "auto_mode": "older_than_turns",
        "auto_categories": ["media", "tool_results"],
        "auto_older_than_turns": 3,
    }}})
    assert (s.cleanup_enabled, s.cleanup_manual_categories,
            s.cleanup_auto_mode, s.cleanup_auto_categories,
            s.cleanup_auto_older_than_turns) == (
        False, ("media",), "older_than_turns",
        ("media", "tool_results"), 3), s
    default = resolve_session_config(None)
    assert (default.cleanup_enabled, default.cleanup_auto_mode,
            default.cleanup_auto_categories,
            default.cleanup_auto_older_than_turns) == (
        True, "on_413", ("media",), 12), default

    for bad, key in (
            ({"manual_categories": ["nope"]}, "manual_categories"),
            ({"auto_categories": ["nope"]}, "auto_categories"),
            ({"auto_mode": "sometimes"}, "auto_mode"),
            ({"auto_older_than_turns": -1}, "auto_older_than_turns"),
            ({"manual_categories": "media"}, "manual_categories"),
            ({"enabled": "yes"}, "enabled")):
        try:
            resolve_session_config({"context": {"cleanup": bad}})
        except ValueError as exc:
            assert key in str(exc), f"报错文案须含键名: {exc}"
        else:
            raise AssertionError(f"[context.cleanup].{key} 应可见报错")

    pkg = Path(code_dir) / "deeparche"
    toml = (pkg / "examples" / "config" / "deeparche.example.toml").read_text(
        encoding="utf-8")
    cfg_src = (pkg / "product" / "orch" / "config.py").read_text(
        encoding="utf-8")
    for key in ("enabled", "manual_categories", "auto_mode",
                "auto_categories", "auto_older_than_turns"):
        assert f"# {key} =" in toml, (
            f"示例 toml 缺 `[context.cleanup].{key}`（不可发现）")
        assert key in cfg_src, (
            f"DEFAULTS 注释清单缺 `[context.cleanup].{key}`")

    tree = _ast.parse((pkg / "product" / "orch" / "assembly.py").read_text(
        encoding="utf-8"))
    calls = [n for n in _ast.walk(tree)
             if isinstance(n, _ast.Call)
             and getattr(n.func, "id", getattr(n.func, "attr", "")) == "build_agent"
             and any(kw.arg == "cleanup" for kw in n.keywords)]
    assert calls, "assembly.py 必须有一处 build_agent(cleanup=…) 映射"
    for node in calls:
        got = {kw.arg for kw in node.keywords}
        assert "cleanup" in got
    boot = (pkg / "orch" / "bootstrap.py").read_text(encoding="utf-8")
    assert "cleanup=cfg.cleanup" in boot, (
        "bootstrap.py 未把 BuildConfig.cleanup 传给 ContextManager ⇒ 静默无效")
    print("✅ [context.cleanup]（配置生效 / 非法值可见报错 / 可发现 / 已透传）")


def test_cleanup_reasoning_config_defaults_and_replace():
    """PLAN-000429 T2：manual 默认三类 / auto 仍 media / 显式 list 替换。"""
    from deeparche.product.orch.config import resolve_session_config

    default = resolve_session_config(None)
    assert default.cleanup_manual_categories == (
        "media", "tool_results", "reasoning"), default
    assert default.cleanup_auto_categories == ("media",), default

    explicit = resolve_session_config({"context": {"cleanup": {
        "manual_categories": ["reasoning"],
        "auto_categories": ["reasoning"],
    }}})
    # 显式 list = 替换默认，不与默认并集。
    assert explicit.cleanup_manual_categories == ("reasoning",), explicit
    assert explicit.cleanup_auto_categories == ("reasoning",), explicit

    # 空 list 是明确值（不是回退默认）。
    empty = resolve_session_config({"context": {"cleanup": {
        "manual_categories": []}}})
    assert empty.cleanup_manual_categories == (), empty

    pkg = Path(code_dir) / "deeparche"
    toml = (pkg / "examples" / "config" / "deeparche.example.toml").read_text(
        encoding="utf-8")
    assert ('manual_categories = ["media", "tool_results", "reasoning"]'
            in toml)
    assert "替换" in toml and "auto_categories" in toml
    print("✅ cleanup manual 默认三类 / auto 默认 media / 显式 list 替换")


def test_snapshot_example_defaults():
    """OUT-000236：examples `[snapshot]` 默认值与 SnapshotSettings 单源一致。"""
    from deeparche.product.orch.checkpoint import (
        SnapshotSettings, resolve_snapshot_settings)
    from deeparche.product.orch.config import load_toml

    pkg = Path(code_dir) / "deeparche"
    example = pkg / "examples" / "config" / "deeparche.example.toml"
    got = resolve_snapshot_settings(load_toml(example))
    base = SnapshotSettings()
    for key in ("max_file_size", "max_files", "max_total_bytes",
                "stage_timeout_s", "on_failure", "gitignore"):
        assert getattr(got, key) == getattr(base, key), key
    text = example.read_text(encoding="utf-8")
    for key in ("max_files", "max_total_bytes", "stage_timeout_s",
                "on_failure"):
        assert re.search(rf"^#?\s*{key}\s*=", text, re.M), \
            f"示例配置缺 {key}"
    print("✅ [snapshot] 示例默认与 SnapshotSettings 一致（启动边界键）")


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    for fn in fns:
        fn()
        print(f"PASS: {fn.__name__}")
    print(f"全部 {len(fns)} 项测试通过")
