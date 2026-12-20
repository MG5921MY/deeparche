#!/usr/bin/env python3
"""对话输入附件测试（T6 / PLAN-000406 §15.8 / ANALYSIS-000013）。

覆盖：
- `[input.attachments]` 默认值 / 覆盖 / 非法值 fail-visible；
- attach 流式落盘、safe_name、sha256、size、原子落点；
- 路径分量/文件名/扩展名/大小/数量限制；symlink 防逃逸（平台支持时）；
- 有序 `TurnInput.attachments`；模型路径块只由 ref 渲染；图片 media part；
- bound 后不可 drop/cleanup；storage 统计；cleanup dry_run/confirm；
- 默认不自动清理；bound 永不自动删；`session.delete` 随会话清理本地附件；
- 附件位于 `<sessions>/<sid>/attachments/uploads`，会话目录移动后自包含；
- harness `input.*` + `turn.submit/stream(attachments=...)` 公共面；
- 附件路径经 read 可读。

运行：python code/deeparche/tests/test_input_attachment.py
"""

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._test_bootstrap import (  # noqa: E402
    scratch_path, setup_stdout, scoped_user_config,
)
from deeparche.tests.support.context_fixture import write_event_session  # noqa: E402

from deeparche.product.harness import (  # noqa: E402
    HarnessError,
    HarnessService,
    SessionRef,
)
from deeparche.core.environment import NO_WINDOW_FLAGS  # noqa: E402
from deeparche.product.api.display import Attachment, AttachConflict  # noqa: E402
from deeparche.product.orch.config import (  # noqa: E402
    InputAttachmentConfig,
    resolve_input_attachments_config,
)
from deeparche.product.orch.input_attachment import (  # noqa: E402
    META_FILENAME,
    InputAttachmentError,
    InputAttachmentService,
)
from deeparche.product.orch.paths import (  # noqa: E402
    session_uploads_dir, sessions_dir,
)
from deeparche.product.orch.session_store import make_session_store  # noqa: E402


PNG_BYTES = (
    b"\x89PNG\r\n\x1a\n"
    b"\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02"
    b"\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0"
    b"\x00\x00\x00\x03\x00\x01\x00\x00\x00\xf8\xdd\x8d\xb4\x00\x00"
    b"\x00\x00IEND\xaeB`\x82"
)


def _work(prefix: str = "input_att_") -> str:
    return scratch_path(prefix)


def _service(work: str, **kwargs) -> InputAttachmentService:
    return InputAttachmentService(
        work, config=kwargs.pop("config", InputAttachmentConfig()), **kwargs)


def _expect_error(fn, code: str):
    try:
        fn()
    except InputAttachmentError as exc:
        assert exc.code == code, f"期望 {code}，实际 {exc.code}: {exc}"
        return exc
    raise AssertionError(f"期望 InputAttachmentError({code})，但未抛出")


def _expect_harness_error(fn, code: str):
    try:
        fn()
    except HarnessError as exc:
        assert exc.code == code, f"期望 {code}，实际 {exc.code}: {exc}"
        return exc
    raise AssertionError(f"期望 HarnessError({code})，但未抛出")


def _meta_path(work: str, session_id: str, attachment_id: str) -> Path:
    return session_uploads_dir(work, session_id) / attachment_id / META_FILENAME


def _rewrite_meta(path: Path, **fields) -> None:
    meta = json.loads(path.read_text(encoding="utf-8"))
    meta.update(fields)
    path.write_text(
        json.dumps(meta, ensure_ascii=False, sort_keys=True, indent=2),
        encoding="utf-8")


# ============================================================
# 1. 配置契约
# ============================================================

