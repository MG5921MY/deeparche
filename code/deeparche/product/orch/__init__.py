"""
deeparche.product.orch —— 产品编排层（约定与装配）。

职责：配置分层加载（load_config/用户目录）、智能体预设发现与切换、
产品装配（AssemblyConfig/assemble_session——组合平台 build_agent）、
指令/记忆/快照/回滚、工具包与钩子加载、命令业务动作。

边界：可依赖全部平台层（core/llm/orch/builtin）；不得 import product.api /
product.cli（守卫 G3）。
"""
