"""Repo Map — 多语言代码符号图 + PageRank 重要性排序（builtin 内置工具）。

0.44.0：Python 保留 ast；其余语言使用 tree-sitter（可选依赖 ship 在 platform）。
设计来源：Aider Repo Map + 历史 core/repo_map.py。

功能：
1. 解析文件 → 提取符号（类/函数/方法/类型）与调用引用
2. PageRank 计算每个符号的重要性
3. 在 token 预算内生成格式化的 repo map 文本

缓存安全设计（重要）：
- repo map 以**工具**形式由模型按需调用，结果作为 tool 消息进入对话流，
  **绝不注入 system 消息**——内容变化不破坏前缀缓存。
- 解析结果仅进程内按 `(path, mtime, size, max_file_bytes, text_encodings)`
  LRU 缓存；不写磁盘（编码策略变化不会复用旧结果）。

注意：
- Python 使用 ast（精确、零依赖）；其他语言需要 tree-sitter。
- 读取/解码统一走 `builtin/file_io`（唯一编码真源）：`text_encodings` 由
  product 从 `[tools.file].text_encodings` 解析后显式注入（builtin 不读 TOML）；
  二进制/未声明编码 ⇒ 该文件 `parse_error` 可见，不 `errors="replace"`。
- Python AST 与 tree-sitter 都消费同一 canonical UTF-8 bytes/文本；
  tree-sitter 节点的 start/end_byte 与 parser 收到的 bytes 对齐。
- tree-sitter 缺失 / grammar 不可用 / 语法错误 → 该文件空符号 + 可见降级，
  不伪造符号，不拖垮整个扫描。
- PageRank 是启发式重要性排序，不保证精确语义理解；跨语言同名不保证唯一。
"""

from __future__ import annotations

import ast
import os
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any

from deeparche.builtin.file_io import (
    FidelityError, normalize_text_encodings, read_text,
)
from deeparche.builtin.file_tools import (
    ToolPathResolver, WorkspaceScanPolicy, iter_workspace_files,
    load_scan_policy,
)
from deeparche.builtin.limits import ToolLimits

# 单文件读取上限：防止大文件/二进制把扫描拖死（0.44.0）
MAX_REPO_MAP_FILE_BYTES = ToolLimits().repo_map_max_file_bytes

# ============================================================
# 符号定义
# ============================================================


@dataclass
class Symbol:
    """一个代码符号（类/函数/方法/类型）。"""
    name: str
    kind: str  # class/function/method/interface/struct/enum/trait/module/type
    file_path: str
    line_start: int
    line_end: int
    signature: str  # 函数签名或类定义行
    docstring: str | None = None
    parent: str | None = None  # 方法所属的类名
    calls: list[str] = field(default_factory=list)
    rank: float = 0.0


@dataclass
class FileSymbols:
    """一个文件的所有符号。"""
    path: str
    symbols: list[Symbol] = field(default_factory=list)
    imports: list[str] = field(default_factory=list)
    language: str = ""
    parse_error: str | None = None


_TYPE_KINDS = frozenset({
    "class", "interface", "struct", "enum", "trait", "module", "type",
})


# ============================================================
# Python AST backend（保持既有精确实现）
# ============================================================


