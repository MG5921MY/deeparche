#!/usr/bin/env python3
"""快照暂存的**性能与语义契约**守卫（2026-10-15 流水线重构后）。

**缺陷背景**：交互式 CLI"回合结束后打印 cost 缓慢"——根因是每轮
`SnapshotRepo._stage_all()` 在 ~26,000 文件的工作区上耗 **27.4s**，
而 cost 行排在快照之后。

重构后的不变量（本守卫锁死，防回潮）：

  ── 性能（源码级）────────────────────────────────────────────
  P1 **候选集一次取全**：`_candidates` 用 `git status --porcelain -z`
     （一次进程同时给出"已跟踪增删改 + 未跟踪"）。不得回退到
     `ls-files --cached --format=%(objectsize)` 的**全量清单物化**
     （O(工作区)：27k 条逐条 abspath/normcase），也不得回到
     `diff-index` + `ls-files --others` 的**三次进程**方案。
  P2 **不得全量重建索引**：不得再出现 `git rm -r --cached .`
     （清空索引 ⇒ 每轮从零；且使"无变更"永不可判）。
  P3 **不得逐文件 `realpath`**：实测 27k 文件上 `realpath` 单独占 10s
     （每文件一次 readlink）——用 `normcase` + 前缀比较替代。
  P4 **索引收敛单点**：`_sync_index` 必须对不合格/已删项 `rm --cached`
     （只过滤 add 清单会让索引永远留住旧内容——见 B3）。
  P5 **大小上限不再来自类常量**：`MAX_FILE_SIZE` 已删除，改由
     `[snapshot].max_file_size` 驱动（`_eligible` 读 `os.stat` 真实大小）。

  ── 语义（行为级，真跑 git）─────────────────────────────────
  B1 **快照仓库自身不入快照**：`info/exclude` 生效 ⇒ 候选集不含
     `.deeparche/snapshot/**`（旧实现每轮要列举 19~26 条，且只增不减）。
  B2 **无变更早退**：工作区无变更 ⇒ 不产生新提交（返回当前 HEAD）。
  B3 **变不合格的文件移出索引**：文件被加进 `.gitignore` 后其**新内容**
     不得留在快照里（旧实现冻结在旧内容——实测 HEAD 中仍是 `v1`）。
     同时锁死"**排除规则不得缓存在构造期**"——`.gitignore` 是构造之后才写的，
     缓存一次就会让新规则永不生效（本用例正是这么抓到的）。
  B4 **大小上限按磁盘真实大小判定**：文件变大越过上限 ⇒ 移出索引
     （旧实现读 `%(objectsize)` = 已暂存 blob 大小 = **旧值** ⇒ 上限形同失效；
     实测磁盘 3MB / objectsize 1MB ⇒ 放行）。
  B5 **内置排除集生效**：`node_modules/` 等 skip 目录与 `.deeparche/`
     不入快照（`.deeparche/sessions/*.json` 每轮都变——不排除则早退失效）。
  B6 **`gitignore=false` 收进被忽略文件**（用户显式选择"不排除"）。
  B7 **`exclude_mode="replace"` + 空 = 不排除任何路径**（用户明确要求）。

红证（手工）：`_candidates` 换回 `ls-files --cached --format` ⇒ P1 红；
`_sync_index` 去掉 `rm --cached` 分支 ⇒ P4/B3/B4 红；`info/exclude` 不写 ⇒ B1 红。

运行：python tests/test_checkpoint_perf.py
"""

import os
import pathlib
import shutil
import subprocess
import sys
import tempfile

code_dir = pathlib.Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))

from deeparche.tests._test_bootstrap import setup_stdout  # noqa: F401

_SRC = (pathlib.Path(code_dir) / "deeparche" / "product" / "orch"
        / "checkpoint.py")


# ── 源码级工具 ────────────────────────────────────────────────

