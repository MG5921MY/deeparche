"""命令面平台 parser（tree-sitter Bash/PowerShell；best-effort，不是完整 shell）。

输出 core `CommandSurface`（segments/observation/raw/fragments/opaque/diagnostics）。
parser 只观察，不裁决：普通 argv 为 complete；wrapper payload 为 nested；
encoded/file 为 opaque；grammar/动态/不可用为 failed/partial/dynamic/unavailable。
unobservable 策略由 approval 层按配置裁决；parser 不直接产生 ask/deny。
"""

from __future__ import annotations

import re
import shlex
from typing import Any

from deeparche.core.command_surface import (
    CommandSegment,
    CommandSurface,
    Observation,
    OpaquePayload,
    ParseDiagnostic,
    Redirect,
    canonical_redirect_target,
)
from deeparche.core.permission import Rule, evaluate_command_surface as _evaluate_rules


class CommandParserUnavailable(RuntimeError):
    """parser 依赖/grammar 不可用（fail-visible；不得偷偷回退 scanner）。"""


def _normalize_shell(shell: str | None) -> str:
    text = str(shell or "auto").strip().lower()
    if "pwsh" in text or "powershell" in text:
        return "pwsh"
    if text == "cmd" or text.endswith("cmd.exe"):
        return "cmd"
    return "posix"


def _value(node: Any) -> str:
    text = node.text.decode("utf-8", errors="replace")
    kind = node.type
    if kind in ("string", "raw_string", "ansi_c_string", "translated_string",
                "string_literal", "expandable_string_literal",
                "array_literal_expression"):
        try:
            parts = shlex.split(text, posix=True)
            if len(parts) == 1:
                return parts[0]
        except ValueError:
            pass
        if len(text) >= 2 and text[0] == text[-1] and text[0] in "'\"":
            return text[1:-1]
    return text


def _walk(node: Any):
    yield node
    for child in node.children:
        yield from _walk(child)


def _basename(value: str) -> str:
    name = str(value or "").replace("\\", "/").rsplit("/", 1)[-1]
    low = name.casefold()
    for suffix in (".exe", ".com", ".bat", ".cmd"):
        if low.endswith(suffix):
            return name[:-len(suffix)].casefold()
    return name.casefold()


_BASH_REDIRECT_OPS = frozenset({
    ">", ">>", ">|", "&>", ">&", "&>>", "<", "<<", "<<<", "<>"})

_SUDO_VALUE_OPTS = frozenset({
    "-u", "--user", "-g", "--group", "-p", "--prompt", "-C",
    "--close-from", "-U", "--other-user", "-h", "--host", "-r",
    "--role", "-t", "--type", "-T", "--command-timeout",
    "-D", "--chdir",
})
_SUDO_FLAG_OPTS = frozenset({
    "-n", "--non-interactive", "-E", "--preserve-env", "-H",
    "--set-home", "-S", "--stdin", "-k", "--reset-timestamp",
    "-K", "--remove-timestamp", "-V", "--version", "--help",
})
_ENV_VALUE_OPTS = frozenset({
    "-u", "--unset", "-C", "--chdir", "-S", "--split-string",
})
_ENV_FLAG_OPTS = frozenset({
    "-i", "--ignore-environment", "-0", "--null", "-v", "--debug",
    "--help", "--version",
})
_COMMAND_FLAG_OPTS = frozenset({"-p", "-v", "-V", "--help"})
_NOHUP_FLAG_OPTS = frozenset({"--help", "--version"})


def _flag_letters(values: frozenset[str]) -> frozenset[str]:
    return frozenset(v[1:] for v in values
                     if v.startswith("-") and not v.startswith("--")
                     and len(v) == 2)


_SUDO_FLAG_LETTERS = _flag_letters(_SUDO_FLAG_OPTS)
_ENV_FLAG_LETTERS = _flag_letters(_ENV_FLAG_OPTS)
_COMMAND_FLAG_LETTERS = _flag_letters(_COMMAND_FLAG_OPTS)
_NOHUP_FLAG_LETTERS = _flag_letters(_NOHUP_FLAG_OPTS)

