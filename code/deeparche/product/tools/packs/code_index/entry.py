"""code_index —— 向量化代码索引（产品 pack——批3 2026-09-21）。

动作（显式工具调用——**无后台守护**）：
- `index`：扫描工作区（include/exclude + 产品 skip 约定 + **工作区 ignore 文件**
  ——`.gitignore` 等，与文件工具同源）→ 行窗口切块 →
  OpenAI 兼容 embeddings（批量）→ 落盘 `<work_dir>/<index_dir>/`；
  同模型重索引按块内容哈希**复用**未变块的向量（增量）。
- `query`：query 向量 → 余弦相似度 → top_k（min_score 过滤）→
  `path:起始行-结束行 + score + 片段`（超预算走 `store_preview` 落盘）。
- `status`：有无索引/块数/文件数/模型摘要/创建时间/目录大小（**不打印 key**）。
- `reset`：删除本工具索引目录（显式；返回释放空间）。

配置（`deeparche.toml [tools.code_index]`——默认值单源 `defaults.toml`）：
    base_url / model / api_key（**必配**——无默认端点）
    include / exclude / top_k / min_score / batch / chunk_lines /
    chunk_overlap / max_file_bytes / max_chunks / index_dir / timeout_s
凭证经 `api_key` 取（`${VAR}` 读环境变量，或明文）——不进日志/输出/索引文件。

错误语义：未配置/网络失败/响应异常/维度不一致/超限 → **fail-visible**
（不回退空结果、不静默跳过关键错误）；跳过的文件（超大小/不可解码）计数可见。

存储（单一真源）：`manifest.json`（元数据+块表）+ `vectors.f32`
（float32 行主序）；`faiss.index` 是可删除重建的派生查询索引（IndexFlatIP + 归一化，ID=chunks 行号），缺失/损坏/校验不符时回退当前 Python 精确查询。索引目录可由 `reset` 或直接删除——无外部状态。

与 repo_map / file_grep 分工见包内 `MANUAL.md`（唯一正文源）。
"""

from __future__ import annotations

import array
import hashlib
import json
import math
import os
import re
import sys
import time
import uuid
import tomllib
import urllib.error
import urllib.request
from pathlib import Path
from typing import TYPE_CHECKING

from deeparche.builtin.file_io import FidelityError, read_text
from deeparche.core.atomic import replace_with_retry

if TYPE_CHECKING:  # 注解用（运行期经函数内导入——保持模块导入轻量）
    from deeparche.builtin.ignore_rules import IgnoreRules

_PACK_DIR = Path(__file__).resolve().parent
_MANIFEST = "manifest.json"
_VECTORS = "vectors.f32"
_FAISS = "faiss.index"
_FORMAT_VERSION = 3
_INDEX_FORMAT = "faiss-flatip-v1"
_LOCK_TIMEOUT_S = 30.0


class CodeIndexError(Exception):
    """工具内错误（fail-visible——返回给模型的可读原因）。"""


class _GenerationUnavailable(CodeIndexError):
    """活动 generation 在读取窗口被清理/缺失（仅用于查询重试）。"""


# ============================================================
# 配置 / 约定
# ============================================================

def _load_defaults() -> dict:
    with open(_PACK_DIR / "defaults.toml", "rb") as f:
        return tomllib.load(f)


def _load_config(tools_config: dict | None = None) -> dict:
    """默认值单源 + `[tools.code_index]` 覆盖（不再读取 TOML）。

    `text_encodings` 来自产品对 `[tools.file]` 的解析结果（唯一配置源）：
    builtin/file_io 是编码规则唯一真源，本工具不自读 TOML、不复制编码判定。
    """
    from deeparche.product.tools.registry import resolve_text_encodings

    cfg = dict(_load_defaults())
    user = (tools_config or {}).get("code_index") or {}
    if not isinstance(user, dict):
        raise CodeIndexError("[tools.code_index] 必须是配置节")
    cfg.update({k: v for k, v in user.items() if v is not None})
    cfg["text_encodings"] = resolve_text_encodings(tools_config)
    return cfg


def _validate_config(cfg: dict, *, need_endpoint: bool) -> None:
    """配置校验（fail-visible——对齐参考项目校验纪律）。"""
    if need_endpoint:
        for key in ("base_url", "model", "api_key"):
            if not str(cfg.get(key) or "").strip():
                raise CodeIndexError(
                    f"[tools.code_index].{key} 未配置——请在 deeparche.toml 配置：\n"
                    "  [tools.code_index]\n"
                    "  base_url = \"https://<你的服务>/v1\"   # OpenAI 兼容 embeddings\n"
                    "  model = \"<embedding 模型名>\"\n"
                    "  api_key = \"${MY_API_KEY}\"   # 或直接写明文")
    for key in ("top_k", "batch", "chunk_lines", "chunk_overlap",
                "max_file_bytes", "max_chunks"):
        raw = cfg.get(key)
        if isinstance(raw, bool) or not isinstance(raw, int) or raw <= 0:
            raise CodeIndexError(f"[tools.code_index].{key} 必须是正整数——实际: {raw!r}")
    if int(cfg.get("chunk_overlap") or 0) >= int(cfg.get("chunk_lines") or 0):
        raise CodeIndexError("[tools.code_index].chunk_overlap 必须小于 chunk_lines")
    score = cfg.get("min_score")
    if isinstance(score, bool) or not isinstance(score, (int, float)) \
            or not (0.0 <= float(score) <= 1.0):
        raise CodeIndexError(
            f"[tools.code_index].min_score 必须在 [0,1]——实际: {score!r}")
    # dimension：**0 / 缺省 = 从模型自动检测**（首块向量维度即结果）；正数 = 强制
    # 校验（与模型实际维度不一致即 fail-visible）——不写 0 的正整数才校验。
    dim = cfg.get("dimension")
    if dim is not None and (isinstance(dim, bool) or not isinstance(dim, int)
                            or dim < 0):
        raise CodeIndexError(
            f"[tools.code_index].dimension 必须是 ≥0 的整数（0 = 自动检测）——实际: {dim!r}")
    for key in ("include", "exclude"):
        raw = cfg.get(key)
        if raw is not None and (not isinstance(raw, list)
                                or not all(isinstance(x, str) for x in raw)):
            raise CodeIndexError(f"[tools.code_index].{key} 必须是字符串列表（glob）")