def _method_body(name: str) -> str:
    """取 `def name(self...)` 的方法体（到下一个 `    def ` 为止）。"""
    text = _SRC.read_text(encoding="utf-8")
    start = text.index(f"    def {name}(self")
    rest = text[start + 10:]
    nxt = rest.find("\n    def ")
    return rest[:nxt] if nxt != -1 else rest


def _code_lines(body: str) -> str:
    """只保留**代码行**——注释与 **docstring** 里都会引用被禁止的写法作说明
    （如 `realpath` / `%(objectsize)`），不剥掉就会误报。"""
    out: list[str] = []
    in_doc = False
    for ln in body.splitlines():
        s = ln.strip()
        n = s.count('"""')
        if in_doc:
            if n:
                in_doc = False
            continue
        if n >= 2:                      # 单行 docstring
            continue
        if n == 1:                      # docstring 起始
            in_doc = True
            continue
        if s.startswith("#"):
            continue
        out.append(ln)
    return "\n".join(out)


# ── 行为级工具（真跑 git）────────────────────────────────────

def _force(func, path, _exc):
    """清只读位后重试——git 对象文件只读，Windows `rmtree` 会拒绝访问。"""
    os.chmod(path, 0o700)
    func(path)


def _new_repo(ws: str, **settings_kw):
    """建仓库（默认 data_dir = `<ws>/.deeparche/snapshot`——**在工作树内**，
    这样自排除（B1）才有意义）。"""
    from deeparche.product.orch.checkpoint import SnapshotRepo, SnapshotSettings
    return SnapshotRepo(ws, settings=SnapshotSettings(**settings_kw))


def _tree(repo) -> set:
    """快照仓库 HEAD 树里的全部路径。"""
    code, out, _ = repo._git("ls-tree", "-r", "--name-only", "HEAD")
    assert code == 0, "ls-tree 失败"
    return {ln.strip().replace("\\", "/") for ln in out.splitlines() if ln.strip()}


class _Ws:
    """临时工作区（进出自动清理，容忍只读对象文件）。"""

    def __enter__(self) -> str:
        self.path = tempfile.mkdtemp(prefix="dcperf_")
        return self.path

    def __exit__(self, *_exc) -> None:
        shutil.rmtree(self.path, onerror=_force)


def _write(ws: str, rel: str, text: str) -> None:
    full = os.path.join(ws, rel)
    os.makedirs(os.path.dirname(full), exist_ok=True)
    with open(full, "w", encoding="utf-8") as fh:
        fh.write(text)


# ── P1~P5 源码契约 ────────────────────────────────────────────

def test_p1_candidates_single_git_call():
    """P1：候选集用 `git status` 一次取全；不得物化全量清单。"""
    body = _method_body("_candidates")
    code = _code_lines(body)
    assert '"status"' in code and "--porcelain=v1" in code, \
        "`_candidates` 必须用 `git status --porcelain=v1 -z` 一次取全候选集"
    assert "--untracked-files=all" in code, \
        "`_candidates` 必须带 --untracked-files=all（否则漏未跟踪新文件）"
    assert "--no-renames" in code, \
        "`_candidates` 必须带 --no-renames（确定性：重命名呈现为 D+A）"
    assert "--format=" not in code, \
        "`_candidates` 不得物化全量清单（--format=%(objectsize) 是 O(工作区) 的老路）"
    assert "diff-index" not in code, \
        "`_candidates` 不得回到 diff-index + ls-files --others 的三次进程方案"
    print("✅ P1 候选集一次 git 进程取全（git status --porcelain -z）")


def test_p2_no_index_wipe():
    """P2：不得再用 `git rm -r --cached .` 全量重建索引。"""
    text = _SRC.read_text(encoding="utf-8")
    assert '"rm", "-r", "--cached"' not in text, \
        "不得再全量重建索引（清空索引 ⇒ 每轮从零 + 无变更永不可判）"
    print("✅ P2 未全量重建索引（无 rm -r --cached）")


