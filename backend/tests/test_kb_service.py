import math
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from app.services import kb_service
from app.services.text_splitter import split_text


class MemoryCollection:
    def __init__(self):
        self.rows = {}
        self.upsert_calls = 0

    def count(self):
        return len(self.rows)

    def get(self, include):
        return {
            "ids": list(self.rows),
            "documents": [row[0] for row in self.rows.values()],
        }

    def upsert(self, ids, documents, metadatas):
        self.upsert_calls += 1
        self.rows.update(zip(ids, zip(documents, metadatas)))

    def delete(self, ids):
        for key in ids:
            self.rows.pop(key, None)


class KnowledgeBaseTests(unittest.TestCase):
    def setUp(self):
        self._orig_bm25_index = kb_service._bm25_index
        self._orig_bm25_docs = kb_service._bm25_docs
        self._orig_bm25_signature = kb_service._bm25_signature
        kb_service._bm25_index = None
        kb_service._bm25_docs = []
        kb_service._bm25_signature = None

    def tearDown(self):
        kb_service._bm25_index = self._orig_bm25_index
        kb_service._bm25_docs = self._orig_bm25_docs
        kb_service._bm25_signature = self._orig_bm25_signature

    def test_search_chunks_keeps_metadata_and_raw_content(self):
        collection = Mock()
        collection.count.return_value = 1
        collection.query.return_value = {
            "documents": [["raw evidence"]],
            "metadatas": [[{"source": "rules.md", "chunk_index": 2}]],
            "distances": [[0.25]],
        }
        with patch.object(kb_service, "get_collection", return_value=collection):
            result = kb_service.search_chunks("question", mode="vector")
        self.assertEqual(
            result,
            [
                {
                    "source": "rules.md",
                    "chunk_index": 2,
                    "content": "raw evidence",
                    "score": 0.8,
                }
            ],
        )

    def test_search_formats_sources_filters_and_limits_chunks(self):
        collection = Mock()
        collection.count.return_value = 5
        collection.query.return_value = {
            "documents": [["second", "best", "filtered", "third", "fourth"]],
            "metadatas": [
                [
                    {"source": "rules.md", "chunk_index": 0},
                    {"source": "rules.md", "chunk_index": 2},
                    {"source": "other.md", "chunk_index": 1},
                    {"source": "other.md", "chunk_index": 0},
                    {"source": "other.md", "chunk_index": 3},
                ]
            ],
            "distances": [[0.8, 0.1, 1.5, 0.9, 0.95]],
        }
        with patch.object(kb_service, "get_collection", return_value=collection), patch("builtins.print"):
            result = kb_service.search("question", mode="vector")
        self.assertEqual(
            result,
            "[rules.md · 片段 3]\nbest\n\n[rules.md · 片段 1]\nsecond\n\n[other.md · 片段 1]\nthird",
        )
        collection.query.assert_called_once_with(query_texts=["question"], n_results=5)

    def test_search_handles_empty_library_and_no_matching_chunks(self):
        collection = Mock()
        collection.count.return_value = 0
        with patch.object(kb_service, "get_collection", return_value=collection):
            self.assertEqual(kb_service.search("question"), "")
        collection.query.assert_not_called()
        collection.count.return_value = 1
        collection.query.return_value = {
            "documents": [["irrelevant"]],
            "metadatas": [[{"source": "other.md", "chunk_index": 0}]],
            "distances": [[2.0]],
        }
        with patch.object(kb_service, "get_collection", return_value=collection), patch("builtins.print"):
            self.assertEqual(kb_service.search("question", mode="vector"), "")

    def test_splitter_boundaries(self):
        self.assertEqual(split_text(" \n\t "), [])
        self.assertEqual(split_text("  abc  "), ["abc"])
        self.assertEqual(split_text("abcde", 5, 2), ["abcde"])
        self.assertEqual(split_text("abcdefghij", 5, 0), ["abcde", "fghij"])
        self.assertEqual(split_text("abcdefghij", 5, 2), ["abcde", "defgh", "ghij"])
        for size, overlap in [(0, 0), (-1, 0), (5, -1), (5, 5)]:
            with self.subTest(size=size, overlap=overlap):
                with self.assertRaises(ValueError):
                    split_text("abc", size, overlap)

    def test_chunk_sync_lifecycle(self):
        collection = MemoryCollection()
        collection.rows["rules"] = ("legacy whole document", {"source": "rules.md"})
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            path = directory / "rules.md"
            text = "".join(chr(0x4E00 + i) for i in range(1200))
            path.write_text(text, encoding="utf-8-sig")
            with patch.object(kb_service, "KB_DIR", directory), patch.object(
                kb_service, "_collection", collection
            ):
                kb_service.get_collection()
                expected = {
                    f"rules::chunk::{i}": (
                        chunk,
                        {"source": "rules.md", "chunk_index": i},
                    )
                    for i, chunk in enumerate(split_text(text))
                }
                self.assertEqual(collection.rows, expected)
                chunks = [row[0] for row in collection.rows.values()]
                self.assertEqual([len(chunk) for chunk in chunks], [500, 500, 360])
                self.assertEqual(
                    chunks[0] + "".join(chunk[80:] for chunk in chunks[1:]), text
                )

                kb_service.get_collection()
                self.assertEqual(collection.upsert_calls, 1)

                path.write_text(text[:-1] + "X", encoding="utf-8")
                with patch.object(
                    collection, "upsert", wraps=collection.upsert
                ) as upsert:
                    kb_service.get_collection()
                    self.assertEqual(upsert.call_args.kwargs["ids"], ["rules::chunk::2"])

                path.write_text(text[:100], encoding="utf-8")
                kb_service.get_collection()
                self.assertEqual(set(collection.rows), {"rules::chunk::0"})
                self.assertEqual(collection.rows["rules::chunk::0"][0], text[:100])

                path = path.rename(directory / "renamed.md")
                kb_service.get_collection()
                self.assertEqual(set(collection.rows), {"renamed::chunk::0"})
                self.assertEqual(
                    collection.rows["renamed::chunk::0"][1]["source"], "renamed.md"
                )

                path.write_text(" \n ", encoding="utf-8")
                kb_service.get_collection()
                self.assertEqual(collection.rows, {})

                path.write_text("restored", encoding="utf-8")
                kb_service.get_collection()
                path.unlink()
                kb_service.get_collection()
                self.assertEqual(collection.rows, {})

    def test_failed_upsert_preserves_old_records(self):
        collection = MemoryCollection()
        collection.rows["rules"] = ("legacy", {"source": "rules.md"})
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            (directory / "rules.md").write_text("new content", encoding="utf-8")
            with patch.object(kb_service, "KB_DIR", directory), patch.object(
                kb_service, "_collection", collection
            ), patch.object(
                collection, "upsert", side_effect=RuntimeError("write failed")
            ):
                with self.assertRaisesRegex(RuntimeError, "write failed"):
                    kb_service.get_collection()
                self.assertEqual(
                    collection.rows, {"rules": ("legacy", {"source": "rules.md"})}
                )
                self.assertIsNone(kb_service._bm25_index)
                self.assertIsNone(kb_service._bm25_signature)

    def test_tokenize_preserves_chinese_english_numbers_and_time_ranges(self):
        self.assertEqual(kb_service.tokenize_text("   \n\t "), [])
        tokens = kb_service.tokenize_text(
            "计算机实验室：周末 09:00—17:00，SEM 10x 探头，预约 08:30-12:00，2026-11-17"
        )
        self.assertIn("计算机", tokens)
        self.assertIn("实验室", tokens)
        self.assertIn("09:00-17:00", tokens)
        self.assertIn("09:00", tokens)
        self.assertIn("17:00", tokens)
        self.assertIn("08:30-12:00", tokens)
        self.assertIn("sem", tokens)
        self.assertIn("10x", tokens)
        self.assertIn("2026-11-17", tokens)
        self.assertNotIn("：", tokens)
        self.assertNotIn("，", tokens)

    def test_bm25_sync_only_rebuilds_when_documents_change(self):
        collection = MemoryCollection()
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            doc_path = directory / "hours.md"
            doc_path.write_text("计算机实验室 周末 09:00-17:00 开放", encoding="utf-8")
            with patch.object(kb_service, "KB_DIR", directory), patch.object(
                kb_service, "_collection", collection
            ), patch.object(
                kb_service, "_rebuild_bm25_index", wraps=kb_service._rebuild_bm25_index
            ) as rebuild:
                kb_service.get_collection()
                self.assertEqual(rebuild.call_count, 1)
                self.assertIsNotNone(kb_service._bm25_index)

                # 文档未变化时不应重复刷新 BM25 索引
                kb_service.get_collection()
                self.assertEqual(rebuild.call_count, 1)

                # 修改内容后刷新 BM25 索引
                doc_path.write_text("化学实验室 周末不开放 08:30-18:00", encoding="utf-8")
                kb_service.get_collection()
                self.assertEqual(rebuild.call_count, 2)

                # 清空后清空内存 BM25 索引，再次同步不重复重建
                doc_path.unlink()
                kb_service.get_collection()
                self.assertEqual(rebuild.call_count, 3)
                self.assertIsNone(kb_service._bm25_index)
                self.assertEqual(kb_service._bm25_docs, [])

                kb_service.get_collection()
                self.assertEqual(rebuild.call_count, 3)

    def test_bm25_recall_matches_keywords_and_filters_zero_scores(self):
        collection = MemoryCollection()
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            (directory / "hours.md").write_text(
                "计算机实验室：周一至周五 08:00-21:00，周末 09:00-17:00",
                encoding="utf-8",
            )
            (directory / "equipment.md").write_text(
                "维修中的设备不能预约，系统标记维修时也不能自行使用。",
                encoding="utf-8",
            )
            (directory / "safety.md").write_text(
                "进入化学实验室须戴护目镜，护目镜不能由普通近视眼镜替代。",
                encoding="utf-8",
            )
            with patch.object(kb_service, "KB_DIR", directory), patch.object(
                kb_service, "_collection", collection
            ):
                kb_service.get_collection()

            time_hits = kb_service._recall_bm25("周末 09:00—17:00 开放时间")
            self.assertGreaterEqual(len(time_hits), 1)
            self.assertEqual(time_hits[0]["source"], "hours.md")

            repair_hits = kb_service._recall_bm25("维修设备可以预约吗")
            self.assertGreaterEqual(len(repair_hits), 1)
            self.assertEqual(repair_hits[0]["source"], "equipment.md")

            no_hits = kb_service._recall_bm25("量子纠缠超导磁悬浮")
            self.assertEqual(no_hits, [])

    def test_rrf_fuse_combines_rankings_and_truncates_top_k(self):
        vector_chunks = [
            {"source": f"v{i}.md", "chunk_index": 0, "content": f"vec {i}", "score": 0.9 - i * 0.05}
            for i in range(6)
        ]
        # shared chunk is rank 3 in vector and rank 1 in bm25
        shared = {"source": "v2.md", "chunk_index": 0, "content": "vec 2", "score": 5.0}
        bm25_chunks = [shared] + [
            {"source": f"b{i}.md", "chunk_index": 0, "content": f"bm {i}", "score": 4.0 - i * 0.5}
            for i in range(5)
        ]

        fused = kb_service.rrf_fuse(vector_chunks, bm25_chunks, k=60, top_k=8)
        self.assertEqual(len(fused), 8)
        self.assertEqual(fused[0]["source"], "v2.md")
        expected_top = 1.0 / (60 + 3) + 1.0 / (60 + 1)
        self.assertAlmostEqual(fused[0]["score"], expected_top, places=12)

    def test_hybrid_rerank_applies_sigmoid_threshold_and_sorts_top3(self):
        collection = Mock()
        collection.count.return_value = 12
        collection.query.return_value = {
            "documents": [[f"doc {i}" for i in range(4)]],
            "metadatas": [[{"source": f"d{i}.md", "chunk_index": i} for i in range(4)]],
            "distances": [[0.2, 0.3, 0.4, 0.5]],
        }
        bm25_results = [
            {"source": "d2.md", "chunk_index": 2, "content": "doc 2", "score": 3.0},
            {"source": "d3.md", "chunk_index": 3, "content": "doc 3", "score": 2.0},
        ]
        reranker = Mock()
        # RRF order will be: d2 (rank3+rank1), d0 (rank1), d3 (rank4+rank2), d1 (rank2)
        # Provide raw logits so d1 > d0 > d3 > threshold, and d2 < threshold (filtered out)
        def fake_predict(pairs):
            mapping = {
                "doc 2": -4.0,  # sigmoid ~ 0.018 < 0.3 -> filtered
                "doc 0": 1.0,   # sigmoid ~ 0.731
                "doc 3": 0.0,   # sigmoid = 0.500
                "doc 1": 3.0,   # sigmoid ~ 0.953
            }
            return [mapping[doc] for _, doc in pairs]

        reranker.predict.side_effect = fake_predict

        with patch.object(kb_service, "get_collection", return_value=collection), patch.object(
            kb_service, "_recall_bm25", return_value=bm25_results
        ), patch.object(kb_service, "get_reranker", return_value=reranker):
            result = kb_service.search_chunks("test query", mode="hybrid_rerank")

        collection.query.assert_called_once_with(query_texts=["test query"], n_results=10)
        self.assertEqual([item["source"] for item in result], ["d1.md", "d0.md", "d3.md"])
        self.assertAlmostEqual(result[0]["score"], 1.0 / (1.0 + math.exp(-3.0)), places=6)
        self.assertAlmostEqual(result[1]["score"], 1.0 / (1.0 + math.exp(-1.0)), places=6)
        self.assertAlmostEqual(result[2]["score"], 0.5, places=6)

    def test_hybrid_rerank_falls_back_to_rrf_on_load_or_predict_failure(self):
        collection = Mock()
        collection.count.return_value = 4
        collection.query.return_value = {
            "documents": [["doc a", "doc b", "doc c", "doc d"]],
            "metadatas": [
                [
                    {"source": "a.md", "chunk_index": 0},
                    {"source": "b.md", "chunk_index": 0},
                    {"source": "c.md", "chunk_index": 0},
                    {"source": "d.md", "chunk_index": 0},
                ]
            ],
            "distances": [[0.1, 0.2, 0.3, 0.4]],
        }
        bm25_results = [
            {"source": "b.md", "chunk_index": 0, "content": "doc b", "score": 5.0},
            {"source": "a.md", "chunk_index": 0, "content": "doc a", "score": 4.0},
        ]

        # 1) 模型加载失败时降级回 RRF
        with patch.object(kb_service, "get_collection", return_value=collection), patch.object(
            kb_service, "_recall_bm25", return_value=bm25_results
        ), patch.object(
            kb_service, "get_reranker", side_effect=RuntimeError("model load failed")
        ):
            fallback_load = kb_service.search_chunks("query", mode="hybrid_rerank")
            hybrid_expected = kb_service.search_chunks("query", mode="hybrid")
        self.assertEqual(fallback_load, hybrid_expected)
        self.assertEqual(len(fallback_load), 3)

        # 2) 推理失败时降级回 RRF
        broken_reranker = Mock()
        broken_reranker.predict.side_effect = RuntimeError("inference failed")
        with patch.object(kb_service, "get_collection", return_value=collection), patch.object(
            kb_service, "_recall_bm25", return_value=bm25_results
        ), patch.object(kb_service, "get_reranker", return_value=broken_reranker):
            fallback_predict = kb_service.search_chunks("query", mode="hybrid_rerank")
        self.assertEqual(fallback_predict, hybrid_expected)

    def test_invalid_search_mode_raises_value_error(self):
        with self.assertRaises(ValueError):
            kb_service.search_chunks("query", mode="unknown")

    def test_warmup_preloads_collection_and_reranker(self):
        collection = Mock()
        collection.count.return_value = 3
        reranker = Mock()
        with patch.object(kb_service, "get_collection", return_value=collection), patch.object(
            kb_service, "get_reranker", return_value=reranker
        ):
            kb_service.warmup()
        collection.query.assert_called_once_with(query_texts=["预热"], n_results=1)
        reranker.predict.assert_called_once_with([("预热", "预热")])


if __name__ == "__main__":
    unittest.main()
