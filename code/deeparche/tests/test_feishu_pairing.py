#!/usr/bin/env python3
"""飞书通知 Task 3 配对（工具自持）——不写 InputQueue/会话/渠道。"""

import json
import os
import stat
import sys
import tempfile
import time
import tomllib
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
_pack_dir = code_dir / "deeparche" / "product" / "tools" / "packs" / "feishu_notify"
sys.path.insert(0, str(_pack_dir))

from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402,F401
from feishu_config import load_pack_config  # noqa: E402
from feishu_pairing import (  # noqa: E402
    PAIR_TTL_S,
    FeishuPairingManager,
    PairingError,
    PairingEvent,
    PairingNeedsConfirm,
    env_key,
    parse_pairing_payload,
    validate_name,
)


def _work() -> Path:
    d = Path(tempfile.mkdtemp(prefix="fs_pair_"))
    (d / ".deeparche").mkdir()
    (d / ".deeparche" / "deeparche.toml").write_text(
        "# existing config\n", encoding="utf-8")
    return d


def _cfg(base: str = "http://127.0.0.1:1") -> dict:
    return load_pack_config({"feishu_notify": {
        "mode": "app", "app_id": "cli_x", "app_secret": "secret",
        "base_url": base, "timeout_s": 0.2,
        "targets": {},
    }}, _pack_dir)


def _manager(work: Path, cfg: dict, **kw) -> FeishuPairingManager:
    def refresh(name, kind, key, label, _tid, _env, _toml):
        targets = cfg.setdefault("targets", {})
        item = dict(targets.get(name) or {})
        item.update({"kind": kind, "id": "${" + key + "}",
                     "label": label, "enabled": True})
        targets[name] = item
    return FeishuPairingManager(cfg, work, on_written=refresh,
                                start_ws=False, **kw)


def _pair(manager, name, kind, *, chat="", user="", label="",
          auto_default=True):
    state = manager.start(
        name, kind, label,
        replace=manager.existing_target(name) is not None,
        auto_default=auto_default)
    event = PairingEvent(
        event_type="im.message.receive_v1", open_id=user, chat_id=chat,
        text=f"pair {state['code']}", sender_type="user")
    manager.handle_event(event)
    return manager.status()


def test_pending_success_chat_and_user():
    work = _work()
    cfg = _cfg()
    manager = _manager(work, cfg)
    state = manager.start("team", "chat", "研发群")
    assert state["status"] == "pending" and len(state["code"]) == 6
    assert "code" not in manager.status(), "status 不应显示配对码"
    manager.handle_event(PairingEvent(
        "im.message.receive_v1", "", "oc_team",
        f"pair {state['code']}", "user"))
    status = manager.status()
    assert status["status"] == "success", status
    env = (work / ".deeparche" / ".env").read_text(encoding="utf-8")
    assert "FEISHU_TEAM_CHAT_ID=oc_team" in env, env
    toml = tomllib.loads((work / ".deeparche" / "deeparche.toml").read_text(
        encoding="utf-8"))
    target = toml["tools"]["feishu_notify"]["targets"]["team"]
    assert target == {"kind": "chat", "id": "${FEISHU_TEAM_CHAT_ID}",
                      "label": "研发群", "enabled": True}, target
    # user 配对（新 manager / 新 work 避免 pending）
    work2 = _work()
    cfg2 = _cfg()
    manager2 = _manager(work2, cfg2)
    status = _pair(manager2, "me", "user", user="ou_me", label="我")
    assert status["status"] == "success", status
    env2 = (work2 / ".deeparche" / ".env").read_text(encoding="utf-8")
    assert "FEISHU_ME_USER_ID=ou_me" in env2, env2
    print("✅ pending→success（chat/user）+ env/TOML 同层写入")


