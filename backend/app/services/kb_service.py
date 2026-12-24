import logging
import math
import re
import traceback
from threading import Lock

import chromadb
import jieba
from chromadb.api.models.Collection import Collection
from chromadb.utils import embedding_functions
from rank_bm25 import BM25Okapi

from app.config import BASE_DIR
from app.services.text_splitter import split_text

jieba.setLogLevel(logging.WARNING)
logger = logging.getLogger(__name__)

_kb_lock = Lock()
_reranker_lock = Lock()

KB_DIR = BASE_DIR / "data" / "kb"
CHROMA_DIR = BASE_DIR / "data" / "chroma"
EMBINDING_MODEL_NAME = "BAAI/bge-small-zh-v1.5"
RERANKER_MODEL_NAME = "BAAI/bge-reranker-base"

VECTOR_BASELINE_TOP_K = 5
VECTOR_BASELINE_THRESHOLD = 0.5
HYBRID_VECTOR_TOP_K = 10
HYBRID_BM25_TOP_K = 10
RRF_K = 60
RRF_TOP_K = 8
RERANK_SCORE_THRESHOLD = 0.1
FINAL_TOP_K = 3
DEFAULT_SEARCH_MODE = "hybrid_rerank"
VALID_SEARCH_MODES = ("vector", "hybrid", "hybrid_rerank")

_SPECIAL_TOKEN_RE = re.compile(
    r"(?P<time_range>\d{1,2}:\d{2}\s*[-—–~－]\s*\d{1,2}:\d{2})"
    r"|(?P<time>\d{1,2}:\d{2})"
    r"|(?P<alnum>[A-Za-z0-9]+(?:[._-][A-Za-z0-9]+)*)"
)
_CHINESE_OR_ALNUM_RE = re.compile(r"[\u4e00-\u9fffA-Za-z0-9]")

_collection = None
_embedding_fn = None
_reranker = None

_bm25_index: BM25Okapi | None = None
_bm25_docs: list[dict] = []
_bm25_signature: tuple[tuple[str, str, int, str], ...] | None = None


def tokenize_text(text: str) -> list[str]:
    """中文使用 jieba 搜索引擎模式分词，同时完整保留英文、数字及时间段 token。"""
    if not text or not text.strip():
        return []

    tokens: list[str] = []
    pos = 0

    def _extend_chinese(segment: str) -> None:
        if not segment.strip():
            return
        for tok in jieba.lcut_for_search(segment):
            cleaned = tok.strip().lower()
            if cleaned and _CHINESE_OR_ALNUM_RE.search(cleaned):
                tokens.append(cleaned)

    for match in _SPECIAL_TOKEN_RE.finditer(text):
        _extend_chinese(text[pos : match.start()])
        if match.group("time_range"):
            parts = re.split(r"\s*[-—–~－]\s*", match.group("time_range"))
            normalized_range = f"{parts[0]}-{parts[1]}"
            tokens.append(normalized_range)
            tokens.extend(parts)
        elif match.group("time"):
            tokens.append(match.group("time"))
        elif match.group("alnum"):
            tokens.append(match.group("alnum").lower())
        pos = match.end()

    _extend_chinese(text[pos:])
    return tokens


def _sigmoid(value: float) -> float:
    if value >= 0:
        z = math.exp(-value)
        return 1.0 / (1.0 + z)
    z = math.exp(value)
    return z / (1.0 + z)


def get_embedding_fn():
    global _embedding_fn
    if _embedding_fn is not None:
        return _embedding_fn
    _embedding_fn = embedding_functions.SentenceTransformerEmbeddingFunction(
        model_name=EMBINDING_MODEL_NAME
    )
    return _embedding_fn


def get_reranker():
    global _reranker
    if _reranker is not None:
        return _reranker
    with _reranker_lock:
        if _reranker is not None:
            return _reranker
        import torch
        from sentence_transformers import CrossEncoder

        _reranker = CrossEncoder(
            RERANKER_MODEL_NAME,
            activation_fn=torch.nn.Identity(),
        )
        return _reranker


def _rebuild_bm25_index(
    docs: list[dict],
    signature: tuple[tuple[str, str, int, str], ...],
) -> None:
    """在 _kb_lock 保护下刷新内存 BM25 索引。"""
    global _bm25_index, _bm25_docs, _bm25_signature

    if not docs:
        _bm25_index = None
        _bm25_docs = []
        _bm25_signature = signature
        return

    tokenized_corpus = [tokenize_text(doc["content"]) for doc in docs]
    _bm25_docs = list(docs)
    _bm25_index = BM25Okapi(tokenized_corpus) if any(tokenized_corpus) else None
    _bm25_signature = signature


