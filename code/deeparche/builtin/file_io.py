"""文件读写**保真层**（2026-10-03——file_tools 根本修复的底座）。

## 为什么需要单独一层

旧实现把「编码」与「换行」交给 `open()` 的平台默认：

- 读：`open(path, encoding="utf-8", errors="replace")` —— 非 UTF-8 字节被**静默**
  替换成 `U+FFFD`；
- 写：`open(path, "w", encoding="utf-8")` —— 换行按 `os.linesep` **翻译**，
  编码固定 UTF-8。

后果（2026-10-03 实测，`.tmp/_probe_ft.py`）：

| 场景 | 结果 |
|---|---|
| GBK 文件仅改 ASCII 行 | 中文行永久变成 `\xef\xbf\xbd`（替换字符）——**不可逆损坏** |
| LF 文件经 `edit`（Windows） | 整文件变成 CRLF（`b'line1\n'` → `b'line1\r\n'`） |
| `write` 覆盖 GBK 文件 | 编码被改成 UTF-8、换行被改成 CRLF |

铁律「不静默降级 / 不静默覆盖」要求：**能探测就保真，探测不了就可见拒绝**——
本层把这三种决策（探测 / 保真 / 拒绝）收成**单源**，工具层只消费。

## 三端一致（Linux / Windows / macOS）

- **默认只认 UTF-8（含 BOM 家族）**——不读 `locale.getpreferredencoding()`，
  同一文件在三端行为一致（locale 方案会让同一文件在不同机器上解码结果不同，
  违反「语义一致」）；
- 其它编码（GBK/Shift-JIS/Latin-1…）须**显式配置**（`[tools.file] text_encodings`）
  ——行为确定、可见；
- **换行不翻译**：读出原样保留、写回按原风格（新文件统一 `\n`——跨端一致、git 友好）。

## 公开面

- `TextFile`：一次读取的全部事实（text/encoding/newline/bom/size）；
- `read_text` / `write_text`：保真读与保真写（写走原子路径）；
- `sniff_text` / `newline_of`：可独立测试的纯函数；
- `normalize_text_encodings`：校验/归一 `[tools.file] text_encodings`（配置错误
  fail-visible 的唯一策略入口）；
- `FidelityError`：无法保真时的**可见拒绝**（工具层转成 ToolError）。

职责边界：本层只做「字节 ↔ 文本」的保真与原子落盘，**不做**路径策略
（越界判定在审批层——见 `docs/extending.md` §13）、不做业务语义。
"""

from __future__ import annotations

import codecs
import os
import tempfile
from dataclasses import dataclass

from deeparche.core.atomic import replace_with_retry

__all__ = [
    "FidelityError",
    "SniffResult",
    "TextFile",
    "atomic_write_bytes",
    "newline_of",
    "normalize_text_encodings",
    "read_text",
    "sniff_text",
    "write_text",
]

# BOM 家族（**顺序有意义**：UTF-32LE 的前缀 `ff fe 00 00` 以 UTF-16LE 的
# `ff fe` 开头——长匹配必须在前，否则 UTF-32 会被误判成 UTF-16）。
_BOMS: tuple[tuple[bytes, str], ...] = (
    (b"\xff\xfe\x00\x00", "utf-32-le"),
    (b"\x00\x00\xfe\xff", "utf-32-be"),
    (b"\xef\xbb\xbf", "utf-8-sig"),
    (b"\xff\xfe", "utf-16-le"),
    (b"\xfe\xff", "utf-16-be"),
)

# 编码探测的取样窗口（**只看开头**）：避免对整份字节试解码（GBK 之类要逐字节
# 试，大文件代价高）。
# ⚠️ 窗口会在**任意字节处切断**，切点落在多字节字符中间是**取样的产物**而非
# 文件的事实——判定必须按"合法**前缀**"而非"完整解码"（见 `_is_prefix_of`）。
# 注意：**NUL 判定不用本窗口**——它扫全量（`bytes.__contains__` 是 C 级 memchr，
# 实测 100MB 最坏 3.8ms），因为窗口外的 NUL 同样是二进制证据（见 `sniff_text`）。
_SNIFF_BYTES = 8192

