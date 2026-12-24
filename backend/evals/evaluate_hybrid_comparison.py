import json
import statistics
import time
from pathlib import Path

from app.services import kb_service
from evals.evaluate_retrieval import has_evidence

MODES = ("vector", "hybrid", "hybrid_rerank")


def _evidence_ranks(chunks: list[dict], evidences: list[dict]) -> tuple[int | None, int | None]:
    """返回 (首条命中依据的 1-based 排名, 全部依据覆盖完成的 1-based 排名)。"""
    first_rank: int | None = None
    per_evidence_ranks: list[int] = []

    for evidence in evidences:
        found_rank = None
        for idx, chunk in enumerate(chunks, start=1):
            if chunk["source"] == evidence["source"] and evidence["quote"] in chunk["content"]:
                found_rank = idx
                break
        if found_rank is not None:
            if first_rank is None or found_rank < first_rank:
                first_rank = found_rank
            per_evidence_ranks.append(found_rank)

    full_rank = max(per_evidence_ranks) if len(per_evidence_ranks) == len(evidences) else None
    return first_rank, full_rank


def evaluate_mode(
    mode: str,
    answer_cases: list[dict],
    abstain_cases: list[dict],
) -> dict:
    answer_results = []
    abstain_results = []
    latencies_ms: list[float] = []

    top2_full_passed = 0
    top3_full_passed = 0
    total_evidences = 0
    top2_hit_evidences = 0
    top3_hit_evidences = 0
    rr_first_sum = 0.0
    rr_full_sum = 0.0
    top1_hits = 0
    answer_total_chunks = 0

    for case in answer_cases:
        start = time.perf_counter()
        chunks = kb_service.search_chunks(case["question"], mode=mode, top_k=3)
        elapsed_ms = (time.perf_counter() - start) * 1000.0
        latencies_ms.append(elapsed_ms)

        top2_chunks = chunks[:2]
        top3_chunks = chunks[:3]
        answer_total_chunks += len(top3_chunks)

        evidences = case["evidence"]
        total_evidences += len(evidences)

        top2_missing = [ev for ev in evidences if not has_evidence(top2_chunks, ev)]
        top3_missing = [ev for ev in evidences if not has_evidence(top3_chunks, ev)]

        top2_hit = len(evidences) - len(top2_missing)
        top3_hit = len(evidences) - len(top3_missing)
        top2_hit_evidences += top2_hit
        top3_hit_evidences += top3_hit

        top2_passed = len(top2_missing) == 0
        top3_passed = len(top3_missing) == 0
        top2_full_passed += int(top2_passed)
        top3_full_passed += int(top3_passed)

        first_rank, full_rank = _evidence_ranks(top3_chunks, evidences)
        rr_first = (1.0 / first_rank) if first_rank is not None else 0.0
        rr_full = (1.0 / full_rank) if full_rank is not None else 0.0
        rr_first_sum += rr_first
        rr_full_sum += rr_full
        if first_rank == 1:
            top1_hits += 1

        answer_results.append(
            {
                "id": case["id"],
                "category": case["category"],
                "question": case["question"],
                "latency_ms": round(elapsed_ms, 2),
                "top2_passed": top2_passed,
                "top3_passed": top3_passed,
                "evidence_total": len(evidences),
                "top2_evidence_hit": top2_hit,
                "top3_evidence_hit": top3_hit,
                "first_evidence_rank": first_rank,
                "full_evidence_rank": full_rank,
                "rr_first": round(rr_first, 4),
                "rr_full": round(rr_full, 4),
                "top2_missing_evidence": top2_missing,
                "top3_missing_evidence": top3_missing,
                "chunks": [
                    {
                        "source": c["source"],
                        "chunk_index": c["chunk_index"],
                        "score": round(float(c["score"]), 6),
                        "content_preview": c["content"][:120],
                    }
                    for c in top3_chunks
                ],
            }
        )

    abstain_empty = 0
    abstain_total_chunks = 0
    for case in abstain_cases:
        start = time.perf_counter()
        chunks = kb_service.search_chunks(case["question"], mode=mode, top_k=3)
        elapsed_ms = (time.perf_counter() - start) * 1000.0
        latencies_ms.append(elapsed_ms)

        is_empty = len(chunks) == 0
        abstain_empty += int(is_empty)
        abstain_total_chunks += len(chunks)
        abstain_results.append(
            {
                "id": case["id"],
                "question": case["question"],
                "latency_ms": round(elapsed_ms, 2),
                "returned_count": len(chunks),
                "intercepted_empty": is_empty,
                "chunks": [
                    {
                        "source": c["source"],
                        "chunk_index": c["chunk_index"],
                        "score": round(float(c["score"]), 6),
                        "content_preview": c["content"][:120],
                    }
                    for c in chunks
                ],
            }
        )

    n_answer = len(answer_cases)
    n_abstain = len(abstain_cases)
    summary = {
        "mode": mode,
        "answer_total": n_answer,
        "top2_full_passed": top2_full_passed,
        "top2_full_coverage": round(top2_full_passed / n_answer, 4),
        "top3_full_passed": top3_full_passed,
        "top3_full_coverage": round(top3_full_passed / n_answer, 4),
        "evidence_total": total_evidences,
        "top2_evidence_hit": top2_hit_evidences,
        "top2_evidence_coverage": round(top2_hit_evidences / total_evidences, 4),
        "top3_evidence_hit": top3_hit_evidences,
        "top3_evidence_coverage": round(top3_hit_evidences / total_evidences, 4),
        "top1_hit_count": top1_hits,
        "top1_hit_rate": round(top1_hits / n_answer, 4),
        "mrr_first_evidence": round(rr_first_sum / n_answer, 4),
        "mrr_full_evidence": round(rr_full_sum / n_answer, 4),
        "answer_total_returned_chunks": answer_total_chunks,
        "abstain_total": n_abstain,
        "abstain_empty_count": abstain_empty,
        "abstain_empty_rate": round(abstain_empty / n_abstain, 4) if n_abstain else 0.0,
        "abstain_total_returned_chunks": abstain_total_chunks,
        "avg_latency_ms": round(statistics.mean(latencies_ms), 2),
        "median_latency_ms": round(statistics.median(latencies_ms), 2),
        "max_latency_ms": round(max(latencies_ms), 2),
    }

    return {
        "summary": summary,
        "answer_results": answer_results,
        "abstain_results": abstain_results,
    }