class _SymbolVisitor(ast.NodeVisitor):
    """AST 访问器，提取 Python 符号和调用关系。"""

    def __init__(self, file_path: str, source: str) -> None:
        self.file_path = file_path
        self.source = source
        self.symbols: list[Symbol] = []
        self.imports: list[str] = []
        self._current_class: str | None = None
        self._current_symbol: Symbol | None = None

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            self.imports.append(alias.name)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        if node.module:
            self.imports.append(node.module)

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        bases = [self._get_name(b) for b in node.bases]
        sig = f"class {node.name}"
        if bases:
            sig += f"({', '.join(bases)})"

        symbol = Symbol(
            name=node.name,
            kind="class",
            file_path=self.file_path,
            line_start=node.lineno,
            line_end=node.end_lineno or node.lineno,
            signature=sig,
            docstring=ast.get_docstring(node),
        )
        self.symbols.append(symbol)

        old_class = self._current_class
        self._current_class = node.name
        self.generic_visit(node)
        self._current_class = old_class

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._visit_func(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._visit_func(node)

    def _visit_func(self, node) -> None:
        args = []
        for arg in node.args.args:
            arg_str = arg.arg
            if arg.annotation:
                arg_str += f": {self._get_source(arg.annotation)}"
            args.append(arg_str)

        sig = f"def {node.name}({', '.join(args)})"
        if node.returns:
            sig += f" -> {self._get_source(node.returns)}"

        kind = "method" if self._current_class else "function"
        symbol = Symbol(
            name=node.name,
            kind=kind,
            file_path=self.file_path,
            line_start=node.lineno,
            line_end=node.end_lineno or node.lineno,
            signature=sig,
            docstring=ast.get_docstring(node),
            parent=self._current_class,
        )
        self.symbols.append(symbol)

        old_symbol = self._current_symbol
        self._current_symbol = symbol
        self.generic_visit(node)
        self._current_symbol = old_symbol

    def visit_Call(self, node: ast.Call) -> None:
        if self._current_symbol:
            name = self._get_name(node.func)
            if name and name not in self._current_symbol.calls:
                self._current_symbol.calls.append(name)
        self.generic_visit(node)

    def _get_name(self, node) -> str:
        if isinstance(node, ast.Name):
            return node.id
        if isinstance(node, ast.Attribute):
            return node.attr
        if isinstance(node, ast.Call):
            return self._get_name(node.func)
        return ""

    def _get_source(self, node) -> str:
        try:
            return ast.unparse(node)
        except Exception:
            return "..."


# ============================================================
# tree-sitter backend（非 Python）
# ============================================================

# 查询模式参考 Aider（Apache-2.0）的 tags.scm 与 tree-sitter grammar
# （多数 MIT/Apache；只取 name.definition.* / name.reference.* 契约）。
# 每项同时捕获 @definition.*（外层范围）与 @name.definition.*（名字），
# 用于把调用引用归到最近的 enclosing definition。

_QUERY_JS = """
(function_declaration name: (identifier) @name.definition.function) @definition.function
(function_expression name: (identifier) @name.definition.function) @definition.function
(lexical_declaration
  (variable_declarator name: (identifier) @name.definition.function
    value: [(arrow_function) (function_expression)])) @definition.function
(variable_declaration
  (variable_declarator name: (identifier) @name.definition.function
    value: [(arrow_function) (function_expression)])) @definition.function
(class_declaration name: (_) @name.definition.class) @definition.class
(method_definition name: (property_identifier) @name.definition.method) @definition.method
(call_expression function: (identifier) @name.reference.call) @reference.call
(call_expression function: (member_expression property: (property_identifier) @name.reference.call)) @reference.call
"""

_QUERY_TS = """
(function_signature name: (identifier) @name.definition.function) @definition.function
(function_declaration name: (identifier) @name.definition.function) @definition.function
(lexical_declaration
  (variable_declarator name: (identifier) @name.definition.function
    value: [(arrow_function) (function_expression)])) @definition.function
(variable_declaration
  (variable_declarator name: (identifier) @name.definition.function
    value: [(arrow_function) (function_expression)])) @definition.function
(class_declaration name: (type_identifier) @name.definition.class) @definition.class
(interface_declaration name: (type_identifier) @name.definition.interface) @definition.interface
(method_signature name: (property_identifier) @name.definition.method) @definition.method
(method_definition name: (property_identifier) @name.definition.method) @definition.method
(call_expression function: (identifier) @name.reference.call) @reference.call
(call_expression function: (member_expression property: (property_identifier) @name.reference.call)) @reference.call
"""

_QUERY_GO = """
(function_declaration name: (identifier) @name.definition.function) @definition.function
(method_declaration name: (field_identifier) @name.definition.method) @definition.method
(type_declaration (type_spec name: (type_identifier) @name.definition.class)) @definition.class
(call_expression function: (identifier) @name.reference.call) @reference.call
(call_expression function: (selector_expression field: (field_identifier) @name.reference.call)) @reference.call
"""

_QUERY_RUST = """
(function_item name: (identifier) @name.definition.function) @definition.function
(struct_item name: (type_identifier) @name.definition.class) @definition.class
(enum_item name: (type_identifier) @name.definition.class) @definition.class
(trait_item name: (type_identifier) @name.definition.interface) @definition.interface
(call_expression function: (identifier) @name.reference.call) @reference.call
(call_expression function: (field_expression field: (field_identifier) @name.reference.call)) @reference.call
"""

_QUERY_JAVA = """
(class_declaration name: (identifier) @name.definition.class) @definition.class
(interface_declaration name: (identifier) @name.definition.interface) @definition.interface
(method_declaration name: (identifier) @name.definition.method) @definition.method
(constructor_declaration name: (identifier) @name.definition.method) @definition.method
(method_invocation name: (identifier) @name.reference.call) @reference.call
"""

_QUERY_C = """
(function_definition declarator: (function_declarator declarator: (identifier) @name.definition.function)) @definition.function
(struct_specifier name: (type_identifier) @name.definition.class) @definition.class
(enum_specifier name: (type_identifier) @name.definition.class) @definition.class
(call_expression function: (identifier) @name.reference.call) @reference.call
"""

_QUERY_CPP = """
(function_definition declarator: (function_declarator declarator: (identifier) @name.definition.function)) @definition.function
(function_definition declarator: (function_declarator declarator: (field_identifier) @name.definition.function)) @definition.function
(function_definition declarator: (function_declarator declarator: (qualified_identifier name: (identifier) @name.definition.method))) @definition.method
(class_specifier name: (type_identifier) @name.definition.class) @definition.class
(struct_specifier name: (type_identifier) @name.definition.class) @definition.class
(enum_specifier name: (type_identifier) @name.definition.class) @definition.class
(call_expression function: (identifier) @name.reference.call) @reference.call
(call_expression function: (field_expression field: (field_identifier) @name.reference.call)) @reference.call
"""

_QUERY_CSHARP = """
(class_declaration name: (identifier) @name.definition.class) @definition.class
(interface_declaration name: (identifier) @name.definition.interface) @definition.interface
(method_declaration name: (identifier) @name.definition.method) @definition.method
(constructor_declaration name: (identifier) @name.definition.method) @definition.method
(invocation_expression function: (identifier) @name.reference.call) @reference.call
(invocation_expression function: (member_access_expression name: (identifier) @name.reference.call)) @reference.call
"""

_QUERY_RUBY = """
(class name: (constant) @name.definition.class) @definition.class
(module name: (constant) @name.definition.module) @definition.module
(method name: (identifier) @name.definition.method) @definition.method
(singleton_method name: (identifier) @name.definition.method) @definition.method
(call method: (identifier) @name.reference.call) @reference.call
"""

_QUERY_PHP = """
(class_declaration name: (name) @name.definition.class) @definition.class
(interface_declaration name: (name) @name.definition.interface) @definition.interface
(function_definition name: (name) @name.definition.function) @definition.function
(method_declaration name: (name) @name.definition.method) @definition.method
(function_call_expression function: (name) @name.reference.call) @reference.call
(member_call_expression name: (name) @name.reference.call) @reference.call
(scoped_call_expression name: (name) @name.reference.call) @reference.call
"""


@dataclass(frozen=True)
class _LangSpec:
    name: str
    grammar: str
    query: str


_LANG_BY_SUFFIX: dict[str, _LangSpec] = {}


def _add_lang(suffixes: tuple[str, ...], name: str, grammar: str,
              query: str) -> None:
    spec = _LangSpec(name=name, grammar=grammar, query=query)
    for suffix in suffixes:
        _LANG_BY_SUFFIX[suffix] = spec


_add_lang((".js", ".jsx", ".mjs", ".cjs"), "javascript", "javascript", _QUERY_JS)
_add_lang((".ts", ".mts", ".cts"), "typescript", "typescript", _QUERY_TS)
_add_lang((".tsx",), "tsx", "tsx", _QUERY_TS)
_add_lang((".go",), "go", "go", _QUERY_GO)
_add_lang((".rs",), "rust", "rust", _QUERY_RUST)
_add_lang((".java",), "java", "java", _QUERY_JAVA)
_add_lang((".c", ".h"), "c", "c", _QUERY_C)
_add_lang((".cc", ".cpp", ".cxx", ".hpp", ".hh", ".hxx"),
          "cpp", "cpp", _QUERY_CPP)
_add_lang((".cs",), "csharp", "csharp", _QUERY_CSHARP)
_add_lang((".rb",), "ruby", "ruby", _QUERY_RUBY)
_add_lang((".php",), "php", "php", _QUERY_PHP)

_TS_MODULES: Any = None
_TS_PARSERS: dict[str, Any] = {}
_TS_QUERIES: dict[str, Any] = {}


def _get_ts_modules() -> Any:
    global _TS_MODULES
    if _TS_MODULES is None:
        try:
            from tree_sitter import Query, QueryCursor  # type: ignore
            from tree_sitter_language_pack import get_language, get_parser  # type: ignore
            _TS_MODULES = {
                "Query": Query,
                "QueryCursor": QueryCursor,
                "get_language": get_language,
                "get_parser": get_parser,
            }
        except Exception:
            _TS_MODULES = False
    return _TS_MODULES


def _get_ts_parser(spec: _LangSpec) -> Any:
    mods = _get_ts_modules()
    if not mods:
        raise RuntimeError("tree-sitter / tree-sitter-language-pack 不可用")
    parser = _TS_PARSERS.get(spec.grammar)
    if parser is None:
        parser = mods["get_parser"](spec.grammar)
        _TS_PARSERS[spec.grammar] = parser
    return parser


def _get_ts_query(spec: _LangSpec) -> Any:
    mods = _get_ts_modules()
    if not mods:
        raise RuntimeError("tree-sitter / tree-sitter-language-pack 不可用")
    query = _TS_QUERIES.get(spec.grammar)
    if query is None:
        language = mods["get_language"](spec.grammar)
        query = mods["Query"](language, spec.query)
        _TS_QUERIES[spec.grammar] = query
    return query


def _node_text(node: Any, source: bytes) -> str:
    """按 node 字节偏移取文本（`source` 必须与 parser 收到的 canonical UTF-8
    bytes 是同一份——偏移同源；解码失败可见，不 replace 成乱码）。"""
    return source[node.start_byte:node.end_byte].decode("utf-8")


def _line_text(text: str, line_no: int) -> str:
    """取行文本（`text` = canonical UTF-8 解码后的完整源码；不 replace）。"""
    lines = text.splitlines()
    if 1 <= line_no <= len(lines):
        return lines[line_no - 1].strip()
    return ""


def _enclosing_symbol(defs: list[tuple[Any, Symbol]], node: Any) -> Symbol | None:
    best: tuple[int, Symbol] | None = None
    for outer, symbol in defs:
        if outer.start_byte <= node.start_byte and node.end_byte <= outer.end_byte:
            span = outer.end_byte - outer.start_byte
            if best is None or span < best[0]:
                best = (span, symbol)
    return best[1] if best else None


def _parse_tree_sitter(path: str, source: bytes,
                       spec: _LangSpec) -> FileSymbols:
    """用 tree-sitter 解析 canonical UTF-8 bytes。

    关键不变量：`parser.parse(source)` 与 `_node_text` 的字节切片使用**同一份**
    `source`；节点 start/end_byte 因此与解析输入对齐。该 bytes 来自 file_io
    解码后的 str 再编码，异常编码文件不会以原始字节进入 tree-sitter。
    """
    try:
        parser = _get_ts_parser(spec)
        query = _get_ts_query(spec)
        mods = _get_ts_modules()
        tree = parser.parse(source)
        if tree.root_node.has_error:
            return FileSymbols(path=path, language=spec.name,
                               parse_error="syntax error")
        captures = mods["QueryCursor"](query).captures(tree.root_node)
        text = source.decode("utf-8")

        defs: list[tuple[Any, Symbol]] = []
        for tag, nodes in captures.items():
            if not tag.startswith("definition."):
                continue
            kind = tag[len("definition."):]
            name_nodes = captures.get("name." + tag, [])
            for outer in nodes:
                name_node = next((n for n in name_nodes
                                  if outer.start_byte <= n.start_byte
                                  and n.end_byte <= outer.end_byte), None)
                if name_node is None:
                    continue
                name = _node_text(name_node, source).strip()
                if not name:
                    continue
                start_line = outer.start_point[0] + 1
                end_line = outer.end_point[0] + 1
                symbol = Symbol(
                    name=name,
                    kind=kind,
                    file_path=path,
                    line_start=start_line,
                    line_end=end_line,
                    signature=_line_text(text, start_line),
                )
                defs.append((outer, symbol))

        # 去重（同一 name/start_line/kind）
        seen: set[tuple[str, int, str]] = set()
        symbols: list[Symbol] = []
        for _outer, symbol in defs:
            key = (symbol.name, symbol.line_start, symbol.kind)
            if key in seen:
                continue
            seen.add(key)
            symbols.append(symbol)

        call_tags = {
            tag for tag in captures
            if tag.startswith("name.reference.")
            and tag.split(".", 2)[-1] in {"call", "send", "method"}
        }
        for tag in call_tags:
            for node in captures[tag]:
                owner = _enclosing_symbol(defs, node)
                if owner is None:
                    continue
                name = _node_text(node, source).strip()
                if name and name not in owner.calls:
                    owner.calls.append(name)
        return FileSymbols(path=path, symbols=symbols, language=spec.name)
    except Exception as exc:
        return FileSymbols(path=path, language=spec.name,
                           parse_error=f"tree-sitter 失败: {exc}")


def _parse_python(path: str, text: str) -> FileSymbols:
    """用 ast 解析 canonical 文本（file_io 解码结果；不 replace）。"""
    try:
        tree = ast.parse(text, filename=path)
    except SyntaxError as exc:
        return FileSymbols(path=path, language="python",
                           parse_error=f"syntax error: {exc.msg}")
    visitor = _SymbolVisitor(path, text)
    visitor.visit(tree)
    return FileSymbols(path=path, symbols=visitor.symbols,
                       imports=visitor.imports, language="python")


@lru_cache(maxsize=2048)
def _parse_cached(path: str, mtime_ns: int, size: int,
                  max_file_bytes: int = MAX_REPO_MAP_FILE_BYTES,
                  text_encodings: tuple[str, ...] = ()) -> FileSymbols:
    del mtime_ns  # cache key only
    if max_file_bytes and size > max_file_bytes:
        return FileSymbols(path=path, language="",
                           parse_error=f"file > {max_file_bytes} bytes")
    p = Path(path)
    try:
        text_file = read_text(path, encodings=text_encodings)
    except FidelityError as exc:
        # 二进制 / 未声明编码：该文件不解析（可见原因），不 replace 伪造符号。
        return FileSymbols(path=path, language="",
                           parse_error=f"decode error: {exc}")
    except OSError as exc:
        return FileSymbols(path=path, language="",
                           parse_error=f"read error: {exc}")
    if max_file_bytes and text_file.size > max_file_bytes:
        return FileSymbols(path=path, language="",
                           parse_error=f"file > {max_file_bytes} bytes")
    text = text_file.text
    source = text.encode("utf-8")
    suffix = p.suffix.lower()
    if suffix == ".py":
        return _parse_python(path, text)
    spec = _LANG_BY_SUFFIX.get(suffix)
    if spec is None:
        return FileSymbols(path=path, language="",
                           parse_error="unsupported extension")
    return _parse_tree_sitter(path, source, spec)


def parse_file(file_path: str, *,
               max_file_bytes: int | None = None,
               text_encodings: tuple[str, ...] = ()) -> FileSymbols:
    """解析一个文件（Python ast / tree-sitter 多语言；失败返回空+错误）。

    `text_encodings` = `[tools.file].text_encodings` 的显式注入（builtin 不读
    TOML）；解码统一走 `file_io.read_text`，二进制/未声明编码作为该文件的
    `parse_error` 可见，不做 `errors="replace"`。
    """
    encodings = normalize_text_encodings(text_encodings)
    cap = (MAX_REPO_MAP_FILE_BYTES if max_file_bytes is None
           else int(max_file_bytes))
    p = Path(file_path)
    try:
        st = p.stat()
    except OSError as exc:
        return FileSymbols(path=file_path, parse_error=f"stat error: {exc}")
    if cap and st.st_size > cap:
        return FileSymbols(path=file_path, language="",
                           parse_error=f"file > {cap} bytes")
    return _parse_cached(str(p), int(st.st_mtime_ns), int(st.st_size), cap,
                         encodings)


# ============================================================
# PageRank
# ============================================================


def compute_pagerank(symbols: list[Symbol], damping: float = 0.85,
                     iterations: int = 20) -> None:
    """计算符号的 PageRank 值，结果写入 symbol.rank。"""
    if not symbols:
        return

    name_to_idx: dict[str, list[int]] = {}
    for i, sym in enumerate(symbols):
        name_to_idx.setdefault(sym.name, []).append(i)

    n = len(symbols)
    rank = [1.0 / n] * n
    out_links: list[list[int]] = [[] for _ in range(n)]
    for i, sym in enumerate(symbols):
        for call_name in sym.calls:
            for j in name_to_idx.get(call_name, []):
                if j != i:
                    out_links[i].append(j)

    for _ in range(iterations):
        new_rank = [(1 - damping) / n] * n
        for i in range(n):
            out_degree = len(out_links[i])
            if out_degree == 0:
                continue
            for j in out_links[i]:
                new_rank[j] += damping * rank[i] / out_degree
        rank = new_rank

    for i, sym in enumerate(symbols):
        sym.rank = rank[i]


# ============================================================
# Repo Map 生成
# ============================================================

def scan_project(root_dir: str, *, max_files: int,
                 max_file_bytes: int | None = None,
                 policy: WorkspaceScanPolicy | None = None,
                 text_encodings: tuple[str, ...] = ()
                 ) -> list[FileSymbols]:
    """按 WorkspaceScanPolicy 扫描并解析受支持语言文件（max_files 计候选）。

    `text_encodings` = product 显式注入的 `[tools.file].text_encodings`（builtin
    不读 TOML）；未配置的非 UTF-8 文件以 `parse_error` 可见跳过。
    """
    encodings = normalize_text_encodings(text_encodings)
    root = Path(root_dir)
    policy = policy or load_scan_policy(
        str(root), {}, text_encodings=encodings)
    suffixes = {".py", *_LANG_BY_SUFFIX}

    def _accept(path: Path) -> bool:
        return (path.suffix.lower() in suffixes
                and not path.name.startswith("test_"))

    files: list[FileSymbols] = []
    for path in iter_workspace_files(
            root, policy, accept=_accept, max_files=max_files):
        files.append(parse_file(str(path), max_file_bytes=max_file_bytes,
                                text_encodings=encodings))
    return files


def build_repo_map(files: list[FileSymbols], *, token_budget: int,
                   chars_per_token: int = 4,
                   base_dir: str | None = None) -> str:
    """构建 repo map 文本，在 token 预算内返回最重要的符号。"""
    all_symbols: list[Symbol] = []
    for fs in files:
        all_symbols.extend(fs.symbols)
    failed = sum(1 for fs in files if fs.parse_error)

    if not all_symbols:
        if failed:
            return f"... ({failed} 个文件无法解析或语言不可用)"
        return ""

    compute_pagerank(all_symbols)
    all_symbols.sort(key=lambda s: s.rank, reverse=True)

    file_symbols: dict[str, list[Symbol]] = {}
    for sym in all_symbols:
        file_symbols.setdefault(sym.file_path, []).append(sym)

    char_budget = token_budget * chars_per_token
    lines: list[str] = []
    used_chars = 0
    truncated = False

    resolver = ToolPathResolver(base_dir or os.getcwd())
    for file_path, syms in sorted(file_symbols.items()):
        rel_path = resolver.display_path(file_path,
                                        base=base_dir or os.getcwd())
        file_header = f"\n{rel_path}:"
        if used_chars + len(file_header) > char_budget:
            truncated = True
            break
        lines.append(file_header)
        used_chars += len(file_header)

        for sym in sorted(syms, key=lambda s: s.rank, reverse=True):
            prefix = "class " if sym.kind in _TYPE_KINDS else ""
            if sym.kind == "method" and sym.parent:
                line = f"  {sym.parent}.{sym.name} (L{sym.line_start})"
            else:
                line = f"  {prefix}{sym.name} (L{sym.line_start})"
            if used_chars + len(line) > char_budget:
                truncated = True
                break
            lines.append(line)
            used_chars += len(line)

    text = "\n".join(lines)
    if truncated:
        text += (f"\n... (token 预算 {token_budget} 已用尽——"
                 "可提高 token_budget 查看完整地图)")
    if failed:
        text += f"\n... ({failed} 个文件无法解析或语言不可用)"
    return text


def build_repo_map_for_project(
    root_dir: str,
    *,
    token_budget: int = ToolLimits().repo_map_token_budget,
    max_files: int = ToolLimits().repo_map_max_files,
    max_file_bytes: int = ToolLimits().repo_map_max_file_bytes,
    policy: WorkspaceScanPolicy | None = None,
    text_encodings: tuple[str, ...] = (),
) -> str:
    """一键构建项目 repo map（工具执行入口）。"""
    files = scan_project(root_dir, max_files=max_files,
                         max_file_bytes=max_file_bytes, policy=policy,
                         text_encodings=text_encodings)
    text = build_repo_map(files, token_budget=token_budget,
                          base_dir=root_dir)
    if max_files and len(files) >= max_files:
        text += (f"\n... (文件数已达上限 {max_files}——"
                 "可提高 max_files 扫描更多文件)")
    return text


def register_repo_map_tool(registry, work_dir: str = ".", *,
                           limits=None, tools_config: dict | None = None,
                           text_encodings: tuple[str, ...] = ()) -> None:
    """注册 repo_map 工具（只读、多语言符号地图；扫描走 WorkspaceScanPolicy）。

    `text_encodings` = product 解析 `[tools.file].text_encodings` 后**显式注入**
    （builtin 不读 TOML）；配置错误在此 fail-visible。
    """
    lim = limits or ToolLimits()
    encodings = normalize_text_encodings(text_encodings)
    repo_cfg = ((tools_config or {}).get("repo_map") or {})
    policy = load_scan_policy(work_dir, repo_cfg, text_encodings=encodings)

    def repo_map_tool(
        path: str = "",
        token_budget: int = lim.repo_map_token_budget,
        max_files: int = lim.repo_map_max_files,
        max_file_bytes: int = lim.repo_map_max_file_bytes,
    ) -> str:
        """扫描项目生成多语言代码符号地图（类/函数/方法/类型）。"""
        resolver = ToolPathResolver(work_dir)
        scan_dir = resolver.resolve_input(path or ".")
        if not os.path.isdir(scan_dir):
            return f"Error: directory not found: {scan_dir}"
        result = build_repo_map_for_project(
            scan_dir, token_budget=token_budget, max_files=max_files,
            max_file_bytes=max_file_bytes, policy=policy,
            text_encodings=encodings)
        if not result:
            return "项目中未找到可识别符号。"
        return result

    registry.add(
        name="repo_map",
        description=(
            "Scan the project and return a multi-language code symbol map "
            "(Python/JavaScript/TypeScript/Go/Rust/Java/C/C++/C#/Ruby/PHP; "
            "classes, functions, methods, types ranked by importance) to "
            "understand project structure before reading files. "
            f"Defaults: token_budget={lim.repo_map_token_budget}, "
            f"max_files={lim.repo_map_max_files}."
        ),
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string",
                         "description": ("Directory to scan (default: workspace root); "
                                         "relative paths are relative to work_dir")},
                "token_budget": {"type": "integer",
                                 "description": f"Output token budget (default {lim.repo_map_token_budget})"},
                "max_files": {"type": "integer",
                              "description": f"Max files to parse (default {lim.repo_map_max_files})"},
                "max_file_bytes": {"type": "integer",
                                   "description": f"Max bytes per file (default {lim.repo_map_max_file_bytes})"},
            },
        },
        fn=repo_map_tool,
        scope="builtin",
        read_only=True,
    )