def test_existing_edit_preserves_label_and_cleans_old_env():
    work = _work()
    cfg = _cfg()
    manager = _manager(work, cfg)
    _pair(manager, "team", "chat", chat="oc_team", label="研发群")
    assert manager.existing_target("team") is not None
    try:
        manager.start("team", "user")
    except PairingNeedsConfirm as exc:
        assert exc.target.kind == "chat"
    else:
        raise AssertionError("已存在 target 未确认应拒绝")
    status = _pair(manager, "team", "user", user="ou_team")
    assert status["status"] == "success", status
    env = (work / ".deeparche" / ".env").read_text(encoding="utf-8")
    assert "FEISHU_TEAM_CHAT_ID" not in env, env
    assert "FEISHU_TEAM_USER_ID=ou_team" in env, env
    toml = tomllib.loads((work / ".deeparche" / "deeparche.toml").read_text(
        encoding="utf-8"))
    target = toml["tools"]["feishu_notify"]["targets"]["team"]
    assert target["kind"] == "user" and target["label"] == "研发群", target
    assert target["id"] == "${FEISHU_TEAM_USER_ID}", target
    print("✅ 已存在 target 确认后编辑 + label 保留 + kind 改变清理旧 env")


def test_code_mismatch_attempts_and_ttl():
    work = _work()
    manager = _manager(work, _cfg())
    state = manager.start("team", "chat")
    wrong = "999999" if state["code"] != "999999" else "888888"
    for _ in range(5):
        manager.handle_event(PairingEvent(
            "im.message.receive_v1", "", "oc", f"pair {wrong}", "user"))
    assert manager.status()["status"] == "timeout", manager.status()
    # TTL
    work2 = _work()
    manager2 = _manager(work2, _cfg(), ttl_s=1.0)
    manager2.start("team", "chat")
    time.sleep(1.05)
    assert manager2.status()["status"] == "timeout", manager2.status()
    print("✅ code mismatch attempts=5 → timeout；TTL 超时")


def test_cancel_and_lock():
    work = _work()
    manager = _manager(work, _cfg())
    manager.start("team", "chat")
    assert manager.cancel()["status"] == "cancelled"
    assert not (work / ".deeparche" / ".feishu_pairing.lock").exists()
    manager.start("team", "chat")
    other = _manager(work, _cfg())
    try:
        other.start("me", "user")
    except PairingError as exc:
        assert "单实例锁" in str(exc), exc
    else:
        raise AssertionError("第二个 pending 必须被锁拒绝")
    manager.cancel()
    other.start("me", "user")
    other.cancel()
    print("✅ cancel 释放锁；pending 单实例锁互斥")


def test_parse_filter_and_env_key():
    assert env_key("team-dev", "chat") == "FEISHU_TEAM_DEV_CHAT_ID"
    assert env_key("me", "user") == "FEISHU_ME_USER_ID"
    assert validate_name("team-dev") == "team-dev"
    for bad in ("status", "Team", "-a", "a-", "a" * 33, "a b"):
        try:
            validate_name(bad)
        except PairingError:
            pass
        else:
            raise AssertionError(f"非法名应拒绝: {bad}")
    payload = {
        "header": {"event_type": "im.message.receive_v1"},
        "event": {
            "sender": {"sender_type": "app", "sender_id": {"open_id": "ou"}},
            "message": {"message_type": "text", "chat_id": "oc",
                        "content": json.dumps({"text": "pair 123456"})},
        },
    }
    assert parse_pairing_payload(payload) is None, "机器人消息必须过滤"
    payload["event"]["sender"]["sender_type"] = "user"
    ev = parse_pairing_payload(payload)
    assert ev is not None and ev.text == "pair 123456"
    assert ev.open_id == "ou" and ev.chat_id == "oc"
    print("✅ 机器人过滤 + 事件解析 + name/env key 规则")


