# ParadeDB Infrastructure & PostgreSQL Logical Replication

This document captures the manually configured **ParadeDB** BM25 search replica and its **PostgreSQL logical replication** link from **Supabase PostgreSQL** (`public.document_chunks`) for MedVigil's Stage 3 hybrid retrieval pipeline.

> [!IMPORTANT]
> **Current Status:** ParadeDB container initialization, extensions, replica table DDL, BM25 index, Supabase publication, logical replication slot, and ParadeDB subscription were **configured manually** and verified against live instances. Automated provisioning is not yet implemented.

---

## 1. Verified Configuration Summary

The following state was verified directly against the repository files, the running `paradedb` Docker container, and Supabase PostgreSQL:

| Component | Verified Value | Source / Verification |
| --- | --- | --- |
| **Docker Service** | `paradedb/paradedb:latest` (container: `paradedb`) | [docker-compose.yml](../../docker-compose.yml) |
| **Host Port Binding** | `0.0.0.0:5433 -> 5432/tcp` | [docker-compose.yml](../../docker-compose.yml), `docker ps` |
| **Docker Volume** | `paradedb_data:/var/lib/postgresql/` (`external: true`) | [docker-compose.yml](../../docker-compose.yml) |
| **Docker Network** | `ipv6_net` (`enable_ipv6: true`, subnet `fd00:dead:beef::/64`) | [docker-compose.yml](../../docker-compose.yml) |
| **Source Engine (Supabase)** | `PostgreSQL 17.12`, `wal_level = logical` | `SELECT version(); SHOW wal_level;` |
| **Replica Engine (ParadeDB)** | `PostgreSQL 19.0` | `SELECT version();` |
| **Installed Extensions (ParadeDB)** | `pg_search` (`0.28.0`), `vector` (`0.8.7`) | `pg_extension` |
| **Replicated Table** | `public.document_chunks` (`636` rows in sync on both) | `pg_publication_tables`, `pg_subscription_rel` |
| **BM25 Index** | `document_chunks_bm25_idx` (`USING paradedb` on `id, content, section_heading, content_id, page_number`) | `pg_indexes` |
| **Supabase Publication** | `paradedb_pub` (`insert`, `update`, `delete`, `truncate` enabled) | `pg_publication` |
| **Logical Replication Slot** | `paradedb_slot` (`plugin = pgoutput`, `slot_type = logical`, `active = true`, `wal_status = reserved`) | `pg_replication_slots` |
| **ParadeDB Subscription** | `paradedb_sub` (`subenabled = true`, `subslotname = paradedb_slot`, `srsubstate = 'r'`) | `pg_subscription`, `pg_subscription_rel` |

---

## 2. Architecture

```mermaid
flowchart LR
    App["FastAPI + Celery Workers"] -->|"Writes PDFs, Chunks & Embeddings"| Supa[("Supabase PostgreSQL\n(Source of Truth + pgvector)")]
    Supa -->|"Publication: paradedb_pub\nSlot: paradedb_slot (pgoutput)"| LR["PostgreSQL Logical Replication\n(SSL / IPv6 Direct Port 5432)"]
    LR -->|"Subscription: paradedb_sub"| PDB[("ParadeDB Container\n(Read-Only Search Replica\nPort 5433)")]
    PDB -->|"document_chunks_bm25_idx\n(pg_search)"| BM25["Sparse Retrieval\n(Top-20 chunk_id + BM25 score)"]

    Ask["POST /api/v1/ask/search"] --> Dense["Dense Retrieval\nSupabase pgvector <=>\n(Top-20 chunk_id + cosine)"]
    Supa --> Dense
    Ask --> BM25
    Dense --> RRF["Python Reciprocal Rank Fusion\n(RRF, k=60) -> Top-5 IDs"]
    BM25 --> RRF
    RRF -->|"Hydrate Final Top-5\nContent & Metadata"| Supa
    RRF --> Resp["AskMedVigilResponse"]
```

### Design Responsibilities

