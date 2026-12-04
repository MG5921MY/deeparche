"""ignore 规则单源（gitignore 语义——`file_grep` / `file_glob` 共用）。

## 为什么抽出独立模块

`file_tools.py` 原先内联了一份**子集**实现（`fnmatch` 组合），缺 `**`、前导 `/`
锚定、目录语义与转义 ⇒ 会出现"该忽略的没忽略"（把噪声带进上下文）与"不该忽略的
被忽略"（模型搜不到本该找到的文件）。过滤策略属**独立职责**：本模块只管
「把 ignore 文件编译成规则对象 + 判定某相对路径是否被忽略」，**不遍历、不搜索、
不读搜索目标**（`builtin/file_search.py` 与 `file_tools.py` 消费它）。

## 语义（gitignore 子集——覆盖实践中的绝大多数）

- 空行与 `#` 注释跳过；`!` 前缀 = 否定（**最后匹配生效**，可恢复被忽略项）
- 前导 `/` = 锚定到工作区根；否则可匹配**任意层级**
- 尾 `/` = 目录（其下内容一并被忽略）
- `**` = 跨层通配（前导 `**/`、中间 `/**/`、尾 `/**` 三种形态）
- `*` 不跨 `/`；`?` 匹配单个非 `/` 字符；`[...]` 字符类（`[!...]` = 取反）
- 条目被忽略 ⇒ **其下内容一并忽略**（`build` 命中 `x/build/a.py`）

实现：模式**编译成正则**（一次性），匹配 O(1) 次——比逐模式 `fnmatch` 更准也更快。

## 绕过（用户裁决 2026-10-03）

工具调用可显式绕过过滤（`no_ignore=true`）——否则"用户要求处理 `.gitignore` 里的
文件"这一常见场景下 harness 永远看不见那些文件。绕过由**调用方**决定：
本模块提供 `IgnoreRules.empty()`（全放行）；工具层照此切换即可。
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass

from deeparche.builtin.file_io import normalize_text_encodings, read_text

__all__ = ["IgnoreRules", "load_ignore_rules"]

# 目录级默认忽略文件（平台默认；产品装配方可追加自有的 ignore 文件名——本模块
# 不知道任何产品目录名/文件名（平台零约定），文件名一律由调用方传入）
DEFAULT_IGNORE_FILES: tuple[str, ...] = (".gitignore",)


def _translate(pattern: str) -> re.Pattern[str] | None:
    """gitignore 模式 → 正则（相对路径、`/` 分隔；空模式返回 None）。"""
    pat = pattern
    anchored = pat.startswith("/")
    if anchored:
        pat = pat.lstrip("/")
    pat = pat.rstrip("/")                    # 目录标记在语义上等价（见 docstring）
    if not pat:
        return None
    out: list[str] = []
    i, n = 0, len(pat)
    while i < n:
        ch = pat[i]
        if ch == "*":
            if i + 1 < n and pat[i + 1] == "*":           # `**`
                j = i + 2
                if j < n and pat[j] == "/":
                    out.append("(?:.*/)?")                # `**/` 任意层（含零层）
                    i = j + 1
                else:
                    out.append(".*")                      # 尾 `**` 或裸 `**`
                    i = j
            else:
                out.append("[^/]*")                       # `*` 不跨目录
                i += 1
        elif ch == "?":
            out.append("[^/]")
            i += 1
        elif ch == "[":
            j = pat.find("]", i + 1)
            if j == -1:
                out.append(re.escape(ch))
                i += 1
            else:
                inner = pat[i + 1:j]
                if inner.startswith("!"):
                    inner = "^" + inner[1:]
                out.append("[" + inner + "]")
                i = j + 1
        else:
            out.append(re.escape(ch))
            i += 1
    prefix = "" if anchored else "(?:.*/)?"            # 非锚定 ⇒ 任意层级
    # 后缀：命中条目**或其下内容**（目录整体忽略语义——`build` 亦命中 `x/build/a.py`）
    return re.compile("^" + prefix + "".join(out) + "(?:/.*)?$")


@dataclass(frozen=True)
class IgnoreRules:
    """编译后的 ignore 规则集（不可变——`no_ignore` 时用 `empty()` 替换）。"""

    rules: tuple[tuple[re.Pattern[str], bool], ...] = ()   # (正则, 是否否定)

    @classmethod
    def empty(cls) -> IgnoreRules:
        """空规则集（`no_ignore=true`——全放行，不读任何 ignore 文件）。"""
        return cls()

    @classmethod
    def from_patterns(cls, patterns: list[tuple[str, bool]]) -> IgnoreRules:
        """由 `(模式, 是否否定)` 编译。

        **容错**：模式自身带 `!` 前缀时自动识别为否定并剥离（否则 `!x` 会被
        当成字面量命名字符编译进正则——实测踩过）。
        """
        compiled: list[tuple[re.Pattern[str], bool]] = []
        for raw, negated in patterns:
            pat = (raw or "").strip()
            if pat.startswith("!"):            # 自带 `!` ⇒ 一律视为否定并剥离
                pat, negated = pat[1:].strip(), True
            rx = _translate(pat)
            if rx is not None:
                compiled.append((rx, negated))
        return cls(tuple(compiled))

    @property
    def patterns(self) -> int:
        """规则条数（诊断/测试用）。"""
        return len(self.rules)

    def is_ignored(self, rel_path: str) -> bool:
        """相对路径是否被忽略（**最后匹配生效**——gitignore 语义）。"""
        if not self.rules:
            return False
        rel = rel_path.replace("\\", "/")
        # 只剥 `./` 前缀——**不可用 `lstrip("./")**：lstrip 按**字符集**剥离，
        # 会把点号开头的条目一并吃掉（`.tmp/` → `tmp`、`.env` → `env`），
        # 导致 `.gitignore` 里所有点号开头规则**静默失效**（实测踩过）。
        while rel.startswith("./"):
            rel = rel[2:]
        ignored = False
        for rx, negated in self.rules:
            if rx.match(rel):
                ignored = not negated
        return ignored


def _parse_ignore_file(path: str,
                       text_encodings: tuple[str, ...] = ()
                       ) -> list[tuple[str, bool]]:
    """读一个 ignore 文件 → [(模式, 是否否定)]。

    字节↔文本统一走 `builtin/file_io.read_text`（编码策略单源）：
    文件存在但不可解码/二进制 ⇒ `FidelityError` **可见失败**——过滤策略
    不能因解码失败静默放宽（否则 `.env`/缓存/生成物会被暴露给搜索）。
    文件在检查后消失 ⇒ 跳过（竞态，不是配置错误）。
    """
    try:
        text = read_text(path, encodings=text_encodings).text
    except FileNotFoundError:
        return []
    lines = text.splitlines()
    out: list[tuple[str, bool]] = []
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        negated = line.startswith("!")
        pat = line[1:].strip() if negated else line
        if pat:
            out.append((pat, negated))
    return out


def load_ignore_rules(work_dir: str | os.PathLike[str],
                      filenames: tuple[str, ...] = DEFAULT_IGNORE_FILES,
                      *,
                      text_encodings: tuple[str, ...] = ()
                      ) -> IgnoreRules:
    """加载工作区根下各 ignore 文件并编译（按文件顺序叠加——后文件续写）。

    只读**工作区根**（无向上扫描——与配置发现同口径：所见即所得）。
    编码策略由调用方显式注入（`[tools.file] text_encodings` 由 product
    解析后传入）；非法 codec 在此 fail-visible。

    文件不存在 ⇒ 跳过；文件存在但不可解码/不可读 ⇒ **fail-visible**
    （不静默变成空规则、不放宽过滤）。
    """
    encodings = normalize_text_encodings(text_encodings)
    patterns: list[tuple[str, bool]] = []
    for name in filenames:
        if not name:
            continue
        cand = os.path.join(str(work_dir), name)
        if os.path.isfile(cand):
            patterns.extend(_parse_ignore_file(cand, encodings))
    return IgnoreRules.from_patterns(patterns)
