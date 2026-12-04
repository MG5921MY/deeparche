"""最小 Agent 环——产品服务面（契约面：deeparche.product.api）。

用法：
    python main_agent.py "你的任务"
    （无参数 = 演示任务；密钥经 DEEPSEEK_API_KEY 或 .env 提供）

说明：只使用契约面——不需要 deeparche.toml 之外的配置；会话/命令/成本
由 ProductRuntime 一体化提供（续接、/cost 等见 docs/integration.md）。
"""

import sys
from pathlib import Path

APP = Path(__file__).resolve().parent


def _auto_approve(tool_name: str, args_display: str, risk: str,
                  reason: str, model_reason: str) -> str:
    """审批回调——**五参契约**（`deeparche/product/api/runtime.py`）。

    参数：工具名 · 参数展示串 · 风险行 · 系统判定原因 · 模型简述。
    返回：`"approve"` / `"deny"` / `"remember"`（其它值按 deny 处理）。
    本骨架演示一律放行；生产里应按 risk/reason 决策（或交给上层展示层询问用户）。
    """
    return "approve"


def main() -> int:
    task = (" ".join(sys.argv[1:]).strip()
            or "用一句话自我介绍：你是谁、这个会话能做什么？")
    try:
        from deeparche.product.api import ProductRuntime
        rt = ProductRuntime(work_dir=str(APP))  # 自动加载来源层 {APP}/.deeparche/.env
    except Exception as exc:  # noqa: BLE001 —— 首次体验：把装配错误讲清楚
        print(f"装配失败：{exc}")
        print("提示：把 .deeparche/.env.example 复制为 .deeparche/.env，"
              "填入 DEEPSEEK_API_KEY 后重试")
        return 2
    try:
        result = rt.run(task, on_confirm=_auto_approve)
        print(result.final_content or "(无正文)")
        print(f"\n[成本] {rt.cost_summary()}")
    finally:
        rt.close()  # 保存会话（.deeparche/sessions/）
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
