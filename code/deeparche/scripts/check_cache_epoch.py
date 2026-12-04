#!/usr/bin/env python3
"""缓存纪元声明复算守卫（2026-10-12 · T6-R2）。

背景（T6 第一轮审计 #9）：`CHANGELOG.md` 的 `system_norm_sha256` / `tools_sha256` /
工具数是**手工写**的，全仓**无复算守卫**——我方上一轮的发行记录也在这个洞里
（写了值、没人复算）。本守卫补上：**复算当前树**的缓存面，与 `CHANGELOG` **最新版**
（第一个版本段）的声明比对。

- 算法与 `toolshed/audits/schema_dump_full.py`（G3 仪器 v2）**同源**：产品工具面 +
  子代理工具族 + `model_info`；`system` 去 `Date:` 行归一后取 sha256。两处各自实现
  （仪器在 `toolshed/`、不入包；守卫在回归闸门内）——**算法必须一致**。
- `work_dir` 用**固定绝对路径** `<repo>/.tmp/release_smoke/schema_work`（与仪器在
  仓库根 cwd 下的口径一致）⇒ **不受本守卫运行 cwd 影响**（EXPERIENCE 记载：schema
  dump 的 work dir cwd 锚定 ⇒ 系统提示词 `Workspace:` 行会随 cwd 变）。
- `recommended_tools` 用**固定 canonical 文本**（A 方案 2026-11-14）：守卫显式注入
  `ANCHOR_RECOMMENDED_TOOLS`，**不读取调用者 PATH** ⇒ `system_norm` 不再随主机
  工具探测（rg/fd/jq/git）漂移。产品运行时 `EnvironmentSnapshot` 不变——真实用户
  环境仍按实际工具面生成 system prompt。`toolshed/` 仪器仍为 ambient 口径 ⇒
  二者仅在四项齐全时同值。
- **平台锚定**（2026-11-17）：`system_norm` / tools schema 含平台、workspace 路径、
  shell 描述；声明值是 Windows 锚定环境生成的快照。非锚定平台（`ANCHOR_PLATFORM`
  之外）**明确 SKIP**、退出码 0，不把合法平台差异误报为代码漂移。
- **只校验最新版**：CHANGELOG 含多版本历史，**不改历史段**。
  **最新段必须声明**（2026-10-19 用户裁定，本守卫改为强制）：缺声明即判红。
  起因：`0.38.1` 段未声明（当时本守卫只"跳过 + 提示"），到 `0.38.2` 实测值与
  `0.38.0` 声明已不同 ⇒ **变化点无法从声明面定位**（哪一版引入的查不出来）。
  判据：最新段缺 `工具数` / `system_norm_sha256` / `tools_sha256` 任一项 ⇒ 失败，
  输出可直接复制的补写模板。

用法：python scripts/check_cache_epoch.py（退出码 0 = 一致 / 1 = 不一致；
非锚定平台 SKIP = 0）
挂接：`run_all_tests.py` 的检查脚本**显式清单**（需手动追加）。
"""
from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import sys
from pathlib import Path

CODE = Path(__file__).resolve().parent.parent
ROOT = CODE.parent.parent          # 仓库根（<repo>/code/deeparche → <repo>）

#: 公开 staging 的 workspace 锚定根覆盖（2026-11-17）。
#:
#: 为什么需要：`system_norm` 含系统提示词的 `- Workspace: <绝对路径>` 行，
#: 而声明值锚定在**源仓库**的 `.tmp/release_smoke/schema_work`。公开 staging
#: 位于 `<repo>/.tmp/public_tree`，若直接用 staging 路径复算，哈希必然不同
#: （环境口径差异，不是代码漂移）。`run_all_tests.py --public` 在**暂存树
#: 位于 git 工作区内**时把本变量指向该工作区根，让复算使用声明锚定的
#: workspace 路径；独立公开检出没有该覆盖，行为与默认完全一致。
ANCHOR_ROOT_ENV = "DACH_CACHE_EPOCH_ROOT"

#: 声明值**锚定的解释器**。
#:
#: `[根因]`（2026-10-20）：`system_norm` 的输入包含 env_block 的
#: `- Python: {python_version}` 行（`orch/session.py:249`）⇒ 不同解释器得到
#: 不同哈希是**语义正确**的。此前守卫只比哈希 ⇒ 在非锚定解释器上给出
#: "声明 ≠ 实测"的误导性红灯（像是代码变化，实际是环境口径）。
#: 本常量把两者分开：解释器不一致 ⇒ 明确的**环境**红灯；一致 ⇒ 才比哈希。
#: 换发行解释器时**只改这一处**（并在发行记录里注明）。
ANCHOR_PYTHON = "3.12.9"

