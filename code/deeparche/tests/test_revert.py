#!/usr/bin/env python3
"""
回滚引擎测试（2026-08-05——第二轮审计补全：orch/revert.py + checkpoint.py
此前零直接测试——最安全关键的 git 文件恢复路径）。

覆盖：
- SnapshotRepo：baseline / checkpoint / revert（恢复/删除/边界）/ diff_files
- extract_changed_files：变更文件提取（write/edit/去重/容错）
- Context 公共投影：消息 → Turn 结构（缓存字节一致）
- record_turn_snapshot：轮次 start/end 完整树 + turn delta（**seq** 去重）
- turn delta gap/空 hash/旧 schema：文件回退可见失败（无 nearest fallback）
- resolve_turn_targets：回退目标（event_id/seq）/ branch head / 非法轮数
- resolve_checkpoint_target：检查点目标 / 残轮归一化 / 未找到
- revert_turns：逐轮回退（turn delta 文件恢复 + 压栈）/ 无快照不派生文件
- revert_checkpoint：检查点回退（文件 + 压栈）
- undo：撤销（文件恢复 + 弹栈 → branch head）/ 空栈
- finalize：软回退永久化（清栈 + 清理失效快照；事件是可见性权威）
- revert 护栏：不删"从未进入过任何快照"的文件（数据丢失防线）

运行：python tests/test_revert.py
"""

import os
import sys
from pathlib import Path
import shutil
import tempfile

code_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, code_dir)

from deeparche.product.orch.checkpoint import (
    RevertResult,
    SnapshotRepo,
    SnapshotSettings,
    SnapshotUnavailable,
    extract_changed_files,
)

from deeparche.product.orch.revert import (
    RevertGapError,
    RestoreGroup,
    RevertStep,
    begin_turn_snapshot,
    file_restore_status,
    finalize,
    record_turn_snapshot,
    resolve_checkpoint_target,
    resolve_turn_targets,
    restore_groups,
    revert_checkpoint,
    revert_turns,
    segment_files,
    segment_gap,
    undo,
)


class FakeComponents:
    """fake components（checkpoint = SnapshotRepo 或 None——无快照降级路径）。"""

    def __init__(self, repo):
        self.checkpoint = repo


def make_repo(work_dir: str) -> SnapshotRepo:
    """临时快照仓库（data_dir 独立——避免污染工作区 .deeparche/）。

    2026-10-09：落点改走**单源** `_test_bootstrap.scratch_path`——此前裸
    `tempfile.mkdtemp(prefix="snap_")` 依赖 `gettempdir()`，在 Windows 上会回退到
    `os.getcwd()`（本用例 cwd = 包目录）⇒ 实测把 32 个 `snap_*` 落进
    `code/deeparche/`，并连带让 dist 清单守卫报 937 处"源码遗漏"。
    """
    from deeparche.tests._test_bootstrap import scratch_path
    data_dir = os.path.join(scratch_path("snap_"), "snapshot")
    return SnapshotRepo(work_dir, data_dir=data_dir)


def write(work_dir: str, rel: str, content: str) -> str:
    """写文件（相对工作区），返回相对路径。"""
    path = os.path.join(work_dir, rel)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(content)
    return rel.replace("\\", "/")


def read(work_dir: str, rel: str) -> str:
    with open(os.path.join(work_dir, rel), encoding="utf-8") as f:
        return f.read()


def _old_never_snapshotted_oracle(repo: SnapshotRepo, rel: str) -> bool:
    """旧逐文件判据（oracle）：`git rev-list --all -- rel`（失败/空 ⇒ 从未）。"""
    code, out, _ = repo._git("rev-list", "--all", "--", rel)
    if code != 0:
        return True
    return not (out or "").strip()


def _old_revert_oracle(repo: SnapshotRepo, snapshot_hash: str,
                       files: list[str]) -> RevertResult:
    """OUT-000726 前逐文件 git 实现（oracle——只用于对照输出/顺序/失败语义）。"""
    result = RevertResult()
    for file in files:
        try:
            abs_file = file if os.path.isabs(file) else os.path.join(
                repo.work_dir, file)
            try:
                rel = os.path.relpath(abs_file, repo.work_dir)
            except ValueError:
                rel = os.path.abspath(abs_file)
        except ValueError:
            result.failed.append(str(file))
            continue
        if rel.startswith("..") or os.path.isabs(rel):
            result.failed.append(str(file))
            continue
        rel = rel.replace("\\", "/")
        target = os.path.join(repo.work_dir, rel)
        code, out, _ = repo._git("ls-tree", snapshot_hash, "--", rel)
        if code != 0:
            result.failed.append(rel)
            continue
        exists_in_snapshot = bool(out.strip())
        if exists_in_snapshot:
            code, _, _ = repo._git("checkout", snapshot_hash, "--", rel)
            if code == 0:
                result.restored.append(rel)
            else:
                result.failed.append(rel)
        elif _old_never_snapshotted_oracle(repo, rel):
            result.skipped.append(rel)
        else:
            try:
                if os.path.exists(target):
                    os.remove(target)
                    result.deleted.append(rel)
                else:
                    result.restored.append(rel)
            except OSError:
                result.failed.append(rel)
    return result


def _worktree_state(work_dir: str) -> dict[str, bytes]:
    """工作树文件状态（相对路径 → 原始字节；用于 oracle 等价对照）。"""
    state: dict[str, bytes] = {}
    for root, dirs, files in os.walk(work_dir):
        dirs.sort()
        for name in sorted(files):
            full = os.path.join(root, name)
            rel = os.path.relpath(full, work_dir).replace("\\", "/")
            with open(full, "rb") as fh:
                state[rel] = fh.read()
    return state


def _result_buckets(res: RevertResult) -> dict[str, list[str]]:
    return {"restored": res.restored, "deleted": res.deleted,
            "failed": res.failed, "skipped": res.skipped}


def make_messages(n_turns: int = 2) -> list[dict]:
    """构造 n 轮会话消息（user → assistant(write) → tool）。"""
    messages = []
    for i in range(1, n_turns + 1):
        messages.append({"role": "user", "content": f"任务 {i}"})
        messages.append({
            "role": "assistant",
            "content": None,
            "reasoning_content": f"想 {i}",
            "tool_calls": [{
                "id": f"c{i}",
                "type": "function",
                "function": {
                    "name": "write",
                    "arguments": f'{{"path": "out{i}.txt", "content": "v{i}"}}',
                },
            }],
        })
        messages.append({
            "role": "tool", "tool_call_id": f"c{i}", "name": "write",
            "content": f"已写入 out{i}.txt",
        })
    return messages


def make_session(n_turns: int = 2):
    """构造 n 轮**事件流**（user → assistant(tool_call write) → tool）。

    T4：回滚引擎只认 EventLog（event_id/seq）——测试不能再用裸 messages 列表。
    """
    from deeparche.core.context import ContextManager
    from deeparche.core.types import Part, Turn
    ctx = ContextManager("SYS")
    ctx.ensure_epoch("SYS", [])
    for i in range(1, n_turns + 1):
        ctx.add_user(f"任务 {i}")
        ctx.add_assistant(Turn(role="assistant", parts=[Part(
            type="tool_call", tool_call_id=f"c{i}", tool_name="write",
            tool_arguments={"path": f"out{i}.txt", "content": f"v{i}"})]))
        ctx.add_tool_result(f"c{i}", "write", f"已写入 out{i}.txt")
    return ctx, list(ctx.events)


def user_event(events, k: int):
    """第 k 轮（1-based）用户消息事件。"""
    users = [e for e in events if e.kind == "turn"
             and (e.payload.get("turn") or {}).get("role") == "user"]
    return users[k - 1]


def head_event(events, k: int):
    """第 k 轮结束（tool result）的事件 = 轮次快照锚点。"""
    turns = [e for e in events if e.kind in ("turn", "sys_recovery")]
    return turns[3 * k - 1]


def visible_users(events, head_id: str | None = None) -> int:
    """当前视图内可见的**真人用户轮**数（T4：以事件投影为准）。"""
    from deeparche.orch.transcript import DisplayProjector
    recs = DisplayProjector.project(events, view_head=head_id)
    return len([r for r in recs
                if r.visible and r.kind == "turn" and r.role == "user"])


# ============================================================
# 1. SnapshotRepo 基础（baseline/checkpoint/diff/revert）
# ============================================================

def test_snapshot_repo_basic():
    """baseline/checkpoint/current_hash/list_checkpoints/diff_files。"""
    if shutil.which("git") is None:
        print("  [跳过] git 不可用")
        return
    work = tempfile.mkdtemp(prefix="rev_")
    repo = make_repo(work)
    # 空工作区 baseline（--allow-empty）
    base = repo.baseline()
    assert base, "空工作区基线应成功"
    assert repo.current_hash() == base
    # 写文件 → checkpoint
    write(work, "a.py", "v1")
    cp = repo.checkpoint("cp1")
    assert cp and cp != base
    # diff_files（cp vs baseline = a.py）
    diffs = repo.diff_files(base, cp)
    assert "a.py" in diffs, diffs
    # list_checkpoints
    items = repo.list_checkpoints()
    labels = [label for _, label in items]
    assert "cp1" in labels and "baseline" in labels, labels
    shutil.rmtree(work, ignore_errors=True)
    print("✅ SnapshotRepo 基础（baseline/checkpoint/diff/列表）")


def test_snapshot_repo_revert():
    """revert：恢复文件 / 删除文件（快照中不存在）/ 工作区外拒绝。"""
    if shutil.which("git") is None:
        print("  [跳过] git 不可用")
        return
    work = tempfile.mkdtemp(prefix="rev_")
    repo = make_repo(work)
    base = repo.baseline()
    # 会话中写入两个文件 + 修改一个
    write(work, "keep.py", "keep-v1")
    write(work, "del.py", "del-v1")
    cp = repo.checkpoint("mid")
    write(work, "keep.py", "keep-v2")   # 修改（回滚应恢复 v1）
    write(work, "extra.py", "extra-v1")  # 新增（回滚应删除——快照不存在）
    repo.checkpoint("end")
    # 回滚 keep.py + del.py + extra.py 到 mid（keep 恢复 v1、extra 删除、del 不变）
    result = repo.revert(cp, ["keep.py", "del.py", "extra.py"])
    assert read(work, "keep.py") == "keep-v1", "修改文件应恢复"
    assert not os.path.exists(os.path.join(work, "extra.py")), "快照不存在应删除"
    assert read(work, "del.py") == "del-v1"
    assert "keep.py" in result.restored and "extra.py" in result.deleted
    # 工作区外路径拒绝
    outside = os.path.join(tempfile.gettempdir(), "outside_hack.txt")
    write(os.path.dirname(outside), os.path.basename(outside), "x")
    r2 = repo.revert(cp, [outside])
    assert r2.failed and outside in r2.failed, "工作区外应拒绝"
    os.remove(outside)
    shutil.rmtree(work, ignore_errors=True)
    print("✅ SnapshotRepo.revert（恢复/删除/工作区外拒绝）")


