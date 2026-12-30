"""
产品配置管理——两级来源（2026-10-03 配置来源统一；S3 2026-09-12 自 orch/config.py 迁入产品层）。

本模块承载产品的配置约定（平台零约定）：
- **两级来源**（全部锚定、无向上扫描——所见即所得）：项目本地级
  `./.deeparche/` → 用户全局级 `~/.deeparche/`（旧路径 %APPDATA%/~/.config
  仅读取兼容）；**首个"有配置"的层即工作区**，读与写都只指向它。
  项目仓库级（`./deeparche.toml` + `./.env`）旧设计不存在；不探测、不提示。
- **不合并、不覆盖**（用户裁决原话："按优先级首个扫描到的配置，而不是合并、
  覆盖等"）：只读来源层的那个文件——低层键不渗入。
- 派生定制（零改代码）：DACH_CONFIG_FILE（toml 文件名）/ DACH_LOCAL_DIR
  （本地级目录名）环境变量覆盖
- **会话级配置解析/合并单点（2026-09-13 配置加载语义重设计——用户批准）**：
  `resolve_session_config`（toml 层）+ `resolve_effective_session`
  （智能体预设层 + 显式覆盖层）；CLI 与服务面共用。

纯解析函数（deep_merge / load_toml / resolve_model_config 等）在平台
`deeparche.orch.model_config`——本模块只做"约定层"（默认值/路径发现/合并）。
"""

from __future__ import annotations

import math
import os
import sys
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING

from deeparche.core.compaction import (
    DEFAULT_ECONOMY_MIN_TOKENS,
    DEFAULT_FORCE_RATIO,
    DEFAULT_HARD_RATIO,
    DEFAULT_MAX_CONSECUTIVE_COMPACTIONS,
    DEFAULT_PINNED_USER_POLICY,
    DEFAULT_PINNED_USER_RECENT,
    DEFAULT_PINNED_USER_TOKENS,
    DEFAULT_PINNED_WINDOW_FRAC,
    DEFAULT_SOFT_RATIO,
    DEFAULT_NO_RESPONSE_TIMEOUT_S,
    DEFAULT_TAIL_TOKENS,
    DEFAULT_TAIL_TURNS,
    DEFAULT_TAIL_WINDOW_FRAC,
)
# 展示分页契约默认/上限单源（core/event_window.py）
from deeparche.core.event_window import DEFAULT_PAGE_LIMIT, MAX_PAGE_LIMIT
# 并行工具线程数默认值单源（2026-10-16 A2⑥——`[agent] max_parallel_tools`
# 的产品默认 = 内核常量；此前 config.py / BuildConfig / AgentLoop 三处各写 4）
from deeparche.core.tools import DEFAULT_MAX_PARALLEL_TOOLS
# 清理能力全集单源（`[context.cleanup]` 默认/校验共用 core CATEGORIES）
from deeparche.core.request_cleanup import CATEGORIES as CLEANUP_CATEGORIES
from deeparche.orch.model_config import deep_merge, load_toml
from deeparche.product.orch.command_visibility import CommandVisibilityPolicy
from deeparche.product.orch.input_history import (
    DEFAULT_INPUT_HISTORY_LOCK_TIMEOUT,
    MAX_INPUT_HISTORY_LOCK_TIMEOUT,
    MIN_INPUT_HISTORY_LOCK_TIMEOUT,
)
# 展示页缓存契约（默认 3 / 上限 16）单源在 TranscriptWindow 模块
from deeparche.product.orch.transcript_view import (
    DEFAULT_EVENT_PAGE_CACHE_PAGES,
    MAX_EVENT_PAGE_CACHE_PAGES,
)

if TYPE_CHECKING:
    from deeparche.product.harness.state_watch import StateWatchConfig

# ============================================================
# 默认配置（脚手架）
# ============================================================
#
# 设计（2026-09-13 配置加载语义重设计——用户批准）：
# - **数值默认值的唯一来源是域代码**（AgentLoop.max_turns / CompactionPolicy
#   比例 / 各工具 ToolLimits…）；本字典不再重复声明它们——避免双源漂移；
# - 本字典只保留"空容器脚手架"（节存在性声明），并为每节提供**注释版
#   配置清单**（键名 / 类型 / 默认值 / 归属）——不读代码即可查配置面；
# - 会话级键的读取与校验单点在 `resolve_session_config`（本模块下方）。

DEFAULTS = {
    # ── 注释版配置清单（默认值来源：域代码）────────────────────────────
    #
    # [agent]（会话级；由 resolve_session_config 解析）
    #   max_turns                      int    0     最大轮次（0 = 不限制；护栏=doom-loop）
    #   max_parallel_tools             int    4     并行工具执行线程数（>=1；默认值单源
    #                                               = core.tools.DEFAULT_MAX_PARALLEL_TOOLS）
    #   doom_loop_warn_threshold       int    3     连续相同工具调用警告阈值（0=禁用该项）
    #   doom_loop_force_end_threshold  int    10    连续相同工具调用强制结束阈值（0=禁用）
    #   turn_notice_every              int    100   无上限会话进度提示间隔（0=关闭）
    #   max_turns_warn_ahead           int    2     接近 max_turns 的提前告警量
    #   recycle_max_per_turn           int?    None  崩溃回收每回合上限（None=内核默认 2；0=禁用）
    #   provider                       str    ""    默认供应商 id（缺省=注册表第一个）
    #   （0.46：prompt_mode 已删除——身份固定 system，workspace context 走 user）
    #   instructions_files             list   []    追加指令文件（相对 work_dir）
    #
    # [compaction]（由 resolve_session_config 解析；**默认值单源 =
    #   `core/compaction.py` 模块级 `DEFAULT_*` 常量**——2026-10-16 单源收口，
    #   此前本文件（SessionConfig / 解析器 / RuntimeConfig）各写一遍字面量）
    #   soft_ratio   float  0.5     软警告阈值（0 < 值 ≤ 1）
    #   hard_ratio   float  0.8     硬压缩阈值
    #   force_ratio  float  0.9     强制压缩阈值（需满足 soft < hard < force ≤ 1）
    #   tail_tokens  int    0       在 tail_turns 基础上追加的 tail token 预算
    #                               （0 = 不追加额外 tail，不是无限）
    #   tail_turns   int    2       逐字保留最近 N 个完整回合（>= 0；0 = 仅 S）
    #   pinned_user_policy   str "recent"  F 中 user 保留策略（all/recent/none）
    #   pinned_user_recent   int 10  recent 保留的最近 user 消息条数
    #   economy_min_tokens   int 0      折叠经济性下限（可折叠量低于此值不压缩；
    #                                   0 = 任何可折叠量都值得压〔默认〕）
    #   pinned_user_tokens   int 0      逐字保留的单条用户消息 token 上限（**0 = 不限**）
    #   pinned_window_frac   float 0.0  pinned 预算的窗口占比上限（**0 = 不限**；否则 0 < 值 ≤ 1）
    #   tail_window_frac     float 0.5  tail 预算的窗口占比上限（0 < 值 ≤ 1）
    #   max_consecutive_compactions int 0 压缩防抖上限（连续这么多次压缩后实计
    #                                   仍越 hard 才暂停；0 = 不限〔默认〕）
    #   no_response_timeout_s float 180.0 供应商无响应/连接挂起 inactivity 秒
    #                                   （每 token/数据块重置；⚠ 0 非法）
    #
    # [display]（展示层读取；由 resolve_session_config 解析）
    #   verbose      bool   false   展开工具详情
    #   history_max  int    50      输出历史最大条目数（> 0；不是事件页大小）
    #   input_history_max       int 200     输入历史最大条数（> 0；workspace-scoped）
    #   input_history_max_bytes int 1048576 输入历史文件字节上限（> 0；超限删最旧）
    #   input_history_lock_timeout float 2.0 输入历史跨进程锁有界等待秒数
    #                                       （0.05..30.0；超时 fail-visible）
    #   event_page_size int  100    事件历史每页事件数（1..1000；API limit 可覆盖）
    #   event_page_cache_pages int 3 展示页内存缓存页数（1..16）
    #   [display.commands]（产品展示投影；EventLog/审计不受影响）
    #     default    str  "both"  both|input|output|none（未命中 overrides 的基线）
    #     [display.commands.overrides]
    #        "<命令全名>" = "both"|"input"|"output"|"none"（精确匹配；
    #        未注册命令保持 dormant——不生效、不阻塞）
    #
    # [input.attachments]（对话输入附件；由 resolve_input_attachments_config 解析）
    #   enabled                bool  true   总开关（false = 拒绝 attach/turn 附件）
    #   auto_cleanup           bool  false  自动清理开关（默认关闭；不启动 daemon）
    #   max_bytes_per_file     int   0      单文件上限（字节）；0 = 不设硬上限
    #   max_files_per_turn     int   0      单个 turn 附件数上限；0 = 不设硬上限
    #   max_bytes_per_session  int   0      单会话累计上限（字节）；0 = 不设硬上限
    #   orphan_ttl_seconds     int   0      未绑定 orphan 的 TTL；0 = 永不自动清理
    #   allowed_exts           list  []     允许的扩展名（含点）；空 = 不限制
    #                                       （非空时仅接受这些扩展名，仅作输入附件判定）
    #
    # [context.cleanup]（请求投影历史清理——PLAN-000073；由
    #   resolve_session_config 解析；只改模型请求投影，不改 EventLog）
    #   enabled                  bool  true      总开关（false = 不创建规则/不自动清理；
    #                                             手动命令报 disabled；已持久化 marker
    #                                             仍可 restore）
    #   manual_categories        list  ["media","tool_results","reasoning"]
    #                                    手动白名单（显式 list = 替换默认，不并集；
    #                                    /cleanup all = 当前 list）
    #   auto_mode                str   "on_413"  off | on_413 | older_than_turns
    #   auto_categories          list  ["media"] 自动白名单（默认仅 media；
    #                                             不与 manual 共享）
    #   auto_older_than_turns    int   12        仅 older_than_turns：保留最近 N 个完整回合
    #
    # [snapshot]（文件回退能力——每轮自动快照 + /checkpoint 手动；
    #   读取单源 = checkpoint.resolve_snapshot_settings）
    #   enabled        bool  true      总开关（false = **整条能力停用**：不建仓库，
    #                                  /revert 降级为只回退对话、/diff 提示不可用）
    #   max_file_size  int   0         单文件上限（字节）；**0 = 不限（默认）**
    #                                  ——被排除的文件 /revert 无从还原（旧实现
    #                                  会直接删除它）⇒ 限制须用户显式开启
    #   gitignore      bool  true      是否加载工作区 .gitignore
    #                                  （关闭会收进 node_modules 级目录——见示例警示）
    #   exclude        list  []        追加排除（gitignore 语法，相对工作区）
    #   exclude_mode   str   "extend"  extend 追加 / replace 覆盖
    #                                  （**replace + 空 = 不排除任何路径**）
    #   完整语义与内置排除集见 deeparche.example.toml 的 [snapshot] 节
    #
    # [cost].presets.<名称>（定价预设；被 [providers.<id>].pricing 按名引用）
    #   input_price       float  0.8     输入（未命中缓存）价格/百万 tokens
    #   output_price      float  2.0     输出价格
    #   reasoning_price   float  2.0     推理输出价格
    #   cache_read_price  float  0.2     输入（命中缓存）价格
    #   symbol            str    "$"     货币符号（示例用 "¥"）
    #   offset            str    "+00:00" 峰谷时段时区偏移（+HH:MM / -HH:MM）
    #   overrides         list   []      条件覆盖（when: time/days/dates/from/to）
    #   完整示例见 deeparche.example.toml 的 [cost.presets.mimo-pro]
    #
    # [tools]（工具默认值单源在 builtin/limits.py；键=ToolLimits 字段名）
    #   常用：result_truncate_limit / output_dump_dir / default_async /
    #         persistent_max_tokens / skip_dirs / skip_files / readonly_paths /
    #         ignore_files / media_exts* / hot_reload / paths
    #   完整清单与取值见 deeparche.example.toml [tools] 节
    #
    # [mcp].servers（列表；每项字段）
    #   name / command / cwd / environment / timeout / tool_timeout /
    #   url / headers（见 deeparche.example.toml [[mcp.servers]]）
    #
    # [state_watch]（**进程级** StateWatchHub；只从用户级配置文件读取——
    #   见 load_state_watch_config；work_dir 本地配置不是第二真源）
    #   max_subscriptions int   8192  进程级订阅总数保护线（>= 1）
    #   max_sessions      int   1024  进程级 distinct session 保护线（>= 1）
    #   poll_interval_s   float 0.5   共享轮询间隔（秒；有限正数）
    #
    # [tools.goal]（全局目标——默认预算/续跑/重启处置；读取单源在 goal.resolve_goal_config）
    #   max_rounds           int    0       默认轮次上限（**0 = 不限**；2026-10-19 用户
    #                                       裁定取"较宽"档；模型经工具只能传更小值）
    #   max_cost             float  200.0   默认成本上限（同上）
    #   max_no_progress      int    20      默认连续无进展上限
    #   on_restart           str    "pause" 重启时对 active 目标的处置（pause|keep）
    #   inject               bool   true    目标段投影开关
    #   auto_continue        bool   false   回合结束后自动续跑（active 且未越界时；
    #                                       2026-10-19 用户裁定改手动唤醒）
    #   continue_interval_s  int    4       自动续跑的回合间隔（秒；0 = 不等待）
    #   inject_text_max      int    400     注入里目标正文的最大字数（可配）
    #
    # [tools.session_view]（只读会话查看工具——能力/资源预算单源；模型不可覆盖）
    #   scope                 str    "self"  self|workspace|all（默认 self；模型不可覆盖）
    #   list_limit            int    50      list 默认页大小（>=1；<= max_list_limit）
    #   max_list_limit        int    500     list 接受上限（list_limit <= max_list_limit <= 500）
    #   read_limit            int    20      read 默认单元数（>=1）
    #   max_read_limit        int    100     read 接受上限（>= read_limit）
    #   search_limit          int    10      search 默认命中数（>=1）
    #   max_search_limit      int    100     search 接受上限（>= search_limit）
    #   max_chars             int    2000    read 默认单条内容预算（>=1）
    #   max_chars_limit       int    20000   max_chars 接受上限（>= max_chars）
    #   max_around            int    50      around 上限（>=0）
    #   search_snippet_chars  int    240     search snippet 字符数（>=1）
    #   search_scan_units     int    2000    search 有界扫描单元上限（>=1）
    #   search_timeout_s      float  2.0     search 扫描超时（有限正数）
    #   read_scan_units       int    5000    read 有界扫描单元上限（>=1）
    #   read_timeout_s        float  5.0     read 扫描超时（有限正数）
    #
    # [skills].directories（列表；技能目录——目录显式，无向上扫描）
    # [skills].scan_depth（int；1=只扫第一层〔默认〕；0=不限〔递归〕；N=最多 N 层）
    #
    # [prompts]（内置提示词覆盖；可选）
    #   framework_prompt / tools_description / loop_messages /
    #   env_block / shell_notes / recommended_tools / inject_messages /
    #   memory_note_template / instructions_template /
    #   reminder_templates / subagent_system_template / title_prompt
    #   （global_rules 0.46 起经 workspace context user 通道注入；不再是 system section）
    #   （0.45.9：全局 summary_prompt 已删除——摘要模板唯一真源
    #     [model_calls.summarize].prompt_user；智能体级用 [model_calls] section 覆盖）
    #   （D2 2026-10-16：`inject_messages` = 用户通道注入文案表——键集单源
    #     `core.inject_texts.INJECT_MESSAGE_KEYS`；示例见 deeparche.example.toml）
    # ────────────────────────────────────────────────────────────────
    "cost": {
        "presets": {},
    },
    "mcp": {
        "servers": [],
    },
    "skills": {
        "directories": [],
    },
    "goal": {
        # 2026-10-11（用户裁定 C）：默认值**走声明配置**（此前硬编码在 goal.py）；
        # 模型经工具可传**只能收紧**的值（≤ 这里的上限），放宽仍需用户命令面。
        # 2026-10-19（用户裁定）：取"更宽"档——max_rounds 0 = **不限**（与
        # max_turns=0 同风格）；上限为 0 的键不参与"只能收紧"校验（无上限可言）。
        "max_rounds": 0,
        "max_cost": 200.0,
        "max_no_progress": 20,
        "on_restart": "pause",
        # 续跑（会话内回合间自动）——2026-10-19 用户裁定：**改手动唤醒**
        # （此前 true：宽预算 + 自动续跑会自行推进；现由用户显式唤醒）
        "inject": True,              # 目标段投影开关（active/paused/done 统一）
        "auto_continue": False,      # 回合结束后自动续跑（active 且未越界时）
        "continue_interval_s": 4,    # 自动续跑的回合间隔（秒；0 = 不等待）
        # 注入里目标正文的最大**字数**（可配——避免固定值限制工具能力；
        # 注意每轮注入都会进 user 前缀，过大将持续占用 token）
        # 2026-10-19（用户裁定）：400 → 2000
        "inject_text_max": 2000,
    },
    "prompts": {
        # 内置提示词覆盖（可选；不配置则用各层默认值）——键清单见上方注释块
    },
    # 注意（2026-09-10）：旧 [safety] 节已废弃（权限重构——见 permissions.toml），
    # 内置默认不再携带该节——否则"废弃告警"会对空配置也误报。
}