def test_config_defaults_and_invalid():
    cfg = resolve_input_attachments_config(None)
    assert cfg == InputAttachmentConfig()
    assert cfg.enabled is True
    assert cfg.auto_cleanup is False
    assert cfg.max_bytes_per_file == 0
    assert cfg.max_files_per_turn == 0
    assert cfg.max_bytes_per_session == 0
    assert cfg.orphan_ttl_seconds == 0
    assert cfg.allowed_exts == ()

    merged = resolve_input_attachments_config({
        "input": {"attachments": {
            "enabled": False,
            "auto_cleanup": True,
            "max_bytes_per_file": 10,
            "max_files_per_turn": 2,
            "max_bytes_per_session": 100,
            "orphan_ttl_seconds": 60,
            "allowed_exts": ["TXT", ".md", ".txt"],
        }}})
    assert merged.enabled is False
    assert merged.auto_cleanup is True
    assert merged.max_bytes_per_file == 10
    assert merged.max_files_per_turn == 2
    assert merged.max_bytes_per_session == 100
    assert merged.orphan_ttl_seconds == 60
    assert merged.allowed_exts == (".txt", ".md")

    for bad in (
        {"input": {"attachments": {"max_bytes_per_file": -1}}},
        {"input": {"attachments": {"max_files_per_turn": -1}}},
        {"input": {"attachments": {"max_bytes_per_session": -1}}},
        {"input": {"attachments": {"orphan_ttl_seconds": -1}}},
        {"input": {"attachments": {"auto_cleanup": True}}},
        {"input": {"attachments": {"allowed_exts": ["a/b"]}}},
        {"input": {"attachments": {"enabled": "yes"}}},
    ):
        try:
            resolve_input_attachments_config(bad)
        except ValueError:
            pass
        else:
            raise AssertionError(f"非法配置必须 fail-visible: {bad}")
    print("✅ 配置默认值/覆盖/非法值")


# ============================================================
# 2. 落盘身份 / 流式 / 原子 / 不覆盖
# ============================================================

class _ChunkedReader:
    """只允许分块读取——整文件 `read(-1)` 会直接失败（验证流式）。"""

    def __init__(self, data: bytes) -> None:
        self._data = data
        self._pos = 0
        self.calls: list[int] = []

    def read(self, size: int) -> bytes:
        assert size and size > 0, "必须按块读取"
        self.calls.append(size)
        chunk = self._data[self._pos:self._pos + size]
        self._pos += len(chunk)
        return chunk


def test_attach_streaming_and_ref():
    work = _work()
    svc = _service(work)
    data = b"hello attachment\n" * 1000
    reader = _ChunkedReader(data)
    ref = svc.attach("abc123", "report v1.txt", "text/plain", reader)
    assert reader.calls and max(reader.calls) <= 1024 * 1024
    assert ref.status == "ready"
    assert ref.session_id == "abc123"
    assert ref.display_name == "report v1.txt"
    assert ref.media_type == "text/plain"
    assert ref.size_bytes == len(data)
    assert ref.sha256 == hashlib.sha256(data).hexdigest()
    assert ref.workspace_relative_path.startswith(
        ".deeparche/sessions/abc123/attachments/uploads/att-")
    payload = Path(work) / ref.workspace_relative_path
    assert payload.read_bytes() == data
    assert ref.attachment_id in payload.parent.name
    assert payload.name == "report v1.txt"
    assert not (Path(work) / ".deeparche" / "uploads").exists(), \
        "不得再写旧 workspace uploads 路径"

    # 同名再传：不同 attachment 目录，不覆盖。
    ref2 = svc.attach("abc123", "report v1.txt", "text/plain", b"second")
    assert ref2.attachment_id != ref.attachment_id
    assert (Path(work) / ref2.workspace_relative_path).read_bytes() == b"second"
    assert payload.read_bytes() == data

    # safe_name：Windows 保留名 / 非法字符 / 隐藏名被清理。
    weird = svc.attach("abc123", "CON:<bad>?.txt", "", b"x")
    assert weird.display_name == "CON:<bad>?.txt"
    assert ":" not in Path(weird.workspace_relative_path).name
    assert "?" not in Path(weird.workspace_relative_path).name
    assert not Path(weird.workspace_relative_path).name.startswith(".")

    for bad in ("", ".", "..", "../x.txt", "a/b.txt", "a\\b.txt", "a\x00b"):
        _expect_error(
            lambda bad=bad: svc.attach("abc123", bad, "text/plain", b"x"),
            "invalid_attachment")
    print("✅ attach 流式落盘 / sha256 / safe_name / 不覆盖")