def get_collection() -> Collection:
    """复用向量库连接，每次使用前增量同步本地文档与内存 BM25 索引。"""
    global _collection

    with _kb_lock:
        if not KB_DIR.is_dir():
            raise RuntimeError("知识库目录不存在，请检查配置")

        # 连接只初始化一次，但文档同步每次都执行
        if _collection is None:
            CHROMA_DIR.mkdir(parents=True, exist_ok=True)
            client = chromadb.PersistentClient(path=str(CHROMA_DIR))
            _collection = client.get_or_create_collection(
                name="lab_kb",
                embedding_function=get_embedding_fn(),
            )

        col = _collection

        # 读取库里已有的文档，建立 ID -> 原文的对应关系
        stored = col.get(include=["documents"])
        old_docs = dict(zip(stored["ids"], stored["documents"] or []))

        active_ids = set()
        ids, docs, metas = [], [], []
        current_docs: list[dict] = []

        for path in sorted(KB_DIR.glob("*.md")):
            text = path.read_text(encoding="utf-8-sig").strip()
            if not text:
                continue

            chunks = split_text(text)

            for chunk_index, chunk in enumerate(chunks):
                doc_id = f"{path.stem}::chunk::{chunk_index}"
                active_ids.add(doc_id)
                current_docs.append(
                    {
                        "doc_id": doc_id,
                        "source": path.name,
                        "chunk_index": chunk_index,
                        "content": chunk,
                    }
                )

                # 片段内容没变，就不重新生成向量
                if old_docs.get(doc_id) == chunk:
                    continue

                ids.append(doc_id)
                docs.append(chunk)
                metas.append(
                    {
                        "source": path.name,
                        "chunk_index": chunk_index,
                    }
                )

        # ID 不存在则新增，已存在则更新原文和向量
        if ids:
            col.upsert(
                ids=ids,
                documents=docs,
                metadatas=metas,
            )

        # 本地已删除或清空的文档，也从向量库移除
        deleted_ids = list(set(old_docs) - active_ids)
        if deleted_ids:
            col.delete(ids=deleted_ids)

        # 仅当文档集合变化（或首次构建）时同步刷新内存 BM25 索引
        current_signature = tuple(
            (doc["doc_id"], doc["source"], doc["chunk_index"], doc["content"])
            for doc in current_docs
        )
        if _bm25_signature != current_signature:
            _rebuild_bm25_index(current_docs, current_signature)

        return col


def warmup():
    """启动时初始化向量库与重排模型，完成预热。"""
    col = get_collection()
    if col.count() > 0:
        col.query(query_texts=["预热"], n_results=1)
    try:
        reranker = get_reranker()
        reranker.predict([("预热", "预热")])
    except Exception:
        traceback.print_exc()


def _recall_vector(
    col: Collection,
    query: str,
    top_k: int,
    min_score: float | None = None,
) -> list[dict]:
    count = col.count()
    if count == 0:
        return []

    limit = min(top_k, count)
    res = col.query(query_texts=[query], n_results=limit)

    docs = (res.get("documents") or [[]])[0]
    metas = (res.get("metadatas") or [[]])[0]
    distances = (res.get("distances") or [[]])[0]

    chunks = []
    for doc, meta, dist in zip(docs, metas, distances):
        score = 1 / (1 + dist)
        if min_score is not None and score < min_score:
            continue

        chunks.append(
            {
                "source": meta.get("source") or "未知来源",
                "chunk_index": meta.get("chunk_index", 0),
                "content": doc,
                "score": score,
            }
        )

    chunks.sort(key=lambda item: item["score"], reverse=True)
    return chunks


def _recall_bm25(query: str, top_k: int = HYBRID_BM25_TOP_K) -> list[dict]:
    query_tokens = tokenize_text(query)
    if not query_tokens:
        return []

    with _kb_lock:
        bm25_index = _bm25_index
        bm25_docs = list(_bm25_docs)

    if bm25_index is None or not bm25_docs:
        return []

    scores = bm25_index.get_scores(query_tokens)
    scored: list[dict] = []
    for doc, raw_score in zip(bm25_docs, scores):
        score = float(raw_score)
        if score <= 0:
            continue
        scored.append(
            {
                "source": doc["source"],
                "chunk_index": doc["chunk_index"],
                "content": doc["content"],
                "score": score,
            }
        )

    scored.sort(key=lambda item: item["score"], reverse=True)
    return scored[:top_k]


