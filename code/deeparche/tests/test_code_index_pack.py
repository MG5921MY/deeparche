#!/usr/bin/env python3
"""批3 code_index 产品包测试（2026-09-21）。

覆盖：
1. packs 注册与总闸（product_packs=false → 不注册）；元数据（network/writes）；
2. 未配置 [tools.code_index] → 可见错误（不静默）；status 显示未配置；
3. 参数/配置校验 fail-visible（action/text/top_k/chunk_overlap/min_score）；
4. Mock embedding HTTP：index → status → query（path:行区间 + score + 片段，
   语义命中排第一）→ reset；增量复用（二次 index 零新嵌入）；
   skip 约定（.git/二进制/超大文件——计数可见）；
5. 不泄漏 key（输出/manifest 均不含凭证值）；description 稳定契约；
6. 扫描遵守工作区 ignore 文件（`.gitignore` 命中目录**整树跳过**——与文件工具同源）；
7. 工具 schema 面（2 参数；进产品工具面——与 scaffold 同类集成）；
8. `/code_index` 命令面（**包自持**：同源注册 + 随总闸消失 + 同一实现）。

运行：python tests/test_code_index_pack.py
"""

import atexit
import contextlib
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._config_fixture import write_config
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402,F401

from deeparche.core.environment import NO_WINDOW_FLAGS  # noqa: E402
from deeparche.core.tools import ToolRegistry  # noqa: E402
from deeparche.product.tools.registry import register_product_tools  # noqa: E402

_KEY_ENV = "CI_TEST_KEY"
_KEY_VALUE = "test-code-index-key"

# EmbeddingClient 本身无状态、可跨调用复用（协议契约）；测试进程内按配置
# 复用同一真实 OpenAI/httpx 客户端，避免 16+ 次重复构造。ToolHost 子进程
# 不继承该补丁，仍走真实进程/IPC 路径。
import deeparche.protocols.vector as _vector_protocol  # noqa: E402

_ORIG_EMBEDDING_CLIENT = _vector_protocol.EmbeddingClient
_EMBEDDING_CLIENTS: dict[tuple, object] = {}


def _cached_embedding_client(*args, **kwargs):
    if kwargs.get("client") is not None:
        return _ORIG_EMBEDDING_CLIENT(*args, **kwargs)
    key = (
        str(kwargs.get("base_url") or ""),
        str(kwargs.get("api_key") or ""),
        str(kwargs.get("model") or ""),
        float(kwargs.get("timeout") or 30.0),
    )
    client = _EMBEDDING_CLIENTS.get(key)
    if client is None:
        client = _ORIG_EMBEDDING_CLIENT(*args, **kwargs)
        _EMBEDDING_CLIENTS[key] = client
    return client


_vector_protocol.EmbeddingClient = _cached_embedding_client


# ============================================================
# 本地假 embedding 服务（确定性向量：词袋哈希 → 8 维归一化）
# ============================================================

def _vec(text: str) -> list[float]:
    dim = 8
    buckets = [0.0] * dim
    for token in (text or "").lower().split():
        token = "".join(ch for ch in token if ch.isalnum() or ch == "_")
        if not token:
            continue
        h = int(hashlib.sha1(token.encode()).hexdigest(), 16)
        buckets[h % dim] += 1.0
    norm = math.sqrt(sum(x * x for x in buckets)) or 1.0
    return [x / norm for x in buckets]


class _EmbedHandler(BaseHTTPRequestHandler):
    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length", 0))
        payload = json.loads(self.rfile.read(length).decode("utf-8"))
        inputs = payload.get("input") or []
        if isinstance(inputs, str):
            inputs = [inputs]
        data = [{"index": i, "embedding": _vec(t)} for i, t in enumerate(inputs)]
        body = json.dumps({"data": data}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):  # 静音
        pass


# 会话级共享 HTTP server（2026-11-20 Wave3.6）。每个测试块新建/关闭
# HTTPServer 会在 Windows 上放大 shutdown/keep-alive 等待；handler 无状态，
# 共享同一 loopback server 即可。进程退出只关闭 socket，不 join 线程。
_EMBED_SERVER = None
_EMBED_URL = ""


def _serve_embed_server(server) -> None:
    # 进程退出由 atexit 关闭 socket；selector 随后抛的 Windows 10038
    # 是预期收尾，不打印 traceback，也不阻塞 join。
    try:
        server.serve_forever()
    except OSError:
        pass


def _ensure_embed_server() -> str:
    global _EMBED_SERVER, _EMBED_URL
    if _EMBED_SERVER is None:
        server = HTTPServer(("127.0.0.1", 0), _EmbedHandler)
        thread = threading.Thread(
            target=_serve_embed_server, args=(server,), daemon=True)
        thread.start()
        _EMBED_SERVER = server
        _EMBED_URL = f"http://127.0.0.1:{server.server_address[1]}"
        atexit.register(_close_embed_server)
    return _EMBED_URL


def _close_embed_server() -> None:
    server = _EMBED_SERVER
    if server is None:
        return
    try:
        server.socket.close()
    except OSError:
        pass


@contextlib.contextmanager
def _embed_server():
    yield _ensure_embed_server()


# ============================================================
# 工作区夹具
# ============================================================

