"""approval_presenters —— 审批**展示方**的选择单源（P2.5，产品层）。

为什么需要它（用户裁定 2026-10-10）
--------------------------------------------
审批是**一个需求**（工具调用需要主体批准），但此前有**两种交互模式**，且由
`sys.stdin.isatty()` **隐含决定**（TTY⇒本地终端面板；非 TTY⇒总线命令面）——
不可声明、不可覆盖，两模式的默认语义还不同。本项目纪律是"**一切可控、不走隐含
设计**"（`.tasks/PLAN/rg对齐与搜索能力最优路线-20261003.md:82,115`），
双路径也已被否决过（`.tasks/EXPERIENCE/架构分层裁决判例-20260913.md:43`）。

本模块把"展示方"做成**显式档位**（与"审批模式"= 谁判，正交）：

    auto（缺省，**可见的兼容档**）| local | bus

- `local`：本地交互（TTY 终端面板）——本会话内由人按键作答；
- `bus`  ：跨主体总线（发布 ask，任何进程/agent 经 `/pending` + `/decide` 作答）；
- `auto` ：按环境**推导**（TTY⇒local，否则⇒bus）——但推导结果**必须可见**
  （启动横幅与 `/approval` 都打印"auto → bus（非 TTY）"），**不是隐藏默认**。

优先级（高→低）：运行期覆盖（`/approval presenter …`） > 显式 API 声明
（`set_cli_presenter`） > 配置层（toml `[approval] presenter`） > `auto`。

`auto` 之外的显式选择是**强约束**：`local` 在非 TTY 环境下**可见拒绝**
（提示改用 `bus`），而不是悄悄降级——这正是"显式"的意义（不制造隐含行为）。

本模块只做**选择**（纯函数 + 会话级覆盖）；两档的实现仍在
`product/orch/approval_command.py`（`BusPresenter`）与
`product/cli/approval_ui.py`（本地面板），决策落点与审计不变。
"""

from __future__ import annotations

import hashlib
import os
import sys
from dataclasses import dataclass
from typing import Any

#: 展示方档位（单一来源）
PRESENTER_AUTO = "auto"
PRESENTER_LOCAL = "local"
PRESENTER_BUS = "bus"
PRESENTERS: tuple[str, ...] = (PRESENTER_AUTO, PRESENTER_LOCAL, PRESENTER_BUS)

#: 别名（命令面书写糖——未知值**可见报错**，不猜）
_ALIASES = {
    "auto": PRESENTER_AUTO, "": PRESENTER_AUTO,
    "local": PRESENTER_LOCAL, "tty": PRESENTER_LOCAL, "ui": PRESENTER_LOCAL,
    "弹窗": PRESENTER_LOCAL, "本地": PRESENTER_LOCAL,
    "bus": PRESENTER_BUS, "command": PRESENTER_BUS, "cmd": PRESENTER_BUS,
    "总线": PRESENTER_BUS, "命令": PRESENTER_BUS,
}

#: 会话级覆盖（键 = work_dir 归一字符串——与 `approval_modes._key` 同纪律）
_OVERRIDES: dict[str, str] = {}

#: **显式 API 声明**（`set_cli_presenter`；优先级低于运行期命令、高于配置层）。
#: 单独一张表而不是塞进 `_OVERRIDES`：来源（source）必须诚实（cli ≠ runtime）。
_CLI_DECLARED: dict[str, str] = {}


def _key(work_dir: str | os.PathLike[str]) -> str:
    return os.path.abspath(str(work_dir))


def normalize(arg: str) -> str:
    """档位归一（未知值 raise ValueError——调用方给**可见**错误）。"""
    token = (arg or "").strip().lower()
    if token in _ALIASES:
        return _ALIASES[token]
    raise ValueError(f"未知展示方 {arg!r}——可选：{' / '.join(PRESENTERS)}"
                     f"（别名：tty/ui=local、command/cmd=bus）")


def set_presenter(work_dir: str | os.PathLike[str], presenter: str) -> None:
    """设置会话级覆盖（须已归一——调用方走 `normalize`）。"""
    _OVERRIDES[_key(work_dir)] = presenter


