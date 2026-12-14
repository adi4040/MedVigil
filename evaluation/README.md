# Chunk retrieval evaluation

This runner evaluates `POST /api/v1/ask/search` with LlamaIndex's ID-based retrieval metrics. It reports the expected and ranked retrieved chunk IDs, hit rate, reciprocal rank, precision, and recall for each query, plus the mean scores across queries. Scoring does not use an LLM judge.

## Evaluation cases

The included [cases.json](cases.json) contains 40 queries with one expected chunk ID each, 10 from each of the four medication uploads. `Metformin.pdf` is the alogliptin/metformin combination label.

To add cases, use this JSON format:

```json
[
  {
    "query": "Where does the gabapentin label describe dosing in renal impairment?",
    "expected_chunk_ids": ["<relevant-chunk-uuid>", "<another-relevant-chunk-uuid>"]
  }
]
```

Replace the placeholders with the `chunks[].id` values for relevant chunks from `GET /api/v1/documents/{document_id}?include_chunks=true`. Use the chunk IDs from the same corpus you plan to evaluate.

## Run

With the API running and the target documents embedded, run from the repository root:

```powershell
python -m pip install -r evaluation/requirements.txt
python -m evaluation.retrieval evaluation/cases.json --top-k 5
```

The report is printed as JSON. Pass `--search-url` if your search endpoint is not at `http://127.0.0.1:8000/api/v1/ask/search`.

## Answer & guardrail evaluation

`evaluation/answer_eval.py` verifies end-to-end grounded generation on `POST /api/v1/ask/answer/stream` across retrieval hits, inline `[n]` citation validity, required clinical/dosage facts, forbidden terms, and out-of-scope abstention (`evaluation/answer_cases.json`):

```powershell
python -m evaluation.answer_eval evaluation/answer_cases.json --top-k 5
```
