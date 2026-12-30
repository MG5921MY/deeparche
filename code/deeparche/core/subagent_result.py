"""子代理结构化结果单源（0.8.0 审计 B5——消除双实现）。

结构包共识（对齐 kilocode <task> / MiMo <actor_result>）：父代理以普通
工具结果消费——无需新事件类型。

分层（check_dependencies LAYER_RULES）：
- core 持有协议模板与格式化**单源**；
- orch（SubAgentManager.format_result——后台注入/工具成功路径）与
  builtin（subagent 工具回退/错误包装、最小执行器）共同引用——
  builtin 仅依赖 core 的约束下仍保持单一实现（此前两处分叉：
  builtin 副本缺 label 注入）。

T1（2026-10-04）——结构化结果协议扩展：
- 信封在开标签之后、正文之前可插入受控块 `<summary>` / `<artifacts>` /
  `<next_suggestions>`（**全缺省时输出与旧实现逐字节相同**——兼容性铁律）；
- `extract_artifacts`：从 messages_log 机械提取产出物（**不调模型**）。
"""

from __future__ import annotations

import json
from typing import Any

from deeparche.core.types import parse_tool_arguments

# ============================================================
# 子代理名单 label 规则（单一实现；builtin/orch 共用）
# ============================================================

def normalize_subagent_label(label: Any, *, allow_none: bool = True) -> str | None:
    """归一化子代理名单 label（单源；1-128 Unicode 字符、无控制字符）。

    - None：allow_none=True 返回 None；否则返回 "";
    - 非 str：ValueError；
    - 去首尾空白；空/纯空白 → "";
    - 非空：长度 1..128 且不含控制字符（ord < 32），否则 ValueError。
    """
    if label is None:
        return None if allow_none else ""
    if not isinstance(label, str):
        raise ValueError(f"label 必须为字符串（实际 {type(label).__name__}）")
    text = label.strip()
    if not text:
        return ""
    if len(text) > 128 or any(ord(ch) < 32 for ch in text):
        raise ValueError("label 非法——须为 1-128 字符且不含控制字符")
    return text


def validate_stored_subagent_label(label: Any) -> str:
    """严格校验名单条目中的已存 label（空串或已归一化的 1-128 非空值）。

    复用 `normalize_subagent_label` 单源规则；存储形态必须已归一化
    （非 str / 超长 / 控制字符 / 首尾空白 / 纯空白 → ValueError）。
    """
    if not isinstance(label, str):
        raise ValueError("label 必须为字符串")
    if label == "":
        return label
    normalized = normalize_subagent_label(label, allow_none=False)
    if normalized != label:
        raise ValueError("label 非法——须为空串或 1-128 字符且不含控制字符/首尾空白")
    return label


SUBAGENT_RESULT_TEMPLATE = (
    '<subagent_result status="{status}" depth="{depth}">\n{output}\n'
    "</subagent_result>"
)

# artifacts 受控枚举（T1/F1——type 只允许这四类）
ARTIFACT_TYPES = ("file", "finding", "patch", "data")

# 机械提取产出物的工具（T1/F1——写/改文件 ⇒ type=file）
_ARTIFACT_FILE_TOOLS = ("write", "edit")

# finding 约定标记（T1/F1——机械扫描；无标记 ⇒ 无 finding）
_FINDING_MARKER = "[artifact:"


def _render_blocks(summary: str | None, artifacts: list | None,
                   next_suggestions: list | None) -> str:
    """渲染开标签之后、正文之前的受控块（全空 ⇒ 空串——字节兼容）。

    块顺序固定：summary → artifacts → next_suggestions。
    """
    blocks = ""
    if summary is not None:
        blocks += f"<summary>{summary}</summary>\n"
    if artifacts:
        blocks += "<artifacts>\n"
        for item in artifacts:
            a = item if isinstance(item, dict) else {}
            atype = str(a.get("type") or "")
            if atype == "file":
                blocks += f'  <artifact type="file" path="{a.get("path", "")}" />\n'
            else:
                blocks += (f'  <artifact type="{atype}" '
                           f'text="{a.get("text", "")}" />\n')
        blocks += "</artifacts>\n"
    if next_suggestions:
        blocks += "<next_suggestions>\n"
        for s in next_suggestions:
            blocks += f"  <suggestion>{s}</suggestion>\n"
        blocks += "</next_suggestions>\n"
    return blocks