- **Supabase PostgreSQL is the single source of truth:** All API writes, ingestion jobs (`DocumentContent`, `UploadedDocument`, `DocumentChunk`), and `VECTOR(1536)` embeddings are written only to Supabase.
- **ParadeDB is a read-only search replica from the application's perspective:** Application code (`app/services/retrieval/sparse.py`) never writes to ParadeDB. Only the PostgreSQL logical replication apply worker updates `public.document_chunks` in ParadeDB.
- **Independent Dense & Sparse Candidate Generation + RRF:**
  1. Dense retrieval (`app/services/retrieval/dense.py`) queries Supabase `pgvector` (`<=>`) for the top `20` `(chunk_id, cosine_similarity)` pairs.
  2. Sparse retrieval (`app/services/retrieval/sparse.py`) queries ParadeDB `pg_search` (`content @@@ :query`, `paradedb.score(id)`) for the top `20` `(chunk_id, bm25_score)` pairs.
  3. Python hybrid fusion (`app/services/retrieval/hybrid.py`) ranks both top-20 lists via **Reciprocal Rank Fusion** (`rrf_k = 60`), then hydrates full chunk payloads and `UploadedDocument` attribution from Supabase only for the final top `5` chunk IDs.

---

## 3. Environment Variables & Connection Requirements

Configure these in `.env` or `apps/api/.env` (resolved by `Settings` in [config.py](../../apps/api/app/core/config.py) and [session.py](../../apps/api/app/db/session.py)):

| Variable | Purpose | Default / Example Placeholder |
| --- | --- | --- |
| `DATABASE_URL` | Primary Supabase PostgreSQL connection | `postgresql://postgres:<SUPABASE_DB_PASSWORD>@<SUPABASE_HOST>:5432/postgres` |
| `PARADEDB_DATABASE_URL` | Optional full ParadeDB connection string (overrides `PARADEDB_*` parts) | `postgresql+asyncpg://postgres:<PARADEDB_PASSWORD>@localhost:5433/paradedb` |
| `PARADEDB_SERVER` | ParadeDB hostname | `localhost` |
| `PARADEDB_PORT` | ParadeDB host port mapped in `docker-compose.yml` | `5433` |
| `PARADEDB_USER` | ParadeDB role | `postgres` |
| `PARADEDB_PASSWORD` | ParadeDB password | `<PARADEDB_PASSWORD>` |
| `PARADEDB_DB` | ParadeDB database name | `paradedb` |

### Replication Networking Notes
- **Direct Supabase Host Required:** Logical replication (`CREATE SUBSCRIPTION`) must target Supabase's **direct database endpoint** (`<SUPABASE_DIRECT_HOST>`, port `5432`) with `sslmode=require`, **not** the PgBouncer/Supavisor transaction pooler (`6543`).
- **IPv6 Support (`ipv6_net`):** Supabase direct endpoints are typically IPv6-only unless the IPv4 add-on is enabled. `docker-compose.yml` attaches `paradedb` to a user-defined bridge network (`ipv6_net` with `enable_ipv6: true`) so the container's logical replication worker can reach `<SUPABASE_DIRECT_HOST>:5432`.

---

## 4. Manual Setup Procedure

### A. Starting ParadeDB

1. Create the external Docker volume expected by [docker-compose.yml](../../docker-compose.yml) (one-time per host):

```powershell
docker volume create paradedb_data
```

2. Start the `paradedb` service (alongside `redis`):

```powershell
docker compose up -d paradedb
```

3. Verify the container is running and bound to port `5433`:

```powershell
docker ps --filter "name=paradedb"
```

- **Image:** `paradedb/paradedb:latest`
- **Container name:** `paradedb`
- **Ports:** host `5433` -> container `5432`
- **Persistent storage:** external volume `paradedb_data` mounted at `/var/lib/postgresql/`

---

### B. Initializing ParadeDB

Connect to the ParadeDB instance:

```powershell
docker exec -it paradedb psql -U postgres -d paradedb
```

1. **Enable required extensions:**

```sql
CREATE EXTENSION IF NOT EXISTS vector;
CREATE EXTENSION IF NOT EXISTS pg_search;
```