# ============================================================
# 3. 路径与限制
# ============================================================

def test_path_and_limit_guards():
    work = _work()
    svc = _service(work)
    _expect_error(
        lambda: svc.attach("../escape", "a.txt", "text/plain", b"x"),
        "invalid_attachment")
    _expect_error(
        lambda: svc.drop("abc123", "../escape"),
        "invalid_attachment")

    per_file = _service(work, config=InputAttachmentConfig(
        max_bytes_per_file=4))
    _expect_error(
        lambda: per_file.attach("abc123", "big.txt", "text/plain", b"12345"),
        "attachment_limit_exceeded")
    assert per_file.storage("abc123").files == 0

    per_session = _service(work, config=InputAttachmentConfig(
        max_bytes_per_session=6))
    first = per_session.attach("abc124", "a.txt", "text/plain", b"1234")
    _expect_error(
        lambda: per_session.attach("abc124", "b.txt", "text/plain", b"1234"),
        "attachment_limit_exceeded")
    assert (Path(work) / first.workspace_relative_path).read_bytes() == b"1234"

    exts = _service(work, config=InputAttachmentConfig(
        allowed_exts=(".txt",)))
    _expect_error(
        lambda: exts.attach("abc125", "a.bin", "application/octet-stream", b"x"),
        "attachment_limit_exceeded")
    assert exts.attach(
        "abc125", "a.txt", "text/plain", b"x").status == "ready"

    turn_limit = _service(work, config=InputAttachmentConfig(
        max_files_per_turn=1))
    one = turn_limit.attach("abc126", "1.txt", "text/plain", b"1")
    two = turn_limit.attach("abc126", "2.txt", "text/plain", b"2")
    _expect_error(
        lambda: turn_limit.start_turn(
            "abc126", "hi", [one.attachment_id, two.attachment_id]),
        "attachment_limit_exceeded")
    assert turn_limit.storage("abc126").unbound == 2

    disabled = _service(work, config=InputAttachmentConfig(enabled=False))
    _expect_error(
        lambda: disabled.attach("abc127", "a.txt", "text/plain", b"x"),
        "input_attachments_disabled")
    print("✅ 路径分量 / 大小 / 数量 / 扩展名 / enabled 限制")


def test_symlink_escape_rejected_if_supported():
    work = _work()
    svc = _service(work)
    root = sessions_dir(work)
    root.mkdir(parents=True, exist_ok=True)
    outside = Path(work) / "outside"
    outside.mkdir()
    link = root / "linked-session"
    created = False
    try:
        os.symlink(outside, link, target_is_directory=True)
        created = True
    except (OSError, NotImplementedError):
        if os.name == "nt":
            # Windows 无 Developer Mode 时 symlink 需要特权；junction 不需要。
            proc = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(link), str(outside)],
                capture_output=True, creationflags=NO_WINDOW_FLAGS)
            created = proc.returncode == 0 and link.exists()
    if not created:
        print("ℹ️ 跳过 symlink 用例（当前平台/权限不支持）")
        return
    try:
        _expect_error(
            lambda: svc.attach("linked-session", "a.txt", "text/plain", b"x"),
            "invalid_attachment")
        assert not (outside / "a.txt").exists()
    finally:
        try:
            if os.path.isdir(link) and not link.is_symlink():
                os.rmdir(link)
        except OSError:
            pass
    print("✅ symlink/junction session 目录拒绝（不逃逸）")


# ============================================================
# 4. 有序 TurnInput / 模型块 / 图片
# ============================================================