def _api_key(cfg: dict) -> str:
    """凭证取值（**复用平台单源** `orch.providers.resolve_env_ref`）。

    `[收敛 2026-10-14 用户裁定]` 此前本处自带一份 `${VAR}` 解析。收敛到 `orch`
    ——**不是 `core`**（内核只接收**已解析的明确值**；"去环境取值"属配置/接入职责）；
    `product → orch` 属契约白名单内依赖，直接复用即可。
    """
    from deeparche.orch.providers import resolve_env_ref

    return resolve_env_ref(cfg.get("api_key"))


def _scan_policy(cfg: dict, work_dir: Path,
                 tools_config: dict | None = None):
    """产品扫描约定 = WorkspaceScanPolicy（与 repo_map 同一单源）。"""
    from deeparche.builtin.file_tools import (
        SCAN_SKIP_DIRS, SKIP_FILES, load_scan_policy,
    )
    from deeparche.product.tools.registry import product_tools_config

    file_cfg = product_tools_config(tools_config or {})
    merged = dict(file_cfg)
    merged["include"] = list(cfg.get("include") or [])
    merged["exclude"] = list(cfg.get("exclude") or [])
    return load_scan_policy(
        work_dir, merged, fixed_skip_dirs=SCAN_SKIP_DIRS,
        fixed_skip_files=SKIP_FILES,
        default_ignore_files=(".gitignore", ".deeparcheignore"),
        text_encodings=tuple(merged.get("text_encodings") or ()))


def _index_dir(cfg: dict, work_dir: Path) -> Path:
    """解析索引目录，并强制其位于工作区内的相对子目录。

    安全边界（0.44.1）：空/`.`/`..`/绝对路径/解析后越界/工作区根一律
    fail-visible；不静默回退，避免 index/reset 落到工作区外或删除工作区。
    """
    raw = cfg.get("index_dir")
    if not isinstance(raw, str) or not raw.strip():
        raise CodeIndexError(
            "[tools.code_index].index_dir 必须是非空相对子目录")
    rel = Path(raw)
    if rel.is_absolute() or rel.drive:
        raise CodeIndexError(
            "[tools.code_index].index_dir 必须是工作区内相对子目录，不能是绝对路径")
    if any(part in ("", ".", "..") for part in rel.parts):
        raise CodeIndexError(
            "[tools.code_index].index_dir 不得包含 .、.. 或空路径段")
    root = Path(work_dir).resolve()
    index_dir = (root / rel).resolve()
    if index_dir == root or not index_dir.is_relative_to(root):
        raise CodeIndexError(
            "[tools.code_index].index_dir 解析后必须位于工作区内，且不能等于工作区根")
    return index_dir


# ============================================================
# 扫描 / 切块
# ============================================================

def _iter_files(cfg: dict, work_dir: Path, index_dir: Path,
                tools_config: dict | None = None):
    """扫描工作区（WorkspaceScanPolicy 单源；索引目录被剪枝）。"""
    from deeparche.builtin.file_tools import iter_workspace_files

    policy = _scan_policy(cfg, work_dir, tools_config)
    for path in iter_workspace_files(
            work_dir, policy, exclude_roots=(index_dir,)):
        yield path.relative_to(work_dir).as_posix(), path


def _chunk_file(cfg: dict, rel: str, path: Path) -> tuple[list[dict], str | None]:
    """行窗口切块（chunk_lines / chunk_overlap）——返回 (块列表, 跳过原因或 None)。

    文本保真读取走 `builtin/file_io.read_text`（编码规则唯一真源）：编码策略
    由 product 从 `[tools.file].text_encodings` 解析后经
    `cfg["text_encodings"]` 注入，本工具不读 TOML。二进制 / 未声明非 UTF-8
    是可见 skip 计数，不做替换字符降级。
    """
    try:
        text_file = read_text(path, encodings=cfg.get("text_encodings") or ())
    except FidelityError as exc:
        # file_io 拒绝文案按原因分派（binary / unknown encoding）——这里只
        # 映射成稳定的 skip 计数键，不复制编码判定规则。
        return [], ("二进制文件" if "二进制" in str(exc) else "非 UTF-8 文本")
    except OSError:
        return [], "读取失败"
    if text_file.size > int(cfg["max_file_bytes"]):
        return [], "超过 max_file_bytes"
    lines = text_file.text.splitlines()
    size = int(cfg["chunk_lines"])
    overlap = int(cfg["chunk_overlap"])
    step = size - overlap
    chunks: list[dict] = []
    for start in range(0, max(len(lines), 1), step):
        window = lines[start:start + size]
        if not any(line.strip() for line in window):
            if start + size >= len(lines):
                break
            continue
        body = "\n".join(window)
        chunks.append({
            "path": rel,
            "start": start + 1,
            "end": min(start + size, len(lines)),
            "sha1": hashlib.sha1(body.encode("utf-8")).hexdigest(),
            "text": body,
        })
        if start + size >= len(lines):
            break
    return chunks, None