# ============================================================
# 字段类型规格（typed env 单源）与解析结果 sidecar
# ============================================================
#: 主配置已知 typed 字段（点路径；`*` 优先匹配单段动态键，含点号动态键
#: 回退到多段匹配；`[]` 匹配列表下标）。
#: 仅用于 **env-origin** 字符串按目标类型解析（int/float/bool）；字面量不做
#: 类型转换（字面类型错误仍由下游 fail-visible）。loader 与 typed getter 共用。
CONFIG_FIELD_TYPES: dict[str, str] = {
    # [agent]
    "agent.max_turns": "int",
    "agent.max_parallel_tools": "int",
    "agent.doom_loop_warn_threshold": "int",
    "agent.doom_loop_force_end_threshold": "int",
    "agent.turn_notice_every": "int",
    "agent.max_turns_warn_ahead": "int",
    "agent.recycle_max_per_turn": "int",
    # [supervisor]
    "supervisor.timeout_s": "float",
    "supervisor.startup_grace_s": "float",
    "supervisor.max_restarts": "int",
    "supervisor.backoff_base_s": "float",
    # [subagent]
    "subagent.enabled": "bool",
    "subagent.max_depth": "int",
    "subagent.allow_model_change": "bool",
    "subagent.max_concurrent": "int",
    "subagent.max_total": "int",
    "subagent.wait_timeout": "float",
    "subagent.wait_timeout_ms": "int",
    "subagent.max_turns_max": "int",
    # [sandbox]
    "sandbox.timeout_s": "int",
    "sandbox.pids_limit": "int",
    # [skills]
    "skills.scan_depth": "int",
    # [compaction]
    "compaction.soft_ratio": "float",
    "compaction.hard_ratio": "float",
    "compaction.force_ratio": "float",
    "compaction.tail_tokens": "int",
    "compaction.tail_turns": "int",
    "compaction.pinned_user_recent": "int",
    "compaction.economy_min_tokens": "int",
    "compaction.pinned_user_tokens": "int",
    "compaction.pinned_window_frac": "float",
    "compaction.tail_window_frac": "float",
    "compaction.max_consecutive_compactions": "int",
    "compaction.no_response_timeout_s": "float",
    # [display]
    "display.verbose": "bool",
    "display.history_max": "int",
    "display.input_history_max": "int",
    "display.input_history_max_bytes": "int",
    "display.input_history_lock_timeout": "float",
    "display.event_page_size": "int",
    "display.event_page_cache_pages": "int",
    # [input.attachments]
    "input.attachments.enabled": "bool",
    "input.attachments.auto_cleanup": "bool",
    "input.attachments.max_bytes_per_file": "int",
    "input.attachments.max_files_per_turn": "int",
    "input.attachments.max_bytes_per_session": "int",
    "input.attachments.orphan_ttl_seconds": "int",
    # [context.cleanup]
    "context.cleanup.enabled": "bool",
    "context.cleanup.auto_older_than_turns": "int",
    # [state_watch]
    "state_watch.max_subscriptions": "int",
    "state_watch.max_sessions": "int",
    "state_watch.poll_interval_s": "float",
    # [goal] / [tools.goal]
    "goal.max_rounds": "int",
    "goal.max_cost": "float",
    "goal.max_no_progress": "int",
    "goal.inject": "bool",
    "goal.auto_continue": "bool",
    "goal.continue_interval_s": "int",
    "goal.inject_text_max": "int",
    "tools.goal.max_rounds": "int",
    "tools.goal.max_cost": "float",
    "tools.goal.max_no_progress": "int",
    "tools.goal.inject": "bool",
    "tools.goal.auto_continue": "bool",
    "tools.goal.continue_interval_s": "int",
    "tools.goal.inject_text_max": "int",
    "tools.goal.audit_page_size": "int",
    # [snapshot]
    "snapshot.enabled": "bool",
    "snapshot.max_file_size": "int",
    "snapshot.max_files": "int",
    "snapshot.max_total_bytes": "int",
    "snapshot.stage_timeout_s": "int",
    "snapshot.gitignore": "bool",
    # [models.*]
    "models.*.thinking": "bool",
    "models.*.max_output_tokens": "int",
    "models.*.context_window": "int",
    "models.*.video_fps": "float",
    "models.*.temperature": "float",
    "models.*.top_p": "float",
    "models.*.frequency_penalty": "float",
    "models.*.presence_penalty": "float",
    # [model_calls.*]
    "model_calls.*.enabled": "bool",
    "model_calls.*.no_response_timeout_s": "float",
    "model_calls.*.max_tokens": "int",
    "model_calls.*.max_retries": "int",
    "model_calls.*.thinking": "bool",
    "model_calls.*.uncertain_band[]": "float",
    # [providers.*]
    "providers.*.timeout": "float",
    "providers.*.max_retries": "int",
    "providers.*.append_suffix": "bool",
    "providers.*.prompt_cache.breakpoints.system": "bool",
    # [providers.*.cache]
    "providers.*.cache.ttl_s": "float",
    "providers.*.cache.interval_s": "float",
    "providers.*.cache.interval_ratio": "float",
    "providers.*.cache.window_s": "float",
    "providers.*.cache.budget_ratio": "float",
    "providers.*.cache.min_recompute_savings": "float",
    "providers.*.cache.min_hit_ratio": "float",
    "providers.*.cache.max_pings": "int",
    "providers.*.cache.max_ping_output_tokens": "int",
    "providers.*.cache.min_interval_s": "float",
    # [cache]
    "cache.ttl_s": "float",
    "cache.interval_s": "float",
    "cache.interval_ratio": "float",
    "cache.window_s": "float",
    "cache.budget_ratio": "float",
    "cache.min_recompute_savings": "float",
    "cache.min_hit_ratio": "float",
    "cache.max_pings": "int",
    "cache.max_ping_output_tokens": "int",
    "cache.min_interval_s": "float",
    # [cost.presets.*]
    "cost.presets.*.input_price": "float",
    "cost.presets.*.output_price": "float",
    "cost.presets.*.reasoning_price": "float",
    "cost.presets.*.cache_read_price": "float",
    "cost.presets.*.cache_write_price": "float",
    "cost.presets.*.overrides[].input_price": "float",
    "cost.presets.*.overrides[].output_price": "float",
    "cost.presets.*.overrides[].reasoning_price": "float",
    "cost.presets.*.overrides[].cache_read_price": "float",
    "cost.presets.*.overrides[].cache_write_price": "float",
    "cost.presets.*.overrides[].when.ctx_over": "int",
    "cost.presets.*.overrides[].when.days[]": "int",
    # [mcp]
    "mcp.auto_reconnect": "bool",
    "mcp.reconnect_backoff_max": "float",
    "mcp.lazy_threshold": "int",
    # [tools]
    "tools.default_async": "bool",
    "tools.result_truncate_limit": "int",
    "tools.change_log_max": "int",
    "tools.product_packs": "bool",
    "tools.hot_reload_interval": "float",
    # [tools.file]
    "tools.file.read_default_lines": "int",
    "tools.file.read_footer_reserve": "int",
    "tools.file.grep_max_results": "int",
    "tools.file.grep_file_max_bytes": "int",
    "tools.file.grep_line_max_chars": "int",
    "tools.file.glob_max_results": "int",
    # [tools.webfetch]
    "tools.webfetch.timeout_s": "float",
    "tools.webfetch.max_bytes": "int",
    "tools.webfetch.hard_max_bytes": "int",
    "tools.webfetch.max_chars": "int",
    "tools.webfetch.max_redirects": "int",
    "tools.webfetch.max_body_bytes": "int",
    "tools.webfetch.block_private_addresses": "bool",
    # [tools.websearch]
    "tools.websearch.timeout_s": "float",
    "tools.websearch.max_bytes": "int",
    "tools.websearch.max_results": "int",
    "tools.websearch.max_chars": "int",
    "tools.websearch.snippet_chars": "int",
    # [tools.shell]
    "tools.shell.default_timeout_s": "float",
    "tools.shell.error_detail_chars": "int",
    # [tools.media]
    "tools.media.media_max_base64_mb": "int",
    # [tools.repo_map]
    "tools.repo_map.no_ignore": "bool",
    "tools.repo_map.token_budget": "int",
    "tools.repo_map.max_files": "int",
    "tools.repo_map.max_file_bytes": "int",
    # [tools.skill]
    "tools.skill.file_list_max": "int",
    "tools.skill.name_list_max": "int",
    # [tools.mcp]
    "tools.mcp.list_page_size": "int",
    "tools.mcp.lazy_threshold": "int",
    # [tools.persistent]
    "tools.persistent.max_tokens": "int",
    "tools.persistent.total_max_tokens": "int",
    # [tools.subagent]
    "tools.subagent.session_limit": "int",
    "tools.subagent.list_limit": "int",
    # [tools.model_info]
    "tools.model_info.page_size": "int",
    # [tools.todo]
    "tools.todo.list_limit": "int",
    # [tools.memory]
    "tools.memory.search_limit": "int",
    "tools.memory.snippet_chars": "int",
    "tools.memory.file_max_bytes": "int",
    "tools.memory.footer_reserve": "int",
    # [tools.session_view]
    "tools.session_view.scope": "str",
    "tools.session_view.list_limit": "int",
    "tools.session_view.max_list_limit": "int",
    "tools.session_view.read_limit": "int",
    "tools.session_view.max_read_limit": "int",
    "tools.session_view.search_limit": "int",
    "tools.session_view.max_search_limit": "int",
    "tools.session_view.max_chars": "int",
    "tools.session_view.max_chars_limit": "int",
    "tools.session_view.max_around": "int",
    "tools.session_view.search_snippet_chars": "int",
    "tools.session_view.search_scan_units": "int",
    "tools.session_view.search_timeout_s": "float",
    "tools.session_view.read_scan_units": "int",
    "tools.session_view.read_timeout_s": "float",
    # [tools.code_index]
    "tools.code_index.top_k": "int",
    "tools.code_index.batch": "int",
    "tools.code_index.chunk_lines": "int",
    "tools.code_index.chunk_overlap": "int",
    "tools.code_index.max_file_bytes": "int",
    "tools.code_index.max_chunks": "int",
    "tools.code_index.dimension": "int",
    "tools.code_index.timeout_s": "float",
    "tools.code_index.lock_timeout_s": "float",
    "tools.code_index.min_score": "float",
    # [tools.feishu_notify]
    "tools.feishu_notify.timeout_s": "float",
    "tools.feishu_notify.max_chars": "int",
    "tools.feishu_notify.max_file_bytes": "int",
    "tools.feishu_notify.max_image_bytes": "int",
    "tools.feishu_notify.max_opus_bytes": "int",
    "tools.feishu_notify.max_video_bytes": "int",
    "tools.feishu_notify.targets.*.enabled": "bool",
    # [[mcp.servers]]
    "mcp.servers[].timeout": "float",
    "mcp.servers[].tool_timeout": "float",
}

