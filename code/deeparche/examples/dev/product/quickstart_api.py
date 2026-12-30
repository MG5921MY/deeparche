"""
Quickstart：自定义前端（手工装配版）——只用两层公开面。

与 `quickstart_headless.py` 的分工：
- headless：`ProductRuntime` 服务面——最少代码（生产推荐路径）。
- 本示例：把运行时内部做的事手工拼一遍——展示公开面的组合方式，适合
  需要深度定制（自定义回合驱动/审批策略/命令桥接）的非 CLI 前端，
  例如 WebSocket 网关、机器人、批处理调度器。

只用两层公开面（分级见 CONTRACT.md）：
- 平台（零约定）：core.types / orch.model_config / orch.providers /
  orch.service（事件流）/ orch.session（存储）/ orch.runtime（回合驱动）
- 产品（吃约定）：deeparche.product（配置发现/装配/会话目录/工具面）
                   deeparche.product.api（命令桥 command_context_from）

链路：装配 → SessionRuntime 回合驱动（事件渲染 + 审批策略）→ 命令桥
（含自定义命令）→ 成本。
回滚/快照等完整产品语义由 `ProductRuntime` 统一提供（见 headless 示例）。

运行：
    python code/deeparche/examples/dev/product/quickstart_api.py
    （无本地/用户级配置时自动写临时 Mock 配置演示；发现配置但当前
    provider 无实际 key 时明确报错退出，不静默走真实网络）
"""

import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

try:
    sys.stdout.reconfigure(errors="replace")
    sys.stderr.reconfigure(errors="replace")
except (AttributeError, ValueError):
    pass

from deeparche.core import CommandResult
from deeparche.core.types import StreamEvent as SE, Usage
from deeparche.orch.providers import (
    api_key_env_name, load_providers, resolve_api_key,
                                      select_model)
from deeparche.product import (AssemblyConfig, SessionOverrides,
                               assemble_session, load_config, load_env,
                               register_product_tools, resolve_session_config)

_FAKE_TOML = """\
[providers.mock]
name = "Mock"
base_url = "https://mock.local"
api_key = "${MOCK_KEY}"
protocol = "compatible"
models = ["mock-model"]
default_model = "mock-model"
"""


class MockLLM:
    """演示替身（无真实配置路径——事件与真实一致）。"""

    def stream(self, messages, tools=None, capabilities=None):
        yield SE(type="text", delta="（自定义前端演示）装配/回合/命令链路全部由公开面驱动。")
        yield SE(type="done", usage=Usage(input_tokens=60, output_tokens=18))

    def complete(self, messages, tools=None, capabilities=None):
        return ("（自定义前端演示）", None, None, None, None)


# ============================================================
# 1. 装配（产品公共面——配置两级发现 + 通用编排入口）
# ============================================================

def assemble(work_dir: str, provider_name: str | None = None) -> AssemblyConfig:
    """load_config（两级发现）→ 供应商/模型解析 → AssemblyConfig。

    provider_name 显式指定时优先（Mock 演示路径用——两级发现可能并入
    用户级配置的默认 provider）。
    """
    # 来源层 `.env` 先就绪——`load_config` 只解析 `${VAR}`、**不自行加载 `.env`**
    # （契约：环境就绪由调用方保证）。漏了这一步 ⇒ 引用得到字面量 `${VAR}`，
    # 且逐条告警"引用的环境变量 … 未设置"。
    load_env(work_dir)
    toml_config = load_config(work_dir)
    # 会话配置解析（产品公共面——唯一入口：resolve_session_config）
    session_defaults = resolve_session_config(toml_config)
    providers = load_providers(toml_config)
    if not providers:
        raise SystemExit("错误: 未配置任何供应商（参考 deeparche.example.toml）")
    active_name = (provider_name or session_defaults.agent_provider
                   or next(iter(providers)))
    active_spec = providers.get(active_name)
    if active_spec is None:
        raise SystemExit(f"错误: 未找到供应商 {active_name!r}（检查 deeparche.toml）")
    api_key = resolve_api_key(active_spec)
    if not api_key:
        raise SystemExit(f"错误: 请设置 {api_key_env_name(active_spec.api_key)} 环境变量（或 .env）")
    model = select_model(active_spec, None)
    return AssemblyConfig(
        work_dir=work_dir,
        toml_config=toml_config,
        args=SimpleNamespace(
            thinking=True, thinking_effort=None,
            auto_title=False, verbose=False,
        ),
        # 会话级显式覆盖（示例：最多 10 轮；None = 未显式，用 toml/智能体预设）
        overrides=SessionOverrides(max_turns=10),
        active_spec=active_spec,
        api_key=api_key,
        start_model=model,
        pricing=None,
        media_exts=frozenset(),
        tools_cfg=toml_config.get("tools", {}),
        prompts_cfg=toml_config.get("prompts", {}),
        # 遗留必填字段（未使用）：当前权限来源是 permissions.toml + 产品默认安全策略
        safety_cfg={},
        # 工具面（产品公共面：通用工具 + 约定接线——示例不走沙箱）
        register_tools=lambda reg: register_product_tools(
            reg, work_dir, tools_config=toml_config.get("tools", {})),
        wait_policy="detach",   # 主回合结束即返回，后台子代理继续
    )


# ============================================================
# 2. 回合驱动 + 事件渲染（SessionRuntime——平台运行时单源）
# ============================================================