def clear_presenter(work_dir: str | os.PathLike[str]) -> None:
    """清除会话级覆盖（回到显式声明/配置/auto 语义）。"""
    _OVERRIDES.pop(_key(work_dir), None)


def get_presenter(work_dir: str | os.PathLike[str]) -> str | None:
    """当前会话级覆盖（None = 未覆盖）。"""
    return _OVERRIDES.get(_key(work_dir))


def set_cli_presenter(work_dir: str | os.PathLike[str], presenter: str) -> None:
    """记录**显式 API 声明**（CLI 已无启动 flag；调用方按需记录一次）。

    为什么单独存：优先级要"运行期命令 > 显式声明 > 配置 > auto"，而**来源标签**
    （runtime/cli/config/default）必须诚实——塞进 `_OVERRIDES` 会让 cli 显示成 runtime。
    """
    _CLI_DECLARED[_key(work_dir)] = presenter


def get_cli_presenter(work_dir: str | os.PathLike[str]) -> str | None:
    """显式声明值（None = 未给）。"""
    return _CLI_DECLARED.get(_key(work_dir))


#: 配置层读取缓存（键 = work_dir 归一；值 = (内容戳, 解析结果)）——审批可能很频繁，
#: 不能每次 ask 都重解析 toml；用**最相关配置文件集的内容戳**做失效（改 toml
#: 立刻生效、无需重启；无变化则零解析）。
_CFG_CACHE: dict[str, tuple[tuple, str | None]] = {}


def _config_stamp(work_dir: str | os.PathLike[str]) -> tuple:
    """最相关配置文件集的**内容戳**（路径 + mtime_ns + size + sha256）。

    `[根因]`（2026-10-20 实测）：此前只用 `st_mtime_ns`（且转成 `float`——
    ns 量级超过 2^53，低位数被**舍入丢掉**）。Windows 同一时钟 tick 内连续写
    文件会得到**相同**的 `st_mtime_ns`（探针：3 次写只有 2 个不同值）⇒
    "改 toml 立刻生效"在高频/程序化写入下会**假命中缓存**（审批展示方仍是旧值）。
    内容哈希对任何内容变化都敏感；配置文件很小，按 ask 频率读取的代价可忽略。
    """
    try:
        from deeparche.product.orch.config import local_config_path
    except Exception:                                            # noqa: BLE001
        return ()
    parts: list[tuple] = []
    for probe in (local_config_path,):
        try:
            p = probe(str(work_dir))
        except Exception:                                        # noqa: BLE001
            continue
        if not (p and getattr(p, "is_file", lambda: False)()):
            continue
        try:
            data = p.read_bytes()
            st = p.stat()
            parts.append((str(p), st.st_mtime_ns, st.st_size,
                          hashlib.sha256(data).hexdigest()))
        except OSError:
            continue
    return tuple(parts)


def config_presenter(work_dir: str | os.PathLike[str]) -> str | None:
    """配置层声明（toml `[approval] presenter`）；未配置 ⇒ None。

    非法值**raise ValueError**（调用方 `resolve` 会把它变成**可见**的回退说明，
    而不是静默当成未配置）；读取失败（无配置/坏文件由配置层自身在启动期报）⇒ None。
    **带 mtime 失效的缓存**：审批高频，不能每次 ask 都重解析 toml；改 toml 立刻生效。
    """
    key = _key(work_dir)
    stamp = _config_stamp(work_dir)
    hit = _CFG_CACHE.get(key)
    if hit is not None and hit[0] == stamp:
        return hit[1]
    value: str | None = None
    try:
        from deeparche.product.orch.config import load_config
        merged: Any = load_config(str(work_dir))
    except Exception:                                            # noqa: BLE001
        merged = None
    raw = ((merged or {}).get("approval") or {}).get("presenter")
    if raw:
        value = normalize(str(raw))       # 非法 ⇒ 让 ValueError 冒给 resolve（可见）
    _CFG_CACHE[key] = (stamp, value)
    return value


def is_tty() -> bool:
    """环境是否可本地交互（stdin 与 stdout 都是终端——与既有判定同源）。"""
    try:
        return bool(sys.stdin.isatty() and sys.stdout.isatty())
    except Exception:                                            # noqa: BLE001
        return False


