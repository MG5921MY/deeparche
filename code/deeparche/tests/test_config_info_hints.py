#!/usr/bin/env python3
"""W1-1b 守卫：三处「可调用 `config_info`」软提示（2026-10-06）。

判据（每条**机械可验**——不是"读代码觉得对"）：
1. **落点①** `model_info` 关闭时（`allow_model_change=False`）的**返回文本**里含指向
   `config_info` 的提示；且该提示**不在** `ToolDef.description` 里 ⇒ 工具面
   `tools_sha256` **零变化**（G3 的机械保障：文案落在返回值，不入 schema）。
2. **落点②** `/config set` 成功回执里含同一指向（走 `run_config` 真实调用面）。
3. **落点③** 配置解析失败的 stderr 警告里含同一指向（走 `load_toml` 真实解析失败）。
4. **文案如实**：三处文案都**不承诺**"会自动改配置/自动写文件"——`config_info` 是
   **只读**工具（`read_only=True` / `path_args=()`）；对三处文本做否定词**机械扫描**。

隔离：HOME/USERPROFILE/APPDATA 在 import 产品模块**之前**指向临时目录
（不碰开发机真实配置）。
"""

import contextlib
import io
import os
import sys
import tempfile
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
sys.path.insert(0, str(Path(__file__).parent))

from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402,F401

_FAKE_HOME = tempfile.mkdtemp(prefix="w11b_home_")
os.environ["HOME"] = _FAKE_HOME
os.environ["USERPROFILE"] = _FAKE_HOME
os.environ["APPDATA"] = _FAKE_HOME

from deeparche.builtin.model_info_tool import (  # noqa: E402
    register_model_info_tool,
)
from deeparche.core.tools import ToolRegistry  # noqa: E402
from deeparche.orch.model_config import load_toml  # noqa: E402
from deeparche.product.orch.actions.base import CommandContext  # noqa: E402
from deeparche.product.orch.actions.config import run_config  # noqa: E402

POINTER = "config_info"                      # 三处都必须点名的工具
READONLY_MARKERS = ("只读", "不会改动配置")     # 必须如实声明的只读定位
# 禁止出现的不实承诺（config_info 一个字节都不写——不准暗示它会替你改配置）
FORBIDDEN = ("自动改", "自动修改", "自动写", "自动生成", "帮你改", "替你改")


# ============================================================
# 三处落点的真实文本（各测试 + 文案扫描共用同一实现）
# ============================================================

def _text_model_info() -> tuple[str, str]:
    """落点①：关闭态 `model_info` 的 (返回文本, 工具 description)。"""
    reg = ToolRegistry()
    register_model_info_tool(reg, catalog_provider=lambda: "",
                             allow_model_change=False)
    tool = reg._tools["model_info"]
    return tool.fn(), tool.description


def _text_config_receipt() -> tuple[list[str], str]:
    """落点②：`/config set` 回执的 (全部输出行, 提示行拼接)。"""
    with tempfile.TemporaryDirectory(prefix="w11b_cfg_") as td:
        work = Path(td)
        layer = work / ".deeparche"
        layer.mkdir(parents=True, exist_ok=True)
        (layer / "deeparche.toml").write_text(
            '[agent]\nprovider = "fake"\n', encoding="utf-8")
        out: list[tuple[str, str]] = []
        ctx = CommandContext(work_dir=str(work))
        ctx.emit = lambda text, level="info": out.append((level, text))
        run_config(ctx, "set display.verbose true")
    lines = [t for _lvl, t in out]
    return lines, "\n".join(t for t in lines if POINTER in t)


def _text_parse_warning() -> str:
    """落点③：解析失败的 stderr 警告全文。"""
    with tempfile.TemporaryDirectory(prefix="w11b_bad_") as td:
        bad = Path(td) / "bad.toml"
        bad.write_text("[agent\nprovider = ", encoding="utf-8")   # 非法 TOML
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            got = load_toml(bad)
    assert got == {}, f"解析失败应返回空 dict；实际 {got!r}"
    text = err.getvalue()
    assert "配置解析失败" in text, text
    return text


# ============================================================
# 1–3：逐落点
# ============================================================

def test_hint_1_model_info_points_to_config_info():
    """落点① 返回文本指向 config_info；且**不进** schema 描述（G3 零变化）。"""
    text, desc = _text_model_info()
    assert POINTER in text, f"落点① 应指向 config_info；实际: {text!r}"
    for marker in READONLY_MARKERS:
        assert marker in text, f"落点① 应标明只读（缺 {marker!r}）：{text!r}"
    assert POINTER not in desc, (
        "提示不得进 ToolDef.description（否则 tools_sha256 变＝一次缓存纪元）："
        f"{desc!r}")
    assert "已拒绝：模型更换未开启" in text, "既有拒绝文案须保留（只追加）"
    print("✅ 落点① model_info 拒绝文本 → config_info（schema 描述零变化）")