#: 声明值**锚定的平台**（2026-11-17）。
#:
#: `[根因]`：`system_norm` / tools schema 的输入包含平台、workspace 路径、
#: shell 描述等环境口径；声明值是在 Windows 锚定环境生成的。把它当成跨平台
#: 统一哈希，会把**合法的平台差异**误报为代码漂移（Linux CI 实测：
#: system_norm `04502aa3…` ≠ 声明 `c4e93260…`；tools `7c900da9…` ≠ `7075d36a…`）。
#: 本常量把 cache epoch 明确为**平台锚定快照**：非锚定平台明确 SKIP（不是
#: 通过判定），锚定平台继续校验 `.python-version`、解释器与声明哈希。
#: 跨平台可复算需另行设计归一化，不在本守卫语义内。
ANCHOR_PLATFORM = "win32"

#: 发布校验的 canonical `recommended_tools` 文本（A 方案 2026-11-14）。
#:
#: 背景：`system_norm` 的输入包含 `EnvironmentSnapshot.recommended_tools()`，
#: 它按主机 PATH 探测 rg/fd/jq/git ⇒ 同一份代码在不同机器/不同安装状态下得到
#: 不同哈希（0.45.6 发布环境仅 git 可用 = a114…；环境修复中途 rg+fd+git、
#: 无 jq = 94b…；四项齐全 = c4e…）。发布校验必须可复算，故在此**固定**
#: canonical 文本并显式注入 `build_agent`。
#:
#: 约束：
#: - 必须与四项齐全时 `EnvironmentSnapshot.recommended_tools()` 的输出**逐字一致**；
#: - 不改变产品运行时探测（`orch/session.py` 不 import 本常量）；
#: - `toolshed/audits/schema_dump_full.py` 仍为 ambient 口径 ⇒ 二者仅在四项齐全
#:   的环境下同值（工具面未变时 tools_count/tools_sha256 始终一致）。
ANCHOR_RECOMMENDED_TOOLS = "\n".join([
    "- Use `rg` (ripgrep) instead of `grep` for content search",
    "- Use `fd` instead of `find` for file discovery",
    "- Use `jq` for JSON processing",
    "- Use `git` for version control operations",
])

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


def _fail(msg: str) -> None:
    print(f"❌ {msg}")


def _ok(msg: str) -> None:
    print(f"✅ {msg}")


def _skip(msg: str) -> None:
    print(f"⏭️ SKIP：{msg}")


def compute_epoch() -> dict:
    """复算当前树的缓存面（与 toolshed 仪器同算法、同 work_dir 口径）。"""
    sys.path.insert(0, str(CODE.parent))
    from deeparche.orch.bootstrap import build_agent
    from deeparche.product.tools.registry import register_product_tools

    class _MinimalManager:
        def list_types(self) -> list:
            return []

    # ⚠️ **本落点不得收口到 `.tmp/scratch/`**（2026-10-13 实测教训）：
    # `system_norm` 只归一 `Date:` 行 ⇒ 系统提示词的 `Workspace:` 行**进哈希**，
    # 而本守卫的 `work_dir` 是**仪器口径的一部分**（与 `toolshed/audits/schema_dump_full.py`
    # 同源，CHANGELOG 里记录的 `system_norm_sha256` 就是在这个路径下算出来的）。
    # 实测：把它改到 `.tmp/scratch/release_smoke/` 后，`system_norm` 从
    # `d3878ace540d93d9…` 变成 `04cb4a58a5a00c53…`——**系统提示词一字未改**却"报变化"，
    # 且与 0.34.0 基线**失去可比性**（无法再判断提示词是否真变）。⇒ 保留固定绝对路径。
    anchor_root = ROOT
    anchor_env = os.environ.get(ANCHOR_ROOT_ENV, "")
    if anchor_env and (Path(anchor_env) / "pyproject.toml").is_file():
        anchor_root = Path(anchor_env)
        print(f"ℹ️ 缓存纪元 workspace 锚定根：{anchor_root}（公开 staging 重定位）")
    work = anchor_root / ".tmp" / "release_smoke" / "schema_work"
    work.mkdir(parents=True, exist_ok=True)

    def _register_full(reg) -> None:
        register_product_tools(reg, work_dir=str(work))
        from deeparche.product.orch.app import register_subagent_tool
        register_subagent_tool(reg, _MinimalManager(), providers={},
                               toml_config={}, cost_presets={})

    c = build_agent(api_key="k", base_url="https://x", model="mimo-v2.5-pro",
                    work_dir=str(work), register_tools=_register_full,
                    recommended_tools=ANCHOR_RECOMMENDED_TOOLS)
    sm_norm = re.sub(r"- Date: \d{4}-\d{2}-\d{2}", "- Date: <DATE>",
                     c.session.system_message)
    schemas = c.tools.list_schemas()
    return {
        "tools_count": len(schemas),
        "system_norm_sha256": hashlib.sha256(sm_norm.encode("utf-8")).hexdigest(),
        "tools_sha256": hashlib.sha256(
            json.dumps(schemas, ensure_ascii=False, sort_keys=True).encode("utf-8")
        ).hexdigest(),
    }


