#!/usr/bin/env python3
"""scratch_run —— 用**统一落盘管理器**跑任意脚本（先钉扎、再执行）。

为什么需要它（2026-10-13——真实事故）
------------------------------------
`run_all_tests.py` 只保护**测试套件与检查脚本**；开发期的临时探针/调试脚本
（如 `.tmp/scratch/probe_*.py`）不在其列——它们里的裸 `tempfile.mkdtemp()` 落点由
`tempfile.gettempdir()` 决定，而 CPython 在 Windows 上的候选链**末端是 `os.getcwd()`**
（本机实测 `c:\\temp`/`c:\\tmp`/`%SYSTEMROOT%\\Temp` 三者目录**存在但不可写**
⇒ 回退**必然**命中 cwd）⇒ 目录被写进**仓库根**。后果不只是脏：全量闸门带"污染守卫"
（逐套件前后快照）⇒ **一次探针污染会让当时并发的多个套件被一起判红**
（2026-10-13 实测：一次假失败）。

用法
----
    python code/deeparche/scripts/scratch_run.py <script.py> [args...]

语义
----
- **同进程**执行（`runpy.run_path`，`run_name="__main__"`）⇒ `sys.argv` / `__name__`
  与直接运行一致；退出码 = 脚本的退出码（`SystemExit` 透传）；
- 临时根 = 管理器给的**本进程钉扎根**（`<room>/script_XXXXXX/`，与测试同一条链）；
- 已处 runner 环境（`DACH_TEST_TMP` 注入）⇒ 复用其共享根，不自建；
- 退出即回收（只删本进程自建）。
"""

from __future__ import annotations

import runpy
import sys
from pathlib import Path


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] in ("-h", "--help"):
        print(__doc__)
        return 0 if args else 2
    target = Path(args[0])
    if not target.is_file():
        print(f"❌ 找不到脚本: {target}")
        return 2
    # 让 `deeparche` 可达（scripts/ 的祖父 = code/）
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))
    from deeparche.scripts import scratch as scratch_mod

    root = scratch_mod.ensure_root("script_")
    print(f"[scratch_run] 临时根已钉扎: {root}")
    sys.argv = [str(target), *args[1:]]
    try:
        runpy.run_path(str(target), run_name="__main__")
    except SystemExit as exc:                                    # 脚本自己的退出码
        code = exc.code
        return int(code) if isinstance(code, int) else (0 if code is None else 1)
    finally:
        scratch_mod.cleanup_owned()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
