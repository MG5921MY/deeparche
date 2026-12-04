"""统一模板占位符（H1 2026-09-25）——**唯一 render 入口**。

背景：配置面（如 `[providers.<id>.headers]`）需要会话/进程/请求级动态值
（网关亲和头、请求追踪头等）。此前只有 `${ENV}` 一种插值（密钥不进 toml）。
本模块把两类占位符收敛到**同一遍 render**——禁止各处自行 replace/format。

规则（单源语义）：
- **单串混合**：`${ENV}`（环境变量）与 `{name}`（注册表）可混排；
- **转义**：`{{` → `{`，`}}` → `}`（其余花括号——如 JSON 片段——原样保留）；
- **未注册 `{name}` → 报错**（`PlaceholderError ⊂ ValueError`，含键路径 +
  文档指路）——不静默保留（配置错误必须可见）；
- **单遍扫描**（正则一次替换）——替换值不再被二次扫描（无注入面）；
- 稳定性分级：`session`（同会话恒定）/ `process`（进程内恒定）/
  `per_call`（每次 render 变）——详见 `docs/extending.md`「模板占位符」。

接线（产品单源）：
    ctx = RenderContext(session_id=..., provider_id=..., model=..., ...)
    render("${TOKEN}-{session_id}", ctx)            # 直接渲染
    make_headers_renderer(ctx)                      # adapter 请求前整表渲染
    make_child_renderer_factory(ctx)                # 子代理重绑（自身 session_id）

字段可为**普通值或取值函数**（`Callable[[], str]`）——展示层用函数接入
运行时可变量（provider/model 切换后自动生效），测试用普通值即可。
"""

from __future__ import annotations

import os
import re
import secrets
import socket
import time
import uuid as _uuid
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping

# ============================================================
# 稳定性分级（文档与注册表同源——表内 stability 列）
# ============================================================

STABILITY_SESSION = "session"      # 同会话恒定（网关亲和可用）
STABILITY_PROCESS = "process"      # 进程内恒定（同一次运行不变）
STABILITY_PER_CALL = "per_call"    # 每次 render 变（勿作亲和键）

# 文档指路（未知名报错文案引用——与 docs/extending.md 节标题一致）
DOC_POINTER = "docs/extending.md「模板占位符」"

# 进程级运行 id（process 稳定性：同进程所有 render 相同）
RUN_ID = f"{socket.gethostname() or 'host'}-{os.getpid()}-{secrets.token_hex(4)}"


class PlaceholderError(ValueError):
    """占位符错误（未知名/缺失环境变量/无上下文）——配置错误可见。"""


@dataclass(frozen=True)
class Placeholder:
    """注册项（name → 取值函数 + 稳定性 + 说明——文档同源的数据面）。"""

    name: str
    fn: Callable[["RenderContext"], str]
    stability: str
    doc: str = ""


class PlaceholderRegistry:
    """占位符注册表（单一权威——文档表与注册表由测试机械核对）。"""

    def __init__(self) -> None:
        self._items: dict[str, Placeholder] = {}

    def register(self, name: str, fn: Callable[["RenderContext"], str],
                 stability: str, doc: str = "") -> None:
        """注册（重名 → 显式报错——防两处实现漂移）。"""
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name or ""):
            raise ValueError(f"占位符名非法: {name!r}（须匹配 [A-Za-z_][A-Za-z0-9_]*）")
        if stability not in (STABILITY_SESSION, STABILITY_PROCESS,
                             STABILITY_PER_CALL):
            raise ValueError(
                f"占位符 {name!r} 稳定性非法: {stability!r}"
                f"（可用: {STABILITY_SESSION}/{STABILITY_PROCESS}/"
                f"{STABILITY_PER_CALL}）")
        if name in self._items:
            raise ValueError(f"占位符 {name!r} 重复注册（注册表单源）")
        self._items[name] = Placeholder(name=name, fn=fn,
                                        stability=stability, doc=doc)

    def names(self) -> list[str]:
        """全部名字（稳定顺序——文档表核对用）。"""
        return sorted(self._items)

    def items(self) -> list[Placeholder]:
        """全部注册项（按名排序）。"""
        return [self._items[n] for n in self.names()]

    def stability_of(self, name: str) -> str:
        """稳定性（未注册 → PlaceholderError）。"""
        item = self._items.get(name)
        if item is None:
            raise PlaceholderError(self._unknown_msg(name, where=""))
        return item.stability

    def resolve(self, name: str, ctx: "RenderContext | None",
                *, where: str = "") -> str:
        """取值（未注册 → PlaceholderError；值统一转 str）。"""
        item = self._items.get(name)
        if item is None:
            raise PlaceholderError(self._unknown_msg(name, where=where))
        if ctx is None:
            raise PlaceholderError(
                f"{where or '{...}'}: 缺少 RenderContext——无法解析"
                f" {{{name}}}；文档: {DOC_POINTER}")
        return str(item.fn(ctx))

    def _unknown_msg(self, name: str, *, where: str) -> str:
        avail = ", ".join(self.names())
        prefix = f"{where}: " if where else ""
        return (f"{prefix}未知占位符 {{{name}}}——可用: {avail}；"
                f"文档: {DOC_POINTER}")