def _workdir(base_url: str | None = None, code_cfg: str = "") -> Path:
    work = Path(tempfile.mkdtemp(prefix="code_index_")).resolve()
    section = ""
    if base_url:
        section = (f'\n[tools.code_index]\nbase_url = "{base_url}"\n'
                   f'model = "mock-embed"\napi_key = "${{{_KEY_ENV}}}"\n'
                   + code_cfg)
    elif code_cfg:
        section = "\n[tools.code_index]\n" + code_cfg
    write_config(work, "deeparche.toml",
        '[agent]\nprovider = "fake"\nmodel = "m"\n\n'
        '[providers.fake]\nbase_url = "https://fake.invalid/v1"\n'
        'api_key = "${CI_FAKE_KEY}"\nprotocol = "compatible"\n'
        'default_model = "m"\n' + section, encoding="utf-8")
    (work / "src").mkdir()
    (work / "src" / "alpha.py").write_text(
        "# zetaquartz 重试与退避逻辑\n"
        "def retry_with_backoff(attempts):\n"
        "    return [attempts * 2 ** i for i in range(3)]\n",
        encoding="utf-8")
    (work / "src" / "beta.py").write_text(
        "# 普通工具函数\ndef add(a, b):\n    return a + b\n", encoding="utf-8")
    (work / ".git").mkdir()
    (work / ".git" / "hidden.py").write_text(
        "zetaquartz should never be indexed\n", encoding="utf-8")
    # 二进制伪装成 .py（进 include 面——应被 NUL 嗅探跳过并计数）
    (work / "bin.py").write_bytes(b"\x00\x01\x02" * 100)
    (work / "huge.py").write_text("x = 1\n" * 60000, encoding="utf-8")
    return work


def _tools_cfg(work: Path) -> dict:
    from deeparche.product.orch.config import load_config
    return (load_config(str(work)) or {}).get("tools") or {}


def _tool_fn(work: Path):
    from deeparche.product.tools.packs.code_index import entry as code_entry
    cfg = _tools_cfg(work)
    return lambda **kwargs: code_entry.run_action(
        tools_config=cfg, **kwargs)


@contextlib.contextmanager
def _with_key():
    old = os.environ.get(_KEY_ENV)
    os.environ[_KEY_ENV] = _KEY_VALUE
    try:
        yield
    finally:
        if old is None:
            os.environ.pop(_KEY_ENV, None)
        else:
            os.environ[_KEY_ENV] = old
# ============================================================
# 测试
# ============================================================

def test_registration_and_gate():
    """packs 注册与总闸；元数据（network_access/writes_local）。"""
    work = tempfile.mkdtemp(prefix="ci_reg_")
    reg = ToolRegistry()
    register_product_tools(reg, work_dir=work)
    assert "code_index" in reg.names, "code_index 应经 packs P2 注册"
    td = reg._tools["code_index"]
    assert td.network_access and td.writes_local and td.risk_level == "medium"
    assert td.run_mode == "process", td.run_mode
    assert str(td.process_entry or "").endswith(":process_entry"), td.process_entry
    reg_off = ToolRegistry()
    register_product_tools(reg_off, work_dir=work,
                           tools_config={"product_packs": False})
    assert "code_index" not in reg_off.names, "总闸关闭仍注册"
    assert not re.search(r"\d{2,}", td.description), td.description
    print("✅ packs 注册与总闸（元数据 network/writes/medium；描述稳定）")


def test_unconfigured_visible():
    """未配置 [tools.code_index] → index/query 可见错误；status 显示未配置。"""
    work = _workdir(None)
    fn = _tool_fn(work)
    out = fn(action="index", work_dir=str(work))
    assert out.startswith("错误") and "base_url" in out, out
    out2 = fn(action="query", text="x", work_dir=str(work))
    assert out2.startswith("错误") and "base_url" in out2, out2
    status = fn(action="status", work_dir=str(work))
    assert "未配置" in status and "索引: 不存在" in status, status
    print("✅ 未配置可见（index/query 报错引导；status 显示未配置）")


def test_param_and_config_validation():
    """参数/配置校验 fail-visible。"""
    work = _workdir("http://127.0.0.1:1")
    fn = _tool_fn(work)
    assert fn(action="noop", work_dir=str(work)).startswith("错误")
    assert "text" in fn(action="query", work_dir=str(work))
    for code_cfg, label in (("top_k = 0\n", "top_k"),
                            ("chunk_overlap = 60\n", "overlap"),
                            ("min_score = 1.5\n", "min_score"),
                            ("batch = -1\n", "batch")):
        w = _workdir("http://127.0.0.1:1", code_cfg)
        f = _tool_fn(w)
        out = f(action="index", work_dir=str(w))
        assert out.startswith("错误"), (label, out)
    print("✅ 参数/配置校验（action/text/top_k/overlap/min_score/batch）")


