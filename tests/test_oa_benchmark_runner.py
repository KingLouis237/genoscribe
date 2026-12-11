from __future__ import annotations

import importlib.util
import json
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from genoscribe.schemas.document import Passage
from genoscribe.schemas.review import (
    CandidateView,
    DiagnosticsReport,
    EvidenceBundlePreview,
    ReviewQueryResult,
    StructuredAnswerView,
)

_MODULE_PATH = Path(__file__).resolve().parents[1] / "scripts" / "oa_benchmark_runner.py"
_MODULE_SPEC = importlib.util.spec_from_file_location("oa_benchmark_runner", _MODULE_PATH)
assert _MODULE_SPEC is not None and _MODULE_SPEC.loader is not None
runner = importlib.util.module_from_spec(_MODULE_SPEC)
_MODULE_SPEC.loader.exec_module(runner)


def _item(**overrides: str) -> dict[str, str]:
    row = {
        "id": "synthetic_item_1",
        "question": "What result does the synthetic methods paper report?",
        "source_doc": "Synthetic OA Methods Paper",
        "source_doc_slug": "synthetic_oa_methods",
        "benchmark_track": "core_paper_mode_general",
        "candidate_answer": "CANDIDATE_SECRET_SENTINEL",
        "gold_answer": "GOLD_SECRET_SENTINEL",
        "expected_audit_state": "supported",
        "supporting_section_or_page": "Results, page 2",
        "supporting_quote_or_paraphrase": "SUPPORT_SECRET_SENTINEL",
        "candidate_supporting_section": "Results",
        "candidate_supporting_quote_or_paraphrase": "Candidate support.",
        "unsupported_reason": "UNSUPPORTED_SECRET_SENTINEL",
        "task_type": "supported_claim_query",
        "verification_status": "human_verified",
        "human_verified_by": "synthetic-reviewer",
        "human_verified_date": "2026-01-01",
        "notes": "Synthetic runner fixture.",
    }
    row.update(overrides)
    return row


def _write_benchmark(path: Path, items: list[dict[str, str]]) -> None:
    path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "benchmark_name": "synthetic_oa_runner",
                "description": "Synthetic test benchmark.",
                "gold_answer_policy": "manual_human_verified_only",
                "items": items,
            }
        ),
        encoding="utf-8",
    )


