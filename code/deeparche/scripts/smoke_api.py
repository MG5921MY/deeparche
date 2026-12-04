#!/usr/bin/env python3
"""
真实 API 冒烟脚本（2026-08-14 生产就绪）——三协议 × 真实供应商。

设计：
- **有 key 才跑真实**（key 由 toml `[providers.<id>].api_key = "${VAR}"` 从环境
  变量提供）——无 key 自动跳过并说明（教学环境友好；跳过不影响退出码）
- 每协议输出一行：调用成功/失败 + 耗时 + usage（输入/输出/缓存读）
- 退出码：0 = 全部成功或全部跳过；1 = 任一**尝试过**的协议失败
- 协议 → 供应商映射（尽力选可用者；--provider 可覆盖）：
  compatible → 第一个有 key 的供应商（deepseek 优先）
  responses  → mimo（实测支持 responses 流式）
  claude     → mimo（实测支持 claude 兼容端点）

用法：
  python scripts/smoke_api.py                     # 全部 3 协议
  python scripts/smoke_api.py --protocol compatible
  python scripts/smoke_api.py --protocol responses --provider mimo
  pwsh scripts/smoke_api.ps1                      # 等价（设置 UTF-8 后转发）

依赖：运行目录或上级存在 deeparche.toml（含 [providers] 节）——
无 toml 时按内置默认端点 + 环境变量兜底（DEEPSEEK_API_KEY/MIMO_API_KEY）。
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path

# 项目根导入路径（scripts/ 上三级为 code/——deeparche 包挂 code/ 下）
code_dir = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(code_dir))

# 无 toml 时的内置兜底（端点与模型——对齐 providers 文档约定）
_BUILTIN_PROVIDERS = {
    "deepseek": {
        "base_url": "https://api.deepseek.com",
        "api_key": "${DEEPSEEK_API_KEY}",
        "default_model": "deepseek-flash",
    },
    "mimo": {
        "base_url": "https://api.xiaomimimo.com",
        "api_key": "${MIMO_API_KEY}",
        "default_model": "mimo-v2.5-pro",
    },
}
# 协议 → 首选供应商顺序（首个有 key 者）
_PROTOCOL_PREFERRED = {
    "compatible": ["deepseek", "mimo"],
    "responses": ["mimo", "deepseek"],
    "claude": ["mimo", "deepseek"],
}
PROTOCOLS = ("compatible", "responses", "claude")


def _load_dotenv() -> None:
    """加载**仓库根** `.env`（本脚本专用：显式向上取仓库根，非来源层）。

    ⚠ 与产品 `product/orch/env.py::load_env` **语义不同**（2026-10-16 澄清——
    此处原文自称"对齐 load_env 语义"是错的）：产品规则是"**精确 > 模糊**"
    （`.env` 覆盖系统环境），本处是 `setdefault`（**不覆盖**已导出的变量）。
    本脚本是**开发期冒烟**（非产品路径、不进发行面），保留其"不覆盖显式导出"
    的意图；若将来要统一，应改为调用 `load_env` 并复核冒烟行为。
    """
    for candidate in (".env", Path(__file__).resolve().parent.parent.parent.parent / ".env"):
        path = Path(candidate)
        if not path.exists():
            continue
        try:
            for line in path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    os.environ.setdefault(k.strip(), v.strip())
        except OSError:
            continue


def _load_providers() -> dict[str, dict]:
    """加载供应商配置（toml 优先；无 toml 用内置兜底）。"""
    providers: dict[str, dict] = {}
    try:
        from deeparche.product.orch.config import load_config
        toml_cfg = load_config() or {}
        raw = toml_cfg.get("providers", {}) or {}
        for pid, cfg in raw.items():
            if isinstance(cfg, dict) and cfg.get("base_url"):
                providers[pid] = {
                    "base_url": cfg["base_url"].rstrip("/"),
                    "api_key": cfg.get("api_key", ""),
                    "default_model": cfg.get("default_model") or
                        (cfg.get("models") or [""])[0],
                }
    except Exception:
        pass
    # 兜底合并（toml 缺项时）
    for pid, builtin in _BUILTIN_PROVIDERS.items():
        if pid not in providers:
            providers[pid] = dict(builtin)
    return providers


def _smoke_protocol(protocol: str, spec: dict, timeout: int) -> tuple[bool, str]:
    """单协议冒烟：发送固定消息 → 流式消费 → 统计 usage。

    Returns:
        (成功?, 描述行)
    """
    from deeparche.llm.adapter import ProtocolAdapter
    from deeparche.llm.client import LLMClient

    model = spec.get("default_model") or _BUILTIN_PROVIDERS.get(
        "mimo", {}).get("default_model", "")
    adapter = ProtocolAdapter(
        protocol=protocol,
        base_url=spec["base_url"],
        api_key=os.environ.get(spec["api_key"], ""),
        model=model,
    )
    client = LLMClient(adapter)
    messages = [{"role": "user", "content": "请只回复两个字：正常"}]

    t0 = time.time()
    text_parts: list[str] = []
    usage = None
    error = None
    for ev in client.stream(messages):
        etype = getattr(ev, "type", "")
        if etype == "text":
            text_parts.append(getattr(ev, "delta", "") or "")
        elif etype == "error":
            error = getattr(ev, "delta", "") or "error"
        elif etype == "done":
            usage = getattr(ev, "usage", None)
    elapsed = time.time() - t0

    if error:
        return False, f"[失败] {elapsed:.1f}s — {error[:200]}"
    text = "".join(text_parts).strip()
    if not text:
        return False, f"[失败] {elapsed:.1f}s — 空回复（静默断流/协议不兼容？）"
    u = usage
    usage_desc = ""
    if u is not None:
        usage_desc = (f"usage: in={u.input_tokens} out={u.output_tokens} "
                      f"cache_read={u.cache_read_tokens}")
    return True, f"[成功] {elapsed:.1f}s — 回复: {text[:40]!r} {usage_desc}"


def main() -> int:
    parser = argparse.ArgumentParser(
        description="DeepArche 真实 API 冒烟（三协议；无 key 自动跳过）")
    parser.add_argument("--protocol", choices=PROTOCOLS, default=None,
                        help="仅测指定协议（默认全部）")
    parser.add_argument("--provider", default=None,
                        help="覆盖供应商（如 mimo / deepseek）")
    parser.add_argument("--timeout", type=int, default=60,
                        help="流式超时（秒，默认 60）")
    args = parser.parse_args()

    _load_dotenv()  # 项目 .env 的 key（对齐 CLI 启动语义）
    providers = _load_providers()
    attempted = 0
    failed = 0

    protocols = [args.protocol] if args.protocol else list(PROTOCOLS)
    for protocol in protocols:
        preferred = ([args.provider] if args.provider
                     else _PROTOCOL_PREFERRED[protocol])
        spec = None
        pid = None
        for cand in preferred:
            p = providers.get(cand)
            if p and os.environ.get(p["api_key"]):
                spec, pid = p, cand
                break
        if spec is None:
            need = " 或 ".join(
                f"{providers[c]['api_key']}" for c in preferred
                if c in providers)
            print(f"[跳过] {protocol}: 未找到可用 key"
                  f"（需要 {need}）——教学环境可跳过")
            continue
        attempted += 1
        ok, desc = _smoke_protocol(protocol, spec, args.timeout)
        if not ok:
            failed += 1
        print(f"[{protocol}] via {pid} ({spec['base_url']}) {desc}")

    print()
    if attempted == 0:
        print("全部协议跳过（无 key）——退出码 0（跳过不计失败）")
        return 0
    if failed:
        print(f"冒烟失败：{failed}/{attempted} 个协议失败")
        return 1
    print(f"冒烟通过：{attempted}/{attempted} 个协议成功")
    return 0


if __name__ == "__main__":
    sys.exit(main())