- `vector` (`0.8.7` observed) is required because `document_chunks.embedding` uses type `vector(1536)`.
- `pg_search` (`0.28.0` observed) provides the `paradedb` BM25 index access method, `@@@` operator, and `paradedb.score(...)`.

2. **Create the `document_chunks` replica table:**

Logical replication requires column names and compatible types matching `public.document_chunks` on Supabase:

```sql
CREATE TABLE public.document_chunks (
    id              character varying NOT NULL,
    chunk_index     integer NOT NULL,
    page_number     integer,
    section_heading character varying,
    content         text NOT NULL,
    token_count     integer NOT NULL,
    metadata_json   json,
    created_at      timestamp with time zone NOT NULL,
    embedding       vector(1536),
    content_id      character varying NOT NULL,
    CONSTRAINT document_chunks_pkey PRIMARY KEY (id),
    CONSTRAINT uq_document_chunks_content_idx UNIQUE (content_id, chunk_index)
);
```

> [!NOTE]
> **Why the foreign key is intentionally omitted:** On Supabase, `document_chunks.content_id` references `document_contents(id)`. Because `document_contents` is **not** replicated to ParadeDB, adding `fk_document_chunks_content_id` in ParadeDB would cause every replicated `INSERT` to fail with a foreign-key violation. Primary key (`id`) and unique `(content_id, chunk_index)` constraints are retained because PostgreSQL logical replication uses replica identity (`PRIMARY KEY`) for `UPDATE` and `DELETE` matching.

3. **Create the BM25 index:**

```sql
CREATE INDEX document_chunks_bm25_idx
    ON public.document_chunks
    USING paradedb (id, content, section_heading, content_id, page_number);
```

- Uses the `pg_search 0.28.0` `USING paradedb` access method across `id` (required key field for `paradedb.score(id)`), `content` (searched via `content @@@ :query`), `section_heading`, `content_id`, and `page_number`.

---

### C. Configuring Logical Replication on Supabase

Run the following on the **Supabase PostgreSQL** source database (`wal_level = logical` must already be enabled, which is standard on Supabase):

1. **Create the publication and include `public.document_chunks`:**

```sql
CREATE PUBLICATION paradedb_pub FOR TABLE public.document_chunks;
```

- A **publication** defines the stream of row changes (`INSERT`, `UPDATE`, `DELETE`, `TRUNCATE`) exposed by the publisher. Scoping it strictly to `public.document_chunks` avoids shipping unnecessary WAL traffic for unrelated tables.

2. **Create the logical replication slot:**

```sql
SELECT pg_create_logical_replication_slot('paradedb_slot', 'pgoutput');
```

- A **logical replication slot** retains WAL segments on Supabase until the subscriber (`paradedb_sub`) confirms they have been flushed (`confirmed_flush_lsn`), preventing missed changes during temporary subscriber restarts.
- `pgoutput` is PostgreSQL's built-in logical decoding output plugin used by native `CREATE SUBSCRIPTION`.

---

### D. Configuring the ParadeDB Subscription

Run on **ParadeDB** (`paradedb` database):

```sql
CREATE SUBSCRIPTION paradedb_sub
CONNECTION 'host=<SUPABASE_DIRECT_HOST> port=5432 dbname=postgres user=<SUPABASE_USER> password=<SUPABASE_DB_PASSWORD> sslmode=require'
PUBLICATION paradedb_pub
WITH (
    slot_name = 'paradedb_slot',
    create_slot = false,
    copy_data = true
);
```

> [!NOTE]
> PostgreSQL catalogs (`pg_subscription`) record `subslotname = 'paradedb_slot'` and `srsubstate = 'r'`, confirming `create_slot = false` was paired with the pre-created `paradedb_slot` and initial snapshot sync completed. Exact original `copy_data` boolean syntax from the manual run cannot be read back retroactively from `pg_subscription` (requires manual confirmation if a non-default option such as a custom sync mode was used).