def _write_manifest(path: Path, *, slug: str = "synthetic_oa_methods", filename: str = "synthetic.pdf") -> None:
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "documents": [
                    {
                        "slug": slug,
                        "title": "Synthetic OA Methods Paper",
                        "filename": filename,
                        "buckets": ["core_benchmark"],
                        "modes": ["paper"],
                        "scope_aliases": ["Synthetic OA methods"],
                        "expected_doc_type": "paper",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )


class _StubReviewService:
    def __init__(self, *, audit_status: str = "supported", source_file: str = "synthetic.pdf") -> None:
        self.top_k = 4
        self.calls: list[dict[str, object]] = []
        self.stats = SimpleNamespace(total_docs=1, total_passages=1, last_updated="2026-01-01_00-00-00")
        passage = Passage(
            doc_id="synthetic-doc-1",
            source_path=source_file,
            page=2,
            chunk_id=7,
            text="Synthetic evidence passage.",
            summary="Synthetic evidence.",
            chunk_type="body",
            doc_type="paper",
        )
        self.library = [
            SimpleNamespace(
                doc_id="synthetic-doc-1",
                source_path=source_file,
                title="Synthetic OA Methods Paper",
                doc_type="paper",
                passages=[passage],
            )
        ]
        self._passage = passage
        self._audit_status = audit_status

    def run_query(self, **kwargs) -> ReviewQueryResult:
        self.calls.append(dict(kwargs))
        passage_key = "synthetic-doc-1:7"
        candidate = CandidateView(
            doc_id="synthetic-doc-1",
            source_path="synthetic.pdf",
            chunk_id=7,
            page=2,
            chunk_type="body",
            doc_type="paper",
            summary="Synthetic evidence.",
            fused_score=0.8,
            final_rank=1,
        )
        return ReviewQueryResult(
            mode="paper",
            query=str(kwargs["query"]),
            rewritten_query=str(kwargs["query"]),
            candidates=[candidate],
            passage_map={passage_key: self._passage},
            metadata={},
            filter_traces={},
            metrics=[],
            bundle_preview=EvidenceBundlePreview(
                bundle_type="paper",
                coverage_notes=["Synthetic coverage note."],
                coverage_counts={"total_passages": 1},
            ),
            structured_answer=StructuredAnswerView(
                mode="paper",
                structured=None,
                rendered_text="Synthetic rendered answer.",
                audit_status=self._audit_status,
                verifier_notes=["Synthetic verifier note."],
            ),
            diagnostics=DiagnosticsReport(
                timings_ms={"dense_ms": 1.0},
                cache_stats={"hits": 0.0},
                stage_hits={"primary": [passage_key], "final": [passage_key]},
            ),
            target_doc_ids=["synthetic-doc-1"],
        )


def _run(
    tmp_path: Path,
    *,
    items: list[dict[str, str]] | None = None,
    service: _StubReviewService | None = None,
    manifest_slug: str = "synthetic_oa_methods",
    manifest_filename: str = "synthetic.pdf",
    output_name: str = "report.json",
) -> tuple[Path, _StubReviewService]:
    benchmark_path = tmp_path / "benchmark.json"
    manifest_path = tmp_path / "manifest.json"
    _write_benchmark(benchmark_path, items if items is not None else [_item()])
    _write_manifest(manifest_path, slug=manifest_slug, filename=manifest_filename)
    stub = service or _StubReviewService()
    output_path = tmp_path / output_name
    path = runner.run_benchmark(
        benchmark_path=benchmark_path,
        manifest_path=manifest_path,
        top_k=4,
        output_path=output_path,
        service_factory=lambda **_: stub,
        now_fn=lambda: datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc),
        git_provenance_fn=lambda: {
            "evaluation_commit": "synthetic-commit",
            "branch": "synthetic-branch",
            "working_tree_dirty": False,
            "git_provenance_available": True,
        },
    )
    return path, stub


def test_empty_benchmark_is_rejected_before_service_creation(tmp_path: Path) -> None:
    benchmark_path = tmp_path / "empty.json"
    manifest_path = tmp_path / "manifest.json"
    _write_benchmark(benchmark_path, [])
    _write_manifest(manifest_path)

    with pytest.raises(ValueError, match="no scoring items"):
        runner.run_benchmark(
            benchmark_path=benchmark_path,
            manifest_path=manifest_path,
            top_k=4,
            output_path=tmp_path / "report.json",
            service_factory=lambda **_: pytest.fail("service must not be constructed"),
        )


def test_draft_benchmark_is_rejected_before_service_creation(tmp_path: Path) -> None:
    benchmark_path = tmp_path / "draft.json"
    manifest_path = tmp_path / "manifest.json"
    _write_benchmark(
        benchmark_path,
        [_item(verification_status="needs_human_review", gold_answer="")],
    )
    _write_manifest(manifest_path)

    with pytest.raises(ValueError, match="non-human-verified"):
        runner.run_benchmark(
            benchmark_path=benchmark_path,
            manifest_path=manifest_path,
            top_k=4,
            output_path=tmp_path / "report.json",
            service_factory=lambda **_: pytest.fail("service must not be constructed"),
        )


def test_unresolved_source_slug_is_rejected_before_service_creation(tmp_path: Path) -> None:
    benchmark_path = tmp_path / "benchmark.json"
    manifest_path = tmp_path / "manifest.json"
    _write_benchmark(benchmark_path, [_item(source_doc_slug="not_in_manifest")])
    _write_manifest(manifest_path)

    with pytest.raises(ValueError, match="missing from the manifest"):
        runner.run_benchmark(
            benchmark_path=benchmark_path,
            manifest_path=manifest_path,
            top_k=4,
            output_path=tmp_path / "report.json",
            service_factory=lambda **_: pytest.fail("service must not be constructed"),
        )


