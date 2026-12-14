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


def _auto_approve(info) -> str:
    """审批回调——**单参 `ApprovalInfo` 契约**（DEC-000126 D2）。

    参数：`ApprovalInfo`（身份 request_id/session_id/call_id/args_hash/source +
    展示 tool_name/args_display/risk_line/model_reason/system_reason/status）。
    返回：`"approve"` / `"deny"` / `"remember"`（其它值按 deny 处理）。
    本骨架演示一律放行；生产里应按 risk/system_reason 决策（或交给上层
    展示层询问用户）。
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
        result = rt.run(task, on_approval=_auto_approve)
        print(result.final_content or "(无正文)")
        print(f"\n[成本] {rt.cost_summary()}")
    finally:
        rt.close()  # 保存会话（.deeparche/sessions/）
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