def _scan_chunks(cfg: dict, work_dir: Path, index_dir: Path,
                 tools_config: dict | None = None):
    """全量扫描 → (块列表, 跳过计数)。"""
    chunks: list[dict] = []
    skipped: dict[str, int] = {}
    for rel, path in _iter_files(cfg, work_dir, index_dir, tools_config):
        file_chunks, reason = _chunk_file(cfg, rel, path)
        if reason:
            skipped[reason] = skipped.get(reason, 0) + 1
            continue
        chunks.extend(file_chunks)
    return chunks, skipped


# ============================================================
# Embedding（OpenAI 兼容 /embeddings——stdlib HTTP，fail-visible）
# ============================================================

def _embed(cfg: dict, texts: list[str]) -> list[list[float]]:
    """批量向量化——**经协议层** `protocols/vector`（官方 `openai` SDK）。

    此前为**手写 stdlib HTTP**，违反 `ROADMAP.md` §零 第5条（协议实现优先用权威
    SDK、不手写协议解析）；2026-10-14 批3 收拢到协议包。`dimension` 校验是**工具侧
    策略**，故留在本处（协议包只做协议）。
    """
    from deeparche.protocols.vector import EmbeddingClient, VectorError

    if not texts:
        return []
    api_key = _api_key(cfg)
    if not api_key:
        raise CodeIndexError(
            f"缺少凭证：`[tools.code_index].api_key` = {cfg.get('api_key')!r} 未解析出值"
            "（`${VAR}` 形式需对应环境变量就绪；也可直接配明文）")
    client = EmbeddingClient(
        base_url=str(cfg["base_url"]), api_key=api_key,
        model=str(cfg["model"]), timeout=float(cfg["timeout_s"]))
    try:
        result = client.embed(list(texts))
    except VectorError as exc:
        raise CodeIndexError(f"embedding 请求失败：{exc}") from exc
    dim = int(cfg.get("dimension") or 0)
    if dim and result.dimension != dim:
        raise CodeIndexError(
            f"[tools.code_index].dimension={dim} 与实际向量维度 "
            f"{result.dimension} 不一致")
    return result.vectors



def _lock_path(index_dir: Path) -> Path:
    return index_dir.parent / (index_dir.name + ".lock")