def rrf_fuse(
    vector_chunks: list[dict],
    bm25_chunks: list[dict],
    k: int = RRF_K,
    top_k: int = RRF_TOP_K,
) -> list[dict]:
    """对向量与 BM25 两路召回结果进行倒数排名融合（RRF）。"""
    fused: dict[tuple[str, int], dict] = {}
    best_rank: dict[tuple[str, int], int] = {}

    for ranked_list in (vector_chunks, bm25_chunks):
        for rank, item in enumerate(ranked_list, start=1):
            key = (item["source"], item["chunk_index"])
            rrf_delta = 1.0 / (k + rank)
            if key not in fused:
                fused[key] = {
                    "source": item["source"],
                    "chunk_index": item["chunk_index"],
                    "content": item["content"],
                    "score": rrf_delta,
                }
                best_rank[key] = rank
            else:
                fused[key]["score"] += rrf_delta
                if rank < best_rank[key]:
                    best_rank[key] = rank

    ordered = sorted(
        fused.items(),
        key=lambda pair: (-pair[1]["score"], best_rank[pair[0]], pair[0][0], pair[0][1]),
    )
    return [item for _, item in ordered[:top_k]]


def _rerank_chunks(
    query: str,
    candidates: list[dict],
    top_k: int = FINAL_TOP_K,
    threshold: float = RERANK_SCORE_THRESHOLD,
) -> list[dict]:
    """使用 CrossEncoder 精排并按 Sigmoid 阈值过滤，失败时降级回 RRF 排序。"""
    if not candidates:
        return []

    try:
        reranker = get_reranker()
        pairs = [(query, item["content"]) for item in candidates]
        raw_scores = reranker.predict(pairs)
    except Exception as exc:
        logger.warning("Reranker 不可用或推理失败，降级回 RRF 排序: %s", exc)
        return candidates[:top_k]

    reranked: list[dict] = []
    for item, raw_score in zip(candidates, raw_scores):
        norm_score = _sigmoid(float(raw_score))
        if norm_score < threshold:
            continue
        reranked.append(
            {
                "source": item["source"],
                "chunk_index": item["chunk_index"],
                "content": item["content"],
                "score": norm_score,
            }
        )

    reranked.sort(key=lambda item: item["score"], reverse=True)
    return reranked[:top_k]


def search_chunks(
    query: str,
    mode: str = DEFAULT_SEARCH_MODE,
    top_k: int = FINAL_TOP_K,
) -> list[dict]:
    """检索并返回实际选中的片段。

    mode:
      - "vector": 纯向量基线检索（召回 Top-5，换算分 >= 0.5，返回 Top-3）
      - "hybrid": 向量 Top-10 + BM25 Top-10 → RRF 融合（k=60，取 Top-8）→ 返回 Top-3
      - "hybrid_rerank": 混合检索 RRF Top-8 → CrossEncoder 精排与 Sigmoid 阈值过滤 → 返回 Top-3
    """
    if mode not in VALID_SEARCH_MODES:
        raise ValueError(f"不支持的检索模式: {mode}")

    col = get_collection()
    if col.count() == 0:
        return []

    if mode == "vector":
        return _recall_vector(
            col,
            query,
            top_k=VECTOR_BASELINE_TOP_K,
            min_score=VECTOR_BASELINE_THRESHOLD,
        )[:top_k]

    vector_candidates = _recall_vector(
        col,
        query,
        top_k=HYBRID_VECTOR_TOP_K,
        min_score=None,
    )
    bm25_candidates = _recall_bm25(query, top_k=HYBRID_BM25_TOP_K)
    rrf_candidates = rrf_fuse(
        vector_candidates,
        bm25_candidates,
        k=RRF_K,
        top_k=RRF_TOP_K,
    )

    if mode == "hybrid":
        return rrf_candidates[:top_k]

    return _rerank_chunks(
        query,
        rrf_candidates,
        top_k=top_k,
        threshold=RERANK_SCORE_THRESHOLD,
    )


def search(
    query: str,
    mode: str = DEFAULT_SEARCH_MODE,
    top_k: int = FINAL_TOP_K,
) -> str:
    """将检索片段整理成给模型阅读的文本"""
    chunks = search_chunks(query, mode=mode, top_k=top_k)

    parts = [
        f"[{chunk['source']} · 片段 {chunk['chunk_index'] + 1}]\n{chunk['content']}"
        for chunk in chunks
    ]

    return "\n\n".join(parts)