def test_p3_no_per_file_realpath():
    """P3：合格判定不得逐文件 `realpath`（27k 文件上占 10s）。"""
    for name in ("_stage_all", "_candidates", "_eligible"):
        code = _code_lines(_method_body(name))
        assert "realpath" not in code, \
            f"`{name}` 不得逐文件 realpath（用 normcase + 前缀比较）"
    code = _code_lines(_method_body("_in_snapshot_repo"))
    assert "normcase" in code, "`_in_snapshot_repo` 应以 normcase 做前缀判定"
    print("✅ P3 未逐文件 realpath（normcase 前缀判定）")


def test_p4_index_convergence():
    """P4：`_sync_index` 必须把不合格/已删项移出索引（rm --cached）。"""
    code = _code_lines(_method_body("_sync_index"))
    assert '"rm", "--cached"' in code, \
        "`_sync_index` 必须对不合格/已删项 `rm --cached`（否则索引留住旧内容）"
    assert "--ignore-unmatch" in code, \
        "`rm --cached` 需 --ignore-unmatch（未入索引的路径不该报错）"
    assert "--pathspec-from-file=-" in code, \
        "pathspec 需经 stdin 传入（argv 会超 Windows 命令行上限）"
    print("✅ P4 索引收敛单点（不合格与已删 rm --cached）")


def test_p5_size_limit_is_config_driven():
    """P5：大小上限不再来自类常量，改由 `[snapshot].max_file_size` 驱动。"""
    text = _SRC.read_text(encoding="utf-8")
    assert "MAX_FILE_SIZE" not in text, \
        "类常量 MAX_FILE_SIZE 应已删除（上限改由配置驱动——默认 0=不限）"
    code = _code_lines(_method_body("_eligible"))
    assert "max_file_size" in code and "os.stat" in code, \
        "`_eligible` 必须用 os.stat 的**磁盘真实大小**与 max_file_size 比较"
    assert "%(objectsize)" not in code, \
        "不得用 %(objectsize)（那是已暂存 blob 的旧大小 ⇒ 上限失效）"
    print("✅ P5 大小上限配置驱动 + 磁盘真实大小判定")


# ── B1~B7 行为契约 ────────────────────────────────────────────

def test_b1_snapshot_repo_self_excluded():
    """B1：快照仓库自身不得进候选集（info/exclude 生效）。"""
    with _Ws() as ws:
        repo = _new_repo(ws)
        _write(ws, "a.txt", "a")
        repo.baseline()
        cands = repo._candidates()
        assert not any(c.startswith(".deeparche/snapshot") for c in cands), \
            f"候选集不应含快照仓库自身（实测会只增不减）: {cands[:5]}"
        assert not any(p.startswith(".deeparche/snapshot") for p in _tree(repo)), \
            "快照仓库自身不得进快照"
    print("✅ B1 快照仓库自身已排除（info/exclude）")


def test_b2_no_change_early_exit():
    """B2：无变更 ⇒ 不产生新提交（返回当前 HEAD）。"""
    with _Ws() as ws:
        repo = _new_repo(ws)
        _write(ws, "a.txt", "a")
        base = repo.baseline()
        assert repo._candidates() == [], "无变更时候选集必须为空（早退的前提）"
        assert repo.checkpoint("turn-1") == base, \
            "无变更时不得产生新提交（否则每轮多一个空快照）"
    print("✅ B2 无变更早退（不产生新提交）")


def test_b3_became_ignored_leaves_index():
    """B3：文件变被忽略后，新内容不得留在快照（旧实现冻结在旧内容）。"""
    with _Ws() as ws:
        repo = _new_repo(ws)
        _write(ws, "keep.txt", "v1")
        repo.baseline()
        assert "keep.txt" in _tree(repo)
        _write(ws, ".gitignore", "keep.txt\n")
        _write(ws, "keep.txt", "v2")
        repo.checkpoint("turn-2")
        assert "keep.txt" not in _tree(repo), \
            "被忽略的文件必须移出索引（不得冻结在旧内容 v1）"
    print("✅ B3 变被忽略 ⇒ 移出索引（不再冻结旧内容）")