# ============================================================
# 2. extract_changed_files / Context 公共投影
# ============================================================

def test_extract_changed_files():
    """变更文件提取：write/edit 提取、去重、JSON 容错。"""
    messages = [
        {"role": "assistant", "tool_calls": [
            {"function": {"name": "write",
                          "arguments": '{"path": "a.py", "content": "1"}'}},
            {"function": {"name": "edit",
                          "arguments": '{"path": "a.py", "old_string": "1"}'}},
            {"function": {"name": "read",   # 只读不算
                          "arguments": '{"path": "a.py"}'}},
            {"function": {"name": "file_write",  # 旧名不兼容
                          "arguments": '{"path": "legacy.py"}'}},
            {"function": {"name": "write",  # 坏 JSON 容错
                          "arguments": "{broken"}},
        ]},
    ]
    files = extract_changed_files(messages)
    assert files == ["a.py"], files  # 去重保序
    assert extract_changed_files([]) == []
    print("✅ extract_changed_files（提取/去重/只读排除/JSON 容错）")


def test_context_projection_turn_structure():
    """公共 Context 投影：user/assistant(reasoning+tool)/tool 结构保留。"""
    from deeparche.tests.support.context_fixture import context_from_messages

    messages = make_messages(1)
    ctx = context_from_messages("SYS", messages)
    turns = ctx.turns
    assert len(turns) == 3, [t.role for t in turns]
    assert turns[0].role == "user" and turns[0].parts[0].text == "任务 1"
    assert turns[1].role == "assistant"
    part_types = [p.type for p in turns[1].parts]
    assert "reasoning" in part_types and "tool_call" in part_types
    tc = next(p for p in turns[1].parts if p.type == "tool_call")
    assert tc.tool_name == "write" and tc.tool_arguments["path"] == "out1.txt"
    assert turns[2].role == "tool" and turns[2].parts[0].tool_result == "已写入 out1.txt"
    print("✅ Context 公共投影（user/assistant(reasoning+tool)/tool 结构）")


# ============================================================
# 3. 轮次快照与回退点解析
# ============================================================

def test_record_turn_snapshot():
    """轮次快照：start/end turn delta + 同 seq 去重 + 无 repo 跳过。"""
    if shutil.which("git") is None:
        print("  [跳过] git 不可用")
        return
    work = tempfile.mkdtemp(prefix="rev_")
    repo = make_repo(work)
    base = repo.baseline()
    checkpoint = {"baseline": base}
    comp = FakeComponents(repo)
    begin_turn_snapshot(checkpoint, comp, 4)
    write(work, "f.py", "v1")
    record_turn_snapshot(checkpoint, comp, last_seq=4)
    turns = checkpoint["turns"]
    assert len(turns) == 1 and turns[0]["seq"] == 4
    assert turns[0]["status"] == "complete", turns[0]
    assert turns[0]["start"] and turns[0]["end"], turns[0]
    assert "f.py" in turns[0]["files"], turns[0]["files"]
    record_turn_snapshot(checkpoint, comp, last_seq=4)      # 同轮去重
    assert len(checkpoint["turns"]) == 1
    begin_turn_snapshot(checkpoint, comp, 7)
    write(work, "g.py", "v2")
    record_turn_snapshot(checkpoint, comp, last_seq=7)
    assert len(checkpoint["turns"]) == 2
    assert "g.py" in checkpoint["turns"][1]["files"]
    checkpoint2 = {"baseline": ""}
    record_turn_snapshot(checkpoint2, FakeComponents(None), 3)
    assert "turns" not in checkpoint2
    shutil.rmtree(work, ignore_errors=True)
    print("✅ record_turn_snapshot（start/end turn delta/去重/无 repo 跳过）")


def test_turn_delta_gap_and_no_fallback():
    """G4：gap/旧 schema/空 hash 可见失败；禁止 nearest/事件派生 fallback。"""
    # 旧 schema（hash/files，无 start/end/status）⇒ gap，文件不可用。
    old = {"turns": [{"seq": 4, "hash": "T4", "files": ["old.txt"]}]}
    assert segment_files(old, 0, 10) == [], "旧 turns 不得提供文件清单"
    assert "gap" in segment_gap(old, 0, 10)
    try:
        restore_groups(old, target_seq=0, head_seq=10)
    except RevertGapError:
        pass
    else:
        raise AssertionError("旧 turns 未被判为 gap")
    # 完整 turn delta：文件恢复到该轮 start，不读 baseline/points。
    cp = {"baseline": "B", "turns": [
        {"seq": 4, "start": "S4", "end": "E4", "files": ["a.txt"],
         "status": "complete"},
        {"seq": 8, "start": "S8", "end": "E8", "files": ["b.txt"],
         "status": "complete"},
    ]}
    assert segment_files(cp, 0, 10) == ["a.txt", "b.txt"]
    assert segment_files(cp, 4, 10) == ["b.txt"], "目标点之前的轮次不参与"
    assert segment_gap(cp, 0, 10) == ""
    groups = restore_groups(cp, target_seq=0, head_seq=10)
    assert groups == [RestoreGroup("S4", ("a.txt",)),
                      RestoreGroup("S8", ("b.txt",))], groups
    # 检查点模式：只用显式 hash；空 hash = 可见失败（不取 baseline）。
    available, reason = file_restore_status(
        cp, target_seq=0, head_seq=10, restore_hash="")
    assert not available and "空" in reason, reason
    available, reason = file_restore_status(
        cp, target_seq=0, head_seq=10, restore_hash="P9")
    assert available and reason == ""
    groups = restore_groups(cp, target_seq=0, head_seq=10,
                            restore_hash="P9")
    assert groups == [RestoreGroup("P9", ("a.txt", "b.txt"))], groups
    # 无 turns → 文件不可用，但 context-only 不依赖本判定。
    empty = {"baseline": "B"}
    assert segment_files(empty, 0, 10) == []
    assert segment_gap(empty, 0, 10) == ""
    available, reason = file_restore_status(
        empty, target_seq=0, head_seq=10, restore_hash=None)
    assert not available and "无轮次快照" in reason, reason
    print("✅ turn delta gap/空 hash/旧 schema：可见失败且无 fallback")


def test_resolve_turn_targets():
    """回退目标序列（event_id/seq）：从浅到深 / branch head 逐级前移 / 非法轮数。"""
    ctx, events = make_session(3)
    u = [user_event(events, k) for k in (1, 2, 3)]
    targets = resolve_turn_targets(events, 2)
    # 丢弃该用户轮 ⇒ target = 该用户消息**前一条**（RevertEvent 含 target）
    assert [t["target_event_id"] for t in targets] == [
        head_event(events, 2).event_id, head_event(events, 1).event_id]
    assert targets[0]["target_seq"] == head_event(events, 2).seq
    # 第一步的 head = 当前视图最后一条（轮 3 的 tool）
    assert targets[0]["branch_head_event_id"] == head_event(events, 3).event_id
    # 第二步的 head = 上一步 target 之前那条（轮 2 的 tool）
    assert targets[1]["branch_head_event_id"] == head_event(events, 2).event_id
    for bad in (0, 4):
        try:
            resolve_turn_targets(events, bad)
            raise AssertionError(f"n={bad} 应抛 ValueError")
        except ValueError:
            pass
    print("✅ resolve_turn_targets（event_id/seq 序列 + branch head + 非法轮数）")


def test_resolve_checkpoint_target():
    """检查点目标：残轮归一化到用户消息 / 落在用户消息上保持 / 未找到。"""
    ctx, events = make_session(1)
    u1, h1 = user_event(events, 1), head_event(events, 1)
    # 残轮（检查点落在 tool 事件）→ 归一化到该轮用户消息（丢弃该轮）
    cp = {"points": [{"label": "cp1", "hash": "H",
                      "seq": h1.seq, "event_id": h1.event_id}]}
    r = resolve_checkpoint_target(events, cp, "cp1")
    # 残轮归一化 = 该轮之前 ⇒ 单轮会话即空视图（target=None）
    assert r["target_event_id"] is None and r["hash"] == "H", r
    # 落在用户消息上 ⇒ 保持（可见 0 轮——该轮被丢弃）
    cp2 = {"points": [{"label": "cp2", "hash": "H2",
                       "seq": u1.seq, "event_id": u1.event_id}]}
    r2 = resolve_checkpoint_target(events, cp2, "cp2")
    assert r2["target_event_id"] == u1.event_id, r2
    try:
        resolve_checkpoint_target(events, cp, "nope")
        raise AssertionError("未找到应抛 KeyError")
    except KeyError:
        pass
    print("✅ resolve_checkpoint_target（归一化/残轮/未找到·event_id 坐标）")


def test_timeline_index_compaction_and_undo_head():
    """Phase 4a：TimelineIndex 的压缩边界/undo_head 与展示投影同源。"""
    import copy

    from deeparche.core.context import ContextManager
    from deeparche.core.types import Part, Turn
    from deeparche.orch.transcript import DisplayProjector
    from deeparche.product.orch.revert import (
        TimelineIndex, undo_head)

    ctx = ContextManager("SYS")
    ctx.ensure_epoch("SYS", [])
    user_ids = []
    for i in range(6):
        ctx.add_user(f"u{i}")
        user_ids.append(str(ctx.turns[-1].event_id))
        ctx.add_assistant(Turn(role="assistant", parts=[Part(
            type="text", text=f"a{i}")]))
    ctx.apply_compaction({
        "summary": "SUM", "source": "model", "index": 1,
        "tail_start_id": user_ids[4], "pinned_ids": [], "prefix_ids": []})
    ctx.add_user("u6")
    ctx.add_assistant(Turn(role="assistant",
                           parts=[Part(type="text", text="a6")]))
    events = list(ctx.events)
    index = TimelineIndex.from_events(events)
    expected = [r for r in DisplayProjector.project(events) if r.visible]
    assert [(n.event_id, n.kind, n.role) for n in index.records()] == [
        (r.event_id, r.kind, r.role) for r in expected]
    # /revert 1 的 target = u6 前一条可见记录 = 压缩卡片（不是 a5）。
    target = index.turn_targets(1)[0]
    compaction = next(e for e in events if e.kind == "sys_compaction")
    assert target["target_event_id"] == compaction.event_id, target
    # 压缩卡片作为 target 时，seq 坐标 = 压缩事件 seq。
    assert target["target_seq"] == compaction.seq

    # undo_head 与 undo 的返回同源（剩余栈顶 target / 最早 branch head）。
    checkpoint = {"revert_stack": [
        {"schema": 2, "scope": "both", "target_event_id": "t1", "target_seq": 10,
         "branch_head_event_id": "h1", "branch_head_seq": 20},
        {"schema": 2, "scope": "both", "target_event_id": "t2", "target_seq": 11,
         "branch_head_event_id": "h2", "branch_head_seq": 21},
        {"schema": 2, "scope": "both", "target_event_id": "t3", "target_seq": 12,
         "branch_head_event_id": "h3", "branch_head_seq": 22},
    ]}
    for n in (1, 2, 3):
        expect = undo_head(checkpoint, n)
        live = copy.deepcopy(checkpoint)
        got = undo(live, FakeComponents(None), n)
        assert got[0] == expect[0], (n, got, expect)
    print("✅ TimelineIndex：压缩目标 + undo_head 与 undo 同源")


