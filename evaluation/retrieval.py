"""Evaluate Ask MedVigil search using exact chunk ID matches."""

import argparse
import json
from pathlib import Path
from statistics import mean
from typing import TypedDict

import httpx
from llama_index.core.evaluation.retrieval.metrics import HitRate, MRR, Precision, Recall

DEFAULT_SEARCH_URL = "http://127.0.0.1:8000/api/v1/ask/search"
METRICS = (HitRate(), MRR(), Precision(), Recall())


class _CaseResult(TypedDict):
    query: str
    expected_chunk_ids: list[str]
    retrieved_chunk_ids: list[str]
    metrics: dict[str, float]


def _load_cases(path: Path) -> list[tuple[str, list[str]]]:
    raw_cases = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(raw_cases, list) or not raw_cases:
        raise ValueError("The cases file must contain a non-empty JSON array.")

    cases = []
    for index, case in enumerate(raw_cases, start=1):
        if not isinstance(case, dict):
            raise ValueError(f"Case {index} must be a JSON object.")
        query = case.get("query")
        expected_ids = case.get("expected_chunk_ids")
        if not isinstance(query, str) or not query.strip():
            raise ValueError(f"Case {index} must have a non-empty query.")
        if not isinstance(expected_ids, list) or not expected_ids or any(
            not isinstance(chunk_id, str) or not chunk_id.strip() for chunk_id in expected_ids
        ):
            raise ValueError(f"Case {index} must have a non-empty list of expected_chunk_ids.")
        cases.append((query.strip(), [chunk_id.strip() for chunk_id in expected_ids]))
    return cases


def _score_ids(expected_ids: list[str], retrieved_ids: list[str]) -> dict[str, float]:
    # LlamaIndex expects non-empty ID lists; no results is a miss on every metric.
    if not retrieved_ids:
        return {metric.metric_name: 0.0 for metric in METRICS}
    return {
        metric.metric_name: metric.compute(expected_ids=expected_ids, retrieved_ids=retrieved_ids).score
        for metric in METRICS
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cases", type=Path, help="JSON file with queries and expected chunk IDs")
    parser.add_argument("--top-k", type=int, choices=range(1, 21), default=5, metavar="1-20")
    parser.add_argument("--search-url", default=DEFAULT_SEARCH_URL, help=f"Default: {DEFAULT_SEARCH_URL}")
    args = parser.parse_args()

    try:
        cases = _load_cases(args.cases)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))

    results: list[_CaseResult] = []
    with httpx.Client(timeout=30.0) as client:
        for index, (query, expected_ids) in enumerate(cases, start=1):
            try:
                response = client.post(args.search_url, json={"query": query, "top_k": args.top_k})
                response.raise_for_status()
                retrieved_ids = [chunk["chunk_id"] for chunk in response.json()["chunks"]]
            except (httpx.HTTPError, httpx.InvalidURL, ValueError, KeyError, TypeError) as exc:
                parser.exit(1, f"Case {index}: search failed: {exc}\n")
            results.append({
                "query": query,
                "expected_chunk_ids": expected_ids,
                "retrieved_chunk_ids": retrieved_ids,
                "metrics": _score_ids(expected_ids, retrieved_ids),
            })

    mean_metrics = {
        metric.metric_name: mean(result["metrics"][metric.metric_name] for result in results)
        for metric in METRICS
    }
    print(json.dumps({"top_k": args.top_k, "cases": results, "mean_metrics": mean_metrics}, indent=2))


if __name__ == "__main__":
    main()