def test_ordered_turn_input_and_model_block():
    work = _work()
    svc = _service(work)
    doc1 = svc.attach("abc200", "notes.md", "text/markdown", b"# notes")
    image = svc.attach("abc200", "pic.png", "image/png", PNG_BYTES)
    doc2 = svc.attach("abc200", "data.txt", "text/plain", b"payload")

    turn = svc.start_turn(
        "abc200", "请查看附件", [
            doc1.attachment_id, image.attachment_id, doc2.attachment_id],
        capabilities={"modalities": ("text", "image")})
    assert [a.attachment_id for a in turn.attachments] == [
        doc1.attachment_id, image.attachment_id, doc2.attachment_id]
    assert all(a.status == "bound" for a in turn.attachments)
    assert turn.text == "请查看附件"
    assert turn.model_text.startswith("请查看附件")
    assert "[上传附件 1]" in turn.model_text
    assert "[上传附件 3]" in turn.model_text
    assert "notes.md" in turn.model_text
    assert "data.txt" in turn.model_text
    assert "pic.png" in turn.model_text, "DEC-000128：图片默认也保留路径块"
    assert turn.media_parts == (), "默认 path：不自动生成 media_parts"

    # 显式 auto：按当前模型 capabilities 编码（路径块仍保留）。
    doc3 = svc.attach("abc202", "notes.md", "text/markdown", b"# notes")
    image2 = svc.attach("abc202", "pic.png", "image/png", PNG_BYTES)
    auto = svc.start_turn(
        "abc202", "请查看附件", [doc3.attachment_id, image2.attachment_id],
        capabilities={"modalities": ("text", "image")},
        attachment_media="auto")
    assert "pic.png" in auto.model_text, "auto 必须保留路径块"
    assert len(auto.media_parts) == 1, auto.media_parts
    part = auto.media_parts[0]
    assert part.type == "media" and part.media_base64
    assert part.media_path.endswith("pic.png")

    text_only = svc.attach("abc201", "only.png", "image/png", PNG_BYTES)
    t2 = svc.start_turn(
        "abc201", "看图", [text_only.attachment_id],
        capabilities={"modalities": ("text",)}, attachment_media="auto")
    assert t2.media_parts == (), "不支持的 modality 回退路径块（不伪造 part）"
    assert "only.png" in t2.model_text

    # 用户文本里的“路径块”不是附件身份——不解析。
    literal = "见 .deeparche/sessions/abc200/attachments/uploads/xx/notes.md"
    t3 = svc.start_turn("abc200", literal, [])
    assert t3.attachments == ()
    assert t3.model_text == literal

    # 同一附件不能再次绑定。
    _expect_error(
        lambda: svc.start_turn("abc200", "again", [doc1.attachment_id]),
        "attachment_already_bound")
    print("✅ 有序附件 / 默认路径块（DEC-000128）/ auto 媒体编码 / 不解析文本")


# ============================================================
# 5. bound / storage / cleanup / 自动清理
# ============================================================