def test_full_flow_with_mock_embedding():
    """index → status → query → reset；增量复用；skip 约定；key 不泄漏。"""
    with _embed_server() as base_url, _with_key():
        work = _workdir(base_url)
        fn = _tool_fn(work)
        # ① index
        out = fn(action="index", work_dir=str(work))
        assert out.startswith("✅ 索引完成"), out
        assert "二进制文件" in out and "超过 max_file_bytes" in out, out
        assert _KEY_VALUE not in out, "输出泄漏 key"
        manifest = json.loads(
            (work / ".deeparche" / "code_index" / "manifest.json").read_text(
                encoding="utf-8"))
        files = set(manifest["files"])
        assert "src/alpha.py" in files and "src/beta.py" in files, files
        assert not any(f.startswith(".git/") for f in files), \
            ".git 应在 skip 约定内"
        assert "huge.py" not in files, "超大文件应跳过"
        assert _KEY_VALUE not in json.dumps(manifest), "manifest 泄漏 key"
        index_dir = work / ".deeparche" / "code_index"
        manifest_path = index_dir / "manifest.json"
        old_gen_id = manifest["generation"]
        old_gen_dir = index_dir / "generations" / old_gen_id
        vectors_path = old_gen_dir / "vectors.f32"
        idx_path = old_gen_dir / "faiss.index"
        assert manifest["format_version"] == 3
        assert old_gen_id.startswith("gen-")
        assert old_gen_dir.is_dir() and vectors_path.is_file()
        assert not (index_dir / "vectors.f32").exists()
        assert manifest["vector_bytes"] == vectors_path.stat().st_size
        assert len(manifest["vector_sha256"]) == 64
        assert manifest["index"]["format"] == "faiss-flatip-v1"
        assert manifest["index"]["count"] == len(manifest["chunks"])
        assert manifest["index"]["dim"] == manifest["dim"]
        assert manifest["index"]["model"] == manifest["model"]
        assert manifest["index"]["base_url"] == manifest["base_url"]
        assert idx_path.is_file(), "faiss sidecar 未生成"
        assert manifest["index"]["bytes"] == idx_path.stat().st_size
        assert manifest["index"]["sha256"] == hashlib.sha256(
            idx_path.read_bytes()).hexdigest()
        assert not list(index_dir.rglob(".tmp-*")), "临时 generation 未清理"
        assert not list(index_dir.glob(".manifest-*")), "临时 manifest 未清理"

        # ② 增量复用（同模型重跑——零新嵌入；旧 generation 提交后清理）
        out2 = fn(action="index", work_dir=str(work))
        assert "新嵌入 0" in out2 and "复用" in out2, out2
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        gen_id = manifest["generation"]
        gen_dir = index_dir / "generations" / gen_id
        idx_path = gen_dir / "faiss.index"
        vectors_path = gen_dir / "vectors.f32"
        assert gen_id != old_gen_id
        assert gen_dir.is_dir() and idx_path.is_file()
        assert not (index_dir / "generations" / old_gen_id).exists()

        # ③ status
        st = fn(action="status", work_dir=str(work))
        assert "索引: 就绪" in st and "块数:" in st, st
        assert f"generation: {gen_id}" in st and "FAISS: 就绪" in st, st
        assert _KEY_VALUE not in st, "status 泄漏 key"

        # ③b 提交窗口并发查询：commit 被阻塞时旧 generation 可查，释放后新可查
        from deeparche.product.tools.packs.code_index import entry as mod
        commit_ready = threading.Event()
        commit_release = threading.Event()
        original_commit = mod._commit_manifest
        index_results = []

        def _blocked_commit(index_dir, manifest):
            commit_ready.set()
            if not commit_release.wait(10):
                raise RuntimeError("test commit release timeout")
            return original_commit(index_dir, manifest)

        def _index_thread():
            index_results.append(fn(action="index", work_dir=str(work)))

        mod._commit_manifest = _blocked_commit
        th = threading.Thread(target=_index_thread)
        th.start()
        try:
            assert commit_ready.wait(10), "index 未到达 commit 点"
            q_old_window = fn(action="query", text="zetaquartz 重试退避",
                              work_dir=str(work))
            assert "src/alpha.py" in q_old_window, q_old_window
            commit_release.set()
            th.join(10)
        finally:
            commit_release.set()
            th.join(10)
            mod._commit_manifest = original_commit
        assert index_results and index_results[0].startswith("✅"), index_results
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        gen_id = manifest["generation"]
        gen_dir = index_dir / "generations" / gen_id
        idx_path = gen_dir / "faiss.index"
        vectors_path = gen_dir / "vectors.f32"
        q_new_window = fn(action="query", text="zetaquartz 重试退避",
                          work_dir=str(work))
        assert "src/alpha.py" in q_new_window, q_new_window

        # ④ query（语义命中排第一）
        q = fn(action="query", text="zetaquartz 重试退避", work_dir=str(work))
        first = [ln for ln in q.splitlines() if ln.startswith("[1]")]
        assert first and "src/alpha.py" in first[0], q
        assert "score=" in first[0], first[0]
        assert _KEY_VALUE not in q, "query 泄漏 key"
        q2 = fn(action="query", text="完全不存在词汇xyzzy", work_dir=str(work))
        assert q2.startswith("（无命中") or "score=" in q2

        # ④b index 损坏/缺失：必须回退当前 generation 的 exact
        idx_path.write_bytes(b"not-a-faiss-index")
        q_bad = fn(action="query", text="zetaquartz 重试退避",
                   work_dir=str(work))
        assert "src/alpha.py" in q_bad, q_bad
        st_bad = fn(action="status", work_dir=str(work))
        assert "FAISS: 校验失败" in st_bad, st_bad
        idx_path.unlink()
        q_missing = fn(action="query", text="zetaquartz 重试退避",
                       work_dir=str(work))
        assert "src/alpha.py" in q_missing, q_missing
        st_missing = fn(action="status", work_dir=str(work))
        assert "FAISS: 缺失" in st_missing, st_missing

        # ④c manifest index 元数据不匹配：回退精确
        raw = json.loads(manifest_path.read_text(encoding="utf-8"))
        raw["index"]["count"] = 1
        manifest_path.write_text(json.dumps(raw), encoding="utf-8")
        q_meta = fn(action="query", text="zetaquartz 重试退避",
                    work_dir=str(work))
        assert "src/alpha.py" in q_meta, q_meta

        # ④d 重建；零 query 走精确路径，score 0.0 与旧语义一致
        rebuilt = fn(action="index", work_dir=str(work))
        assert "新嵌入 0" in rebuilt and "generation:" in rebuilt, rebuilt
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        gen_id = manifest["generation"]
        gen_dir = index_dir / "generations" / gen_id
        idx_path = gen_dir / "faiss.index"
        vectors_path = gen_dir / "vectors.f32"
        q_zero = fn(action="query", text="...", work_dir=str(work))
        assert "score=0.000" in q_zero or "无命中" in q_zero, q_zero

        # ④e generation 写完、manifest 提交前失败：旧 generation 仍可用
        from deeparche.product.tools.packs.code_index import entry as mod
        old_gen_id = gen_id
        original_commit = mod._commit_manifest
        def _fail_commit(*_args, **_kwargs):
            raise RuntimeError("injected pre-commit failure")
        mod._commit_manifest = _fail_commit
        try:
            fail_out = fn(action="index", work_dir=str(work))
            assert fail_out.startswith("错误"), fail_out
        finally:
            mod._commit_manifest = original_commit
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        assert manifest["generation"] == old_gen_id
        assert mod._read_manifest(index_dir)["generation"] == old_gen_id
        q_old = fn(action="query", text="zetaquartz 重试退避",
                   work_dir=str(work))
        assert "src/alpha.py" in q_old, q_old
        assert len(list((index_dir / "generations").iterdir())) == 1

        # ④f manifest 提交后、旧 generation 清理失败：新 generation 可见
        original_cleanup = mod._cleanup_generations
        cleanup_calls = []
        def _flaky_cleanup(*args, **kwargs):
            cleanup_calls.append(1)
            if len(cleanup_calls) == 2:
                raise RuntimeError("injected post-commit cleanup failure")
            return original_cleanup(*args, **kwargs)
        mod._cleanup_generations = _flaky_cleanup
        try:
            post = fn(action="index", work_dir=str(work))
            assert post.startswith("✅") and "清理失败" in post, post
        finally:
            mod._cleanup_generations = original_cleanup
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        new_gen_id = manifest["generation"]
        new_gen_dir = index_dir / "generations" / new_gen_id
        old_gen_dir = index_dir / "generations" / old_gen_id
        assert new_gen_id != old_gen_id
        q_new = fn(action="query", text="zetaquartz 重试退避",
                   work_dir=str(work))
        assert "src/alpha.py" in q_new, q_new
        assert new_gen_dir.is_dir(), "新 generation 必须存在"
        assert old_gen_dir.is_dir(), "清理失败时旧 generation 应保留"

        # ④g 同长度 vectors 的 sha256 不符：可见错误
        vectors_path = index_dir / "generations" / new_gen_id / "vectors.f32"
        data = bytearray(vectors_path.read_bytes())
        data[-1] ^= 0x01
        vectors_path.write_bytes(bytes(data))
        q_src = fn(action="query", text="zetaquartz 重试退避",
                   work_dir=str(work))
        assert q_src.startswith("错误") and "sha256" in q_src, q_src

        # ⑤ reset
        r = fn(action="reset", work_dir=str(work))
        assert r.startswith("✅ 已删除"), r
        # 索引路径与中文括号之间有一个空格（双击路径不连带括号）
        assert r.startswith(f"✅ 已删除索引目录: {index_dir} （释放 "), r
        assert not (work / ".deeparche" / "code_index").exists()
        assert not old_gen_dir.exists(), "reset 应清理遗留旧 generation"
        st2 = fn(action="status", work_dir=str(work))
        assert "索引: 不存在" in st2, st2

        # ⑤b 空索引：index/status/query 可用（query 无命中，不因 dim=0 报错）
        empty_work = _workdir(base_url, '\ninclude = ["*.none"]\n')
        empty_fn = _tool_fn(empty_work)
        empty_out = empty_fn(action="index", work_dir=str(empty_work))
        assert empty_out.startswith("✅ 索引完成"), empty_out
        empty_manifest = json.loads(
            (empty_work / ".deeparche" / "code_index" / "manifest.json").read_text(
                encoding="utf-8"))
        assert empty_manifest["chunks"] == []
        empty_q = empty_fn(action="query", text="zetaquartz",
                           work_dir=str(empty_work))
        assert empty_q.startswith("（无命中"), empty_q
        empty_fn(action="reset", work_dir=str(empty_work))

        # ⑥ 旧 v1/v2：index/query/status 均 fail-visible；不读取旧 vectors
        for old_version in (1, 2):
            old_dir = work / ".deeparche" / "code_index"
            old_dir.mkdir(parents=True)
            (old_dir / "manifest.json").write_text(json.dumps({
                "format_version": old_version,
                "model": "mock-embed",
                "base_url": base_url,
                "dim": 8,
                "chunks": [],
            }), encoding="utf-8")
            old_index = fn(action="index", work_dir=str(work))
            assert old_index.startswith("错误") and "旧索引格式" in old_index, old_index
            old_query = fn(action="query", text="zetaquartz",
                           work_dir=str(work))
            assert old_query.startswith("错误") and "旧索引格式" in old_query, old_query
            old_status = fn(action="status", work_dir=str(work))
            assert "旧索引格式" in old_status, old_status
            old_reset = fn(action="reset", work_dir=str(work))
            assert old_reset.startswith("✅ 已删除"), old_reset

        # ⑦ 损坏 manifest / 活动 generation 缺失：可见错误
        broken_dir = work / ".deeparche" / "code_index"
        broken_dir.mkdir(parents=True)
        (broken_dir / "manifest.json").write_text("{not-json", encoding="utf-8")
        broken_query = fn(action="query", text="zetaquartz", work_dir=str(work))
        assert broken_query.startswith("错误"), broken_query
        broken_status = fn(action="status", work_dir=str(work))
        assert broken_status.startswith("错误"), broken_status
        assert (broken_dir / "manifest.json").is_file(), "不得自动删除损坏 manifest"
        fn(action="reset", work_dir=str(work))

        missing_dir = work / ".deeparche" / "code_index"
        missing_dir.mkdir(parents=True)
        (missing_dir / "manifest.json").write_text(json.dumps({
            "format_version": 3,
            "generation": "gen-missing",
            "model": "mock-embed",
            "base_url": base_url,
            "dim": 8,
            "chunks": [],
            "vector_bytes": 0,
            "vector_sha256": hashlib.sha256(b"").hexdigest(),
        }), encoding="utf-8")
        missing_query = fn(action="query", text="zetaquartz", work_dir=str(work))
        assert missing_query.startswith("错误") and "generation" in missing_query,             missing_query
        missing_status = fn(action="status", work_dir=str(work))
        assert "活动 generation 不可用" in missing_status, missing_status

        # P2-1：v3 manifest 的活动 generation 缺失 → index 自愈（不 reset 用户数据）
        healed = fn(action="index", work_dir=str(work))
        assert healed.startswith("✅ 索引完成"), healed
        healed_manifest = json.loads(
            (missing_dir / "manifest.json").read_text(encoding="utf-8"))
        healed_gen = healed_manifest["generation"]
        assert healed_gen != "gen-missing"
        assert (missing_dir / "generations" / healed_gen).is_dir()
        healed_q = fn(action="query", text="zetaquartz 重试退避",
                      work_dir=str(work))
        assert "src/alpha.py" in healed_q, healed_q

        # P2-1 失败路径：重建时 commit 注入失败，旧 v3 manifest 仍可见报错
        healed_manifest["generation"] = "gen-missing-again"
        (missing_dir / "manifest.json").write_text(
            json.dumps(healed_manifest), encoding="utf-8")
        original_commit = mod._commit_manifest
        def _fail_commit_missing(*_args, **_kwargs):
            raise RuntimeError("injected missing-generation rebuild failure")
        mod._commit_manifest = _fail_commit_missing
        try:
            failed_heal = fn(action="index", work_dir=str(work))
            assert failed_heal.startswith("错误"), failed_heal
        finally:
            mod._commit_manifest = original_commit
        still_missing = fn(action="query", text="zetaquartz",
                           work_dir=str(work))
        assert still_missing.startswith("错误") and "generation" in still_missing,             still_missing
        fn(action="reset", work_dir=str(work))
    print("✅ 全链路（index/增量/status/query/reset + skip + 零 key 泄漏）")


