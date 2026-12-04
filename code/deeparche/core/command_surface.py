"""命令面数据契约（core——不依赖任何 parser/第三方库）。

平台 parser 产出本结构；core 策略只消费结构，不解析字符串。
"""

from __future__ import annotations

from dataclasses import dataclass


def canonical_redirect_target(value: str) -> str:
    """redirect target 的唯一 canonical 提取点：去一层外层匹配引号。

    只处理 target 的**最外层成对引号**（single/double）；引号内空格保留。
    这不是通用 shell 去引号器，也不改写执行命令。
    """
    text = str(value or "").strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "'\"":
        return text[1:-1]
    return text


@dataclass(frozen=True)
class ParseDiagnostic:
    """parser 的结构诊断（观察事实；不是 allow/deny 裁决）。"""

    code: str
    message: str = ""


@dataclass(frozen=True)
class OpaquePayload:
    """无法静态观察的 wrapper payload（encoded/file/dynamic/other）。"""

    executable: str
    kind: str
    reason: str = ""
    raw: str = ""


@dataclass(frozen=True)
class Observation:
    """节点/命令面的观察结果。

    complete | partial | failed | opaque | dynamic | mixed | unavailable
    """

    status: str = "complete"
    fragments: tuple[str, ...] = ()
    diagnostics: tuple[ParseDiagnostic, ...] = ()
    raw: str = ""

    @property
    def observable(self) -> bool:
        return self.status == "complete"


@dataclass(frozen=True)
class Redirect:
    """一条重定向（目标已去引号）。"""

    target: str
    operator: str = ">"

    def __post_init__(self) -> None:
        # 契约由生产点 + 构造点共同保证：任何 parser 分支违反都 fail-visible。
        if self.target != canonical_redirect_target(self.target):
            raise ValueError(
                "Redirect.target 必须已去外层引号（parser canonical 契约）")

    _OUTPUT_OPERATORS = frozenset({">", ">>", ">|", "&>", "&>>", ">&"})
    _SAFE_DEVICE_TARGETS = frozenset({
        "/dev/null", "/dev/stdout", "/dev/stderr", "/dev/tty"})
    _SAFE_DEVICE_PREFIXES = ("/dev/shm/", "/dev/fd/")

    @property
    def is_output(self) -> bool:
        return self.operator in self._OUTPUT_OPERATORS

    @property
    def safe_device_target(self) -> bool:
        target = self.target.replace("\\", "/")
        return (target in self._SAFE_DEVICE_TARGETS
                or target.startswith(self._SAFE_DEVICE_PREFIXES))

    @property
    def dangerous_device_output(self) -> bool:
        target = self.target.replace("\\", "/")
        return (self.is_output and target.startswith("/dev/")
                and not self.safe_device_target)


@dataclass(frozen=True)
class CommandSegment:
    """一条实际命令（wrapper 已剥离；argv[0] 为命令名）。"""

    argv: tuple[str, ...] = ()
    redirects: tuple[Redirect, ...] = ()
    wrappers: tuple[str, ...] = ()
    nested: tuple["CommandSurface", ...] = ()
    observation: Observation = Observation()
    raw: str = ""
    opaque_payloads: tuple[OpaquePayload, ...] = ()

    @property
    def command(self) -> str:
        """canonical subject（仅用于用户 full-command wildcard 匹配）。"""
        return " ".join(self.argv)


@dataclass(frozen=True)
class CommandSurface:
    """一条命令的解析结果（分段 + 嵌套 + 观察状态 + 原文）。"""

    shell: str
    segments: tuple[CommandSegment, ...] = ()
    observation: Observation = Observation()
    raw: str = ""
    diagnostics: tuple[ParseDiagnostic, ...] = ()
    opaque_payloads: tuple[OpaquePayload, ...] = ()
    fragments: tuple[str, ...] = ()

    def all_segments(self) -> list[CommandSegment]:
        out: list[CommandSegment] = []
        queue = list(self.segments)
        seen: set[int] = set()
        while queue:
            seg = queue.pop(0)
            if id(seg) in seen:
                continue
            seen.add(id(seg))
            out.append(seg)
            for sub in seg.nested:
                queue.extend(sub.segments)
        return out