#: 各配置面 typed 规格（同一单源；由对应 loader 传入 resolve_env_tree）。
PERMISSION_FIELD_TYPES: dict[str, str] = {
    "approval.tool_confirmation": "bool",
    "approval.command_confirmation": "bool",
}
WORKSPACE_FIELD_TYPES: dict[str, str] = {"pinned": "bool"}
STATE_WATCH_FIELD_TYPES: dict[str, str] = {
    "state_watch.max_subscriptions": "int",
    "state_watch.max_sessions": "int",
    "state_watch.poll_interval_s": "float",
}
MANIFEST_FIELD_TYPES: dict[str, str] = {
    "tool.enabled": "bool",
    "tool.prefix": "bool",
    "agent.enabled": "bool",
    "channel.enabled": "bool",
    "agent.max_turns": "int",
    "agent.persistent": "bool",
    "agent.temperature": "float",
    "agent.top_p": "float",
    "agent.frequency_penalty": "float",
    "agent.presence_penalty": "float",
    "channel.capabilities.text": "bool",
    "channel.capabilities.image": "bool",
    "channel.capabilities.stream": "bool",
    "channel.capabilities.approval_modal": "bool",
    "channel.capabilities.queue_edit": "bool",
    "channel.capabilities.tool_select": "bool",
    "channel.capabilities.session_switch": "bool",
    "model_calls.*.enabled": "bool",
    "model_calls.*.no_response_timeout_s": "float",
    "model_calls.*.max_tokens": "int",
    "model_calls.*.max_retries": "int",
    "model_calls.*.thinking": "bool",
    "model_calls.*.uncertain_band[]": "float",
    "mcp.servers[].timeout": "float",
    "mcp.servers[].tool_timeout": "float",
}


class ResolvedConfig(dict):
    """解析后的配置（dict 兼容 + provenance sidecar）。

    `provenance` 只挂在属性上，**不进入 data 的键/值**；`dict(cfg)` / `copy()`
    会丢弃 provenance（写回/序列化边界显式丢弃）。`source_layer` 为
    local/user/none。
    """

    def __init__(self, data: dict, *,
                 provenance: dict | None = None,
                 source_layer: str = "none") -> None:
        super().__init__(data)
        self.provenance: dict = dict(provenance or {})
        self.source_layer = str(source_layer)


def _leaf_paths(node: object, path: str = "") -> set[str]:
    """收集配置树叶子/空容器路径（与 resolve_env_tree 的 path 约定一致）。"""
    out: set[str] = set()
    if isinstance(node, dict):
        if not node:
            out.add(path)
        for key, val in node.items():
            child = f"{path}.{key}" if path else str(key)
            out |= _leaf_paths(val, child)
    elif isinstance(node, list):
        if not node:
            out.add(path)
        for i, val in enumerate(node):
            out |= _leaf_paths(val, f"{path}[{i}]")
    else:
        out.add(path)
    return out


def resolve_config_data(raw: dict, *, env=None, missing: str = "warn",
                        source_layer: str = "none", where: str = "配置",
                        typed: dict[str, str] | None = None,
                        skip_keys: frozenset[str] = frozenset({"headers"})
                        ) -> ResolvedConfig:
    """统一 runtime 配置解析 helper（所有配置面共用同一 env resolver）。"""
    from deeparche.orch.providers import resolve_env_tree
    provenance: dict = {}
    resolved = resolve_env_tree(
        raw, where=where, env=env, missing=missing, provenance=provenance,
        typed=typed, skip_keys=skip_keys)
    data = resolved if isinstance(resolved, dict) else dict(raw)
    return ResolvedConfig(data, provenance=provenance,
                          source_layer=source_layer)


# ============================================================
# 会话级配置：解析（toml 层）与合并（智能体预设 / 显式覆盖）
# ============================================================
#
# 取值优先级（低 → 高；2026-09-13 用户批准）：
#   域默认（域代码） ← toml 四层（load_config） ← 智能体预设 ← 显式覆盖
# 规则：
# - **节内读取**（不使用 flatten_config——跨节同名键会互相覆盖）；
# - 解析/校验**单点**（唯一入口）；非法值 → ValueError（CLI/服务面同一文案）；
# - 只解析会话级键；[models.*]/[providers.*]/[tools] 等由各自域解析器负责。


@dataclass(frozen=True)
class SessionConfig:
    """会话级配置（toml 层解析结果；域默认兜底）。"""

    max_turns: int = 0
    # 并行工具执行线程数（2026-10-16 A2⑥——默认值单源 = 内核常量；
    # 校验 >= 1：0/负数会让 ThreadPoolExecutor 直接抛 —— 配置期可见报错）
    max_parallel_tools: int = DEFAULT_MAX_PARALLEL_TOOLS
    doom_loop_warn_threshold: int = 3
    doom_loop_force_end_threshold: int = 10
    turn_notice_every: int = 100
    max_turns_warn_ahead: int = 2
    # 崩溃回收每回合上限（2026-09-14）：None = 内核默认（2）；0 = 禁用
    recycle_max_per_turn: int | None = None
    compact_soft: float = DEFAULT_SOFT_RATIO
    compact_hard: float = DEFAULT_HARD_RATIO
    compact_force: float = DEFAULT_FORCE_RATIO
    compact_tail: int = DEFAULT_TAIL_TOKENS
    compact_tail_turns: int = DEFAULT_TAIL_TURNS
    # 2026-11-01 压缩后用户历史策略
    compact_pinned_user_policy: str = DEFAULT_PINNED_USER_POLICY
    compact_pinned_user_recent: int = DEFAULT_PINNED_USER_RECENT
    # 2026-10-16（审计）：四项此前硬编码在 CompactionPolicy 内、不可配；
    # 默认值单源 = `core/compaction.py` 的 `DEFAULT_*` 常量
    compact_economy_min_tokens: int = DEFAULT_ECONOMY_MIN_TOKENS
    compact_pinned_user_tokens: int = DEFAULT_PINNED_USER_TOKENS
    compact_pinned_window_frac: float = DEFAULT_PINNED_WINDOW_FRAC
    compact_tail_window_frac: float = DEFAULT_TAIL_WINDOW_FRAC
    # 2026-10-19（用户裁定）：防抖上限提配置面——0 = 不限（默认）
    compact_max_consecutive_compactions: int = DEFAULT_MAX_CONSECUTIVE_COMPACTIONS
    # 0.44.4 CMP-2B：摘要供应商无响应/挂起 inactivity（默认 180；⚠ 0 非法）
    compact_no_response_timeout_s: float = DEFAULT_NO_RESPONSE_TIMEOUT_S
    display_verbose: bool = False
    display_history_max: int = 50
    # 输入历史（workspace-scoped；独立于 history_max——后者是 /t 输出历史）
    display_input_history_max: int = 200
    display_input_history_max_bytes: int = 1048576
    # 跨进程锁有界等待（默认/范围单源 = product/orch/input_history 常量）
    display_input_history_lock_timeout: float = \
        DEFAULT_INPUT_HISTORY_LOCK_TIMEOUT
    # 展示页默认大小/缓存页数（2026-11-19 配置透传）——默认值单源：
    # 页面大小 = core/event_window.DEFAULT_PAGE_LIMIT；
    # 缓存页数 = product/orch/transcript_view.DEFAULT_EVENT_PAGE_CACHE_PAGES。
    display_event_page_size: int = DEFAULT_PAGE_LIMIT
    display_event_page_cache_pages: int = DEFAULT_EVENT_PAGE_CACHE_PAGES
    # 命令展示可见性（产品展示投影；2026-12-01 OUT-000566）——
    # 只影响面向用户的展示数据，不影响 EventLog/审计/模型上下文。
    command_visibility: CommandVisibilityPolicy = field(
        default_factory=CommandVisibilityPolicy)
    agent_provider: str = ""
    # [context.cleanup]（PLAN-000073）——core 侧由 CleanupSettings 承载；
    # 本处只保存产品层解析结果，装配层显式构造 CleanupSettings。
    cleanup_enabled: bool = True
    # 手动白名单默认 = 能力全集（core CATEGORIES）；auto 仍仅 media。
    cleanup_manual_categories: tuple[str, ...] = CLEANUP_CATEGORIES
    cleanup_auto_mode: str = "on_413"
    cleanup_auto_categories: tuple[str, ...] = ("media",)
    cleanup_auto_older_than_turns: int = 12


@dataclass(frozen=True)
class SupervisorSettings:
    """`[supervisor]` 调参（CLI `--supervise` 模式的唯一配置来源）。"""

    timeout_s: float = 60.0
    startup_grace_s: float = 120.0
    max_restarts: int = 2
    backoff_base_s: float = 0.5


@dataclass(frozen=True)
class InputAttachmentConfig:
    """`[input.attachments]` 对话输入附件配置（默认值单源）。

    0 = 不设硬上限 / 永不自动清理；数值默认值只在这里声明，服务代码不得
    再内联大小/数量/TTL 魔法数字。
    """

    enabled: bool = True
    auto_cleanup: bool = False
    max_bytes_per_file: int = 0
    max_files_per_turn: int = 0
    max_bytes_per_session: int = 0
    orphan_ttl_seconds: int = 0
    allowed_exts: tuple[str, ...] = ()


@dataclass(frozen=True)
class SessionOverrides:
    """显式覆盖层（None = 未指定）——CLI 参数 / 服务端参数。

    与 SessionConfig 同名子集；`resolve_effective_session` 中在智能体预设
    之后应用（优先级最高）。
    """

    max_turns: int | None = None
    max_parallel_tools: int | None = None
    compact_soft: float | None = None
    compact_hard: float | None = None
    compact_force: float | None = None
    compact_tail: int | None = None
    compact_tail_turns: int | None = None


def _section(toml_config: dict | None, name: str) -> dict:
    """取配置节（缺失/None → {}；非键值表 → 明确报错）。"""
    cfg = toml_config or {}
    value = cfg.get(name)
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError(f"[{name}] 节必须是键值表，实际 {type(value).__name__}")
    return value