def test_b4_size_limit_uses_real_disk_size():
    """B4：越过上限的文件必须移出索引（真实磁盘大小，不是旧 blob 大小）。"""
    with _Ws() as ws:
        repo = _new_repo(ws, max_file_size=2 * 1024 * 1024)
        _write(ws, "big.txt", "a" * (1024 * 1024))
        repo.baseline()
        assert "big.txt" in _tree(repo), "1MB 在上限内应入快照"
        _write(ws, "big.txt", "b" * (3 * 1024 * 1024))
        repo.checkpoint("turn-2")
        assert "big.txt" not in _tree(repo), \
            "变大越过上限必须移出索引（旧实现读 %(objectsize)=旧值 ⇒ 放行）"
    print("✅ B4 上限按磁盘真实大小判定（越限移出索引）")


def test_b5_builtin_excludes_effective():
    """B5：内置排除集（skip 目录 + `.deeparche/`）生效。"""
    with _Ws() as ws:
        repo = _new_repo(ws)
        _write(ws, "src/m.py", "m")
        _write(ws, "node_modules/x.js", "x")
        repo.baseline()
        tree = _tree(repo)
        assert "src/m.py" in tree, "普通源文件必须入快照"
        assert not any(p.startswith("node_modules/") for p in tree), \
            "内置 skip 目录（node_modules）不得入快照"
        assert not any(p.startswith(".deeparche/") for p in tree), \
            ".deeparche/ 不得入快照（sessions/*.json 每轮都变 ⇒ 早退会失效）"
    print("✅ B5 内置排除集生效（node_modules / .deeparche）")


def test_b6_gitignore_off_collects_ignored():
    """B6：`gitignore=false` ⇒ 被忽略的文件也进快照（用户显式选择"不排除"）。"""
    with _Ws() as ws:
        repo = _new_repo(ws, gitignore=False)
        _write(ws, ".gitignore", "ig.txt\n")
        _write(ws, "ig.txt", "x")
        repo.baseline()
        assert "ig.txt" in _tree(repo), \
            "gitignore=false 时被忽略文件应收进快照（git add -f 路径）"
    print("✅ B6 gitignore=false 收进被忽略文件")


def test_b7_replace_empty_means_nothing_excluded():
    """B7：`exclude_mode=\"replace\"` + 空 exclude = 不排除任何路径。"""
    from deeparche.product.orch.checkpoint import SnapshotSettings
    assert SnapshotSettings(exclude_mode="replace",
                            exclude=()).exclude_patterns() == [], \
        "replace + 空列表必须表示**不排除任何路径**（用户明确要求）"
    ext = SnapshotSettings().exclude_patterns()
    assert "node_modules/" in ext, "extend（默认）必须含内置 skip 目录"
    assert ".deeparche/" in ext, "extend（默认）必须含本地级目录"
    print("✅ B7 replace + 空 = 不排除（extend 含内置集）")


