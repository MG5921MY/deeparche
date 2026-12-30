"""命令参数候选解析（S3 2026-09-26）——**唯一候选源**。

**一处定义（OUT-420）**：命令 → 候选源 的映射由
`CommandDef.grammar`（core 语法树）**声明**，候选词表与语义在本模块实现；
展示层（CLI/API 唯一 resolver）只做两件事：按 grammar 定位当前节点，
再把**数据**传进来。此前 CLI 补全器另有一串硬编码 `elif text.startswith("/xxx ")`
分支——于是 `/approval` `/sandbox` `/workspace` `/config` 的声明没有消费者。
现收敛为「grammar 声明源 + 本表给候选 + 调用方注入数据」。

值域见 `SOURCES`；返回统一形状 `[(value, label, footer), ...]`
（与 `ctx.select` 的 SelectSpec 一致——语义单一）。

数据来源（只读；全部由调用方注入——本模块不发现任何路径/配置）：
- `sessions`      ：会话列表（调用方传 TTL 缓存结果，或给 `session_mgr` 实时读）
- `models`        ：当前供应商（`active_provider`）在 `[providers.<id>].models` 的模型
- `providers`     ：已注册供应商 id（`providers` 映射 / toml `[providers]`）
- `agents`        ：智能体预设名 + 描述（`agents` 对，含内置默认）
- `checkpoints`   ：会话检查点 labels + 常用轮数（`checkpoint`）
- `revert_undo`   ：可撤销次数 = 撤销栈深（`checkpoint`；有栈时追加 `all`）
- `event_ids`     ：可见 user turn start event_id（CLI/API 从当前 loop/context 派生）
- `subagent_roster`：子代理名单条目（subagent_id + label/type/status/mode）
- `display_modes`：固定词表（可被调用方覆盖）
- `*_args`（approval/thinking/sandbox/workspace/config/goal/mcp/persistent/
  sessions）：固定词表（**子命令位**的候选）；`thinking_args` 在调用方给出
  **当前模型档位**时优先用动态档位。注意 `sessions`（`/sessions resume` 的会话
  id 列表）与 `sessions_args`（`/sessions` 的子命令）是**两个不同的源**——前者是
  动态数据，后者是固定词表。

性能：候选面只在用户敲 `/cmd ` 时解析（CLI 侧另有 1s 缓存——见 input_stack）；
本模块无缓存（调用方按需）。
"""

from __future__ import annotations

from typing import Any

from deeparche.core.request_cleanup import CATEGORIES as CLEANUP_CATEGORIES
from deeparche.core.sandbox import SANDBOX_MODE_DESCRIPTIONS, SANDBOX_MODES

#: 0.46：prompt_mode 已删除（身份固定 system）——不再有该候选源。

SOURCES = ("none", "sessions", "models", "providers", "agents",
           "checkpoints", "revert_undo", "subagent_roster",
           "display_modes", "event_ids",
           "approval_args", "approval_mode_args", "approval_presenter_args",
           "thinking_args", "sandbox_args", "sandbox_modes",
           "workspace_args", "config_args", "goal_args", "code_index_args",
           "mcp_args", "persistent_args", "sessions_args", "session_views",
           "decide_words",
           "mcp_servers", "workspaces", "paths",
           # 子菜单补齐（2026-10-17）：原先「设计有/应设计但无候选」的位置
           "approval_ids", "skill_names", "command_names", "transcript_args",
           "max_turns_args", "onoff_status", "skills_args",
            "subagent_args",
            "todo_args", "todo_ids", "todo_statuses",
            # `/sessions fork|revert` 的显式词表（2026-12-06 时间线分支）
            "revert_scopes", "revert_args", "revert_turn_counts",
            "checkpoint_labels",
           # `/cleanup`（PLAN-000073）——固定位置子命令
           "cleanup_args", "cleanup_categories", "cleanup_scopes",
           # `/feishu`（PLAN-000084 Task 2/3）——固定子命令 + 子命令感知
           "auth_args", "package_refs",
           "feishu_args", "feishu_arg1", "feishu_arg2",
           # OUT-420 grammar 化：ID/键/备份/清理 op/重载来源
           "persistent_ids",
           "config_keys", "config_sections", "config_backups",
           "cleanup_ops", "reload_sources", "feishu_targets", "feishu_kinds",
           "config_file")

#: `/auth` 只读子命令规格（真实写入走 `deeparche config auth`）。
AUTH_SUBCOMMANDS: tuple[tuple[str, str, str], ...] = (
    ("guide", "guide", "显示 API 密钥快速配置指引（无参默认）"),
    ("status", "status", "只读显示 provider/凭证状态（不写盘）"),
    ("reauth", "reauth <id>",
     "输出精确的 config auth --reauth bootstrap 命令"),
    ("reconfigure", "reconfigure <id>",
     "输出精确的 config auth --reconfigure bootstrap 命令"),
    ("help", "help", "显示 /auth 子命令说明"),
)