DEFAULT_REGISTRY = PlaceholderRegistry()


# ============================================================
# 渲染上下文（字段可普通值或 Callable——运行时可变值用函数接入）
# ============================================================

def _live(value: Any) -> str:
    """字段求值（Callable → 调用；None → ""）。"""
    if callable(value):
        value = value()
    return "" if value is None else str(value)


@dataclass
class RenderContext:
    """渲染上下文（配置面动态值来源）。

    session 级字段（session_id/provider_id/model/agent_name）在展示层接
    运行时可变量（函数），切换供应商/模型/预设后无需重建即可生效；
    子代理经 `child()` 派生（session_id = 子代理自身 id）。
    """

    session_id: Any = ""             # str | Callable[[], str]
    # 请求级缓存亲和键（2026-10-21）：main/summarize = 主会话 id；
    # title/reviewer = f"{session_id}:{spec.name}"；空 = 回退 session_id。
    # 与 session_id 分离：session_id 永远是真实会话，affinity_key 才是
    # 供应商 header/body 应写入的路由/缓存键。
    affinity_key: Any = ""
    parent_session_id: Any = ""      # 主会话为空
    work_dir: Any = ""
    provider_id: Any = ""
    model: Any = ""
    agent_name: Any = ""
    run_id: str = field(default_factory=lambda: RUN_ID)
    env: Mapping[str, str] | None = None   # None → os.environ（测试可注入）
    _uuid_session: str = field(default="", repr=False, compare=False)

    # ---- 字段求值 ----

    def live(self, name: str) -> str:
        """按名求值（注册表函数统一经此读取）。"""
        return _live(getattr(self, name, ""))

    def affinity(self) -> str:
        """本次请求的缓存亲和键；未显式设置 = 会话 id。"""
        value = _live(getattr(self, "affinity_key", ""))
        return value or _live(self.session_id)

    def uuid_session(self) -> str:
        """会话级随机 id（首次生成后恒定——同 ctx 实例）。"""
        if not self._uuid_session:
            self._uuid_session = _uuid.uuid4().hex
        return self._uuid_session

    def env_get(self, name: str) -> str | None:
        """环境变量读取（未配置 env 时走 os.environ）。"""
        source = self.env if self.env is not None else os.environ
        return source.get(name)

    # ---- 子代理派生 ----

    def child(self, session_id: str, parent_session_id: str) -> "RenderContext":
        """子代理上下文（session_id = 自身 id；其余字段继承——含运行时取值）。"""
        return replace(self, session_id=str(session_id),
                       affinity_key="",       # 回退为子代理自身 session_id
                       parent_session_id=str(parent_session_id),
                       _uuid_session="")


# ============================================================
# 单遍渲染（唯一入口）
# ============================================================

# 单遍模式：`{{`/`}}` 转义 | `${ENV}` | `{name}`
# 其余 `{...}`（无花括号转义/非法名——如 JSON 片段 `{"a":1}`）原样保留。
#: 名字模式**单源**在 `orch/providers.ENV_NAME_PATTERN`（B4 2026-10-16）——
#: 本模块只是把它与 `{{`/`{name}` 合并成**单遍模式**（形态不同属正当分流）。
from deeparche.orch.providers import ENV_NAME_PATTERN as _NAME