_PWSH_ENCODED = frozenset({
    "-enc", "-encodedcommand", "-encodedarguments", "-e",
})
_PWSH_FILE = frozenset({"-f", "-fi", "-file"})



def _quote_payload(tokens: list[str], shell: str) -> str:
    """把嵌套 payload argv 重新拼成可解析字符串（保引号边界）。"""
    if len(tokens) == 1:
        # -c 后通常是一个完整命令串；原样交给 nested parser，不能整体加引号。
        return tokens[0]
    if shell == "cmd":
        def q(text: str) -> str:
            if any(ch in text for ch in ' \t"&|<>'):
                return '"' + text.replace('"', '\\"') + '"'
            return text
        return " ".join(q(t) for t in tokens)
    try:
        return shlex.join(tokens)
    except Exception:  # noqa: BLE001
        return " ".join(tokens)


def _op_text(command_node: Any) -> str:
    for child in command_node.children:
        if child.type in _BASH_REDIRECT_OPS:
            return child.text.decode("utf-8", errors="replace")
    return ">"


def _redirects_bash(command_node: Any) -> tuple[Redirect, ...]:
    out: list[Redirect] = []
    cur = command_node.parent
    while cur is not None:
        if cur.type == "redirected_statement":
            for child in cur.children:
                if child.type != "file_redirect":
                    continue
                dest = child.child_by_field_name("destination")
                if dest is not None:
                    out.append(Redirect(
                        canonical_redirect_target(_value(dest)),
                        _op_text(child) or ">"))
        if cur.type == "program":
            break
        cur = cur.parent
    return tuple(out)


def _redirects_pwsh(command_node: Any) -> tuple[Redirect, ...]:
    out: list[Redirect] = []
    for node in _walk(command_node):
        if node.type != "redirection":
            continue
        op = ">"
        target = ""
        for child in node.children:
            if child.type == "file_redirection_operator":
                op = child.text.decode("utf-8", errors="replace")
            elif child.type == "redirected_file_name":
                target = canonical_redirect_target(
                    child.text.decode("utf-8", errors="replace"))
        if target:
            out.append(Redirect(target, op or ">"))
    return tuple(out)


def _bash_argv(command_node: Any) -> tuple[str, ...]:
    argv: list[str] = []
    name = command_node.child_by_field_name("name")
    if name is not None:
        argv.append(_value(name))
    for arg in command_node.children_by_field_name("argument"):
        argv.append(_value(arg))
    return tuple(x for x in argv if x != "")


def _pwsh_argv(command_node: Any) -> tuple[str, ...]:
    argv: list[str] = []
    name = command_node.child_by_field_name("command_name")
    if name is not None:
        argv.append(_value(name))
    for child in command_node.children:
        if child.type != "command_elements":
            continue
        for item in child.children:
            if item.type in ("command_argument_sep", "redirection"):
                continue
            if item.type in ("generic_token", "command_parameter", "number",
                             "variable", "array_literal_expression",
                             "string_literal", "expandable_string_literal"):
                argv.append(_value(item))
    return tuple(x for x in argv if x != "")


def _assignment(token: str) -> bool:
    head, sep, _ = token.partition("=")
    return bool(sep and head.replace("_", "a").isalnum() and head[:1].isalpha())


def _split_string_argv(value: str | None) -> list[str] | None:
    """`env -S/--split-string` 值归一：去一层外层引号后 argv 拆分。

    只做 argv 拆分，不是 shell 执行器；失败/空返回 None（调用方置 partial）。
    """
    text = str(value or "").strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "'\"":
        text = text[1:-1]
    if not text:
        return None
    try:
        argv = shlex.split(text, posix=True)
    except ValueError:
        return None
    return argv or None