def test_revert_turns_files():
    """revert_turns：逐轮回退——文件恢复（回退到最近快照）+ 压栈（event_id/seq）。"""
    if shutil.which("git") is None:
        print("  [跳过] git 不可用")
        return
    work = tempfile.mkdtemp(prefix="rev_")
    repo = make_repo(work)
    base = repo.baseline()
    ctx, events = make_session(2)
    h1, h2 = head_event(events, 1), head_event(events, 2)
    checkpoint = {"baseline": base}
    comp = FakeComponents(repo)
    begin_turn_snapshot(checkpoint, comp, h1.seq)
    write(work, "out1.txt", "v1")
    record_turn_snapshot(checkpoint, comp, last_seq=h1.seq)   # 轮 1 delta
    begin_turn_snapshot(checkpoint, comp, h2.seq)
    write(work, "out2.txt", "v2")
    record_turn_snapshot(checkpoint, comp, last_seq=h2.seq)   # 轮 2 delta
    write(work, "out1.txt", "v1-changed")
    write(work, "out2.txt", "v2-changed")
    steps, all_files, final = revert_turns(events, checkpoint, comp, 1)
    assert len(steps) == 1 and all_files == ["out2.txt"], (steps, all_files)
    assert not os.path.exists(os.path.join(work, "out2.txt")), "out2 应回到轮 1 状态（删除）"
    assert read(work, "out1.txt") == "v1-changed", "out1 不在回退段（保持）"
    entry = checkpoint["revert_stack"][0]
    assert entry["target_event_id"] == h1.event_id, entry   # 轮 2 之前
    assert entry["branch_head_event_id"] == h2.event_id, entry
    assert (entry["target_seq"], entry["branch_head_seq"]) == (h1.seq, h2.seq), entry
    assert final == h1.event_id, final
    # 视图推进（生产由 /revert 追加 RevertEvent）→ 再回退 1 轮
    ctx.apply_revert(final)
    events2 = list(ctx.events)
    steps2, all_files2, final2 = revert_turns(events2, checkpoint, comp, 1)
    assert all_files2 == ["out1.txt"], all_files2
    assert not os.path.exists(os.path.join(work, "out1.txt")), "out1 应回到会话起点（删除）"
    assert len(checkpoint["revert_stack"]) == 2
    shutil.rmtree(work, ignore_errors=True)
    print("✅ revert_turns（event_id/seq 坐标/文件逐轮回退/压栈）")


def test_revert_after_compaction_uses_window_target():
    """Phase 3a：压缩后 /revert 1 的目标=压缩卡片；窗口摘要保留。"""
    from deeparche.core.context import (KIND_COMPACTION, ContextManager)
    from deeparche.core.types import Part, Turn

    ctx = ContextManager("SYS")
    for i in range(6):
        ctx.add_user(f"u{i}")
        ctx.add_assistant(Turn(role="assistant", parts=[
            Part(type="text", text=f"a{i}")]))
    u5 = next(t.event_id for t in ctx.turns if (t.text or "") == "u5")
    ctx.apply_compaction({
        "summary": "SUM", "source": "model", "index": 1,
        "tail_start_id": u5, "pinned_ids": [], "prefix_ids": [],
    })
    ctx.add_user("u6")
    ctx.add_assistant(Turn(role="assistant", parts=[
        Part(type="text", text="a6")]))
    events = list(ctx.events)
    steps = resolve_turn_targets(events, 1)
    target = steps[0]["target_event_id"]
    head = steps[0]["branch_head_event_id"]
    compaction_id = next(e.event_id for e in events
                         if e.kind == KIND_COMPACTION)
    assert target == compaction_id, (target, compaction_id)

    ctx.apply_revert(target)
    texts = [t.text or "" for t in ctx.turns]
    assert "SUM" in texts and "u6" not in texts, texts
    assert ctx.context_window is not None

    ctx.apply_revert(head)
    texts = [t.text or "" for t in ctx.turns]
    assert "SUM" in texts and "u6" in texts and "a6" in texts, texts
    assert ctx.context_window is not None
    print("✅ 压缩后 /revert 目标=压缩卡片；undo 回到窗口+新回合")


def test_revert_turns_no_snapshot():
    """0 兼容：无快照仓库 ⇒ 不做事件派生文件回退（files 为空，对话仍回退）。"""
    ctx, events = make_session(2)
    checkpoint = {}
    steps, all_files, final = revert_turns(events, checkpoint, FakeComponents(None), 1)
    assert len(steps) == 1
    assert steps[0].files == [], "不得从事件消息派生文件（无第二实现）"
    assert steps[0].hash is None            # 无 pre-revert（无 repo）
    assert checkpoint["revert_stack"][0]["target_event_id"] == head_event(events, 1).event_id
    print("✅ revert_turns 无快照：无事件派生 fallback；坐标仍为 event_id")


def test_snapshot_add_survives_index_lock_contention():
    """索引锁竞争 ⇒ **有界重试**；与锁无关的失败**不重试**；重试耗尽仍**可见失败**。

    为什么必须有（T4 复测实测 2026-10-10）：两个进程**同时**在同一 work_dir 启动时，
    各自在 `baseline()` 做全量 `git add` ⇒ 一方撞 `.git/index.lock`
    （`fatal: Unable to create '…/index.lock': File exists`）⇒ **整个启动崩**
    （RuntimeError）。而"多 agent / 多进程同 work_dir 协作"正是我们要支持的形态
    （跨 agent 审批、goal 状态共享都落在同一个 `.deeparche` 下）。
    """
    from deeparche.tests._test_bootstrap import scratch_path   # 单源落点（与 make_repo 同款）
    wd = scratch_path("chk_lock_")
    repo = SnapshotRepo(wd, data_dir=os.path.join(wd, ".snap"))
    repo.LOCK_RETRY_BASE_S = 0.0            # 测试不留真等（只验重试逻辑）

    calls: list = []
    lock_err = "fatal: Unable to create '…/index.lock': File exists."

    # ① 锁竞争数次后成功 ⇒ 重试收敛（返回成功，调用数 = 失败数 + 1）
    def _flaky(*args, **kw):
        calls.append(args)
        return (1, "", lock_err) if len(calls) < 3 else (0, "", "")

    repo._git = _flaky                                        # noqa: SLF001
    code, out, _ = repo._add_locked("add", "--", "a.txt")     # noqa: SLF001
    assert code == 0 and len(calls) == 3, (code, len(calls))

    # ② 与锁无关的失败 ⇒ **不重试**（原样可见，不把真因埋进重试里）
    calls.clear()

    def _other(*args, **kw):
        calls.append(args)
        return (1, "", "error: open(\"<path>\"): No such file or directory")

    repo._git = _other                                        # noqa: SLF001
    code2, _, err2 = repo._add_locked("add", "--", "b.txt")   # noqa: SLF001
    assert code2 == 1 and len(calls) == 1, (code2, len(calls))
    assert "No such file" in err2, err2

    # ③ 锁一直占着 ⇒ 重试到上限后**返回失败**（可见失败，不静默吞）
    calls.clear()

    def _always_lock(*args, **kw):
        calls.append(args)
        return (1, "", lock_err)

    repo._git = _always_lock                                  # noqa: SLF001
    code3, _, err3 = repo._add_locked("add", "--", "c.txt")   # noqa: SLF001
    assert code3 == 1 and len(calls) == repo.LOCK_RETRY_ATTEMPTS, (code3, len(calls))
    assert "index.lock" in err3, err3
    print("✅ 快照 add 锁竞争（有界重试收敛 / 非锁失败不重试 / 耗尽仍可见失败）")


def test_revert_checkpoint_and_undo():
    """revert_checkpoint + undo（event_id 坐标：文件恢复 / 回到 branch head / 空栈）。"""
    if shutil.which("git") is None:
        print("  [跳过] git 不可用")
        return
    work = tempfile.mkdtemp(prefix="rev_")
    repo = make_repo(work)
    base = repo.baseline()
    ctx, events = make_session(1)
    h1, u1 = head_event(events, 1), user_event(events, 1)
    checkpoint = {"baseline": base}
    comp = FakeComponents(repo)
    begin_turn_snapshot(checkpoint, comp, h1.seq)
    write(work, "out1.txt", "v1")
    record_turn_snapshot(checkpoint, comp, last_seq=h1.seq)
    checkpoint["points"] = [
        {"label": "cp1", "seq": h1.seq, "event_id": h1.event_id,
         "hash": repo.checkpoint("cp1")},
    ]
    write(work, "out1.txt", "v1-changed")
    step = revert_checkpoint(events, checkpoint, comp, "cp1")
    # 残轮（检查点落在 tool 事件）⇒ 回退到该轮之前 = 空视图
    assert step.target_event_id is None and step.hash is not None
    assert read(work, "out1.txt") == "v1", "检查点回退应恢复文件"
    write(work, "out1.txt", "v1-changed-again")
    head, restored = undo(checkpoint, comp, 1)
    assert head == h1.event_id, "undo 回到回退前的视图头（branch head）"
    assert "out1.txt" in restored, restored
    assert read(work, "out1.txt") == "v1-changed", "undo 应恢复到 pre-revert 状态"
    assert checkpoint["revert_stack"] == []
    head2, restored2 = undo(checkpoint, comp, 1)
    assert head2 is None and restored2 == [], (head2, restored2)
    shutil.rmtree(work, ignore_errors=True)
    print("✅ revert_checkpoint + undo（检查点/逐级恢复/回到 branch head/空栈）")