def declared_python_version() -> str:
    """`.python-version` 声明值（CI 的 `python-version-file` 唯一来源）。

    必须与 `ANCHOR_PYTHON` 一致：CI 按该文件安装解释器，若两者分叉，
    即使代码完全正确，`system_norm` 的 `- Python:` 行也必然不同 ⇒ 守卫
    在 CI 上必红（2026-11 实测：`.python-version=3.11` 安装 3.11.18）。
    """
    try:
        return (ROOT / ".python-version").read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def declared_epoch() -> tuple[str, dict] | None:
    """CHANGELOG **最新版段**声明的缓存纪元（None = 该段未声明）。

    表格约定（0.34.0 节）：`| 项 | <旧版> | **<当前版>** |` ⇒ 当前版值在**最后一列**。
    """
    text = (CODE / "CHANGELOG.md").read_text(encoding="utf-8")
    m = re.search(r"^## (\S+)（", text, re.M)
    if not m:
        return None
    ver = m.group(1)
    rest = text[m.end():]
    nxt = re.search(r"^## ", rest, re.M)
    seg = rest[:nxt.start()] if nxt else rest
    if "system_norm_sha256" not in seg or "tools_sha256" not in seg:
        return None
    out: dict = {}
    for line in seg.splitlines():
        if not line.strip().startswith("|"):
            continue
        cells = [c.strip() for c in line.split("|")]
        val = (cells[-2] if len(cells) >= 2 else "").replace("*", "")
        val = val.replace("`", "").strip()
        if "system_norm_sha256" in line:
            out["system_norm_sha256"] = val.rstrip("…")[:16]
        elif "tools_sha256" in line:
            out["tools_sha256"] = val.rstrip("…")[:16]
        elif "工具数" in line:
            out["tools_count"] = val
    return ver, out


def main() -> int:
    print("=" * 60)
    print("DeepArche 缓存纪元复算守卫（T6-R2）")
    print("=" * 60)
    if sys.platform != ANCHOR_PLATFORM:
        _skip(f"缓存纪元为平台锚定快照（ANCHOR_PLATFORM = {ANCHOR_PLATFORM}），"
              f"当前平台 {sys.platform} 不在锚定口径内：不比较 .python-version、"
              f"解释器与声明哈希。平台差异不是代码漂移 ⇒ 退出码 0（SKIP，非通过）。")
        return 0
    declared = declared_python_version()
    if declared != ANCHOR_PYTHON:
        _fail(f"版本口径不一致：.python-version = {declared or '<缺失>'}，"
              f"ANCHOR_PYTHON = {ANCHOR_PYTHON}。CI 经 python-version-file "
              f"安装解释器 ⇒ 两者必须一致，否则缓存纪元在 CI 上必然误红。")
        return 1
    current = platform.python_version()
    if current != ANCHOR_PYTHON:
        _fail(f"解释器不一致：缓存纪元声明锚定 CPython {ANCHOR_PYTHON}，"
              f"当前 {current}。`system_norm` 含 env_block 的 `- Python:` 行 ⇒ "
              f"不同解释器哈希不同属**环境口径**，不是代码变化。"
              f"请用锚定解释器跑闸门（基准命令见 "
              f".tasks/DOING/测试耗时基准-20261020.md）。")
        return 1
    dec = declared_epoch()
    if dec is None:
        got = compute_epoch()
        _fail("CHANGELOG 最新版段**未声明**缓存纪元——自 2026-10-19 起每版必声明"
              "（用户裁定；0.38.1 因缺声明导致变化点无法定位）。")
        print("\n请把下表加进**最新版段**（约定：最后一列 = 当前版值）：\n")
        print("| 项 | 上一版声明 | 当前版实测 |")
        print("|---|---|---|")
        print(f"| 工具数 | - | **{got['tools_count']}** |")
        print(f"| `system_norm_sha256` | - | **`{got['system_norm_sha256'][:16]}…`** |")
        print(f"| `tools_sha256` | - | **`{got['tools_sha256'][:16]}…`** |")
        return 1
    ver, want = dec
    got = compute_epoch()
    bad: list[str] = []
    if str(want.get("tools_count", "")) != str(got["tools_count"]):
        bad.append(f"工具数：声明 {want.get('tools_count')} ≠ 实测 {got['tools_count']}")
    for key in ("system_norm_sha256", "tools_sha256"):
        w = str(want.get(key, ""))[:16]
        g = got[key][:16]
        if not w:
            bad.append(f"{key}：最新版段未声明（值缺失）")
        elif w != g:
            bad.append(f"{key}：声明 {w}… ≠ 实测 {g}…")
    if bad:
        for b in bad:
            _fail(b)
        _fail(f"CHANGELOG「{ver}」节的缓存纪元声明与实际不符"
              f"（修正声明；若本版确有纪元变化须一并更新）")
        return 1
    _ok(f"CHANGELOG「{ver}」缓存纪元与实际一致（工具数 {got['tools_count']}；"
        f"system_norm {got['system_norm_sha256'][:16]}…；"
        f"tools {got['tools_sha256'][:16]}…）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