def test_encoding_policy_file_io():
    """P3：code_index 经 file_io 消费 [tools.file].text_encodings（编码单源）。"""
    from deeparche.product.tools.packs.code_index import entry

    work = _workdir(None)
    (work / "src" / "gbk.py").write_bytes(
        "# 银河编码测试：中文注释\nx_gbk_marker = 1\n".encode("gbk"))

    # 未配置：GBK 跳过计入“非 UTF-8 文本”；二进制独立计数（不 replace）。
    cfg = entry._load_config({})
    assert cfg["text_encodings"] == (), cfg
    chunks, skipped = entry._scan_chunks(
        cfg, work, entry._index_dir(cfg, work), {})
    assert not any(c["path"] == "src/gbk.py" for c in chunks), chunks
    assert skipped.get("非 UTF-8 文本") == 1, skipped
    assert skipped.get("二进制文件") == 1, skipped

    # 配置 GBK 后：经 file_io 解码生成 chunk（含中文、无 U+FFFD）。
    tools_cfg = {"file": {"text_encodings": ["gbk"]}}
    cfg_gbk = entry._load_config(tools_cfg)
    assert cfg_gbk["text_encodings"] == ("gbk",), cfg_gbk
    chunks2, skipped2 = entry._scan_chunks(
        cfg_gbk, work, entry._index_dir(cfg_gbk, work), tools_cfg)
    gbk_chunks = [c for c in chunks2 if c["path"] == "src/gbk.py"]
    assert gbk_chunks, skipped2
    assert "银河编码测试" in gbk_chunks[0]["text"], gbk_chunks[0]["text"]
    assert "\ufffd" not in gbk_chunks[0]["text"]
    assert skipped2.get("非 UTF-8 文本") is None, skipped2
    snippet = entry._snippet(work, gbk_chunks[0], cfg_gbk["text_encodings"])
    assert "银河编码测试" in snippet, snippet
    # 二进制原因仍独立为“二进制文件”（不因配置编码而混入非 UTF-8）。
    bin_chunks, bin_reason = entry._chunk_file(
        cfg_gbk, "bin.py", work / "bin.py")
    assert bin_chunks == [] and bin_reason == "二进制文件", bin_reason
    # UTF-8 回归：既有文件仍正常切块。
    assert any(c["path"] == "src/alpha.py" for c in chunks2)
    # ignore 文件编码同样走 [tools.file].text_encodings（D1）。
    from deeparche.builtin.file_io import FidelityError

    (work / ".gitignore").write_bytes("忽略/\n".encode("gbk"))
    (work / "忽略").mkdir()
    (work / "忽略" / "x.py").write_text("x = 1\n", encoding="utf-8")
    try:
        entry._scan_policy(cfg, work, {})
    except FidelityError:
        pass
    else:
        raise AssertionError("未声明的 GBK ignore 应 fail-visible")
    policy = entry._scan_policy(cfg_gbk, work, tools_cfg)
    assert policy.ignore_rules.is_ignored("忽略/x.py"), policy.ignore_rules
    print("✅ 编码策略：GBK 配置后可索引；未配置非 UTF-8/二进制计数独立")