def test_finalize():
    """finalize：永久化 = 清栈 + 丢弃失效轮次快照（seq）；不截断任何消息。"""
    checkpoint = {
        "revert_stack": [{"target_seq": 6}, {"target_seq": 3}],
        "turns": [{"seq": 3, "hash": "T3"}, {"seq": 6, "hash": "T6"},
                  {"seq": 9, "hash": "T9"}],
    }
    assert finalize(checkpoint) is True
    assert checkpoint["revert_stack"] == [], "清栈"
    assert [t["seq"] for t in checkpoint["turns"]] == [3], \
        f"只保留 <= 最早回退点的快照: {checkpoint['turns']}"
    assert finalize({}) is False, "无栈 → False（无需永久化）"
    print("✅ finalize（清栈/seq 失效快照清理/无栈 False）")


def test_diff_stat_structured_projection():
    """W-UI9 结果层（2026-09-29）：`SnapshotRepo.diff_stat` = `/diff` 的结构化投影。

    覆盖：A/M/D 状态 · 增删行数 · 二进制（None）· 路径排序确定性 ·
    与 `diff_files` **同一文件集合**（防"两条路径"分叉）·
    `diff_text(path=...)` 单文件过滤与全量共用同一实现。
    """
    with tempfile.TemporaryDirectory() as d:
        repo = make_repo(d)
        if not repo.available:
            print("⚠️ 无 git——跳过 diff_stat（降级路径由其它套件覆盖）")
            return
        write(d, "keep.txt", "a\nb\n")
        write(d, "gone.txt", "z\n")
        base = repo.baseline()
        write(d, "keep.txt", "a\nB\nc\n")           # M：+2 −1
        os.remove(os.path.join(d, "gone.txt"))      # D
        write(d, "added.txt", "x\n")                # A：+1 −0
        with open(os.path.join(d, "blob.bin"), "wb") as fh:
            fh.write(bytes([0, 1, 2, 3, 0, 255]))   # A：二进制（行数 None）

        # 缺省 = 严格镜像 diff_files（已跟踪面；revert 等路径零影响）
        tracked = repo.diff_stat(base)
        assert sorted(it["path"] for it in tracked) == sorted(repo.diff_files(base)), \
            (sorted(it["path"] for it in tracked), repo.diff_files(base))
        assert {it["path"] for it in tracked} == {"keep.txt", "gone.txt"}
        by0 = {it["path"]: it for it in tracked}
        assert by0["keep.txt"]["status"] == "M"
        assert (by0["keep.txt"]["added"], by0["keep.txt"]["removed"]) == (2, 1)
        assert by0["gone.txt"]["status"] == "D"

        # W-UI9：未跟踪**新文件**（A）——两信封同义（/diff 与 /api/changes）
        items = repo.diff_stat(base, include_untracked=True)
        by = {it["path"]: it for it in items}
        assert set(by) == {"keep.txt", "gone.txt", "added.txt", "blob.bin"}, set(by)
        assert [it["path"] for it in items] == sorted(by), "路径排序须确定"
        assert by["added.txt"]["status"] == "A" and by["added.txt"]["added"] == 1
        assert by["blob.bin"]["status"] == "A"
        assert by["blob.bin"]["added"] is None, "二进制行数须为 None（不伪造）"
        assert repo.untracked_files() == ["added.txt", "blob.bin"]

        one = repo.diff_text(base, path="added.txt", include_untracked=True)
        assert "added.txt" in one and "+x" in one, one
        assert "keep.txt" not in one, "单文件 diff 不得夹带其他文件"
        whole = repo.diff_text(base, include_untracked=True)
        assert "keep.txt" in whole and "added.txt" in whole, whole[:200]
        assert "new file mode" in whole, "新文件须以新增块呈现"
        print("✅ diff_stat（结构化投影：A/M/D · 增删行 · 二进制 · 新文件 · 单文件同源）")


def test_untracked_encoding_policy():
    """P4（PLAN-371）：未跟踪文件 diff 走 `file_io` 编码策略（不 replace）。

    覆盖：
    - 配置 GBK：未跟踪 GBK 文件 diff 含中文，且无 U+FFFD；
    - 未配置 GBK：unknown encoding 可见，不伪造内容；
    - 二进制：保持既有 `Binary file (content not shown)` 文案；
    - `diff_stat` 与 `diff_text` 同源（binary/unknown 增删行 = None）。
    """
    with tempfile.TemporaryDirectory() as d:
        repo = make_repo(d)
        if not repo.available:
            print("⚠️ 无 git——跳过未跟踪编码策略")
            return
        base = repo.baseline()
        with open(os.path.join(d, "gbk.txt"), "wb") as fh:
            fh.write("中文\n第二行\n".encode("gbk"))
        with open(os.path.join(d, "blob.bin"), "wb") as fh:
            fh.write(bytes([0, 1, 2, 0, 255]))

        unknown = repo.diff_text(base, path="gbk.txt", include_untracked=True)
        assert "unknown encoding" in unknown, unknown
        assert "Binary file" in unknown, unknown
        assert "\ufffd" not in unknown, "未配置编码不得以替换字符伪造内容"
        assert "中文" not in unknown, "未配置编码不得展示解码内容"

        binary = repo.diff_text(base, path="blob.bin", include_untracked=True)
        assert "Binary file (content not shown)" in binary, binary
        assert "unknown encoding" not in binary, "binary 与 unknown 必须可区分"

        stat = {it["path"]: it
                for it in repo.diff_stat(base, include_untracked=True)}
        assert stat["gbk.txt"]["added"] is None, "unknown 行数须为 None（不伪造）"
        assert stat["blob.bin"]["added"] is None, "二进制行数须为 None"

    with tempfile.TemporaryDirectory() as d:
        repo = SnapshotRepo(d, data_dir=os.path.join(d, ".snap"),
                            text_encodings=("gbk",))
        if not repo.available:
            print("⚠️ 无 git——跳过未跟踪 GBK 解码")
            return
        base = repo.baseline()
        with open(os.path.join(d, "gbk.txt"), "wb") as fh:
            fh.write("中文\n第二行\n".encode("gbk"))

        patch = repo.diff_text(base, path="gbk.txt", include_untracked=True)
        assert "+中文" in patch and "+第二行" in patch, patch
        assert "\ufffd" not in patch, "配置 GBK 后不得出现替换字符"
        items = repo.diff_stat(base, include_untracked=True)
        assert len(items) == 1 and items[0]["added"] == 2, items
        print("✅ 未跟踪编码策略（GBK 可读 / unknown 可见 / binary 兼容）")


def test_stage_all_survives_argv_limit():
    """W-UI9（2026-09-29）：大工作树也要**完整**入快照（argv 上限回归）。

    缺陷：`git add -- <全部路径>` 在路径总量超 Windows 命令行上限（32,767）
    时抛 `FileNotFoundError [WinError 206]`，被 `_git` 吞成失败码，
    `_stage_all` 又不查返回值 → **索引为空 → 基线是空提交** →
    `/diff` 与 `/api/changes` 把全部文件当"新增"（实测 568 条路径 34,435 字节）。

    修法：pathspec 经 stdin（`--pathspec-from-file=- --pathspec-file-nul`）
    + 分批 argv 回退 + **失败即抛**（不再静默出空快照）。
    """
    with tempfile.TemporaryDirectory() as d:
        repo = make_repo(d)
        if not repo.available:
            print("⚠️ 无 git——跳过 argv 上限回归")
            return
        # 2026-10-09 修正（用例的环境敏感点）：原用 90+90 字符目录 × 320 文件——
        # 相对路径 189 字符，叠加临时根后**超过 Windows MAX_PATH(260)** ⇒ git 报
        # `error: open("<path>")`（rc=128），于是本用例的成败取决于"临时根够不够短"，
        # 与被测目标（argv 上限）无关。现改为 **40+40 字符 × 400 文件**：
        # 相对路径 ≈89 字符 ⇒ 绝对路径 ≈ <MAX_PATH ✓；
        # argv ≈ 400×90 = 36,000 > 32,767 ✓
        # —— 既保留"argv 必须超限"的意图，又消除 MAX_PATH 干扰。
        long_dir = "x" * 40
        n_files = 400
        for i in range(n_files):
            write(d, f"{long_dir}/{long_dir}_{i:03d}.txt", "1\n")
        base = repo.baseline()
        assert base, "基线须成功"
        code, out, _ = repo._git("ls-tree", "-r", "--name-only", base)
        assert code == 0
        n = len([ln for ln in out.splitlines() if ln.strip()])
        assert n == n_files, f"基线应含全部文件，实际 {n}"
        assert repo.diff_stat(base) == [], "基线后应无变更"
        print(f"✅ _stage_all（大工作树 argv 上限回归：{n_files} 文件完整入快照）")


def test_stage_all_skips_gitignored_paths():
    """2026-09-29（0.29.2 修复）：忽略文件不入快照，且**不再让快照整体失败**。

    缺陷：`_stage_all` 把工作区扫描到的**全部**文件当显式 pathspec 传给
    `git add`——其中被 `.gitignore` 忽略的路径会让 git **整体拒绝**
    （"The following paths are ignored by one of your .gitignore files"）。
    0.29.1 起"失败即抛"后，在真实项目目录（含 `.env`/`.tmp`/`.idea`）**装配即崩**
    （实测：CLI 在仓库根 `--task` 直接 RuntimeError: 快照暂存失败（160893 文件））。

    修法：先 `git check-ignore --stdin -z` 过滤（单次批量；判定不可用则保守全留）
    ——与 `untracked_files()`（`--exclude-standard`）语义一致。
    """
    with tempfile.TemporaryDirectory() as d:
        repo = make_repo(d)
        if not repo.available:
            print("⚠️ 无 git——跳过忽略路径回归")
            return
        write(d, ".gitignore", "ignored.txt\n.env\nbuild/\n")
        write(d, "kept.txt", "keep\n")
        write(d, "ignored.txt", "secret\n")
        write(d, ".env", "API_KEY=xxx\n")
        write(d, "build/out.bin", "junk\n")
        base = repo.baseline()                      # 修复前：这里会抛 RuntimeError
        assert base, "基线须成功（忽略文件不得让快照失败）"
        code, out, _ = repo._git("ls-tree", "-r", "--name-only", base)
        assert code == 0
        staged = {ln.strip() for ln in out.splitlines() if ln.strip()}
        assert "kept.txt" in staged, staged
        assert ".gitignore" in staged, staged
        for hidden in ("ignored.txt", ".env", "build/out.bin"):
            assert hidden not in staged, f"忽略文件不应入快照: {hidden}（{staged}）"
        assert repo.diff_stat(base) == [], "基线后应无变更"
        # 改动被忽略文件 → 依然不产生快照变更（与 untracked_files 语义一致）
        write(d, "ignored.txt", "secret2\n")
        assert repo.diff_stat(base) == [], "忽略文件的改动不应出现在变更里"
        print("✅ 忽略路径回归（.env/.gitignore/build 不入快照且不阻断装配）")