def _wrapper_options(head: str, rest: list[str]
                     ) -> tuple[list[str], bool, str | None]:
    """显式 wrapper 选项表；短选项大小写敏感；返回 (rest, bad, split)。"""
    if head in ("sudo", "env", "command", "nohup"):
        value_opts = (_SUDO_VALUE_OPTS if head == "sudo"
                      else _ENV_VALUE_OPTS if head == "env" else frozenset())
        flag_opts = (_SUDO_FLAG_OPTS if head == "sudo"
                     else _ENV_FLAG_OPTS if head == "env"
                     else _COMMAND_FLAG_OPTS if head == "command"
                     else _NOHUP_FLAG_OPTS)
        flag_letters = (_SUDO_FLAG_LETTERS if head == "sudo"
                        else _ENV_FLAG_LETTERS if head == "env"
                        else _COMMAND_FLAG_LETTERS if head == "command"
                        else _NOHUP_FLAG_LETTERS)
    else:
        return rest, False, None
    idx = 0
    split_value: str | None = None
    while idx < len(rest):
        token = rest[idx]
        if token == "--":
            return rest[idx + 1:], False, split_value
        if token.startswith("--"):
            name = token.split("=", 1)[0].casefold()
            value: str | None = None
            if "=" in token:
                name, value = token.split("=", 1)
                name = name.casefold()
                idx += 1
            elif name in value_opts:
                if idx + 1 < len(rest):
                    value = rest[idx + 1]
                    idx += 2
                else:
                    idx += 1
                if head == "env" and name in ("-s", "--split-string"):
                    split_value = value
                continue
            elif name in flag_opts:
                idx += 1
                continue
            else:
                return [], True, split_value
            if head == "env" and name in ("-s", "--split-string"):
                split_value = value
            continue
        if token.startswith("-") and token != "-":
            key = token[:2]  # 大小写敏感；-H != -h, -C != -c
            if key in value_opts:
                if len(token) > 2:
                    value = token[2:]
                    idx += 1
                elif idx + 1 < len(rest):
                    value = rest[idx + 1]
                    idx += 2
                else:
                    value = None
                    idx += 1
                if head == "env" and key == "-S":
                    split_value = value
                continue
            if token in flag_opts:
                idx += 1
                continue
            # 能证明全部字符都是 no-value flag 才跳过；否则 partial
            letters = token[1:]
            if letters and all(c in flag_letters for c in letters):
                idx += 1
                continue
            return [], True, split_value
        if head == "env" and _assignment(token):
            idx += 1
            continue
        break
    return rest[idx:], False, split_value
def _space_bare_commas(command: str) -> str:
    """PowerShell grammar 0.13.0 的兼容修复：裸逗号前补空格。"""
    out: list[str] = []
    quote: str | None = None
    i = 0
    while i < len(command):
        ch = command[i]
        if quote is not None:
            out.append(ch)
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch in ("'", '"'):
            quote = ch
            out.append(ch)
            i += 1
            continue
        if ch == ",":
            if out and not out[-1].isspace():
                out.append(" ")
            out.append(",")
            i += 1
            while i < len(command) and command[i] in " \t":
                i += 1
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _unclosed_quote(text: str) -> bool:
    quote: str | None = None
    escaped = False
    for ch in text:
        if escaped:
            escaped = False
            continue
        if ch in ("\\", "`"):
            escaped = True
            continue
        if quote is None and ch in ("'", '"'):
            quote = ch
        elif quote == ch:
            quote = None
    return quote is not None


def _has_dynamic(text: str, argv: tuple[str, ...]) -> bool:
    if argv and _basename(argv[0]) in ("eval", "iex", "invoke-expression"):
        return True
    single = False
    escaped = False
    for ch in text or "":
        if escaped:
            escaped = False
            continue
        if ch == "\\":
            escaped = True
            continue
        if ch == "'":
            single = not single
            continue
        if not single and ch in ("$", "`"):
            return True
    return False


