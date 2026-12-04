"""会话租约测试夹具：封装 CLI 启动预检私有入口（tests/support 允许）。"""

from __future__ import annotations


def startup_preflight(work_dir, session_id: str):
    """调用 `--session` 的只读启动预检，返回 (rc, view, parent)。"""
    from deeparche.product.cli.main import _preflight_startup_session
    return _preflight_startup_session(str(work_dir), str(session_id))