def test_missing_indexed_source_is_rejected_before_query(tmp_path: Path) -> None:
    service = _StubReviewService(source_file="different.pdf")
    benchmark_path = tmp_path / "benchmark.json"
    manifest_path = tmp_path / "manifest.json"
    _write_benchmark(benchmark_path, [_item()])
    _write_manifest(manifest_path, filename="expected.pdf")

    with pytest.raises(RuntimeError, match="not indexed"):
        runner.run_benchmark(
            benchmark_path=benchmark_path,
            manifest_path=manifest_path,
            top_k=4,
            output_path=tmp_path / "report.json",
            service_factory=lambda **_: service,
        )
    assert service.calls == []


def test_successful_synthetic_run_isolated_gold_and_records_provenance(tmp_path: Path) -> None:
    report_path, service = _run(tmp_path)
    report = json.loads(report_path.read_text(encoding="utf-8"))
    row = report["results"][0]

    assert service.calls == [
        {
            "query": "What result does the synthetic methods paper report?",
            "mode": "paper",
            "top_k": 4,
        }
    ]
    serialized_calls = json.dumps(service.calls)
    for secret in (
        "GOLD_SECRET_SENTINEL",
        "CANDIDATE_SECRET_SENTINEL",
        "SUPPORT_SECRET_SENTINEL",
        "UNSUPPORTED_SECRET_SENTINEL",
    ):
        assert secret not in serialized_calls

    assert row["automatic_checks"] == {
        "audit_state_match": True,
        "expected_source_retrieved": True,
        "expected_source_in_final_candidates": True,
    }
    assert row["expected"]["gold_answer"] == "GOLD_SECRET_SENTINEL"
    assert row["retrieval_evidence"]["expected_source_indexed_doc_ids"] == ["synthetic-doc-1"]
    assert row["retrieval_evidence"]["stage_hits"]["primary"] == ["synthetic-doc-1:7"]
    assert report["experiment"]["benchmark_tag"] == runner.BENCHMARK_TAG
    assert report["experiment"]["benchmark_commit"] == runner.BENCHMARK_COMMIT
    assert report["experiment"]["expected_target_doc_ids"] == {
        "synthetic_oa_methods": ["synthetic-doc-1"]
    }
    assert report["experiment"]["git"]["evaluation_commit"] == "synthetic-commit"
    assert report["experiment"]["gold_isolation"]["query_service_inputs"] == ["question", "mode", "top_k"]
    assert report["corpus"]["total_indexed_documents"] == 1
    assert report["corpus"]["total_indexed_passages"] == 1
    assert report["corpus"]["indexed_documents"][0]["doc_id"] == "synthetic-doc-1"


def test_audit_state_comparison_is_deterministic(tmp_path: Path) -> None:
    report_path, _ = _run(tmp_path, service=_StubReviewService(audit_status="partially_supported"))
    report = json.loads(report_path.read_text(encoding="utf-8"))

    assert report["results"][0]["automatic_checks"]["audit_state_match"] is False
    assert report["summary"]["deterministic_checks"]["audit_state_match"] == {
        "passed": 0,
        "total": 1,
    }


def test_existing_output_is_rejected_before_service_creation(tmp_path: Path) -> None:
    benchmark_path = tmp_path / "benchmark.json"
    manifest_path = tmp_path / "manifest.json"
    output_path = tmp_path / "existing.json"
    _write_benchmark(benchmark_path, [_item()])
    _write_manifest(manifest_path)
    output_path.write_text("do not overwrite", encoding="utf-8")

    with pytest.raises(FileExistsError, match="Refusing to overwrite"):
        runner.run_benchmark(
            benchmark_path=benchmark_path,
            manifest_path=manifest_path,
            top_k=4,
            output_path=output_path,
            service_factory=lambda **_: pytest.fail("service must not be constructed"),
        )
    assert output_path.read_text(encoding="utf-8") == "do not overwrite"


def test_help_does_not_run_benchmark(monkeypatch, capsys) -> None:
    monkeypatch.setattr(runner, "run_benchmark", lambda **_: pytest.fail("help must not run queries"))

    with pytest.raises(SystemExit) as exc_info:
        runner.main(["--help"])

    assert exc_info.value.code == 0
    assert "--benchmark" in capsys.readouterr().out