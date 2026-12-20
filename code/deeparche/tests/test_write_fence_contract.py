#!/usr/bin/env python3
"""会话写栅栏与后台操作 token 契约冻结（PLAN-000455 T0 / OUT-000744）。

T0 只锁定契约与接线点，不改行为：
- CONTRACT.md 追加章节覆盖 generation/fence/token/错误/legacy/0 兼容；
- D1：SessionBranchService 的 fork/revert/undo 共用 fence；revert plan
  持有 reservation 到 commit/abort；
- D2：title 被 fence 后 best-effort 丢弃，不重试，保留 title_attempted=true；
- D3：set_name 前校验 token；stale 不 set_name；
- 事件标记 background_sidecall/background_owner 只做归属/诊断，不作为
  单独放宽 stale 的依据；
- 接线锚点（auto_title/model_calls/session_branch/runtime）仍存在，
  供 T1/T2/T3 执行时定位；本测试不触发任何行为线程。

运行：python tests/test_write_fence_contract.py
"""

from __future__ import annotations

import sys
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402,F401

_DOCS = code_dir / "deeparche"
_CONTRACT = _DOCS / "CONTRACT.md"
_AUTO_TITLE = _DOCS / "product" / "orch" / "auto_title.py"
_MODEL_CALLS = _DOCS / "product" / "orch" / "model_calls" / "service.py"
_SESSION_BRANCH = _DOCS / "product" / "orch" / "session_branch.py"
_RUNTIME = _DOCS / "product" / "api" / "runtime.py"
_SECTION = (
    "## 会话写栅栏与后台操作 token 契约（追加：PLAN-000455 T0 / "
    "OUT-000744——2026-12-17）"
)
_PRIOR_SECTION = (
    "## 计时与内部操作通知契约（追加：PLAN-000454 T0 / "
    "OUT-000736——2026-12-16）"
)


def _read(path: Path) -> str:
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def _contract_section() -> str:
    doc = _read(_CONTRACT)
    idx = doc.find(_SECTION)
    assert idx >= 0, "CONTRACT.md 缺少 PLAN-000455 T0 追加章节"
    return doc[idx:]


def test_contract_section_is_appended_after_prior_t0():
    """T0 契约只追加：PLAN-000454 T0 章节必须仍在且位于新章节之前。"""
    doc = _read(_CONTRACT)
    prior = doc.find(_PRIOR_SECTION)
    current = doc.find(_SECTION)
    assert prior >= 0, "CONTRACT.md 缺少既有 PLAN-000454 T0 章节（被改写？）"
    assert current > prior, "PLAN-000455 T0 必须是追加章节，不得覆盖旧正文"
    print("✅ CONTRACT：新章节为追加，旧 T0 章节保留")


def test_contract_section_covers_generation_fence_and_token():
    """generation/fence/token 的字段、生命周期与序列化域必须冻结。"""
    seg = _contract_section()
    required = {
        "session generation": "ContextManager.session_generation",
        "generation monotonic": "单调递增",
        "fence begin": "begin_session_mutation",
        "fence type": "SessionWriteFence",
        "fence id": "fence_id",
        "fence release": "release()",
        "no aba": "防 ABA",
        "token type": "BackgroundOperationToken",
        "token acquire": "acquire_background_token",
        "token operation id": "operation_id",
        "token owner": "owner",
        "token context": "context_id",
        "token generation": "generation",
        "token validate": "validate_background_token",
        "fence invalidates token": "所有已取得 token 立即且永久失效",
        "timeline lock": "TimelineWriter",
        "runtime only": "不持久化",
        "context replacement": "from_branch",
        "fork child reset": "generation 从 0 开始",
    }
    missing = [f"{name}（{needle!r}）"
               for name, needle in required.items() if needle not in seg]
    assert not missing, f"CONTRACT T0 章节缺 generation/fence/token 契约: {missing}"
    print(f"✅ 契约章节覆盖 generation/fence/token（{len(required)} 项）")


def test_contract_section_covers_errors_and_markers():
    """过期写入错误、丢弃语义与 background 标记必须冻结。"""
    seg = _contract_section()
    required = {
        "error base": "SessionMutationError",
        "busy error": "SessionMutationBusy",
        "fenced error": "SessionWriteFenced",
        "no silent drop": "core 不静默丢弃",
        "lease separate": "SessionLeaseLost",
        "request append": "append_request_intent",
        "result append": "append_model_result",
        "control append": "append_control",
        "token keyword": "background_token",
        "marker switch": "background_sidecall",
        "marker owner": "background_owner",
        "marker not sole authority": "不作为 stale 放宽的唯一依据",
        "marker literal true": "仅字面 true",
        "no model bytes": "模型消息字节",
    }
    missing = [f"{name}（{needle!r}）"
               for name, needle in required.items() if needle not in seg]
    assert not missing, f"CONTRACT T0 章节缺错误/标记契约: {missing}"
    print(f"✅ 契约章节覆盖错误/标记（{len(required)} 项）")