def test_toml_idempotent_and_half_write_rollback():
    work = _work()
    cfg = _cfg()
    manager = _manager(work, cfg)
    _pair(manager, "team", "chat", chat="oc_1", label="研发群")
    _pair(manager, "team", "chat", chat="oc_2", label="研发群")
    text = (work / ".deeparche" / "deeparche.toml").read_text(encoding="utf-8")
    assert text.count("[tools.feishu_notify.targets.team]") == 1, text
    assert "FEISHU_TEAM_CHAT_ID=oc_2" in (
        work / ".deeparche" / ".env").read_text(encoding="utf-8")

    import deeparche.product.orch.config_manager as cm
    work2 = _work()
    cfg2 = _cfg()
    manager2 = _manager(work2, cfg2)
    old = cm.upsert_toml_keys

    def _boom(*_a, **_k):
        raise RuntimeError("toml write failed")

    cm.upsert_toml_keys = _boom
    try:
        state = manager2.start("broken", "chat")
        manager2.handle_event(PairingEvent(
            "im.message.receive_v1", "", "oc_b",
            f"pair {state['code']}", "user"))
    finally:
        cm.upsert_toml_keys = old
    status = manager2.status()
    assert status["status"] == "cancelled", status
    env_path = work2 / ".deeparche" / ".env"
    assert "FEISHU_BROKEN_CHAT_ID" not in (
        env_path.read_text(encoding="utf-8") if env_path.exists() else "")
    toml_text = (work2 / ".deeparche" / "deeparche.toml").read_text(
        encoding="utf-8")
    assert "broken" not in toml_text and "default_target" not in toml_text, \
        "写入失败不得留下 target/default 半成品"
    assert not (work2 / ".deeparche" / ".feishu_pairing.lock").exists()
    print("✅ TOML 幂等 + 半写回滚（env 清理 / target/default 无半成品 / 锁释放）")


def test_phase2_env_toml_modes_and_backup():
    """Phase 2：新建 .env 0600 / 新 toml 0600；已有 preserve；TOML 改前备份。"""
    # A：已有 .env（0640）+ 无 toml → env preserve；toml 新建 0600
    work_a = Path(tempfile.mkdtemp(prefix="fs_mode_a_"))
    (work_a / ".deeparche").mkdir()
    env_a = work_a / ".deeparche" / ".env"
    env_a.write_text("OLD=1\n", encoding="utf-8")
    if os.name == "posix":
        os.chmod(env_a, 0o640)
    _pair(_manager(work_a, _cfg()), "team", "chat", chat="oc_team")
    toml_a = work_a / ".deeparche" / "deeparche.toml"
    assert toml_a.is_file()
    if os.name == "posix":
        assert stat.S_IMODE(env_a.stat().st_mode) == 0o640, "已有 .env 被降级"
        assert stat.S_IMODE(toml_a.stat().st_mode) == 0o600, "新 toml 应 0600"

    # B：已有 toml（0640）+ 无 env → env 新建 0600；toml preserve + backup
    work_b = Path(tempfile.mkdtemp(prefix="fs_mode_b_"))
    (work_b / ".deeparche").mkdir()
    toml_b = work_b / ".deeparche" / "deeparche.toml"
    toml_b.write_text("# old\n[tools.feishu_notify]\n", encoding="utf-8")
    if os.name == "posix":
        os.chmod(toml_b, 0o640)
    env_b = work_b / ".deeparche" / ".env"
    _pair(_manager(work_b, _cfg()), "team", "chat", chat="oc_team")
    assert env_b.is_file()
    if os.name == "posix":
        assert stat.S_IMODE(env_b.stat().st_mode) == 0o600, "新 .env 应 0600"
        assert stat.S_IMODE(toml_b.stat().st_mode) == 0o640, "已有 toml 被降级"
    backups = list((work_b / ".deeparche" / "config_backup").rglob("*.bak.*"))
    assert backups, "已有 TOML 改前应备份"
    print("✅ Phase 2 pairing mode（env/toml 新建/保留）+ TOML backup")


def test_phase2_readback_failure_rolls_back_env():
    """TOML readback.verified=False → 配对失败并回滚 env。"""
    from unittest import mock

    work = _work()
    manager = _manager(work, _cfg())
    with mock.patch(
            "deeparche.product.orch.config_manager.ConfigManager.write_sections",
            return_value={"verified": False}):
        status = _pair(manager, "team", "chat", chat="oc_team")
    assert status["status"] == "cancelled", status
    env_path = work / ".deeparche" / ".env"
    assert "FEISHU_TEAM_CHAT_ID" not in (
        env_path.read_text(encoding="utf-8") if env_path.exists() else "")
    print("✅ TOML 回读失败 → cancelled + env 回滚")