def test_binding_storage_cleanup_and_auto():
    work = _work()
    svc = _service(work)
    bound_ref = svc.attach("abc300", "bound.txt", "text/plain", b"bound")
    free_ref = svc.attach("abc300", "free.txt", "text/plain", b"free")
    turn = svc.start_turn("abc300", "hi", [bound_ref.attachment_id])
    assert turn.attachments[0].status == "bound"

    info = svc.storage("abc300")
    assert (info.files, info.bytes, info.bound, info.unbound) == (
        2, 9, 1, 1)

    _expect_error(
        lambda: svc.drop("abc300", bound_ref.attachment_id),
        "attachment_already_bound")
    dry = svc.cleanup("abc300")
    assert dry.dry_run is True
    assert [r.attachment_id for r in dry.candidates] == [free_ref.attachment_id]
    assert dry.skipped_bound == 1
    assert (Path(work) / free_ref.workspace_relative_path).exists()

    _expect_error(
        lambda: svc.cleanup("abc300", dry_run=False),
        "cleanup_confirmation_required")
    done = svc.cleanup("abc300", dry_run=False, confirm=True)
    assert done.dry_run is False and done.deleted == 1
    assert done.bytes_reclaimed == 4
    assert not (Path(work) / free_ref.workspace_relative_path).exists()
    assert (Path(work) / bound_ref.workspace_relative_path).exists()
    info2 = svc.storage("abc300")
    assert (info2.files, info2.bound, info2.unbound) == (1, 1, 0)

    # older_than：只清更老的未绑定附件。
    old = svc.attach("abc301", "old.txt", "text/plain", b"old")
    new = svc.attach("abc301", "new.txt", "text/plain", b"new")
    _rewrite_meta(_meta_path(work, "abc301", old.attachment_id),
                  created_at_epoch=0.0)
    plan = svc.cleanup("abc301", older_than=3600)
    assert [r.attachment_id for r in plan.candidates] == [old.attachment_id]
    svc.cleanup("abc301", older_than=3600, dry_run=False, confirm=True)
    assert not (Path(work) / old.workspace_relative_path).exists()
    assert (Path(work) / new.workspace_relative_path).exists()

    # 默认 auto_cleanup=false：旧 orphan 不会被 attach 触发删除。
    work2 = _work()
    manual = _service(work2)
    orphan = manual.attach("abc302", "orphan.txt", "text/plain", b"x")
    _rewrite_meta(_meta_path(work2, "abc302", orphan.attachment_id),
                  created_at_epoch=0.0)
    manual.attach("abc302", "fresh.txt", "text/plain", b"y")
    assert (Path(work2) / orphan.workspace_relative_path).exists()

    # 显式启用 auto_cleanup：仅清 ready/unbound orphan；bound 永不自动删。
    work3 = _work()
    auto = _service(work3, config=InputAttachmentConfig(
        auto_cleanup=True, orphan_ttl_seconds=1))
    kept = auto.attach("abc303", "kept.txt", "text/plain", b"k")
    auto.start_turn("abc303", "hi", [kept.attachment_id])
    _rewrite_meta(_meta_path(work3, "abc303", kept.attachment_id),
                  created_at_epoch=0.0)
    stale = auto.attach("abc303", "stale.txt", "text/plain", b"s")
    _rewrite_meta(_meta_path(work3, "abc303", stale.attachment_id),
                  created_at_epoch=0.0)
    auto.attach("abc303", "trigger.txt", "text/plain", b"t")
    assert not (Path(work3) / stale.workspace_relative_path).exists()
    assert (Path(work3) / kept.workspace_relative_path).exists()
    print("✅ bound 不可删 / storage / cleanup dry_run+confirm / 自动清理默认关")


# ============================================================
# 6. 显式 read 可读性
# ============================================================

def test_attachment_path_is_read_visible():
    work = _work()
    svc = _service(work)
    ref = svc.attach("abc400", "readme.txt", "text/plain", b"visible-content")
    from deeparche.builtin.file_tools import register_file_tools
    from deeparche.core.tools import ToolRegistry

    reg = ToolRegistry()
    register_file_tools(reg, work)
    out = reg._tools["read"].fn(ref.workspace_relative_path)
    assert "visible-content" in out
    print("✅ 附件 workspace-relative 路径可经 read 读取")


# ============================================================
# 7. Harness 公共面：input.* + turn.submit/stream(attachments)
# ============================================================

class _FakeQueue:
    def __init__(self, runtime) -> None:
        self.runtime = runtime
        self.in_flight_item = None

    def process_until(self, item_id, *, timeout=None, drain=False):
        payload = self.runtime.last_payload or {}
        callback = payload.get("on_event")
        if callback is not None:
            callback("evt-1")
        return SimpleNamespace(
            final_content="ok", reasoning_text="", cancelled=False,
            abort_reason=None, dropped=0)


class _FakeRuntime:
    def __init__(self, ref: SessionRef) -> None:
        self.work_dir = ref.work_dir
        self.generation = 1
        self.session_id = ref.session_id or "test-session-01"
        self.auto_continue = False
        self._attachments: dict[str, Attachment] = {}
        self._seq = 0
        self.last_payload: dict | None = None
        self.input_queue = _FakeQueue(self)
        self.closed = 0
        self.accept_submit = True

    @property
    def session_ref(self) -> SessionRef:
        return SessionRef(self.work_dir, self.session_id, self.generation)

    def attach(self, role: str = "controller", after_seq: int = 0) -> Attachment:
        if role == "controller" and any(
                a.role == "controller" for a in self._attachments.values()):
            raise AttachConflict("controller 已存在")
        self._seq += 1
        att = Attachment(
            attachment_id=f"att-{self._seq}",
            session_ref=self.session_ref, role=role, cursor=after_seq)
        self._attachments[att.attachment_id] = att
        return att

    def get_attachment(self, attachment_id: str):
        return self._attachments.get(str(attachment_id))

    def detach_all(self) -> None:
        self._attachments.clear()

    def submit(self, attachment_id, kind, payload, *, source):
        self.last_payload = dict(payload or {})
        if not self.accept_submit:
            return SimpleNamespace(
                accepted=False, item_id=None, queued=False,
                ts="", error="queue full")
        return SimpleNamespace(
            accepted=True, item_id="in-1", queued=True,
            ts="2026-12-07T00:00:00Z", error=None)

    def close(self) -> None:
        self.closed += 1


