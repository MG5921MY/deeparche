"""
deeparche.product —— 产品层（第一个产品：我们的 harness/CLI）。

定位（S0 契约，S4 2026-09-12 补齐公共面）：产品 = 平台的第一个消费者。
- 产品读取 `.deeparche` 约定（配置分层/预设/指令/记忆/权限/快照）；
- 产品组合平台的通用编排（`deeparche.orch`）完成装配；
- 平台零约定、不得反向依赖本包（守卫见 scripts/check_dependencies.py）。

子域：product/orch（产品编排）→ product/api（产品服务契约）→
product/host（低层运行时宿主）→ product/process（进程组合根）→
product/cli（展示）。

公共面（第三方经本包或顶层 `deeparche` 均可取得）：
- 配置：load_config / RuntimeConfig / user_config_dir / find_user_config /
  ConfigDirInfo / resolve_config_dir / channel_config_dir（安装期/产品公共
  配置目录契约——与 orch.config 单源，不进入 harness 运行时）
- 会话配置（2026-09-13 配置加载语义重设计）：SessionConfig / SessionOverrides /
  resolve_session_config（优先级：显式 > 智能体预设 > toml 四层 > 域默认）
- 装配：AssemblyConfig / assemble_session / ProductSessionAssembler（产品装配——注入约定）
- 预设：discover_presets / apply_preset
- 安全：default_safety_checker（产品语义——来源层 permissions + 记忆守卫）
- 工具：register_product_tools（通用 + 约定接线）
- 路径：SESSIONS_DIR（会话数据契约——第三方会话互操作）/ sessions_dir(work_dir)
  （**锚单源**）/ resolve_work_dir（**工作目录解析单源**）
- 会话存储：make_session_store（**构造单源**——路径锚 + 旁路产物名册一次到位）
- 门面：Agent（同构调用入口）

> 2026-10-13（F7）：`sessions_dir` / `resolve_work_dir` / `make_session_store` 纳入公共面
> ——`scripts/check_workdir_source.py` 把"落点必须经这三个入口"变成机械判据，
> 而**示例只允许走公共面**（`check_dependencies` Examples 判据）⇒ 二者必须同时成立：
> 入口在公共面里，示例才可能既合规又不破分层。
"""

from deeparche.product.orch.paths import SESSIONS_DIR, sessions_dir
from deeparche.product.orch.config import (
    RuntimeConfig,
    SessionConfig,
    SessionOverrides,
    find_user_config,
    load_config,
    resolve_session_config,
    resolve_work_dir,
    user_config_dir,
)
from deeparche.product.orch.env import load_env
from deeparche.product.config_path import (
    ConfigDirInfo,
    channel_config_dir,
    resolve_config_dir,
)
from deeparche.product.orch.assembly import (
    AssemblyConfig,
    ProductSessionAssembler,
    assemble_session,
)
from deeparche.product.orch.agents import apply_preset, discover_presets
from deeparche.product.orch.approval import default_safety_checker
from deeparche.product.orch.session_store import make_session_store
from deeparche.product.tools.registry import register_product_tools
from deeparche.product.api.runtime import ProductRuntime
from deeparche.product.agent import Agent

__all__ = [
    # 配置（产品两级来源约定）
    # `load_env`：来源层 `.env` 加载（**`load_config` 的配套前置**——它只解析
    # `${VAR}` 不加载 `.env`，契约是"环境就绪由调用方保证"；此前门面未导出它
    # ⇒ 契约在公开面**无法满足**，示例只能各写一遍或漏掉，2026-10-16 补）
    "load_config", "load_env", "RuntimeConfig",
    "user_config_dir", "find_user_config",
    "ConfigDirInfo", "resolve_config_dir", "channel_config_dir",
    # 会话配置（解析/覆盖——2026-09-13 配置加载语义重设计）
    "SessionConfig", "SessionOverrides", "resolve_session_config",
    # 装配（产品装配——平台 build_agent 之上注入约定）
    "AssemblyConfig", "assemble_session", "ProductSessionAssembler",
    # 预设（智能体发现/切换）
    "discover_presets", "apply_preset",
    # 安全（产品默认策略）
    "default_safety_checker",
    # 工具（产品工具面）
    "register_product_tools",
    # 路径（会话数据契约——第三方会话互操作）+ 落点/工作目录单源
    "SESSIONS_DIR", "sessions_dir", "resolve_work_dir",
    # 会话存储（构造单源——路径锚 + 旁路产物名册一次到位）
    "make_session_store",
    # 运行时（多前端服务面——B3）
    "ProductRuntime",
    # 门面
    "Agent",
]