# 非 UTF-8 家族的**可见指路**（两处拒绝文案共用，避免漂移）。
_ENCODING_HINT = ("如确为其他编码（GBK/Shift-JIS 等），在 `[tools.file] "
                  "text_encodings` 声明后重试")


class FidelityError(Exception):
    """无法保真读写（二进制 / 未知编码 / 目标不可解码）——**可见拒绝**。

    工具层须转成 `ToolError`（模型可见文案 + 结构化失败），**不得**回退到
    `errors="replace"` 之类的静默降级。
    """


@dataclass(frozen=True)
class TextFile:
    """一次保真读取的全部事实（写回时按原样复原）。"""

    text: str            # 原始文本（**换行原样保留**——含 `\r\n`）
    encoding: str        # 实际使用的编码名（如 "utf-8" / "utf-8-sig" / "gbk"）
    newline: str         # 主导换行风格（"\r\n" 或 "\n"——写回时按此）
    bom: bool            # 原文件是否带 BOM
    size: int            # 原始字节数

    @property
    def fidelity(self) -> str:
        """保真事实短标签（编码/BOM/换行——**不含 size**）。

        读取快照的 `size` 是**操作前**的事实；写入成功后文件已是新大小，
        成功回执若继续用 `label` 会显示旧大小 ⇒ 回执必须用 `fidelity` +
        写入结果（`write_text` 的返回字节数）拼"原 → 新"。
        """
        bom = "+BOM" if self.bom else ""
        return f"{self.encoding}{bom} · {self.newline!r}"

    @property
    def label(self) -> str:
        """元信息短标签（工具页脚展示——模型据此判断编码/换行事实）。"""
        return f"{self.fidelity} · {self.size}B"


@dataclass(frozen=True)
class SniffResult:
    """`sniff_text` 的判定结果——**文本判定与编码探测一体**（顺序已由该函数固定）。

    `encoding is None` ⇒ 不是文本，`reason` 区分两种拒绝理由（**修复指引不同**
    ⇒ 必须可区分：二进制 ⇒ 用 shell；未知编码 ⇒ 声明 `text_encodings`）。
    """

    encoding: str | None
    #: 依据：`bom` / `utf-8` / `fallback`（文本）· `binary` / `unknown`（非文本）
    reason: str


def _is_prefix_of(data: bytes, enc: str) -> bool:
    """`data` 是否为 `enc` 下**合法文本的前缀**（尾部残缺序列不算非法）。

    与 `data.decode(enc)` 的差别只有一处，但那一处是**实测过的生产缺陷**
    （2026-10-18）：取样窗口在任意字节处截断，对 3 字节的 CJK 字符因
    `8192 % 3 == 2` **必然**切在字符中间 ⇒ `decode` 抛 `UnicodeDecodeError`
    ⇒ 8KB 以上的中文/日文文本文件被 100% 误判为"不是 UTF-8 文本"而拒读
    （2/4 字节字符因整除而幸免，BOM 文件因走 BOM 分支而幸免——所以缺陷在
    纯 ASCII 大文件与短 CJK 文件上都测不出来，见 `.tmp/_probe_utf8_detect.py`）。

    增量解码器 `final=False` 恰好就是要的语义：只对**真正的非法字节**报错，
    尾部残缺序列留待下一块。

    Raises:
        LookupError: `enc` 不是已知文本编码名（调用方应先经
            `normalize_text_encodings` 校验——本层不静默吞掉配置错误）。
    """
    decoder = codecs.getincrementaldecoder(enc)()
    try:
        decoder.decode(data, final=False)
    except UnicodeDecodeError:
        return False
    return True


