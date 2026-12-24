"""BM25 检索（内置会话记忆的检索算法——纯标准库）。

设计（2026-12-23 PLAN-000483 / OUT-000821）
------------------------------------------
- **只允许标准库**：不引入第三方 BM25/numpy/scipy/numba/原生扩展；
- **ASCII 词 + CJK bigram**：ASCII 走小写 `[a-z0-9_]+`；连续 CJK 串切成
  二元组（单字串保留单字）——不依赖分词模型；
- **BM25 Okapi**（k1=1.5 / b=0.75）+ **相对分数下限**（默认保留最佳分的
  40%）——避免"只要沾一个词就全返回"；
- **无 IO / 无状态持久化**：调用方给 `{key: text}`，本模块只负责评分与排序。

职责：builtin 内部检索算法单源（`memory_tool` 使用；本模块不注册工具、
不读配置、不拼路径）。
"""

from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass

#: ASCII 词（小写后）——数字/下划线视为词内字符（与常见标识符一致）。
_ASCII_WORD = re.compile(r"[a-z0-9_]+")

#: CJK 连续串（CJK 统一表意文字 + 扩展 A + 兼容表意文字）。
_CJK_RUN = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]+")

#: BM25 Okapi 参数（标准默认值；不在工具层暴露——避免第二套调参面）。
K1 = 1.5
B = 0.75

#: 相对分数下限：低于 `最佳分 * SCORE_FLOOR_RATIO` 的命中不返回。
SCORE_FLOOR_RATIO = 0.4


def tokenize(text: str) -> list[str]:
    """文本 → 检索词（ASCII word + CJK bigram）。

    大小写不敏感（统一小写）；标点/空白即分隔。CJK 单字串保留单字，
    否则输出全部相邻二元组（"路径校验" → "路径"/"径校"/"校验"）。
    """
    low = str(text or "").lower()
    tokens = _ASCII_WORD.findall(low)
    for run in _CJK_RUN.findall(low):
        if len(run) == 1:
            tokens.append(run)
        else:
            tokens.extend(run[i:i + 2] for i in range(len(run) - 1))
    return tokens


@dataclass(frozen=True)
class Hit:
    """一条检索命中（key 由调用方定义——memory 工具里是记忆 id）。"""

    key: str
    score: float


class BM25Index:
    """文档集 BM25 索引（构建一次、多次查询；内存态、无 IO）。"""

    def __init__(self, docs: dict[str, str]) -> None:
        self._tf: dict[str, Counter[str]] = {}
        self._length: dict[str, int] = {}
        self._df: Counter[str] = Counter()
        for key, text in docs.items():
            tokens = tokenize(text)
            tf = Counter(tokens)
            self._tf[str(key)] = tf
            self._length[str(key)] = len(tokens)
            for term in tf:
                self._df[term] += 1
        self._count = len(self._tf)
        self._avg_length = (
            sum(self._length.values()) / self._count if self._count else 0.0)

    def search(self, query: str, *, limit: int = 0,
               floor_ratio: float = SCORE_FLOOR_RATIO) -> list[Hit]:
        """检索并按分数降序返回（同分按 key 升序）。

        Args:
            query: 查询文本（同 `tokenize` 规则）
            limit: 返回条数上限（<=0 = 不限）
            floor_ratio: 相对分数下限（<=0 = 不设下限）

        Returns:
            命中列表（已应用分数下限；key 唯一）
        """
        terms = list(dict.fromkeys(tokenize(query)))
        if not terms or not self._count:
            return []
        scores: dict[str, float] = {}
        for term in terms:
            df = self._df.get(term, 0)
            if not df:
                continue
            idf = math.log(1.0 + (self._count - df + 0.5) / (df + 0.5))
            for key, tf in self._tf.items():
                freq = tf.get(term, 0)
                if not freq:
                    continue
                norm = (self._length[key] / self._avg_length
                        if self._avg_length else 0.0)
                denom = freq + K1 * (1.0 - B + B * norm)
                scores[key] = (scores.get(key, 0.0)
                               + idf * freq * (K1 + 1.0) / denom)
        if not scores:
            return []
        best = max(scores.values())
        floor = best * max(0.0, float(floor_ratio))
        hits = [Hit(key=key, score=score) for key, score in scores.items()
                if score >= floor]
        hits.sort(key=lambda hit: (-hit.score, hit.key))
        if limit and limit > 0:
            hits = hits[:limit]
        return hits