| Parameter | Meaning in MedVigil Setup |
| --- | --- |
| `CONNECTION '...'` | Libpq connection string from ParadeDB to Supabase's direct host (`5432`) with TLS (`sslmode=require`). |
| `PUBLICATION paradedb_pub` | Subscribes to changes published by `paradedb_pub` (`public.document_chunks`). |
| `slot_name = 'paradedb_slot'` | Binds the subscription to the pre-created Supabase slot `paradedb_slot`. |
| `create_slot = false` | Instructs PostgreSQL **not** to create a new slot because `paradedb_slot` was already created manually on Supabase. |
| `copy_data = true` | Performs an initial table snapshot copy of existing `document_chunks` rows before streaming ongoing WAL changes. |

---

### E. Verification

#### 1. Check Publication & Replication Slot (Run on Supabase)

```sql
-- Publication configuration
SELECT pubname, puballtables, pubinsert, pubupdate, pubdelete, pubtruncate
FROM pg_publication
WHERE pubname = 'paradedb_pub';

-- Published tables
SELECT pubname, schemaname, tablename
FROM pg_publication_tables
WHERE pubname = 'paradedb_pub';

-- Replication slot status
SELECT slot_name, plugin, slot_type, active, restart_lsn, confirmed_flush_lsn, wal_status
FROM pg_replication_slots
WHERE slot_name = 'paradedb_slot';

-- Live streaming & LSN lag
SELECT
    application_name,
    state,
    sync_state,
    sent_lsn,
    write_lsn,
    flush_lsn,
    replay_lsn,
    pg_wal_lsn_diff(sent_lsn, replay_lsn) AS replay_lag_bytes
FROM pg_stat_replication
WHERE application_name = 'paradedb_sub';
```

Expected healthy state: `active = true`, `wal_status = 'reserved'`, `state = 'streaming'`, and `replay_lag_bytes = 0` when idle.

#### 2. Check Subscription & Row Parity (Run on ParadeDB)

```powershell
docker exec paradedb psql -U postgres -d paradedb -c "SELECT subname, subenabled, subslotname, subpublications FROM pg_subscription;" -c "SELECT subname, pid, received_lsn, latest_end_lsn, last_msg_receipt_time FROM pg_stat_subscription;" -c "SELECT srsubid, srrelid::regclass, srsubstate, srsublsn FROM pg_subscription_rel;"
```

Expected healthy state: `subenabled = t`, `pid IS NOT NULL`, `srrelid = document_chunks`, and `srsubstate = 'r'` (`ready`).

Compare row counts on both databases (`636` rows observed on both during inspection):

```sql
SELECT count(*) FROM public.document_chunks;
```

#### 3. BM25 Search Smoke Test (Run on ParadeDB)

Verify `document_chunks_bm25_idx` serves `pg_search` queries (matching the SQL shape used by [sparse.py](../../apps/api/app/services/retrieval/sparse.py)):

```sql
SELECT id, paradedb.score(id) AS bm25_score, left(content, 80) AS preview
FROM public.document_chunks
WHERE content @@@ 'gabapentin hemodialysis'
ORDER BY bm25_score DESC
LIMIT 5;
```

#### 4. End-to-End INSERT / UPDATE / DELETE Propagation Test