AUTH_COMMAND_HELP = (
    "API 密钥快速配置指引："
    + "|".join(label for _value, label, _footer in AUTH_SUBCOMMANDS)
    + "（只读；真实写入用 deeparche config auth）"
)

#: `/sessions list|resume` 的**位置视图**（第一位置必须是视图；无默认 main）。
SESSION_VIEWS: tuple[str, ...] = ("main", "subagent", "all")

#: `/cleanup` 类别候选 footer（值域单源 = core CATEGORIES；新增类别回退通用说明）。
_CLEANUP_CATEGORY_FOOTERS: dict[str, str] = {
    "media": "历史 image/audio/video 媒体",
    "tool_results": "历史工具结果文本",
    "reasoning": "历史 reasoning 内容",
}

#: **固定词表源**（无需外部数据——`resolve_args` 直接给全量候选）。'
#: 不变式（由守卫断言）：键 ⊆ `SOURCES`（`tests/test_command_args.py`）；
#: 每个 value 必须出现在对应命令的 help 里（`scripts/check_command_completion.py`）。
STATIC_ARGS: dict[str, tuple[tuple[str, str, str], ...]] = {

    "session_views": (
        ("main", "main", "主会话（agent_kind=primary）"),
        ("subagent", "subagent", "子代理会话（agent_kind=subagent）"),
        ("all", "all", "全部会话（不按身份过滤）"),
    ),

    "subagent_args": (
        ("list", "list [--status <status>] [--type <type>] [--limit N] [--offset N]",
         "列出当前名单子代理（含 adopted）"),
        ("add", "add <session_id> [--label <label>]",
         "加入当前名单（中性 adopted 条目）"),
        ("remove", "remove <subagent_id>", "从当前名单移出（非破坏）"),
        ("cancel", "cancel <subagent_id> [--flush]", "取消名单子代理"),
    ),

    "auth_args": AUTH_SUBCOMMANDS,

    "approval_args": (
        ("status", "status", "查看当前模式与来源"),
        ("mode", "mode <full|reviewer|manual|status|reset>",
         "设置审批模式（谁判）"),
        ("presenter", "presenter <auto|local|bus|status|reset>",
         "审批展示方（怎么问）"),
    ),
    "approval_mode_args": (
        ("full", "full", "完全权限（不弹审批；显式 deny 仍拒绝）"),
        ("reviewer", "reviewer", "模型自动审批"),
        ("manual", "manual", "人工审批"),
        ("status", "status", "查看当前模式"),
        ("reset", "reset", "恢复配置文件语义"),
    ),
    # `/approval presenter <值>` 第二位（OUT-000240）：handler 已支持，
    # 此前只缺补全声明 ⇒ 输空格不出候选。
    "approval_presenter_args": (
        ("auto", "auto", "按宿主环境自动选择（TTY=local，否则 bus）"),
        ("local", "local", "本地面板（非 TTY 可见拒绝）"),
        ("bus", "bus", "审批总线（外部主体经 /pending + /decide 作答）"),
        ("status", "status", "查看展示方状态"),
        ("reset", "reset", "清除会话覆盖，回到配置文件语义"),
    ),
    # `/sandbox` 三级命令树（OUT-000240）：
    # 位 0 = 子命令（status | mode）；模式只在 `mode` 之后出现（位 1）。
    "sandbox_args": (
        ("status", "status", "查看 requested/effective/来源/写回目标"),
        ("mode", "mode <模式>", "切换模式并写回 [sandbox].mode"),
    ),
    # 位 1：5 个模式**从 core.sandbox.SANDBOX_MODES 派生**（唯一取值集）；
    # footer 说明同属单源（`SANDBOX_MODE_DESCRIPTIONS`——2026-11-17 OUT-000307）。
    "sandbox_modes": tuple(
        (m, m, SANDBOX_MODE_DESCRIPTIONS[m]) for m in SANDBOX_MODES
    ),
    "config_args": (
        ("list", "list [节]", "列节内键（缺省列顶层节）"),
        ("show", "show <键路径>", "读值"),
        ("set", "set <键路径> <值>", "写值（改前备份 + 回读校验）"),
        ("unset", "unset <键路径>", "删键（只删该键行）"),
        ("backups", "backups [--ids] [--limit N] [--cursor C]",
         "列备份（游标分页）"),
        ("restore", "restore <备份文件名>", "从备份恢复（恢复前也备份）"),
        ("--file", "--file deeparche|permissions", "目标文件（缺省 deeparche）"),
    ),
    # `/code_index` 子命令（2026-10-15）：候选值须出现在命令 help 里
    # （`scripts/check_command_completion.py` 机械核对）。
    "code_index_args": (
        ("status", "status", "查看索引状态（缺省子命令）"),
        ("index", "index", "建立/增量更新索引（同模型同块哈希复用）"),
        ("query", 'query "<文本>"', "语义检索（必须带文本参数）"),
        ("reset", "reset", "删除本工具索引目录（显式）"),
    ),
    "workspace_args": (
        ("tree", "tree [n] [--limit N] [--cursor C]",
         "按工作区展示会话摘要（工作区分页）"),
        ("list", "list [--ids] [--limit N] [--cursor C]", "分页列出登记条目"),
        ("add", "add [路径]",
         "登记工作区（缺省 = 当前工作目录；写当前 work_dir 真源配置）"),
        ("remove", "remove <路径>",
         "移除登记（当前真源声明；保留会话文件）"),
        ("use", "use <路径|别名|名称>", "切换工作区"),
        ("rename", "rename <路径> <别名>", "设置别名"),
    ),
    # `/goal` 子命令（2026-10-12——此前注册表侧未声明 ⇒ 输 `/goal `
    # 无候选，子命令只能靠记忆）。value = 子命令名（可插入），label = 带参数的
    # 用法行（与 `goal_cmd._USAGE` 同语义；此处只列**第一个参数位**的候选——
    # 子命令之后的 `--rounds` 等 flag 由 grammar flag 节点补全）。
    "goal_args": (
        ("status", "status", "查看目标状态（缺省子命令）"),
        ("set", "set <正文> [--rounds N --cost M --no-progress K]",
         "建立目标（模型只能收紧预算）"),
        # `update` 的锁定语义（2026-10-20 真实 CLI 测试纠正）：锁定**只约束
        # 模型**（`goal._guard_locked`：`goal.locked and actor != "user"` 才拒），
        # 用户命令照改——原文案"（锁定态拒绝）"会让人以为锁定后自己也不能改。
        ("update", "update <新正文>",
         "修改目标正文（用户可改；模型在锁定态被拒）"),
        ("resume", "resume [--rounds +N --cost +M]",
         "唤醒（越界暂停须显式加预算）"),
        ("pause", "pause [说明]", "暂停（继续需唤醒）"),
        ("complete", "complete [说明]", "结束目标（此后可建新目标）"),
        ("lock", "lock [说明]", "锁定：模型不得修改/变更/关闭"),
        ("unlock", "unlock", "解除锁定（仅用户）"),
    ),
    # `/mcp` `/persistent` `/sessions` 的子命令位（2026-10-12——与 `/goal` 同一轮：
    # 三条此前都只把子命令写在 help/实现里，注册表侧未声明 ⇒ 输空格无候选）
    "mcp_args": (
        ("list", "list", "查看服务器与工具规模（缺省子命令）"),
        ("restart", "restart <名称>", "重启挂起/异常服务器"),
    ),
    "persistent_args": (
        ("list", "list [--ids]", "列出注入（--ids 只输出 id）"),
        ("show", "show <id>", "查看注入全文"),
        ("add", "add <文本>", "新增 user 级注入"),
        ("set", "set <id> <文本>", "原地更新 user 级注入"),
        ("remove", "remove <id> [--force]", "删除注入（system 级只读；托管项默认拒绝）"),
    ),
    "sessions_args": (
        ("list", "list [main|subagent|all] [--limit N] [--cursor C] "
         "[--tree|--flat] [--ids]",
         "列出会话（默认 main；--limit 1..500；--ids 只输出 id）"),
        ("resume", "resume <main|subagent|all> [<完整id>] [--detach|--promote]",
         "恢复会话（第一位置必须是视图）"),
        ("show", "show <完整id> [--limit N]", "只读查看会话（不切换/不重建）"),
        ("rename", "rename <完整id> <名称>", "命名指定会话"),
        ("tag", "tag <完整id> <main|subagent>",
         "身份标签转换（非切换；main→primary / subagent→subagent）"),
        ("copy", "copy [<完整会话id>] --to <工作区> [--move]",
         "跨工作区复制会话"),
        ("delete", "delete <完整会话id>",
         "删除会话及其全部产物"),
        ("fork", "fork [event <user_event_id>]",
         "从当前时间线分叉新会话（event 仅接受 user turn start）"),
        ("revert", "revert status | undo [n|all] | "
                   "<context|both|files> event <user_event_id> | turn <n> | "
                   "checkpoint <label>",
         "回退到 user turn/检查点（scope 必填且在最前）；undo 撤销"),
    ),
    # **第二位**用的固定词表（2026-10-12 位次泛化）：`/decide <id> allow|deny|remember`
    # 的第二参数位。
    "decide_words": (
        ("allow", "allow（允许）", "放行该次调用"),
        ("deny", "deny（拒绝）", "拒绝该次调用"),
        ("remember", "remember（记住）", "本会话内同类放行"),
    ),
    # ── 子菜单补齐（2026-10-17）──────────────────────────────────────────────
    # `[事实]` 判据：这三组值都是**命令实现/用法里已存在的封闭词表**，此前只是
    # 没在注册表侧声明 ⇒ 输空格不出候选（"设计有但没唤出"）。
    # `/max-turns`：实现内 `0` 是设计哨兵（"0 = 不限制"，还会打印"（不限制）"），
    #   其余为常用档位——给候选是为了**可发现**，不限制用户输任意非负整数。
    "max_turns_args": (
        ("0", "0（不限制）", "不设轮次上限（护栏 = doom-loop 检测）"),
        ("10", "10", "十轮以内"),
        ("20", "20", "二十轮以内"),
        ("50", "50", "五十轮以内"),
        ("100", "100", "一百轮以内"),
    ),
    # `/verbose` `/cost-display`：开关类命令的显式三态（`status` = 只看不改）。
    "onoff_status": (
        ("on", "on", "打开"),
        ("off", "off", "关闭"),
        ("status", "status", "只看当前状态，不改动"),
    ),
    # `/skills` 子命令（用户视角——与技能工具族同源实现，见 builtin/skills.py）。
    "skills_args": (
        ("list", "list", "列出全部技能（名称/描述/位置）"),
        ("search", 'search "<关键词>"', "按关键词检索（名称优先，其次描述）"),
        ("count", "count", "已注册技能数量"),
        ("changes", "changes", "最近的增删改记录（按名称聚合）"),
        ("show", "show <名称>", "查看该技能的完整内容与资源清单"),
    ),
    # `/sessions revert` 的标签词表（2026-12-07 PLAN-000402 scope-first）——
    # scope 子节点（context/both/files）下的 event/turn/checkpoint 展示文案。
    # 旧 `/revert` 层级已删除，不做 alias。
    "revert_args": (
        ("status", "status（查看栈）",
         "只读显示回退栈，不改变任何状态"),
        ("event", "event <user_event_id>（按 user turn 切点）",
         "回退到 user turn start（该轮及其后隐藏）"),
        ("turn", "turn <n>（最近 n 个用户回合）",
         "回退最近 n 个用户回合"),
        ("checkpoint", "checkpoint <label>（按检查点）",
         "回退到检查点"),
        ("undo", "undo [n|all]（撤销回退）", "按栈条目 scope 撤销"),
    ),
    "revert_scopes": (
        ("context", "context（仅上下文）", "只回退上下文——文件保持现状"),
        ("both", "both（文件+上下文）", "回退文件与上下文"),
        ("files", "files（仅文件）", "只恢复文件——上下文保持现状"),
    ),
    "revert_turn_counts": (
        ("1", "1 轮", "回退最近 1 个用户回合"),
        ("2", "2 轮", "回退最近 2 个用户回合"),
        ("3", "3 轮", "回退最近 3 个用户回合"),
        ("4", "4 轮", "回退最近 4 个用户回合"),
        ("5", "5 轮", "回退最近 5 个用户回合"),
    ),
    "todo_args": (
        ("list", "list [状态]", "列出任务（可按状态过滤）"),
        ("add", "add <描述>", "新增任务"),
        ("set", "set <id> <状态>", "更新任务状态"),
        ("edit", "edit <id> <新描述>", "修改任务描述"),
        ("remove", "remove <id>", "删除任务"),
    ),
    "todo_statuses": (
        ("pending", "pending", "待办"),
        ("in_progress", "in_progress", "进行中"),
        ("completed", "completed", "已完成"),
        ("cancelled", "cancelled", "已取消"),
    ),
    # `/cleanup`（PLAN-000073）：固定位置语法。op-id 第一版手动复制，不在此表。
    "cleanup_args": (
        ("status", "status [--ids]", "查看开关/自动模式/active 规则"),
        ("preview", "preview", "预览目标与字节（不写事件）"),
        ("apply", "apply", "执行清理并落 cleanup 事件"),
        ("restore", "restore", "恢复指定 op-id（落 restore 事件）"),
    ),
    # `/cleanup` 类别候选 = 能力全集（core CATEGORIES 单源）+ `all`。
    # Tab 只提示能力全集；手动执行仍由 [context.cleanup].manual_categories
    # 白名单拒绝（补全层不读取第二份配置）。
    "cleanup_categories": tuple(
        (c, c, _CLEANUP_CATEGORY_FOOTERS.get(c, "清理类别"))
        for c in CLEANUP_CATEGORIES
    ) + (
        ("all", "all", "当前 manual_categories（手动启用类别）"),
    ),
    "cleanup_scopes": (
        ("before_current", "before_current", "当前用户回合之前的历史"),
        ("older_than:12", "older_than:12",
         "超过 12 个完整回合的历史（N 可改）"),
    ),
    "reload_sources": (
        ("tools", "tools", "重载用户/智能体/渠道工具根"),
        ("mcp", "mcp", "重连/刷新全局 + active agent MCP"),
    ),
    "feishu_kinds": (
        ("chat", "chat", "群目标"),
        ("user", "user", "用户目标"),
    ),
    "config_file": (
        ("deeparche", "deeparche", "主配置 deeparche.toml"),
        ("permissions", "permissions", "权限配置 permissions.toml"),
    ),
    # `/feishu`（PLAN-000084 Task 2/3）——目标管理 + 配对固定词表
    "feishu_args": (
        ("help", "help", "显示 /feishu 用法"),
        ("targets", "targets", "目标管理"),
        ("pair", "pair", "配对目标（短 WS）"),
    ),
}



