"""
DeepArche CLI 统一入口（2026-08-16——pip 发行版落地：python -m deeparche.product.cli）。

与 `deeparche` console_scripts 命令同源（pyproject [project.scripts]——
两者都进入 deeparche.product.cli.main.main()）。开发模式
`python code/deeparche/cli/main.py` 保持不变。
"""
from __future__ import annotations

# 私有名导入仅用于异常清理（与 main.py 的 __main__ 块完全同语义——
# 子代理不空悬；同包内访问，非跨层）
from deeparche.product.cli.main import (
    _ACTIVE_SUBAGENT_MGR,
    _cleanup_subagents,
    main,
)

if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        # 生成/快照期间用户 Ctrl+C 终止（如 git 快照等待中）——优雅退出不崩溃
        _cleanup_subagents(_ACTIVE_SUBAGENT_MGR)
        print("再见")