def render_event(ev) -> None:
    """消费一个 DisplayEvent（任意前端按自己的方式渲染）。"""
    t = getattr(ev, "type", "")
    if t == "reasoning":
        print(f"[思考] {ev.delta}", end="", flush=True)
    elif t == "reasoning_end":
        print()
    elif t == "text":
        print(ev.delta or "", end="", flush=True)
    elif t == "tool_call":
        print(f"\n[工具] {ev.tool_name}({ev.tool_arguments})")
    elif t == "tool_result":
        _ms = ev.duration_ms
        _dur = f" | {_ms}ms" if _ms is not None else ""
        print(f"       └ {ev.tool_status}{_dur}")
    elif t == "confirm_request":
        print(f"\n[审批] {ev.tool_name}")
    elif t in ("warn", "error"):
        print(f"\n[{t}] {ev.delta}")
    elif t == "done":
        print()


def approve_policy(ev) -> str:
    """审批策略回调（事件签名）：返回 approve / deny / remember。

    生产环境换成你的审批系统（超时→deny——安全默认）；示例自动放行。
    """
    print(f"  [审批] {getattr(ev, 'tool_name', '')} → approve")
    return "approve"


def emit(text: str, level: str = "info") -> None:
    """反馈通道（命令/回合的语义级反馈）。"""
    print(f"  [{level}] {text}")


# ============================================================
# 3. 命令桥（product.api——官方桥接工厂 + 自定义命令）
# ============================================================

def command_demo(cfg, result, store, messages_log, args) -> None:
    """命令桥：command_context_from（官方路径——消除手工 20 字段构造）。

    - 内置业务命令：register_commands（/sessions /cost /config …）
    - 自定义命令：CommandDef 注册进同一注册表（extending.md §5）
    - 展示注入：emit / confirm / select / render_history 全部由前端提供
    """
    from deeparche.core.tools import CommandDef
    from deeparche.product.api import command_context_from, register_commands

    register_commands(result.tools)

    def cmd_hello(ctx, arg):
        ctx.emit(f"hello {arg or 'world'}（自定义命令）", "ok")
        return CommandResult.ok_result()

    result.tools.add_command(CommandDef("/hello", "自定义示例命令", cmd_hello))

    ctx = command_context_from(
        result, session_mgr=store,
        emit=emit,
        confirm=lambda prompt: True,          # 命令内确认（生产接你的审批系统）
        select=lambda title, options: None,   # 选择器（生产弹你的 UI）
        render_history=lambda msgs: None,     # 历史渲染（生产排版输出）
        # 展示特有字段（官方桥接不含——前端显式注入）
        messages_log=messages_log, args=args,
        active_spec=cfg.active_spec,          # /config 等命令读取
        toml_config=cfg.toml_config,          # /config 声明 modalities 真源
        model=cfg.start_model, provider=cfg.active_spec.id,
    )
    for text in ("/config", "/sessions", "/cost", "/hello 前端"):
        spec = result.tools.find_command(text)
        if spec:
            print(f"\n>>> {text}")
            spec.handler(ctx, text.split(" ", 1)[1] if " " in text else "")


# ============================================================
# 主流程
# ============================================================

def main() -> None:
    print("=== 1. 装配（产品公共面）===")
    # 配置来源（两级、来源唯一）：本地级 = ./.deeparche/deeparche.toml，
    # 用户级 = ~/.deeparche/deeparche.toml；首个“有配置”的层即来源层。
    real = ((Path.cwd() / ".deeparche" / "deeparche.toml").exists()
            or (Path.home() / ".deeparche" / "deeparche.toml").exists())
    if real:
        work_dir = str(Path.cwd())
    else:
        work_dir = tempfile.mkdtemp(prefix="qs_custom_frontend_")
        _cfg_dir = Path(work_dir) / ".deeparche"
        _cfg_dir.mkdir(parents=True, exist_ok=True)
        (_cfg_dir / "deeparche.toml").write_text(_FAKE_TOML, encoding="utf-8")
        os.environ.setdefault("MOCK_KEY", "mock")
        print(f"  （未发现本地/用户级配置——Mock 演示；work_dir={work_dir}）")
    cfg = assemble(work_dir, provider_name=None if real else "mock")
    result = assemble_session(cfg)
    if not real:
        result.loop.llm = MockLLM()      # 演示替身（事件与真实一致）
    print(f"  agent: {result.start_preset.name} | "
          f"model: {cfg.active_spec.id}/{cfg.start_model} | "
          f"tools: {len(result.tools.names)} 个")

    print("\n=== 2. 回合驱动（SessionRuntime——事件流 + 审批策略）===")
    from deeparche.orch.runtime import SessionRuntime
    from deeparche.product import make_session_store, sessions_dir
    store = make_session_store(sessions_dir(work_dir))   # 产品会话存储构造单源
    rt = SessionRuntime.open(result, store, args=cfg.args)
    turn = rt.run("用一句话介绍你自己",
                  on_confirm=approve_policy, on_event=render_event, emit=emit)
    print(f"  回合完成: {turn.final_content}")
    if turn.usage is not None:
        print(f"  usage: in={turn.usage.input_tokens} "
              f"out={turn.usage.output_tokens}")
    if turn.cost is not None and turn.cost.total_by_unit:
        print(f"  turn cost: {dict(turn.cost.total_by_unit)}")
    for _ln in result.cost_tracker.format_summary().splitlines():
        print(f"  成本: {_ln}")

    print("\n=== 3. 命令桥（product.api——官方桥接 + 自定义命令）===")
    command_demo(cfg, result, store, rt.messages_log, rt.args)

    print("\n完成——自定义前端只依赖两层公开面；生产可直接用 ProductRuntime"
          "（少写 90% 胶水：quickstart_headless.py）。")


if __name__ == "__main__":
    main()
