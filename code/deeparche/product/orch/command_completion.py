"""slash 命令补全 resolver（CLI/API **同一入口**）。

输入：完整输入文本 + 光标 + 注册表 + `CompletionView` + 可选本地命令 spec。
输出：命令名或参数候选（value/label/footer）+ 当前前缀/位置。

语法只在 `core.command_grammar`；本模块不做第二套词法/子命令表，也不读盘。
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any, Iterable, Mapping

from deeparche.core.command_grammar import (
    CommandGrammar,
    FlagSpec,
    Token,
    tokenize,
)
from deeparche.product.orch.command_args import config_completion_kind
from deeparche.product.orch.completion_view import CompletionView


@dataclass(frozen=True)
class CompletionResult:
    mode: str                         # "command" | "args" | ""
    command: str
    position: int | None
    prefix: str
    rows: tuple[tuple[str, str, str], ...]
    unknown_command: bool = False
    token_start: int = 0
    token_end: int = 0
    raw_prefix: str = ""


def _command_specs(registry: Any, extra: Iterable[Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if registry is not None:
        for name in registry.command_names():
            spec = registry.find_command(name)
            if spec is not None:
                out[str(name)] = spec
    for spec in extra or ():
        name = str(getattr(spec, "name", "") or "")
        if name:
            out[name] = spec
    return out


def _flag_for(node: CommandGrammar, value: str) -> FlagSpec | None:
    low = value.lower()
    for flag in node.flags.values():
        if low == flag.name.lower() or low in {a.lower() for a in flag.aliases}:
            return flag
    return None


def _is_flag(value: str) -> bool:
    return value.startswith("-") and value != "-"
def _flag_for_stack(stack: list[CommandGrammar],
                    value: str) -> FlagSpec | None:
    for node in reversed(stack):
        flag = _flag_for(node, value)
        if flag is not None:
            return flag
    return None


def _flag_rows(stack: list[CommandGrammar], used: set[str]
               ) -> list[tuple[str, str, str]]:
    rows: list[tuple[str, str, str]] = []
    seen: set[str] = set()
    for node in stack:
        for flag in node.flags.values():
            if flag.name in seen:
                continue
            seen.add(flag.name)
            if not flag.repeatable and flag.name in used:
                continue
            rows.append((flag.name, f"--{flag.name.lstrip('-')}", "flag"))
    return rows


def _value_prefix(raw: str, token: Token, cursor: int) -> str:
    """光标在 token 中间时，过滤值用**光标前**的值部分。"""
    if cursor <= token.start:
        return ""
    cap = min(cursor, token.end)
    offset = max(0, cap - token.start)
    if token.quoted and raw[token.start:token.start + 1] in ("'", '"'):
        offset = max(0, offset - 1)
    return token.value[:min(len(token.value), offset)]




def _rows_for_source(view: CompletionView, source: str,
                     text: str) -> list[tuple[str, str, str]]:
    return view.source_rows(source, text) if source else []


def _sub_rows(node: CommandGrammar, view: CompletionView,
              text: str) -> list[tuple[str, str, str]]:
    labels: dict[str, tuple[str, str]] = {}
    if node.label_source:
        for value, label, footer in _rows_for_source(
                view, node.label_source, text):
            labels[str(value)] = (str(label), str(footer))
    return [(name, labels.get(name, (name, ""))[0],
             labels.get(name, (name, ""))[1])
            for name in node.subcommands]


def _filter(rows: Iterable[tuple[str, str, str]], prefix: str
            ) -> list[tuple[str, str, str]]:
    low = str(prefix or "").lower()
    return [(str(v), str(l), str(f)) for v, l, f in rows
            if not low or low in str(v).lower() or low in str(l).lower()]


def _current_index(tokens: list[Token], cursor: int) -> int:
    if not tokens:
        return 0
    for i, token in enumerate(tokens):
        if token.start <= cursor <= token.end:
            return i
    return len(tokens) - 1


def _walk_node(grammar: CommandGrammar, tokens: list[Token],
               current: int) -> tuple[CommandGrammar, int, FlagSpec | None,
                                      bool, set[str], list[CommandGrammar]]:
    """走 `tokens[:current]`，返回 node/位次/pending/invalid/已用 flag/flag 链。"""
    node = grammar
    stack: list[CommandGrammar] = [grammar]
    pos = 0
    pending: FlagSpec | None = None
    invalid = False
    used: set[str] = set()
    free_active = False
    repeat_active = False
    i = 0
    while i < current:
        token = tokens[i]
        if _is_flag(token.value):
            flag = _flag_for_stack(stack, token.value)
            if flag is not None:
                used.add(flag.name)
                if flag.takes_value:
                    if i + 1 < current:
                        i += 2
                        continue
                    pending = flag
                    i += 1
                    continue
                i += 1
                continue
        if node.subcommands and pos == 0 and not free_active:
            sub = node.subcommands.get(token.value.lower())
            if sub is not None:
                node = sub
                stack.append(sub)
                i += 1
                continue
        if pos < len(node.positionals):
            arg = node.positionals[pos]
            pos += 1
            free_active = bool(arg.free_text)
            repeat_active = bool(arg.repeatable)
            i += 1
            continue
        if free_active or repeat_active:
            i += 1
            continue
        if node.rest == "free_text":
            i += 1
            continue
        invalid = True
        i += 1
    return node, pos, pending, invalid, used, stack


def _resolve_completion(text: str, cursor: int | None, registry: Any,
                        view: CompletionView,
                        extra_commands: Iterable[Any] = ()) -> CompletionResult:
    raw = str(text or "")
    if cursor is None:
        cursor = len(raw)
    cursor = max(0, min(int(cursor), len(raw)))
    if not raw.lstrip().startswith("/"):
        return CompletionResult("", "", None, "", (), False)

    specs = _command_specs(registry, extra_commands)
    tokens = tokenize(raw, cursor=cursor)
    if not tokens:
        return CompletionResult("command", "", None, "", (), False)
    head = tokens[0]
    head_prefix = raw[head.start:cursor] if cursor >= head.start else head.value
    if len(tokens) == 1:
        # 还在命令名（无参数 token）
        rows = [(name, name, str(getattr(spec, "help", "") or ""))
                for name, spec in sorted(specs.items())]
        return CompletionResult(
            "command", "", None, head_prefix, tuple(_filter(rows, head_prefix)),
            False)
    if head.value not in specs:
        return CompletionResult("args", head.value, None, head.value, (), True)
    spec = specs[head.value]
    grammar = getattr(spec, "grammar", None)
    if grammar is None:
        return CompletionResult("args", head.value, None, "", (), False)

    args = tokens[1:]
    # 相对 args 的当前 token
    current = max(0, _current_index(tokens, cursor) - 1)
    if not args:
        return CompletionResult("args", head.value, None, "", (), False)
    current_token = args[min(current, len(args) - 1)]
    prefix = _value_prefix(raw, current_token, cursor)
    node, pos_count, pending, invalid, used, flag_nodes = _walk_node(
        grammar, args, current)
    if invalid:
        return CompletionResult("args", head.value, pos_count, prefix, (), False)
    if pending is not None:
        if not prefix or not _is_flag(prefix):
            if pending.value_free_text or not pending.value_source:
                return CompletionResult("args", head.value, pos_count, prefix, (), False)
            rows = _filter(_rows_for_source(view, pending.value_source, raw), prefix)
            return CompletionResult("args", head.value, pos_count, prefix,
                                    tuple(rows), False)

    if _is_flag(prefix):
        rows = _flag_rows(flag_nodes, used)
        return CompletionResult("args", head.value, pos_count, prefix,
                                tuple(_filter(rows, prefix)), False)

    # 当前 token 为空：子命令/下一位位置参数；若已消耗自由文本，则 flags。
    if not prefix:
        if node.subcommands and pos_count == 0:
            rows = list(_sub_rows(node, view, raw))
            if node.positionals:
                arg = node.positionals[0]
                if ((not arg.free_text or arg.source == "paths")
                        and arg.source):
                    rows.extend(_rows_for_source(view, arg.source, raw))
            return CompletionResult("args", head.value, pos_count, "", tuple(rows), False)
        if pos_count < len(node.positionals):
            arg = node.positionals[pos_count]
            if ((arg.free_text and arg.source != "paths")
                    or not arg.source or arg.source in ("", "none")):
                # 自由文本位显式无边：不把 flags 混进自由文本候选。
                return CompletionResult("args", head.value, pos_count, "", (), False)
            rows = _rows_for_source(view, arg.source, raw)
            return CompletionResult("args", head.value, pos_count, "", tuple(rows), False)
        if node.rest == "free_text":
            return CompletionResult("args", head.value, pos_count, "", (), False)
        rows = _flag_rows(flag_nodes, used)
        return CompletionResult("args", head.value, pos_count, "", tuple(rows), False)

    if node.subcommands and pos_count == 0:
        # 已完整打出子命令（无尾空格）⇒ 不再回吐同名候选，等用户输入下一位。
        if prefix.lower() in node.subcommands:
            return CompletionResult("args", head.value, pos_count, prefix,
                                    (), False)
        rows = _sub_rows(node, view, raw)
        if node.positionals:
            arg = node.positionals[0]
            if ((not arg.free_text or arg.source == "paths")
                    and arg.source):
                rows.extend(_rows_for_source(view, arg.source, raw))
        return CompletionResult("args", head.value, pos_count, prefix,
                                tuple(_filter(rows, prefix)), False)
    if pos_count < len(node.positionals):
        arg = node.positionals[pos_count]
        if ((arg.free_text and arg.source != "paths")
                or not arg.source or arg.source in ("", "none")):
            return CompletionResult("args", head.value, pos_count, prefix, (), False)
        rows = _rows_for_source(view, arg.source, raw)
        return CompletionResult("args", head.value, pos_count, prefix,
                                tuple(_filter(rows, prefix)), False)
    if node.rest == "free_text":
        return CompletionResult("args", head.value, pos_count, prefix, (), False)
    rows = _flag_rows(flag_nodes, used)
    return CompletionResult("args", head.value, pos_count, prefix,
                            tuple(_filter(rows, prefix)), False)


def resolve_completion(text: str, cursor: int | None, registry: Any,
                       view: CompletionView,
                       extra_commands: Iterable[Any] = ()) -> CompletionResult:
    r"""resolver 公共入口：补齐**当前 raw token span**（含 opening quote）。

    `prefix` 仍是 token.value 前缀（用于值过滤）；`token_start/raw_prefix`
    是插入层元数据：替换整个 raw token 才能避免 `""C:\A B"` 双 opening quote。
    """
    result = _resolve_completion(text, cursor, registry, view, extra_commands)
    if result.mode != "args":
        return result
    raw = str(text or "")
    if cursor is None:
        cursor = len(raw)
    cursor = max(0, min(int(cursor), len(raw)))
    tokens = tokenize(raw, cursor=cursor)
    if not tokens:
        return result
    idx = _current_index(tokens, cursor)
    token = tokens[min(max(idx, 0), len(tokens) - 1)]
    raw_prefix = raw[token.start:cursor] if token.start <= cursor else ""
    return replace(result, token_start=token.start, token_end=token.end,
                   raw_prefix=raw_prefix)


__all__ = ["CompletionResult", "resolve_completion"]
