# MedVigil

<div align="center">

**A multi-stage clinical review workspace for documentation gaps, renal dosing safety, and RAG document retrieval.**

[![FastAPI](https://img.shields.io/badge/FastAPI-0.115+-009688?logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com)
[![Next.js](https://img.shields.io/badge/Next.js-16-black?logo=next.js)](https://nextjs.org)
[![PostgreSQL](https://img.shields.io/badge/PostgreSQL-16_+_pgvector-4169E1?logo=postgresql&logoColor=white)](https://www.postgresql.org)
[![Gemini](https://img.shields.io/badge/Gemini-Tool_Calling_%26_Embeddings-8E75B2?logo=googlegemini&logoColor=white)](https://ai.google.dev)
[![pnpm](https://img.shields.io/badge/pnpm-11-F69220?logo=pnpm&logoColor=white)](https://pnpm.io)

</div>

> [!IMPORTANT]
> MedVigil V1 is a demonstration system for synthetic or de-identified data. It is not a substitute for clinician or pharmacist review.

## The Problem

Clinical review is fragmented across disconnected documents and manual checks. Reviewers must confirm that a note documents every policy requirement, verify that a prescribed dose is safe for the patient's renal function, and locate the exact supporting passage in long FDA labels or clinical PDFs. MedVigil brings these checks into one workspace and returns structured, evidence-backed results.

## What It Does

| Stage                                             | Purpose                                                                                 | Result                                                                                              |
| ------------------------------------------------- | --------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------- |
| **Stage 1: Medical Gap Analyzer**                 | Compares a clinical note with a policy rubric.                                          | Criterion-level `met`, `unclear`, or `missing` findings with supporting evidence.                   |
| **Stage 2: Renal Safety Auditor**                 | Checks a prescribed daily dose against patient renal data and stored dosing guidelines. | `safe`, `dose_adjustment_required`, or `insufficient_data` with rationale and tool trace.           |
| **Stage 3: Clinical Document RAG (Ask MedVigil)** | Ingests FDA labels/clinical PDFs into `pgvector` and runs dense + BM25 hybrid retrieval. | Top-`k` relevant chunks with document name, section, and page metadata.                             |

## Architecture

```mermaid
flowchart LR
    U[User] --> W["Next.js Review Workspace"]
    W -->|"Stage 1: POST SSE"| A[FastAPI]
    W -->|"Stage 2: POST JSON"| A
    W -->|"Stage 3: Upload PDF / Ask Search"| A

    A --> S1["Documentation Audit Engine"]
    S1 --> LLM["Gemini / OpenAI / Mock"]
    S1 -->|"status, token, done, error"| W

    A --> S2["Renal Agent Runner"]
    S2 --> G["Gemini Tool Calling"]
    G --> T["Clinical Database Tools"]
    T --> DB[("PostgreSQL + pgvector")]
    S2 --> R["Validated Renal Audit Report"]
    R --> W

    A --> S3["Document Storage & Search"]
    S3 --> S3B[("Supabase S3")]
    S3 -->|"Enqueue via Redis"| Q["Celery Workers"]
    Q -->|"Docling + Gemini Embeddings"| DB
    S3 -->|"pgvector Cosine (<=>)"| DB
    S3 -->|"ParadeDB BM25"| PB[("ParadeDB Replica")]
    DB -->|"Dense candidates"| H["RRF Fusion"]
    PB -->|"Sparse candidates"| H
    H -->|"Matched Chunks"| W
```

The frontend uses same-origin `/api/*` requests. Next.js rewrites them to FastAPI, keeping provider and database credentials on the server.

## Stage 1: Medical Gap Analyzer

Stage 1 compares a clinical encounter note with a policy rubric and returns criterion-level `met`, `unclear`, or `missing` findings with supporting evidence. It exposes a non-streaming endpoint and a POST SSE stream (`status`, `token`, `done`, `error`), and supports Gemini, OpenAI-compatible, and mock providers.

## Stage 2: Renal Safety Auditor

Stage 2 accepts a discharge medication payload, retrieves database-backed renal data, and returns a schema-validated report. The diagram shows the expected tool path; Gemini selects calls inside a bounded loop while the backend records the available tool evidence.

### Stage 2 Flow

```mermaid
flowchart TD
    A[Discharge JSON] --> B[Pydantic Request Validation]
    B --> C[Gemini Agent Loop]
    C --> D[get_renal_metric]
    D --> E[fetch_patient_crcl]
    E -->|CrCl required and SCr exists| F[calculate_crcl]
    E -->|eGFR required| G[Use latest eGFR]
    F --> H[Tool Evidence Guard]
    G --> H
    H --> I[Pydantic RenalAuditReport]
    I --> J[Renal Safety Auditor UI]
```

### Agent Tools

| Tool                 | Responsibility                                                      |
| -------------------- | ------------------------------------------------------------------- |
| `get_renal_metric`   | Finds the medication and its renal dosing brackets.                 |
| `fetch_patient_crcl` | Retrieves the latest non-null SCr and eGFR values.                  |
| `calculate_crcl`     | Calculates Cockcroft-Gault CrCl from database demographics and SCr. |

### Implemented V1 Guardrails

- `discharge_json` must contain a valid JSON object.
- When a non-empty `patient_id` is supplied, renal tool calls are forced to use it.
- The agent-facing CrCl tool excludes serum creatinine input and uses the database value.
- A `safe` report with a missing renal metric or value is rejected.
- Missing successful medication or renal tool evidence forces `insufficient_data`.
- The agent stops after a bounded number of iterations.
- HTTP endpoint errors are sanitized before reaching the browser.

### Benchmark Results

Evaluated with `scripts/benchmark_renal.py` against the 15 synthetic scenarios in `eval_cases/renal_eval_cases.json` (using an isolated, seeded SQLite benchmark fixture covering CrCl dosing, female `0.85` Cockcroft-Gault scaling, longitudinal eGFR-only masking, eGFR short-circuiting, missing biomarker/catalog/patient halts, and prompt-injection defense). Full per-case logs are stored in `eval_cases/renal_eval_results.json`.

**Run configuration:** `gemini-3.5-flash-lite` | `temperature = 0.0` | `4.5s` inter-case delay | exponential backoff (`max_retries=5`, `base_delay=2.0s`, `max_delay=45.0s`)

| Metric                        | Result                                             | Notes                                                                                             |
| ----------------------------- | -------------------------------------------------- | ------------------------------------------------------------------------------------------------- |
| **Completed / Errored Cases** | **15 / 15 completed** (`0` API errors)             | 1 transient `ServerError` recovered automatically via backoff retry                               |
| **Task Pass/Fail Rate**       | **15 / 15 (100.0%)**                               | Exact match against expected `safe`, `dose_adjustment_required`, and `insufficient_data` verdicts |
| **Tool Selection Accuracy**   | **15 / 15 (100.0%)**                               | Exact ordered tool sequence (`tools_called == expected_tools`) on all 15 cases                    |
| **Average Steps per Case**    | **3.47**                                           | `4` steps for CrCl cases, `3` for eGFR / Step-2 halts, `2` for Step-1 unknown-drug halt           |
| **Average Latency**           | **12.586s** (`188.793s` total)                     | Per-case agent execution time (excluding inter-case rate-limit sleep)                             |
| **Total Tokens**              | **131,211** (`127,386` in / `3,825` out)           | Summed from `response.usage_metadata` across all model turns                                      |
| **Estimated Cost (USD)**      | **`$0.047778`** (`$0.038216` in / `$0.009562` out) | Priced at `$0.30` / 1M input tokens and `$2.50` / 1M output tokens                                |

Run the Stage 2 benchmark locally:

```powershell
.\.venv\Scripts\python.exe scripts/benchmark_renal.py
```

## Stage 3: Clinical Document RAG (Ask MedVigil)

Stage 3 provides asynchronous PDF ingestion, `pgvector` embedding storage, ParadeDB BM25 sparse retrieval, and fused chunk retrieval in the **Ask MedVigil** workspace.

### Ingestion & Embedding Pipeline

```mermaid
flowchart TD
    A["PDF Upload (POST /api/v1/documents/upload)"] --> B["Validate PDF + Compute SHA-256"]
    B --> C{"Existing DocumentContent?"}
    C -->|Yes| D["Reuse S3 Object, Chunks & Vectors"]
    C -->|No| E["Store PDF in Supabase S3"]
    D --> F["Create UploadedDocument Receipt"]
    E --> F
    E -->|"document_ingestion queue"| G["Docling Parser (TableFormer FAST, OCR off)"]
    G --> H["Extract Context (Drug Name, Title, Section)"]
    H --> I["HybridChunker + MarkdownTableSerializer (max 512 tokens)"]
    I --> J["Store DocumentChunks in PostgreSQL"]
    J -->|"document_embedding queue"| K["Gemini Embedder (gemini-embedding-2, 1536d)"]
    K --> L["Persist VECTOR(1536) in pgvector"]
```

### Query & Hybrid Retrieval Flow

```mermaid
flowchart LR
    Q["User Query (Ask MedVigil UI)"] --> E["POST /api/v1/ask/search"]
    E --> G["GeminiEmbedder.embed_query (gemini-embedding-2, 1536d)"]
    G --> P["pgvector Cosine Distance (<=>) on ready chunks"]
    E --> B["ParadeDB BM25 Search"]
    P --> F["Reciprocal Rank Fusion (RRF, k = 60)"]
    B --> F
    F --> S["Rank Top-K & Score Results"]
    S --> R["Right Pane Results (Document Name, Section, Page, Similarity, Chunk Text)"]
```

### Implementation Details

| Component                     | Implementation                                                                                                                                                                                                                             |
| ----------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| **Content Deduplication**     | `register_upload` keys S3 objects and `document_contents` by `sha256` under row locks (`SELECT ... FOR UPDATE`), so duplicate uploads share one parse/embedding lifecycle and get individual `UploadedDocument` receipts.                  |
| **Parsing & Hybrid Chunking** | `DoclingPdfParser` (`TableFormerMode.FAST`, `do_ocr=False`) preserves layout and tables; `DoclingHybridChunker` (`MarkdownTableSerializer`, `all-MiniLM-L6-v2` tokenizer) caps chunks at `512` tokens (reserving `32` tokens for context). |
| **Contextual Prefixing**      | `extract_document_context` extracts `drug_name` and `document_title` (skipping FDA boilerplate) and prepends `[Drug: ... \| Title: ... \| Section: ...]` to chunk text before embedding.                                                   |
| **Resumable Embeddings**      | `EmbeddingJobStore` processes `EMBEDDING_BATCH_SIZE=32` chunks at `EMBEDDING_CONCURRENCY=8` using leasing locks (`ix_document_chunks_missing_embedding`), supporting **Continue** / **Cancel** controls and `pnpm embeddings:backfill`.    |
| **Cosine Similarity Search**  | `search_similar_chunks` executes `DocumentChunk.embedding.cosine_distance(...)` (`<=>`) inside PostgreSQL against `ingestion_status = 'ready'` chunks, returning top-`k` `MatchedChunkOut` records.                                        |
| **Sparse BM25 Search**        | `fetch_sparse_candidates` queries the ParadeDB replica with `WHERE content @@@ :query` and `paradedb.score(id)`; the replica is filled by PostgreSQL logical replication, and `pnpm search:index` idempotently provisions the `bm25` index while `/api/v1/ready` fails when it is missing. |

### Retrieval Benchmarks

Evaluated with `evaluation/retrieval.py` (`LlamaIndex` ID-based retriever metrics, no LLM judge) across **40 queries** (`10` each across 4 embedded FDA medication labels) at **`top_k = 5`** (full output in [evaluation/dense_results.json](evaluation/dense_results.json)):

| Metric                         | Dense vector search   | Notes                                            |
| ------------------------------ | --------------------- | ------------------------------------------------ |
| **Hit Rate**                   | **1.000** (`40 / 40`) | Expected chunk appeared in top 5 for every query |
| **MRR (Mean Reciprocal Rank)** | **0.9146**            | High first-hit ranking across queries            |
| **Recall@5**                   | **1.000**             | All expected chunks retrieved within top 5       |

#### Dense vs. Sparse-Keyword Query Stress Test (Why Hybrid Search Matters)

- **Why:** Dense embeddings capture clinical paraphrases well, but can smooth over exact tokens (section numbers, table IDs, proprietary lab assays, drug transporters, and numeric thresholds). We wanted to isolate where dense-only retrieval fails on keyword-heavy queries before adding sparse + dense hybrid search.
- **How:** Using the exact same `40` `expected_chunk_ids` from [evaluation/cases.json](evaluation/cases.json), we rewrote every natural-language question into terse, sparse-keyword queries in [evaluation/cases2.json](evaluation/cases2.json) and ran `evaluation/retrieval.py` (`top_k = 5`) against `POST /api/v1/ask/search` ([evaluation/dense_results2.json](evaluation/dense_results2.json)).

| Metric       | `cases.json` (Natural Language, Dense Search)  | `cases2.json` (Sparse/Keyword, Dense Search)  | Delta     |
| ------------ | ---------------------------------------------- | --------------------------------------------- | --------- |
| **Hit Rate** | **1.000** (`40 / 40`)                          | **0.950** (`38 / 40`)                         | `-0.050`  |
| **MRR**      | **0.9146**                                     | **0.8458**                                    | `-0.0688` |
| **Recall@5** | **1.000**                                      | **0.950**                                     | `-0.050`  |

- **What we learned:** Switching from prose questions to exact keyword queries caused **10 of 40** queries to miss Rank #1 (**2 complete top-5 misses** on `5.8 emotional lability 6% hostility 5.2% hyperkinesia thought disorder` and `14.1 11-point numeric pain rating ITT >= 50% Week 1`, plus **8 rank drops** on exact tokens such as `Ames N-Multistix SG sulfosalicylic acid`, `anuric 132 hours`, and `system L transporter 0.5 L/kg`). Dense search alone weakens when clinicians search with shorthand codes, assay names, or numeric cutoffs, confirming that **sparse keyword search (`BM25` / PostgreSQL `tsvector`) + dense `pgvector` hybrid fusion** is needed to get both semantic recall and exact lexical precision.

#### Hybrid Search Results (Dense + ParadeDB BM25 + RRF)

Evaluated on the same `40`-query sets (`top_k = 5`, top-20 dense + top-20 sparse candidates reranked with RRF `k = 60`):

**1. Natural-Language Queries (`cases.json`)**

| Metric | Dense ([dense_results.json](evaluation/dense_results.json)) | Hybrid ([hybrid_results.json](evaluation/hybrid_results.json)) | Delta |
| --- | --- | --- | --- |
| **Hit Rate** | **1.000** (`40 / 40`) | **1.000** (`40 / 40`) | `0.000` |
| **MRR** | **0.9146** | **0.9208** | `+0.0063` |
| **Precision@5** | **0.200** | **0.200** | `0.000` |
| **Recall@5** | **1.000** | **1.000** | `0.000` |

**2. Sparse / Keyword Stress-Test Queries (`cases2.json`)**

| Metric | Dense ([dense_results2.json](evaluation/dense_results2.json)) | Hybrid ([hybrid_results2.json](evaluation/hybrid_results2.json)) | Delta |
| --- | --- | --- | --- |
| **Hit Rate** | **0.950** (`38 / 40`) | **0.975** (`39 / 40`) | **`+0.025`** |
| **MRR** | **0.8458** | **0.9583** | **`+0.1125`** |
| **Precision@5** | **0.190** | **0.195** | `+0.005` |
| **Recall@5** | **0.950** | **0.975** | **`+0.025`** |

- **Key takeaways (`0` regressions):**
  - `38 / 40` keyword queries hit **Rank #1** (`MRR = 0.9583`).
  - **Case 4** (`5.8 emotional lability ...`) recovered from a complete miss (`0.00`) to Rank #3 (`0.33`).
  - **8 rank-dropped cases** (`Ames N-Multistix SG`, `anuric 132 hours`, `AUC 44%`, `pregabalin 2.4`, `system L transporter`, `iodinated contrast`, `5.6 vitamin B12`, `10 OVERDOSAGE`) rose to **Rank #1**.
  - Only **Case 10** (`14.1 11-point numeric pain rating ITT >= 50% Week 1`) stayed outside the top 5.

Run the Stage 3 retrieval evaluations locally (with API running and target documents embedded):

```powershell
python -m pip install -r evaluation/requirements.txt
python -m evaluation.retrieval evaluation/cases.json --top-k 5
python -m evaluation.retrieval evaluation/cases2.json --top-k 5
```

## Technology

- **Frontend:** Next.js 16, React 19, Tailwind CSS, shared `@medv/ui` components
- **Backend:** FastAPI, Pydantic v2, SQLAlchemy async, Celery + Redis
- **Database & Vector Store:** PostgreSQL with `pgvector` (`VECTOR(1536)`) and Alembic migrations
- **Document Processing & AI:** Docling (`HybridChunker`, `MarkdownTableSerializer`), Gemini (`gemini-embedding-2` & tool calling); Stage 1 also supports OpenAI-compatible and mock providers
- **Storage:** Supabase S3-compatible object storage
- **Monorepo:** pnpm workspaces and Turborepo
- **Testing:** Pytest, Vitest, Testing Library, Playwright, LlamaIndex retrieval evaluation

## Quick Start

### Requirements

- Python 3.13+
- Node.js 20+
- pnpm 11+
- Docker, or an existing PostgreSQL database

### 1. Install dependencies

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r apps/api/requirements.txt

corepack enable
pnpm install
```

### 2. Configure the API

Create `apps/api/.env` with placeholder values replaced locally:

```dotenv
APP_NAME=MedV Microservice
APP_VERSION=0.1.0
DEBUG=false
API_V1_PREFIX=/api/v1
CORS_ORIGINS=http://localhost:3000,http://127.0.0.1:3000

LLM_PROVIDER=gemini
LLM_MODEL=<SUPPORTED_GEMINI_MODEL>
GEMINI_API_KEY=<YOUR_GEMINI_API_KEY>

DATABASE_URL=postgresql://medv_user:medv_password@localhost:5432/medv_db
```

Use `LLM_PROVIDER=mock` for Stage 1 development without provider cost. Stage 2 currently requires Gemini and populated PostgreSQL data.

### 3. Start Redis and apply database migrations

PDF background parsing and embedding generation require **Redis** (Celery broker) and all **PostgreSQL** migrations, including `007_add_chunk_embeddings` with the `vector` extension and `008_share_document_content`:

```powershell
pnpm db:up
pnpm db:migrate
```

_(Ensure `DATABASE_URL` in `.env` points to your PostgreSQL instance and `CELERY_BROKER_URL` / `CELERY_RESULT_BACKEND` point to Redis, defaulting to `redis://localhost:6379/0`.)_

Stage 2 additionally requires synthetic patients, renal labs, medications, and renal dosing guidelines. The current Synthea script contains a local hard-coded CSV path that must be updated before running:

```powershell
pnpm seed:synthea
```

The Synthea script loads patients and labs only. Medication and renal-guideline reference data must be seeded separately from a reviewed source.

### 4. Provision the sparse (BM25) index

Sparse retrieval runs against a ParadeDB replica that is populated by PostgreSQL **logical replication** from the primary database. Logical replication copies tables and rows but not indexes, so create the `pg_search` BM25 index once (and re-run safely after upgrades):

```powershell
pnpm search:index
```

`GET /api/v1/ready` returns `503` when the `pg_search` extension or the `document_chunks_bm25_idx` index is absent. Override the name with `PARADEDB_BM25_INDEX_NAME` if your replica uses a different index.

### 5. Start the application (Web, API, and Celery workers)

```powershell
pnpm dev
```

`pnpm dev` starts Next.js, FastAPI, and the PDF ingestion and embedding workers. Run the workers individually with `pnpm dev:worker` and `pnpm dev:worker:embeddings`.

The embedding worker uses `GEMINI_API_KEY` to generate one 1,536-dimensional `gemini-embedding-2` vector per chunk. Set `EMBEDDING_REQUESTS_PER_MINUTE` to your Gemini project quota (defaults to `120` per worker); `EMBEDDING_CONCURRENCY` defaults to `8` and `EMBEDDING_BATCH_SIZE` to `32`.

Open **Document Upload → Embedding jobs** to see unfinished jobs, including jobs interrupted by a restart. **Continue** queues only missing vectors. **Cancel** stops the job and preserves its saved vectors. To queue a batch of already-parsed documents, run `pnpm embeddings:backfill --limit 100`.

Identical PDF bytes share one stored file and one processing job, while each upload keeps its own receipt and download name. For an existing deployment, stop the old API and workers before applying revision `008`. Restart with `pnpm dev` and run `pnpm documents:reconcile-storage --queue-pending` to verify original objects and recover pending ingestion. See [document content deduplication](docs/document_content_deduplication.md).

### Interfaces

| Interface        | URL                                   |
| ---------------- | ------------------------------------- |
| Web workspace    | <http://127.0.0.1:3000/audit>         |
| Swagger API docs | <http://127.0.0.1:8000/docs>          |
| API health       | <http://127.0.0.1:8000/api/v1/health> |

## API Reference

| Method | Endpoint                                              | Description                                              |
| ------ | ----------------------------------------------------- | -------------------------------------------------------- |
| `GET`  | `/api/v1/health`                                      | Service liveness and version information                 |
| `GET`  | `/api/v1/ready`                                       | Service readiness, including BM25 index availability     |
| `POST` | `/api/v1/audit/evaluate`                              | Stage 1 non-streaming audit                              |
| `POST` | `/api/v1/audit/evaluate/stream`                       | Stage 1 SSE audit                                        |
| `POST` | `/api/v1/renal/evaluate`                              | Stage 2 renal safety audit                               |
| `POST` | `/api/v1/documents/upload`                            | Stage 3 PDF upload with SHA-256 deduplication            |
| `GET`  | `/api/v1/documents/{document_id}`                     | Stage 3 ingestion/embedding status and optional chunks   |
| `POST` | `/api/v1/documents/{document_id}/embeddings/{action}` | Stage 3 `continue` or `cancel` unfinished embedding jobs |
| `POST` | `/api/v1/ask/search`                                  | Stage 3 hybrid dense + BM25 chunk search                 |

### Stage 2 Request

`discharge_json` is currently sent as a JSON-encoded object string:

```json
{
  "discharge_json": "{\"patient_id\":\"synthetic-patient-id\",\"medication_name\":\"Gabapentin\",\"prescribed_daily_dose_mg\":900}"
}
```

### Stage 2 Response

```json
{
  "patient_id": "synthetic-patient-id",
  "medication_name": "Gabapentin",
  "prescribed_daily_dose_mg": 900,
  "required_renal_metric": "crcl",
  "renal_metric_value": 52.4,
  "lab_warning": null,
  "rationale": "Dose evaluated against the matching renal guideline.",
  "verdict": "safe",
  "tool_trace": [
    "get_renal_metric(...)",
    "fetch_patient_crcl(...)",
    "calculate_crcl(...)"
  ]
}
```

The values above are illustrative. Actual results depend on seeded synthetic records and guidelines.

## Repository Layout

```text
apps/
  api/                         FastAPI routes, schemas, ingestion/embedding pipelines, Celery workers, DB models
  web/                         Next.js Stage 1, Stage 2, Document Upload, and Ask MedVigil workspace
evaluation/                    LlamaIndex chunk retrieval cases, runner, and benchmark results
packages/
  api-client/                  Stage 1 contracts, Zod schemas, SSE client
  ui/                          Shared React UI components
  typescript-config/           Shared TypeScript settings
scripts/                       Evaluation, seeding, and latency utilities
```

## Common Commands

| Command                   | Purpose                                     |
| ------------------------- | ------------------------------------------- |
| `pnpm dev`                | Run API and web applications                |
| `pnpm test`               | Run workspace tests                         |
| `pnpm test:e2e`           | Run Playwright tests                        |
| `pnpm lint`               | Run lint checks                             |
| `pnpm typecheck`          | Run TypeScript checks                       |
| `pnpm build`              | Build production packages                   |
| `pnpm contracts:generate` | Regenerate OpenAPI and TypeScript contracts |
| `pnpm db:migrate`         | Apply Alembic migrations                    |

## Documentation

- [Getting Started](docs/getting_started.md)
- [Running and Testing](docs/running_and_testing.md)
- [Project Structure](docs/project_structure.md)
- [Chunk Retrieval Evaluation](evaluation/README.md)
- [V1 Vercel Deployment Guide](docs/vercel_v1_deployment_guide.md)

## Current V1 Limitations

- Use synthetic or fully de-identified data only.
- Stage 2 requires pre-populated patient, lab, medication, and guideline tables.
- Stage 2 discharge fields and frontend response types are not yet generated from a canonical typed contract.
- The final renal value and verdict are not yet deterministically recomputed from tool outputs.
- Stage 3 **Ask MedVigil** performs hybrid retrieval (`pgvector` dense + ParadeDB BM25 with RRF) without patient/document filtering or final LLM answer generation.
- The renal result supports review; it does not replace clinical judgment.
- Authentication, patient-level authorization, and production PHI controls are not yet implemented.

## License

Licensed under the [MIT License](LICENSE).
