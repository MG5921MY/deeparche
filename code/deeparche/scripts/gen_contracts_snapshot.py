#!/usr/bin/env python3
"""公共 API 契约快照生成/校验（Phase 0 2026-10-21）。

用法：
    python scripts/gen_contracts_snapshot.py --update   # 显式更新快照
    python scripts/gen_contracts_snapshot.py            # 校验（不一致退出 1）
"""
from __future__ import annotations

import sys
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
PKG = SCRIPTS.parent
sys.path.insert(0, str(PKG.parent))

from contracts_snapshot_lib import (  # noqa: E402
    build_snapshot, dump_snapshot, snapshot_path)


def main(argv: list[str]) -> int:
    path = snapshot_path()
    current = dump_snapshot()
    if "--update" in argv:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(current, encoding="utf-8")
        print(f"✅ 已更新契约快照：{path}")
        return 0
    if not path.is_file():
        print(f"❌ 快照缺失：{path}（运行 --update 生成）")
        return 1
    saved = path.read_text(encoding="utf-8")
    if saved != current:
        print("❌ 公共 API 契约快照不一致——签名变更必须显式更新快照：")
        print("   python scripts/gen_contracts_snapshot.py --update")
        return 1
    print(f"✅ 公共 API 契约快照一致：{path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