def test_hint_2_config_receipt_points_to_config_info():
    """落点② `/config set` 成功回执指向 config_info；原回执行不回归。"""
    lines, hint = _text_config_receipt()
    assert any("已落盘 + 回读一致" in t for t in lines), (
        f"`/config set` 既有成功回执行须保留；实际: {lines}")
    assert hint, f"落点② 回执应指向 config_info；实际: {lines}"
    for marker in READONLY_MARKERS:
        assert marker in hint, f"落点② 应标明只读（缺 {marker!r}）：{hint!r}"
    print("✅ 落点② /config set 回执 → config_info（原回执行保留）")


def test_load_toml_strict_mode():
    """`raise_on_error=True` 抛异常且不打印 warning；文件缺失仍返回 {}。"""
    with tempfile.TemporaryDirectory(prefix="w11b_strict_") as td:
        bad = Path(td) / "bad.toml"
        bad.write_text("[agent\nprovider = ", encoding="utf-8")
        err = io.StringIO()
        try:
            with contextlib.redirect_stderr(err):
                load_toml(bad, raise_on_error=True)
        except Exception:
            pass
        else:
            raise AssertionError("严格模式应抛出解析异常")
        assert err.getvalue() == "", f"严格模式不应打印 warning: {err.getvalue()!r}"
        assert load_toml(Path(td) / "missing.toml",
                         raise_on_error=True) == {}
        good = Path(td) / "good.toml"
        good.write_text("answer = 42\n", encoding="utf-8")
        assert load_toml(good, raise_on_error=True) == {"answer": 42}
    print("✅ load_toml 严格模式（抛异常/无 warning/缺失 {} / 正常可读）")


def test_hint_3_parse_warning_points_to_config_info():
    """落点③ 解析失败的 stderr 警告指向 config_info。"""
    text = _text_parse_warning()
    assert POINTER in text, f"落点③ 应指向 config_info；实际: {text!r}"
    for marker in READONLY_MARKERS:
        assert marker in text, f"落点③ 应标明只读（缺 {marker!r}）：{text!r}"
    print("✅ 落点③ 配置解析失败 stderr 警告 → config_info")


# ============================================================
# 4：文案如实（只读工具——禁止不实承诺）
# ============================================================

def test_hint_wording_makes_no_false_promise():
    """三处文案都不得承诺"会自动改配置/自动写文件"。"""
    _info_text, _desc = _text_model_info()
    _lines, receipt_hint = _text_config_receipt()
    texts = {
        "①model_info": _info_text,
        "②/config 回执": receipt_hint,
        "③解析失败警告": _text_parse_warning(),
    }
    for label, text in texts.items():
        for bad in FORBIDDEN:
            assert bad not in text, (
                f"落点{label} 出现不实承诺 {bad!r}（config_info 是只读工具）："
                f"{text!r}")
    print("✅ 文案如实：三处均无「自动改配置/自动写文件」类承诺")


def test_model_info_top_zero_unlimited():
    """OUT-000234 B3：top=0 = 不限；未传 = page_size；>0 分页。"""
    calls: list[tuple[str, int, int]] = []

    def provider(provider: str = "", top: int | None = None,
                 offset: int = 0) -> str:
        calls.append((provider, int(top or 0), offset))
        return "ok"

    reg = ToolRegistry()
    register_model_info_tool(reg, catalog_provider=provider,
                             allow_model_change=True, page_size=200)
    reg.execute("model_info", {})
    assert calls[-1] == ("", 200, 0), calls
    reg.execute("model_info", {"top": 0})
    assert calls[-1] == ("", 0, 0), calls
    reg.execute("model_info", {"top": 5, "offset": 2})
    assert calls[-1] == ("", 5, 2), calls
    reg.execute("model_info", {"top": 0, "provider": "p", "offset": 3})
    assert calls[-1] == ("p", 0, 3), calls
    print("✅ model_info top=0=不限 / 未传=page_size / >0 分页 / provider+offset")


if __name__ == "__main__":
    tests = [
        test_hint_1_model_info_points_to_config_info,
        test_hint_2_config_receipt_points_to_config_info,
        test_load_toml_strict_mode,
        test_hint_3_parse_warning_points_to_config_info,
        test_hint_wording_makes_no_false_promise,
        test_model_info_top_zero_unlimited,
    ]
    failed = 0
    for fn in tests:
        try:
            fn()
        except Exception as exc:      # noqa: BLE001 —— 运行器须跑完全部用例
            failed += 1
            import traceback
            print(f"❌ {fn.__name__} 失败: {exc}")
            traceback.print_exc()
    if failed:
        print(f"\nW1-1b 软提示守卫: {len(tests) - failed}/{len(tests)} 通过，{failed} 失败")
        sys.exit(1)
    print(f"\nW1-1b 软提示守卫全部通过 ✅（{len(tests)} 项）")
