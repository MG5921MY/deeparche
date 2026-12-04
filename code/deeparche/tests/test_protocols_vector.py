#!/usr/bin/env python3
"""协议层测试：`deeparche.protocols.vector`（向量模型协议接入——**只做协议**）。

覆盖：
1. 成功：批量向量化 → `EmbeddingResult`（条数 / 维度 / usage / model）；
2. **顺序保证**（服务端带 `index` 时按其重排）；
3. 契约不符：条数不符 / 缺 `embedding` 字段 ⇒ `VectorError`；
4. 传输·认证·SDK 任何异常 ⇒ **统一包成 `VectorError`**（调用方只 catch 一个）；
5. 空输入 ⇒ 不发请求（直接空结果）；
6. 连接参数**透传**（base_url / model / timeout / 不重试）；
7. 本包**只做协议**：源码不得出现调用方业务（AST 级）。

运行：python tests/test_protocols_vector.py
"""

import ast
import sys
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402,F401

from deeparche.protocols.vector import (  # noqa: E402
    EmbeddingClient,
    EmbeddingResult,
    VectorError,
)


def _fake_client(vectors=None, *, exc=None, n=None, bad_shape=False,
                 with_index=False):
    """`openai` SDK 客户端替代品（只覆盖 `embeddings.create` 面）+ 记录调用。"""
    calls: list[dict] = []

    class _Item:
        def __init__(self, i, vec):
            self.embedding = vec
            if with_index:
                self.index = i

    class _Usage:
        prompt_tokens = 7
        total_tokens = 7

    class _Resp:
        def __init__(self, items):
            self.data = items
            self.usage = _Usage()
            self.model = "mock-embed"

    class _Embeddings:
        def create(self, *, model, input):  # noqa: A002 —— 贴合 SDK 签名
            calls.append({"model": model, "input": list(input)})
            if exc is not None:
                raise exc
            count = n if n is not None else len(input)
            items = []
            for i in range(count):
                vec = None if bad_shape else (vectors[i % len(vectors)] if vectors else [0.1, 0.2])
                items.append(_Item(i, vec))
            if with_index:
                items.reverse()          # 故意乱序 ⇒ 客户端应按 index 排回
            return _Resp(items)

    class _Client:
        def __init__(self):
            self.embeddings = _Embeddings()

    return _Client(), calls


def _client(fake, **kw):
    params = {"base_url": "https://host/v1", "api_key": "k",
              "model": "qwen3-embedding-0.6b", "timeout": 30.0, "client": fake}
    params.update(kw)
    return EmbeddingClient(**params)


def test_success_and_shape():
    """成功：条数 / 维度 / usage / model。"""
    fake, calls = _fake_client(vectors=[[0.1, 0.2, 0.3]])
    res = _client(fake).embed(["a", "b"])
    assert isinstance(res, EmbeddingResult), res
    assert len(res.vectors) == 2, res
    assert res.dimension == 3, res
    assert res.usage is not None and res.usage.prompt_tokens == 7, res
    assert res.model == "mock-embed", res
    assert calls and calls[0]["input"] == ["a", "b"], calls
    print("✅ 成功路径（条数/维度/usage/model + 入参透传）")


def test_order_preserved_via_index():
    """顺序保证：服务端带 `index` 且乱序 ⇒ 客户端按其重排（与旧手写实现同口径）。"""
    vecs = [[1.0, 0.0], [0.0, 1.0], [0.5, 0.5]]
    fake, _ = _fake_client(vectors=vecs, with_index=True)
    res = _client(fake).embed(["x", "y", "z"])
    assert res.vectors == vecs, res.vectors
    print("✅ 顺序保证（按 index 重排）")


def test_contract_violations():
    """契约不符：条数不符 / 缺向量 ⇒ VectorError。"""
    fake, _ = _fake_client(vectors=[[0.1]], n=5)          # 请求 1 条，返回 5 条
    try:
        _client(fake).embed(["only-one"])
    except VectorError:
        pass
    else:
        raise AssertionError("条数不符应抛 VectorError")

    fake2, _ = _fake_client(bad_shape=True)
    try:
        _client(fake2).embed(["a", "b"])
    except VectorError:
        pass
    else:
        raise AssertionError("缺 embedding 字段应抛 VectorError")
    print("✅ 契约不符统一为 VectorError（条数 / 形状）")


def test_transport_errors_unified():
    """传输/认证/SDK 异常 ⇒ 统一包成 VectorError。"""
    for label, exc in (("超时", TimeoutError("t")),
                       ("认证", RuntimeError("401 unauthorized")),
                       ("连接", ConnectionError("c"))):
        fake, _ = _fake_client(exc=exc)
        try:
            _client(fake).embed(["a"])
        except VectorError as e:
            assert label in str(e) or "Error" in str(e), e
            continue
        raise AssertionError(f"{label} 应抛 VectorError")
    print("✅ 传输/认证异常统一为 VectorError")


def test_empty_input_no_request():
    """空输入 ⇒ 不发请求（直接空结果）。"""
    fake, calls = _fake_client()
    res = _client(fake).embed([])
    assert res.vectors == [] and res.dimension == 0, res
    assert calls == [], "空输入不应发请求"
    print("✅ 空输入不发请求")


def test_connection_params():
    """连接参数透传：base_url 去尾斜杠（含 /v1 的根）。"""
    fake, _ = _fake_client()
    c = _client(fake, base_url="https://host/v1/")
    assert c.base_url == "https://host/v1", c.base_url
    print("✅ 连接参数（base_url 规整）")


def test_package_is_protocol_only():
    """**只做协议**：不得出现调用方业务（切片/索引/维度策略）——AST 级。"""
    import deeparche.protocols.vector.client as mod

    src = Path(mod.__file__).read_text(encoding="utf-8")
    tree = ast.parse(src)
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.add(node.module or "")
    for banned in ("deeparche.product", "deeparche.orch", "code_index",
                   "deeparche.orch.log"):
        assert not any(banned in m for m in imported), (banned, imported)
    # 调用方业务关键词不得出现在**代码**里（docstring 说明除外——故做 AST 级名字检查）
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            assert node.id not in ("chunk", "chunk_file", "index_dir",
                                   "manifest", "skip_dirs"), node.id
    print("✅ 只做协议（无调用方业务，AST 级）")


def main() -> int:
    tests = [
        test_success_and_shape,
        test_order_preserved_via_index,
        test_contract_violations,
        test_transport_errors_unified,
        test_empty_input_no_request,
        test_connection_params,
        test_package_is_protocol_only,
    ]
    failed = 0
    for t in tests:
        try:
            t()
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"❌ {t.__name__}: {type(exc).__name__}: {exc}")
    if failed:
        print(f"\n向量协议测试: {len(tests) - failed}/{len(tests)} 通过，{failed} 失败")
        return 1
    print(f"\n向量协议测试全部通过 ✅（{len(tests)} 项）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