def test_first_target_auto_default_and_opt_out():
    """#8：首个 target 同事务默认；--no-default/第二个不触发。"""
    from entry import _format_pair_status

    work = _work()
    cfg = _cfg()
    manager = _manager(work, cfg)
    status = _pair(manager, "team", "chat", chat="oc_team", label="团队")
    assert status["status"] == "success", status
    assert cfg.get("default_target") == "team", cfg
    toml = tomllib.loads((work / ".deeparche" / "deeparche.toml").read_text(
        encoding="utf-8"))
    assert toml["tools"]["feishu_notify"]["default_target"] == "team", toml
    assert status["written"]["default_target"] == "team", status
    text = _format_pair_status(status)
    assert '已将首个 target "team" 自动设为默认 target' in text, text
    assert "oc_team" not in text, "success 不得回显 raw ID"
    from deeparche.product.cli.repl import feishu_target_name_projection
    assert "team" in feishu_target_name_projection(work, lambda: [])()

    # --no-default：首个 target 不写 default / 不显示提示
    work2 = _work()
    cfg2 = _cfg()
    manager2 = _manager(work2, cfg2)
    status2 = _pair(manager2, "team", "chat", chat="oc_team",
                    label="团队", auto_default=False)
    assert status2["status"] == "success", status2
    assert not str(cfg2.get("default_target") or "").strip(), cfg2
    toml2 = tomllib.loads((work2 / ".deeparche" / "deeparche.toml").read_text(
        encoding="utf-8"))
    assert "default_target" not in toml2.get("tools", {}).get(
        "feishu_notify", {}), toml2
    assert "自动设为默认" not in _format_pair_status(status2)

    # 第二个 target：default 已存在（或 default 为空也不触发）不覆盖
    _pair(manager, "second", "chat", chat="oc_second")
    assert cfg.get("default_target") == "team", cfg

    # disabled target 也计入"已有条目"：0→1 不成立，不自动默认
    work4 = _work()
    cfg4 = _cfg()
    cfg4["targets"]["off"] = {
        "kind": "chat", "id": "${FEISHU_OFF_CHAT_ID}",
        "label": "禁用", "enabled": False}
    manager4 = _manager(work4, cfg4)
    _pair(manager4, "first", "chat", chat="oc_first")
    assert not str(cfg4.get("default_target") or "").strip(), cfg4

    # 同一次 upsert：target 与 default_target 在同一 sections 调用
    work3 = _work()
    cfg3 = _cfg()
    manager3 = _manager(work3, cfg3)
    import deeparche.product.orch.config_manager as cm
    real = cm.upsert_toml_keys
    calls: list[dict] = []

    def spy(path, sections, **kw):
        calls.append(dict(sections))
        return real(path, sections, **kw)

    cm.upsert_toml_keys = spy
    try:
        status3 = _pair(manager3, "first", "chat", chat="oc_first")
    finally:
        cm.upsert_toml_keys = real
    assert status3["status"] == "success", status3
    assert len(calls) == 1, calls
    assert "tools.feishu_notify" in calls[0], calls
    assert "tools.feishu_notify.targets.first" in calls[0], calls
    print("✅ 首个 target 自动默认 / --no-default / 第二个不覆盖 / 单次 upsert")


def _lock_path(work: Path) -> Path:
    return work / ".deeparche" / ".feishu_pairing.lock"


def test_stale_lock_recovery():
    # 死 pid → stale，自动清理并成功
    work = _work()
    _lock_path(work).write_text(json.dumps({
        "app_id": "cli_x", "pid": 99999999, "started": time.time()}),
        encoding="utf-8")
    manager = _manager(work, _cfg())
    assert manager.start("team", "chat")["status"] == "pending"
    manager.cancel()
    # 超过 PAIR_TTL_S+60 → stale（即使 pid 存活）
    work2 = _work()
    _lock_path(work2).write_text(json.dumps({
        "app_id": "cli_x", "pid": os.getpid(),
        "started": time.time() - (PAIR_TTL_S + 61)}), encoding="utf-8")
    manager2 = _manager(work2, _cfg())
    assert manager2.start("team", "chat")["status"] == "pending"
    manager2.cancel()
    # 活跃 pid + 未过期 → 拒绝
    work3 = _work()
    _lock_path(work3).write_text(json.dumps({
        "app_id": "cli_x", "pid": os.getpid(), "started": time.time()}),
        encoding="utf-8")
    manager3 = _manager(work3, _cfg())
    try:
        manager3.start("team", "chat")
    except PairingError as exc:
        assert str(_lock_path(work3)) in str(exc), exc
    else:
        raise AssertionError("活跃锁必须拒绝")
    _lock_path(work3).unlink(missing_ok=True)
    print("✅ stale lock（死 pid/超时）自动清理；活跃锁拒绝")


