"""向量模型协议接入（OpenAI 兼容 `POST /embeddings`）。

来源：2026-10-14 批3 —— `product/tools/packs/code_index/entry.py` 此前**手写
stdlib HTTP** 调 `/embeddings`，违反 `ROADMAP.md` §零 第 5 条（协议实现优先用权威
SDK，不手写 HTTP/协议解析）。本模块用**官方 `openai` SDK** 承接该协议
（`openai` 已在依赖内 ⇒ **零新增依赖**）。

## 边界：只做协议

**只做** —— 端点/认证、请求构造、响应契约解析、错误语义、**批量顺序保证**。
**不做**（留调用方）—— 切片/分块策略、索引落盘、维度校验策略、成本记账、
以及**凭证表达式的解析**（`${VAR}` vs 明文）：调用方解析后传 `api_key` 终值
（与 `protocols.decision.DecisionClient` 同一约定）。

## base_url 形态（与判别型不同——**注意区分**）

| 协议 | SDK | `base_url` 写法 |
|---|---|---|
| `/v1/systemone`（判别型） | `typesafe-sdk` | **不含 `/v1` 的前缀**（SDK 固定追加 `/v1/systemone`） |
| `/embeddings`（向量） | `openai` | **含 `/v1` 的根**（如 `https://host/v1`；SDK 拼 `/embeddings`） |
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


class VectorError(RuntimeError):
    """向量调用失败（**协议层**：传输/认证/契约/超时）。

    调用方决定回退策略（本项目 `code_index` 侧：fail-visible，不静默降级）。
    """


@dataclass(frozen=True)
class EmbeddingResult:
    """一次批量向量化结果（**纯数据**）。"""

    vectors: list[list[float]]   # 与输入 texts **同序**（SDK 保证；此处再校验条数）
    dimension: int               # 向量维度（由首条推出；空输入为 0）
    usage: Any = None            # SDK 的 usage（原样透传，供调用方记账）
    model: str = ""              # 服务端回填的模型名


class EmbeddingClient:
    """OpenAI 兼容 embeddings 客户端（**无状态**；可跨调用复用）。"""

    def __init__(self, *, base_url: str, api_key: str, model: str,
                 timeout: float = 30.0, client: Any | None = None) -> None:
        """
        Args:
            base_url: **含 `/v1` 的根**（如 `https://host/v1`）——
                openai SDK 在其后拼 `/embeddings`
            api_key: 凭证（`${VAR}` 由调用方解析；此处收最终字符串）
            model: embedding 模型名（如 `qwen3-embedding-0.6b`）
            timeout: 单次超时（秒）
            client: 注入 SDK 客户端替代品（**测试用**）；None = 真实构造
        """
        self.base_url = str(base_url or "").rstrip("/")
        self.api_key = str(api_key or "")
        self.model = str(model or "")
        self.timeout = float(timeout)
        self._client = client if client is not None else self._build_client()

    def _build_client(self) -> Any:
        try:
            from openai import OpenAI
        except ImportError as exc:  # pragma: no cover - 环境相关
            raise VectorError(
                "向量协议接入需要 `openai` SDK（已在项目依赖内）——"
                "请检查安装：pip install openai") from exc
        return OpenAI(base_url=self.base_url, api_key=self.api_key,
                      timeout=self.timeout, max_retries=0)

    def embed(self, texts: list[str]) -> EmbeddingResult:
        """批量向量化（一次请求；返回与 `texts` **同序**）。

        Args:
            texts: 待向量化文本（空列表 ⇒ 返回空结果，不发请求）

        Returns:
            EmbeddingResult（vectors / dimension / usage / model）

        Raises:
            VectorError: 传输/认证/契约/超时失败，或返回条数/形状不符。
        """
        items = [str(t) for t in (texts or [])]
        if not items:
            return EmbeddingResult(vectors=[], dimension=0)
        try:
            resp = self._client.embeddings.create(model=self.model, input=items)
        except Exception as exc:  # noqa: BLE001 —— 统一成协议层错误
            raise VectorError(f"{type(exc).__name__}: {exc}") from exc

        data = getattr(resp, "data", None)
        if not isinstance(data, list) or len(data) != len(items):
            got = len(data) if isinstance(data, list) else "非列表"
            raise VectorError(
                f"embeddings 响应条数不符：期望 {len(items)}，实际 {got}")
        # 契约要求同序；若服务端带 `index` 则按其重排（与手写实现同口径）
        if all(hasattr(d, "index") for d in data):
            data = sorted(data, key=lambda d: int(getattr(d, "index", 0)))
        vectors: list[list[float]] = []
        for d in data:
            vec = getattr(d, "embedding", None)
            if not isinstance(vec, list) or not vec:
                raise VectorError("embeddings 响应缺向量（embedding 字段）")
            vectors.append([float(x) for x in vec])
        return EmbeddingResult(
            vectors=vectors,
            dimension=len(vectors[0]),
            usage=getattr(resp, "usage", None),
            model=str(getattr(resp, "model", "") or ""),
        )
