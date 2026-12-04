"""普通权限路径回归（2026-10-30）：memory 不再有产品级特殊 deny。

旧 memory 特殊规则已删除；memory 写入完全由普通
`permissions.toml` 规则/审批模式决定。本测试锁定：

- full/off：无匹配规则 → allow；
- manual/reviewer：无匹配规则 → ask；
- 用户显式 deny → deny；
- 用户显式 allow → allow。
"""
import sys
import tempfile
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._config_fixture import write_config  # noqa: E402
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: F401,E402
from deeparche.core.permission import Resource  # noqa: E402
from deeparche.product.orch.approval import make_checker  # noqa: E402

MEM = ".deeparche/memory/notes.md"
BASE = "[approval]\nenabled = true\n"


def _work(root: Path, body: str = BASE) -> Path:
    ws = root / "ws"
    ws.mkdir()
    write_config(ws, "permissions.toml", body, encoding="utf-8")
    return ws


def _decision(ws: Path, mode: str):
    checker = make_checker(str(ws), include_user=False, effective_mode=mode)
    return checker("file_write", [
        Resource("tool", "file_write"),
        Resource("fs", MEM),
    ])


def test_memory_uses_ordinary_permission_path():
    with tempfile.TemporaryDirectory() as t:
        root = Path(t)
        ws = _work(root)

        # full/off：没有匹配规则 → allow（不再有 memory 特殊 deny）
        decision, reason = _decision(ws, "full")
        assert decision == "allow", (decision, reason)

        # manual：没有匹配规则 → ask
        decision, reason = _decision(ws, "manual")
        assert decision == "ask", (decision, reason)

        # reviewer：没有 reviewer 配置 → ask（不静默放行）
        decision, reason = _decision(ws, "reviewer")
        assert decision == "ask", (decision, reason)

        # 用户显式 deny → deny
        write_config(ws, "permissions.toml", BASE + f"""
[permissions]
rules = [
  {{ action = "file_write", resource = "fs:{ws.as_posix()}/.deeparche/memory/*", effect = "deny" }},
]
""", encoding="utf-8")
        decision, reason = _decision(ws, "manual")
        assert decision == "deny", (decision, reason)

        # 用户显式 allow → allow（manual 模式也不弹）
        write_config(ws, "permissions.toml", BASE + f"""
[permissions]
rules = [
  {{ action = "file_write", resource = "fs:{ws.as_posix()}/.deeparche/memory/*", effect = "allow" }},
]
""", encoding="utf-8")
        decision, reason = _decision(ws, "manual")
        assert decision == "allow", (decision, reason)

    print("✅ memory 回归普通权限路径（full/off allow；manual/reviewer ask；deny/allow 生效）")


if __name__ == "__main__":
    test_memory_uses_ordinary_permission_path()
    print("权限普通路径回归通过 ✅")
