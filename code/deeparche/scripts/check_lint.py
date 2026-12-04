#!/usr/bin/env python3
"""语言级 lint 守卫（2026-10-11 用户裁定：**最小集纳管** ruff）。

背景：既有 11 个守卫全是**架构 / 契约 / 文档层**（依赖方向、术语、功能树、文档漂移、
发行清单、测试归属、临时目录、工作区来源…），而 `check_python_syntax.py` 只做
`compile()` + `ast.parse`——**只查语法**。语言 / 机械层（未使用导入、未定义名、重复定义）
此前**没有机械防线**：历史上靠人工跑 ruff，又因全量噪声过大（净树实测 1991 项，大半是
本项目未采纳的风格建议与"故意为之"的导入）而**事实上停用**。

最小集（`pyproject.toml [tool.ruff.lint] select`，**三类别**）：

- `F811` 重复定义——单源纪律的机械兜底（历史抓到过 `runtime.py` 并行批重复定义；
  本次又抓到 `approval_ui.py` 两处函数内 `import os` 遮蔽模块级符号）；
- `F821` 未定义名——运行时 `NameError` 的静态防线；
- `F841` 未使用变量——"算了却没用上"（漏接线 / 半成品）的线索。

工具来源（ruff 是**外部工具**，不是项目依赖）：① 环境已装 ⇒ `python -m ruff`；
② PATH 有 `uvx` ⇒ `uvx ruff`（首次自动拉取、之后走缓存）；③ 都没有 ⇒ **可见跳过**
（rc=0 + 醒目提示）——保住"干净环境也能跑完整闸门"这一性质。

运行：python scripts/check_lint.py
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

_HERE = Path(__file__).resolve()
_SRC_DIR = _HERE.parents[2]          # code/（被检查面：生产代码；排除项在 pyproject）

# 包可达（本仓脚本惯例——`import deeparche.*` 需要 <repo>/code 在 sys.path；
# 单独运行本脚本时闸门不会代设 PYTHONPATH）
if str(_HERE.parents[1]) not in sys.path:
    sys.path.insert(0, str(_HERE.parents[1]))


def _env() -> dict:
    """子进程环境：给 uv/uvx 指定**仓库内**缓存目录（本机沙箱绕行）。

    为什么：本机 `.venv` 进程可写范围≈仓库树（写 `%LOCALAPPDATA%` 被拒）⇒ `uvx`
    默认缓存 `%LOCALAPPDATA%\\uv\\cache` 初始化失败（`Failed to initialize cache`）——
    与本次会话早期 MCP/npm EPERM 的**同源**限制。指向 `.tmp` 下的缓存目录即可
    （可写 + 已 gitignore；走 `scratch_root()` 与项目"临时目录单源"一致）。
    """
    env = dict(os.environ)
    # 可选共享工具缓存（OUT-418）：public staging 是源仓库的一次性副本；
    # 若沿用 staging 内的 scratch 缓存，每个新 staging 都要重新安装 uvx 工具
    # （实测冷启动 12–22s，并与 heavy tests 争 CPU）。runner 在 staging 位于源
    # 仓库内时注入源仓库的 uv 缓存；独立 public 检出/无注入时退回 staging scratch。
    override = env.get("DACH_RUFF_CACHE_ROOT", "").strip()
    try:
        if override:
            base = Path(override)
        else:
            from deeparche.scripts.scratch import scratch_root
            base = Path(scratch_root()) / "uv"
    except Exception:                                            # noqa: BLE001
        base = Path(env.get("TEMP") or ".") / "deeparche-uv"
    try:
        # uvx 有两个写点：缓存（`%LOCALAPPDATA%\uv\cache`）与**工具目录**
        # （`%APPDATA%\uv\tools`——实测 `failed to open …\.lock: os error 5`）
        # ⇒ 两个都指向仓库内可写目录。
        for sub in ("cache", "tools", "bin"):
            (base / sub).mkdir(parents=True, exist_ok=True)
        env["UV_CACHE_DIR"] = str(base / "cache")
        env["UV_TOOL_DIR"] = str(base / "tools")
        env["UV_TOOL_BIN_DIR"] = str(base / "bin")
    except OSError:
        pass
    return env


def _ruff_cmd() -> list[str] | None:
    """定位可用的 ruff 调用方式（环境已装 > PATH 的 ruff > PATH 的 uvx）。"""
    env = _env()
    for cand in ([sys.executable, "-m", "ruff"], ["ruff"], ["uvx", "ruff"]):
        if shutil.which(cand[0]) is None and not Path(cand[0]).exists():
            continue
        try:
            from deeparche.core.environment import NO_WINDOW_FLAGS
            r = subprocess.run([*cand, "--version"], capture_output=True, text=True,
                               timeout=300, errors="replace", env=env,
                               creationflags=NO_WINDOW_FLAGS)
        except Exception:                                        # noqa: BLE001
            continue
        if r.returncode == 0:
            return cand
    return None


def main() -> int:
    cmd = _ruff_cmd()
    if cmd is None:
        print("⏭ [跳过] ruff 不可用——语言级 lint 未跑"
              "（启用：`uv sync` 装 dev 依赖，或确保 uv/uvx 在 PATH）")
        return 0
    from deeparche.core.environment import NO_WINDOW_FLAGS
    r = subprocess.run([*cmd, "check", str(_SRC_DIR), "--no-cache",
                        "--output-format", "concise"],
                       capture_output=True, text=True, encoding="utf-8",
                       errors="replace", timeout=1800, env=_env(),
                       creationflags=NO_WINDOW_FLAGS)
    out = ((r.stdout or "") + (r.stderr or "")).rstrip()
    if r.returncode == 0:
        print("✅ 语言级 lint（最小集 F811/F821/F841——生产面）零命中")
        return 0
    print("❌ 语言级 lint 未通过（最小集 F811/F821/F841——生产面）：")
    print(out)
    return 1


if __name__ == "__main__":
    sys.exit(main())
