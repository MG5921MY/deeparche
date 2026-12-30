# DeepArche Tests

> **防漂移声明（2026-08-26 任务D 重写）**：本文件不再手工罗列套件清单与
> 覆盖率矩阵（历史版本因手工维护全面过期——只记载 5 个早期套件）。
> 权威清单由机器生成：
>
> - 套件全集 = `tests/test_*.py`（以文件系统为准——`python scripts/run_all_tests.py` 一键全量）
> - 层次结构 / 模块树 / 接入点总览 → `ARCHITECTURE.md` 生成区
>   （`scripts/gen_feature_tree.py --write` 维护；`check_feature_tree.py` 漂移检测挂回归）
> - 文档关键断言机械校验 → `scripts/check_doc_drift.py`（命令数/错误码数等）

## 运行

```bash
# 全量回归（并行聚合、退出码 0 = 全绿）
python code/deeparche/scripts/run_all_tests.py [--python <解释器路径>] [--concurrency N]

# 单套件（脚本风格：直接执行）
python code/deeparche/tests/<test_xxx>.py
```

Windows GBK 控制台注意：运行器/套件统一经 `tests/_test_bootstrap.py`
将 stdout 切 UTF-8（2026-08-26 任务E单源）；直接跑某一套件时建议
`$env:PYTHONUTF8='1'`（或 `PYTHONUTF8=1`），避免 ✓/✅ 编码崩溃。

## 测试风格约定

1. **函数内导入 + assert 脚本**（无 pytest 硬依赖；`pytest tests/` 收集性为观察项不作保证）
2. **每文件保留 sys.path 引导三行**（物理约束：先于包可达，无法收敛到共享模块——见 `_test_bootstrap.py` 文档字符串）
3. **公共逻辑单源** → `_test_bootstrap.py`：stdout UTF-8 切换 / 版本契约助手
4. 断言原则（任务E 定稿）：断言**行为契约**（决策值、事件序列、错误码），
   不耦合中文文案子串；用户可见文案的回归锁定仅限明确稳定的锚定文本
5. run_stream 行为锚定 → `test_run_stream_anchor.py`（9 场景事件序列快照
   ——core/loop.py 分段重构的等价验收基线）

## 覆盖图（按层指引——细节看各套件 docstring）

| 层 | 主要套件 |
|----|---------|
| core | test_loop_unit / test_run_stream_anchor / test_agent_loop / test_tools_registry / test_permission / test_invariants / test_sandbox / test_compaction / test_media* / test_background / test_tool_* |
| llm | test_llm_errors / test_llm_sampling / test_pricing / test_usage_parsing / test_thinking_effort |
| orch | test_subagent / test_subagent_persistence / test_assembly / test_revert / test_config_* / test_providers / test_agents / test_session / test_hot_reload / test_hooks_loader / test_tools_loader / test_instructions |
| api | test_api / test_approval / test_commands_side_effects |
| cli | test_cli_integration / test_completer |
| builtin | test_file_tools / test_mcp / test_shell_manual / test_shell_dump / test_skills_resume / test_webfetch_recall / test_memory_tool / test_memory_docs_tool / test_plan_writer |
