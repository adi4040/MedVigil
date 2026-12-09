# Embedding generation phase

After parsing and chunking commit, a dedicated Celery worker will send one stored chunk per request to `gemini-embedding-2` and save the resulting 1,536-dimensional vector in `document_chunks.embedding`. The upload UI will show embedding progress and errors separately from parsing progress.

## 1. Add vector storage and job state

- Add Alembic revision `007` after [the document chunks migration](../apps/api/alembic/versions/006_add_document_chunks.py). Enable the PostgreSQL `vector` extension and add a nullable `embedding vector(1536)` column. Existing chunks remain `NULL` and eligible for backfill. Add the `pgvector` Python dependency and verify the extension type resolves on Supabase.
- Update [the SQLAlchemy models](../apps/api/app/models/document.py). Store embedding status (`pending`, `queued`, `processing`, `retrying`, `ready`, `failed`, `skipped`, or `cancelled`), sanitized error details, and an expiring job claim on the shared `document_contents` record. An expired claim appears as `interrupted`. Keep `ingestion_status` dedicated to parsing and chunking.
- Defer loading the vector column in the ORM. Status polling needs counts, and the existing chunk response needs text and provenance.

## 2. Queue embedding after the chunk commit

- In [the ingestion pipeline](../apps/api/app/services/ingestion/pipeline.py), record that embedding is queued in the same transaction that saves chunks. SHA-256 duplicates use the shared content's existing chunks and job. If there are zero chunks, mark embedding `skipped` and report “No text chunks were extracted.”
- After commit, [the ingestion task](../apps/api/app/workers/tasks.py) publishes the document ID to the `document_embedding` queue. Configure a dedicated consumer in [Celery](../apps/api/app/workers/celery_app.py) and wire it into local startup. If publishing fails after retries, report an embedding-specific error and preserve the parsed chunks.
- Claim each document before processing to prevent duplicate deliveries from starting overlapping runs. Renew the claim as batches finish; interrupted jobs can resume once the claim expires. Add a backfill and requeue command that sends already-parsed documents with missing vectors to the same queue without reparsing their PDFs.

## 3. Generate and persist vectors in batches

- Read bounded batches of chunks with `embedding IS NULL`, ordered by `chunk_index`. Advance the cursor past each attempted batch so a failed chunk cannot block later chunks. Each new run starts by looking for missing vectors again.
- Use one async Gemini client per job and pass `GEMINI_API_KEY` explicitly from application settings. For each row, call `client.aio.models.embed_content` with `model="gemini-embedding-2"`, `contents=f"title: {title} | text: {content}"`, and `output_dimensionality=1536`. Take the title from the shared chunk metadata or use `none`. This follows [Google's asymmetric retrieval format](https://ai.google.dev/gemini-api/docs/embeddings#task-types-embeddings-2).
- Start with a configurable `asyncio.Semaphore` allowing eight in-flight requests. Pace requests to the project quota as well. Retry transient errors such as timeouts, 429s, and 5xx responses per chunk with bounded backoff. Honor `Retry-After` when available and release the semaphore during backoff.
- Validate that each response contains exactly one vector with 1,536 finite values. Save successful results even when another chunk fails. Update by document ID and chunk ID with `WHERE embedding IS NULL`, and keep database transactions closed during Gemini calls. Set embedding status to `ready` only when every chunk has a vector; otherwise, report the failure and retain completed vectors for the next attempt.

## 4. Show progress and errors in the upload UI

Extend `GET /api/v1/documents/{id}` with an `embedding` object containing status, embedded and total chunk counts, percent complete, and a sanitized error when applicable. Derive counts from committed PostgreSQL rows.

Update the [upload workspace](../apps/web/src/features/documents/components/document-upload-workspace.tsx) to show **Parsing & chunking** and **Generating embeddings** as two steps. Keep polling after parsing reaches `ready`, display progress such as **42 of 115 chunks embedded**, and show retries, failures, or skipped work with a clear reason. Slow polling for long jobs instead of stopping at the current 60-second cutoff. If embedding fails partway through, keep the completed count visible.

The **Embedding jobs** panel loads unfinished jobs from `GET /api/v1/documents/embedding-jobs` even when no upload is selected. **Continue** (`POST /api/v1/documents/{id}/embeddings/continue`) queues a new generation for the missing chunks. **Cancel** (`POST /api/v1/documents/{id}/embeddings/cancel`) invalidates the worker's claim and keeps committed vectors. Cancelled jobs can be continued later. A stopped worker's claim expires after 30 seconds.

## 5. Verify and roll out

- Test that each chunk produces one API call, responses arriving out of order map to the correct rows, and concurrency stays within the configured limit. Verify that partial failures preserve successful writes and retries process only missing vectors.
- Verify the migration and vector round-trip on PostgreSQL with pgvector. Cover the post-commit handoff for fresh and deduplicated uploads, empty documents, and failed publishing.
- Add UI coverage for polling past parsing completion, showing committed progress, and displaying embedding errors. Regenerate the OpenAPI and TypeScript contracts with `pnpm contracts:generate`, then run the API and web tests.
- Apply the migration with `pnpm db:migrate`, set `GEMINI_API_KEY`, and start both workers via `pnpm dev`. Verify one upload end to end before running `pnpm embeddings:backfill --limit 100` for existing chunks.