def test_scan_respects_gitignore():
    """扫描遵守工作区 ignore 文件（命中目录**整树跳过**——与文件工具同源）。

    回归：此前 `_iter_files` **只按目录名跳过**、不读 ignore 文件 ⇒ 与
    `file_grep` 构成**第二套扫描语义**（实测本仓库因此扫出 63 万块、超
    `max_chunks` 直接报错，工具实际不可用）。
    """
    with _embed_server() as base_url, _with_key():
        work = _workdir(base_url)
        # 目录名取"点号开头但非 `.tmp`"：本用例要验的是**点号开头条目**生效，
        # 而落点守卫的 H 项判据是 `.tmp` 字面量（防"绕管理器自造落点"）——无关。
        (work / ".gitignore").write_text(".noisy_cache/\ngamma.py\n",
                                         encoding="utf-8")
        (work / ".noisy_cache").mkdir()
        (work / ".noisy_cache" / "cached.py").write_text(
            "# zetaquartz 噪声——目录级规则应整树跳过\n", encoding="utf-8")
        (work / "src" / "gamma.py").write_text(
            "# zetaquartz 噪声——文件级规则应跳过\n", encoding="utf-8")
        fn = _tool_fn(work)
        out = fn(action="index", work_dir=str(work))
        assert out.startswith("✅ 索引完成"), out
        manifest = json.loads(
            (work / ".deeparche" / "code_index" / "manifest.json").read_text(
                encoding="utf-8"))
        files = set(manifest["files"])
        assert "src/alpha.py" in files, files
        assert not any(f.startswith(".noisy_cache/") for f in files), \
            f"目录级规则应整树跳过: {sorted(files)}"
        assert not any(f.endswith("gamma.py") for f in files), \
            f"文件级规则应跳过: {sorted(files)}"
        # 语义面：被忽略内容不得进入检索结果
        q = fn(action="query", text="zetaquartz 噪声", work_dir=str(work))
        assert ".noisy_cache/" not in q and "gamma.py" not in q, q
    print("✅ 扫描遵守 .gitignore（目录级整树 + 文件级；与 file_grep 同源）")