@dataclass(frozen=True)
class PresenterPlan:
    """展示方决策结果（**可见**——调用方打印 `describe()`）。"""

    declared: str        # 声明档位（auto/local/bus）
    source: str          # 声明来源：runtime / cli / config / default
    effective: str       # 实际生效档位（local/bus——auto 已推导）
    tty: bool

    def describe(self) -> str:
        """一行可见描述（启动横幅与 `/approval` 共用同一份——展示单源）。

        **始终带上来源**（runtime/cli/config/default）——"从哪来的"本身就是
        可控性的一部分（隐含决定正是要消灭的东西）。
        """
        if self.declared == PRESENTER_AUTO:
            base = (f"auto → {self.effective}"
                    f"（{'TTY 可用本地面板' if self.tty else '非 TTY，走跨主体总线'}）")
        else:
            base = self.declared
        return f"{base}（来源={self.source}）"


def resolve(work_dir: str | os.PathLike[str], *,
            cli: str | None = None, tty: bool | None = None) -> PresenterPlan:
    """解析生效展示方（**纯函数**——除会话级覆盖外无副作用）。

    Args:
        cli: 显式声明值（None = 未给；CLI 已无启动 flag）
        tty: 覆盖环境判定（测试用；None = 取 `is_tty()`）
    """
    tty_now = is_tty() if tty is None else bool(tty)
    declared, source = PRESENTER_AUTO, "default"
    override = get_presenter(work_dir)
    cli_decl = cli if cli is not None else get_cli_presenter(work_dir)
    if override:
        declared, source = override, "runtime"
    elif cli_decl:
        declared, source = normalize(cli_decl), "cli"   # 非法值 ⇒ 调用方可见报错
    else:
        try:
            cfg = config_presenter(work_dir)
        except ValueError as exc:
            cfg, source = None, f"config-invalid（{exc}）"   # 非法配置：回退 auto 但**可见**
        else:
            if cfg:
                declared, source = cfg, "config"
    effective = declared
    if declared == PRESENTER_AUTO:
        effective = PRESENTER_LOCAL if tty_now else PRESENTER_BUS
    return PresenterPlan(declared=declared, source=source,
                         effective=effective, tty=tty_now)


def local_unavailable(plan: PresenterPlan) -> str | None:
    """显式 `local` 但环境不可本地交互 ⇒ **可见拒绝**原因（None = 可用）。

    为什么拒绝而不是降级：用户显式声明了 local，静默改用 bus 会**违背声明**
    （正是要消灭的隐含行为）；宁可启动/运行时报错并给出正确用法。
    """
    if plan.declared == PRESENTER_LOCAL and not plan.tty:
        return ("已声明 approval-presenter=local，但当前环境不是 TTY（stdin/stdout "
                "非终端）⇒ 无法本地终端交互。请改用 [approval].presenter = \"bus\""
                "（或运行期 `/approval presenter bus`）——总线模式下任何进程/agent "
                "可经 `/pending` + `/decide` 作答。")
    return None


def describe(work_dir: str | os.PathLike[str], *,
             cli: str | None = None) -> str:
    """多行现状（`/approval` 无参展示用——含档位/来源/推导/可用性）。"""
    plan = resolve(work_dir, cli=cli)
    lines = [f"审批展示方：{plan.effective}", f"  声明：{plan.describe()}"]
    bad = local_unavailable(plan)
    if bad:
        lines.append(f"  ⚠ {bad}")
    return "\n".join(lines)


def _reset_for_tests() -> None:
    _OVERRIDES.clear()
    _CLI_DECLARED.clear()
    _CFG_CACHE.clear()


__all__ = [
    "PRESENTER_AUTO", "PRESENTER_LOCAL", "PRESENTER_BUS", "PRESENTERS",
    "PresenterPlan", "normalize", "set_presenter", "clear_presenter",
    "get_presenter", "set_cli_presenter", "get_cli_presenter",
    "config_presenter", "is_tty", "resolve",
    "local_unavailable", "describe",
]
