#!/usr/bin/env python3
"""public_snapshot_check 定向测试（DEC-000083 官方 URL 例外）。

覆盖：
- 精确官方 URL 及其 `/路径` 通过；
- 相似前缀（`-other` / `_other` / `2` / `.evil`）不通过；
- 裸身份 token 仍硬阻断；
- provenance 检查未被绕过。

身份 token 与官方 URL 用片段拼接，避免本测试文件自身触发公开面身份扫描。

运行：python code/deeparche/tests/test_public_snapshot_check.py
"""

import os
import sys
import tempfile
from pathlib import Path

code_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, code_dir)
from deeparche.tests._test_bootstrap import setup_stdout  # 导入即钉扎临时根

from deeparche.scripts.public_snapshot_check import check  # noqa: E402

_IDENTITY = "MG" + "5921MY"
_OFFICIAL_URL = "https://github.com/" + _IDENTITY + "/deeparche"
_README = (
    "# Demo\n\n"
    "本仓库是周期性公开快照（2,000+ 提交的内部历史之外）。\n"
    "公开仓库的提交数不等于内部历史。\n"
)


def _tree(files: dict[str, str]) -> Path:
    root = Path(tempfile.mkdtemp(prefix="public_snapshot_"))
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")
    return root


def test_official_url_and_paths_pass() -> None:
    """官方 URL 与官方 URL 子路径不被身份扫描误杀。"""
    root = _tree(
        {
            "README.md": _README,
            "RELEASE_POLICY.md": (
                "# Policy\n\n"
                f"{_OFFICIAL_URL}\n"
                f"{_OFFICIAL_URL}/issues\n"
                f"{_OFFICIAL_URL}/blob/main/README.md\n"
            ),
        }
    )
    problems = check(root)
    assert problems == [], problems
    print("✅ 官方 URL 及其子路径通过")


def test_official_url_lookalikes_fail() -> None:
    """相似前缀不是官方 URL：仍报裸身份 token。"""
    for suffix in ("-other", "_other", "2", ".evil"):
        lookalike = _OFFICIAL_URL + suffix
        root = _tree(
            {
                "README.md": _README,
                "docs/url.md": f"# URL\n\n{lookalike}\n",
            }
        )
        problems = check(root)
        assert problems, (suffix, problems)
        assert any("forbidden identity" in p for p in problems), (suffix, problems)
    print("✅ 相似 URL 前缀被拒绝")


def test_bare_identity_token_fails() -> None:
    """裸身份 token 仍硬阻断（即使在官方 URL 同一行）。"""
    root = _tree(
        {
            "README.md": _README,
            "docs/identity.md": f"# Identity\n\n{_OFFICIAL_URL} and {_IDENTITY}\n",
        }
    )
    problems = check(root)
    assert any("forbidden identity" in p for p in problems), problems
    print("✅ 裸身份 token 被拒绝")


def test_missing_provenance_still_fails() -> None:
    """官方 URL 例外不放宽 provenance 门禁。"""
    root = _tree(
        {
            "README.md": "# Demo\n",
            "RELEASE_POLICY.md": f"# Policy\n\n{_OFFICIAL_URL}\n",
        }
    )
    problems = check(root)
    assert any("provenance" in p for p in problems), problems
    print("✅ provenance 门禁保持")


def test_official_clone_and_options_fail() -> None:
    """B11：官方 URL clone（含 --depth 1）必须被阻断。"""
    for command in (
        f"git clone {_OFFICIAL_URL}",
        f"git clone --depth 1 {_OFFICIAL_URL}",
    ):
        root = _tree({
            "README.md": _README,
            "docs/clone.md": f"# Clone\n\n{command}\n",
        })
        problems = check(root)
        assert any("empty-repo clone entry" in p for p in problems), (
            command, problems)
    print("✅ 官方 URL clone/选项被阻断")


def test_non_official_clone_fails() -> None:
    """非官方 GitHub clone 继续阻断。"""
    root = _tree({
        "README.md": _README,
        "docs/clone.md": "# Clone\n\ngit clone "
                         "https://github.com/example/other\n",
    })
    problems = check(root)
    assert any("empty-repo clone entry" in p for p in problems), problems
    print("✅ 非官方 GitHub clone 被阻断")


def test_relative_root_check_does_not_value_error() -> None:
    """check(Path(tempdir)) 相对路径先 resolve，不触发 relative_to 异常。"""
    root = _tree({"README.md": _README})
    old = os.getcwd()
    os.chdir(root)
    try:
        problems = check(Path("."))
    finally:
        os.chdir(old)
    assert problems == [], problems
    print("✅ relative check(root) 通过")


def test_repo_pyproject_official_urls_exact() -> None:
    """发行元数据必须指向官方公开仓库；不得出现占位域名。"""
    try:
        import tomllib
    except ModuleNotFoundError:  # Python 3.10：requires-python 允许
        import tomli as tomllib  # type: ignore[no-redef]
    pyproject = Path(__file__).resolve().parents[3] / "pyproject.toml"
    text = pyproject.read_text(encoding="utf-8")
    urls = tomllib.loads(text)["project"]["urls"]
    assert urls["Homepage"] == _OFFICIAL_URL, urls
    assert urls["Repository"] == _OFFICIAL_URL, urls
    assert urls["Issues"] == _OFFICIAL_URL + "/issues", urls
    assert "example.invalid" not in text, "pyproject 不得含占位域名"
    print("✅ pyproject 官方 URL 精确且无占位")

if __name__ == "__main__":
    setup_stdout()
    tests = [
        test_official_url_and_paths_pass,
        test_official_url_lookalikes_fail,
        test_bare_identity_token_fails,
        test_missing_provenance_still_fails,
        test_official_clone_and_options_fail,
        test_non_official_clone_fails,
        test_relative_root_check_does_not_value_error,
        test_repo_pyproject_official_urls_exact,
    ]
    failed = 0
    for fn in tests:
        try:
            fn()
        except Exception as exc:  # noqa: BLE001 —— 运行器须跑完全部用例
            failed += 1
            import traceback

            print(f"❌ {fn.__name__} 失败: {exc}")
            traceback.print_exc()
    if failed:
        print(f"\npublic_snapshot_check 测试: {len(tests) - failed}/{len(tests)} 通过，{failed} 失败")
        sys.exit(1)
    print(f"\npublic_snapshot_check 测试全部通过 ✅（{len(tests)} 项）")
