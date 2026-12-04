"""slash 命令语法：纯数据 + lexer/parser（**core 纯净**）。

设计边界（OUT-420）：
- 本模块不认识任何**产品命令/数据源**；只描述语法形状与 source 标识串；
- 不读文件/配置/会话；不执行 shell；无第三方依赖；
- `source` 的值域和解析器在 product/orch/command_args.py；
- 命令注册表（CommandDef）持有唯一 grammar；CLI/API 只消费同一解析结果。

语法节点允许：
- 子命令树（每个子命令可有独立位置参数/flag）；
- positionals（可 repeatable / free_text）；
- flags（可任意位置；takes_value 的值可来自 source 或自由文本）；
- `rest="free_text"` 表示显式无边自由文本（**不得用 None 当“无候选”**）。

词法规则（与 shell 无关，**Windows 路径安全**）：
- 单/双引号包裹一个 token；引号内空格保留；
- **反斜杠是普通字面字符**（不转义、不丢弃；Windows 路径逐字节保留）；
- 引号本身不进入 token 值；未闭合引号保留 `closed=False`，由命令语义
  fail-visible（不静默吞读）；
- 光标所在 token 通过 `tokenize(..., cursor=)` 保留位置；
- 末尾空格产生一个空 token（补全“下一位”）。

`quote_token` 是补全插入值的唯一引号 helper：含空白/引号的值用引号包住；
label/显示仍用原始值。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Iterable, Mapping


@dataclass(frozen=True)
class Token:
    value: str
    start: int
    end: int
    quoted: bool = False
    closed: bool = True


@dataclass(frozen=True)
class ArgSpec:
    """一个位置参数位。"""

    name: str
    source: str = "none"       # "none" = 显式无候选（**不是**未声明）
    required: bool = False
    repeatable: bool = False
    free_text: bool = False    # 显式自由文本：无候选
    footer: str = ""
    #: 固定取值集（空 = 不校验）；用于 invalid_choice 的统一校验。
    choices: tuple[str, ...] = ()


@dataclass(frozen=True)
class FlagSpec:
    """一个 flag；`value_source` / `value_free_text` 二选一。"""

    name: str
    aliases: tuple[str, ...] = ()
    takes_value: bool = False
    value_source: str = ""
    value_free_text: bool = False
    required: bool = False
    repeatable: bool = False
    #: 取值集（空 = 不校验）；用于 invalid_choice 的统一校验。
    choices: tuple[str, ...] = ()
    #: 与任何位置参数互斥（如 `--ids` 与 `<id>`）。
    exclusive_with_positionals: bool = False


@dataclass(frozen=True)
class CommandGrammar:
    """命令语法节点；顶层与子命令节点同型。"""

    subcommands: Mapping[str, "CommandGrammar"] = field(default_factory=dict)
    flags: Mapping[str, FlagSpec] = field(default_factory=dict)
    positionals: tuple[ArgSpec, ...] = ()
    default_subcommand: str | None = None
    rest: str | None = None                 # "free_text" | None
    allow_flags_anywhere: bool = True
    #: 子命令候选的 label/footer 来源（可选；值域同 ArgSpec.source）。
    #: 只影响展示文案，不影响语法/取值；空 = value 作为 label。
    label_source: str = ""

    @classmethod
    def empty(cls) -> "CommandGrammar":
        return cls()


@dataclass(frozen=True)
class ParseIssue:
    """声明式解析失败（typed——展示层/退出码只认 code，不做字符串判断）。"""

    code: str
    message: str
    token: str = ""


@dataclass(frozen=True)
class ParsedArgs:
    subcommands: tuple[str, ...]
    positionals: tuple[str, ...]
    flags: Mapping[str, object]
    free_text: str = ""
    invalid: bool = False
    errors: tuple[ParseIssue, ...] = ()


@dataclass(frozen=True)
class CommandResult:
    """命令执行结果（所有命令的单一结果类型）。"""

    status: str                         # ok | user_error | internal_error | unknown_command
    code: str = ""
    message: str = ""

    @property
    def ok(self) -> bool:
        return self.status == "ok"

    @property
    def exit_code(self) -> int:
        if self.status == "ok":
            return 0
        if self.status == "internal_error":
            return 1
        return 2

    @classmethod
    def ok_result(cls, message: str = "") -> "CommandResult":
        return cls("ok", "", message)

    @classmethod
    def user_error(cls, code: str, message: str) -> "CommandResult":
        return cls("user_error", code, message)

    @classmethod
    def internal_error(cls, code: str, message: str) -> "CommandResult":
        return cls("internal_error", code, message)

    @classmethod
    def unknown_command(cls, message: str) -> "CommandResult":
        return cls("unknown_command", "unknown_command", message)


def tokenize(text: str, cursor: int | None = None) -> list[Token]:
    """把一行 slash 命令切成 token；光标只用于标记/空尾 token。

    `cursor` 不参与切词；它只影响末尾空 token 的生成（光标在末尾空格后）。
    """
    source = str(text or "")
    if cursor is not None:
        cursor = max(0, min(int(cursor), len(source)))
    out: list[Token] = []
    i = 0
    n = len(source)
    while i < n:
        while i < n and source[i].isspace():
            i += 1
        if i >= n:
            break
        start = i
        quote = ""
        if source[i] in ("'", '"'):
            quote = source[i]
            i += 1
        closed = not bool(quote)
        chars: list[str] = []
        while i < n:
            ch = source[i]
            if quote:
                if ch == quote:
                    closed = True
                    i += 1
                    break
                # Windows 反斜杠字面保留（不转义下一个字符）
                chars.append(ch)
                i += 1
                continue
            if ch.isspace():
                break
            chars.append(ch)
            i += 1
        if quote and i >= n and not closed:
            closed = False
        out.append(Token("".join(chars), start, i,
                         quoted=bool(quote), closed=closed))
    if cursor is not None:
        # 光标在末尾空白/刚进入下一位 ⇒ 空 token；光标恰好压在 token 末尾
        # （没有空格）仍是该 token，不能误判为“下一位”。
        if not out or out[-1].end < cursor:
            out.append(Token("", cursor, cursor))
    return out


def has_unclosed_quote(tokens: Iterable[Token]) -> bool:
    return any(not token.closed for token in tokens)


def quote_token(value: str) -> str:
    """补全插入值的唯一引号规则（含空白/引号才 quoting；反斜杠不转义）。

    `label`/展示仍用原始值；本函数只用于**插入文本**。值同时含单双引号时
    无法用当前无转义词法安全表示，返回原值（调用方应避免这种候选）。
    """
    text = str(value or "")
    if not text:
        return '""'
    if not any(ch.isspace() or ch in ("'", '"') for ch in text):
        return text
    if '"' not in text:
        return f'"{text}"'
    if "'" not in text:
        return f"'{text}'"
    return text


def path_rest(text: str) -> str | None:
    """把 `raw` 解析成单路径的 rest（未闭合引号 ⇒ None）。

    `/cd`、`/workspace add|use` 允许未加引号的空格：多个 token 用**原值**
    重新以单空格连接（不是二次 shell 解析；反斜杠已原样保留）。
    """
    tokens = tokenize(text)
    if has_unclosed_quote(tokens):
        return None
    return " ".join(token.value for token in tokens)


def G(*, subs: Mapping[str, "CommandGrammar"] | None = None,
      flags: Iterable[FlagSpec] = (),
      positionals: Iterable[ArgSpec] = (),
      default_subcommand: str | None = None,
      rest: str | None = None,
      allow_flags_anywhere: bool = True,
      label_source: str = "") -> CommandGrammar:
    """声明 helper（避免每个注册点重复 dict 构造样板）。"""
    return CommandGrammar(
        subcommands=dict(subs or {}),
        flags={f.name: f for f in flags},
        positionals=tuple(positionals),
        default_subcommand=default_subcommand,
        rest=rest,
        allow_flags_anywhere=allow_flags_anywhere,
        label_source=label_source,
    )


def A(source: str = "none", *, name: str = "arg", required: bool = False,
      repeatable: bool = False, free_text: bool = False,
      footer: str = "", choices: Iterable[str] = ()) -> ArgSpec:
    return ArgSpec(name, source, required=required, repeatable=repeatable,
                   free_text=free_text or source in ("", "none"),
                   footer=footer, choices=tuple(choices))


def F(name: str, *, aliases: Iterable[str] = (), takes_value: bool = False,
      value_source: str = "", value_free_text: bool = False,
      required: bool = False, repeatable: bool = False,
      choices: Iterable[str] = (),
      exclusive_with_positionals: bool = False) -> FlagSpec:
    return FlagSpec(name, tuple(aliases), takes_value,
                    value_source, value_free_text, required, repeatable,
                    tuple(choices), exclusive_with_positionals)


def _flag_for_stack(stack: list[CommandGrammar],
                    name: str) -> FlagSpec | None:
    """子命令链上继承父级 flag（flag 在子命令后仍可达）。"""
    for node in reversed(stack):
        flag = _flag_for(node, name)
        if flag is not None:
            return flag
    return None


def _flag_for(spec: CommandGrammar, name: str) -> FlagSpec | None:
    low = name.lower()
    for flag in spec.flags.values():
        if low == flag.name.lower() or low in {a.lower() for a in flag.aliases}:
            return flag
    return None


def _is_flag_token(token: Token) -> bool:
    return token.value.startswith("-") and token.value not in ("-", "--")


def _append_flag(flags: dict[str, object], spec: FlagSpec, value: object) -> None:
    key = spec.name
    if spec.repeatable:
        current = flags.get(key)
        if not isinstance(current, list):
            current = [] if current is None else [current]
            flags[key] = current
        current.append(value)
    else:
        flags[key] = value


def _issue(errors: list[ParseIssue], code: str, message: str,
           token: str = "") -> None:
    """追加一条 typed 解析错误（同一 token 不重复刷屏）。"""
    if errors and errors[-1].code == code and errors[-1].token == token:
        return
    errors.append(ParseIssue(code, message, token))


def _choice_ok(value: str, choices: Iterable[str]) -> bool:
    values = tuple(choices)
    if not values:
        return True
    low = str(value or "").lower()
    return any(low == str(choice).lower() for choice in values)


def _choice_message(name: str, value: str, choices: Iterable[str]) -> str:
    return (f"参数取值非法：{name}={value!r}"
            f"（可选：{'|'.join(str(c) for c in choices)}）")


def parse(spec: CommandGrammar, text: str) -> ParsedArgs:
    """解析完整 slash 命令，并在同一规格上做**结构性校验**。

    解析器只做语法/声明约束；不执行业务语义。任何未知子命令、未知选项、
    缺少取值、多余位置参数、非法枚举值都进入 `errors`（typed code），
    由命令分发层统一映射为 CommandResult.user_error。
    """
    tokens = tokenize(text)
    if has_unclosed_quote(tokens):
        issue = ParseIssue("unexpected_argument", "引号未闭合——请补全引号后重试")
        return ParsedArgs((), (), {}, "", True, (issue,))
    if tokens and tokens[0].value.startswith("/"):
        tokens = tokens[1:]
    node = spec
    stack: list[CommandGrammar] = [spec]
    subs: list[str] = []
    pos: list[str] = []
    flags: dict[str, object] = {}
    errors: list[ParseIssue] = []
    free_idx: int | None = None
    repeatable_idx: int | None = None
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if any(n.allow_flags_anywhere for n in stack) and _is_flag_token(tok):
            flag = _flag_for_stack(stack, tok.value)
            if flag is None:
                _issue(errors, "unexpected_argument",
                       f"未知选项：{tok.value}", tok.value)
                i += 1
                continue
            if flag.exclusive_with_positionals and pos:
                _issue(errors, "unexpected_argument",
                       f"选项 {flag.name} 不能与位置参数同时使用", tok.value)
            if flag.takes_value:
                if i + 1 >= len(tokens) or (
                        _is_flag_token(tokens[i + 1])
                        and _flag_for_stack(stack, tokens[i + 1].value)
                        is not None):
                    _issue(errors, "missing_value",
                           f"缺少取值：{flag.name}", tok.value)
                    _append_flag(flags, flag, "")
                    i += 1
                    continue
                value = tokens[i + 1].value
                if not _choice_ok(value, flag.choices):
                    _issue(errors, "invalid_choice",
                           _choice_message(flag.name, value, flag.choices), value)
                _append_flag(flags, flag, value)
                i += 2
            else:
                _append_flag(flags, flag, True)
                i += 1
            continue
        if node.subcommands and not pos:
            sub = node.subcommands.get(tok.value.lower())
            if sub is not None:
                subs.append(tok.value.lower())
                node = sub
                stack.append(sub)
                i += 1
                continue
            # 子命令节点同时声明了位置参数时（如 /feishu pair <name>），
            # 非子命令 token 是位置参数，不误判为 unknown_subcommand。
            if not node.positionals and node.rest != "free_text":
                _issue(errors, "unknown_subcommand",
                       f"未知子命令：{tok.value}"
                       f"（可用：{'|'.join(node.subcommands)}；"
                       "用法：/help 查看该命令参数）", tok.value)
                break
        if any(bool(flags.get(name)) for name, flag in (
                (f.name, f) for n in stack for f in n.flags.values())
               if flag.exclusive_with_positionals):
            _issue(errors, "unexpected_argument",
                   f"位置参数不能与互斥选项同时使用：{tok.value}", tok.value)
            i += 1
            continue
        idx = len(pos)
        if idx < len(node.positionals):
            arg = node.positionals[idx]
            if not arg.free_text and not _choice_ok(tok.value, arg.choices):
                _issue(errors, "invalid_choice",
                       _choice_message(arg.name, tok.value, arg.choices),
                       tok.value)
            pos.append(tok.value)
            if arg.free_text:
                free_idx = idx
            if arg.repeatable:
                repeatable_idx = idx
            i += 1
            continue
        if free_idx is not None:
            pos[free_idx] = f"{pos[free_idx]} {tok.value}".strip()
            i += 1
            continue
        if repeatable_idx is not None:
            pos.append(tok.value)
            i += 1
            continue
        if node.rest == "free_text":
            pos.append(tok.value)
            i += 1
            continue
        _issue(errors, "unexpected_argument",
               f"多余参数：{tok.value}", tok.value)
        break
    # 必填位置参数 / 必填 flag：只在没有结构错误时补报（一次一条，避免刷屏）。
    if not errors:
        for index, arg in enumerate(node.positionals):
            if arg.required and (index >= len(pos) or not pos[index].strip()):
                _issue(errors, "missing_value",
                       f"缺少参数：{arg.name}", arg.name)
                break
        for group in stack:
            if errors:
                break
            for flag in group.flags.values():
                if flag.required and flag.name not in flags:
                    _issue(errors, "missing_value",
                           f"缺少取值：{flag.name}", flag.name)
                    break
    free = " ".join(pos[len(node.positionals):]) if node.rest == "free_text" else ""
    return ParsedArgs(tuple(subs), tuple(pos), flags, free, bool(errors),
                      tuple(errors))


__all__ = [
    "Token", "ArgSpec", "FlagSpec", "CommandGrammar", "ParsedArgs",
    "ParseIssue", "CommandResult",
    "tokenize", "parse", "has_unclosed_quote", "quote_token", "path_rest",
    "G", "A", "F",
]