def _int_value(section: dict, key: str, where: str, default: int,
               *, minimum: int | None = None) -> int:
    """读取整数配置（缺失 → default；类型/范围错误 → ValueError）。"""
    raw = section.get(key)
    if raw is None:
        return default
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise ValueError(f"{where}.{key} 期望整数，实际 {type(raw).__name__}: {raw!r}")
    if minimum is not None and raw < minimum:
        raise ValueError(f"{where}.{key} 必须 >= {minimum}，实际 {raw}")
    return raw


def _float_value(section: dict, key: str, where: str, default: float) -> float:
    """读取浮点配置（缺失 → default；类型错误 → ValueError）。"""
    raw = section.get(key)
    if raw is None:
        return default
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise ValueError(f"{where}.{key} 期望数值，实际 {type(raw).__name__}: {raw!r}")
    return float(raw)


def _bool_value(section: dict, key: str, where: str, default: bool) -> bool:
    """读取布尔配置（缺失 → default；类型错误 → ValueError）。"""
    raw = section.get(key)
    if raw is None:
        return default
    if not isinstance(raw, bool):
        raise ValueError(f"{where}.{key} 期望布尔值（true/false），实际 {type(raw).__name__}: {raw!r}")
    return raw


def _str_value(section: dict, key: str, where: str, default: str) -> str:
    """读取字符串配置（缺失 → default；类型错误 → ValueError）。"""
    raw = section.get(key)
    if raw is None:
        return default
    if not isinstance(raw, str):
        raise ValueError(f"{where}.{key} 期望字符串，实际 {type(raw).__name__}: {raw!r}")
    return raw


def _str_list_value(section: dict, key: str, where: str,
                    default: tuple[str, ...]) -> tuple[str, ...]:
    """读取字符串数组配置（缺失 → default；去重、保序）。"""
    raw = section.get(key)
    if raw is None:
        return default
    if not isinstance(raw, list) or not all(isinstance(x, str) for x in raw):
        raise ValueError(
            f"{where}.{key} 期望字符串数组，实际 {type(raw).__name__}: {raw!r}")
    out: list[str] = []
    for item in raw:
        text = str(item).strip()
        if text and text not in out:
            out.append(text)
    return tuple(out)


def _validate_session(session: SessionConfig) -> SessionConfig:
    """会话配置范围校验（解析与覆盖合并后统一校验）。"""
    if session.max_turns < 0:
        raise ValueError(f"[agent].max_turns 必须 >= 0（0 = 不限制），实际 {session.max_turns}")
    if session.max_parallel_tools < 1:
        # 2026-10-16 A2⑥：新增配置面的校验（非法值**可见报错**——不静默回退；
        # 0/负数在 ThreadPoolExecutor 处才炸会掩盖"配置写错"这一事实）
        raise ValueError(
            "[agent].max_parallel_tools 必须 >= 1（并行工具线程数），"
            f"实际 {session.max_parallel_tools}")
    if (session.recycle_max_per_turn is not None
            and session.recycle_max_per_turn < 0):
        raise ValueError(
            "[agent].recycle_max_per_turn 必须 >= 0（0 = 禁用崩溃回收），"
            f"实际 {session.recycle_max_per_turn}")
    if not (0.0 < session.compact_soft < session.compact_hard
            < session.compact_force <= 1.0):
        raise ValueError(
            "[compaction] 比例需满足 0 < soft_ratio < hard_ratio < force_ratio ≤ 1"
            f"（实际 {session.compact_soft}/{session.compact_hard}/{session.compact_force}）")
    if session.compact_tail < 0:
        raise ValueError(
            "[compaction].tail_tokens 必须 >= 0（0 = 不追加额外 tail），"
            f"实际 {session.compact_tail}")
    if session.compact_tail_turns < 0:
        raise ValueError(
            "[compaction].tail_turns 必须 >= 0（0 = 仅保留在途回合 S），"
            f"实际 {session.compact_tail_turns}")
    # 2026-11-01：pinned user 策略校验（非法值可见报错，不静默回退）
    if session.compact_pinned_user_policy not in ("all", "recent", "none"):
        raise ValueError(
            "[compaction].pinned_user_policy 只能是 all/recent/none，"
            f"实际 {session.compact_pinned_user_policy!r}")
    if session.compact_pinned_user_policy == "recent":
        if session.compact_pinned_user_recent < 1:
            raise ValueError(
                "[compaction].pinned_user_recent 在 recent 策略下必须 >= 1，"
                f"实际 {session.compact_pinned_user_recent}")
    elif session.compact_pinned_user_recent != 0:
        raise ValueError(
            "[compaction].pinned_user_recent 在 all/none 策略下必须为 0，"
            f"实际 {session.compact_pinned_user_recent}")
    # 2026-10-16（审计提配置面）：新增四项的校验——非法值**可见报错**
    # （不静默回退默认：静默回退会让"配了但没生效"无从发现）
    if session.compact_economy_min_tokens < 0:
        raise ValueError(
            "[compaction].economy_min_tokens 必须 >= 0（0 = 任何可折叠量都"
            f"值得压缩），实际 {session.compact_economy_min_tokens}")
    if session.compact_pinned_user_tokens < 0:
        raise ValueError(
            "[compaction].pinned_user_tokens 必须 >= 0（0 = 不限），"
            f"实际 {session.compact_pinned_user_tokens}")
    if not (0.0 <= session.compact_pinned_window_frac <= 1.0):
        raise ValueError(
            "[compaction].pinned_window_frac 必须满足 0 ≤ 值 ≤ 1（0 = 不限），"
            f"实际 {session.compact_pinned_window_frac}")
    if not (0.0 < session.compact_tail_window_frac <= 1.0):
        raise ValueError(
            "[compaction].tail_window_frac 必须满足 0 < 值 ≤ 1（窗口占比），"
            f"实际 {session.compact_tail_window_frac}")
    if session.compact_max_consecutive_compactions < 0:
        raise ValueError(
            "[compaction].max_consecutive_compactions 必须 >= 0（0 = 不限防抖），"
            f"实际 {session.compact_max_consecutive_compactions}")
    if session.compact_no_response_timeout_s <= 0:
        raise ValueError(
            "[compaction].no_response_timeout_s 必须 > 0（秒；0 非法，非"
            f"「不限」），实际 {session.compact_no_response_timeout_s}")
    if session.display_history_max <= 0:
        raise ValueError(
            f"[display].history_max 必须 > 0，实际 {session.display_history_max}")
    # 输入历史上限（2026-12-06）：条数/字节各自独立；0/负数 fail-visible。
    if session.display_input_history_max <= 0:
        raise ValueError(
            "[display].input_history_max 必须 > 0，"
            f"实际 {session.display_input_history_max}")
    if session.display_input_history_max_bytes <= 0:
        raise ValueError(
            "[display].input_history_max_bytes 必须 > 0，"
            f"实际 {session.display_input_history_max_bytes}")
    # 跨进程锁有界等待（2026-12-07）：只接受有限浮点；范围与默认单源见
    # product/orch/input_history 常量——非法值 fail-visible，不静默回退。
    if not math.isfinite(session.display_input_history_lock_timeout) or not (
            MIN_INPUT_HISTORY_LOCK_TIMEOUT
            <= session.display_input_history_lock_timeout
            <= MAX_INPUT_HISTORY_LOCK_TIMEOUT):
        raise ValueError(
            "[display].input_history_lock_timeout 必须在 "
            f"{MIN_INPUT_HISTORY_LOCK_TIMEOUT}..{MAX_INPUT_HISTORY_LOCK_TIMEOUT}"
            f" 秒之间，实际 {session.display_input_history_lock_timeout}")
    # 展示页大小/缓存页数（2026-11-19）：0/负数/超上限 fail-visible，
    # 不解释为“全量”，也不静默夹取。
    if not 1 <= session.display_event_page_size <= MAX_PAGE_LIMIT:
        raise ValueError(
            "[display].event_page_size 必须在 "
            f"1..{MAX_PAGE_LIMIT}，实际 {session.display_event_page_size}"
            "（0 不代表全量）")
    if not 1 <= session.display_event_page_cache_pages <= MAX_EVENT_PAGE_CACHE_PAGES:
        raise ValueError(
            "[display].event_page_cache_pages 必须在 "
            f"1..{MAX_EVENT_PAGE_CACHE_PAGES}，"
            f"实际 {session.display_event_page_cache_pages}")
    # [context.cleanup]（PLAN-000073）：非法值可见报错，不静默回退。
    _cleanup_cats = set(CLEANUP_CATEGORIES)
    for key, cats in (
            ("manual_categories", session.cleanup_manual_categories),
            ("auto_categories", session.cleanup_auto_categories)):
        bad = sorted(set(cats) - _cleanup_cats)
        if bad:
            raise ValueError(
                f"[context.cleanup].{key} 只能包含 "
                f"{sorted(_cleanup_cats)}，实际多出 {bad}")
    if session.cleanup_auto_mode not in ("off", "on_413", "older_than_turns"):
        raise ValueError(
            "[context.cleanup].auto_mode 只能是 off/on_413/older_than_turns，"
            f"实际 {session.cleanup_auto_mode!r}")
    if session.cleanup_auto_older_than_turns < 0:
        raise ValueError(
            "[context.cleanup].auto_older_than_turns 必须 >= 0，"
            f"实际 {session.cleanup_auto_older_than_turns}")
    return session


def resolve_supervisor_settings(toml_config: dict | None) -> SupervisorSettings:
    """解析 `[supervisor]`（supervisor 调参唯一入口；非法值 fail-visible）。"""
    section = _section(toml_config, "supervisor")
    base = SupervisorSettings()
    settings = SupervisorSettings(
        timeout_s=_float_value(
            section, "timeout_s", "[supervisor]", base.timeout_s),
        startup_grace_s=_float_value(
            section, "startup_grace_s", "[supervisor]", base.startup_grace_s),
        max_restarts=_int_value(
            section, "max_restarts", "[supervisor]", base.max_restarts,
            minimum=0),
        backoff_base_s=_float_value(
            section, "backoff_base_s", "[supervisor]", base.backoff_base_s),
    )
    if not settings.timeout_s > 0:
        raise ValueError(
            f"[supervisor].timeout_s 必须 > 0，实际 {settings.timeout_s}")
    if not settings.startup_grace_s >= 0:
        raise ValueError(
            "[supervisor].startup_grace_s 必须 >= 0，"
            f"实际 {settings.startup_grace_s}")
    if not settings.backoff_base_s >= 0:
        raise ValueError(
            "[supervisor].backoff_base_s 必须 >= 0，"
            f"实际 {settings.backoff_base_s}")
    return settings


