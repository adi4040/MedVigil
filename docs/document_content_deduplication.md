# Document content deduplication

One SHA-256 hash identifies one stored PDF and one set of chunks and embeddings. Each upload has its own document ID, filename, patient association, and timestamp.

1. **Use shared content records.** Create `document_contents` for the hash, storage location, ingestion state, and embedding state. Point upload records and chunks at that content. Chunks are unique by content ID and chunk index.
2. **Check before writing.** Validate the PDF and hash its bytes before putting it in S3. Serialize uploads of the same hash, verify the recorded object, and reuse it. New PDFs use a stable hash-based key so a retry can recover a completed object write.
3. **Process each file once.** Queue ingestion only for shared content that needs it. Existing chunks and vectors are visible immediately through a new upload. In-progress duplicates see the same progress and embedding job.
4. **Keep upload identity.** Resolve reads and downloads through the requested upload ID. Use its filename and patient association, and keep storage locations internal. Removing one upload reference does not remove shared content.
5. **Migrate and verify.** Group legacy uploads by hash and preserve one existing chunk/vector set, preferring complete embeddings. Retain and verify the earliest available S3 object. Verify reusable and concurrent uploads, progress and cancellation, and legacy downloads before cleaning up redundant objects.

## Rollout

Stop the old API and workers and take a database snapshot before running `pnpm db:migrate`. Revision `008` merges duplicate artifact rows; restoring that snapshot is the rollback path. Start the application and workers with `pnpm dev`, then run `pnpm documents:reconcile-storage --queue-pending` to verify canonical objects and queue unfinished parsing. `pnpm embeddings:backfill` can resume any existing partial embeddings without rechunking. Legacy S3 objects remain available for fallback and later cleanup.