def _combine_status(outer: str, nested: tuple[CommandSurface, ...]) -> str:
    statuses = [outer] + [n.observation.status for n in nested]
    if "unavailable" in statuses:
        return "unavailable"
    if "partial" in statuses:
        return "partial"
    if "failed" in statuses:
        return "mixed" if "complete" in statuses else "failed"
    if "opaque" in statuses:
        return "mixed" if "complete" in statuses else "opaque"
    if "dynamic" in statuses:
        return "mixed" if len(set(statuses)) > 1 else "dynamic"
    return "complete"


def _surface_status(segments: tuple[CommandSegment, ...], *,
                    grammar_error: bool, raw: str
                    ) -> tuple[str, list[ParseDiagnostic]]:
    diagnostics: list[ParseDiagnostic] = []
    statuses = [seg.observation.status for seg in segments]
    if grammar_error:
        diagnostics.append(ParseDiagnostic(
            "grammar", "tree-sitter 报告语法错误"))
    if not segments and raw.strip():
        status = "failed"
        if not diagnostics:
            diagnostics.append(ParseDiagnostic(
                "no_segment", "未识别到可执行命令段"))
    elif not segments:
        status = "complete"
    elif "partial" in statuses:
        status = "partial"
    elif "mixed" in statuses:
        status = "mixed"
    elif "failed" in statuses and "complete" in statuses:
        status = "mixed"
    elif "opaque" in statuses and "complete" in statuses:
        status = "mixed"
    elif "failed" in statuses:
        status = "failed"
    elif "opaque" in statuses:
        status = "opaque"
    elif "dynamic" in statuses:
        status = "dynamic"
    else:
        status = "complete"
    if grammar_error and status == "complete":
        status = "partial"
    return status, diagnostics


def _strip_wrappers(argv: tuple[str, ...], shell: str, depth: int
                    ) -> tuple[tuple[str, ...], tuple[str, ...],
                               tuple[CommandSurface, ...], str,
                               tuple[OpaquePayload, ...],
                               tuple[str, ...],
                               tuple[ParseDiagnostic, ...]]:
    """剥离确认的 payload wrapper；无 payload 的普通 argv 保持 complete。"""
    if depth > 4:
        return ((), (), (), "opaque",
                (OpaquePayload(_basename(argv[0]) if argv else "", "other",
                               "wrapper 嵌套超过静态观察深度",
                               " ".join(argv)),),
                argv, (ParseDiagnostic("depth", "wrapper 嵌套超过静态观察深度"),))
    core = list(argv)
    wrappers: list[str] = []
    nested: list[CommandSurface] = []
    opaque: list[OpaquePayload] = []
    diagnostics: list[ParseDiagnostic] = []
    while core and _assignment(core[0]):
        core.pop(0)
    if not core:
        return (), (), (), "complete", (), (), ()
    head = _basename(core[0])
    rest = core[1:]
    if head in ("sudo", "env", "command", "nohup"):
        stripped, bad, split_value = _wrapper_options(head, rest)
        if bad or (not stripped and split_value is None):
            # 未知 wrapper 选项/无 payload：按普通命令观察，不冒充结构不明。
            return tuple(argv), (), (), "complete", (), tuple(argv), ()
        wrappers.append(head)
        core = stripped
        if split_value is not None:
            split_argv = _split_string_argv(split_value)
            if not split_argv:
                return (tuple(argv), tuple(wrappers), (), "failed", (),
                        tuple(argv), (ParseDiagnostic(
                            "wrapper_payload", "env -S payload 无法拆分"),))
            core = split_argv + list(core)
        if head in ("sudo", "env"):
            while core and _assignment(core[0]):
                core.pop(0)
        if not core:
            return (tuple(argv), (), (), "complete", (), tuple(argv), ())
        head = _basename(core[0])
        rest = core[1:]
    if head in ("bash", "sh", "zsh", "dash"):
        for idx, token in enumerate(rest):
            if token.startswith("-") and not token.startswith("--") and "c" in token[1:]:
                if idx + 1 >= len(rest):
                    return (tuple(argv), (head,), (), "failed", (), (head,),
                            (ParseDiagnostic("missing_payload",
                                             f"{head} -c 缺少 payload"),))
                nested.append(_parse(rest[idx + 1], "posix", depth + 1))
                return ((), (head,), tuple(nested), "complete", (), (head,),
                        tuple(diagnostics))
        return tuple(argv), (), (), "complete", (), tuple(argv), ()
    if head in ("pwsh", "powershell"):
        for idx, token in enumerate(rest):
            low = token.casefold()
            if low in ("-command", "-c"):
                if idx + 1 >= len(rest):
                    return (tuple(argv), (head,), (), "failed", (), (head,),
                            (ParseDiagnostic("missing_payload",
                                             f"{head} -Command 缺少 payload"),))
                payload = _quote_payload(rest[idx + 1:], "pwsh")
                nested.append(_parse(payload, "pwsh", depth + 1))
                return ((), (head,), tuple(nested), "complete", (), (head,),
                        tuple(diagnostics))
            if low in _PWSH_ENCODED:
                opaque.append(OpaquePayload(head, "encoded",
                                            "PowerShell -EncodedCommand",
                                            token + (" " + rest[idx + 1]
                                                     if idx + 1 < len(rest)
                                                     else "")))
                return (tuple(argv), (head,), (), "opaque",
                        tuple(opaque), tuple(argv), tuple(diagnostics))
            if low in _PWSH_FILE:
                payload = rest[idx + 1] if idx + 1 < len(rest) else ""
                opaque.append(OpaquePayload(head, "file",
                                            "PowerShell -File", payload))
                return (tuple(argv), (head,), (), "opaque",
                        tuple(opaque), tuple(argv), tuple(diagnostics))
        return tuple(argv), (), (), "complete", (), tuple(argv), ()
    if head == "cmd":
        for idx, token in enumerate(rest):
            low = token.casefold()
            if low in ("/c", "/k"):
                if idx + 1 >= len(rest):
                    return (tuple(argv), (head,), (), "failed", (), (head,),
                            (ParseDiagnostic("missing_payload",
                                             "cmd /c 缺少 payload"),))
                payload = _quote_payload(rest[idx + 1:], "cmd")
                nested.append(_parse(payload, "cmd", depth + 1))
                return ((), (head,), tuple(nested), "complete", (), (head,),
                        tuple(diagnostics))
        return tuple(argv), (), (), "complete", (), tuple(argv), ()
    return tuple(core), (), (), "complete", (), tuple(core), ()