def config_completion_kind(text: str, registry: Any = None) -> str:
    """解析 `/config` 的 `--file` token 目标（不读盘、不做第二套词法）。"""
    if registry is None:
        return "deeparche"
    try:
        from deeparche.core.command_grammar import parse
        spec = registry.find_command("/config")
        grammar = getattr(spec, "grammar", None)
        if grammar is None:
            return "deeparche"
        value = str(parse(grammar, str(text or "")).flags.get("--file") or "")
        return value if value in ("deeparche", "permissions") else "deeparche"
    except Exception:                                      # noqa: BLE001
        return "deeparche"


def _rel_time(mtime: float) -> str:
    import time as _t
    d = max(0.0, _t.time() - float(mtime or 0))
    if d < 60:
        return "\u521a\u521a"
    if d < 3600:
        return f"{int(d // 60)} \u5206\u949f\u524d"
    if d < 86400:
        return f"{int(d // 3600)} \u5c0f\u65f6\u524d"
    return f"{int(d // 86400)} \u5929\u524d"


def resolve_args(source: str, *, session_mgr: Any = None,
                 sessions: list | None = None,
                 session_view: str = "",
                 providers: dict | None = None,
                 toml_config: dict | None = None,
                 active_provider: str = "",
                 agents: list | None = None,
                 efforts: list | None = None,
                 checkpoint: dict | None = None,
                 subagent_roster: list | None = None,
                 event_ids: list | None = None,
                 display_modes: list | None = None,
                 mcp_servers: list | None = None,
                 workspaces: list | None = None,
                 path_rows: list | None = None,
                 approval_ids: list | None = None,
                 skill_names: list | None = None,
                 command_names: list | None = None,
                 transcript_entries: list | None = None,
                 todo_subcommand: str = "",
                 todo_items: list | None = None,
                 feishu_subcommand: str = "",
                 feishu_target_names: list | None = None,
                 package_refs: list | None = None,
                 persistent_ids: list | None = None,
                 config_keys: list | None = None,
                 config_sections: list | None = None,
                 config_backups: list | None = None,
                 cleanup_ops: list | None = None,
                 ) -> list[tuple[str, str, str]]:
    """按 grammar 的 source 解析候选（未知/`none`/缺数据 → 空列表——静默降级）。

    **唯一候选源**（2026-09-26 S3 定稿；2026-10-03 补全链路根治）：
    调用方（CLI 补全 / 服务面候选）只提供**数据**，候选词表与语义全部在这里——
    命令 → 源 的映射由 `CommandDef.grammar` 声明，不在展示层再写一份。

    Args:
        source: grammar 节点声明的 source（本表值域见 `SOURCES`）
        session_mgr: 会话管理器（sessions——无预置列表时实时读取）
        sessions: 预置会话列表（CLI 侧传其 TTL 缓存结果，避免每键扫盘）
        session_view: `/sessions resume` 的视图（main=primary、subagent=subagent；
            all/空 = 不过滤——只影响候选，不改 handler 执行语义）
        providers: {id: ProviderSpec}（models/providers——id 名与 base_url）
        toml_config: 合并 toml（models 兜底来源：[providers.<id>].models）
        active_provider: 当前供应商 id（models 的归属）
        agents: [(名称, 描述), …]（agents——**含内置默认**，由调用方决定清单）
        efforts: 当前模型可用档位（thinking_args——给了就用它，否则用全局词表）
        checkpoint: 会话检查点字典（checkpoints/revert_undo——points/revert_stack）
        subagent_roster: 名单条目列表（dict：subagent_id/label/type/display_status/mode）
        display_modes: 显示模式词表（display_modes——单源在 cli/display_state）
    """
    # `/feishu` 子命令感知（Task 3）：targets/pair 分支 + 动态 target 名称
    if source in ("feishu_arg1", "feishu_arg2"):
        sub = str(feishu_subcommand or "").strip().lower()
        names = [str(n) for n in (feishu_target_names or []) if str(n)]
        if source == "feishu_arg1":
            if sub == "targets":
                return [
                    ("list", "list", "列出 enabled 命名目标"),
                    ("discover", "discover", "调用 list_chats 列出机器人所在群"),
                    ("test", "test", "向指定目标发送测试消息"),
                ]
            if sub == "pair":
                return [
                    ("status", "status", "查看配对状态"),
                    ("cancel", "cancel", "取消当前配对"),
                ] + [(n, n, "已有 target（编辑/重新配对）") for n in names]
            # 未知/尚未输入子命令：给全集提示（候选面不阻断输入）
            return [
                ("list", "list", "列出 enabled 命名目标"),
                ("discover", "discover", "调用 list_chats 列出机器人所在群"),
                ("test", "test", "向指定目标发送测试消息"),
                ("status", "status", "查看配对状态"),
                ("cancel", "cancel", "取消当前配对"),
            ]
        if sub == "targets":
            return [(n, n, "命名 target") for n in names]
        if sub == "pair":
            return [("chat", "chat", "群目标"), ("user", "user", "用户目标")]
        return [("chat", "chat", "群目标"), ("user", "user", "用户目标")]
    # 静态枚举候选（2026-10-03）：取值为**固定词表**的命令直接给全量候选——
    # 无需外部数据；CLI 补全器读注册表即得（唯一消费者）
    if source == "paths":
        # 路径候选由面侧只读扫描注入（CLI 仅提供 path_rows）；本层不读盘。
        return list(path_rows or [])
    _static = STATIC_ARGS
    if source in _static:
        return list(_static[source])
    if source == "thinking_args":
        # **动态优先**：调用方给出当前模型的可用档位就用它（切换模型后自动更新）；
        # 无数据才回退全局词表——本源因此不入 `_static`（避免两处定义）
        if efforts:
            return [(str(e), str(e), "思考深度档位（当前模型）") for e in efforts]
        return [(v, v, "思考深度档位") for v in ("low", "medium", "high", "max")]
    if source == "agents":
        return [(str(n), str(n), str(d or "智能体预设")[:40])
                for n, d in (agents or []) if str(n or "").strip()]
    if source == "checkpoints":
        # `/sessions revert <scope> turn <n>` 的轮数词表：1..5 在前，
        # 检查点 labels 在后（按 `points` 顺序）；footer 标明“轮数/检查点”。
        out: list[tuple[str, str, str]] = []
        for n in range(1, 6):
            out.append((str(n), str(n), "轮数（回退 N 轮）"))
        for point in (checkpoint or {}).get("points", []) or []:
            label = str((point or {}).get("label", "") or "")
            if label:
                out.append((label, label, "检查点（回退到该标签）"))
        return out
    if source == "checkpoint_labels":
        out: list[tuple[str, str, str]] = []
        for point in (checkpoint or {}).get("points", []) or []:
            label = str((point or {}).get("label", "") or "")
            if label:
                out.append((label, label, "检查点标签"))
        return out
    if source == "event_ids":
        # 可见 user turn start（唯一回滚/分叉标记）；数据由 CLI/API 从当前
        # loop/context 派生，本层只透传。
        return list(event_ids or [])
    if source == "revert_undo":
        stack = (checkpoint or {}).get("revert_stack", []) or []
        out = [(str(n), str(n), f"撤销最近 {n} 次回退")
               for n in range(1, min(len(stack), 10) + 1)]
        if stack:
            out.append(("all", "all", "撤销当前栈内全部回退"))
        return out
    if source == "subagent_roster":
        out: list[tuple[str, str, str]] = []
        for e in (subagent_roster or []):
            if not isinstance(e, dict):
                continue
            sid = str(e.get("subagent_id") or "").strip()
            if not sid:
                continue
            label = str(e.get("label") or "").strip()
            shown = label or sid
            footer = (f"{e.get('type') or '?'} · "
                      f"{e.get('display_status') or e.get('status') or '?'} · "
                      f"{e.get('mode') or '-'}")
            out.append((sid, shown, footer))
        return out
    if source == "display_modes":
        # 纯数据源：词表的**单源**在显示域（cli/display_state.DISPLAY_MODES）——
        # 这里不写第二份默认，缺数据即无候选（与其它数据源同语义）
        return [(str(m), str(m), "显示模式") for m in (display_modes or [])]
    if source == "sessions":
        out: list[tuple[str, str, str]] = []
        try:
            items = sessions
            if items is None:
                items = (session_mgr.list_sessions() if session_mgr else []) or []
            wanted = {"main": "primary",
                      "subagent": "subagent"}.get(
                          str(session_view or "").strip().lower(), "")
            for s in items or []:
                if wanted and (str(getattr(s, "agent_kind", "") or "primary")
                               != wanted):
                    continue
                sid = str(getattr(s, "session_id", "") or "")
                if not sid:
                    continue
                name = str(getattr(s, "name", "") or "")
                # label 顺序对齐 CLI 既有约定（name/id 在前 + 相对时间）
                # 字段单源：SessionMeta.last_active（CLI 既有约定；mtime 兜底）
                # C5（2026-10-16）：时间格式**单源**——`fmt_session_time`
                # （与 `/sessions`、`/sessions resume` 选择器、`/workspace tree` 同源）。
                # 此前本处用 `_rel_time`（"3 小时前"）⇒ 同一
                # `SessionMeta.last_active` **两套格式化实现**（同屏风格不一）。
                from deeparche.product.orch.actions.helpers import (
                    fmt_message_count, fmt_session_time)
                _ts = getattr(s, 'last_active', 0) or getattr(s, 'mtime', 0)
                identity = f"{name}  {sid}" if name and name != sid else sid
                label = f"{identity}  {fmt_session_time(_ts)}"
                footer = (f"{fmt_message_count(s)} msgs \u00b7 "
                          f"{getattr(s, 'role', '') or ''}")
                out.append((sid, label, footer))
        except Exception:  # noqa: BLE001 \u2014\u2014 \u5019\u9009\u9762\u4e0d\u963b\u65ad\u8f93\u5165
            return []
        return out
    if source == "package_refs":
        refs = [str(x) for x in (package_refs or []) if str(x)]
        return [(r, r, "PackageRef") for r in refs]
    if source in ("models", "providers"):
        cfg = toml_config or {}
        prov_cfg = cfg.get("providers") or {}
        ids: list[str] = []
        if active_provider and source == "models":
            ids = [active_provider]
        else:
            ids = list((providers or {}).keys()) or list(prov_cfg.keys())
        out = []
        for pid in ids:
            spec = (providers or {}).get(pid)
            base_url = str(getattr(spec, "base_url", "") or
                           (prov_cfg.get(pid) or {}).get("base_url", "") or "")
            if source == "providers":
                # label = 供应商显示名（CLI 既有 UX——spec.display；无则回退 id）
                display = str(getattr(spec, "display", "") or
                              (prov_cfg.get(pid) or {}).get("name", "") or pid)
                out.append((pid, display, base_url))
                continue
            models = list(getattr(spec, "models", None)
                          or (prov_cfg.get(pid) or {}).get("models") or [])
            default = str(getattr(spec, "default_model", "") or
                          (prov_cfg.get(pid) or {}).get("default_model", "") or "")
            seen = set()
            for m in ([default] if default else []) + models:
                m = str(m or "")
                if not m or m in seen:
                    continue
                seen.add(m)
                out.append((m, m, pid))
        return out
    if source == "mcp_servers":
        # `/mcp restart <名称>` 的第二参数位（2026-10-12）：服务器名（动态——
        # 数据由调用方从 MCPManager.list_servers() 注入）
        out = []
        for srv in (mcp_servers or []):
            name = str((srv or {}).get("name", "") or "")
            if not name:
                continue
            n_tools = int((srv or {}).get("tools", 0) or 0)
            footer = f"{n_tools} 个工具" + ("（重连中）" if (srv or {}).get("reconnecting")
                                           else "")
            out.append((name, name, footer))
        return out
    if source == "workspaces":
        # `/workspace add|use|remove|rename <路径|别名>` 的第二参数位（2026-10-12）：
        # 已登记工作区（动态——数据由调用方从 `workspaces.entries_for(work_dir)` 注入）
        out = []
        for entry in (workspaces or []):
            path = str(getattr(entry, "path", "") or "")
            if not path:
                continue
            alias = str(getattr(entry, "alias", "") or "")
            display = str(getattr(entry, "display", "") or path)
            footer = f"别名 {alias}" if alias else f"工作区（{display}）"
            out.append((path, f"{display}  {path}" if alias else path, footer))
        return out
    # ── 子菜单补齐（2026-10-17）——动态源（数据全部由调用方注入）─────────────
    if source == "approval_ids":
        # 待批审批 id：`/decide <id>` 与 `/pending [<id>]` **共用**（一次投入两处受益）。
        # 此前 `/decide` 位 0 显式声明为 `"none"`（占位＝承认该位有候选概念却选择
        # 不给）⇒ 用户只能靠 `/pending` 抄 id。条目容忍 str / dict 两种形态。
        out: list[tuple[str, str, str]] = []
        for item in (approval_ids or []):
            if isinstance(item, dict):
                aid = str(item.get("id", "") or "")
                tool = str(item.get("tool", "") or item.get("tool_name", "") or "")
                who = str(item.get("requester", "") or "")
            else:
                aid, tool, who = str(item or ""), "", ""
            if not aid:
                continue
            out.append((aid, aid, " · ".join(x for x in (tool, who) if x)
                        or "待批审批"))
        return out
    if source == "skill_names":
        # `/skills show <名称>` 位 1（`/skills search <词>` 是自由文本，不给候选）。
        out = []
        for item in (skill_names or []):
            if isinstance(item, dict):
                name = str(item.get("name", "") or "")
                desc = str(item.get("description", "") or "")
            elif isinstance(item, (tuple, list)) and len(item) >= 1:
                name = str(item[0] or "")
                desc = str(item[1] or "") if len(item) > 1 else ""
            else:
                name, desc = str(item or ""), ""
            if not name:
                continue
            out.append((name, name, desc[:40] or "技能"))
        return out
    if source == "command_names":
        # `/help <命令>` 位 0：命令清单**就是注册表自身**（调用方注入，零新数据源）。
        out = []
        for item in (command_names or []):
            if isinstance(item, (tuple, list)) and len(item) >= 1:
                name = str(item[0] or "")
                hlp = str(item[1] or "") if len(item) > 1 else ""
            else:
                name, hlp = str(item or ""), ""
            if not name:
                continue
            out.append((name, name, hlp[:60] or "命令"))
        return out
    if source == "transcript_args":
        # `/t [<N>|all]`：`all` 是 handle_transcript 内的**设计字面量**（此前无候选）；
        # 其余给近期输出条目 id（数据由调用方从 OutputHistory 注入）。
        out = [("all", "all", "全部输出")]
        for item in (transcript_entries or []):
            if isinstance(item, dict):
                eid = str(item.get("id", "") or "")
                label = str(item.get("label", "") or "")
            elif isinstance(item, (tuple, list)) and len(item) >= 1:
                eid = str(item[0] or "")
                label = str(item[1] or "") if len(item) > 1 else ""
            else:
                eid, label = str(item or ""), ""
            if not eid:
                continue
            out.append((eid, eid, label[:40] or "输出条目"))
        return out
    if source == "feishu_targets":
        return [(str(n), str(n), "已有 target")
                for n in (feishu_target_names or []) if str(n)]
    if source == "persistent_ids":
        out = []
        for item in (persistent_ids or []):
            if isinstance(item, dict):
                eid = str(item.get("id", "") or "")
                level = str(item.get("level", "user") or "user")
                preview = str(item.get("text", "") or "").replace("\n", " ")[:36]
            else:
                eid, level, preview = str(item or ""), "", ""
            if eid:
                out.append((eid, eid, f"{level} · {preview}".strip(" ·")))
        return out
    if source in ("config_keys", "config_sections", "config_backups",
                  "cleanup_ops"):
        rows = {"config_keys": config_keys, "config_sections": config_sections,
                "config_backups": config_backups,
                "cleanup_ops": cleanup_ops}[source] or []
        footer = {"config_keys": "配置键", "config_sections": "配置节",
                  "config_backups": "配置备份",
                  "cleanup_ops": "cleanup op"}[source]
        out = []
        if source == "config_sections":
            out.append(("packages", "packages", "包目录/来源/状态"))
        for item in rows:
            if isinstance(item, dict):
                value = (item.get("value") or item.get("id") or
                         item.get("op_id") or item.get("name") or
                         item.get("path") or "")
                label = str(item.get("label") or value)
                detail = str(item.get("footer") or footer)
            elif isinstance(item, (tuple, list)):
                value = item[0] if item else ""
                label = item[1] if len(item) > 1 else value
                detail = item[2] if len(item) > 2 else footer
            else:
                value = label = str(item or "")
                detail = footer
            if str(value):
                out.append((str(value), str(label), str(detail)))
        return out
    if source == "todo_ids":
        out = []
        for item in (todo_items or []):
            if not isinstance(item, dict):
                continue
            tid = str(item.get("id", "") or "")
            if not tid:
                continue
            status = str(item.get("status", "") or "pending")
            desc = str(item.get("description", "") or "")
            out.append((tid, f"{tid} · {status} · {desc}",
                        f"{status} · {desc}"))
        return out
    return []