def test_revert_keeps_never_snapshotted_files():
    """2026-10-15 护栏：`/revert` 不得删除"**从未进入过任何快照**"的文件。

    缺陷路径（两条一合）：`revert()` 对"快照中不存在"的路径**执行删除**
    （恢复"当时不存在"状态）；而 `_segment_files` 在轮次快照无记录时会 fallback
    到 `extract_changed_files`（= agent 写过的文件）。⇒ agent 写过、但被快照策略
    排除（大小上限 / 忽略规则 / 目录排除）的文件会被**直接删掉** ⇒ 数据丢失
    （用户 2026-10-15 明确要求避免："没有快照包含导致数据丢失"）。

    护栏判据（`SnapshotRepo._never_snapshotted`）：只删"曾在快照中、目标快照里
    没有"的（真的"当时不存在"）；**从未进过任何快照**的保留现状并计入
    `RevertResult.skipped`（可见报告，不静默）。
    """
    with tempfile.TemporaryDirectory() as d:
        repo = make_repo(d)
        if not repo.available:
            print("⚠️ 无 git——跳过护栏回归")
            return
        write(d, "a.txt", "a\n")
        base = repo.baseline()
        # 被内置排除集排除的文件（node_modules/）+ 一个正常文件
        write(d, "node_modules/pkg/x.js", "x\n")
        write(d, "b.txt", "b\n")
        assert repo.checkpoint("turn-1")
        # 再建一个**从未入过任何快照**的被排除文件
        write(d, "node_modules/pkg/y.js", "y\n")

        res = repo.revert(base, ["node_modules/pkg/x.js",
                                 "node_modules/pkg/y.js", "b.txt"])
        for rel in ("node_modules/pkg/x.js", "node_modules/pkg/y.js"):
            assert os.path.exists(os.path.join(d, rel)), \
                f"被快照策略排除的文件不得被删除（那是数据丢失）: {rel}"
        assert sorted(res.skipped) == ["node_modules/pkg/x.js",
                                       "node_modules/pkg/y.js"], res.skipped
        # b.txt 曾在 turn-1 快照里、基线里没有 ⇒ 真的"当时不存在" ⇒ 删除是对的
        assert not os.path.exists(os.path.join(d, "b.txt")), \
            "曾在快照中的文件应被删除（恢复'当时不存在'）"
        assert res.deleted == ["b.txt"], res.deleted
        print("✅ revert 护栏（不删从未入过快照的文件；保留现状并可见报告）")


def test_revert_batched_git_oracle_and_process_count():
    """OUT-000726：批量 revert 与旧逐文件实现 oracle 等价 + git 子进程数显著减少。

    覆盖：大量文件、修改/未修改、新增删除、重命名、已存在缺失、从未快照
    （未跟踪/策略排除/不存在）、空格/中文/方括号路径、工作区外相对/绝对
    路径、重复路径；输出四桶（顺序/重复）与工作树字节状态逐项对照旧实现。
    """
    if shutil.which("git") is None:
        print("  [跳过] git 不可用")
        return

    roots: list[str] = []

    def build(prefix: str):
        root = tempfile.mkdtemp(prefix=prefix)
        roots.append(root)
        ws = os.path.join(root, "ws")
        os.makedirs(ws)
        repo = make_repo(ws)
        base_content = {
            "keep 1.txt": "base-keep\n",
            "中文 文件.txt": "base-中文\n",
            "dir/nested file.py": "base-nested\n",
            "br[1].txt": "base-br\n",
            "hold.txt": "base-hold\n",
            "old name.txt": "base-old\n",
        }
        for i in range(7):
            base_content[f"src/f{i:02d}.txt"] = f"base-{i}\n"
        for rel, text in base_content.items():
            write(ws, rel, text)
        base = repo.baseline()
        # cp1 捕获：修改 / 新增 / 重命名（旧名删除 + 新名新增）
        for rel in ("keep 1.txt", "中文 文件.txt",
                    "dir/nested file.py", "br[1].txt"):
            write(ws, rel, f"cp-{rel}\n")
        for i in range(7):
            write(ws, f"src/f{i:02d}.txt", f"cp-{i}\n")
        os.remove(os.path.join(ws, "old name.txt"))
        write(ws, "新 name.txt", "cp-new-name\n")
        write(ws, "new 中文.txt", "cp-new\n")
        write(ws, "gone later.txt", "cp-gone\n")
        cp = repo.checkpoint("cp1")
        assert cp and cp != base
        # cp1 之后的工作树脏状态（revert 目标 = base）
        for rel in ("keep 1.txt", "中文 文件.txt",
                    "dir/nested file.py", "br[1].txt"):
            write(ws, rel, f"dirty-{rel}\n")
        write(ws, "新 name.txt", "dirty-new-name\n")
        os.remove(os.path.join(ws, "hold.txt"))
        os.remove(os.path.join(ws, "gone later.txt"))
        write(ws, "untracked 文件.txt", "untracked\n")
        write(ws, "node_modules/pkg/excluded.js", "excluded\n")
        outside_rel = "../escape 中文.txt"
        outside_abs = os.path.join(root, "abs escape.txt")
        with open(os.path.join(root, "escape 中文.txt"), "w",
                  encoding="utf-8") as fh:
            fh.write("outside-rel\n")
        with open(outside_abs, "w", encoding="utf-8") as fh:
            fh.write("outside-abs\n")
        files = [
            "keep 1.txt", "中文 文件.txt", "dir/nested file.py",
            "br[1].txt", "hold.txt", "old name.txt", "新 name.txt",
            "new 中文.txt", "gone later.txt", "untracked 文件.txt",
            "node_modules/pkg/excluded.js", "never ghost.txt",
            outside_rel, outside_abs, "keep 1.txt",
        ] + [f"src/f{i:02d}.txt" for i in range(7)]
        return root, ws, repo, base, files, outside_rel, outside_abs

    try:
        root_old, ws_old, repo_old, base_old, files_old, rel_old, abs_old = \
            build("revold_")
        root_new, ws_new, repo_new, base_new, files_new, rel_new, abs_new = \
            build("revnew_")
        assert base_old and base_new

        old_cmds: list[str] = []
        orig_old = repo_old._git

        def spy_old(*args, **kw):
            old_cmds.append(args[0] if args else "")
            return orig_old(*args, **kw)

        repo_old._git = spy_old
        res_old = _old_revert_oracle(repo_old, base_old, files_old)

        new_cmds: list[str] = []
        orig_new = repo_new._git

        def spy_new(*args, **kw):
            new_cmds.append(args[0] if args else "")
            return orig_new(*args, **kw)

        repo_new._git = spy_new
        res_new = repo_new.revert(base_new, files_new)

        def norm(res: RevertResult, root: str) -> dict[str, list[str]]:
            got = _result_buckets(res)
            return {k: [x.replace(root, "<ROOT>") for x in v]
                    for k, v in got.items()}

        assert norm(res_new, root_new) == norm(res_old, root_old), (
            norm(res_new, root_new), norm(res_old, root_old))
        assert _worktree_state(ws_new) == _worktree_state(ws_old), \
            "批量 revert 与旧实现工作树结果必须逐字节一致"
        assert read(ws_new, "keep 1.txt") == "base-keep\n"
        assert read(ws_new, "中文 文件.txt") == "base-中文\n"
        assert read(ws_new, "old name.txt") == "base-old\n"
        assert read(ws_new, "hold.txt") == "base-hold\n"
        assert read(ws_new, "untracked 文件.txt") == "untracked\n"
        assert read(ws_new, "node_modules/pkg/excluded.js") == "excluded\n"
        assert not os.path.exists(os.path.join(ws_new, "新 name.txt"))
        assert not os.path.exists(os.path.join(ws_new, "new 中文.txt"))
        assert res_new.restored.count("keep 1.txt") == 2, res_new.restored
        assert {"新 name.txt", "new 中文.txt"} <= set(res_new.deleted)
        assert {"untracked 文件.txt", "node_modules/pkg/excluded.js",
                "never ghost.txt"} <= set(res_new.skipped)
        assert rel_new in res_new.failed and abs_new in res_new.failed
        for root in (root_old, root_new):
            with open(os.path.join(root, "escape 中文.txt"), encoding="utf-8") as fh:
                assert fh.read() == "outside-rel\n"
            with open(os.path.join(root, "abs escape.txt"), encoding="utf-8") as fh:
                assert fh.read() == "outside-abs\n"

        valid_count = 20
        assert len(old_cmds) == 2 * valid_count, len(old_cmds)
        assert new_cmds.count("ls-tree") == 1, new_cmds
        assert new_cmds.count("log") == 1, new_cmds
        assert new_cmds.count("rev-list") == 0, new_cmds
        assert len(new_cmds) <= 5, new_cmds
        assert len(old_cmds) > len(new_cmds) * 5, (old_cmds, new_cmds)
        print(f"✅ revert 批量化 oracle（{valid_count} 有效文件："
              f"旧 {len(old_cmds)} git 进程 → 新 {len(new_cmds)}；结果/顺序/字节一致）")
    finally:
        for root in roots:
            shutil.rmtree(root, ignore_errors=True)