def run_comparison() -> dict:
    dataset_path = Path(__file__).with_name("rag_cases.json")
    dataset = json.loads(dataset_path.read_text(encoding="utf-8"))

    answer_cases = [c for c in dataset["cases"] if c["expected_behavior"] == "answer"]
    abstain_cases = [c for c in dataset["cases"] if c["expected_behavior"] == "abstain"]
    if not answer_cases:
        raise ValueError("题库中没有资料内问题")

    print("正在预热向量库与重排模型...")
    kb_service.warmup()

    modes_report: dict[str, dict] = {}
    for mode in MODES:
        print(f"\n=== 评测模式: {mode} ===")
        mode_result = evaluate_mode(mode, answer_cases, abstain_cases)
        modes_report[mode] = mode_result
        s = mode_result["summary"]
        print(
            f"Top-2 严格覆盖: {s['top2_full_passed']}/{s['answer_total']} ({s['top2_full_coverage']*100:.1f}%) | "
            f"Top-3 严格覆盖: {s['top3_full_passed']}/{s['answer_total']} ({s['top3_full_coverage']*100:.1f}%)"
        )
        print(
            f"单条依据覆盖 Top-2: {s['top2_evidence_hit']}/{s['evidence_total']} ({s['top2_evidence_coverage']*100:.1f}%) | "
            f"Top-3: {s['top3_evidence_hit']}/{s['evidence_total']} ({s['top3_evidence_coverage']*100:.1f}%)"
        )
        print(
            f"MRR(首条依据): {s['mrr_first_evidence']:.4f} | "
            f"MRR(全部依据): {s['mrr_full_evidence']:.4f} | "
            f"Top-1命中: {s['top1_hit_count']}/{s['answer_total']}"
        )
        print(
            f"资料外空返回(R21-R23): {s['abstain_empty_count']}/{s['abstain_total']} "
            f"(噪声总片段数: {s['abstain_total_returned_chunks']})"
        )
        print(
            f"平均单次检索耗时: {s['avg_latency_ms']:.2f} ms "
            f"(中位 {s['median_latency_ms']:.2f} ms, 最大 {s['max_latency_ms']:.2f} ms)"
        )

    focus_ids = ("R05", "R20")
    focus_comparison = {}
    for case_id in focus_ids:
        focus_comparison[case_id] = {}
        for mode in MODES:
            item = next(
                r for r in modes_report[mode]["answer_results"] if r["id"] == case_id
            )
            focus_comparison[case_id][mode] = {
                "top2_passed": item["top2_passed"],
                "top3_passed": item["top3_passed"],
                "first_evidence_rank": item["first_evidence_rank"],
                "full_evidence_rank": item["full_evidence_rank"],
                "chunks": [
                    f"{c['source']}#{c['chunk_index'] + 1}({c['score']:.4f})"
                    for c in item["chunks"]
                ],
            }

    print("\n=== 重点题目排名变化 (R05 / R20) ===")
    for case_id in focus_ids:
        print(f"\n[{case_id}]")
        for mode in MODES:
            info = focus_comparison[case_id][mode]
            print(
                f"  {mode:14s}: first_rank={info['first_evidence_rank']}, "
                f"full_rank={info['full_evidence_rank']}, "
                f"top2={info['top2_passed']}, top3={info['top3_passed']}, "
                f"chunks={info['chunks']}"
            )

    print("\n=== 资料外问题详情 (R21-R23) ===")
    for mode in MODES:
        print(f"\n[{mode}]")
        for item in modes_report[mode]["abstain_results"]:
            chunk_str = [
                f"{c['source']}#{c['chunk_index'] + 1}({c['score']:.4f})"
                for c in item["chunks"]
            ]
            print(f"  {item['id']}: count={item['returned_count']}, chunks={chunk_str}")

    report = {
        "config": {
            "embedding_model": kb_service.EMBINDING_MODEL_NAME,
            "reranker_model": kb_service.RERANKER_MODEL_NAME,
            "vector_baseline_top_k": kb_service.VECTOR_BASELINE_TOP_K,
            "vector_baseline_threshold": kb_service.VECTOR_BASELINE_THRESHOLD,
            "hybrid_vector_top_k": kb_service.HYBRID_VECTOR_TOP_K,
            "hybrid_bm25_top_k": kb_service.HYBRID_BM25_TOP_K,
            "rrf_k": kb_service.RRF_K,
            "rrf_top_k": kb_service.RRF_TOP_K,
            "rerank_score_threshold": kb_service.RERANK_SCORE_THRESHOLD,
            "final_top_k": kb_service.FINAL_TOP_K,
        },
        "focus_comparison": focus_comparison,
        "modes": modes_report,
    }

    report_path = dataset_path.with_name("hybrid_comparison_report.json")
    report_path.write_text(
        json.dumps(report, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(f"\n消融对比报告已保存：{report_path}")
    return report


if __name__ == "__main__":
    run_comparison()