def resolve_session_config(toml_config: dict | None) -> SessionConfig:
    """toml 层解析（节内读取 + 域默认兜底 + 校验）——**唯一解析入口**。

    优先级最低两层：域默认 ← toml；智能体预设与显式覆盖见
    `resolve_effective_session`。

    Args:
        toml_config: load_config 产物（None/缺失节 → 域默认）

    Returns:
        SessionConfig

    Raises:
        ValueError: 类型或范围非法（文案含 节.键 与期望——CLI/服务面同源）
    """
    agent = _section(toml_config, "agent")
    compaction = _section(toml_config, "compaction")
    display = _section(toml_config, "display")
    context_cfg = _section(toml_config, "context")
    raw_cleanup = context_cfg.get("cleanup")
    if raw_cleanup is None:
        cleanup = {}
    elif not isinstance(raw_cleanup, dict):
        raise ValueError(
            "[context.cleanup] 必须是键值表，"
            f"实际 {type(raw_cleanup).__name__}")
    else:
        cleanup = raw_cleanup
    raw_commands = display.get("commands")
    if raw_commands is None:
        commands_cfg: dict = {}
    elif not isinstance(raw_commands, dict):
        raise ValueError(
            "[display.commands] 必须是键值表，"
            f"实际 {type(raw_commands).__name__}")
    else:
        commands_cfg = raw_commands
    raw_overrides = commands_cfg.get("overrides")
    if raw_overrides is None:
        overrides_cfg: dict = {}
    elif not isinstance(raw_overrides, dict):
        raise ValueError(
            "[display.commands].overrides 必须是键值表，"
            f"实际 {type(raw_overrides).__name__}")
    else:
        overrides_cfg = raw_overrides
    command_visibility = CommandVisibilityPolicy(
        default=commands_cfg.get("default", "both"),
        overrides=overrides_cfg)
    base = SessionConfig(
        max_turns=_int_value(agent, "max_turns", "[agent]", 0, minimum=0),
        # 并行工具线程数（2026-10-16 A2⑥——默认值单源 = 内核常量；minimum=1）
        max_parallel_tools=_int_value(
            agent, "max_parallel_tools", "[agent]",
            DEFAULT_MAX_PARALLEL_TOOLS, minimum=1),
        doom_loop_warn_threshold=_int_value(
            agent, "doom_loop_warn_threshold", "[agent]", 3, minimum=0),
        turn_notice_every=_int_value(
            agent, "turn_notice_every", "[agent]", 100, minimum=0),
        max_turns_warn_ahead=_int_value(
            agent, "max_turns_warn_ahead", "[agent]", 2, minimum=0),
        doom_loop_force_end_threshold=_int_value(
            agent, "doom_loop_force_end_threshold", "[agent]", 10, minimum=0),
        # 崩溃回收（2026-09-14）：缺省 None = 内核默认（2）；显式配置才覆盖
        # （0=禁用——错误直接终止本轮，与用户取消语义分离）
        recycle_max_per_turn=(
            None if agent.get("recycle_max_per_turn") is None
            else _int_value(agent, "recycle_max_per_turn", "[agent]", 0,
                            minimum=0)),
        compact_soft=_float_value(compaction, "soft_ratio", "[compaction]",
                                  DEFAULT_SOFT_RATIO),
        compact_hard=_float_value(compaction, "hard_ratio", "[compaction]",
                                  DEFAULT_HARD_RATIO),
        compact_force=_float_value(compaction, "force_ratio", "[compaction]",
                                   DEFAULT_FORCE_RATIO),
        compact_tail=_int_value(compaction, "tail_tokens", "[compaction]",
                                DEFAULT_TAIL_TOKENS, minimum=0),
        compact_tail_turns=_int_value(compaction, "tail_turns", "[compaction]",
                                      DEFAULT_TAIL_TURNS, minimum=0),
        # 2026-11-01：折叠区 user 保留策略
        compact_pinned_user_policy=_str_value(
            compaction, "pinned_user_policy", "[compaction]",
            DEFAULT_PINNED_USER_POLICY),
        compact_pinned_user_recent=_int_value(
            compaction, "pinned_user_recent", "[compaction]",
            DEFAULT_PINNED_USER_RECENT, minimum=0),
        # 2026-10-16（审计）：四项原硬编码的决策参数——默认值不变，只提配置面
        compact_economy_min_tokens=_int_value(
            compaction, "economy_min_tokens", "[compaction]",
            DEFAULT_ECONOMY_MIN_TOKENS, minimum=0),
        compact_pinned_user_tokens=_int_value(
            compaction, "pinned_user_tokens", "[compaction]",
            DEFAULT_PINNED_USER_TOKENS, minimum=0),
        compact_pinned_window_frac=_float_value(
            compaction, "pinned_window_frac", "[compaction]",
            DEFAULT_PINNED_WINDOW_FRAC),
        compact_tail_window_frac=_float_value(
            compaction, "tail_window_frac", "[compaction]",
            DEFAULT_TAIL_WINDOW_FRAC),
        # 2026-10-19（用户裁定）：防抖上限提配置面——0 = 不限（默认）
        compact_max_consecutive_compactions=_int_value(
            compaction, "max_consecutive_compactions", "[compaction]",
            DEFAULT_MAX_CONSECUTIVE_COMPACTIONS, minimum=0),
        # 0.44.4 CMP-2B：摘要供应商无响应/挂起 inactivity（默认 180）
        compact_no_response_timeout_s=_float_value(
            compaction, "no_response_timeout_s", "[compaction]",
            DEFAULT_NO_RESPONSE_TIMEOUT_S),
        display_verbose=_bool_value(display, "verbose", "[display]", False),
        display_history_max=_int_value(display, "history_max", "[display]", 50,
                                       minimum=1),
        display_input_history_max=_int_value(
            display, "input_history_max", "[display]", 200, minimum=1),
        display_input_history_max_bytes=_int_value(
            display, "input_history_max_bytes", "[display]", 1048576,
            minimum=1),
        display_input_history_lock_timeout=_float_value(
            display, "input_history_lock_timeout", "[display]",
            DEFAULT_INPUT_HISTORY_LOCK_TIMEOUT),
        display_event_page_size=_int_value(
            display, "event_page_size", "[display]", DEFAULT_PAGE_LIMIT,
            minimum=1),
        display_event_page_cache_pages=_int_value(
            display, "event_page_cache_pages", "[display]",
            DEFAULT_EVENT_PAGE_CACHE_PAGES, minimum=1),
        command_visibility=command_visibility,
        agent_provider=_str_value(agent, "provider", "[agent]", ""),
        cleanup_enabled=_bool_value(
            cleanup, "enabled", "[context.cleanup]", True),
        cleanup_manual_categories=_str_list_value(
            cleanup, "manual_categories", "[context.cleanup]",
            CLEANUP_CATEGORIES),
        cleanup_auto_mode=_str_value(
            cleanup, "auto_mode", "[context.cleanup]", "on_413"),
        cleanup_auto_categories=_str_list_value(
            cleanup, "auto_categories", "[context.cleanup]", ("media",)),
        cleanup_auto_older_than_turns=_int_value(
            cleanup, "auto_older_than_turns", "[context.cleanup]", 12,
            minimum=0),
    )
    return _validate_session(base)


def resolve_effective_session(
    toml_config: dict | None,
    *,
    overrides: SessionOverrides | None = None,
    preset: object | None = None,
) -> SessionConfig:
    """有效会话配置 = 域默认 ← toml ← 智能体预设 ← 显式覆盖（用户批准）。

    - 智能体预设：只取 `max_turns`（预设的其它字段由各自通道处理）；
    - 显式覆盖：`SessionOverrides` 中非 None 字段——最高优先级；
    - 合并后统一走 `_validate_session`（坏值在装配期即失败，不静默）。
    """
    session = resolve_session_config(toml_config)
    preset_turns = getattr(preset, "max_turns", None) if preset is not None else None
    if preset_turns is not None:
        session = _validate_session(replace(session, max_turns=preset_turns))
    if overrides is not None:
        changes = {name: value for name, value in vars(overrides).items()
                   if value is not None}
        if changes:
            session = _validate_session(replace(session, **changes))
    return session


def resolve_state_watch_config(toml_config: dict | None) -> "StateWatchConfig":
    """解析 `[state_watch]`（进程级 StateWatchHub 配置）——**唯一 TOML 入口**。

    默认值单源 = `product.harness.state_watch` 的具名常量；范围校验单点 =
    `StateWatchConfig.__post_init__`。本函数只负责按节取键并转交构造
    （缺省/类型错误在这里 fail-visible）。

    Raises:
        ValueError: 类型或范围非法（文案含 `[state_watch].<键>`）。
    """
    from deeparche.product.harness.state_watch import (
        DEFAULT_MAX_SESSIONS,
        DEFAULT_MAX_SUBSCRIPTIONS,
        DEFAULT_POLL_INTERVAL_S,
        StateWatchConfig,
    )

    section = _section(toml_config, "state_watch")
    return StateWatchConfig(
        max_subscriptions=_int_value(
            section, "max_subscriptions", "[state_watch]",
            DEFAULT_MAX_SUBSCRIPTIONS),
        max_sessions=_int_value(
            section, "max_sessions", "[state_watch]",
            DEFAULT_MAX_SESSIONS),
        poll_interval_s=_float_value(
            section, "poll_interval_s", "[state_watch]",
            DEFAULT_POLL_INTERVAL_S),
    )


def resolve_input_attachments_config(
        toml_config: dict | None) -> InputAttachmentConfig:
    """解析 `[input.attachments]`（默认值单源 + 非法值 fail-visible）。

    `0` 是明确的“不设硬上限/永不自动清理”语义，不是缺省猜测；负数、
    `auto_cleanup=true` 且 TTL=0、扩展名含路径分隔等非法配置都在这里
    直接报错（不静默回退）。
    """
    input_cfg = _section(toml_config, "input")
    attachments = _section(input_cfg, "attachments")
    base = InputAttachmentConfig()
    cfg = InputAttachmentConfig(
        enabled=_bool_value(
            attachments, "enabled", "[input.attachments]", base.enabled),
        auto_cleanup=_bool_value(
            attachments, "auto_cleanup", "[input.attachments]",
            base.auto_cleanup),
        max_bytes_per_file=_int_value(
            attachments, "max_bytes_per_file", "[input.attachments]",
            base.max_bytes_per_file, minimum=0),
        max_files_per_turn=_int_value(
            attachments, "max_files_per_turn", "[input.attachments]",
            base.max_files_per_turn, minimum=0),
        max_bytes_per_session=_int_value(
            attachments, "max_bytes_per_session", "[input.attachments]",
            base.max_bytes_per_session, minimum=0),
        orphan_ttl_seconds=_int_value(
            attachments, "orphan_ttl_seconds", "[input.attachments]",
            base.orphan_ttl_seconds, minimum=0),
        allowed_exts=_str_list_value(
            attachments, "allowed_exts", "[input.attachments]",
            base.allowed_exts),
    )
    if cfg.auto_cleanup and cfg.orphan_ttl_seconds <= 0:
        raise ValueError(
            "[input.attachments].auto_cleanup=true 时必须设置 "
            "orphan_ttl_seconds > 0（否则不会自动清理任何附件）")
    normalized: list[str] = []
    for item in cfg.allowed_exts:
        ext = str(item).strip().lower()
        if not ext.startswith("."):
            ext = f".{ext}"
        if ext in (".", "..") or "/" in ext or "\\" in ext or "\x00" in ext:
            raise ValueError(
                "[input.attachments].allowed_exts 只能包含扩展名（如 .txt），"
                f"实际 {item!r}")
        if ext not in normalized:
            normalized.append(ext)
    return replace(cfg, allowed_exts=tuple(normalized))


# ============================================================
# 层路径发现（产品约定）
# ============================================================

def user_config_dir() -> Path:
    """用户级配置目录（2026-08-15 v3——.deeparche 命名统一）。

    - Windows: %USERPROFILE%\\.deeparche\\
    - Linux/macOS: ~/.deeparche/

    v3 变更（用户决策）：弃用 XDG 风格 ~/.config/deeparche/（以及
    Windows %APPDATA%/deeparche/）——与项目本地级 ./.deeparche/ 命名
    统一（一个名字两种位置：本地 vs 全局——心智负担最低；kilo/claude
    等工具同风格）。**唯一位置 ~/.deeparche/**——旧路径（%APPDATA%/deeparche、
    ~/.config/deeparche）的兼容读取已于 0.8.0 审计 B4 删除。

    2026-08-14（生产就绪）：提取为公共函数——此前 find_user_config 与
    instructions.discover_instruction_files 各自硬编码目录（Windows 下
    toml 在 %APPDATA% 而 AGENTS.md 在 ~/.config——两个位置不一致，
    用户级指令静默不发现）。
    """
    return Path.home() / ".deeparche"


def config_filename() -> str:
    """toml 配置文件名（2026-08-15 F5——派生产品环境变量覆盖）。

    DACH_CONFIG_FILE 覆盖 toml 文件名（默认 deeparche.toml）——
    二次开发零改代码（启动脚本设环境变量即可）。
    """
    return os.environ.get("DACH_CONFIG_FILE", "deeparche.toml")


def local_config_dir_name() -> str:
    """本地级目录名（2026-08-15 F5——环境变量覆盖；默认 .deeparche）。

    只覆盖**配置发现**的本地层目录——数据目录（sessions/snapshot/
    memory）固定 .deeparche（与配置共享同一目录空间）。
    """
    return os.environ.get("DACH_LOCAL_DIR", ".deeparche")


# 同一工作区内的另两个配置文件（**判据、读取、写入共用**——"路径单一"：
# 不在别处再各拼一次这两个文件名的字面量）
PERMISSIONS_FILENAME = "permissions.toml"
ENV_FILENAME = ".env"


def local_config_path(work_dir: str = ".") -> Path | None:
    """本地级配置文件（./.deeparche/<文件名>——个人本地覆盖）——**发现**语义。

    2026-08-15（配置层级 v2）：用途 = 只在本地开发的个人覆盖
    （团队基线之上加个人密钥/模型偏好）——.deeparche/ 不入库
    （.gitignore 建议）。

    参数：
        work_dir: 工作目录

    返回：
        配置文件路径，未找到返回 None

    注意（2026-09-30 实测教训）：本函数是**发现**（文件不存在 → `None`）。
    **要写盘请用 `config_write_target()`**——把 `None` 当路径用会把内容写进
    名为 "None" 的文件（已在审批落盘实现中踩过并加守卫）。
    """
    candidate = Path(work_dir) / local_config_dir_name() / config_filename()
    return candidate if candidate.exists() else None