def test_revert_batch_failure_semantics():
    """OUT-000726 失败注入：批量 ls-tree / checkout / history 失败语义与旧实现一致。

    - 批量 ls-tree 失败（含真实坏 hash）⇒ 全部 failed、不删不改；
    - 批量 checkout 失败 ⇒ 逐路径回退精确定位（好文件 restored / 坏文件 failed）；
    - 批量 log 失败 ⇒ 逐路径 rev-list 回退，护栏结果不变；
    - log + rev-list 均失败 ⇒ 保守按“从未入过快照”跳过（不删）；
    - 空 files ⇒ 零 git 进程。
    """
    if shutil.which("git") is None:
        print("  [跳过] git 不可用")
        return

    # A. 批量 ls-tree 失败 / 真实坏 hash：全部 failed，工作树不动
    work = tempfile.mkdtemp(prefix="revfail_")
    try:
        repo = make_repo(work)
        write(work, "a.txt", "base\n")
        base = repo.baseline()
        write(work, "a.txt", "dirty\n")
        calls: list[tuple] = []
        orig = repo._git

        def spy_tree(*args, **kw):
            calls.append(args)
            if args and args[0] == "ls-tree":
                return 1, "", "fatal: injected ls-tree failure"
            return orig(*args, **kw)

        repo._git = spy_tree
        res = repo.revert(base, ["a.txt", "../outside.txt"])
        assert _result_buckets(res) == {
            "restored": [], "deleted": [], "skipped": [],
            "failed": ["a.txt", "../outside.txt"]}, _result_buckets(res)
        assert read(work, "a.txt") == "dirty\n"
        assert [a[0] for a in calls].count("ls-tree") == 1

        repo._git = orig
        bad = repo.revert("not-a-valid-snapshot-hash",
                          ["a.txt", "../outside.txt"])
        assert bad.failed == ["a.txt", "../outside.txt"], bad.failed
        assert read(work, "a.txt") == "dirty\n"
    finally:
        shutil.rmtree(work, ignore_errors=True)

    # B. 批量 checkout 失败 → 逐路径回退，精确归属 restored/failed
    work2 = tempfile.mkdtemp(prefix="revfail2_")
    try:
        repo2 = make_repo(work2)
        for name in ("a.txt", "b.txt", "c.txt"):
            write(work2, name, f"base-{name}\n")
        base2 = repo2.baseline()
        for name in ("a.txt", "b.txt", "c.txt"):
            write(work2, name, f"dirty-{name}\n")
        calls2: list[tuple] = []
        orig2 = repo2._git

        def spy_checkout(*args, **kw):
            calls2.append(args)
            if args and args[0] == "checkout":
                paths = args[3:]
                if len(paths) > 1 and "b.txt" in paths:
                    return 1, "", "error: injected batch checkout failure"
                if paths == ("b.txt",):
                    return 1, "", "error: injected single checkout failure"
            return orig2(*args, **kw)

        repo2._git = spy_checkout
        res2 = repo2.revert(base2, ["c.txt", "b.txt", "a.txt"])
        assert res2.restored == ["c.txt", "a.txt"], res2.restored
        assert res2.failed == ["b.txt"], res2.failed
        assert read(work2, "c.txt") == "base-c.txt\n"
        assert read(work2, "a.txt") == "base-a.txt\n"
        assert read(work2, "b.txt") == "dirty-b.txt\n"
        checkout_calls = [a for a in calls2 if a and a[0] == "checkout"]
        assert len(checkout_calls) == 4, checkout_calls
        assert len(checkout_calls[0][3:]) == 3, checkout_calls[0]
    finally:
        shutil.rmtree(work2, ignore_errors=True)

    # C. 批量 log 失败 → rev-list 回退；结果与正常护栏一致
    work3 = tempfile.mkdtemp(prefix="revfail3_")
    try:
        repo3 = make_repo(work3)
        write(work3, "keep.txt", "keep\n")
        base3 = repo3.baseline()
        write(work3, "added.txt", "added\n")
        repo3.checkpoint("cp1")
        write(work3, "untracked.txt", "untracked\n")
        calls3: list[tuple] = []
        orig3 = repo3._git

        def spy_log(*args, **kw):
            calls3.append(args)
            if args and args[0] == "log":
                return 1, "", "fatal: injected log failure"
            return orig3(*args, **kw)

        repo3._git = spy_log
        res3 = repo3.revert(base3, ["added.txt", "untracked.txt"])
        assert res3.deleted == ["added.txt"], res3.deleted
        assert res3.skipped == ["untracked.txt"], res3.skipped
        assert not os.path.exists(os.path.join(work3, "added.txt"))
        assert read(work3, "untracked.txt") == "untracked\n"
        cmds3 = [a[0] for a in calls3]
        assert cmds3.count("log") == 1 and cmds3.count("rev-list") == 2, cmds3
    finally:
        shutil.rmtree(work3, ignore_errors=True)

    # D. log + rev-list 均失败 → 保守跳过（不删）；空 files 零 git
    work4 = tempfile.mkdtemp(prefix="revfail4_")
    try:
        repo4 = make_repo(work4)
        write(work4, "keep.txt", "keep\n")
        base4 = repo4.baseline()
        write(work4, "added.txt", "added\n")
        repo4.checkpoint("cp1")
        write(work4, "untracked.txt", "untracked\n")
        calls4: list[tuple] = []
        orig4 = repo4._git

        def spy_hist(*args, **kw):
            calls4.append(args)
            if args and args[0] in ("log", "rev-list"):
                return 1, "", "fatal: injected history failure"
            return orig4(*args, **kw)

        repo4._git = spy_hist
        res4 = repo4.revert(base4, ["added.txt", "untracked.txt"])
        assert res4.deleted == [], res4.deleted
        assert res4.skipped == ["added.txt", "untracked.txt"], res4.skipped
        assert read(work4, "added.txt") == "added\n"
        assert read(work4, "untracked.txt") == "untracked\n"
        cmds4 = [a[0] for a in calls4]
        assert cmds4.count("log") == 1 and cmds4.count("rev-list") == 2, cmds4
        assert repo4._never_snapshotted("any.txt") is True

        repo4._git = orig4
        calls5: list[tuple] = []

        def spy_empty(*args, **kw):
            calls5.append(args)
            return orig4(*args, **kw)

        repo4._git = spy_empty
        empty = repo4.revert(base4, [])
        assert _result_buckets(empty) == {
            "restored": [], "deleted": [], "skipped": [], "failed": []}
        assert calls5 == [], calls5
    finally:
        shutil.rmtree(work4, ignore_errors=True)
    print("✅ revert 批量失败注入（ls-tree/坏 hash 全 failed；checkout 回退精确归属；"
          "log 回退 rev-list；双失败保守跳过；空 files 零 git）")


def test_revert_closeout_path_and_guard_residuals():
    """OUT-000727 收尾：目录路径/glob 元字符护栏/目录不误删与失败可见。"""
    if shutil.which("git") is None:
        print("  [跳过] git 不可用")
        return
    with tempfile.TemporaryDirectory() as d:
        repo = make_repo(d)
        if not repo.available:
            print("⚠️ 无 git——跳过收尾护栏回归")
            return
        write(d, "glob1.txt", "base-glob\n")
        write(d, "dir/sub/a.txt", "base-a\n")
        write(d, "dir/sub/b.txt", "base-b\n")
        base = repo.baseline()
        assert base, "基线创建失败"
        # 目录路径（文件前缀）：恢复目录下文件，保持既有目录语义
        write(d, "dir/sub/a.txt", "dirty-a\n")
        write(d, "dir/sub/b.txt", "dirty-b\n")
        res_dir = repo.revert(base, ["dir/sub"])
        assert res_dir.restored == ["dir/sub"], res_dir
        assert read(d, "dir/sub/a.txt") == "base-a\n"
        assert read(d, "dir/sub/b.txt") == "base-b\n"
        # 目录路径被快照删除分支命中时：不得递归误删，必须 failed 可见
        write(d, "newdir/f.txt", "new\n")
        assert repo.checkpoint("cp-dir")
        res_del_dir = repo.revert(base, ["newdir"])
        assert res_del_dir.deleted == [], res_del_dir
        assert res_del_dir.failed == ["newdir"], res_del_dir
        assert read(d, "newdir/f.txt") == "new\n"
        # glob 元字符 untracked 路径恰好匹配历史文件：保守 skipped 不删
        write(d, "glob[1].txt", "untracked-glob\n")
        res_glob = repo.revert(base, ["glob[1].txt"])
        assert res_glob.deleted == [], res_glob
        assert res_glob.skipped == ["glob[1].txt"], res_glob
        assert read(d, "glob[1].txt") == "untracked-glob\n"
        print("✅ revert 收尾：目录路径 restore/目录不误删 + glob 元字符跳过护栏")


def test_diff_git_batching_constant_process_count():
    """OUT-000726：diff_files/diff_stat/diff_text 批量化 git diff（与文件数无关）。"""
    if shutil.which("git") is None:
        print("  [跳过] git 不可用")
        return
    with tempfile.TemporaryDirectory() as d:
        repo = make_repo(d)
        for i in range(30):
            write(d, f"f{i:02d}.txt", f"base-{i}\n")
        base = repo.baseline()
        assert base
        for i in range(10):
            write(d, f"f{i:02d}.txt", f"changed-{i}\n")
        os.remove(os.path.join(d, "f10.txt"))
        for i in range(30, 35):
            write(d, f"f{i:02d}.txt", f"new-{i}\n")
        cmds: list[str] = []
        orig = repo._git

        def spy(*args, **kw):
            cmds.append(args[0] if args else "")
            return orig(*args, **kw)

        repo._git = spy
        files = repo.diff_files(base)
        assert cmds == ["diff"], cmds
        assert "f00.txt" in files and "f10.txt" in files, files
        cmds.clear()
        stat = repo.diff_stat(base, include_untracked=True)
        assert cmds == ["diff", "diff", "ls-files"], cmds
        stat_paths = {it["path"] for it in stat}
        assert {"f00.txt", "f10.txt", "f30.txt"} <= stat_paths, stat_paths
        cmds.clear()
        one = repo.diff_text(base, path="f00.txt")
        assert cmds == ["diff"], cmds
        assert "+changed-0" in one, one
        cmds.clear()
        whole = repo.diff_text(base, include_untracked=True)
        assert cmds == ["diff", "ls-files"], cmds
        assert "f30.txt" in whole and "f00.txt" in whole, whole[:200]
        print("✅ diff 批量化（30 文件：diff_files 1 / diff_stat 3 / "
              "diff_text 1 / +untracked 2 个 git 进程；无逐文件）")


# ============================================================
# 运行
# ============================================================