def test_b8_config_parsing_and_warnings():
    """配置解析单点：默认档 + 非法值回退（fail-visible）。"""
    import warnings
    from deeparche.product.orch.checkpoint import resolve_snapshot_settings
    d = resolve_snapshot_settings(None)
    assert (d.enabled, d.max_file_size, d.gitignore) == (True, 0, True), \
        "默认档必须是：启用 / 不限大小 / 加载 .gitignore"
    assert (d.max_files, d.max_total_bytes, d.stage_timeout_s,
            d.on_failure) == (0, 0, 30, "skip"), \
        "启动边界默认：预算不限 / 超时 30 / 失败降级 skip"
    assert d.exclude_mode == "extend"
    with warnings.catch_warnings(record=True) as got:
        warnings.simplefilter("always")
        bad = resolve_snapshot_settings(
            {"snapshot": {"max_file_size": "big", "exclude_mode": "nope",
                          "enabled": "yes"}})
    assert bad.max_file_size == 0 and bad.exclude_mode == "extend" \
        and bad.enabled is True, "非法值必须回退默认"
    assert len(got) >= 3, f"非法取值必须**可见告警**（fail-visible），实际 {len(got)} 条"
    with warnings.catch_warnings(record=True):
        warnings.simplefilter("always")
        bad2 = resolve_snapshot_settings({"snapshot": {
            "max_files": -1, "max_total_bytes": "x",
            "stage_timeout_s": 0, "on_failure": "nope"}})
    assert (bad2.max_files, bad2.max_total_bytes, bad2.stage_timeout_s,
            bad2.on_failure) == (0, 0, 30, "skip"), bad2
    print("✅ B8 配置解析单点（默认档 + 启动边界键 + 非法值可见回退）")


def test_b9_tracked_under_excluded_dir_survives_baseline():
    """B9（2026-10-16 **启动崩溃**回归锁）：**已跟踪**于内置排除目录下的文件，
    不得让 `baseline()` 崩，且必须被移出索引。

    实测崩溃（用户报障）：`.deeparche/` 下**已跟踪**的文件被改后 —— git 认它被忽略
    （`info/exclude` 正是我们自己写的）而 Python 判它合格 ⇒ 交给 `git add` ⇒ git
    拒绝（`The following paths are ignored …`）⇒ `_add_batch` 抛 ⇒ **装配失败、
    CLI 起不来**。

    根因：`_load_exclude_rules` 只用了 `settings.exclude`（用户追加）、**漏了内置集**
    ⇒ 「排除集」的两个消费者（`info/exclude` 与 Python 判定）**来源不同** ⇒ 对同一
    路径给出相反结论。本用例锁：① 不崩；② 该路径移出索引；③ 真源码不被误删。
    """
    with _Ws() as ws:
        _write(ws, "keep.txt", "k")
        _write(ws, ".deeparche/sessions/a.json", "s1")
        # 阶段 1：不排除 .deeparche（replace + 空）⇒ 它先进了索引
        old = _new_repo(ws, exclude_mode="replace", exclude=())
        old.baseline()
        assert ".deeparche/sessions/a.json" in _tree(old), "前置：应先进索引"

        # 阶段 2：默认设置（.deeparche/ 属内置排除集）+ 改动该文件
        _write(ws, ".deeparche/sessions/a.json", "s2")
        new = _new_repo(ws)
        new.baseline()                       # 修复前：这里 RuntimeError
        tree = _tree(new)
        assert ".deeparche/sessions/a.json" not in tree, \
            "被内置排除集覆盖的路径必须移出索引（否则快照仍收录它）"
        assert "keep.txt" in tree, "真源码不得被误删"
    print("✅ B9 已跟踪于排除目录下 ⇒ 不崩且移出索引")


def test_b10_git_extra_ignore_is_a_floor():
    """B10（**git 忽略下限**回归锁）：git 侧我们枚举不到的忽略来源，不得让
    `baseline()` 崩。

    此处用 `core.excludesFile`（快照仓库自身的 local config）模拟——我们的
    `_exclude_rules` 根本不知道它，但 `git add` 会拒。`_git_ignored` 直接问 git，
    因此这类"未知来源"也拦得住。
    """
    with _Ws() as ws:
        _write(ws, "keep.txt", "k")
        _write(ws, "secret.txt", "s1")
        old = _new_repo(ws, exclude_mode="replace", exclude=())
        old.baseline()
        assert "secret.txt" in _tree(old), "前置：应先进索引"

        _write(ws, "_extra_excludes", "secret.txt\n")
        repo = _new_repo(ws, exclude_mode="replace", exclude=())
        repo._git("config", "core.excludesFile",
                  os.path.join(ws, "_extra_excludes"))
        _write(ws, "secret.txt", "s2")       # 已跟踪 + 已改 ⇒ 是候选
        repo.baseline()                      # 修复前：git add 被拒 ⇒ 崩
        tree = _tree(repo)
        assert "secret.txt" not in tree, "git 认为被忽略的路径不得留在索引"
        assert "keep.txt" in tree, "真源码不得被误删"
    print("✅ B10 git 忽略下限（未知来源也不崩）")


