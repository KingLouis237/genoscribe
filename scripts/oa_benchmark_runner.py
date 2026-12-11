from __future__ import annotations

import argparse
import json
import subprocess
from dataclasses import asdict, is_dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Sequence

from rich.console import Console

from genoscribe.app.review_service import EvidenceReviewService
from genoscribe.config import (
    BM25_B,
    BM25_K1,
    EMBED_MODEL,
    MAX_TOKENS,
    MODEL,
    OUTPUT_DIR,
    RERANKER_ALPHA,
    USE_STRUCTURED_PAPER_SYNTHESIS,
)
from genoscribe.corpus import load_manifest, map_indexed_doc_ids_by_filename
from genoscribe.eval.oa_benchmark import OABenchmarkItem, load_oa_benchmark, validate_scoring_ready

BENCHMARK_TAG = "oa-pilot-paper1-gold-v0"
BENCHMARK_COMMIT = "aa5c806"
DEFAULT_BENCHMARK = Path("docs/benchmarks/oa_benchmark_v1.json")
DEFAULT_MANIFEST = Path("docs/corpus/oa_benchmark_manifest.json")
DEFAULT_TOP_K = 4
REPO_ROOT = Path(__file__).resolve().parents[1]

console = Console()


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _to_jsonable(value: Any) -> Any:
    if is_dataclass(value):
        return _to_jsonable(asdict(value))
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, dict):
        return {str(key): _to_jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_to_jsonable(item) for item in value]
    return value


