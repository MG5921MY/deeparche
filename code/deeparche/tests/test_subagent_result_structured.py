#!/usr/bin/env python3
"""T1 结构化结果协议测试（2026-10-04——子代理工具优化 T1）。

覆盖（子代理优化任务书 T1 验收）：
- ① 兼容性（字节铁律）：三新参缺省 ⇒ 与旧实现逐字节相同（含 session/label 组合）
- ② 新格式：summary / artifacts / next_suggestions 块顺序与受控枚举
- ③ extract_artifacts：机械提取（write/edit 路径去重 + finding 标记）

不改既有测试（G2）；本文件为新增判据。
"""

import sys
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._test_bootstrap import setup_stdout  # 导入即钉扎临时根（.tmp/scratch/）

from deeparche.core.subagent_result import (  # noqa: E402
    ARTIFACT_TYPES,
    extract_artifacts,
    format_subagent_result,
)

# 旧实现（迁移前）的字节基准——**硬编码**，防"实现改了就基准跟着改"
_OLD_PLAIN = (
    '<subagent_result status="ok" depth="1">\n内容\n</subagent_result>')
_OLD_SESSION = (
    '<subagent_result status="ok" depth="1" session="s1">\n内容\n'
    '</subagent_result>')
_OLD_LABEL = (
    '<subagent_result status="ok" depth="1" label="L">\n内容\n'
    '</subagent_result>')
_OLD_BOTH = (
    '<subagent_result status="ok" depth="1" session="s1" label="L">\n内容\n'
    '</subagent_result>')


def test_default_bytes_identical():
    """① 三新参缺省 ⇒ 与旧实现逐字节相同（含 session/label 组合）。"""
    assert format_subagent_result("ok", 1, "内容") == _OLD_PLAIN
    assert format_subagent_result("ok", 1, "内容", session_id="s1") == _OLD_SESSION
    assert format_subagent_result("ok", 1, "内容", label="L") == _OLD_LABEL
    assert format_subagent_result(
        "ok", 1, "内容", session_id="s1", label="L") == _OLD_BOTH
    print("✅ 缺省三参 ⇒ 逐字节等同旧实现（4 组：无/仅session/仅label/两者）")


def test_structured_blocks_order():
    """② 带结构化块 ⇒ 顺序 summary → artifacts → next_suggestions（正文前）。"""
    out = format_subagent_result(
        "ok", 2, "正文",
        session_id="s1", label="检索",
        summary="一句话",
        artifacts=[{"type": "file", "path": "a/b.py"},
                   {"type": "finding", "text": "发现 X"}],
        next_suggestions=["建议 Y"])
    expect = (
        '<subagent_result status="ok" depth="2" session="s1" label="检索">\n'
        '<summary>一句话</summary>\n'
        '<artifacts>\n'
        '  <artifact type="file" path="a/b.py" />\n'
        '  <artifact type="finding" text="发现 X" />\n'
        '</artifacts>\n'
        '<next_suggestions>\n'
        '  <suggestion>建议 Y</suggestion>\n'
        '</next_suggestions>\n'
        '正文\n</subagent_result>')
    assert out == expect, out
    print("✅ 结构化块顺序正确（summary→artifacts→next_suggestions）")


def test_partial_blocks():
    """只给部分块 ⇒ 只注入该块（其余不出现）。"""
    out = format_subagent_result("ok", 1, "x", summary="S")
    assert out == (
        '<subagent_result status="ok" depth="1">\n'
        '<summary>S</summary>\nx\n</subagent_result>'), out
    out2 = format_subagent_result(
        "ok", 1, "x", artifacts=[{"type": "file", "path": "p"}])
    assert "<next_suggestions>" not in out2 and "<summary>" not in out2, out2
    assert '<artifact type="file" path="p" />' in out2, out2
    print("✅ 部分块独立注入（无串扰）")


def test_empty_blocks_not_injected():
    """空列表 ⇒ 不注入块（[] 与 None 同形——防空块污染信封）。"""
    assert format_subagent_result("ok", 1, "内容", artifacts=[]) == _OLD_PLAIN
    assert format_subagent_result("ok", 1, "内容", next_suggestions=[]) == _OLD_PLAIN
    print("✅ 空块不注入（[] 与 None 同形）")


def test_extract_artifacts_file_dedup():
    """③ write/edit 路径提取 + 去重 + 非文件工具忽略。"""
    log = [
        {"role": "assistant", "content": None, "tool_calls": [
            {"function": {"name": "write",
                          "arguments": '{"path": "a.py"}'}},
            {"function": {"name": "edit",
                          "arguments": '{"path": "b.py"}'}},
            {"function": {"name": "write",
                          "arguments": '{"path": "a.py"}'}},   # 重复 → 去重
            {"function": {"name": "shell_execute",
                          "arguments": '{"command": "ls"}'}},   # 非文件工具
            {"function": {"name": "file_write",
                          "arguments": '{"path": "legacy.py"}'}},  # 旧名不兼容
        ]},
    ]
    arts = extract_artifacts(log)
    assert arts == [{"type": "file", "path": "a.py"},
                    {"type": "file", "path": "b.py"}], arts
    print("✅ extract_artifacts：路径提取 + 去重 + 非文件工具忽略")


def test_extract_artifacts_finding_marker():
    """约定标记 [artifact:...] ⇒ finding（纯机械）。"""
    log = [{"role": "assistant", "content": "结论\n[artifact:发现 X]\n尾"}]
    arts = extract_artifacts(log)
    assert arts == [{"type": "finding", "text": "发现 X"}], arts
    print("✅ extract_artifacts：finding 约定标记机械提取")


def test_extract_artifacts_robust():
    """空 / None / 畸形输入 ⇒ 空表（不抛）。"""
    assert extract_artifacts(None) == []
    assert extract_artifacts([]) == []
    assert extract_artifacts([{"role": "user", "content": "hi"}]) == []
    assert extract_artifacts([{"role": "assistant", "tool_calls": [
        {"function": {"name": "write", "arguments": "not-json"}}]}]) == []
    assert extract_artifacts([{"role": "assistant", "tool_calls": [None]}]) == []
    print("✅ extract_artifacts：空/畸形输入健壮（不抛）")


def test_artifact_types_enum():
    """受控枚举锚定（契约）。"""
    assert ARTIFACT_TYPES == ("file", "finding", "patch", "data")
    print("✅ 受控枚举 ARTIFACT_TYPES 锚定")


def test_subagent_result_fields_default_none():
    """SubAgentResult 新字段缺省 None（缺省 = 旧行为）。"""
    from deeparche.orch.subagent_config import SubAgentResult
    r = SubAgentResult(status="ok", output="o", subagent_id="s", depth=1)
    assert r.summary is None and r.artifacts is None and r.next_suggestions is None
    print("✅ SubAgentResult 新字段缺省 None")


if __name__ == "__main__":
    for fn in (test_default_bytes_identical, test_structured_blocks_order,
               test_partial_blocks, test_empty_blocks_not_injected,
               test_extract_artifacts_file_dedup,
               test_extract_artifacts_finding_marker,
               test_extract_artifacts_robust, test_artifact_types_enum,
               test_subagent_result_fields_default_none):
        fn()
    print("T1 结构化结果协议测试全部通过 ✅")