def test_harness_input_and_turn_flow():
    work = _work()
    with scoped_user_config(prefix="input_att_home_"):
        service = HarnessService(
            work, runtime_factory=lambda ref, *, restore=False: _FakeRuntime(ref))
        handle = service.session.create()
        try:
            ref = service.input.attach(
                handle, "hello.txt", "text/plain", b"hello")
            assert ref.status == "ready"
            info = service.input.storage(handle)
            assert (info.files, info.unbound) == (1, 1)

            accepted = service.turn.submit(
                handle, "hi", attachments=[ref.attachment_id])
            assert accepted.accepted is True
            runtime = service._runtime(handle)
            payload = runtime.last_payload
            assert payload is not None
            assert payload["text"] == "hi", "显示面保留用户原文"
            assert payload["task"].startswith("hi")
            assert "[上传附件 1]" in payload["task"]
            assert payload["task"].count("[上传附件") == 1
            assert payload["attachments"][0]["status"] == "bound"
            assert payload["attachments"][0]["path"] == (
                ref.workspace_relative_path)

            _expect_harness_error(
                lambda: service.input.drop(handle, ref.attachment_id),
                "attachment_already_bound")
            plan = service.input.cleanup(handle)
            assert plan.candidates == () and plan.skipped_bound == 1

            second = service.input.attach(
                handle, "second.txt", "text/plain", b"second")
            stream = service.turn.stream(
                handle, "yo", attachments=[second.attachment_id])
            events = list(stream)
            assert events == ["evt-1"]
            payload2 = runtime.last_payload
            assert "[上传附件 1]" in payload2["task"]
            assert "second.txt" in payload2["task"]

            bad = service.input.attach(
                handle, "third.txt", "text/plain", b"third")
            _expect_harness_error(
                lambda: service.turn.submit(
                    handle, "bad", attachments=[bad.attachment_id, "att-missing"]),
                "attachment_not_found")
            # 入队前失败：binding 不应残留（第一个仍 ready）。
            assert service.input.storage(handle).unbound == 1

            # 队列拒绝：绑定回滚（不能留下 bound 但未入队的附件）。
            rejected = service.input.attach(
                handle, "rejected.txt", "text/plain", b"rejected")
            runtime.accept_submit = False
            denied = service.turn.submit(
                handle, "reject", attachments=[rejected.attachment_id])
            assert denied.accepted is False
            runtime.accept_submit = True
            assert service.input.storage(handle).unbound == 2
        finally:
            service.session.close(handle)
    print("✅ Harness input.* + turn.submit/stream attachments")


# ============================================================
# 8. session.delete 随会话清理本地附件
# ============================================================

def test_session_delete_clears_uploads():
    work = _work()
    sid = "abc500"
    svc = _service(work)
    ref = svc.attach(sid, "keep.txt", "text/plain", b"keep me")
    store = make_session_store(sessions_dir(work))
    write_event_session(
        store, sid, "SYS", [{"role": "user", "content": "hi"}])
    service = HarnessService(work)
    service.session.delete(SessionRef(work, sid, 0))
    assert not (Path(work) / ref.workspace_relative_path).exists()
    assert svc.storage(sid).files == 0
    assert not (sessions_dir(work) / sid).exists(), "会话目录无孤儿"
    print("✅ session.delete 随会话清理 attachments/uploads")