_TOKEN_RE = re.compile(
    r"\{\{|\}\}"
    r"|\$\{(?P<env>" + _NAME + r")\}"
    r"|\{(?P<ph>" + _NAME + r")\}")


def render(text: str, ctx: RenderContext | None = None, *,
           where: str = "", registry: PlaceholderRegistry | None = None) -> str:
    """渲染单串（`${ENV}` + `{name}` 混合；唯一入口）。

    Args:
        text: 模板串（None → ""）
        ctx: 渲染上下文（含 `{name}` 时必须提供）
        where: 键路径（错误信息定位——如 `[providers.x] headers.k`）
        registry: 注册表（默认 DEFAULT_REGISTRY）

    Raises:
        PlaceholderError: 未注册占位符 / 环境变量缺失或为空 / 无上下文
    """
    if not text:
        return "" if text is None else str(text)
    reg = registry if registry is not None else DEFAULT_REGISTRY
    text = str(text)

    def _sub(m: "re.Match[str]") -> str:
        token = m.group(0)
        if token == "{{":
            return "{"
        if token == "}}":
            return "}"
        env_name = m.group("env")
        if env_name is not None:
            value = ctx.env_get(env_name) if ctx is not None else \
                os.environ.get(env_name)
            if not value:
                prefix = f"{where}: " if where else ""
                raise PlaceholderError(
                    f"{prefix}引用的环境变量 {env_name} 未设置（或为空）")
            return value
        return reg.resolve(m.group("ph"), ctx, where=where)

    return _TOKEN_RE.sub(_sub, text)


def render_headers(headers: Mapping[str, str], ctx: RenderContext | None = None,
                   *, where: str = "",
                   registry: PlaceholderRegistry | None = None) -> dict[str, str]:
    """渲染 headers 整表（键路径 = `where.<header>`——错误可定位到具体头）。"""
    out: dict[str, str] = {}
    for key, value in dict(headers or {}).items():
        key = str(key)
        path = f"{where}.{key}" if where else key
        out[key] = render(value, ctx, where=path, registry=registry)
    return out


def needs_render(headers: Mapping[str, str] | None) -> bool:
    """headers 是否含占位符（决定是否接入渲染器——静态头零变化）。"""
    return any("{" in str(v) for v in dict(headers or {}).values())


def make_headers_renderer(
    ctx: RenderContext, *, where: str = "[providers] headers",
    registry: PlaceholderRegistry | None = None,
) -> Callable[[Mapping[str, str]], dict[str, str]]:
    """请求前渲染器（整表）——平台 adapter 每请求调用（per_call 值可变）。

    返回的 callable 签名 = 平台 `headers_render` 契约：
        (headers: Mapping[str, str]) -> dict[str, str]
    """
    def _render(headers: Mapping[str, str]) -> dict[str, str]:
        return render_headers(headers, ctx, where=where, registry=registry)
    return _render


def make_child_renderer_factory(
    ctx: RenderContext, *, where: str = "[providers] headers",
    registry: PlaceholderRegistry | None = None,
) -> Callable[[str, str], Callable[[Mapping[str, str]], dict[str, str]]]:
    """子代理渲染器工厂（平台 `headers_render_child` 契约）：

        (child_session_id, parent_session_id) -> headers 渲染器

    子代理 `{session_id}` = 自身 id、`{parent_session_id}` = 父 id；
    其余字段（provider/model/...）继承父上下文（运行时取值继续生效）。
    """
    def _factory(child_session_id: str, parent_session_id: str):
        return make_headers_renderer(
            ctx.child(child_session_id, parent_session_id),
            where=where, registry=registry)
    return _factory


# ============================================================
# 内置注册（P0 + P1——doc 列供文档同源核对）
# ============================================================

def _app_version(_: RenderContext) -> str:
    import deeparche  # 惰性（避免包初始化早于本模块时拿不到属性）
    return str(getattr(deeparche, "__version__", "") or "")