def test_revert_scope_three_modes():
    """三档 `scope`：both / context-only / files-only（event_id/seq 坐标）。

    - `both`：文件回滚 + 条目 target = 回退点；
    - `context-only`：**不碰文件**（hash=None）⇒ undo 只恢复对话；
    - `files-only`：文件回滚照做，条目记**当前视图头** ⇒ 对话不变、undo 不动视图。
    """
    if shutil.which("git") is None:
        print("  [跳过] git 不可用")
        return
    from deeparche.product.orch.revert import finalize

    def scenario():
        work = tempfile.mkdtemp(prefix="revscope_")
        repo = make_repo(work)
        ctx, events = make_session(1)
        h1 = head_event(events, 1)
        checkpoint = {"baseline": repo.baseline()}
        comp = FakeComponents(repo)
        begin_turn_snapshot(checkpoint, comp, h1.seq)
        write(work, "out1.txt", "v1")
        record_turn_snapshot(checkpoint, comp, last_seq=h1.seq)
        write(work, "out1.txt", "changed")
        return work, repo, ctx, events, checkpoint, comp, h1

    # ① both —— 文件回滚 + target = 回退点
    work, repo, ctx, events, cp, comp, h1 = scenario()
    steps, all_files, final = revert_turns(events, cp, comp, 1)
    assert all_files == ["out1.txt"], all_files
    assert not os.path.exists(os.path.join(work, "out1.txt")), "both：文件应回滚"
    entry = cp["revert_stack"][-1]
    assert entry["target_event_id"] is None, "单轮会话：target = 空视图"
    assert entry["branch_head_event_id"] == h1.event_id
    assert entry["hash"], "both：条目带 pre-revert 快照"
    assert entry["messages"] > 0, "both：条目记录丢弃的可见消息数"
    assert final is None
    shutil.rmtree(work, ignore_errors=True)

    # ② context-only —— **文件一个不动**
    work, repo, ctx, events, cp, comp, h1 = scenario()
    steps, all_files, final = revert_turns(events, cp, comp, 1, scope="context-only")
    assert all_files == ["out1.txt"], "context-only：files 仍照常记录（供如实陈述）"
    assert read(work, "out1.txt") == "changed", "context-only：工作区保持现状"
    entry = cp["revert_stack"][-1]
    assert entry["hash"] is None and entry["target_event_id"] is None
    assert entry["messages"] > 0, "context-only：条目记录对话回退消息数"
    shutil.rmtree(work, ignore_errors=True)

    # ③ files-only —— **对话不动**（条目记当前视图头）
    work, repo, ctx, events, cp, comp, h1 = scenario()
    steps, all_files, final = revert_turns(events, cp, comp, 1, scope="files-only")
    assert all_files == ["out1.txt"], all_files
    assert not os.path.exists(os.path.join(work, "out1.txt")), "files-only：文件应回滚"
    entry = cp["revert_stack"][-1]
    assert entry["hash"], "files-only：带 pre-revert 快照（undo 能恢复文件）"
    assert entry["target_event_id"] == h1.event_id, "files-only：target = 当前视图头"
    assert entry["target_event_id"] == entry["branch_head_event_id"]
    assert entry["messages"] == 0, "files-only 不改上下文 ⇒ messages 恒 0"
    assert final is None, "files-only：无对话回退目标"
    assert finalize(cp) is True, "栈非空 ⇒ 永久化"
    shutil.rmtree(work, ignore_errors=True)

    print("✅ 三档 scope（both / context-only 文件不动 / files-only 对话不动）")


def test_revert_undo_across_scopes():
    """`/revert undo` 在三档 + 交错序列下都正确——每步断言「文件状态」+「事件视图头」。

    T4：视图 = `RevertEvent` 分支（`apply_revert(head)`）——测试与生产同路径。
    """
    if shutil.which("git") is None:
        print("  [跳过] git 不可用")
        return

    def scenario():
        """3 轮会话：轮 i 写 out{i}.txt；快照锚点 = 每轮 tool 事件 seq。"""
        work = tempfile.mkdtemp(prefix="revundo_")
        repo = make_repo(work)
        ctx, events = make_session(3)
        checkpoint = {"baseline": repo.baseline()}
        comp = FakeComponents(repo)
        for i in (1, 2, 3):
            begin_turn_snapshot(checkpoint, comp, head_event(events, i).seq)
            write(work, f"out{i}.txt", f"v{i}")
            record_turn_snapshot(checkpoint, comp,
                                 last_seq=head_event(events, i).seq)
        for i in (1, 2, 3):
            write(work, f"out{i}.txt", "changed")
        return work, repo, ctx, events, checkpoint, comp

    def state(work):
        return [read(work, f"out{i}.txt") if os.path.exists(
            os.path.join(work, f"out{i}.txt")) else None for i in (1, 2, 3)]

    CHANGED = ["changed"] * 3

    # ① both → undo：文件与视图**都**回来
    work, repo, ctx, events, cp, comp = scenario()
    assert state(work) == CHANGED
    _steps, _files, final = revert_turns(events, cp, comp, 1)
    ctx.apply_revert(final)
    events = list(ctx.events)
    assert state(work) == ["changed", "changed", None], "both：out3 应被回退（删除）"
    assert visible_users(events) == 2, "both：视图应只剩 2 轮"
    head, restored = undo(cp, comp, 1)
    ctx.apply_revert(head)
    events = list(ctx.events)
    assert state(work) == CHANGED, f"undo(both)：文件应全恢复，实际 {state(work)}"
    assert restored == ["out3.txt"] and visible_users(events) == 3
    shutil.rmtree(work, ignore_errors=True)

    # ② context-only → undo：文件**全程不动**，视图来回
    work, repo, ctx, events, cp, comp = scenario()
    _s, _f, final = revert_turns(events, cp, comp, 1, scope="context-only")
    ctx.apply_revert(final)
    events = list(ctx.events)
    assert state(work) == CHANGED, "context-only：文件必须保持现状"
    assert visible_users(events) == 2
    head, restored = undo(cp, comp, 1)
    ctx.apply_revert(head)
    events = list(ctx.events)
    assert state(work) == CHANGED and visible_users(events) == 3
    assert restored == [], restored
    shutil.rmtree(work, ignore_errors=True)

    # ③ files-only → undo：视图**全程不动**，文件来回
    work, repo, ctx, events, cp, comp = scenario()
    _s, _f, final = revert_turns(events, cp, comp, 1, scope="files-only")
    assert final is None and visible_users(events) == 3, "files-only：视图不得变"
    assert state(work) == ["changed", "changed", None], "files-only：out3 应回滚"
    head, restored = undo(cp, comp, 1)
    ctx.apply_revert(head)
    events = list(ctx.events)
    assert state(work) == CHANGED and visible_users(events) == 3
    assert restored == ["out3.txt"], restored
    shutil.rmtree(work, ignore_errors=True)

    # ④ 交错：both → context-only → files-only，再**逐层** undo
    work, repo, ctx, events, cp, comp = scenario()
    _s, _f, final = revert_turns(events, cp, comp, 1)
    ctx.apply_revert(final); events = list(ctx.events)
    assert (visible_users(events), state(work)) == (2, ["changed", "changed", None])
    _s, _f, final = revert_turns(events, cp, comp, 1, scope="context-only")
    ctx.apply_revert(final); events = list(ctx.events)
    assert (visible_users(events), state(work)) == (1, ["changed", "changed", None]), \
        f"context-only 不得动文件：{state(work)}"
    _s, _f, final = revert_turns(events, cp, comp, 1, scope="files-only")
    assert final is None and visible_users(events) == 1, "files-only 视图不变"
    assert state(work) == [None, "changed", None], f"files-only 应回滚 out1：{state(work)}"
    assert len(cp["revert_stack"]) == 3

    MID = ["changed", "changed", None]
    head, restored = undo(cp, comp, 1)      # 栈顶 = files-only ⇒ 只回 out1
    ctx.apply_revert(head); events = list(ctx.events)
    assert (state(work), restored, visible_users(events)) == (MID, ["out1.txt"], 1)
    head, restored = undo(cp, comp, 1)      # context-only ⇒ 只回视图
    ctx.apply_revert(head); events = list(ctx.events)
    assert (state(work), restored, visible_users(events)) == (MID, [], 2)
    head, restored = undo(cp, comp, 1)      # both ⇒ 文件+视图
    ctx.apply_revert(head); events = list(ctx.events)
    assert (state(work), restored, visible_users(events)) == (CHANGED, ["out3.txt"], 3)
    assert cp["revert_stack"] == [], "三层应全部弹空"
    shutil.rmtree(work, ignore_errors=True)

    print("✅ /revert undo 三档 + 交错序列（逐层恢复文件/视图；event_id 坐标）")



def test_snapshot_budget_preflight_skip_and_fail():
    """OUT-000236：预算预检先于 git 写；skip 降级 / fail 领域化；无 index.lock。"""
    from deeparche.tests._test_bootstrap import scratch_path

    wd = scratch_path("chk_budget_")
    for i in range(3):
        (Path(wd) / f"f{i}.txt").write_text("x", encoding="utf-8")
    repo = SnapshotRepo(wd, data_dir=os.path.join(wd, ".snap"),
                        settings=SnapshotSettings(max_files=2))
    writes: list = []
    orig = repo._git

    def _spy(*args, **kw):
        if args and args[0] in ("add", "rm", "commit"):
            writes.append(args[0])
        return orig(*args, **kw)

    repo._git = _spy
    base = repo.baseline()
    assert base == "" and repo.last_baseline is not None
    assert repo.last_baseline.status == "unavailable"
    assert "超过上限" in repo.last_baseline.reason
    assert writes == [], f"超预算不得进入 git 写: {writes}"
    assert not (repo.gitdir / "index.lock").exists()

    fail_repo = SnapshotRepo(wd, data_dir=os.path.join(wd, ".snap2"),
                             settings=SnapshotSettings(max_files=1,
                                                       on_failure="fail"))
    try:
        fail_repo.baseline()
        raise AssertionError("on_failure=fail 应抛 SnapshotUnavailable")
    except SnapshotUnavailable as exc:
        assert "超过上限" in str(exc) and "Traceback" not in str(exc)
    print("✅ 快照预算预检（skip 降级 / fail 领域化 / 无 git 写 / 无 index.lock）")


def test_snapshot_bytes_budget():
    """OUT-000236：max_total_bytes 超限 → unavailable（不进入 git 写）。"""
    from deeparche.tests._test_bootstrap import scratch_path

    wd = scratch_path("chk_bytes_")
    (Path(wd) / "big.bin").write_bytes(b"x" * 1000)
    repo = SnapshotRepo(wd, data_dir=os.path.join(wd, ".snap"),
                        settings=SnapshotSettings(max_total_bytes=100))
    assert repo.baseline() == ""
    assert "超过上限" in repo.last_baseline.reason
    assert not (repo.gitdir / "index.lock").exists()
    print("✅ 快照总字节预检（unavailable，无 index.lock）")


def test_snapshot_stage_timeout_degrades():
    """OUT-000236：暂存超时 → skip（友好原因 + 临时索引清理）。"""
    from deeparche.tests._test_bootstrap import scratch_path

    wd = scratch_path("chk_timeout2_")
    (Path(wd) / "a.txt").write_text("x", encoding="utf-8")
    repo = SnapshotRepo(wd, data_dir=os.path.join(wd, ".snap"),
                        settings=SnapshotSettings(stage_timeout_s=1))

    def _timeout(*args, **kw):
        if args and args[0] in ("add", "rm", "commit"):
            return 1, "", "Command 'git add' timed out after 1 seconds"
        return (0, "", "")

    repo._git = _timeout
    assert repo.baseline() == ""
    assert "超时" in repo.last_baseline.reason
    leftovers = [p for p in repo.gitdir.glob("index.*")
                 if p.name != "index"]
    assert not leftovers, f"临时索引必须清理: {leftovers}"
    print("✅ 暂存超时：降级为 skip（友好原因 + 临时索引清理）")