def test_b11_stale_tracked_ignored_is_swept():
    """B11（**有界全量收敛**回归锁）：规则变化后，**未变更**的"已跟踪 + 被忽略"
    路径也要被移出索引。

    为什么单独锁：增量算法只重判**变更集**里的路径 ⇒ 残留会一直留在索引里
    （2026-10-16 在 `tmp_harness` 实测残留 **354 条 `.deeparche/**`**，含
    `.deeparche/.env`）⇒ 索引不再等于合格集合、且这些内容仍被快照收录。
    """
    with _Ws() as ws:
        _write(ws, "keep.txt", "k")
        _write(ws, ".deeparche/sessions/a.json", "s1")
        old = _new_repo(ws, exclude_mode="replace", exclude=())
        old.baseline()
        assert ".deeparche/sessions/a.json" in _tree(old), "前置：应先进索引"

        # 换默认设置（.deeparche/ 进内置集）——**一个文件都不改**
        new = _new_repo(ws)
        new.baseline()
        assert ".deeparche/sessions/a.json" not in _tree(new), \
            "规则变化后，未变更的残留也必须被收敛掉"
        assert "keep.txt" in _tree(new)
    print("✅ B11 有界全量收敛（规则变化 ⇒ 未变更的残留也移出索引）")


def test_b12_text_encodings_single_source():
    """B12（P4 / PLAN-371）：`[tools.file]` 编码策略由 product 解析注入快照仓库。

    - `build_snapshot_repo` 从完整 toml_config 取 `[tools.file].text_encodings`；
    - 默认 = 只认 UTF-8（空元组）；
    - 非法 codec / 非字符串数组 / 字符串类型在构造前 fail-visible。
    """
    from deeparche.product.orch.checkpoint import SnapshotRepo, build_snapshot_repo
    with _Ws() as ws:
        repo = build_snapshot_repo(
            ws, {"tools": {"file": {"text_encodings": ["gbk"]}}})
        assert repo.text_encodings == ("gbk",), repo.text_encodings
        _write(ws, "a.txt", "a")
        base = repo.baseline()
        with open(os.path.join(ws, "gbk.txt"), "wb") as fh:
            fh.write("中文\n".encode("gbk"))
        patch = repo.diff_text(base, path="gbk.txt", include_untracked=True)
        assert "+中文" in patch and "\ufffd" not in patch, patch

        plain = build_snapshot_repo(
            ws, None, data_dir=os.path.join(ws, ".snap-plain"))
        assert plain.text_encodings == (), "默认只认 UTF-8/BOM"

        for bad in (["no_such_codec"], "gbk", [1]):
            try:
                build_snapshot_repo(
                    ws, {"tools": {"file": {"text_encodings": bad}}},
                    data_dir=os.path.join(ws, ".snap-bad"))
            except ValueError as exc:
                assert "text_encodings" in str(exc), (bad, exc)
            else:
                raise AssertionError(f"非法 text_encodings 必须 fail-visible: {bad!r}")

        for bad in (("no_such_codec",), "gbk"):
            try:
                SnapshotRepo(ws, data_dir=os.path.join(ws, ".snap-direct"),
                             text_encodings=bad)
            except ValueError as exc:
                assert "text_encodings" in str(exc), (bad, exc)
            else:
                raise AssertionError(
                    f"SnapshotRepo 必须校验 text_encodings: {bad!r}")
    print("✅ B12 编码策略单源注入（[tools.file] → SnapshotRepo；非法 fail-visible）")


