"""Evaluate Ask MedVigil grounded answer streaming (retrieval, citations, facts, and abstention)."""

import argparse
from dataclasses import dataclass
import json
from pathlib import Path
from statistics import mean
from typing import Any, Sequence

import httpx

DEFAULT_ANSWER_STREAM_URL = "http://127.0.0.1:8000/api/v1/ask/answer/stream"


@dataclass(frozen=True)
class AnswerEvalCase:
    query: str
    expected_chunk_ids: list[str]
    required_terms: list[str]
    forbidden_terms: list[str]
    expected_insufficient: bool


def parse_sse_events(raw_body: str) -> list[dict[str, Any]]:
    """Decode Server-Sent Events frames returned by /api/v1/ask/answer/stream."""
    events: list[dict[str, Any]] = []
    for block in raw_body.split("\n\n"):
        data_lines = [
            line[5:].lstrip()
            for line in block.splitlines()
            if line.startswith("data:")
        ]
        if data_lines:
            events.append(json.loads("\n".join(data_lines)))
    return events


def load_answer_cases(path: Path) -> list[AnswerEvalCase]:
    raw_cases = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(raw_cases, list) or not raw_cases:
        raise ValueError("The answer cases file must contain a non-empty JSON array.")

    cases: list[AnswerEvalCase] = []
    for idx, item in enumerate(raw_cases, start=1):
        if not isinstance(item, dict):
            raise ValueError(f"Case {idx} must be a JSON object.")
        query = item.get("query")
        if not isinstance(query, str) or not query.strip():
            raise ValueError(f"Case {idx} must have a non-empty query.")
        cases.append(
            AnswerEvalCase(
                query=query.strip(),
                expected_chunk_ids=[str(c).strip() for c in item.get("expected_chunk_ids", [])],
                required_terms=[str(t).strip() for t in item.get("required_terms", [])],
                forbidden_terms=[str(t).strip() for t in item.get("forbidden_terms", [])],
                expected_insufficient=bool(item.get("expected_insufficient", False)),
            )
        )
    return cases


def score_answer_case(
    case: AnswerEvalCase,
    *,
    retrieved_ids: Sequence[str],
    answer: str,
    cited_indices: Sequence[int],
    insufficient_evidence: bool,
) -> dict[str, Any]:
    """Score retrieval hit, citation validity, exact fact terms, and abstention accuracy."""
    lowered_answer = (answer or "").lower()

    if case.expected_chunk_ids:
        retrieval_hit = any(cid in retrieved_ids for cid in case.expected_chunk_ids)
    else:
        retrieval_hit = True

    citations_in_range = all(1 <= idx <= len(retrieved_ids) for idx in cited_indices)
    if case.expected_insufficient:
        citation_valid = citations_in_range
    else:
        citation_valid = len(cited_indices) > 0 and citations_in_range

    missing_terms = [
        term for term in case.required_terms if term.lower() not in lowered_answer
    ]
    matched_forbidden = [
        term for term in case.forbidden_terms if term.lower() in lowered_answer
    ]
    fact_match = len(missing_terms) == 0 and len(matched_forbidden) == 0
    abstention_match = insufficient_evidence == case.expected_insufficient

    passed = retrieval_hit and citation_valid and fact_match and abstention_match
    return {
        "query": case.query,
        "passed": passed,
        "retrieval_hit": retrieval_hit,
        "citation_valid": citation_valid,
        "fact_match": fact_match,
        "abstention_match": abstention_match,
        "missing_required_terms": missing_terms,
        "matched_forbidden_terms": matched_forbidden,
        "cited_chunk_indices": list(cited_indices),
        "insufficient_evidence": insufficient_evidence,
        "answer_preview": (answer or "")[:240],
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cases", type=Path, help="JSON file with answer evaluation cases")
    parser.add_argument("--top-k", type=int, choices=range(1, 21), default=5, metavar="1-20")
    parser.add_argument("--answer-url", default=DEFAULT_ANSWER_STREAM_URL)
    args = parser.parse_args()

    try:
        cases = load_answer_cases(args.cases)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))

    results: list[dict[str, Any]] = []
    with httpx.Client(timeout=60.0) as client:
        for index, case in enumerate(cases, start=1):
            with client.stream(
                "POST",
                args.answer_url,
                json={"query": case.query, "top_k": args.top_k},
            ) as resp:
                resp.raise_for_status()
                events = parse_sse_events(resp.read().decode("utf-8"))

            retrieval_evt = next((e for e in events if e.get("event") == "retrieval"), {})
            done_evt = next((e for e in events if e.get("event") == "done"), None)
            err_evt = next((e for e in events if e.get("event") == "error"), None)
            if err_evt is not None or done_evt is None:
                parser.exit(1, f"Case {index}: stream failed: {err_evt}\n")

            retrieved_ids = [c["chunk_id"] for c in (retrieval_evt.get("chunks") or [])]
            results.append(
                score_answer_case(
                    case,
                    retrieved_ids=retrieved_ids,
                    answer=done_evt.get("answer") or "",
                    cited_indices=done_evt.get("cited_chunk_indices") or [],
                    insufficient_evidence=bool(done_evt.get("insufficient_evidence")),
                )
            )

    summary = {
        "top_k": args.top_k,
        "total_cases": len(results),
        "overall_pass_rate": mean(1.0 if r["passed"] else 0.0 for r in results),
        "retrieval_hit_rate": mean(1.0 if r["retrieval_hit"] else 0.0 for r in results),
        "citation_validity_rate": mean(1.0 if r["citation_valid"] else 0.0 for r in results),
        "fact_match_rate": mean(1.0 if r["fact_match"] else 0.0 for r in results),
        "abstention_accuracy": mean(1.0 if r["abstention_match"] else 0.0 for r in results),
        "cases": results,
    }
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