def test_snapshot_stale_index_lock_quarantined():
    """OUT-000236：残留 index.lock 隔离（不盲删），下一次基线可成功。"""
    import warnings
    from deeparche.tests._test_bootstrap import scratch_path

    wd = scratch_path("chk_stale_")
    repo = SnapshotRepo(wd, data_dir=os.path.join(wd, ".snap"))
    (Path(wd) / "a.txt").write_text("x", encoding="utf-8")
    stale = repo.gitdir / "index.lock"
    stale.write_text("", encoding="utf-8")
    with warnings.catch_warnings(record=True) as got:
        warnings.simplefilter("always")
        base = repo.baseline()
    assert base, "隔离 stale lock 后基线应成功"
    assert not stale.exists()
    assert list(repo.gitdir.glob("index.lock.stale.*"))
    assert any("残留索引锁" in str(w.message) for w in got)
    print("✅ stale index.lock：隔离为 index.lock.stale.*（不盲删）")


def test_snapshot_app_lock_timeout_degrades():
    """OUT-000236：应用锁有界等待——超时降级（两进程不互锁死）。"""
    import threading
    from deeparche.tests._test_bootstrap import scratch_path

    wd = scratch_path("chk_applock_")
    repo1 = SnapshotRepo(wd, data_dir=os.path.join(wd, ".snap"))
    repo2 = SnapshotRepo(wd, data_dir=os.path.join(wd, ".snap"))
    repo2.APP_LOCK_TIMEOUT_S = 0.2
    (Path(wd) / "a.txt").write_text("x", encoding="utf-8")
    started = threading.Event()
    release = threading.Event()

    def _hold():
        with repo1._app_lock():
            started.set()
            release.wait(5)

    thread = threading.Thread(target=_hold)
    thread.start()
    assert started.wait(2)
    try:
        base = repo2.baseline()
    finally:
        release.set()
        thread.join(5)
    assert base == "" and repo2.last_baseline is not None
    assert "锁等待超时" in repo2.last_baseline.reason
    print("✅ 两进程同 workdir：应用锁有界等待 → 降级（不互锁死）")


def test_snapshot_stale_app_lock_reclaimed():
    """OUT-000237：死 pid 的 snapshot/.lock 自动隔离（不永久阻塞快照）。"""
    import warnings
    from deeparche.tests._test_bootstrap import scratch_path

    wd = scratch_path("chk_appstale_")
    repo = SnapshotRepo(wd, data_dir=os.path.join(wd, ".snap"))
    (Path(wd) / "a.txt").write_text("x", encoding="utf-8")
    lock = repo.gitdir / ".lock"
    lock.write_text("999999 0\n", encoding="ascii")
    with warnings.catch_warnings(record=True) as got:
        warnings.simplefilter("always")
        base = repo.baseline()
    assert base, "死 pid 锁应被回收并成功建立基线"
    assert not lock.exists()
    assert list(repo.gitdir.glob(".lock.stale.*"))
    assert any("回收 stale 快照锁" in str(w.message) for w in got)
    print("✅ stale app .lock：死 pid 隔离后基线成功")


def test_snapshot_live_app_lock_not_deleted():
    """OUT-000237：当前进程持有 .lock -> 有界等待后降级（不盲删活跃锁）。"""
    import time
    from deeparche.tests._test_bootstrap import scratch_path

    wd = scratch_path("chk_applive_")
    repo = SnapshotRepo(wd, data_dir=os.path.join(wd, ".snap"))
    repo2 = SnapshotRepo(wd, data_dir=os.path.join(wd, ".snap"))
    repo2.APP_LOCK_TIMEOUT_S = 0.2
    lock = repo.gitdir / ".lock"
    lock.write_text(f"{os.getpid()} {time.time()}\n", encoding="ascii")
    try:
        base = repo2.baseline()
    finally:
        lock.unlink(missing_ok=True)
    assert base == "" and repo2.last_baseline is not None
    assert "锁等待超时" in repo2.last_baseline.reason
    print("✅ 活跃 app .lock：不盲删；有界等待后降级")


def test_snapshot_corrupt_old_app_lock_reclaimed():
    """OUT-000237：损坏且超龄的 .lock 隔离；正常无锁不受影响。"""
    import time
    from deeparche.tests._test_bootstrap import scratch_path

    wd = scratch_path("chk_appcorrupt_")
    repo = SnapshotRepo(wd, data_dir=os.path.join(wd, ".snap"))
    (Path(wd) / "a.txt").write_text("x", encoding="utf-8")
    lock = repo.gitdir / ".lock"
    lock.write_text("garbage\n", encoding="ascii")
    old = time.time() - repo.APP_LOCK_STALE_S - 10
    os.utime(lock, (old, old))
    assert repo.baseline()
    assert list(repo.gitdir.glob(".lock.stale.*"))

    wd2 = scratch_path("chk_appnone_")
    (Path(wd2) / "b.txt").write_text("x", encoding="utf-8")
    repo2 = SnapshotRepo(wd2, data_dir=os.path.join(wd2, ".snap"))
    assert repo2.baseline()
    print("✅ 损坏超龄 .lock：隔离；无锁正常")


def testwindows_pid_alive_contract():
    """OUT-000238：Windows pid 判定（access denied=alive / 无效 pid=dead /
    查询失败=alive / STILL_ACTIVE=alive / 其他=dead）。"""
    import ctypes
    from deeparche.product.orch.checkpoint import windows_pid_alive

    def _make(handle, *, exit_ok=True, exit_code=259):
        state = {"closed": [], "calls": []}

        def _open(access, inherit, pid):
            state["calls"].append(("open", access, inherit, pid))
            return handle

        def _get(_handle, ref):
            if not exit_ok:
                return 0
            ctypes.cast(ref, ctypes.POINTER(ctypes.c_uint32))[0] = exit_code
            return 1

        def _close(_handle):
            state["closed"].append(_handle)
            return 1

        fake = type("_Kernel32", (), {})()
        fake.OpenProcess = _open
        fake.GetExitCodeProcess = _get
        fake.CloseHandle = _close
        return fake, state

    denied, denied_state = _make(0)
    assert windows_pid_alive(1234, denied, lambda: 5) is True
    assert denied_state["calls"] == [("open", 0x1000, False, 1234)]
    invalid, _ = _make(0)
    assert windows_pid_alive(1234, invalid, lambda: 87) is False
    failed, failed_state = _make(7, exit_ok=False)
    assert windows_pid_alive(1234, failed, lambda: 0) is True
    assert failed_state["closed"] == [7]
    alive, alive_state = _make(9, exit_code=259)
    assert windows_pid_alive(1234, alive, lambda: 0) is True
    assert alive_state["closed"] == [9]
    dead, dead_state = _make(11, exit_code=1)
    assert windows_pid_alive(1234, dead, lambda: 0) is False
    assert dead_state["closed"] == [11]
    print("✅ Windows pid 判定：access denied/无效 pid/查询失败/STILL_ACTIVE")


def test_branch_append_failure_has_no_half_state():
    """B3：critical append 失败 ⇒ 不提交 sys_branch（无 branch/revert）。"""
    from deeparche.core.context import ContextManager

    class _FailJournal:
        def sync_existing(self, events):
            return None

        def append(self, event, *, critical=None):
            raise OSError("disk full")

    ctx = ContextManager("SYS")
    ctx.add_user("u1")
    before = list(ctx.events)
    ctx.attach_event_journal(_FailJournal())
    try:
        ctx.apply_branch_revert(before[0].event_id)
    except OSError as exc:
        assert "disk full" in str(exc)
    else:
        raise AssertionError("append 失败必须向上抛")
    assert list(ctx.events) == before, "失败后不得出现半分支事件"
    assert not [e for e in ctx.events if e.kind in (
        "sys_branch", "sys_revert")], list(ctx.events)
    print("✅ B3：branch append 失败无半分支")


def test_branch_target_seq_must_match_id():
    """B7：显式 target_seq 只作校验值；不一致 fail-visible，不追加。"""
    from deeparche.core.context import ContextManager
    from deeparche.core.event_window import ContextWindowError

    ctx = ContextManager("SYS")
    ctx.add_user("u1")
    target = ctx.turns[0].event_id
    actual = int(ctx.events[-1].seq)
    before = list(ctx.events)
    try:
        ctx.apply_branch_revert(target, target_seq=actual + 1)
    except ContextWindowError as exc:
        assert "target_seq" in str(exc) and "不一致" in str(exc), exc
    else:
        raise AssertionError("target id/seq 不一致必须 fail-visible")
    assert list(ctx.events) == before
    print("✅ B7：显式 target_seq 与 target id 不一致 fail-visible")


if __name__ == "__main__":
    tests = [
        test_snapshot_repo_basic,
        test_diff_stat_structured_projection,
        test_untracked_encoding_policy,
        test_stage_all_survives_argv_limit,
        test_stage_all_skips_gitignored_paths,
        test_snapshot_repo_revert,
        test_extract_changed_files,
        test_context_projection_turn_structure,
        test_record_turn_snapshot,
        test_turn_delta_gap_and_no_fallback,
        test_resolve_turn_targets,
        test_resolve_checkpoint_target,
        test_timeline_index_compaction_and_undo_head,
        test_revert_turns_files,
        test_revert_after_compaction_uses_window_target,
        test_revert_turns_no_snapshot,
        test_revert_checkpoint_and_undo,
        test_snapshot_add_survives_index_lock_contention,
        test_snapshot_budget_preflight_skip_and_fail,
        test_snapshot_bytes_budget,
        test_snapshot_stage_timeout_degrades,
        test_snapshot_stale_index_lock_quarantined,
        test_snapshot_app_lock_timeout_degrades,
        test_snapshot_stale_app_lock_reclaimed,
        test_snapshot_live_app_lock_not_deleted,
        test_snapshot_corrupt_old_app_lock_reclaimed,
        testwindows_pid_alive_contract,
        test_finalize,
        test_revert_keeps_never_snapshotted_files,
        test_revert_batched_git_oracle_and_process_count,
        test_revert_batch_failure_semantics,
        test_revert_closeout_path_and_guard_residuals,
        test_diff_git_batching_constant_process_count,
        test_revert_scope_three_modes,
        test_revert_undo_across_scopes,
        test_branch_append_failure_has_no_half_state,
        test_branch_target_seq_must_match_id,
    ]
    failed = 0
    for fn in tests:
        try:
            fn()
        except Exception as exc:
            failed += 1
            import traceback
            print(f"❌ {fn.__name__} 失败: {exc}")
            traceback.print_exc()
    if failed:
        print(f"\nrevert 测试: {len(tests) - failed}/{len(tests)} 通过，{failed} 失败")
        sys.exit(1)
    print(f"\nrevert 回滚引擎测试全部通过 ✅（{len(tests)} 项）")