def test_t13_turn_start_end_capture_cost_within_2x():
    """T13（PLAN-000500 5.3）：start+end 相对旧 end-only ≤ 2x capture。

    合成工作区覆盖三档规模（小 6 / 中 400 / 大 1600 seed 文件；每轮变更
    2 文件）。每档：
    - 每轮 start/end **各恰好一次** capture（调用计数）；
    - 无变更回合仍两次 capture，但 B2 早退 ⇒ HEAD 不前进；
    - wall time 取 warm-up + 2 次测量 min；比值 ≤ 2.0（不放宽断言）。
    """
    import time
    from types import SimpleNamespace
    from deeparche.product.orch.checkpoint import SnapshotRepo
    from deeparche.product.orch.revert import (
        begin_turn_snapshot, record_turn_snapshot)

    def _bench(seed_count: int, rounds: int) -> tuple[float, float, float]:
        with _Ws() as ws:
            for i in range(seed_count):
                _write(ws, f"seed{i:04d}.txt", f"seed-{i}\n")
            repo = SnapshotRepo(
                ws, data_dir=os.path.join(ws, ".snap-turnperf"))
            if not repo.available:
                print("  [跳过] git 不可用")
                return 0.0, 0.0, 0.0
            repo.baseline()
            comp = SimpleNamespace(checkpoint=repo)
            calls = {"n": 0}
            orig = repo.checkpoint

            def counting(label):
                calls["n"] += 1
                return orig(label)

            repo.checkpoint = counting  # type: ignore[method-assign]
            cp = {"baseline": ""}
            begin_turn_snapshot(cp, comp, 1)
            _write(ws, "turn-a.txt", "a1")
            record_turn_snapshot(cp, comp, 1)
            assert calls["n"] == 2, f"一轮应恰好两次 capture，实际 {calls['n']}"
            assert cp["turns"][0]["status"] == "complete"
            # 无变更回合：仍 2 次 capture，但 B2 早退（HEAD 不变）。
            head_before = repo._git("rev-parse", "HEAD")[1].strip()
            begin_turn_snapshot(cp, comp, 2)
            record_turn_snapshot(cp, comp, 2)
            head_after = repo._git("rev-parse", "HEAD")[1].strip()
            assert calls["n"] == 4, "无变更回合也必须恰好两次 capture"
            assert head_after == head_before, "B2 早退：无变更不得前进 HEAD"
            assert cp["turns"][1]["status"] == "complete"
            calls["n"] = 0

            def _pair_rounds() -> float:
                t0 = time.perf_counter()
                for i in range(rounds):
                    seq = 100 + i
                    begin_turn_snapshot(cp, comp, seq)
                    _write(ws, "turn-a.txt", f"a{i + 2}")
                    _write(ws, "turn-b.txt", f"b{i + 2}")
                    record_turn_snapshot(cp, comp, seq)
                return time.perf_counter() - t0

            def _end_only_rounds(prev: str) -> float:
                t0 = time.perf_counter()
                for i in range(rounds):
                    _write(ws, "turn-a.txt", f"a{i + 2}")
                    _write(ws, "turn-b.txt", f"b{i + 2}")
                    h = repo.checkpoint(f"end-only-{i}")
                    if prev:
                        repo.diff_files(prev, h)
                    prev = h
                return time.perf_counter() - t0

            prev = repo.checkpoint("end-only-base")
            _pair_rounds()
            _end_only_rounds(prev)  # 预热
            pair_times: list[float] = []
            end_times: list[float] = []
            for _ in range(2):
                pair_times.append(_pair_rounds())
                end_times.append(_end_only_rounds(prev))
            pair = min(pair_times)
            end = min(end_times)
            ratio = pair / end if end > 0 else float("inf")
            assert ratio <= 2.0, (
                f"start+end 超 2x capture（{seed_count} seed）："
                f"pair={pair:.3f}s end={end:.3f}s ratio={ratio:.2f}")
            return ratio, pair, end

    for label, seeds, rounds in (
            ("小", 6, 3), ("中", 400, 2), ("大", 1600, 1)):
        ratio, pair, end = _bench(seeds, rounds)
        print(f"✅ T13 {label}工作区（{seeds} seed）：ratio={ratio:.2f} "
              f"≤ 2.0（pair={pair:.3f}s / end={end:.3f}s；恰 2 capture/轮）")


