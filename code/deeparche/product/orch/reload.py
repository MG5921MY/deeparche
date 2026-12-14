"""工作区切换（重装配 + 新会话）——序列单源（2026-10-15）。

**语义**（用户 2026-10-15 裁定）：切工作区**不是**"改一个执行目录"，而是
**等价于用新 work_dir 重启**——重载工作区上下文（配置 / 权限 / 指令 / 技能 /
MCP / 沙箱 / 工具）+ **开新会话**（原会话按 work_dir 保留，`/sessions resume` 可回）。
`/cd`（按路径）与 `/workspace use`（按登记引用）是**同一语义的两个入口**。

**为什么是"重装配"而不是"窄化重建"**：配置 / 权限 / 指令 / 技能 / MCP / 预设
全部在**装配期**固化（`assemble_session` 只在装配期被调用）——只重建执行面
（sandbox / 工具闭包 / 渲染 / 会话目录 / checkpoint）会让"切到新项目后那里的
`AGENTS.md` / 权限 / 技能不生效"，语义不完整。

**为什么是"新会话"而不是"保留当前对话"**：保留对话就必须**中途重建 system**
（缓存红线杀手）；新会话天然是新 system。且 `assemble_session` 本身建新会话
（`current_session_id = session.session_id`）⇒ 零额外机制。

**职责边界**（路径单一 + 职责分离）：
- **本模块持有"序列"**：归一化 → 信任门禁 → 幂等判定 → 调面的重建 → 统一结果契约；
- **面持有"实现"**：`rebuild(target) -> dict`——各面用**自己装配段**重装配并把结果
  替换到自己的活引用上（CLI 走 `_CliEnv` 单载体；服务面走 `ProductRuntime` 实例字段）；
- 命令层（`actions/cwd.py` / `actions/workspace.py`）**只调钩子**，不自己判门禁
  （门禁判据单源在本模块 ⇒ 消除"两处各判一次"的漂移）。

幂等：目标与当前同一（`realpath` 归一）⇒ `noop: True`，**不触发重建**。
"""

from __future__ import annotations

import os
from typing import Any, Callable

# 结果契约（面与命令层共用——键名即协议）
_OK_KEYS = ("work_dir", "noop", "rebuilt", "not_rebuilt", "preserved", "queue")


def reload_workspace(*, target: str, rebuild: Callable[[str], dict],
                     current: str = "") -> dict:
    """工作区切换序列（**单源**）——门禁 / 归一化 / 幂等 / 结果契约。

    Args:
        target: 目标工作区（路径或已解析的引用——由调用方解析引用后传入）。
        rebuild: 面的重建实现——`rebuild(resolved) -> dict`（重装配 + 替换活引用），
            返回可含 `session_id` / `rebuilt` / `not_rebuilt` / `preserved` 等
            展示字段。
        current: 当前生效 work_dir（幂等判定基准；空 = 不判幂等）。

    Returns:
        成功：`{ok: True, work_dir, noop, rebuilt, not_rebuilt, …面的字段}`
        - `rebuilt`: 本次**实际重建**的生命周期项（`workspace` / `session` /
          `commands` / `channel_tools` / `tool_view` / `hot_reload`）；
        - `not_rebuilt`: `[{item, reason}]`（未重建项与原因——不猜）；
        - `preserved`: 保留的活绑定（如 `on_approval` = `live`）；
        - `queue`: 面填充 `cleared` / `preserved`（本序列不接触队列）。
        失败：`{ok: False, error, work_dir, hint}`——
        `error` 取值 `not_a_dir`（目录不存在）/ `untrusted`（未登记为工作区）；
        `hint` 是**可直接展示**的完整修复指引（命令层原样 emit）。
    """
    from deeparche.product.orch.config import resolve_work_dir
    from deeparche.product.orch.workspaces import is_trusted_workspace

    # ① 归一化（单一入口——与 `--work-dir` 同源）
    resolved = resolve_work_dir(target)
    # ② 目录存在性（先于门禁：不存在的路径无从谈信任）
    if not os.path.isdir(resolved):
        return {"ok": False, "error": "not_a_dir", "work_dir": resolved,
                "hint": f"目录不存在：{resolved}"}
    # ③ 信任门禁（**严格语义**：未登记一律拒绝——不静默、不自动登记）
    if not is_trusted_workspace(resolved):
        return {"ok": False, "error": "untrusted", "work_dir": resolved,
                "hint": (f"未登记为工作区，拒绝切换：{resolved}\n"
                         f"  先登记：`/workspace add {resolved}`，再重试")}
    # ④ 幂等（realpath 归一——大小写/junction/相对写法差异不触发重建）
    if current and os.path.realpath(resolved) == os.path.realpath(str(current)):
        return {"ok": True, "work_dir": resolved, "noop": True,
                "rebuilt": [], "not_rebuilt": []}
    # ⑤ 重建（面自持实现）
    result: Any = rebuild(resolved) or {}
    if not isinstance(result, dict):                     # 防御：面契约错误可见
        result = {}
    out = {"ok": True, "work_dir": resolved, "noop": False,
           "rebuilt": list(result.get("rebuilt") or []),
           "not_rebuilt": list(result.get("not_rebuilt") or [])}
    for key, value in result.items():
        if key not in out and key not in ("ok", "work_dir", "noop"):
            out[key] = value
    return out