def _collect(root: Any, shell: str, depth: int) -> tuple[CommandSegment, ...]:
    segments: list[CommandSegment] = []
    for node in _walk(root):
        if node.type != "command":
            continue
        raw = node.text.decode("utf-8", errors="replace")
        if shell == "posix":
            argv = _bash_argv(node)
            redirects = _redirects_bash(node)
        else:
            argv = _pwsh_argv(node)
            redirects = _redirects_pwsh(node)
        if not argv:
            continue
        core, wrappers, nested, status, opaque, fragments, diagnostics = (
            _strip_wrappers(argv, shell, depth))
        status = _combine_status(status, nested)
        if status not in ("opaque", "failed") and _has_dynamic(raw, core or argv):
            status = "dynamic"
        obs = Observation(status=status, fragments=tuple(fragments),
                          diagnostics=tuple(diagnostics), raw=raw)
        segments.append(CommandSegment(
            argv=core, redirects=redirects, wrappers=wrappers,
            nested=nested, observation=obs, raw=raw,
            opaque_payloads=opaque))
    return tuple(segments)


def _parse(command: str, shell: str, depth: int = 0) -> CommandSurface:
    raw = command or ""
    if _unclosed_quote(raw):
        diag = (ParseDiagnostic("unclosed_quote", "引号未闭合"),)
        return CommandSurface(
            shell=shell, observation=Observation(
                "failed", (), diag, raw), raw=raw, diagnostics=diag)
    try:
        from tree_sitter import Parser
        from tree_sitter_language_pack import get_language
    except Exception as exc:  # noqa: BLE001
        raise CommandParserUnavailable(
            f"命令解析器不可用（tree-sitter/language pack 导入失败）：{exc}"
        ) from exc
    language = "powershell" if shell in ("pwsh", "cmd") else "bash"
    try:
        parser = Parser(get_language(language))
    except Exception as exc:  # noqa: BLE001
        raise CommandParserUnavailable(
            f"命令解析器不可用（grammar {language} 加载失败）：{exc}"
        ) from exc
    parse_text = raw
    root = parser.parse(parse_text.encode("utf-8")).root_node
    if root.has_error and shell != "posix" and "," in parse_text:
        fixed = _space_bare_commas(parse_text)
        if fixed != parse_text:
            fixed_root = parser.parse(fixed.encode("utf-8")).root_node
            if not fixed_root.has_error:
                root = fixed_root
                parse_text = fixed
    segments = _collect(root, "posix" if shell == "posix" else "pwsh", depth)
    status, diagnostics = _surface_status(
        segments, grammar_error=root.has_error, raw=raw)
    if shell == "cmd" and re.search(
            r"(?i)(?:[&|]|\b(?:if|for|goto|call|start)\b)", raw):
        status = "partial"
        diagnostics.append(ParseDiagnostic(
            "cmd_control", "cmd 控制结构/组合命令未静态解析"))
    fragments: list[str] = []
    opaque: list[OpaquePayload] = []
    all_diagnostics = list(diagnostics)
    for seg in segments:
        for diag in seg.observation.diagnostics:
            if diag not in all_diagnostics:
                all_diagnostics.append(diag)
        for fragment in seg.observation.fragments:
            if fragment and fragment not in fragments:
                fragments.append(fragment)
        opaque.extend(seg.opaque_payloads)
        for sub in seg.nested:
            for fragment in sub.fragments:
                if fragment and fragment not in fragments:
                    fragments.append(fragment)
            opaque.extend(sub.opaque_payloads)
            for diag in sub.diagnostics:
                if diag not in all_diagnostics:
                    all_diagnostics.append(diag)
    return CommandSurface(
        shell=shell, segments=tuple(segments),
        observation=Observation(status, tuple(fragments),
                                tuple(all_diagnostics), raw),
        raw=raw, diagnostics=tuple(all_diagnostics),
        opaque_payloads=tuple(opaque), fragments=tuple(fragments))