def _hostname(_: RenderContext) -> str:
    try:
        return socket.gethostname() or ""
    except Exception:  # noqa: BLE001 —— 平台差异兜底（空值不阻断渲染）
        return ""


def _username(_: RenderContext) -> str:
    for key in ("DEEPARCHE_USERNAME", "USERNAME", "USER", "LOGNAME"):
        value = os.environ.get(key)
        if value:
            return value
    try:
        import getpass
        return getpass.getuser() or ""
    except Exception:  # noqa: BLE001 —— 无账户环境（容器）兜底
        return ""


def _work_dir_name(ctx: RenderContext) -> str:
    raw = ctx.live("work_dir")
    return Path(raw).name if raw else ""


def _nanoid(_: RenderContext) -> str:
    """nanoid 风格（默认 21 字符——URL 安全字母表，secrets 随机源）。"""
    alphabet = ("_-0123456789abcdefghijklmnopqrstuvwxyz"
                "ABCDEFGHIJKLMNOPQRSTUVWXYZ")
    return "".join(secrets.choice(alphabet) for _ in range(21))


def _register_builtins(reg: PlaceholderRegistry) -> None:
    """内置占位符（P0 + P1——H1 集合；P2 未注册）。"""
    # ---- session：同会话恒定（网关亲和可用）----
    reg.register("session_id", lambda c: c.live("session_id"),
                 STABILITY_SESSION, "会话 id（子代理 = 自身 id）")
    reg.register("affinity_key", lambda c: c.affinity(),
                 STABILITY_SESSION,
                 "请求级缓存亲和键（主/summarize=会话 id；title/reviewer=隔离 key）")
    reg.register("parent_session_id", lambda c: c.live("parent_session_id"),
                 STABILITY_SESSION, "父会话 id（主会话为空串）")
    reg.register("uuid_session", lambda c: c.uuid_session(),
                 STABILITY_SESSION, "会话级随机 id（首次渲染生成后恒定）")
    reg.register("provider_id", lambda c: c.live("provider_id"),
                 STABILITY_SESSION, "当前供应商 id（[providers.<id>]）")
    reg.register("model", lambda c: c.live("model"),
                 STABILITY_SESSION, "当前模型名")
    reg.register("agent_name", lambda c: c.live("agent_name"),
                 STABILITY_SESSION, "当前智能体预设名（缺省空串）")
    # ---- process：进程内恒定 ----
    reg.register("work_dir_name", _work_dir_name,
                 STABILITY_PROCESS, "工作目录名（work_dir 的 basename）")
    reg.register("run_id", lambda c: c.run_id,
                 STABILITY_PROCESS, "本次运行 id（host-pid-随机——同进程恒定）")
    reg.register("app_version", _app_version,
                 STABILITY_PROCESS, "deeparche 版本（如 0.23.0）")
    reg.register("hostname", _hostname,
                 STABILITY_PROCESS, "主机名（失败为空串）")
    reg.register("username", _username,
                 STABILITY_PROCESS, "用户名（环境变量优先——可能为空）")
    # ---- per_call：每次 render 变（勿作亲和键）----
    reg.register("uuid", lambda c: str(_uuid.uuid4()),
                 STABILITY_PER_CALL, "随机 UUID4（每请求）")
    reg.register("nanoid", _nanoid,
                 STABILITY_PER_CALL, "nanoid 风格随机 id（21 字符，每请求）")
    reg.register("random_hex", lambda c: secrets.token_hex(16),
                 STABILITY_PER_CALL, "随机 16 字节 hex（32 字符，每请求）")
    reg.register("unix", lambda c: str(int(time.time())),
                 STABILITY_PER_CALL, "Unix 秒级时间戳（每请求）")
    reg.register("iso_time", lambda c: datetime.now(timezone.utc).isoformat(
        timespec="seconds"), STABILITY_PER_CALL, "ISO8601 UTC 时间（每请求）")
    reg.register("date", lambda c: datetime.now(timezone.utc).date().isoformat(),
                 STABILITY_PER_CALL, "UTC 日期 YYYY-MM-DD（每请求）")


_register_builtins(DEFAULT_REGISTRY)