def test_session_dir_move_self_contained_uploads():
    """物理移动会话目录到另一工作区后 uploads 自包含（storage/start_turn）。"""
    import shutil

    work_a, work_b = _work("moveA_"), _work("moveB_")
    sid = "abc600"
    store_a = make_session_store(sessions_dir(work_a))
    write_event_session(
        store_a, sid, "SYS", [{"role": "user", "content": "hi"}])
    store_a.close()
    svc_a = _service(work_a)
    ref = svc_a.attach(sid, "pic.png", "image/png", PNG_BYTES)
    src_dir = sessions_dir(work_a) / sid
    assert (src_dir / "attachments" / "uploads").is_dir()
    dst_sessions = sessions_dir(work_b)
    dst_sessions.mkdir(parents=True, exist_ok=True)
    shutil.move(str(src_dir), str(dst_sessions / sid))
    assert not src_dir.exists()
    svc_b = _service(work_b)
    info = svc_b.storage(sid)
    assert (info.files, info.bytes) == (1, ref.size_bytes)
    assert (Path(work_b) / ref.workspace_relative_path).read_bytes() == PNG_BYTES
    turn = svc_b.start_turn(sid, "看图", [ref.attachment_id])
    assert turn.attachments[0].status == "bound"
    assert "pic.png" in turn.model_text
    assert not (Path(work_a) / ".deeparche" / "uploads").exists()
    print("✅ 会话目录物理移动自包含（storage/start_turn 可用）")


def test_old_workspace_uploads_ignored():
    """新运行时不得自动读取旧 `<work_dir>/.deeparche/uploads/<sid>`。"""
    work = _work("old_up_")
    old_dir = Path(work) / ".deeparche" / "uploads" / "abc700" / "att-old"
    old_dir.mkdir(parents=True)
    (old_dir / "legacy.txt").write_bytes(b"legacy")
    (old_dir / META_FILENAME).write_text(json.dumps({
        "schema": "input-attachment/v1",
        "attachment_id": "att-old",
        "session_id": "abc700",
        "work_dir": work,
        "display_name": "legacy.txt",
        "safe_name": "legacy.txt",
        "media_type": "text/plain",
        "size_bytes": 6,
        "sha256": hashlib.sha256(b"legacy").hexdigest(),
        "relative_path": ".deeparche/uploads/abc700/att-old/legacy.txt",
        "status": "ready",
        "created_at_epoch": 0.0,
        "bound_at_epoch": None,
    }), encoding="utf-8")
    svc = _service(work)
    assert svc.storage("abc700").files == 0
    _expect_error(
        lambda: svc.start_turn("abc700", "hi", ["att-old"]),
        "attachment_not_found")
    ref = svc.attach("abc700", "new.txt", "text/plain", b"new")
    assert ref.workspace_relative_path.startswith(
        ".deeparche/sessions/abc700/attachments/uploads/att-")
    assert (old_dir / "legacy.txt").read_bytes() == b"legacy"
    assert not (Path(work) / ".deeparche" / "uploads" / "abc700"
                / ref.attachment_id).exists()
    print("✅ 新运行时忽略旧 workspace uploads（不读/不写）")


def main() -> int:
    tests = [
        test_config_defaults_and_invalid,
        test_attach_streaming_and_ref,
        test_path_and_limit_guards,
        test_symlink_escape_rejected_if_supported,
        test_ordered_turn_input_and_model_block,
        test_binding_storage_cleanup_and_auto,
        test_attachment_path_is_read_visible,
        test_harness_input_and_turn_flow,
        test_session_delete_clears_uploads,
        test_session_dir_move_self_contained_uploads,
        test_old_workspace_uploads_ignored,
    ]
    failed = 0
    for fn in tests:
        try:
            fn()
        except Exception as exc:  # noqa: BLE001 —— 跑完全部用例
            failed += 1
            import traceback
            print(f"❌ {fn.__name__} 失败: {exc}")
            traceback.print_exc()
    if failed:
        print(f"\nInputAttachment 测试: {len(tests) - failed}/{len(tests)} "
              f"通过，{failed} 失败")
        return 1
    print(f"\nInputAttachment 测试全部通过 ✅（{len(tests)} 项）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