def parse_command_surface(command: str, shell: str | None = "auto"
                          ) -> CommandSurface:
    """解析命令为 CommandSurface；parser 不可用返回 unavailable（raw 保留）。"""
    name = _normalize_shell(shell)
    try:
        return _parse(command, name, 0)
    except CommandParserUnavailable as exc:
        raw = command or ""
        diag = (ParseDiagnostic("unavailable", str(exc)),)
        return CommandSurface(
            shell=name, observation=Observation("unavailable", (), diag, raw),
            raw=raw, diagnostics=diag)


def evaluate_command_surface(action: str, command: str,
                             shell: str | None = "auto",
                             rules: Any = (), *,
                             base_dir: str | None = None) -> Any:
    """解析 + 同一 Rule evaluator（shell/process/approval 共用）。

    base_dir 是实际工作目录，仅用于相对 redirect 的授权分析；命令文本
    保持原样，绝不用于改写执行命令。

    PowerShell grammar 对 POSIX `env -S'...'` 等附加写法可能报错；
    若原语法无法解析且 posix 解析成功，采用 posix 的 deny 结果
    （仅用于不放行；无 deny 仍保留原 partial → ask）。
    """
    surface = parse_command_surface(command, shell)
    verdict = _evaluate_rules(action, surface, tuple(rules or ()),
                              base_dir=base_dir)
    if (surface.observation.status != "complete"
            and _normalize_shell(shell) != "posix"):
        alt = parse_command_surface(command, "posix")
        if alt.observation.status == "complete":
            alt_verdict = _evaluate_rules(action, alt, tuple(rules or ()),
                                          base_dir=base_dir)
            if alt_verdict.effect == "deny":
                return alt_verdict
    return verdict