def normalize_text_encodings(value: object) -> tuple[str, ...]:
    """校验并归一化 `[tools.file] text_encodings`（**唯一策略入口**）。

    配置源单例：`builtin` 不读 TOML；product 解析 `[tools.file]` 后调用本函数，
    `file_tools` 直接调用 builtin 时也走同一入口——不允许其它模块再实现一套
    列表/编码名校验规则。

    语义：
    - `None`（未配置）⇒ `()`（只认 UTF-8/BOM）；
    - 必须是字符串数组；**字符串不是数组**（逐字符迭代是历史缺陷）；
    - 每项必须是非空字符串（空项是配置错误，不静默丢弃）；
    - 每项经 `codecs.lookup` 校验并归一为规范名（去重保序）；
    - 无法用于本策略的 codec（无增量解码器）同样拒绝；
    - 非法类型/空项/未知编码 ⇒ `ValueError`（fail-visible），文案指向
      `[tools.file]`。

    Returns:
        规范 codec 名元组（如 `("gbk", "shift_jis")`）。
    """
    if value is None:
        return ()
    if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
        raise ValueError(
            "[tools.file].text_encodings 必须是字符串数组"
            f"（如 [\"gbk\", \"shift_jis\"]），实际 {type(value).__name__}: "
            f"{value!r}")
    out: list[str] = []
    seen: set[str] = set()
    for index, item in enumerate(value, 1):
        if not isinstance(item, str):
            raise ValueError(
                f"[tools.file].text_encodings 第 {index} 项必须是字符串编码名，"
                f"实际 {type(item).__name__}: {item!r}")
        name = item.strip()
        if not name:
            raise ValueError(
                f"[tools.file].text_encodings 第 {index} 项为空——"
                "必须是编码名（如 \"gbk\"）")
        try:
            codec = codecs.lookup(name)
        except LookupError as exc:
            raise ValueError(
                f"[tools.file].text_encodings 第 {index} 项是未知编码 "
                f"{name!r}——请使用 Python codec 名（如 \"gbk\" / "
                "\"shift_jis\"）") from exc
        canonical = codec.name
        try:
            codecs.getincrementaldecoder(canonical)
        except LookupError as exc:
            raise ValueError(
                f"[tools.file].text_encodings 第 {index} 项 {name!r} 不支持"
                "增量解码——请使用文本 codec（如 \"gbk\" / \"shift_jis\"）"
            ) from exc
        if canonical in seen:
            continue
        seen.add(canonical)
        out.append(canonical)
    return tuple(out)


def sniff_text(data: bytes, fallbacks: tuple[str, ...] = ()) -> SniffResult:
    """**文本判定 + 编码探测**（单一入口——三步的**顺序在此固定**，调用方无从搞错）。

    顺序（**不可调换**，每步都有理由）：

    1. **BOM 家族**——BOM 是编码的**权威声明**，而 UTF-16/32 文本**天然含大量
       NUL** ⇒ 命中即确定编码并**跳过** NUL 判定（若 NUL 判定无脑前置，
       UTF-16 文件会被误判为二进制）；
    2. **NUL 判定**（**全量**）——无 BOM 而含 NUL ⇒ **二进制**。无 BOM 的
       UTF-16/32 极罕见且**无法可靠识别**（无权威声明、无字节序信息）⇒
       拒绝比猜测安全（铁律：不静默降级）；
    3. **编码探测**（取样窗口）——UTF-8 合法前缀 → 显式 fallbacks（按序）。

    **两个不同的取样范围（各取所需——性能与正确性不冲突）**：

    - 编码探测用 `_SNIFF_BYTES` 窗口：避免全量试解码；判定按"合法**前缀**"
      （见 `_is_prefix_of`）；
    - NUL 判定扫**全量**：`bytes.__contains__` 是 C 级 memchr（实测 100MB 最坏
      3.8ms，见 `.tmp/_bench_nul_scan.py`），而窗口外的 NUL 同样是二进制证据。
      数据由调用方全量读入，扫描**不增加 IO**。

    **历史缺陷（2026-10-18 根本修复）**：此前"NUL 判定"是**独立函数**
    （`sniff_binary`）且只在**调用方**的 `enc is None` 分支里被调用——而
    **NUL 是合法 UTF-8 字符** ⇒ 含 NUL 的文件只要是合法 UTF-8 前缀就被**当
    文本读入**（`b"a"*9000 + b"\\x00"` 即命中）；顺序还成了调用方的责任 ⇒
    任何新调用方都可能搞错。现收成单一入口：**顺序是函数内部不变量**。

    设计（继承）：**不做 locale 推断**（三端一致），不试 `latin-1`（它对任意
    字节都「成功」，会把损坏伪装成正常——正是要消灭的静默降级）。

    Args:
        data: 文件**完整字节**（编码探测内部取窗口；NUL 判定扫全量）
        fallbacks: 额外允许的编码（`[tools.file] text_encodings`）

    Raises:
        ValueError: `fallbacks` 不是字符串数组或含非法 codec（配置错误必须
            可见；本函数**不静默吞掉** `LookupError`）。

    Returns:
        `SniffResult`——`encoding=None` 时 `reason` 说明是二进制还是未知编码
    """
    # 配置先校验（与文件内容无关）：非法 codec 必须在第一次探测就可见，
    # 不能等"恰好走到 fallback 分支"才暴露，更不能被静默 continue 吞掉。
    fallbacks = normalize_text_encodings(fallbacks)
    head = data[:_SNIFF_BYTES]
    for bom_bytes, enc in _BOMS:
        if head.startswith(bom_bytes):
            return SniffResult(enc, "bom")
    if b"\x00" in data:
        return SniffResult(None, "binary")
    if _is_prefix_of(head, "utf-8"):
        return SniffResult("utf-8", "utf-8")
    for enc in fallbacks:
        if enc == "utf-8":
            continue
        if _is_prefix_of(head, enc):
            return SniffResult(enc, "fallback")
    return SniffResult(None, "unknown")


