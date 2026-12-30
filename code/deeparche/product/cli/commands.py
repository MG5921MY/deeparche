"""
CLI 命令处理器模块

本模块提供 CLI 命令处理函数。

设计原理：
- 命令处理：CLI 本地命令表（LOCAL_COMMANDS——/help 已归命令注册表）与转录查看（/t）
- 转录查看：查看历史输出

核心组件：
- LOCAL_COMMANDS：仅 CLI 的本地操作清单（补全 + /help 本地段单源）
- handle_transcript：处理 /t 命令

使用场景：
- CLI 本地命令与转录查看
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from deeparche.core.command_grammar import A, G, CommandGrammar
from deeparche.product.cli.history import OutputHistory

# ANSI 颜色（单源——cli/colors.py；此处 re-export 保持既有 import 路径兼容）
from deeparche.product.cli.colors import DIM, CYAN, GREEN, YELLOW, RED, RESET


# 展示本地命令清单（单源——2026-09-10 命令面收敛；
# P2 2026-09-25：/help 已入命令注册表——本表只留**仅 CLI** 的本地操作）：
# 补全清单（cli/input_stack._all_command_names）与 /help 的「本地命令」段
# 共用本表。
@dataclass(frozen=True)
class LocalCommandSpec:
    name: str
    help: str
    grammar: CommandGrammar
    #: opaque 扩展槽（与 core.CommandDef.extensions 同语义）；CLI 展示层
    #: resolver 装配 local 命令自有 provider，core 不解释。
    extensions: Mapping[str, Any] | None = None


LOCAL_SPECS: dict[str, LocalCommandSpec] = {
    "/quit": LocalCommandSpec("/quit", "退出（/exit、/q 同义）", G()),
    "/exit": LocalCommandSpec("/exit", "退出", G()),
    "/q": LocalCommandSpec("/q", "退出", G()),
    "/clear": LocalCommandSpec("/clear", "清屏", G()),
    "/display": LocalCommandSpec(
        "/display", "切换显示模式（compact/normal/verbose）",
        G(positionals=(A("display_modes", name="mode"),))),
    "/t": LocalCommandSpec(
        "/t", "查看输出转录（0 基编号 #N；/t N | /t all | /N 快捷）",
        G(positionals=(A("transcript_args", name="entry"),))),
}

#: 展示清单从 spec 派生（LOCAL_COMMANDS 不再是第二份手写表）。
LOCAL_COMMANDS: dict[str, str] = {
    name: spec.help for name, spec in LOCAL_SPECS.items()
}


def handle_transcript(args: str, history: OutputHistory) -> None:
    """处理 /t 命令。

    参数：
        args: 命令参数
        history: 输出历史
    """
    if not args:
        # /t → 最近一条
        entry = history.get_last()
        if entry:
            _print_transcript_entry(entry)
        else:
            print(f"{DIM}  没有可查看的输出{RESET}")
    elif args == "all":
        # /t all → 全部
        entries = history.get_all()
        if entries:
            print(f"{DIM}  所有输出 ({len(entries)} 条)：{RESET}")
            for entry in entries:
                _print_transcript_entry(entry, brief=True)
        else:
            print(f"{DIM}  没有可查看的输出{RESET}")
    else:
        # /t N → 第 N 条
        try:
            entry_id = int(args)
            entry = history.get(entry_id)
            if entry:
                _print_transcript_entry(entry)
            else:
                print(f"{RED}  输出 #{entry_id} 不存在"
                      f"（N 为 0 基编号 #N；/t | /t <N> | /t all）{RESET}")
        except ValueError:
            print(f"{RED}  用法: /t | /t <N> | /t all"
                  f"（N 为 0 基编号 #N；/t 0 或 /0 查第一条）{RESET}")


def _print_transcript_entry(entry, brief: bool = False) -> None:
    """打印一条转录条目。

    参数：
        entry: 输出条目
        brief: 是否简要模式
    """
    type_label = {
        "reasoning": "💭 思考",
        "tool_call": "🔧 工具调用",
        "tool_result": "📋 工具结果",
        "agent_reply": "🤖 回复",
        "error": "❌ 错误",
        "system": "⚙️ 系统",
    }.get(entry.entry_type, entry.entry_type)

    name_str = f" ({entry.metadata.get('name', '')})" if entry.metadata.get("name") else ""

    if brief:
        # 简要模式：只显示前 2 行
        preview = entry.preview(2)
        print(f"{DIM}  #{entry.entry_id} {type_label}{name_str}: {preview}{RESET}")
    else:
        # 完整模式
        print(f"{DIM}  ━━━ #{entry.entry_id} {type_label}{name_str} ━━━{RESET}")
        print(f"  {entry.full()}")
        print(f"{DIM}  ━━━━━━━━━━━━━━━━━━━━━━━━━━━{RESET}")
