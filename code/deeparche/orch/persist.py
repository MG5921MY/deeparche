"""
回合落盘核心（2026-08-19 #5 步骤2——主/子代理共用单源）。

背景（合并方案）：主代理 finalize_turn 与子代理 do_persist 各自实现
"轮次快照 + 会话保存"——结构同形非同一函数（快照语义/checkpoint 结构
演化时两处漏改）。提取核心到本模块——主/子落盘同一路径——展示语义
（emit/标题生成）由调用方保留。

核心动作：
1. 轮次快照（snapshot 回调——由装配方注入（产品传轮次快照记录器）；
   None = 无快照——跳过）
2. 会话索引保存（save_index——system_prompt/cost_data/checkpoint；
   内容真源是 events.jsonl）

平台零约定（S3 2026-09-12）：快照机制不绑定产品 revert 模块——经
`snapshot` 回调（checkpoint, last_seq）注入（T4 2026-10-31：坐标 = 事件
`seq`，不再用消息条数）。

调用方差异（保留在各自调用点）：
- 消息组装（主代理逐条组装/子代理 existing+user+日志）
- 标题生成（主代理 auto_title 判断/子代理 _session_name——均发生在
  调用 persist_turn 前——此处只透传 name）
"""

from __future__ import annotations

from typing import Any, Callable


def persist_turn(*, session_mgr: Any, session_id: str,
                 messages_log: list[dict], system_prompt: str,
                 cost_data: dict, checkpoint: dict,
                 system_spec: dict | None = None,
                 snapshot: Callable[[dict, int], None] | None = None,
                 name: str | None = None,
                 message_count: int | None = None,
                 count_is_estimate: bool = False,
                 event_seq: int | None = None) -> None:
    """回合落盘核心（主/子代理共用——2026-08-19 #5 步骤2）。

    Args:
        session_mgr: 会话管理器（FileSessionStore）
        session_id: 会话 id
        messages_log: **当前展示尾页**消息（user+工具轮+assistant——组装由
            调用方；不是完整历史；旧页由 EventJournal history_page 读取）
        system_prompt: 系统提示词（保存——resume 重建源）
        cost_data: 成本数据（cost_tracker.to_dict()——主/子独立记账）
        checkpoint: 会话 checkpoint dict（快照 turns 写入此 dict——save
            持久化）
        snapshot: 轮次快照回调 (checkpoint, last_seq) -> None——
            装配方注入（产品传 record_turn_snapshot 闭包；None = 无快照）
        name: 会话名（调用方已生成——如子代理标题；None/空 = 索引层
            保持既有）
        message_count: UI 索引的**对话 turn** 数（`session.json`——不是回退
            坐标；命令/通知不计——A1 2026-11-30）
        count_is_estimate: True ⇒ 该计数是当前窗口/尾页估算（显示 `~N`）
        event_seq: 本轮**最后事件 seq**（轮次快照坐标；None = 快照跳过）
    """
    # 1. 轮次快照（文件精确逐轮回退/恢复的基石——对齐 Kilo step 级
    # write-tree——主/子同构——回调注入）。T4：坐标 = 事件 seq。
    if snapshot is not None and event_seq is not None:
        snapshot(checkpoint, int(event_seq))
    # 2. 会话索引保存（内容真源在 events.jsonl——只写 UI 索引）。
    # P5.2（M1.1）：事件真源是唯一路径；`event_journal=False` 半支持已删除。
    _count = (len(messages_log) if message_count is None
              else int(message_count))
    session_mgr.save_index(
        session_id, name=name or "", system_prompt=system_prompt,
        system_spec=system_spec,
        cost_data=cost_data, checkpoint=checkpoint,
        message_count=_count,
        count_is_estimate=bool(count_is_estimate))