def resolve_work_dir(specified: str | os.PathLike[str] | None = None) -> str:
    """**work_dir 的单一解析入口**（2026-10-01——把"锁死"变成"可指定 + 默认不变"）。

    契约（唯一语义，所有展示面共用）：
    - `specified` 非空 ⇒ 归一化：`expanduser` + `resolve()`（绝对化、去掉 `..`、
      解析符号链接/junction）——**用户明确指定时**才做归一化；
    - `specified` 为空 ⇒ **`os.getcwd()` 原样返回**（与历史行为**逐字节一致** ✗ 不做 resolve）。

    为什么默认分支**故意不归一化**：Windows 上 `Path.resolve()` 会解析 junction
    （本仓 `.tmp/参考项目/*` 就是 junction）⇒ 默认值一旦被改写，配置发现
    （`local_config_path()`）与 checkpoint/session 目录
    就会指向另一个字符串 ⇒ 行为漂移。**归一化只用于"比较"**，用
    `deeparche.product.orch.workspaces.normalize_path()`（realpath + casefold）。

    为什么要有这个入口：此前 `work_dir` 由各面各自决定（CLI=`os.getcwd()`、
    DSH 桥接=写死仓库根）⇒ "谁说了算"没有契约、也没有统一落点。
    此后**构造期**（`ProductRuntime(work_dir=…)`）与**运行期**
    （`ProductRuntime.reload_workspace()`）都必须经此入口取值。

    参数：
        specified: 启动参数/宿主给定值（`--work-dir`、宿主会话 cwd）；空 = 默认

    返回：
        生效的 work_dir 字符串（**未做比较用归一化**，保证默认分支逐字节不变）
    """
    if specified is None or str(specified).strip() == "":
        return os.getcwd()
    return str(Path(str(specified)).expanduser().resolve())


class StartupWorkDirError(ValueError):
    """启动工作目录解析失败（CLI 可见拒绝；不静默回退）。"""


@dataclass(frozen=True)
class StartupWorkDir:
    """启动工作目录解析结果（`work_dir` + 来源诊断）。

    `source` 取值：`cli`（显式 --work-dir）/ `default-local` / `default-user`
    （当前生效配置源中的 `[workspace].default`）/ `cwd`（无 default，保持 cwd）。
    """

    work_dir: str
    source: str


def _resolve_configured_default(cwd: str) -> tuple[str, str] | None:
    """读取当前生效配置源的 `[workspace].default`（无则返回 None）。

    统一走 `load_config(cwd, env=effective, missing="ignore")`：
    - 只用 `resolve_config_source(cwd)` 定位当前 source（local 遮蔽 user，
      不跨层双读、不直接 `find_user_config`、不 raw TOML 旁路）；
    - `effective` = 当前 source `.env` 覆盖 `os.environ`（纯读取，不写
      `os.environ`、不调用 `load_env`）；
    - `missing="ignore"`：无关字段的缺失变量不告警、不阻断 default 解析；
    - default 支持 `${VAR}`（env 解析后仍须是绝对路径字符串）。
    """
    from deeparche.product.orch.env import effective_env
    from deeparche.product.orch.workspaces import WORKSPACE_DEFAULT_KEY

    src = resolve_config_source(cwd)
    if src.layer not in ("local", "user"):
        return None
    config_path = src.config_path
    if config_path is None or not config_path.is_file():
        return None
    env = effective_env(cwd)
    cfg = load_config(cwd, env=env, missing="ignore")
    workspace = _section(cfg, "workspace")
    raw = workspace.get(WORKSPACE_DEFAULT_KEY)
    if raw is None:
        return None
    if not isinstance(raw, str) or not raw.strip():
        raise StartupWorkDirError(
            "[workspace].default 必须是非空绝对路径字符串，"
            f"实际 {type(raw).__name__}: {raw!r}")
    if "\x00" in raw:
        raise StartupWorkDirError("[workspace].default 含非法 NUL 字符")
    if not Path(raw).is_absolute():
        raise StartupWorkDirError(
            f"[workspace].default 必须是绝对路径（不是 alias/相对路径）：{raw!r}")
    try:
        normalized = resolve_work_dir(raw)
    except (OSError, ValueError) as exc:
        raise StartupWorkDirError(
            f"[workspace].default 路径无效：{raw!r}（{exc}）") from exc
    target = Path(normalized)
    if not target.exists():
        raise StartupWorkDirError(
            f"[workspace].default 指向的目录不存在：{raw}")
    if not target.is_dir():
        raise StartupWorkDirError(
            f"[workspace].default 不是目录：{raw}")
    return normalized, f"default-{src.layer}"


def resolve_startup_work_dir(
        explicit: str | os.PathLike[str] | None = None) -> StartupWorkDir:
    """CLI 启动工作目录解析（**唯一启动优先级入口**）。

    优先级：显式 `--work-dir` > 当前 source 的 `[workspace].default` > cwd。
    - `explicit is not None`：显式存在即走 `cli`，**不读取** cwd default 配置；
      显式空/空白是错误（不 fallthrough）；
    - `explicit is None`：读当前 source 的 default（绝对路径、存在且为目录，
      无效/缺失 fail-visible）；无 default 时返回 `resolve_work_dir(None)`
      原样 cwd（与历史逐字节一致）。
    - `resolve_work_dir(None)` / `ProductRuntime(work_dir=None)` 的 cwd 契约
      不受本函数影响：本函数只在 CLI 启动层被显式调用。
    """
    if explicit is not None:
        try:
            raw = os.fspath(explicit)
        except TypeError as exc:
            raise StartupWorkDirError(
                "--work-dir 必须是路径字符串，"
                f"实际 {type(explicit).__name__}") from exc
        if not isinstance(raw, str) or not raw.strip():
            raise StartupWorkDirError(
                "--work-dir 不能为空（显式空值不回落默认工作区）")
        return StartupWorkDir(resolve_work_dir(raw), "cli")
    cwd = resolve_work_dir(None)
    configured = _resolve_configured_default(cwd)
    if configured is not None:
        return StartupWorkDir(configured[0], configured[1])
    return StartupWorkDir(cwd, "cwd")


def find_user_config() -> Path | None:
    """查找用户级配置文件（唯一位置：~/.deeparche/deeparche.toml）。

    历史：%APPDATA%/deeparche、~/.config/deeparche 的兼容读取已于 0.8.0 审计 B4
    删除（开发期不写旧版本兼容代码）。当前唯一位置 ~/.deeparche/。

    返回：
        配置文件路径，未找到返回 None
    """
    candidate = user_config_dir() / config_filename()
    return candidate if candidate.exists() else None


def load_state_watch_config() -> "StateWatchConfig":
    """加载进程级 StateWatchHub 配置（**只读用户级**配置文件）。

    为什么不用 `load_config(work_dir)`：Hub 是进程级、可覆盖多个 work_dir，
    把 work_dir 本地配置当进程级限制的第二真源会让"同一进程不同工作区"
    各自写出不同上限。因此 `[state_watch]` 只认用户级
    `~/.deeparche/deeparche.toml`；本地级同名节不生效。

    统一 env resolver：用户级配置目录 `.env` 覆盖 `os.environ`（纯读取，
    不写 os.environ），typed 字段按 `STATE_WATCH_FIELD_TYPES` 解析。
    """
    from deeparche.product.orch.env import effective_env_for_source_dir
    path = find_user_config()
    toml_config = load_toml(path) if path is not None else {}
    env = effective_env_for_source_dir(user_config_dir())
    resolved = resolve_config_data(
        toml_config, env=env, missing="warn", source_layer="user",
        where="配置", typed=STATE_WATCH_FIELD_TYPES)
    return resolve_state_watch_config(resolved)


@dataclass(frozen=True)
class ConfigSource:
    """生效的配置来源（**两级 · 来源唯一**——2026-10-03 用户裁决）。

    用户裁决原话：*"从哪里读取 deeparche.toml，那个地方就是其他配置读写的地方；
    我们不做合并、没有覆盖——按优先级加载，发现高优先级的加载后就不加载后续
    低优先级，而不是合并这种难以控制的设计。"*

    `dir` 是该层的**配置目录**（`deeparche.toml` / `permissions.toml` / `.env`
    同址）——读与写的落点都由它派生，不再各自拼路径。
    """

    layer: str            # "local" | "user" | "none"
    dir: Path | None      # 该层配置目录（none ⇒ None）
    label: str            # 展示用（本地级/用户级/内置默认）

    @property
    def files(self) -> tuple[Path, ...]:
        """该层的配置文件三元组（判据与读写共用同一份清单）。"""
        return () if self.dir is None else layer_config_files(Path(self.dir))

    @property
    def config_path(self) -> Path | None:
        """该层 `deeparche.toml` 路径（**可能尚不存在**——写目标即用它）。"""
        return None if self.dir is None else Path(self.dir) / config_filename()


def layer_config_files(directory: Path) -> tuple[Path, Path, Path]:
    """某层配置目录的三个配置文件（`deeparche.toml` / `permissions.toml` / `.env`）。

    **单源**：来源判定、读取、写入三处都不得再各自拼这三个名字。
    """
    return (directory / config_filename(),
            directory / PERMISSIONS_FILENAME,
            directory / ENV_FILENAME)


class BootstrapTargetError(ValueError):
    """bootstrap 目标不可用（CLI 可见拒绝；不静默回退）。"""


@dataclass(frozen=True)
class BootstrapTarget:
    """`config init|auth` 共用的写入目标。

    目标层与读写来源必须一致：有现有来源时只能写该层；无来源时才允许
    显式选择（或交互选择）创建层。
    """

    layer: str                     # "local" | "user"
    directory: Path                # 该层配置目录（toml/permissions/.env 同址）
    toml_path: Path
    permissions_path: Path
    env_path: Path
    notice: str = ""               # 例如"用户级被遮蔽"

    @property
    def label(self) -> str:
        return "本地级" if self.layer == "local" else "用户级"


def _bootstrap_confirm_shadow(local_dir: Path, user_dir: Path) -> bool:
    """交互确认 local 层会遮蔽 user；仅 init local 的显式选择路径可达。"""
    print(f"创建 {local_dir} 会使 local 成为来源并遮蔽 user：{user_dir}")
    try:
        answer = input("是否创建？[y/N]: ").strip().lower()
    except (KeyboardInterrupt, EOFError) as exc:
        raise BootstrapTargetError("已取消配置层创建") from exc
    return answer in ("y", "yes")


def _bootstrap_ask_target() -> str:
    """交互询问配置层（仅"两级都不存在"时可达）。"""
    print("未找到配置，请选择配置层：")
    print("  [1] local  项目本地级 ./.deeparche/（默认·安全）")
    print("  [2] user   用户全局级 ~/.deeparche/（本机通用）")
    try:
        choice = input("选择 [1/2]（回车 = 1）: ").strip() or "1"
    except (KeyboardInterrupt, EOFError) as exc:
        raise BootstrapTargetError("已取消配置层选择") from exc
    target = {"1": "local", "2": "user"}.get(choice)
    if target is None:
        raise BootstrapTargetError(f"无效选择 {choice!r}（可选 local|user）")
    return target