class _IndexLock:
    """跨进程单写者锁（index/reset）；查询不加锁。"""

    def __init__(self, index_dir: Path,
                 timeout_s: float | None = None) -> None:
        self._path = _lock_path(index_dir)
        self._timeout_s = (_LOCK_TIMEOUT_S if timeout_s is None
                           else float(timeout_s))
        self._fd: int | None = None

    def __enter__(self) -> "_IndexLock":
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._fd = os.open(str(self._path), os.O_RDWR | os.O_CREAT, 0o600)
        try:
            if os.fstat(self._fd).st_size == 0:
                os.write(self._fd, b"\0")
            deadline = time.monotonic() + self._timeout_s
            if os.name == "nt":
                import msvcrt
                while True:
                    try:
                        os.lseek(self._fd, 0, os.SEEK_SET)
                        msvcrt.locking(self._fd, msvcrt.LK_NBLCK, 1)
                        return self
                    except OSError as exc:
                        if time.monotonic() >= deadline:
                            raise CodeIndexError(
                                "另一个 code_index index/reset 正在运行"
                                "（索引锁超时）") from exc
                        time.sleep(0.05)
            import fcntl
            while True:
                try:
                    fcntl.flock(self._fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    return self
                except OSError as exc:
                    if time.monotonic() >= deadline:
                        raise CodeIndexError(
                            "另一个 code_index index/reset 正在运行"
                            "（索引锁超时）") from exc
                    time.sleep(0.05)
        except Exception:
            os.close(self._fd)
            self._fd = None
            raise

    def __exit__(self, exc_type, exc, tb) -> None:
        if self._fd is None:
            return
        fd = self._fd
        self._fd = None
        try:
            if os.name == "nt":
                import msvcrt
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _write_bytes(path: Path, data: bytes) -> None:
    with open(path, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())


def _fsync_file(path: Path) -> None:
    with open(path, "rb+") as f:
        os.fsync(f.fileno())


def _fsync_dir(path: Path) -> None:
    try:
        if os.name != "nt":
            fd = os.open(str(path), os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
    except OSError:
        pass


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _read_manifest(index_dir: Path) -> dict | None:
    path = index_dir / _MANIFEST
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise CodeIndexError(f"索引 manifest 损坏（可 reset 后重建）：{exc}")


def _read_vectors(gen_dir: Path, count: int, dim: int) -> list[list[float]]:
    path = gen_dir / _VECTORS
    expected = int(count) * int(dim) * 4
    try:
        actual = path.stat().st_size
    except OSError as exc:
        raise _GenerationUnavailable(
            f"活动 generation 的 vectors 缺失（可 reset 后重建）：{exc}") from exc
    if actual != expected:
        raise CodeIndexError(
            f"索引向量文件长度不符（期望 {expected}，实际 {actual}）"
            "——可 reset 后重建")
    buf = array.array("f")
    try:
        with open(path, "rb") as f:
            buf.fromfile(f, int(count) * int(dim))
    except (OSError, EOFError, ValueError) as exc:
        raise CodeIndexError(f"索引向量文件损坏（可 reset 后重建）：{exc}")
    return [list(buf[i * dim:(i + 1) * dim]) for i in range(count)]


def _pack_vectors(vectors: list[list[float]]) -> tuple[bytes, str]:
    buf = array.array("f")
    for vec in vectors:
        buf.extend(vec)
    data = buf.tobytes()
    return data, _sha256_bytes(data)


def _require_current_manifest(manifest: dict) -> str:
    version = int(manifest.get("format_version") or 0)
    if version != _FORMAT_VERSION:
        raise CodeIndexError(
            f"旧索引格式（v{version or '?'}）不再读取——"
            "请运行 /code_index reset 后重新 index")
    generation = str(manifest.get("generation") or "")
    if (not generation.startswith("gen-")
            or generation in ("gen-", ".", "..")
            or "/" in generation or "\\" in generation):
        raise CodeIndexError("manifest.generation 非法（请 reset 后重建）")
    return generation


def _active_generation(index_dir: Path, manifest: dict) -> tuple[str, Path]:
    generation = _require_current_manifest(manifest)
    gen_dir = index_dir / "generations" / generation
    if not gen_dir.is_dir():
        raise _GenerationUnavailable(
            f"活动 generation 缺失（{generation}；可 reset 后重建）")
    return generation, gen_dir


def _validate_source(gen_dir: Path, manifest: dict) -> tuple[int, int]:
    _require_current_manifest(manifest)
    chunks = manifest.get("chunks")
    if not isinstance(chunks, list):
        raise CodeIndexError("索引 manifest 缺少 chunks")
    dim = int(manifest.get("dim") or 0)
    count = len(chunks)
    path = gen_dir / _VECTORS
    try:
        size = path.stat().st_size
    except OSError as exc:
        raise _GenerationUnavailable(
            f"活动 generation 的 vectors 缺失（可 reset 后重建）：{exc}") from exc
    expected = count * dim * 4
    if size != expected:
        raise CodeIndexError(
            f"索引源不一致：vectors 长度 {size} != {expected}"
            "（可 reset 后重建）")
    if int(manifest.get("vector_bytes", -1)) != expected:
        raise CodeIndexError("manifest.vector_bytes 与 vectors 不一致")
    expected_sha = str(manifest.get("vector_sha256") or "")
    if not expected_sha:
        raise CodeIndexError("manifest 缺少 vector_sha256")
    actual_sha = _sha256_file(path)
    if actual_sha != expected_sha:
        raise CodeIndexError(
            "索引源校验失败：vectors.f32 的 sha256 与 manifest 不一致"
            "（可 reset 后重建）")
    return dim, count


def _build_faiss_index(vectors: list[list[float]], dim: int,
                       gen_dir: Path, model: str, base_url: str):
    if not vectors:
        return None, None
    import numpy as np
    import faiss

    matrix = np.asarray(vectors, dtype=np.float32)
    norms = np.linalg.norm(matrix, axis=1)
    good = norms > 0
    matrix[good] /= norms[good, None]
    matrix[~good] = 0.0
    index = faiss.IndexFlatIP(int(dim))
    index.add(matrix)
    tmp = gen_dir / f".faiss-{uuid.uuid4().hex}.tmp"
    try:
        # 字节序列化：不把路径交给 faiss C++（Windows 中文路径安全）
        data = np.asarray(faiss.serialize_index(index),
                          dtype=np.uint8).tobytes()
        _write_bytes(tmp, data)
        _fsync_file(tmp)
        meta = {
            "format": _INDEX_FORMAT,
            "sha256": _sha256_bytes(data),
            "bytes": len(data),
            "count": len(vectors),
            "dim": int(dim),
            "model": model,
            "base_url": base_url,
            "normalized": True,
        }
        return tmp, meta
    except Exception:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def _load_faiss_index(gen_dir: Path, manifest: dict, cfg: dict):
    meta = manifest.get("index")
    if not isinstance(meta, dict):
        return None, "缺失"
    if meta.get("format") != _INDEX_FORMAT:
        return None, "格式不匹配"
    dim = int(manifest.get("dim") or 0)
    count = len(manifest.get("chunks") or [])
    if meta.get("model") != cfg.get("model") \
            or meta.get("base_url") != cfg.get("base_url"):
        return None, "模型/端点不匹配"
    if meta.get("normalized") is not True \
            or int(meta.get("dim") or -1) != dim \
            or int(meta.get("count") or -1) != count:
        return None, "元数据不匹配"
    path = gen_dir / _FAISS
    try:
        size = path.stat().st_size
    except OSError:
        return None, "缺失"
    if size != int(meta.get("bytes") or -1):
        return None, "长度不符"
    try:
        raw = path.read_bytes()
    except OSError:
        return None, "缺失"
    if len(raw) != int(meta.get("bytes") or -1):
        return None, "长度不符"
    if _sha256_bytes(raw) != str(meta.get("sha256") or ""):
        return None, "sha256 不符"
    try:
        import numpy as np
        import faiss
        index = faiss.deserialize_index(
            np.frombuffer(raw, dtype=np.uint8))
    except Exception:
        return None, "损坏/不可读"
    if int(index.d) != dim or int(index.ntotal) != count:
        return None, "维度/count 不符"
    return index, "就绪"


def _faiss_results(index, qvec: list[float], top_k: int, count: int):
    import numpy as np
    q = np.asarray([qvec], dtype=np.float32)
    norm = float(np.linalg.norm(q))
    if norm == 0.0 or count <= 0:
        return None
    q /= norm
    k = min(int(top_k), int(count))
    try:
        distances, ids = index.search(q, k)
    except Exception:
        return None
    rows = []
    for score, idx in zip(distances[0], ids[0]):
        idx = int(idx)
        if idx < 0 or idx >= count:
            return None
        rows.append((float(score), idx))
    rows.sort(key=lambda item: (-item[0], item[1]))
    return rows


def _exact_results(vectors: list[list[float]], qvec: list[float]):
    qnorm = math.sqrt(sum(x * x for x in qvec)) or 1.0
    scored = []
    for i, vec in enumerate(vectors):
        norm = math.sqrt(sum(x * x for x in vec)) or 1.0
        dot = sum(a * b for a, b in zip(qvec, vec))
        scored.append((dot / (qnorm * norm), i))
    scored.sort(key=lambda item: item[0], reverse=True)
    return scored


def _write_generation(gen_dir: Path, manifest: dict, vector_bytes: bytes,
                      faiss_tmp: Path | None) -> None:
    gen_dir.mkdir(parents=True, exist_ok=True)
    _write_bytes(gen_dir / _VECTORS, vector_bytes)
    if faiss_tmp is not None:
        replace_with_retry(faiss_tmp, gen_dir / _FAISS)
        _fsync_file(gen_dir / _FAISS)
    _fsync_dir(gen_dir)
    manifest["format_version"] = _FORMAT_VERSION
    manifest["vector_bytes"] = len(vector_bytes)
    manifest["vector_sha256"] = _sha256_bytes(vector_bytes)


def _commit_manifest(index_dir: Path, manifest: dict) -> None:
    tmp = index_dir / f".manifest-{uuid.uuid4().hex}.tmp"
    try:
        _write_bytes(
            tmp,
            json.dumps(manifest, ensure_ascii=False, indent=1).encode("utf-8"),
        )
        replace_with_retry(tmp, index_dir / _MANIFEST)
        _fsync_dir(index_dir)
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass


def _cleanup_generations(index_dir: Path, active: str) -> None:
    gen_root = index_dir / "generations"
    if gen_root.is_dir():
        for p in gen_root.iterdir():
            if p.name == active:
                continue
            try:
                if p.is_dir():
                    import shutil
                    shutil.rmtree(p, ignore_errors=True)
                else:
                    p.unlink()
            except OSError:
                pass
    # 清理 manifest/generation 临时文件；根目录旧 v1/v2 vectors/index 也移除。
    for p in index_dir.iterdir():
        if p.name.startswith((".tmp-", ".manifest-", ".faiss-")) \
                or p.name in (_VECTORS, _FAISS):
            try:
                if p.is_dir():
                    import shutil
                    shutil.rmtree(p, ignore_errors=True)
                else:
                    p.unlink()
            except OSError:
                pass


def _action_index(cfg: dict, work_dir: Path,
                  tools_config: dict | None = None) -> str:
    _validate_config(cfg, need_endpoint=True)
    t0 = time.time()
    index_dir = _index_dir(cfg, work_dir)
    faiss_tmp = None
    gen_dir = None
    committed = False
    cleanup_warn = ""
    with _IndexLock(
            index_dir, timeout_s=float(cfg.get("lock_timeout_s"))):
        index_dir.mkdir(parents=True, exist_ok=True)
        old = _read_manifest(index_dir)
        old_gen = None
        if old is not None:
            _require_current_manifest(old)
            try:
                _old_id, old_gen = _active_generation(index_dir, old)
            except _GenerationUnavailable:
                # v3 manifest 指向的活动 generation 已丢失：视为无旧可复用，
                # 本 action 重新 scan/embed；旧 manifest 在新提交前保持不变。
                old_gen = None
        # 仅清理非活动 generation 与临时文件；旧 format 已在上面拒绝。
        _cleanup_generations(
            index_dir, old_gen.name if old_gen is not None else "")
        chunks, skipped = _scan_chunks(cfg, work_dir, index_dir, tools_config)
        if len(chunks) > int(cfg["max_chunks"]):
            raise CodeIndexError(
                f"块数 {len(chunks)} 超过 max_chunks={cfg['max_chunks']}——"
                "请收窄 [tools.code_index].include/exclude 或调大 max_chunks"
                "（不静默截断）")
        reused = 0
        old_vectors: dict[str, list[float]] = {}
        if old is not None and old_gen is not None \
                and old.get("model") == cfg.get("model") \
                and old.get("base_url") == cfg.get("base_url") \
                and old.get("chunks"):
            try:
                dim0 = int(old.get("dim") or 0)
                _validate_source(old_gen, old)
                vecs = _read_vectors(old_gen, len(old["chunks"]), dim0)
                old_vectors = {
                    c["sha1"]: v for c, v in zip(old["chunks"], vecs)
                    if c.get("sha1")
                }
            except CodeIndexError:
                old_vectors = {}
        to_embed = [c for c in chunks if c["sha1"] not in old_vectors]
        new_vectors: list[list[float]] = []
        batch = int(cfg["batch"])
        for i in range(0, len(to_embed), batch):
            new_vectors.extend(_embed(
                cfg, [c["text"] for c in to_embed[i:i + batch]]))
        fresh = {c["sha1"]: v for c, v in zip(to_embed, new_vectors)}
        vectors: list[list[float]] = []
        for c in chunks:
            vec = fresh.get(c["sha1"]) or old_vectors.get(c["sha1"])
            if vec is None:
                raise CodeIndexError(
                    f"内部错误：块无向量（{c['path']}:{c['start']}）")
            vectors.append(vec)
            reused += 1 if c["sha1"] in old_vectors else 0
        dim = len(vectors[0]) if vectors else int(cfg.get("dimension") or 0)
        vector_bytes, _vector_sha = _pack_vectors(vectors)
        gen_id = f"gen-{uuid.uuid4().hex}"
        gen_dir = index_dir / "generations" / gen_id
        gen_dir.mkdir(parents=True, exist_ok=False)
        faiss_meta = None
        faiss_warn = ""
        try:
            faiss_tmp, faiss_meta = _build_faiss_index(
                vectors, dim, gen_dir,
                str(cfg.get("model") or ""), str(cfg.get("base_url") or ""))
        except Exception as exc:  # noqa: BLE001
            faiss_warn = (
                f"FAISS sidecar 不可用（精确查询仍可用）："
                f"{type(exc).__name__}: {exc}")
        manifest = {
            "format_version": _FORMAT_VERSION,
            "generation": gen_id,
            "model": cfg.get("model"),
            "base_url": cfg.get("base_url"),
            "dim": dim,
            "chunk_lines": int(cfg["chunk_lines"]),
            "chunk_overlap": int(cfg["chunk_overlap"]),
            "created": time.strftime("%Y-%m-%d %H:%M:%S"),
            "files": sorted({c["path"] for c in chunks}),
            "skipped": skipped,
            "chunks": [
                {k: c[k] for k in ("path", "start", "end", "sha1")}
                for c in chunks
            ],
        }
        if faiss_meta is not None:
            manifest["index"] = faiss_meta
        try:
            _write_generation(gen_dir, manifest, vector_bytes, faiss_tmp)
            _validate_source(gen_dir, manifest)
            if faiss_meta is not None:
                idx, state = _load_faiss_index(gen_dir, manifest, cfg)
                if idx is None:
                    raise CodeIndexError(
                        f"生成 FAISS 后校验失败（{state}）")
            _commit_manifest(index_dir, manifest)
            committed = True
        finally:
            if faiss_tmp is not None:
                try:
                    faiss_tmp.unlink()
                except OSError:
                    pass
            if not committed and gen_dir is not None:
                import shutil
                shutil.rmtree(gen_dir, ignore_errors=True)
        try:
            _cleanup_generations(index_dir, gen_id)
        except Exception as exc:  # noqa: BLE001
            cleanup_warn = f"旧 generation 清理失败（不影响新索引）：{exc}"
    elapsed = time.time() - t0
    skipped_txt = (
        "；跳过 " + ", ".join(f"{k}×{v}" for k, v in skipped.items())
        if skipped else "")
    faiss_txt = "FAISS 就绪" if faiss_meta is not None else (
        faiss_warn or "FAISS 未生成（精确查询仍可用）")
    warn = f"\n{warning}" if (warning := cleanup_warn) else ""
    return (
        f"✅ 索引完成：{len(chunks)} 块 / {len(manifest['files'])} 文件"
        f"（新嵌入 {len(to_embed)}，复用 {reused}；模型 {cfg.get('model')}；"
        f"维度 {dim}；耗时 {elapsed:.1f}s）{skipped_txt}\n"
        f"generation: {gen_id}\n"
        f"派生索引: {faiss_txt}\n"
        f"索引目录: {index_dir}{warn}")


def _query_once(cfg: dict, work_dir: Path, text: str,
                tools_config: dict | None = None,
                offset: int = 0) -> str:
    index_dir = _index_dir(cfg, work_dir)
    manifest = _read_manifest(index_dir)
    if manifest is None:
        raise CodeIndexError(
            f"索引不存在（{index_dir}）——请先 action=\"index\" 建立索引")
    _require_current_manifest(manifest)
    if manifest.get("model") != cfg.get("model") \
            or manifest.get("base_url") != cfg.get("base_url"):
        raise CodeIndexError(
            f"索引模型/端点（{manifest.get('model')} / "
            f"{manifest.get('base_url')}）与当前配置"
            f"（{cfg.get('model')} / {cfg.get('base_url')}）不一致"
            "——请重新 index 或改回配置")
    _gen_id, gen_dir = _active_generation(index_dir, manifest)
    dim, count = _validate_source(gen_dir, manifest)
    if count == 0:
        return f"（无命中：0 块中无 score ≥ {cfg.get('min_score') or 0.0}）"
    qvec = _embed(cfg, [text])[0]
    if len(qvec) != dim:
        raise CodeIndexError(
            f"query 向量维度（{len(qvec)}）与索引（{dim}）不一致"
            "——请重新 index")
    top_k = int(cfg["top_k"])
    page_offset = max(0, int(offset or 0))
    index, _state = _load_faiss_index(gen_dir, manifest, cfg)
    if index is not None:
        # 2026-11-13（OUT-000233）：分页需要前 offset+top_k 条候选；
        # top_k 仍是页大小（不是全量窗口）。
        sidecar = _faiss_results(index, qvec, top_k + page_offset, count)
        if sidecar is not None:
            return _render_results(
                cfg, work_dir, manifest, sidecar, count, tools_config,
                offset=page_offset)
    vectors = _read_vectors(gen_dir, count, dim)
    return _render_results(
        cfg, work_dir, manifest, _exact_results(vectors, qvec), count,
        tools_config, offset=page_offset)


def _action_query(cfg: dict, work_dir: Path, text: str,
                  tools_config: dict | None = None,
                  offset: int = 0) -> str:
    _validate_config(cfg, need_endpoint=True)
    if not text:
        raise CodeIndexError("query 需要 text 参数（问题/关键词文本）")
    last: Exception | None = None
    for attempt in range(5):
        try:
            return _query_once(cfg, work_dir, text, tools_config, offset)
        except _GenerationUnavailable as exc:
            last = exc
            if attempt < 4:
                continue
            raise
    raise last or CodeIndexError("活动 generation 不可用")


def _render_results(cfg: dict, work_dir: Path, manifest: dict,
                    scored, total: int,
                    tools_config: dict | None = None,
                    offset: int = 0) -> str:
    min_score = float(cfg.get("min_score") or 0.0)
    top_k = int(cfg["top_k"])
    page_offset = max(0, int(offset or 0))
    matches = [
        (s, manifest["chunks"][i]) for s, i in scored if s >= min_score
    ]
    total_hits = len(matches)
    picked = (matches[page_offset:page_offset + top_k] if top_k
              else matches[page_offset:])
    if not picked:
        extra = (f"；offset={page_offset} 超出命中 {total_hits} 条"
                 if total_hits else "")
        return (f"（无命中：{total} 块中无 score ≥ {min_score}{extra}——"
                "可降低 [tools.code_index].min_score）")
    remaining = max(0, total_hits - page_offset - len(picked))
    lines = [f"✅ code_index 查询（模型 {manifest.get('model')}；"
             f"索引 {total} 块；命中 {total_hits}；本页 {len(picked)} 条"
             f"（offset={page_offset}）"
             + (f"；剩余 {remaining}" if remaining else "")
             + "）"]
    for rank, (score, chunk) in enumerate(picked, page_offset + 1):
        snippet = _snippet(work_dir, chunk, cfg.get("text_encodings") or ())
        lines.append(
            f"[{rank}] {chunk['path']}:{chunk['start']}-{chunk['end']}"
            f"  score={score:.3f}")
        if snippet:
            lines.append(f"    {snippet}")
    if remaining:
        lines.append(
            f"…（继续：action=\"query\", offset={page_offset + len(picked)}；"
            f"text 同上）")
    return _store_if_big(cfg, work_dir, "\n".join(lines), tools_config)


def _snippet(work_dir: Path, chunk: dict,
             text_encodings: tuple[str, ...] = ()) -> str:
    """片段预览（拒绝符号链接/越界路径；首 2 行非空——截断 160 字符）。

    预览读取与索引使用同一编码策略（`file_io.read_text`）；不可解码时
    跳过预览（可见跳过在索引阶段已计数）。
    """
    path = work_dir / chunk["path"]
    if path.is_symlink():
        return ""
    try:
        root = work_dir.resolve()
        resolved = path.resolve()
        if not resolved.is_relative_to(root):
            return ""
        lines = read_text(resolved, encodings=text_encodings).text.splitlines()
    except (OSError, FidelityError):
        return ""
    body = lines[chunk["start"] - 1:chunk["end"]]
    picked = [ln.strip() for ln in body if ln.strip()][:2]
    return " | ".join(picked)[:160]


def _store_if_big(cfg: dict, work_dir: Path, text: str,
                  tools_config: dict | None = None) -> str:
    """超预算 → store_preview 落盘（产品落盘目录单源——可见截断兜底）。"""
    from deeparche.builtin.output_store import store_preview
    from deeparche.product.tools.registry import (
        build_tool_limits,
        resolve_dump_dir,
    )
    limits = build_tool_limits(tools_config or {})
    dump_dir = resolve_dump_dir(tools_config or {}, str(work_dir))
    budget = int(getattr(limits, "result_budget", 20000) or 20000)
    return store_preview(text, "code_index", dump_dir, budget, str(work_dir))


def _action_status(cfg: dict, work_dir: Path) -> str:
    index_dir = _index_dir(cfg, work_dir)
    manifest = _read_manifest(index_dir)
    configured = all(str(cfg.get(k) or "").strip()
                     for k in ("base_url", "model", "api_key"))
    lines = ["code_index 状态："]
    lines.append("- 配置: " + ("已配置" if configured else
                               "**未配置**（需要 [tools.code_index].base_url/"
                               "model/api_key）"))
    lines.append(f"- 模型: {cfg.get('model') or '（未配置）'}")
    lines.append(f"- 端点: {str(cfg.get('base_url') or '（未配置）').rstrip('/')}")
    lines.append(f"- 凭证: {'已配置' if _api_key(cfg) else '**未配置**'}"
                 "（不打印变量名与值）")
    if manifest is None:
        lines.append(f"- 索引: 不存在（{index_dir}）——action=\"index\" 建立")
        return "\n".join(lines)
    version = int(manifest.get("format_version") or 0)
    if version != _FORMAT_VERSION:
        lines.append(
            f"- 索引: 旧索引格式（v{version or '?'}）——请运行 "
            "/code_index reset 后重新 index")
        return "\n".join(lines)
    try:
        generation, gen_dir = _active_generation(index_dir, manifest)
    except CodeIndexError as exc:
        lines.append(f"- 索引: 活动 generation 不可用（{exc}）")
        return "\n".join(lines)
    size = sum(
        p.stat().st_size for p in [index_dir / _MANIFEST, gen_dir]
        for p in (p.rglob("*") if p.is_dir() else [p]) if p.is_file())
    source_state = "ok"
    try:
        _validate_source(gen_dir, manifest)
    except CodeIndexError as exc:
        source_state = f"**异常**（{exc}）"
    index_meta = manifest.get("index")
    if not isinstance(index_meta, dict):
        faiss_state = "缺失（精确查询回退）"
    elif not (gen_dir / _FAISS).is_file():
        faiss_state = "缺失（精确查询回退）"
    elif (
            index_meta.get("format") != _INDEX_FORMAT
            or index_meta.get("model") != manifest.get("model")
            or index_meta.get("base_url") != manifest.get("base_url")
            or int(index_meta.get("dim") or -1) != int(manifest.get("dim") or 0)
            or int(index_meta.get("count") or -1) != len(manifest.get("chunks") or [])
            or index_meta.get("normalized") is not True):
        faiss_state = "元数据不匹配（精确查询回退）"
    elif (gen_dir / _FAISS).stat().st_size != int(
            index_meta.get("bytes") or -1) \
            or _sha256_file(gen_dir / _FAISS) != str(
                index_meta.get("sha256") or ""):
        faiss_state = "校验失败（精确查询回退）"
    else:
        faiss_state = "就绪"
    lines.append(f"- 索引: 就绪（{index_dir}）")
    lines.append(f"- generation: {generation} | 存储格式: v{version} | "
                 f"源校验: {source_state} | FAISS: {faiss_state}")
    lines.append(f"- 块数: {len(manifest.get('chunks') or [])} | "
                 f"文件数: {len(manifest.get('files') or [])} | 维度: "
                 f"{manifest.get('dim')}")
    lines.append(f"- 索引模型: {manifest.get('model')} | "
                 f"创建时间: {manifest.get('created')} | "
                 f"大小: {size / 1024:.1f} KB")
    if manifest.get("skipped"):
        lines.append(f"- 跳过: {manifest['skipped']}")
    return "\n".join(lines)


def _action_reset(cfg: dict, work_dir: Path) -> str:
    import shutil
    index_dir = _index_dir(cfg, work_dir)
    root = Path(work_dir).resolve()
    # 双重边界：不依赖 _index_dir 的返回值，reset 前再次确认，禁止 rmtree
    # 工作区根或任意越界目录。
    if index_dir == root or not index_dir.is_relative_to(root):
        raise CodeIndexError(
            "[tools.code_index].index_dir reset 被拒绝：路径不在工作区内或等于工作区根")
    if not index_dir.is_dir():
        return f"（无索引可删：{index_dir}）"
    with _IndexLock(
            index_dir, timeout_s=float(cfg.get("lock_timeout_s"))):
        size = sum(
            p.stat().st_size for p in index_dir.rglob("*") if p.is_file())
        shutil.rmtree(index_dir)
    return f"✅ 已删除索引目录: {index_dir}（释放 {size / 1024:.1f} KB）"


def run_action(action: str = "status", text: str = "",
               work_dir: Path | None = None,
               tools_config: dict | None = None,
               offset: int = 0) -> str:
    """动作分发（**工具面与命令面的共同入口**——单一实现）。

    公开名（原 `_run`）——`process_entry` 调用本函数；`/code_index` 命令经
    ToolHost 执行同一 process entry，保证"命令与工具同源"（不是两套逻辑）。
    """
    work = Path(work_dir or os.getcwd()).resolve()
    act = (action or "status").strip().lower()
    if act not in ("index", "query", "status", "reset"):
        return (f"错误: action 非法: {action!r}（可选: index / query / "
                "status / reset）")
    try:
        cfg = _load_config(tools_config)
        if act == "index":
            return _action_index(cfg, work, tools_config)
        if act == "query":
            return _action_query(cfg, work, text, tools_config, offset)
        if act == "status":
            return _action_status(cfg, work)
        return _action_reset(cfg, work)
    except CodeIndexError as exc:
        return f"错误: {exc}"
    except Exception as exc:  # 未预期——可见（不静默）
        return f"错误: code_index 异常: {type(exc).__name__}: {exc}"


PROCESS_ENTRY = "deeparche.product.tools.packs.code_index.entry:process_entry"


def process_entry(args: dict) -> dict:
    """P6.1 process entry——ToolHost 的唯一 code_index 执行入口。

    工作区固定为 worker 的 cwd（ToolHost.cwd，来自可信装配配置）；
    模型参数中的 work_dir 一律忽略，防止任意路径扫描/索引。
    """
    action = str(args.get("action") or "status")
    text = str(args.get("text") or "")
    work_dir = Path(os.getcwd()).resolve()
    try:
        offset = max(0, int(args.get("offset") or 0))
    except (TypeError, ValueError):
        offset = 0
    from deeparche.product.tools.registry import process_tools_config
    return {"text": run_action(action, text, work_dir,
                               tools_config=process_tools_config(),
                               offset=offset)}


# ============================================================
# 注册
# ============================================================

def register(registry, *, work_dir: str,
             tools_config: dict | None = None) -> None:
    """注册 code_index 工具（process-only；命令面与工具面共用 process entry）。"""
    with open(_PACK_DIR / "tool.toml", "rb") as f:
        desc = (tomllib.load(f).get("tool") or {}).get("description") or ""
    if not desc.strip():
        raise ValueError("code_index: tool.toml 缺 description")

    defaults = _load_defaults()
    default_top_k = int(defaults.get("top_k") or 5)

    registry.add(
        name="code_index",
        description=desc.strip(),
        parameters={
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "description": ("index=建立/更新向量索引；query=语义查询"
                                    "（需 text）；status=查看索引状态；"
                                    "reset=删除索引"),
                },
                "text": {
                    "type": "string",
                    "description": f"query 的问题/关键词文本（默认返回 top "
                                   f"{default_top_k} 条）",
                },
                "offset": {
                    "type": "integer",
                    "description": "query 结果起始排名（0-based；默认 0；满页时用页脚 offset 继续）",
                },
            },
            "required": ["action"],
        },
        fn=run_action,
        process_entry=PROCESS_ENTRY,
        run_mode="process",
        writes_local=True,
        network_access=True,
        risk_level="medium",
    )
    from deeparche.core.tools import CommandDef
    from deeparche.core.command_grammar import A, G
    from deeparche.product.tools.packs.code_index.code_index_cmd import (
        cmd_code_index,
    )
    registry.add_command(CommandDef(
        "/code_index",
        '代码向量索引（手动控制）：status | index | query "<文本>" | reset'
        "——查询/建索引/删除索引目录；与工具 code_index 同一 process 实现",
        cmd_code_index,
        grammar=G(subs={
            "status": G(), "index": G(), "reset": G(),
            "query": G(positionals=(A("none", name="text", free_text=True,
                                      required=True),)),
        }, label_source="code_index_args")))