def test_b13_baseline_survives_external_delete():
    """B13：已快照文件被外部删除后 baseline 不失败（不得 git add 不存在路径）；
    删除项从基线树收敛移除，忽略/未跟踪的现存用户文件保持不动。"""
    with _Ws() as ws:
        repo = _new_repo(ws)
        _write(ws, "keep.txt", "k")
        _write(ws, "gone.txt", "g")
        _write(ws, "other.txt", "o")
        _write(ws, ".gitignore", "ignored.txt\n")
        _write(ws, "ignored.txt", "ig")
        h1 = repo.baseline()
        assert h1
        tree1 = _tree(repo)
        assert {"keep.txt", "gone.txt", "other.txt"} <= tree1, tree1
        os.unlink(os.path.join(ws, "gone.txt"))
        h2 = repo.baseline()
        assert h2 and repo.last_baseline and repo.last_baseline.available \
            and repo.last_baseline.commit == h2, \
            f"external delete 后 baseline 必须成功: {repo.last_baseline!r}"
        tree2 = _tree(repo)
        assert "keep.txt" in tree2 and "other.txt" in tree2, tree2
        assert "gone.txt" not in tree2, "已删除文件应从基线树移除"
        assert os.path.exists(os.path.join(ws, "ignored.txt")), \
            "忽略文件不得被 baseline 删除"
        assert os.path.exists(os.path.join(ws, "keep.txt"))
        # 旧基线仍可恢复被外部删除的文件（无数据丢失）。
        rev = repo.revert(h1, ["gone.txt"])
        assert not rev.failed, rev
        assert os.path.exists(os.path.join(ws, "gone.txt"))
        with open(os.path.join(ws, "gone.txt"), encoding="utf-8") as fh:
            assert fh.read() == "g"
        # 新 repo 实例（重启）同样收敛成功。
        repo2 = _new_repo(ws)
        h3 = repo2.baseline()
        assert h3 and repo2.last_baseline \
            and repo2.last_baseline.commit == h3, repo2.last_baseline
    print("✅ B13 外部删除已快照文件：baseline 成功收敛（不删用户/忽略文件）")


if __name__ == "__main__":
    setup_stdout()
    tests = [test_p1_candidates_single_git_call, test_p2_no_index_wipe,
             test_p3_no_per_file_realpath, test_p4_index_convergence,
             test_p5_size_limit_is_config_driven,
             test_b1_snapshot_repo_self_excluded, test_b2_no_change_early_exit,
             test_b3_became_ignored_leaves_index,
             test_b4_size_limit_uses_real_disk_size,
             test_b5_builtin_excludes_effective,
             test_b6_gitignore_off_collects_ignored,
             test_b7_replace_empty_means_nothing_excluded,
             test_b8_config_parsing_and_warnings,
             test_b9_tracked_under_excluded_dir_survives_baseline,
             test_b10_git_extra_ignore_is_a_floor,
             test_b11_stale_tracked_ignored_is_swept,
             test_b12_text_encodings_single_source,
             test_b13_baseline_survives_external_delete,
             test_t13_turn_start_end_capture_cost_within_2x]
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
        print(f"\n快照契约: {len(tests) - failed}/{len(tests)} 通过，{failed} 失败")
        sys.exit(1)
    print(f"\n快照性能与语义契约全部通过 ✅（{len(tests)} 项）")