def resolve_bootstrap_target(work_dir: str = ".", target: str | None = None, *,
                             interactive: bool | None = None,
                             intent: str = "init",
                             allow_shadow: bool = False) -> BootstrapTarget:
    """解析 `config init|auth` 的写入层（**唯一解析点**）。

    语义（2026-11-26 F25A）：

    - 显式 `--target`：有现有来源时必须与来源同层，否则可见拒绝；
    - 未显式：只有 local/user 存在时自动选该层；两层都有 ⇒ local（来源唯一，
      提示 user 被遮蔽）；都不存在 ⇒ 交互询问，非交互报错；
    - `init` 可创建层；`auth` 不创建层，目标层不存在时先 `config init`；
    - 写入与读取必须同层——不允许"user 是唯一来源却写 local"。
    """
    if target not in (None, "local", "user"):
        raise BootstrapTargetError(
            f"未知目标 {target!r}（可选 local|user）")
    if intent not in ("init", "auth"):
        raise BootstrapTargetError(f"未知 bootstrap 意图 {intent!r}")
    if allow_shadow and not (intent == "init" and target == "local"):
        raise BootstrapTargetError(
            "--allow-shadow 只在 config init --target local 时有效")

    local_dir = Path(work_dir) / local_config_dir_name()
    user_dir = user_config_dir()
    local_has = _has_config(local_dir)
    user_has = _has_config(user_dir)
    active = "local" if local_has else ("user" if user_has else None)
    notice = ""

    if intent == "auth" and not local_has and not user_has:
        layer_hint = target if target in ("local", "user") else "local|user"
        raise BootstrapTargetError(
            "当前没有配置；auth 不创建配置层，请先运行："
            f" deeparche config init --target {layer_hint}")

    if target is not None:
        if (intent == "auth" and target == "local"
                and not local_has and active == "user"):
            raise BootstrapTargetError(
                "local 配置层不存在；auth 不创建配置层。请使用 --target user，"
                "或先运行： deeparche config init --target local --allow-shadow")
        if active is not None and target != active:
            if (intent == "init" and target == "local"
                    and active == "user" and not local_has):
                is_interactive = (sys.stdin.isatty() if interactive is None
                                  else interactive)
                if not allow_shadow:
                    if not is_interactive:
                        raise BootstrapTargetError(
                            f"用户级 {user_dir} 是当前唯一来源；创建 "
                            f"{local_dir} 会遮蔽用户级。非交互环境必须显式加 "
                            "--allow-shadow。")
                    if not _bootstrap_confirm_shadow(local_dir, user_dir):
                        raise BootstrapTargetError(
                            "已取消：未创建 local 配置层（用户级来源保持不变）")
                notice = (f"将创建本地级 {local_dir}；用户级 {user_dir} "
                          "将被遮蔽（来源唯一：local 优先）。")
            elif active == "local":
                raise BootstrapTargetError(
                    f"目标层 {target} 会被现有本地级 {local_dir} 遮蔽；"
                    f"写入必须与读取同层，请使用 --target local。")
            else:
                raise BootstrapTargetError(
                    f"目标层 {target} 与当前来源不一致：用户级 {user_dir} 是唯一来源；"
                    f"写入必须与读取同层，请使用 --target user。")
        chosen = target
    elif local_has and user_has:
        chosen = "local"
        notice = (f"本地级与用户级都有配置：按来源唯一使用本地级，"
                  f"用户级 {user_dir} 被遮蔽。")
    elif local_has:
        chosen = "local"
    elif user_has:
        chosen = "user"
    else:
        is_interactive = (sys.stdin.isatty() if interactive is None
                          else interactive)
        if not is_interactive:
            raise BootstrapTargetError(
                "当前没有配置，且是非交互环境：请显式指定 "
                "--target local|user（先运行 deeparche config init --target …）。")
        chosen = _bootstrap_ask_target()

    if intent == "auth":
        chosen_has = local_has if chosen == "local" else user_has
        if not chosen_has:
            raise BootstrapTargetError(
                f"{chosen} 配置层不存在；auth 不创建配置层，请先运行："
                f" deeparche config init --target {chosen}")

    directory = (Path(work_dir) / local_config_dir_name()
                 if chosen == "local" else user_config_dir())
    toml_path, permissions_path, env_path = layer_config_files(directory)
    if local_has and user_has and chosen == "local" and not notice:
        notice = (f"本地级与用户级都有配置：按来源唯一使用本地级，"
                  f"用户级 {user_dir} 被遮蔽。")
    return BootstrapTarget(chosen, directory, toml_path, permissions_path,
                           env_path, notice)


def describe_bootstrap_target(target: BootstrapTarget) -> tuple[str, ...]:
    """写入前展示目标层与两份关键路径（**只展示，不写盘**）。"""
    return (f"配置层：{target.layer}",
            f"toml：{target.toml_path}",
            f"env ：{target.env_path}")


def layer_candidates(work_dir: str, *,
                      include_user: bool = True) -> tuple[tuple[str, str, Path], ...]:
    """两级候选（判定顺序 = 优先级递减）：`(layer, label, 配置目录)`。

    `include_user=False` ⇒ 只认项目本地级（测试/沙箱隔离——不读开发机全局配置）。
    """
    rows = [("local", "本地级", Path(work_dir) / local_config_dir_name())]
    if include_user:
        rows.append(("user", "用户级", user_config_dir()))
    return tuple(rows)


def _has_config(directory: Path) -> bool:
    """该层是否"有配置"——存在**任一**配置文件即算。

    为什么不是只认 `deeparche.toml`：只配权限（`permissions.toml`）或只配凭证
    （`.env`）都是合法用法；只认 toml 会把它们判成"无配置"⇒ 权限判据整片退化为
    默认放行（2026-10-03 实测：修成"任一文件"后权限相关用例 1/6 → 6/6 全绿）。
    """
    return any(p.is_file() for p in layer_config_files(directory))


def resolve_config_source(work_dir: str = ".", *,
                          include_user: bool = True) -> ConfigSource:
    """**配置来源单源**：项目本地级 → 用户全局级，**首个"有配置"的层即工作区**。

    - 首个命中者即来源：读与写**都只指向它**——禁止"从本地级读、往用户级写"这类
      跨层行为（那正是"读到的不是写进去的"闭环自破坏的入口）；
    - `include_user=False`：只认项目本地级（测试/沙箱隔离）；
    - 都不存在 ⇒ `layer="none"`（配置全来自内置 `DEFAULTS`）。
    """
    for layer, label, directory in layer_candidates(work_dir,
                                                     include_user=include_user):
        if _has_config(directory):
            return ConfigSource(layer, directory, label)
    return ConfigSource("none", None, "内置默认")


#: session_view 允许的三档范围（仅配置真源可决定；模型参数不可覆盖）。
SESSION_VIEW_SCOPES = ("self", "workspace", "all")
SESSION_VIEW_DEFAULT_SCOPE = "self"

#: `[tools.session_view]` 当前配置键全集（未知键 fail-visible）。
SESSION_VIEW_CONFIG_KEYS = (
    "scope",
    "list_limit",
    "max_list_limit",
    "read_limit",
    "max_read_limit",
    "search_limit",
    "max_search_limit",
    "max_chars",
    "max_chars_limit",
    "max_around",
    "search_snippet_chars",
    "search_scan_units",
    "search_timeout_s",
    "read_scan_units",
    "read_timeout_s",
)


class SessionViewConfigError(ValueError):
    """`[tools.session_view]` 配置错误（fail-visible code：invalid_scope/invalid_config）。"""

    def __init__(self, code: str, message: str) -> None:
        self.code = str(code)
        super().__init__(str(message))


@dataclass(frozen=True)
class SessionViewConfig:
    """`[tools.session_view]` 能力/资源配置（唯一默认与校验源）。

    默认值与既有行为完全一致；数值范围由 `resolve_session_view_config` 校验，
    非法配置 fail-visible（不静默回退默认）。
    """

    scope: str = SESSION_VIEW_DEFAULT_SCOPE
    list_limit: int = 50
    max_list_limit: int = 500
    read_limit: int = 20
    max_read_limit: int = 100
    search_limit: int = 10
    max_search_limit: int = 100
    max_chars: int = 2000
    max_chars_limit: int = 20000
    max_around: int = 50
    search_snippet_chars: int = 240
    search_scan_units: int = 2000
    search_timeout_s: float = 2.0
    read_scan_units: int = 5000
    read_timeout_s: float = 5.0


def _sv_config_error(message: str) -> SessionViewConfigError:
    return SessionViewConfigError("invalid_config", f"invalid_config: {message}")


def _sv_config_table(raw: object) -> dict:
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise _sv_config_error(
            "[tools.session_view] 必须是键值表，实际 "
            f"{type(raw).__name__}: {raw!r}")
    table = dict(raw)
    unknown = sorted(set(table) - set(SESSION_VIEW_CONFIG_KEYS))
    if unknown:
        raise _sv_config_error(
            "[tools.session_view] 未知配置键："
            f"{', '.join(str(k) for k in unknown)}")
    return table


def _sv_int(table: Mapping, key: str, default: int, *, minimum: int,
            maximum: int | None = None) -> int:
    raw = table.get(key)
    if raw is None:
        return int(default)
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise _sv_config_error(
            f"[tools.session_view].{key} 期望整数，实际 "
            f"{type(raw).__name__}: {raw!r}")
    if raw < minimum or (maximum is not None and raw > maximum):
        if maximum is not None:
            scope = f"{minimum}..{maximum}"
        else:
            scope = f">= {minimum}"
        raise _sv_config_error(
            f"[tools.session_view].{key} 必须 {scope}，实际 {raw}")
    return int(raw)


def _sv_float(table: Mapping, key: str, default: float) -> float:
    raw = table.get(key)
    if raw is None:
        return float(default)
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise _sv_config_error(
            f"[tools.session_view].{key} 期望数值，实际 "
            f"{type(raw).__name__}: {raw!r}")
    value = float(raw)
    if not math.isfinite(value) or value <= 0:
        raise _sv_config_error(
            f"[tools.session_view].{key} 必须是有限正数 (>0)，实际 {raw!r}")
    return value


def resolve_session_view_config(
        toml_config: Mapping | None = None) -> SessionViewConfig:
    """从**已加载配置真源**解析 `[tools.session_view]` 全量能力配置。

    同时接受完整配置（`{"tools": {"session_view": ...}}`）与 pack 的
    scoped 工具视图（`{"session_view": ...}`）；只使用命中的那一张表
    （不跨层合并/双读）；非法值 fail-visible。
    """
    data = toml_config if isinstance(toml_config, Mapping) else {}
    raw_table: object = None
    has_table = False
    if "tools" in data and data.get("tools") is not None:
        tools = data.get("tools")
        if not isinstance(tools, Mapping):
            raise _sv_config_error(
                f"[tools] 必须是键值表，实际 {type(tools).__name__}")
        if "session_view" in tools:
            raw_table = tools.get("session_view")
            has_table = True
    if not has_table and "session_view" in data:
        raw_table = data.get("session_view")
        has_table = True
    table = _sv_config_table(raw_table) if has_table else {}

    defaults = SessionViewConfig()
    raw_scope = table.get("scope")
    if raw_scope is None:
        scope = defaults.scope
    elif not isinstance(raw_scope, str) or raw_scope not in SESSION_VIEW_SCOPES:
        raise SessionViewConfigError(
            "invalid_scope",
            "invalid_scope: [tools.session_view].scope 只允许 "
            f"{'|'.join(SESSION_VIEW_SCOPES)}，实际 {raw_scope!r}")
    else:
        scope = raw_scope

    list_limit = _sv_int(
        table, "list_limit", defaults.list_limit, minimum=1)
    max_list_limit = _sv_int(
        table, "max_list_limit", defaults.max_list_limit, minimum=1)
    from deeparche.product.orch.session_service import SESSION_LIST_MAX_LIMIT
    if max_list_limit > SESSION_LIST_MAX_LIMIT:
        raise _sv_config_error(
            "[tools.session_view].max_list_limit 必须 <= "
            f"{SESSION_LIST_MAX_LIMIT}（SessionService.SESSION_LIST_MAX_LIMIT），"
            f"实际 {max_list_limit}")
    if list_limit > max_list_limit:
        raise _sv_config_error(
            "[tools.session_view].list_limit 必须 <= max_list_limit"
            f"（list_limit={list_limit}, max_list_limit={max_list_limit}）")
    read_limit = _sv_int(
        table, "read_limit", defaults.read_limit, minimum=1)
    max_read_limit = _sv_int(
        table, "max_read_limit", defaults.max_read_limit, minimum=1)
    if max_read_limit < read_limit:
        raise _sv_config_error(
            "[tools.session_view].max_read_limit 必须 >= read_limit"
            f"（read_limit={read_limit}, max_read_limit={max_read_limit}）")
    search_limit = _sv_int(
        table, "search_limit", defaults.search_limit, minimum=1)
    max_search_limit = _sv_int(
        table, "max_search_limit", defaults.max_search_limit, minimum=1)
    if max_search_limit < search_limit:
        raise _sv_config_error(
            "[tools.session_view].max_search_limit 必须 >= search_limit"
            f"（search_limit={search_limit}, "
            f"max_search_limit={max_search_limit}）")
    max_chars = _sv_int(
        table, "max_chars", defaults.max_chars, minimum=1)
    max_chars_limit = _sv_int(
        table, "max_chars_limit", defaults.max_chars_limit, minimum=1)
    if max_chars_limit < max_chars:
        raise _sv_config_error(
            "[tools.session_view].max_chars_limit 必须 >= max_chars"
            f"（max_chars={max_chars}, max_chars_limit={max_chars_limit}）")
    max_around = _sv_int(
        table, "max_around", defaults.max_around, minimum=0)
    search_snippet_chars = _sv_int(
        table, "search_snippet_chars", defaults.search_snippet_chars,
        minimum=1)
    search_scan_units = _sv_int(
        table, "search_scan_units", defaults.search_scan_units, minimum=1)
    search_timeout_s = _sv_float(
        table, "search_timeout_s", defaults.search_timeout_s)
    read_scan_units = _sv_int(
        table, "read_scan_units", defaults.read_scan_units, minimum=1)
    read_timeout_s = _sv_float(
        table, "read_timeout_s", defaults.read_timeout_s)
    return SessionViewConfig(
        scope=scope,
        list_limit=list_limit,
        max_list_limit=max_list_limit,
        read_limit=read_limit,
        max_read_limit=max_read_limit,
        search_limit=search_limit,
        max_search_limit=max_search_limit,
        max_chars=max_chars,
        max_chars_limit=max_chars_limit,
        max_around=max_around,
        search_snippet_chars=search_snippet_chars,
        search_scan_units=search_scan_units,
        search_timeout_s=search_timeout_s,
        read_scan_units=read_scan_units,
        read_timeout_s=read_timeout_s,
    )