def test_command_face_registered_and_same_source():
    """/code_index 命令：与工具**同源注册**（总闸关闭一起消失）+ **同一实现**。

    2026-10-15 用户裁定：能力命令由工具包自持（照 `/goal` / `/skills` 先例
    ——`product/tools/packs/goal/goal_cmd.py`），不在 CLI 硬编码。
    """
    from deeparche.product.orch.command_args import SOURCES, STATIC_ARGS

    # ① 候选源在**唯一候选源**表里（↔ 命令 help 锁在一起）
    assert "code_index_args" in SOURCES, "候选源未登记到 SOURCES"
    values = [v for v, _label, _footer in STATIC_ARGS["code_index_args"]]
    assert values == ["status", "index", "query", "reset"], values

    work = tempfile.mkdtemp(prefix="ci_cmd_")
    reg = ToolRegistry()
    register_product_tools(reg, work_dir=str(work))
    spec = reg.find_command("/code_index")
    assert spec is not None, "/code_index 未注册"
    for val in values:
        assert val in spec.help, (val, spec.help)
    assert spec.grammar is not None and spec.grammar.label_source == "code_index_args", \
        f"应声明 code_index grammar——实为 {getattr(spec, 'grammar', None)!r}"

    # ② 总闸关闭 ⇒ 工具与命令**一起消失**（同族；不留"命令在、能力不在"）
    reg_off = ToolRegistry()
    register_product_tools(reg_off, work_dir=str(work),
                           tools_config={"product_packs": False})
    assert reg_off.find_command("/code_index") is None, "总闸关闭仍注册命令"
    assert "code_index" not in reg_off.names, "总闸关闭仍注册工具"

    # ③ 同一实现：handler 直接复用工具面的 run_action（不是两套逻辑）
    import inspect

    from deeparche.product.tools.packs.code_index import code_index_cmd
    src = inspect.getsource(code_index_cmd.cmd_code_index)
    assert "PROCESS_ENTRY" in src and "host.run" in src,         "命令 handler 应复用 entry.PROCESS_ENTRY/host.run（同源 process）"

    # ④ 命令面实际走 ToolHost process entry（不是 inline run_action）
    from deeparche.core.tool_host import ToolHost
    from types import SimpleNamespace
    from deeparche.product.tools.registry import tool_process_env
    host = ToolHost(cwd=str(work), env=tool_process_env(_tools_cfg(work)))
    try:
        class _Ctx:
            work_dir = str(work)
            tools = SimpleNamespace(process_host=host)
            emitted = []

            def emit(self, text, level="info"):
                self.emitted.append((text, level))

        ctx = _Ctx()
        spec.handler(ctx, "status")
        assert any("code_index 状态" in text for text, _level in ctx.emitted),             ctx.emitted
    finally:
        host.close()

    # ⑤ 命令面参数映射：fake process host 记录 (entry, args)，不跑第二套真实
    # process；真实 index/query/reset 由 test_full_flow_with_mock_embedding 覆盖，
    # 真实 process status/query 由 test_process_ipc_utf8_under_gbk 覆盖。
    from deeparche.product.tools.packs.code_index import entry as E

    calls: list[tuple[str, dict]] = []

    class _FakeHost:
        def run(self, entry_name, args, **_kwargs):
            calls.append((entry_name, args))
            return SimpleNamespace(text=f"fake {args['action']}",
                                   error_code=None)

    fake_host = _FakeHost()
    fake_reg = ToolRegistry()
    fake_reg.process_host = fake_host
    register_product_tools(fake_reg, work_dir=str(work))
    fake_spec = fake_reg.find_command("/code_index")
    assert fake_spec is not None, "/code_index 未注册"

    class _FakeCtx:
        work_dir = str(work)
        tools = SimpleNamespace(process_host=fake_host)

        def __init__(self):
            self.emitted = []

        def emit(self, text, level="info"):
            self.emitted.append((text, level))

    command_args = (
        ("status", "status", ""),
        ("index", "index", ""),
        ("query zetaquartz 重试退避", "query", "zetaquartz 重试退避"),
        ("reset", "reset", ""),
    )
    for arg, action, query_text in command_args:
        fctx = _FakeCtx()
        fake_spec.handler(fctx, arg)
        assert calls and calls[-1][0] == E.PROCESS_ENTRY, (arg, calls)
        assert calls[-1][1] == {"action": action, "text": query_text},             (arg, calls[-1])
        assert len(fctx.emitted) == 1, (arg, fctx.emitted)
        assert fctx.emitted[-1][0] == f"fake {action}", (arg, fctx.emitted[-1])
    assert [c[1]["action"] for c in calls] ==         ["status", "index", "query", "reset"], calls

    # ⑥ 跨进程 index/reset 锁：子进程持锁，主进程 0.2s 超时可见
    from deeparche.product.tools.packs.code_index import entry as lock_entry
    lock_root = Path(tempfile.mkdtemp(prefix="ci_lock_"))
    ready = lock_root / "ready"
    child_code = (
        f"import sys, time\n"
        f"sys.path.insert(0, {str(code_dir)!r})\n"
        "from pathlib import Path\n"
        "from deeparche.product.tools.packs.code_index import entry\n"
        f"p = Path({str(lock_root)!r})\n"
        "with entry._IndexLock(p):\n"
        f"    Path({str(ready)!r}).write_text('1', encoding='utf-8')\n"
        "    time.sleep(2)\n"
    )
    holder = subprocess.Popen([sys.executable, "-c", child_code],
                              env=os.environ.copy(),
                              creationflags=NO_WINDOW_FLAGS)
    try:
        deadline = time.monotonic() + 8
        while not ready.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert ready.exists(), "子进程未取得索引锁"
        try:
            with lock_entry._IndexLock(lock_root, timeout_s=0.2):
                raise AssertionError("第二进程不应取得索引锁")
        except lock_entry.CodeIndexError as exc:
            assert "索引锁超时" in str(exc), exc
    finally:
        holder.terminate()
        try:
            holder.wait(timeout=5)
        except subprocess.TimeoutExpired:
            holder.kill()
            holder.wait(timeout=5)
        shutil.rmtree(lock_root, ignore_errors=True)
    print("✅ /code_index：同源注册（随总闸消失）+ 候选源 + process 同一实现")