def newline_of(text: str) -> str:
    """探测主导换行风格（CRLF 出现即 CRLF——写回时按此保持）。"""
    return "\r\n" if "\r\n" in text else "\n"


def _refuse_message(path: str | os.PathLike[str], reason: str) -> str:
    """拒绝文案单源（按判定依据分派——两种理由的**修复指引不同**）。"""
    where = os.fspath(path)
    if reason == "binary":
        return (f"{where} 判定为二进制文件（含 NUL 字节）——"
                "文本工具不做字节级改写；如需处理请用 shell（如 rg/Get-Content）")
    return (f"{where} 不是 UTF-8 文本且未声明其编码——"
            f"拒绝以替换字符降级读取（会损坏原文件）。{_ENCODING_HINT}")


def read_text(path: str | os.PathLike[str], *,
              encodings: tuple[str, ...] = ()) -> TextFile:
    """保真读取（**全量 strict 解码**；任一环节不能保真 ⇒ 抛 FidelityError）。

    Args:
        path: 目标文件
        encodings: 额外允许的编码（`[tools.file] text_encodings`——超出 UTF-8 家族时显式声明）

    Raises:
        FidelityError: 二进制文件 / 未知编码（含可见修复指引）
        ValueError: `encodings` 不是字符串数组或含非法 codec（配置错误）
        OSError: 读失败（调用方转 ToolError）
    """
    with open(path, "rb") as f:
        data = f.read()
    # 文本判定 + 编码探测**单一入口**（顺序是 `sniff_text` 的内部不变量——
    # 调用方无从搞错；2026-10-18 根本修复：此前 NUL 判定是独立函数且只在
    # 本处的 `enc is None` 分支被调用 ⇒ 被 UTF-8 探测抢先返回而绕过）
    sniffed = sniff_text(data, normalize_text_encodings(encodings))
    enc = sniffed.encoding
    if enc is None:
        raise FidelityError(_refuse_message(path, sniffed.reason))
    try:
        text, bom = _decode_full(data, enc)
    except UnicodeDecodeError as exc:
        # 探测只看开头取样，这里是**整份字节的最终裁决**——不一致说明取样
        # 窗口之外还有非法字节（真损坏 / 混合编码 / 被误判为 UTF-8 的 GBK）。
        # 同样走可见拒绝，不让 UnicodeDecodeError 泄漏成"未知错误"。
        raise FidelityError(
            f"{os.fspath(path)} 探测为 {enc} 但在第 {exc.start} 字节处无法解码——"
            f"文件可能已损坏或实为其它编码；拒绝以替换字符降级读取"
            f"（会损坏原文件）。{_ENCODING_HINT}") from exc
    return TextFile(text=text, encoding=enc, newline=newline_of(text),
                    bom=bom, size=len(data))