def resolve_session_view_scope(toml_config: Mapping | None = None) -> str:
    """从**已加载配置真源**解析 `[tools.session_view].scope`（缺省 self）。

    单一校验/解析源 = `resolve_session_view_config`（非法值 fail-visible）。
    """
    return resolve_session_view_config(toml_config).scope


def source_dir(work_dir: str = ".", *, include_user: bool = True) -> Path:
    """配置工作区目录（**读写落点基准**）：来源层目录；无来源 ⇒ 创建点。

    无来源（`layer="none"`）时必须选一个创建点——选**用户级**（全局、持久、
    跨目录），并把"已写用户级"回显给用户。`include_user=False` 时退到项目本地级
    （否则会写进开发机全局配置——隔离意图被破坏）。
    """
    src = resolve_config_source(work_dir, include_user=include_user)
    if src.dir is not None:
        return Path(src.dir)
    if include_user:
        return user_config_dir()
    return Path(work_dir) / local_config_dir_name()


def channel_config_dir(channel_name: str, *, work_dir: str = ".",
                       include_user: bool = True,
                       create: bool = False) -> Path:
    """渠道私有配置目录（DEC-000137）：`<来源层>/config/channels/<名称>/`。

    路径（来源唯一——与 `source_dir` 同源，不合并 local/user）：

    - local：`<work_dir>/.deeparche/config/channels/<名称>/`
    - user ：`~/.deeparche/config/channels/<名称>/`

    平台**只提供路径**：渠道自行管理该目录下的文件/格式；平台不自动
    loader、不注入配置、不与 `deeparche.toml [tools.<pack>]` 双读/merge。
    旧扁平 `.deeparche/channels/<名称>.toml` 不读取、不迁移、不 fallback；
    本函数也不改变 channel pack 的扫描根。

    Args:
        channel_name: 渠道名——必须是单段目录名（拒绝空名、`.`/`..`、
            `/`、`\\`、NUL；不猜改名）
        work_dir: 工作目录（来源判定与 `source_dir` 一致）
        include_user: False 时只认项目本地级（测试/沙箱隔离）
        create: True 才 `mkdir(parents=True, exist_ok=True)`；默认不创建

    Returns:
        绝对路径（不读取/解析该路径下的任何配置内容）

    Raises:
        ValueError: `channel_name` 为空或构成路径穿越/非法名
    """
    if not isinstance(channel_name, str):
        raise ValueError(
            "channel_name 必须是字符串，"
            f"实际 {type(channel_name).__name__}")
    if (not channel_name or channel_name in (".", "..")
            or ".." in channel_name or "/" in channel_name
            or "\\" in channel_name or "\x00" in channel_name
            or Path(channel_name).drive):
        raise ValueError(
            f"非法 channel_name {channel_name!r}：必须是单段目录名"
            "（不含 / \\ .. NUL）")
    path = (source_dir(work_dir, include_user=include_user)
            / "config" / "channels" / channel_name).absolute()
    if create:
        path.mkdir(parents=True, exist_ok=True)
    return path


def config_write_target(work_dir: str = ".", *,
                        include_user: bool = True) -> Path:
    """`deeparche.toml` 的**读写同址**目标：来源层文件；无来源 ⇒ 创建点。

    写入必须**读得回来**（否则"设了不生效"）；来源唯一 ⇒ 生效性由构造保证，
    不再依赖"选中层/按节"的手工对齐。
    """
    return source_dir(work_dir, include_user=include_user) / config_filename()


def permission_write_target(work_dir: str = ".", *,
                            include_user: bool = True) -> Path:
    """`permissions.toml` 的**读写同址**目标（与 `deeparche.toml` **同层**）。

    为什么必须同层：权限开关与模型调用开关要落在**同一个工作区**里；否则会出现
    "读了用户级的 providers、却把权限写进项目 `.deeparche/`"——那正是本轮要根治的
    实测缺陷（在项目目录新建 `permissions.toml`，与"加载的是用户全局配置"矛盾）。
    """
    return source_dir(work_dir, include_user=include_user) / PERMISSIONS_FILENAME


def env_write_target(work_dir: str = ".", *,
                     include_user: bool = True) -> Path:
    """`.env` 的读写同址目标（同层——凭证与配置同工作区）。"""
    return source_dir(work_dir, include_user=include_user) / ENV_FILENAME


# 示例模板（**单源在 `product/assets/example_assets.py`**——目录 + 定位器；
# `/config init`、`config_info` 工具、守卫三处共用同一份资产目录）
# 本模块不再持有第二份文件名/路径常量（T8 2026-10-06：并入定位器单源）
from deeparche.product.assets import example_assets as _example_assets

EXAMPLE_MAIN = _example_assets.pkg_rel_of("config")
EXAMPLE_PERMISSIONS = _example_assets.pkg_rel_of("permissions")


def example_template(name: str) -> Path | None:
    """**包内示例模板**路径（`/config init` 的模板源）。

    为什么要有它：`/config init` 要从**示例**生成配置——但示例不能只躺在仓库根
    （安装后不可见）。`dist.toml [sources]` 已把仓库根的模板映射到**包根**
    （`deeparche/deeparche.example.toml`），所以运行时按包定位即可
    **工具与示例合一**：仓库里只有一份模板文件，不维护第二份。

    两种布局（同一份文件）：
    1. 已安装：`<包根>/<name>`（`[sources]` 的落位）；
    2. 源码检出：`<仓库根>/<name>`（包根 = `<仓库根>/code/deeparche`，
       故仓库根 = 包根的父的父）。

    都不存在 ⇒ `None`——调用方**可见报错**（不静默生成空文件）。

    T8 2026-10-06：定位实现**并入** `product/assets/example_assets.py`（资产目录
    单源——`/config init`、`config_info`、守卫共用）；本函数保留为兼容入口
    （签名与语义不变，含任意名字的旧双候选回退）。
    """
    return _example_assets.locate_by_name(name)


def describe_config_sources(work_dir: str = ".") -> list[str]:
    """配置来源诊断行（启动打印——**fail-visible，不静默**）。

    三件事，各自成行（**首行 = 结论**，其余是背景——展示层据此分级着色）：

    1. **来源**：已生效的那一层（层名 + 目录 + "已生效"）——"我的配置从哪儿读的"；
    2. **优先级**：为什么是这一层（本地级 > 用户级；取优先级最高、且存在配置文件者；
       读与写都只用它）；
    3. **未生效层**：另一层也有配置文件时的层名 + 目录 + 该层状态。

    **措辞原则**（2026-10-11 用户反馈——陈述句、见文之意）：

    - **不写**「该层不在工作区」：用户级本来就**不在**工作区（它按定义就是全局层），
      把它说成"不在工作区"等于把「配置来源层」与「被信任的工作区」两个概念混为一谈
      （同一个词在同一屏里两种含义，正是误读的源头）；
    - **不写**「请把配置移到工作区／清空该层」：用户级有配置文件是**合法状态**，
      只是优先级更低——不存在"必须移走"的道理，祈使句会让人以为自己配错了；
    - 另一层为什么没生效，由**优先级行**回答，不需要在两处各解释一遍。

    `include_user=True` 为默认；隔离场景（测试/沙箱）由调用方传 False。
    """
    src = resolve_config_source(work_dir)
    target = source_dir(work_dir)
    out: list[str] = []
    if src.dir is None:
        out.append("  配置来源：内置默认（本地级/用户级都没有配置文件）")
        out.append(f"    落点：写配置时创建 {target / config_filename()}")
    else:
        out.append(f"  配置来源：{src.label}（已生效）  {src.dir}")
        out.append("    优先级：本地级 > 用户级——取优先级最高、"
                   "且存在配置文件的那一层；读与写都只用它（不合并层）")
    for layer, label, directory in layer_candidates(work_dir):
        if layer == src.layer:
            continue
        if _has_config(directory):
            out.append(f"    未生效：{label}  {directory}"
                       "（该层也有配置文件；被本地级遮蔽，不加载）")
    return out


def load_config(work_dir: str = ".", *, env=None, missing: str = "warn",
                validate: bool = True) -> ResolvedConfig:
    """加载配置——**只读来源层的那一个 `deeparche.toml`**（不合并、不跨层拼接）。

    语义（2026-10-03 用户裁决，来源唯一）：
    - 先解析**来源层**（`resolve_config_source`：本地级 → 用户级，首个"有配置"者胜），
      然后**只读该层**的 `deeparche.toml`；
    - 不是"键级 deep-merge"（用户明确否决："难以控制"），也不是"按节逐层取"——
      后者是过渡期的补丁：它让"低层小文件遮住高层全局配置"的**副作用**消失，但
      读写仍不同源 ⇒ 副作用仍在生成（命令把配置写进另一层）。本设计用**写同源**
      从根上消除副作用的来源。
    - 更不是"三层合并"：来源唯一意味着"我读的就是我写的那份文件"。

    `DEFAULTS` 仍作代码基线（空容器脚手架 + 注释清单）——来源文件里没出现的节，
    取基线值（provenance 标 `default`）。

    v2 显式原则不变：**无向上扫描**（两级全部锚定，所见即所得）。
    CLI 参数与运行时命令覆盖由 main.py 处理（优先级高于本函数）。

    参数：
        work_dir: 工作目录
        env: 环境映射（None = os.environ；传入 Mapping 时只读该映射）
        missing: 缺失变量策略（warn 默认保留原样 / error / ignore）
        validate: 是否校验 `[agents]` 节（默认 True）

    返回：
        `ResolvedConfig`（dict 兼容；`.provenance` sidecar 不进入 data；
        `.source_layer` = local/user/none）
    """
    config = dict(DEFAULTS)
    src = resolve_config_source(work_dir)
    path = src.config_path
    file_data: dict = {}
    if path is not None and path.is_file():
        # 同源内部 map_merge：映射键级覆盖、数组整体替换（不递归拼接）。
        from deeparche.product.orch.config_compose import map_merge
        file_data = load_toml(path)
        config = map_merge(config, file_data)
    # scoped schema（0.50.0 Phase 2）：`[agents]` 只接受 directories/
    # directories_mode——内联 `[agents.<name>]` 在**任何**配置读取入口
    # fail-visible（不静默忽略）。
    if validate and "agents" in config:
        from deeparche.product.orch.agent_config import validate_agents_section
        validate_agents_section(config.get("agents"))
    # ── `${VAR}` 统一解析（**唯一应用点**——2026-10-15 用户裁定）──────────────
    # 语义：任何字段写 `${VAR}` 都生效（整串 = 环境加载语句；串内 = 插值），
    # 消除"某字段忘了解析"的多路实现。**环境就绪由调用方保证**：本函数只解析、
    # 不自行加载 `.env`（不调用 load_env、不写 os.environ）。`missing` 默认
    # warn（告警 + 保留原样）；`headers` 子树跳过（模板契约）。
    from deeparche.orch.providers import ValueProvenance, resolve_env_tree
    provenance: dict = {}
    resolved = resolve_env_tree(
        config, where="配置", env=env, missing=missing,
        provenance=provenance, typed=CONFIG_FIELD_TYPES)
    data = resolved if isinstance(resolved, dict) else config
    file_paths = _leaf_paths(file_data)
    for leaf in _leaf_paths(data):
        if leaf not in file_paths:
            provenance[leaf] = ValueProvenance("default", (), True)
    return ResolvedConfig(data, provenance=provenance,
                          source_layer=src.layer)


# ============================================================
# 运行时配置更新（/xxx 命令）
# ============================================================

@dataclass
class RuntimeConfig:
    """运行时配置——支持 /xxx 命令临时修改。

    设计原理：
    - 最高优先级，在会话内有效
    - 支持临时修改配置
    - 不持久化到磁盘

    使用场景：
    - /verbose 切换详细模式
    - /max-turns 设置最大轮次
    - 其他运行时配置修改
    """

    verbose: bool = False
    max_turns: int = 0  # 0 = 不限制（路线 A——运行时覆盖基座同默认）
    # 压缩阈值（默认值**单源** = `core.compaction.DEFAULT_*`——2026-10-16 收口）
    compact_soft: float = DEFAULT_SOFT_RATIO
    compact_hard: float = DEFAULT_HARD_RATIO
    compact_force: float = DEFAULT_FORCE_RATIO

    def apply_overrides(self, **kwargs) -> None:
        """应用运行时覆盖。

        参数：
            **kwargs: 配置键值对
        """
        for key, value in kwargs.items():
            if hasattr(self, key) and value is not None:
                setattr(self, key, value)