def test_cancel_idle_stale_and_active_lock():
    work = _work()
    manager = _manager(work, _cfg())
    _lock_path(work).write_text(json.dumps({
        "app_id": "cli_x", "pid": 99999999, "started": time.time()}),
        encoding="utf-8")
    assert manager.cancel()["status"] == "idle"
    assert not _lock_path(work).exists()
    _lock_path(work).write_text(json.dumps({
        "app_id": "cli_x", "pid": os.getpid(), "started": time.time()}),
        encoding="utf-8")
    try:
        manager.cancel()
    except PairingError as exc:
        assert "活跃进程" in str(exc), exc
    else:
        raise AssertionError("活跃锁 cancel 必须可见拒绝")
    _lock_path(work).unlink(missing_ok=True)
    print("✅ cancel idle：stale 清理 / 活跃锁拒绝")


def test_close_releases_pending_lock():
    work = _work()
    manager = _manager(work, _cfg())
    manager.start("team", "chat")
    assert _lock_path(work).exists()
    manager.close()
    assert not _lock_path(work).exists()
    assert manager.status()["status"] == "cancelled"
    manager.close()  # 幂等
    print("✅ close pending → cancelled + 释放锁（幂等）")


def test_group_mention_normalization_and_chat_target():
    work = _work()
    cfg = _cfg()
    manager = _manager(work, cfg)
    state = manager.start("team", "chat", "研发群")
    payload = {
        "header": {"event_type": "im.message.receive_v1"},
        "event": {
            "sender": {"sender_type": "user",
                       "sender_id": {"open_id": "ou_user"}},
            "message": {
                "message_type": "text",
                "chat_id": "oc_group",
                "content": json.dumps(
                    {"text": f"@_user_1 pair {state['code']}"}),
                "mentions": [{"key": "@_user_1",
                              "mentioned_type": "bot"}],
            },
        },
    }
    event = parse_pairing_payload(payload)
    assert event is not None, "群 @ 事件应可解析"
    assert event.text == f"pair {state['code']}", event.text
    manager.handle_event(event)
    assert manager.status()["status"] == "success", manager.status()
    env = (work / ".deeparche" / ".env").read_text(encoding="utf-8")
    assert "FEISHU_TEAM_CHAT_ID=oc_group" in env, env
    print("✅ 群 @_user_N 归一化 + chat_id 成功写 target")


def test_process_alive_access_denied_path():
    from feishu_pairing import _process_alive
    assert _process_alive(os.getpid()) is True
    assert _process_alive(99999999) is False
    if os.name == "nt":
        import inspect
        import feishu_pairing
        src = inspect.getsource(feishu_pairing._process_alive)
        assert "use_last_error=True" in src, \
            "Windows 必须用 use_last_error 读取 GetLastError"
        assert "ERROR_ACCESS_DENIED" in src or "== 5" in src, \
            "AccessDenied 必须保守视为存活"
    print("✅ PID 探测 + Windows AccessDenied 保守路径")


if __name__ == "__main__":
    setup_stdout()
    tests = [
        test_pending_success_chat_and_user,
        test_existing_edit_preserves_label_and_cleans_old_env,
        test_code_mismatch_attempts_and_ttl,
        test_cancel_and_lock,
        test_parse_filter_and_env_key,
        test_toml_idempotent_and_half_write_rollback,
        test_phase2_env_toml_modes_and_backup,
        test_phase2_readback_failure_rolls_back_env,
        test_first_target_auto_default_and_opt_out,
        test_stale_lock_recovery,
        test_cancel_idle_stale_and_active_lock,
        test_close_releases_pending_lock,
        test_group_mention_normalization_and_chat_target,
        test_process_alive_access_denied_path,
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
    if failed:
        print(f"feishu pairing 测试失败 ❌（{len(tests) - failed}/{len(tests)}）")
        sys.exit(1)
    print(f"feishu pairing 测试全部通过 ✅（{len(tests)} 项）")
