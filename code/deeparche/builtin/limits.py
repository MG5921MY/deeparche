"""
内置工具默认值单源（2026-09-13——工具默认与信息可见性批次·子任务 A/B）。

设计（平台/产品分层契约——ROADMAP §零）：
- 工具级默认值**唯一声明**在本模块（禁止在工具实现里散点写死）；
- 平台零约定：本模块只提供数值，**不发明目录、不读配置**——目录（dump_dir）
  与预算覆盖由装配方显式传入；
- 内核零依赖：仅标准库；工具（builtin）与内核（core）都不反向依赖本模块。

`0 = 不限制` 平台语义：涉及上限的工具参数以 0/负数表示"不限"，
归一化统一走 `resolve_limit`（None → 默认；<=0 → 0=不限）。

维护规则：修改默认值只改本文件；对应用户可见文档：
deeparche.example.toml `[tools]` 注释与 docs/extending.md。
"""

from __future__ import annotations

from dataclasses import dataclass

from deeparche.core.media import MEDIA_MAX_BASE64_MB
from deeparche.core.tools import DEFAULT_RESULT_TRUNCATE_CHARS


@dataclass(frozen=True)
class ToolLimits:
    """工具级默认值（唯一声明处）。

    字段与《工具默认与信息可见性重构方案 V3》§三推荐值一一对应。
    """

    def __post_init__(self) -> None:
        # memory footer_reserve 语义：<0 按 0（单源归一，消费端无需重复判断）
        if self.memory_footer_reserve < 0:
            object.__setattr__(self, "memory_footer_reserve", 0)

    # 与内核截断预算对齐（工具落盘判断；产品经 [tools] result_truncate_limit
    # 同值映射到内核 loop 与本对象——两条消费面保持同步）
    # 工具结果预算默认值 = 内核截断预算单源（core.tools——2026-09-14 收敛：
    # 此前本处硬编码 20000 与内核重复，两处漂移即"同源不同值"）
    result_budget: int = DEFAULT_RESULT_TRUNCATE_CHARS

    # file_read：默认行数（<=0 = 全部行——分页页脚给续读方式）
    # 2026-10-19（用户裁定）：500 → 2000（大文件少一次续读往返）
    read_default_lines: int = 2000
    # file_read：分页页脚预算余量（保证页脚不被内核截断）
    read_footer_reserve: int = 256

    # file_grep：结果条数（0=不限）/ 单文件字节上限（0=不限）/ 单行显示字符
    # 2026-10-19（用户裁定）：200→1000 / 10MiB→50MiB / 200→1000
    grep_max_results: int = 1000
    grep_file_max_bytes: int = 50 * 1024 * 1024
    grep_line_max_chars: int = 1000

    # file_glob：结果条数（0=不限）
    # 2026-10-19（用户裁定）：500 → 2000
    glob_max_results: int = 2000

    # webfetch：超时 / 响应字节（0=不限，另有硬上限）/ 提取文本字符（0=不限）
    # 2026-10-19（用户裁定）：30→60s / 2MiB→10MiB
    webfetch_timeout_s: float = 60.0
    webfetch_max_bytes: int = 10 * 1024 * 1024
    webfetch_hard_max_bytes: int = 50 * 1024 * 1024
    webfetch_max_chars: int = 0
    # 0.44.0 批次 B：redirect 上限 / 请求 body 上限（硬上限见 webfetch_tool）
    webfetch_max_redirects: int = 3
    webfetch_max_body_bytes: int = 2 * 1024 * 1024
    # SSRF 目的地策略：私网预检开关（false = 完全关闭 DNS/IP 预检）+ 信任名单
    # （条目语法/归一/匹配唯一实现见 webfetch_tool）
    webfetch_block_private_addresses: bool = True
    webfetch_allowed_private_hosts: tuple[str, ...] = ()

    # shell：默认超时（0=不限）/ 失败详情字符上限
    # 2026-10-19（用户裁定）：120 → 600s（长构建/长测试不再被默认杀掉）
    shell_default_timeout_s: float = 600.0
    shell_error_detail_chars: int = 2000

    # web_search（0.44.0）：provider 请求/结果归一化预算
    websearch_timeout_s: float = 15.0
    websearch_max_bytes: int = 1024 * 1024
    websearch_max_results: int = 5
    websearch_max_chars: int = 4000
    websearch_snippet_chars: int = 500

    # 媒体附件 base64 大小上限（MB）——2026-10-19（用户裁定）提配置面：
    # file_read 的媒体门控用它。默认 = 协议官方上限（`core.media.MEDIA_MAX_BASE64_MB`
    # = 50MB，MiMo 官方三模态一致）。
    # ⚠ **往上调无实际效果**：协议层（`llm/media.PROTOCOL_MODALITIES` 的 limits_mb）
    # 仍按官方上限门控 ⇒ 超过它的附件会被替换为占位文本。本键的实用方向是**收紧**。
    media_max_base64_mb: int = MEDIA_MAX_BASE64_MB

    # repo_map：token 预算 / 扫描文件数上限
    # 2026-10-19（用户裁定）：2048→8192 / 500→2000
    repo_map_token_budget: int = 8192
    repo_map_max_files: int = 2000
    # 0.44.0 批次 B：单文件解析上限（防止大文件拖死扫描）
    repo_map_max_file_bytes: int = 2 * 1024 * 1024

    # skills：skill_get 资源文件清单条数（超出可见计数）
    # 2026-10-19（用户裁定）：10 → 50
    skill_file_list_max: int = 50
    # skills：skill_list / skill_search 默认页大小（**0 = 不限=全部一页**）
    # 2026-09-15 语义重定位（工具描述不再内嵌名册——"描述=契约，数据=调用"）：
    # 现为**默认分页大小**，用户可调；`top`/`offset` 参数始终可用（显式
    # top=0 仍可取全部——默认开放 ≠ 不可调；特殊场景收紧用）。
    skill_name_list_max: int = 0
    # MCP：mcp_list / mcp_changes 默认页大小（0 = 不限；与上一字段对称）
    mcp_list_page_size: int = 0
    # MCP：lazy 暴露阈值（**0 = 禁用=始终全量注册**——默认开放；>0 时该
    # 服务器工具数超阈值则不注册独立工具，经 mcp_find 检索+激活——用户
    # 显式开启才"少注册"；产品 [mcp] lazy_threshold 映射到本字段）
    mcp_lazy_threshold: int = 0
    # 能力变更记录（skills/mcp 增删改）：按名称聚合表的条数上限
    # （0 = 不限——默认开放；特殊场景可收紧，超出丢最旧）
    change_log_max: int = 0

    # tools_audit：审计输出默认页大小（0 = 不限；[tools.goal].audit_page_size）
    tools_audit_page_size: int = 200
    # model_info：模型目录默认页大小（0 = 不限；[tools.model_info].page_size）
    model_info_page_size: int = 200
    # todo：list 默认页大小（0 = 不限；[tools.todo].list_limit）
    todo_list_limit: int = 200
    # memory / memory_docs（统一记忆工具）：[tools.memory] 四键单源——
    # search_limit（search 默认条数，0=不限）/ snippet_chars（命中片段字符上限）/
    # file_max_bytes（memory_docs 单文档字节上限，0=不限；扫描剪枝与 read 校验）/
    # footer_reserve（结果预算中页脚保留字符数；<0 按 0）
    memory_search_limit: int = 10
    memory_snippet_chars: int = 400
    memory_docs_file_max_bytes: int = 2 * 1024 * 1024
    memory_footer_reserve: int = 512

    # persistent：persistent_add 内容校验阈值（tokens——超限拒绝并提示
    # 锚点化；2026-09-16 F12 收归：此前默认 2048 散落 5 处声明）
    # 2026-10-19（用户裁定）：2048 → 8192（大块注入不再被直接拒绝）
    persistent_max_tokens: int = 8192
    # persistent 聚合预算（0.45.8 / R3）：全部注入合计上限（tokens）——
    # 单条仍受 persistent_max_tokens；聚合防"多条短注入累积膨胀"。
    persistent_total_max_tokens: int = 16384
    # subagent：session_info 默认条数 / list_subagents 默认条数
    # （2026-09-16 F12 收归：此前硬编码 50/30 于工具实现内）
    # 2026-10-19（用户裁定）：50/30 → 200/100——⚠ 必须与
    # `orch/subagent_sessions.py` 的 `_SESSION_LIMIT_FALLBACK` /
    # `_LIST_LIMIT_FALLBACK` 同值（orch 不得依赖 builtin ⇒ 有意保留两份，
    # 由 `tests/test_limits_single_source.py` 双向断言锁定）
    subagent_session_limit: int = 200
    subagent_list_limit: int = 100

    # 注：MCP 超时（握手 timeout / 工具调用 tool_timeout）单源在
    # core.types.MCPServerConfig（per-server 可配 [[mcp.servers]]）——
    # 本表单不重复声明（2026-09-13 用户裁决 Q7：删除冗余字段）


def resolve_limit(value: int | float | None, default: int | float) -> int | float:
    """上限参数归一化：None → 默认；<=0 → 0（不限）；其余原值。"""
    if value is None:
        return default
    return 0 if value <= 0 else value