def _decode_full(data: bytes, enc: str) -> tuple[str, bool]:
    """按探测结果**全量**解码整份字节（返回 文本 + 是否带 BOM）。

    分工：探测（`sniff_text`）只保证"开头像 `enc`"（且已排除二进制），本函数
    才是**整份字节的最终裁决**；两者不一致时抛 `UnicodeDecodeError`，由
    `read_text` 转成可见拒绝。
    """
    if enc == "utf-8-sig":
        return data.decode("utf-8-sig"), True    # 该解码器自带"去 BOM"
    if enc in ("utf-16-le", "utf-16-be", "utf-32-le", "utf-32-be"):
        # ⚠️ 坑（2026-10-03 实测）：`utf-16-le/be`、`utf-32-le/be` 的**解码器
        # 不去 BOM**——BOM 会变成正文里的 U+FEFF，写回时再前置一次 ⇒ **双 BOM**
        # 且正文首字符被污染。故按 BOM 长度**手工切片**：字节序已由编码名显式
        # 给定（`utf-16-le`），三端行为一致，不依赖"utf-16"的 BOM 推断。
        blen = 2 if enc.startswith("utf-16") else 4
        return data[blen:].decode(enc), True
    return data.decode(enc), False               # utf-8 / 显式白名单：strict


def atomic_write_bytes(path: str | os.PathLike[str], data: bytes) -> None:
    """**原子写字节**（独占临时文件 + fsync + 有界重试的原子替换；继承原 mode）。

    与旧实现的三点差异（2026-10-03 根本修复）：
    1. `tempfile.mkstemp` **独占创建**（旧实现用 `.{name}.tmp-{pid}` 确定名——
       同进程并发写同一路径会互撞，且目录可写时可被同名软链劫持）；
    2. `flush + os.fsync`（旧实现只 replace——掉电可能丢内容）；
    3. 失败**清理**临时文件（旧实现残留）。
    """
    target = os.fspath(path)
    dir_name = os.path.dirname(target) or "."
    base = os.path.basename(target)
    fd, tmp = tempfile.mkstemp(dir=dir_name, prefix=f".{base}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        try:
            if os.path.exists(target):
                os.chmod(tmp, os.stat(target).st_mode)   # 继承原权限（尽力而为）
        except OSError:
            pass
        replace_with_retry(tmp, target)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def encode_text(text: str, *, encoding: str, newline: str, bom: bool = False) -> bytes:
    """把文本编码成字节（换行按 `newline` 渲染；BOM 按原文件事实复原）。"""
    normalized = text.replace("\r\n", "\n")
    if newline != "\n":
        normalized = normalized.replace("\n", newline)
    if encoding == "utf-8-sig":
        return normalized.encode("utf-8-sig")        # 编码器自带 BOM
    raw = normalized.encode(encoding)
    if bom:
        if encoding == "utf-16-le":
            return b"\xff\xfe" + raw
        if encoding == "utf-16-be":
            return b"\xfe\xff" + raw
        if encoding == "utf-32-le":
            return b"\xff\xfe\x00\x00" + raw
        if encoding == "utf-32-be":
            return b"\x00\x00\xfe\xff" + raw
        return b"\xef\xbb\xbf" + raw                  # utf-8 + BOM
    return raw


def write_text(path: str | os.PathLike[str], text: str, *,
               encoding: str, newline: str, bom: bool = False) -> int:
    """保真写（按给定编码/换行/BOM 原子落盘）——参数取自 `TextFile` 事实。

    Returns:
        实际写入的字节数（encoded 后的长度——成功回执据此报告新大小，
        不得再用读取快照的 `size`）。
    """
    data = encode_text(text, encoding=encoding, newline=newline, bom=bom)
    atomic_write_bytes(path, data)
    return len(data)