def _git_text(repo_root: Path, *args: str) -> str | None:
    try:
        completed = subprocess.run(
            ["git", *args],
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return None
    if completed.returncode != 0:
        return None
    return completed.stdout.strip()


def collect_git_provenance(repo_root: Path | None = None) -> Dict[str, Any]:
    root = (repo_root or REPO_ROOT).resolve()
    status = _git_text(root, "status", "--porcelain")
    return {
        "evaluation_commit": _git_text(root, "rev-parse", "HEAD"),
        "branch": _git_text(root, "branch", "--show-current"),
        "working_tree_dirty": (bool(status) if status is not None else None),
        "git_provenance_available": status is not None,
    }


def _resolve_indexed_sources(
    *,
    items: Sequence[OABenchmarkItem],
    manifest_specs: Sequence[Any],
    library: Sequence[Any],
) -> tuple[Dict[str, List[str]], Dict[str, Any]]:
    specs_by_slug = {spec.slug: spec for spec in manifest_specs}
    requested_slugs = sorted({item.source_doc_slug for item in items})
    unresolved = [slug for slug in requested_slugs if slug not in specs_by_slug]
    if unresolved:
        raise ValueError(f"OA benchmark source slugs are missing from the manifest: {unresolved}")

    indexed_by_filename = map_indexed_doc_ids_by_filename(library)
    resolved: Dict[str, List[str]] = {}
    for slug in requested_slugs:
        spec = specs_by_slug[slug]
        doc_ids = [doc_id for doc_id in indexed_by_filename.get(spec.filename, []) if doc_id]
        if not doc_ids:
            raise RuntimeError(
                f"Expected OA source document is not indexed for slug '{slug}' "
                f"(manifest filename: '{spec.filename}')."
            )
        resolved[slug] = sorted(set(doc_ids))
    return resolved, specs_by_slug


def _corpus_provenance(
    *,
    library: Sequence[Any],
    stats: Any,
    manifest_path: Path,
    resolved_doc_ids: Dict[str, List[str]],
    specs_by_slug: Dict[str, Any],
) -> Dict[str, Any]:
    indexed_documents = []
    for doc in library:
        passages = list(getattr(doc, "passages", []) or [])
        source_path = str(getattr(doc, "source_path", "") or "")
        indexed_documents.append(
            {
                "doc_id": str(getattr(doc, "doc_id", "")),
                "title": str(getattr(doc, "title", "") or ""),
                "source_file": Path(source_path).name if source_path else "",
                "doc_type": str(getattr(doc, "doc_type", "") or "unknown"),
                "passage_count": len(passages),
            }
        )

    target_sources = []
    for slug, doc_ids in sorted(resolved_doc_ids.items()):
        spec = specs_by_slug[slug]
        target_sources.append(
            {
                "source_doc_slug": slug,
                "manifest_title": spec.title,
                "manifest_filename": spec.filename,
                "indexed_doc_ids": list(doc_ids),
            }
        )

    return {
        "manifest_path": str(manifest_path),
        "total_indexed_documents": len(library),
        "total_indexed_passages": sum(row["passage_count"] for row in indexed_documents),
        "library_stats": (
            {
                "available": True,
                "total_docs": getattr(stats, "total_docs", None),
                "total_passages": getattr(stats, "total_passages", None),
                "last_updated": getattr(stats, "last_updated", None),
            }
            if stats is not None
            else {"available": False}
        ),
        "target_sources": target_sources,
        "indexed_documents": indexed_documents,
    }


def _service_configuration(service: Any, top_k: int) -> Dict[str, Any]:
    def component_name(attribute: str) -> str | None:
        component = getattr(service, attribute, None)
        return type(component).__name__ if component is not None else None

    return {
        "mode": "paper",
        "top_k": top_k,
        "search_method": "bm25",
        "bm25_k1": BM25_K1,
        "bm25_b": BM25_B,
        "embedding_model_identifier": EMBED_MODEL,
        "reranker_alpha": RERANKER_ALPHA,
        "configured_model_identifier": MODEL,
        "configured_max_tokens": MAX_TOKENS,
        "structured_paper_synthesis_flag": USE_STRUCTURED_PAPER_SYNTHESIS,
        "review_service_class": type(service).__name__,
        "dense_retriever_class": component_name("retriever"),
        "reranker_class": component_name("reranker"),
        "paper_synthesis_class": component_name("paper_mode"),
        "per_query_provider_model_usage": "not_exposed_by_review_result",
    }


def _matches_doc_id(passage_key: str, doc_id: str) -> bool:
    return passage_key == doc_id or passage_key.startswith(f"{doc_id}:")


def _expected_source_stage_ranks(
    stage_hits: Dict[str, List[str]], expected_doc_ids: Sequence[str]
) -> Dict[str, List[int]]:
    return {
        stage: [
            rank
            for rank, passage_key in enumerate(passage_keys, start=1)
            if any(_matches_doc_id(str(passage_key), doc_id) for doc_id in expected_doc_ids)
        ]
        for stage, passage_keys in stage_hits.items()
    }


def _build_item_report(
    *, item: OABenchmarkItem, result: Any, expected_doc_ids: Sequence[str]
) -> Dict[str, Any]:
    final_doc_ids = [str(candidate.doc_id) for candidate in result.candidates]
    stage_hits = {str(stage): list(keys) for stage, keys in result.diagnostics.stage_hits.items()}
    stage_ranks = _expected_source_stage_ranks(stage_hits, expected_doc_ids)
    expected_source_retrieved = any(stage_ranks.values()) or bool(set(expected_doc_ids) & set(final_doc_ids))
    expected_source_in_final = bool(set(expected_doc_ids) & set(final_doc_ids))
    observed_audit_state = result.structured_answer.audit_status

    unavailable = [
        "full pre-filter passage objects (only ranked stage passage IDs are exposed)",
        "provider/model actually invoked per structured synthesis result",
    ]
    if all(candidate.bm25_score is None for candidate in result.candidates):
        unavailable.append("per-candidate BM25 scores")
    if all(candidate.rerank_score is None for candidate in result.candidates):
        unavailable.append("per-candidate reranker scores")

    return {
        "item_id": item.id,
        "source_doc_slug": item.source_doc_slug,
        "task_type": item.task_type,
        "question": item.question,
        "expected": {
            "expected_audit_state": item.expected_audit_state,
            "gold_answer": item.gold_answer,
        },
        "observed": {
            "audit_state": observed_audit_state,
            "rendered_answer": result.structured_answer.rendered_text,
            "structured_answer": _to_jsonable(result.structured_answer.structured),
            "verifier_audit_notes": list(result.structured_answer.verifier_notes),
        },
        "automatic_checks": {
            "audit_state_match": observed_audit_state == item.expected_audit_state,
            "expected_source_retrieved": expected_source_retrieved,
            "expected_source_in_final_candidates": expected_source_in_final,
        },
        "retrieval_evidence": {
            "expected_source_indexed_doc_ids": list(expected_doc_ids),
            "inferred_target_doc_ids": list(result.target_doc_ids),
            "final_candidate_doc_ids": final_doc_ids,
            "retrieved_candidates": _to_jsonable(result.candidates),
            "passage_provenance": _to_jsonable(result.passage_map),
            "passage_metadata": _to_jsonable(result.metadata),
            "surfaced_metrics": _to_jsonable(result.metrics),
            "evidence_bundle_preview": _to_jsonable(result.bundle_preview),
            "filter_traces": _to_jsonable(result.filter_traces),
            "stage_hits": stage_hits,
        },
        "diagnostics": {
            "timings_ms": dict(result.diagnostics.timings_ms),
            "cache_stats": dict(result.diagnostics.cache_stats),
            "retrieval_counts": {
                "stage_counts": {stage: len(keys) for stage, keys in stage_hits.items()},
                "final_candidates": len(result.candidates),
                "final_passages": len(result.passage_map),
                "surfaced_metrics": len(result.metrics),
            },
            "expected_source_stage_ranks": stage_ranks,
            "unavailable": unavailable,
        },
    }


def _summarize(rows: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    total = len(rows)
    checks = (
        "audit_state_match",
        "expected_source_retrieved",
        "expected_source_in_final_candidates",
    )
    return {
        "total_items": total,
        "deterministic_checks": {
            check: {
                "passed": sum(1 for row in rows if row["automatic_checks"][check]),
                "total": total,
            }
            for check in checks
        },
        "manual_review_required": [
            "answer correctness",
            "evidence correctness",
        ],
    }


def _check_explicit_output(output_path: Path | None) -> None:
    if output_path is not None and output_path.exists():
        raise FileExistsError(f"Refusing to overwrite existing OA benchmark report: {output_path}")


def _write_report(
    *, report: Dict[str, Any], output_path: Path | None, timestamp: datetime
) -> Path:
    payload = json.dumps(report, ensure_ascii=False, indent=2)
    if output_path is not None:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        with output_path.open("x", encoding="utf-8") as handle:
            handle.write(payload + "\n")
        return output_path

    report_dir = OUTPUT_DIR / "reports"
    report_dir.mkdir(parents=True, exist_ok=True)
    stem = f"oa_benchmark_{timestamp.strftime('%Y%m%d_%H%M%S')}"
    for suffix in range(1000):
        candidate = report_dir / f"{stem}{'' if suffix == 0 else f'_{suffix}'}.json"
        try:
            with candidate.open("x", encoding="utf-8") as handle:
                handle.write(payload + "\n")
            return candidate
        except FileExistsError:
            continue
    raise FileExistsError(f"Could not allocate a unique OA benchmark report path under {report_dir}")


def run_benchmark(
    *,
    benchmark_path: Path,
    manifest_path: Path,
    top_k: int,
    output_path: Path | None = None,
    service_factory: Callable[..., Any] = EvidenceReviewService,
    now_fn: Callable[[], datetime] = _utc_now,
    git_provenance_fn: Callable[[], Dict[str, Any]] = collect_git_provenance,
) -> Path:
    if top_k <= 0:
        raise ValueError("top_k must be greater than zero.")
    _check_explicit_output(output_path)

    benchmark = load_oa_benchmark(benchmark_path)
    validate_scoring_ready(benchmark)
    manifest_specs = load_manifest(manifest_path)

    requested_slugs = {item.source_doc_slug for item in benchmark.items}
    manifest_slugs = {spec.slug for spec in manifest_specs}
    unresolved = sorted(requested_slugs - manifest_slugs)
    if unresolved:
        raise ValueError(f"OA benchmark source slugs are missing from the manifest: {unresolved}")

    service = service_factory(top_k=top_k)
    resolved_doc_ids, specs_by_slug = _resolve_indexed_sources(
        items=benchmark.items,
        manifest_specs=manifest_specs,
        library=service.library,
    )

    timestamp = now_fn()
    if timestamp.tzinfo is None:
        timestamp = timestamp.replace(tzinfo=timezone.utc)
    else:
        timestamp = timestamp.astimezone(timezone.utc)

    rows: List[Dict[str, Any]] = []
    for item in benchmark.items:
        # Gold annotations are deliberately not referenced until after this call returns.
        result = service.run_query(query=item.question, mode="paper", top_k=top_k)
        rows.append(
            _build_item_report(
                item=item,
                result=result,
                expected_doc_ids=resolved_doc_ids[item.source_doc_slug],
            )
        )

    report = {
        "report_schema_version": 1,
        "timestamp_utc": timestamp.isoformat(),
        "experiment": {
            "benchmark_path": str(benchmark_path),
            "benchmark_name": benchmark.benchmark_name,
            "benchmark_tag": BENCHMARK_TAG,
            "benchmark_commit": BENCHMARK_COMMIT,
            "manifest_path": str(manifest_path),
            "top_k": top_k,
            "expected_target_doc_ids": resolved_doc_ids,
            "git": git_provenance_fn(),
            "configuration": _service_configuration(service, top_k),
            "gold_isolation": {
                "query_service_inputs": ["question", "mode", "top_k"],
                "gold_fields_used_only_after_query": True,
            },
        },
        "corpus": _corpus_provenance(
            library=service.library,
            stats=getattr(service, "stats", None),
            manifest_path=manifest_path,
            resolved_doc_ids=resolved_doc_ids,
            specs_by_slug=specs_by_slug,
        ),
        "summary": _summarize(rows),
        "results": rows,
    }
    path = _write_report(report=report, output_path=output_path, timestamp=timestamp)
    console.print(f"[green]Saved OA benchmark report:[/green] {path}")
    return path


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run the frozen, human-verified OA paper benchmark through EvidenceReviewService."
    )
    parser.add_argument(
        "--benchmark",
        type=Path,
        default=DEFAULT_BENCHMARK,
        help=f"OA benchmark JSON (default: {DEFAULT_BENCHMARK}).",
    )
    parser.add_argument(
        "--manifest",
        type=Path,
        default=DEFAULT_MANIFEST,
        help=f"OA corpus manifest JSON (default: {DEFAULT_MANIFEST}).",
    )
    parser.add_argument(
        "--top-k",
        type=int,
        default=DEFAULT_TOP_K,
        help=f"Final passage count requested from the review service (default: {DEFAULT_TOP_K}).",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Optional explicit report path; existing files are never overwritten.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    try:
        run_benchmark(
            benchmark_path=args.benchmark,
            manifest_path=args.manifest,
            top_k=args.top_k,
            output_path=args.output,
        )
    except (ValueError, RuntimeError, FileExistsError) as exc:
        console.print(f"[red]OA benchmark preflight/run failed:[/red] {exc}")
        raise SystemExit(2) from exc


if __name__ == "__main__":
    main()