def test_batch_b_lock_timeout_and_process_env_subset():
    """批次 B：lock_timeout_s 默认/覆盖 + 进程环境只带必要子集。"""
    from deeparche.product.tools.packs.code_index import entry
    from deeparche.product.tools.registry import TOOLS_CONFIG_ENV, tool_process_env

    default_cfg = entry._load_config({})
    assert default_cfg["lock_timeout_s"] == 30.0, default_cfg
    custom = entry._load_config({"code_index": {"lock_timeout_s": 1.25}})
    assert custom["lock_timeout_s"] == 1.25, custom

    env = tool_process_env({
        "file": {"skip_dirs": ["probe"]},
        "code_index": {"lock_timeout_s": 1.25, "api_key": "secret-required"},
        "websearch": {"provider": "searxng", "searxng_url": "http://x"},
        "providers": {"fake": {"api_key": "must-not-leak"}},
        "result_truncate_limit": 123,
    })
    payload = json.loads(env[TOOLS_CONFIG_ENV])
    assert set(payload) == {"file", "code_index", "result_truncate_limit"}, payload
    assert payload["code_index"]["lock_timeout_s"] == 1.25
    assert "websearch" not in payload and "providers" not in payload
    assert "must-not-leak" not in env[TOOLS_CONFIG_ENV]
    print("✅ 批次 B：lock_timeout_s 默认/覆盖 + process env 子集")


def test_index_dir_workspace_boundary_and_reset_guard():
    """index_dir 只接受工作区内相对子目录；非法 reset 不得删除任何目录。"""
    from deeparche.product.tools.packs.code_index import entry

    work = _workdir()
    default = entry._index_dir({"index_dir": ".deeparche/code_index"}, work)
    assert default == (work / ".deeparche" / "code_index").resolve(), default

    bad_paths = [
        "", ".", "..", "../outside", "src/..",
        str(work.parent / "outside_index"),
    ]
    for raw in bad_paths:
        try:
            entry._index_dir({"index_dir": raw}, work)
        except entry.CodeIndexError:
            pass
        else:
            raise AssertionError(f"非法 index_dir 未被拒绝: {raw!r}")

    nested = work / "nested" / "idx"
    nested.mkdir(parents=True)
    (nested / "marker.txt").write_text("nested", encoding="utf-8")
    assert entry._index_dir({"index_dir": "nested/idx"}, work) == nested.resolve()

    victim = work.parent / f"{work.name}_victim"
    victim.mkdir()
    victim_marker = victim / "keep.txt"
    victim_marker.write_text("must stay", encoding="utf-8")
    absolute_reset = entry.run_action(
        "reset", work_dir=str(work),
        tools_config={"code_index": {"index_dir": str(victim)}})
    assert absolute_reset.startswith("错误"), absolute_reset
    assert victim_marker.is_file(), "绝对路径 reset 不得删除目录"

    keep = work / "keep.txt"
    keep.write_text("work-root keep", encoding="utf-8")
    parent_reset = entry.run_action(
        "reset", work_dir=str(work),
        tools_config={"code_index": {"index_dir": ".."}})
    assert parent_reset.startswith("错误"), parent_reset
    assert keep.is_file(), "父目录 reset 不得删除工作区文件"

    valid_reset = entry.run_action(
        "reset", work_dir=str(work),
        tools_config={"code_index": {"index_dir": "nested/idx"}})
    assert valid_reset.startswith("✅ 已删除"), valid_reset
    assert not nested.exists(), "合法嵌套索引应被 reset 删除"
    assert keep.is_file(), "合法 reset 不应删除工作区其他文件"
    shutil.rmtree(victim, ignore_errors=True)
    print("✅ index_dir 工作区边界 + reset 双重防护（非法不删除）")


def test_symlink_not_indexed_or_snippet():
    """文件/目录符号链接不进入扫描块，snippet 也拒绝符号链接。"""
    from unittest.mock import patch
    from deeparche.product.tools.packs.code_index import entry

    work = _workdir()
    outside = Path(tempfile.mkdtemp(prefix="code_index_outside_"))
    (outside / "secret.py").write_text(
        "outside_symlink_marker = 'must-not-index'\n", encoding="utf-8")
    link_file = work / "src" / "outside_link.py"
    link_dir = work / "src" / "outside_dir"
    actual_links = True
    try:
        link_file.symlink_to(outside / "secret.py")
        link_dir.symlink_to(outside, target_is_directory=True)
    except OSError as exc:
        # Windows 无 Developer Mode/权限时无法创建 symlink；用同名普通
        # 文件/目录 + is_symlink 桩验证同一 scanner 分支。
        actual_links = False
        print(f"ℹ️ 当前环境无法创建真实 symlink，使用桩验证: {exc}")
        if link_file.is_symlink():
            link_file.unlink()
        if link_dir.is_symlink():
            link_dir.unlink()
        elif link_dir.exists():
            shutil.rmtree(link_dir)
        link_file.write_text(
            "outside_symlink_marker = 'must-not-index'\n", encoding="utf-8")
        link_dir.mkdir()
        (link_dir / "secret.py").write_text(
            "outside_symlink_marker = 'must-not-index'\n", encoding="utf-8")

    real_is_symlink = Path.is_symlink

    def _fake_is_symlink(self):
        if self.name in {"outside_link.py", "outside_dir"}:
            return True
        return real_is_symlink(self)

    ctx = (patch.object(Path, "is_symlink", _fake_is_symlink)
           if not actual_links else contextlib.nullcontext())
    with ctx:
        cfg = entry._load_config({"code_index": {
            "index_dir": ".deeparche/code_index"}})
        idx = entry._index_dir(cfg, work)
        chunks, _skipped = entry._scan_chunks(
            cfg, work, idx, _tools_cfg(work))
        paths = {c["path"] for c in chunks}
        assert "src/alpha.py" in paths, paths
        assert not any("outside_link" in p for p in paths), paths
        assert not any(p.startswith("src/outside_dir") for p in paths), paths
        assert entry._snippet(
            work, {"path": "src/outside_link.py", "start": 1, "end": 1}) == ""

    shutil.rmtree(outside, ignore_errors=True)
    print("✅ 符号链接不进入扫描块/snippet（真实或平台桩）")