def test_contract_section_freezes_d1_d2_d3():
    """D1 fenced 覆盖、D2 title 丢弃、D3 set_name 前校验必须明确。"""
    seg = _contract_section()
    required = {
        "fork": "plan_fork",
        "commit fork": "commit_fork",
        "revert": "plan_revert",
        "commit revert": "commit_revert",
        "undo": "undo_revert",
        "abort": "abort_branch_plan",
        "fence lost": "BranchPlanFenceLost",
        "plan boundary": "through_seq=expected_max_seq",
        "revert reservation": "reservation 从 plan 持有到 commit 或 abort",
        "content stale": "BranchPlanStale",
        "title attempted": "title_attempted",
        "no retry": "不自动重试",
        "manual name": "/name",
        "set_name": "set_name",
        "pre-check": "validate_background_token(token)",
        "drop on fence": "丢弃 title",
        "no second queue": "第二 title 队列",
    }
    missing = [f"{name}（{needle!r}）"
               for name, needle in required.items() if needle not in seg]
    assert not missing, f"CONTRACT T0 章节缺 D1/D2/D3 语义: {missing}"
    print(f"✅ 契约章节覆盖 D1/D2/D3（{len(required)} 项）")


def test_contract_section_freezes_zero_compat_and_non_goals():
    """0 兼容/legacy unknown 与禁止项必须写死。"""
    seg = _contract_section()
    required = {
        "zero compat": "0 兼容",
        "legacy unknown": "legacy unknown",
        "no alias": "无 alias",
        "no migration": "无迁移器",
        "old branch plan invalid": "缺 fence_id/expected_generation",
        "no fourth primitive": "第四原语",
        "no second event source": "第二事件源",
        "no global serialization": "所有后台任务串行化",
        "no sleep/join": "sleep/join",
        "no real 96e": "真实 96e",
        "no push": "push",
    }
    missing = [f"{name}（{needle!r}）"
               for name, needle in required.items() if needle not in seg]
    assert not missing, f"CONTRACT T0 章节缺 0 兼容/禁止项: {missing}"
    print(f"✅ 契约章节覆盖 0 兼容/禁止项（{len(required)} 项）")


def test_wiring_anchors_present():
    """T1/T2/T3 接线锚点仍在（存在性检查，不触发行为）。"""
    checks = {
        "auto_title.maybe_schedule_title": (
            _AUTO_TITLE, "def maybe_schedule_title"),
        "auto_title.title_attempted": (
            _AUTO_TITLE, "title_attempted"),
        "auto_title._generate_title_bg": (
            _AUTO_TITLE, "def _generate_title_bg"),
        "auto_title.set_name": (_AUTO_TITLE, "set_name("),
        "model_calls.sys_request": (
            _MODEL_CALLS, "append_request_intent"),
        "model_calls.sys_model_result": (
            _MODEL_CALLS, "append_model_result"),
        "branch.plan_fork": (_SESSION_BRANCH, "def plan_fork"),
        "branch.commit_fork": (_SESSION_BRANCH, "def commit_fork"),
        "branch.plan_revert": (_SESSION_BRANCH, "def plan_revert"),
        "branch.commit_revert": (_SESSION_BRANCH, "def commit_revert"),
        "branch.undo_revert": (_SESSION_BRANCH, "def undo_revert"),
        "branch.fresh": (_SESSION_BRANCH, "def _check_plan_fresh"),
        "runtime.branch_plans": (_RUNTIME, "_branch_plans"),
        "runtime.revert_plan": (_RUNTIME, "def revert_plan"),
        "runtime.revert_commit": (_RUNTIME, "def revert_commit"),
        "runtime.revert_undo": (_RUNTIME, "def revert_undo"),
    }
    missing = []
    for name, (path, needle) in checks.items():
        if needle not in _read(path):
            missing.append(f"{name}（{path.name}: {needle!r}）")
    assert not missing, f"接线锚点缺失（T1/T2/T3 将无法按契约定位）: {missing}"
    print(f"✅ T1/T2/T3 接线锚点存在（{len(checks)} 项）")


if __name__ == "__main__":
    setup_stdout()
    tests = [
        test_contract_section_is_appended_after_prior_t0,
        test_contract_section_covers_generation_fence_and_token,
        test_contract_section_covers_errors_and_markers,
        test_contract_section_freezes_d1_d2_d3,
        test_contract_section_freezes_zero_compat_and_non_goals,
        test_wiring_anchors_present,
    ]
    failed = 0
    for fn in tests:
        try:
            fn()
        except Exception as exc:  # noqa: BLE001
            failed += 1
            import traceback
            print(f"❌ {fn.__name__} 失败: {exc}")
            traceback.print_exc()
    print()
    if failed:
        print(f"会话写栅栏契约测试: {len(tests) - failed}/{len(tests)} 通过，"
              f"{failed} 失败 ❌")
        sys.exit(1)
    print(f"会话写栅栏契约测试全部通过 ✅（{len(tests)} 项）")
