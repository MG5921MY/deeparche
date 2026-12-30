"""工具族名单（视图元数据——2026-09-10 自 core/tools.py 外迁）。

设计与边界：
- 内核（core）对"子代理"零认知——本名单是**视图构建元数据**，供 orch 与
  展示层做工具克隆过滤（子代理工具集排除管理族 / 视图保留管理族）；
- 内核对具体能力零认知（.tasks 原则）——因此名单不下沉 core；
- 单一事实源：注册侧（builtin）与过滤侧（orch/cli）共用本集合，避免
  前缀匹配误伤与两套语义漂移。
"""

from __future__ import annotations

# 子代理管理工具族（builtin/subagent_tool.py 注册的工具名全集）
SUBAGENT_TOOL_NAMES = frozenset({
    "subagent", "subagent_wait", "subagent_status", "subagent_cancel",
    # 2026-08-19 阶段4（管理工具集完备）：会话信息/列表/批量终止
    "subagent_session", "subagent_list", "subagent_cancel_all",
    # T5 2026-10-05：转向/插话（唯一新增工具——管理族全集必须含它，
    # 否则"管理族不可授"规则漏掉新工具 ⇒ 子代理可 steer 其它子代理）
    "subagent_steer",
    # 阶段1（名单协议）：标签更新 / 名单移出 / 安全删除
    "subagent_update", "subagent_remove", "subagent_delete",
})
