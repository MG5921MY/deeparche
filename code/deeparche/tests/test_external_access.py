#!/usr/bin/env python3
"""
工作区外路径判定测试（2026-08-26 最终精简——make_checker 策略闭包）。

语义（最小内核——开关缺省关）：
- 规则匹配（evaluate——白名单 allow / 黑名单 deny）→ 命中 allow/deny
- fs 越界（编排检查——策略输入）→ require_approval ? ask : allow
- 未命中 → require_approval ? ask : allow（未命中策略在编排）
"""

import os
import sys
import tempfile
import unittest
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._test_bootstrap import setup_stdout  # 导入即钉扎临时根（.tmp/scratch/）

from deeparche.core.permission import Resource, Rule
from deeparche.product.orch.approval import make_checker


def _make_policy(work, require_approval=False):
    return make_checker(work, include_user=False, require_approval=require_approval)


class TestExternalPathCheck(unittest.TestCase):
    """工作区外路径判定（fs 越界——策略输入——开关决定 ask/allow）。"""

    def setUp(self):
        self.work = tempfile.mkdtemp(prefix="ext_")
        self.outside = tempfile.mkdtemp(prefix="outside_")

    def test_external_ask_when_approval_on(self):
        p = _make_policy(self.work, require_approval=True)
        # 工作区外路径 → ask（reason 标注工作区外）
        dec, reason = p("file_read", [Resource("fs", self.outside)])
        self.assertEqual(dec, "ask")
        self.assertIn("工作区外", reason)
        # 工作区内 → ask（未匹配——开关开）
        inner = os.path.join(self.work, "a.txt")
        dec2, _ = p("file_read", [Resource("fs", inner)])
        self.assertEqual(dec2, "ask")

    def test_external_allow_when_approval_off(self):
        p = _make_policy(self.work)  # 开关关——最小语义
        # 越界 → allow（默认放行）
        dec, _ = p("file_read", [Resource("fs", self.outside)])
        self.assertEqual(dec, "allow")

    def test_rules_override_external(self):
        p = _make_policy(self.work, require_approval=True)
        # 白名单规则显式 allow（fs:**——含越界——规则优先于越界策略）
        rules = [Rule("file_*", Resource("fs", "**"), "allow")]
        p2 = make_checker(self.work, require_approval=True, extra_rules=rules)
        dec, _ = p2("file_read", [Resource("fs", self.outside)])
        self.assertEqual(dec, "allow")
        # 黑名单规则 deny（优先于一切）
        rules_d = [Rule("file_*", Resource("fs", "**"), "deny")]
        p3 = make_checker(self.work, require_approval=True, extra_rules=rules_d)
        dec3, _ = p3("file_read", [Resource("fs", self.outside)])
        self.assertEqual(dec3, "deny")

    def test_builtin_deny_always(self):
        # 最小内置拒绝项（设备重定向；开关无关）
        p = _make_policy(self.work)
        dec, _ = p("shell_execute", [Resource("cmd", "echo hi > /dev/sda")])
        self.assertEqual(dec, "deny")


if __name__ == "__main__":
    unittest.main(verbosity=2)
