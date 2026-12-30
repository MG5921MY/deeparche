"""slash 命令补全 resolver（CLI/API **同一入口**）。

输入：完整输入文本 + 光标 + 注册表 + `CompletionView` + 可选本地命令 spec。
输出：命令名或参数候选（value/label/footer）+ 当前前缀/位置。

语法只在 `core.command_grammar`；本模块不做第二套词法/子命令表，也不读盘。

active（当前生效标记）由**命令持有者**通过 `CommandDef.extensions` 的固定
产品命名空间（`COMPLETION_EXTENSION_KEY`）提供 provider；本模块只把只读
`CompletionContext` 传给 provider 并按候选值过滤——runtime 不维护命令名单。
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


#: 产品补全语义在 `CommandDef.extensions` 中的固定命名空间。
#: core 只保存 opaque extensions；本模块（产品编排）是唯一解释方。
COMPLETION_EXTENSION_KEY = "deeparche.product.completion"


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
    active: tuple[str, ...] = ()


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


def _active_provider(spec: Any) -> Any:
    """当前 CommandDef 自有的 active provider（无/非法 ⇒ None）。

    extensions 是 core 的 opaque 槽；本函数只读固定产品命名空间。
    """
    extensions = getattr(spec, "extensions", None)
    if not isinstance(extensions, Mapping):
        return None
    section = extensions.get(COMPLETION_EXTENSION_KEY)
    if not isinstance(section, Mapping):
        return None
    provider = section.get("active")
    return provider if callable(provider) else None


def _active_values(spec: Any, view: CompletionView, command: str,
                   sources: Iterable[str], text: str,
                   rows: Iterable[tuple[str, str, str]]) -> tuple[str, ...]:
    """当前生效候选值——由**当前命令自己的 extensions provider** 提供。

    runtime 不维护 command/source 名单；provider 无/异常/值不在候选中 ⇒
    不标记（候选面不得阻断输入，也不伪造当前值）。
    """
    provider = _active_provider(spec)
    if provider is None:
        return ()
    values = {str(value) for value, _label, _footer in rows}
    out: list[str] = []
    for source in sources:
        try:
            produced = provider(view.context, str(command), str(source),
                                str(text or ""))
            active = tuple(str(value) for value in (produced or ())
                           if str(value))
        except Exception:                                  # noqa: BLE001
            continue
        for value in active:
            if value in values and value not in out:
                out.append(value)
    return tuple(out)


def _cursor_token(tokens: list[Token], cursor: int) -> tuple[int, Token]:
    """定位 cursor 所在 token（完整文本 token 列表上的光标位置）。

    落回 token 内/末尾时返回该完整 token；cursor 在 token 间空白时按
    tokenizer 末尾空 token 同语义返回 `(cursor, cursor)` 空 token（不误选
    光标后的 token）。只在既有 token 列表上做位置选择，不复刻词法规则。
    """
    if not tokens:
        return 0, Token("", cursor, cursor)
    for i, token in enumerate(tokens):
        if token.start <= cursor <= token.end:
            return i, token
    before = sum(1 for token in tokens if token.end < cursor)
    return before, Token("", cursor, cursor)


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
    token_index, current_token = _cursor_token(tokens, cursor)
    if token_index == 0:
        # 光标仍在命令名 token 内/末尾（或命令名之前）——命令模式行为不变。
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
    # 相对 args 的当前 token；过滤/视图只看 cursor 前文本（完整 raw 只供 span）。
    current = max(0, token_index - 1)
    if not args:
        return CompletionResult("args", head.value, None, "", (), False)
    filter_text = raw[:cursor]
    prefix = _value_prefix(raw, current_token, cursor)
    node, pos_count, pending, invalid, used, flag_nodes = _walk_node(
        grammar, args, current)
    if invalid:
        return CompletionResult("args", head.value, pos_count, prefix, (), False)
    if pending is not None:
        if not prefix or not _is_flag(prefix):
            if pending.value_free_text or not pending.value_source:
                return CompletionResult("args", head.value, pos_count, prefix, (), False)
            rows = _filter(_rows_for_source(view, pending.value_source, filter_text), prefix)
            return CompletionResult(
                "args", head.value, pos_count, prefix, tuple(rows), False,
                active=_active_values(spec, view, head.value,
                                      (pending.value_source,), filter_text, rows))

    if _is_flag(prefix):
        rows = _flag_rows(flag_nodes, used)
        return CompletionResult("args", head.value, pos_count, prefix,
                                tuple(_filter(rows, prefix)), False)

    # 当前 token 为空：子命令/下一位位置参数；若已消耗自由文本，则 flags。
    if not prefix:
        if node.subcommands and pos_count == 0:
            rows = list(_sub_rows(node, view, filter_text))
            sources: list[str] = []
            if node.label_source:
                sources.append(node.label_source)
            if node.positionals:
                arg = node.positionals[0]
                if ((not arg.free_text or arg.source == "paths")
                        and arg.source):
                    rows.extend(_rows_for_source(view, arg.source, filter_text))
                    sources.append(arg.source)
            return CompletionResult(
                "args", head.value, pos_count, "", tuple(rows), False,
                active=_active_values(spec, view, head.value, sources,
                                      filter_text, rows))
        if pos_count < len(node.positionals):
            arg = node.positionals[pos_count]
            if arg.choices and (not arg.source or arg.source in ("", "none")):
                rows = [(str(c), str(c), str(arg.footer or ""))
                        for c in arg.choices]
                return CompletionResult(
                    "args", head.value, pos_count, "", tuple(rows), False)
            if ((arg.free_text and arg.source != "paths")
                    or not arg.source or arg.source in ("", "none")):
                # 自由文本位显式无边：不把 flags 混进自由文本候选。
                return CompletionResult("args", head.value, pos_count, "", (), False)
            rows = _rows_for_source(view, arg.source, filter_text)
            return CompletionResult(
                "args", head.value, pos_count, "", tuple(rows), False,
                active=_active_values(spec, view, head.value, (arg.source,),
                                      filter_text, rows))
        if node.rest == "free_text":
            return CompletionResult("args", head.value, pos_count, "", (), False)
        rows = _flag_rows(flag_nodes, used)
        return CompletionResult("args", head.value, pos_count, "", tuple(rows), False)

    if node.subcommands and pos_count == 0:
        # 已完整打出子命令（无尾空格）⇒ 不再回吐同名候选，等用户输入下一位。
        if prefix.lower() in node.subcommands:
            return CompletionResult("args", head.value, pos_count, prefix,
                                    (), False)
        rows = _sub_rows(node, view, filter_text)
        sources: list[str] = []
        if node.label_source:
            sources.append(node.label_source)
        if node.positionals:
            arg = node.positionals[0]
            if ((not arg.free_text or arg.source == "paths")
                    and arg.source):
                rows.extend(_rows_for_source(view, arg.source, filter_text))
                sources.append(arg.source)
        filtered = _filter(rows, prefix)
        return CompletionResult(
            "args", head.value, pos_count, prefix, tuple(filtered), False,
            active=_active_values(spec, view, head.value, sources,
                                  filter_text, filtered))
    if pos_count < len(node.positionals):
        arg = node.positionals[pos_count]
        if arg.choices and (not arg.source or arg.source in ("", "none")):
            rows = [(str(c), str(c), str(arg.footer or ""))
                    for c in arg.choices]
            return CompletionResult(
                "args", head.value, pos_count, prefix,
                tuple(_filter(rows, prefix)), False)
        if ((arg.free_text and arg.source != "paths")
                or not arg.source or arg.source in ("", "none")):
            return CompletionResult("args", head.value, pos_count, prefix, (), False)
        rows = _rows_for_source(view, arg.source, filter_text)
        filtered = _filter(rows, prefix)
        return CompletionResult(
            "args", head.value, pos_count, prefix, tuple(filtered), False,
            active=_active_values(spec, view, head.value, (arg.source,),
                                  filter_text, filtered))
    if node.rest == "free_text":
        return CompletionResult("args", head.value, pos_count, prefix, (), False)
    rows = _flag_rows(flag_nodes, used)
    return CompletionResult("args", head.value, pos_count, prefix,
                            tuple(_filter(rows, prefix)), False)


def resolve_completion(text: str, cursor: int | None, registry: Any,
                       view: CompletionView,
                       extra_commands: Iterable[Any] = ()) -> CompletionResult:
    r"""resolver 公共入口：补齐**当前 raw token 完整 span**（含 opening quote）。

    `tokens` 来自完整 raw（核心 tokenizer 单源），`token_start/token_end`
    覆盖完整 raw token（引号/反斜杠字面/空格/未闭合引号；cursor 在 token
    内或末尾结果一致）；`prefix` 与过滤仍只取 cursor 前文本。`raw_prefix`
    是 token.start 到 cursor 的原文（插入层替换整个 raw token）。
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
    _, token = _cursor_token(tokens, cursor)
    raw_prefix = raw[token.start:cursor] if token.start <= cursor else ""
    return replace(result, token_start=token.start, token_end=token.end,
                   raw_prefix=raw_prefix)


__all__ = ["COMPLETION_EXTENSION_KEY", "CompletionResult",
           "resolve_completion"]
