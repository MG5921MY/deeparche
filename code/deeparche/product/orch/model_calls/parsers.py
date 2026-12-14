"""
SystemModelCall JSON 输出解析（`output_mode="json"`——批 S1 2026-09-23）。

契约（S0 决策 #5）：通道 C 的 **json 模式**输出强制 JSON（对齐工具调用结构化
风格——可测/可校验/少歧义）。`output_mode="text"` 的 Spec（压缩摘要）**不经过**
本模块——文本直接作为结果返回。

解析规则（单源——`parse_json_output`）：
1. 从模型输出中**提取 JSON 对象**（容忍 ```json 围栏 / 前后缀说明文字）；
2. 解析失败 / 非对象 / 必填键缺失 / 取值非法 → **`None`**（调用方按 Spec
   `fallback` 走保守路径——**绝不猜测**）；
3. 不做「自然语言兜底」——JSON 是 json 模式的硬契约（S0 定稿）。

各 kind 的键约束：
- `decision`：`{"decision": "allow"|"deny"|"ask", "reason": str(可选)}`
- `assistive`：按 Spec 的 `output_schema` 键（缺省：任意对象——调用方校验）
- `structured`：按 Spec 的 `output_schema` 键（缺省：任意对象）
"""

from __future__ import annotations

import json
import re
from typing import Any

from deeparche.product.orch.model_calls.spec import ModelCallSpec

# 决策值（reviewer Spec——唯一取值集）
DECISION_VALUES = ("allow", "deny", "ask")

_FENCE_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL)


def extract_json_object(text: str) -> dict | None:
    """从任意文本提取**第一个** JSON 对象（围栏优先；失败 → None）。"""
    raw = str(text or "")
    if not raw.strip():
        return None
    candidates: list[str] = []
    m = _FENCE_RE.search(raw)
    if m:
        candidates.append(m.group(1))
    # 花括号平衡扫描（容忍前后缀文字——不依赖正则贪婪）
    start = raw.find("{")
    while start >= 0:
        depth = 0
        in_str = False
        escape = False
        for i in range(start, len(raw)):
            ch = raw[i]
            if in_str:
                if escape:
                    escape = False
                elif ch == "\\":
                    escape = True
                elif ch == '"':
                    in_str = False
                continue
            if ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    candidates.append(raw[start:i + 1])
                    break
        start = raw.find("{", start + 1)
    for cand in candidates:
        try:
            data = json.loads(cand)
        except Exception:
            continue
        if isinstance(data, dict):
            return data
    return None


def parse_json_output(spec: ModelCallSpec, text: str) -> dict | None:
    """按 Spec 解析输出（JSON 硬契约；None = 失败 → 调用方走 fallback）。"""
    data = extract_json_object(text)
    if data is None:
        return None
    if spec.kind == "decision":
        decision = str(data.get("decision") or "").strip().lower()
        if decision not in DECISION_VALUES:
            return None
        reason = data.get("reason")
        return {"decision": decision,
                "reason": str(reason) if reason is not None else ""}
    # assistive / structured：按 output_schema 的键校验（缺省不额外约束）
    required = tuple((spec.output_schema or {}).get("required") or ())
    for key in required:
        if key not in data:
            return None
    return data


def fallback_value(spec: ModelCallSpec) -> Any:
    """Spec 的保守返回（decision→ask；assistive→""；structured→按 Spec）。"""
    if spec.kind == "decision":
        return {"decision": spec.fallback or "ask", "reason": "fallback"}
    if spec.kind == "structured":
        raw = (spec.fallback or "{}").strip()
        try:
            parsed = json.loads(raw)
        except Exception:
            parsed = {}
        return parsed if isinstance(parsed, (dict, list)) else {}
    return spec.fallback or ""