This procedure validates live DML propagation end-to-end (note: requires an existing `content_id` from Supabase `document_contents` so Supabase's FK constraint is satisfied):

1. **Insert a synthetic test chunk on Supabase:**

```sql
INSERT INTO public.document_chunks (
    id, content_id, chunk_index, page_number, section_heading,
    content, token_count, metadata_json, created_at
)
SELECT
    '00000000-0000-0000-0000-000000000999',
    id,
    999999,
    1,
    'Replication Test',
    'MedVigil logical replication smoke test token xylophonerepltest',
    10,
    '{"test": true}'::json,
    now()
FROM public.document_contents
LIMIT 1;
```

2. **Confirm `INSERT` arrived and is BM25-indexed in ParadeDB:**

```sql
SELECT id, section_heading, paradedb.score(id) AS bm25_score
FROM public.document_chunks
WHERE content @@@ 'xylophonerepltest';
```

3. **Test `UPDATE` propagation on Supabase and re-check ParadeDB:**

```sql
-- On Supabase
UPDATE public.document_chunks
SET content = 'MedVigil logical replication smoke test token updatedrepltest'
WHERE id = '00000000-0000-0000-0000-000000000999';

-- On ParadeDB
SELECT id, content FROM public.document_chunks
WHERE content @@@ 'updatedrepltest';
```

4. **Test `DELETE` propagation on Supabase and confirm removal in ParadeDB:**

```sql
-- On Supabase
DELETE FROM public.document_chunks
WHERE id = '00000000-0000-0000-0000-000000000999';

-- On ParadeDB (should return 0 rows)
SELECT id FROM public.document_chunks
WHERE id = '00000000-0000-0000-0000-000000000999';
```

*(Manually observed test behavior: an inserted test chunk appeared in ParadeDB and disappeared after deletion from Supabase.)*

---

## 5. Operational Considerations

### Behavior When ParadeDB Is Unavailable
- `POST /api/v1/ask/search` in [ask.py](../../apps/api/app/api/v1/ask.py) opens both `db` and `paradedb` sessions and awaits `search_hybrid_chunks`.
- If the `paradedb` container is stopped or unreachable, `search_hybrid_chunks` catches `SQLAlchemyError` / `OSError` and returns **`HTTP 503`** (`"Chunk retrieval service is temporarily unavailable."`).
- Ingestion, chunking, embedding generation, Stage 1, and Stage 2 are **unaffected** because they write only to Supabase.

### Behavior When Replication Is Interrupted
- While `paradedb` is offline, Supabase retains unacknowledged WAL segments because `paradedb_slot` tracks `confirmed_flush_lsn`.
- **Disk risk on Supabase:** Prolonged disconnection causes WAL buildup on Supabase (`pg_replication_slots.wal_status` moving from `reserved` -> `extended` -> `unreserved` / invalidated if `max_slot_wal_keep_size` is exceeded).
- When ParadeDB returns, the apply worker reconnects automatically and replays missed WAL changes if the slot is still valid.

### Troubleshooting Subscription Failures

| Symptom | Diagnostic Query | Resolution |
| --- | --- | --- |
| Subscription inactive / apply worker missing | `SELECT subname, subenabled FROM pg_subscription;` and `SELECT * FROM pg_stat_subscription;` on ParadeDB; check `docker logs paradedb` | Re-enable with `ALTER SUBSCRIPTION paradedb_sub ENABLE;` or inspect connection/DNS/TLS errors in container logs. |
| Connection timeout / network unreachable to Supabase | `docker logs paradedb` (look for IPv6 route or host resolution errors) | Ensure `ipv6_net` (`enable_ipv6: true`) is attached and `subconninfo` uses Supabase's direct port `5432` with `sslmode=require`. |
| Table sync stuck (`srsubstate != 'r'`) | `SELECT srrelid::regclass, srsubstate FROM pg_subscription_rel;` on ParadeDB | Check for constraint/type mismatches on `document_chunks` (ensure no FK was added in ParadeDB and PK/unique indexes match). |
| Slot invalidated (`wal_status = 'lost'`) | `SELECT slot_name, active, wal_status FROM pg_replication_slots;` on Supabase | Recreate the slot / subscription cleanly (see re-establishment steps below). |
| Query syntax errors on punctuation | Check FastAPI logs from [sparse.py](../../apps/api/app/services/retrieval/sparse.py) | `sanitize_bm25_query()` strips Tantivy operators; verify `document_chunks_bm25_idx` exists and covers `content`. |

### Re-establishing Replication Safely
If schema columns change on Supabase or the slot becomes invalidated:
1. Apply any matching `ALTER TABLE public.document_chunks ...` change on ParadeDB first.
2. If only new columns/tables were added on an active subscription, run:
   ```sql
   ALTER SUBSCRIPTION paradedb_sub REFRESH PUBLICATION;
   ```
3. If the replication slot was lost or data diverged, disable and drop the old subscription on ParadeDB (`ALTER SUBSCRIPTION paradedb_sub DISABLE; DROP SUBSCRIPTION paradedb_sub;`), drop any stale slot on Supabase (`SELECT pg_drop_replication_slot('paradedb_slot');`), `TRUNCATE TABLE public.document_chunks;` on ParadeDB, recreate `paradedb_slot`, and re-run `CREATE SUBSCRIPTION paradedb_sub ... WITH (slot_name = 'paradedb_slot', create_slot = false, copy_data = true);`.

### Eventual Consistency & Why Not to Add an App-Level Sync Worker
- Logical replication is asynchronous (`sync_state = 'async'`). Immediately after `ingest_content_sync` commits new chunks to Supabase, there is typically sub-second to a few seconds of replication lag before those chunks appear in ParadeDB BM25 results.
- **Do not add an application-level sync worker (e.g., Celery dual-write or polling job):** Native PostgreSQL logical replication guarantees WAL-ordered `INSERT`/`UPDATE`/`DELETE` delivery, handles initial snapshots, and avoids split-brain failures, retry races, and dual-write transaction drift between Supabase and ParadeDB.

---

## 6. Discovered Configuration Gaps & Future Improvements

### Manually Completed vs. Pending Automation

| Item | Status | Notes |
| --- | --- | --- |
| `paradedb` Docker service & `ipv6_net` | Configured in [docker-compose.yml](../../docker-compose.yml) | External volume `paradedb_data` still requires manual `docker volume create`. |
| Extensions, `document_chunks` DDL & `document_chunks_bm25_idx` | **Manual** | Executed via `psql`; no SQL init script in `docker-entrypoint-initdb.d/` yet. |
| Supabase `paradedb_pub` & `paradedb_slot` | **Manual** | Executed on Supabase; not managed by Alembic migrations or setup scripts. |
| ParadeDB `paradedb_sub` subscription | **Manual** | Contains environment-specific direct host & credentials; not scripted. |
| Application hybrid retrieval (`dense` + `sparse` + RRF) | **Implemented** | Wired in [ask.py](../../apps/api/app/api/v1/ask.py) and [hybrid.py](../../apps/api/app/services/retrieval/hybrid.py). |

### Configuration Gaps Observed During Inspection
1. **Hard-coded password in `docker-compose.yml`:** `docker-compose.yml` defines a literal `POSTGRES_PASSWORD` rather than referencing `${PARADEDB_PASSWORD}` from `.env`.
2. **External Docker volume requirement:** `paradedb_data` is declared `external: true`, causing `docker compose up` to fail on a fresh machine unless manually created first.
3. **No `.env` `PARADEDB_*` entries:** `.env` defines `DATABASE_URL`, while ParadeDB settings rely on `Settings` defaults (`localhost:5433/paradedb`) unless `PARADEDB_DATABASE_URL` or `PARADEDB_*` are added explicitly.
4. **No replication health check or monitoring:** Neither `GET /api/v1/health` nor scheduled monitoring currently tracks ParadeDB connectivity or `pg_wal_lsn_diff(sent_lsn, replay_lsn)` lag.

### Planned Improvements (Not Yet Implemented)
- Parameterize `docker-compose.yml` credentials via `.env` (`${PARADEDB_USER}`, `${PARADEDB_PASSWORD}`, `${PARADEDB_DB}`) and consider an optional non-external volume or setup script.
- Add idempotent SQL initialization scripts (`/docker-entrypoint-initdb.d/`) to create `vector`, `pg_search`, `public.document_chunks`, and `document_chunks_bm25_idx` automatically on fresh containers.
- Add an environment-driven bootstrap script (e.g., `scripts/setup_paradedb_replication.py` or `.sql` templates) to provision `paradedb_pub`, `paradedb_slot`, and `paradedb_sub` safely using `.env` variables.
- Add a replication health/lag endpoint or periodic check inspecting `pg_stat_subscription` / `pg_replication_slots` and alerting on `active = false` or rising WAL lag.