def test_schema_and_product_view():
    """工具 schema（2 参数）与产品工具面集成。"""
    work = tempfile.mkdtemp(prefix="ci_schema_")
    reg = ToolRegistry()
    register_product_tools(reg, work_dir=work)
    td = reg._tools["code_index"]
    assert set(td.parameters["properties"]) == {"action", "text", "offset"}
    assert td.parameters["required"] == ["action"]
    blob = json.dumps(reg.list_schemas(), ensure_ascii=False)
    assert "code_index" in blob and "work_dir" in blob
    print("✅ schema 面（2 参数；进产品工具面——与 scaffold 同类）")


def test_process_ipc_utf8_under_gbk():
    """ToolHost process IPC：GBK 环境下 code_index 中文 stdout/stdin 正常。"""
    from deeparche.core.tool_host import ToolHost
    from deeparche.product.tools.registry import tool_process_env

    work = _workdir(None)
    cfg = _tools_cfg(work)
    host = ToolHost(
        cwd=str(work),
        env={**tool_process_env(cfg), "PYTHONIOENCODING": "gbk"},
    )
    reg = ToolRegistry()
    reg.process_host = host
    try:
        register_product_tools(reg, work_dir=str(work), tools_config=cfg)
        status = reg.execute("code_index", {"action": "status"})
        assert "code_index 状态" in status["text"], status
        assert "非 UTF-8" not in status["text"], status
        query = reg.execute("code_index",
                            {"action": "query", "text": "中文查询"})
        assert "非 UTF-8" not in query["text"], query
    finally:
        host.close()
    print("✅ code_index process IPC（GBK 中文 status/stdin）")


def test_faiss_sidecar_non_ascii_path():
    """FAISS sidecar 在中文工作区路径下可写可读。"""
    from deeparche.product.tools.packs.code_index import entry

    root = Path(tempfile.mkdtemp(prefix="ci_cn_")) / "美少女的宫阁"
    gen_dir = root / ".deeparche" / "code_index" / "generations" / "gen-test"
    gen_dir.mkdir(parents=True)
    vectors = [[1.0, 0.0, 0.0], [0.0, 1.0, 0.0]]
    try:
        tmp, meta = entry._build_faiss_index(
            vectors, 3, gen_dir, "mock", "http://mock")
        tmp.replace(gen_dir / entry._FAISS)

        manifest = {"index": meta, "dim": 3,
                    "chunks": [{"sha1": "a"}, {"sha1": "b"}]}
        index, state = entry._load_faiss_index(
            gen_dir, manifest,
            {"model": "mock", "base_url": "http://mock"})
        assert state == "就绪", state
        assert index.ntotal == 2

        # 旧 write_index 产物（ASCII 临时路径生成）仍可读
        import faiss
        import numpy as np
        old_dir = Path(tempfile.mkdtemp(prefix="ci_old_"))
        try:
            old = faiss.IndexFlatIP(3)
            old.add(np.asarray(vectors, dtype=np.float32))
            old_path = old_dir / "old.index"
            faiss.write_index(old, str(old_path))
            old_bytes = old_path.read_bytes()
            (gen_dir / entry._FAISS).write_bytes(old_bytes)
            old_meta = {
                "format": entry._INDEX_FORMAT,
                "sha256": entry._sha256_bytes(old_bytes),
                "bytes": len(old_bytes),
                "count": 2,
                "dim": 3,
                "model": "mock",
                "base_url": "http://mock",
                "normalized": True,
            }
            old_manifest = {"index": old_meta, "dim": 3,
                            "chunks": [{"sha1": "a"}, {"sha1": "b"}]}
            old_index, old_state = entry._load_faiss_index(
                gen_dir, old_manifest,
                {"model": "mock", "base_url": "http://mock"})
            assert old_state == "就绪", old_state
            assert old_index.ntotal == 2
        finally:
            shutil.rmtree(old_dir, ignore_errors=True)
    finally:
        shutil.rmtree(root.parent, ignore_errors=True)
    print("✅ FAISS sidecar 中文工作区路径可写可读")


if __name__ == "__main__":
    tests = [
        test_registration_and_gate,
        test_unconfigured_visible,
        test_param_and_config_validation,
        test_full_flow_with_mock_embedding,
        test_encoding_policy_file_io,
        test_scan_respects_gitignore,
        test_command_face_registered_and_same_source,
        test_batch_b_lock_timeout_and_process_env_subset,
        test_schema_and_product_view,
        test_process_ipc_utf8_under_gbk,
        test_faiss_sidecar_non_ascii_path,
        test_index_dir_workspace_boundary_and_reset_guard,
        test_symlink_not_indexed_or_snippet,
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
        print(f"\ncode_index 测试: {len(tests) - failed}/{len(tests)} 通过，"
              f"{failed} 失败")
        sys.exit(1)
    print(f"\ncode_index 测试全部通过 ✅（{len(tests)} 项）")