def format_subagent_result(status: str, depth: int, output: str, *,
                           session_id: str | None = None,
                           label: str | None = None,
                           summary: str | None = None,
                           artifacts: list | None = None,
                           next_suggestions: list | None = None) -> str:
    """格式化 <subagent_result>（唯一实现——所有调用路径共用）。

    信封为**非转义容器**（C6 2026-09-16——接受现状，不做属性/正文转义）：
    `output` 正文若含 `</subagent_result>`，严格扫描式解析方按**首个闭合
    标签**截断；框架自身把结果当普通文本消费（共识信封——对齐 kilocode
    `<task>` / MiMo `<actor_result>`）。需要无损解析时改用旁路结构化数据
    （`status`/`depth`/`session`/`label` 为受控属性）。协议 13 §6 同注。

    T1 扩展：新增 `summary` / `artifacts` / `next_suggestions` 三个可选块，
    插在**开标签之后、正文之前**（块顺序：summary → artifacts →
    next_suggestions）。**三者全缺省时输出与旧实现逐字节相同**（兼容性
    铁律——旧测试零修改通过是最强证据）。

    Args:
        status: 结果状态（ok / error / cancelled / …）
        depth: 子代理深度
        output: 输出正文
        session_id: 可选——持久化会话 id（续接凭据；存在时注入属性）
        label: 可选——人类可读标签（存在时注入属性）
        summary: 可选——一句话摘要（None = 不注入该块）
        artifacts: 可选——产出物清单（list[dict]；空/None = 不注入该块）
        next_suggestions: 可选——下一步建议（list[str]；空/None = 不注入）

    Returns:
        结构化结果文本（父代理以普通工具结果消费）
    """
    # 分段拼装（T1）：开标签（含属性）+ 受控块 + 正文 + 闭标签。
    # 属性顺序 status → depth → [session] → [label] 与旧 `.replace('">',…)`
    # 注入顺序一致；无块时逐字节等同旧模板。
    attrs = f'status="{status}" depth="{depth}"'
    if session_id:
        attrs += f' session="{session_id}"'
    if label:
        attrs += f' label="{label}"'
    blocks = _render_blocks(summary, artifacts, next_suggestions)
    return (f"<subagent_result {attrs}>\n"
            f"{blocks}{output}\n"
            "</subagent_result>")


def extract_artifacts(messages_log: list | None = None,
                      tool_calls: list | None = None) -> list[dict]:
    """从子代理消息日志**机械**提取产出物（T1/F1——纯机械，不调模型）。

    提取规则：
    - `write` / `edit` 工具调用的 `path` 参数 ⇒
      `{"type": "file", "path": …}`（按出现顺序去重）；
    - assistant 正文中形如 `[artifact:<text>]` 的**约定标记** ⇒
      `{"type": "finding", "text": <text>}`（无标记 ⇒ 无 finding）。

    注意：本函数不做模型推理，也不解析自由文本语义——只认结构化字段与
    显式约定标记。`tool_calls` 为兼容参数（当前实现以 `messages_log`
    的结构化 `tool_calls` 字段为准；字符串摘要形式不解析）。

    Args:
        messages_log: SessionLog.to_list() 产物（assistant 条目含
            `tool_calls[].function.{name,arguments}`）
        tool_calls: 兼容占位（保留签名；当前不消费）

    Returns:
        产出物列表（可能为空）
    """
    out: list[dict] = []
    seen: set[str] = set()
    for entry in (messages_log or []):
        if not isinstance(entry, dict) or entry.get("role") != "assistant":
            continue
        for call in (entry.get("tool_calls") or []):
            fn = (call or {}).get("function") if isinstance(call, dict) else None
            fn = fn or {}
            name = str(fn.get("name") or "")
            if name not in _ARTIFACT_FILE_TOOLS:
                continue
            # F3（2026-10-16）：**收敛点不留旧包装**——`parse_tool_arguments`
            # 自身已吞掉 `JSONDecodeError` 并保证返回 dict（非 str/dict 也回 `{}`）
            # ⇒ 此前外层的 `isinstance` + `try/except (ValueError, TypeError)`
            # 是**不可达防御**（`json.loads` 的 JSONDecodeError 是其子类且已被
            # 内部捕获），且与 `core/loop.py` 四处直接调用**写法不一致**
            # （同一单源两种形态 ⇒ 下次改一处漏一处）。
            args = parse_tool_arguments(fn.get("arguments"))
            path = str(args.get("path") or "").strip()
            key = f"file:{path}"
            if path and key not in seen:
                seen.add(key)
                out.append({"type": "file", "path": path})
        # finding 约定标记（机械扫描——无标记则无）
        content = entry.get("content")
        if isinstance(content, str):
            for line in content.splitlines():
                idx = line.find(_FINDING_MARKER)
                if idx < 0:
                    continue
                text = line[idx + len(_FINDING_MARKER):].rstrip("]").strip()
                key = f"finding:{text}"
                if text and key not in seen:
                    seen.add(key)
                    out.append({"type": "finding", "text": text})
    return out
