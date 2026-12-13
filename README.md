# Excel Multimodal Q&A Chatbot with Citations

Ask questions about a client's Excel files (numbers, text and embedded images) and get answers where **every sentence cites the exact file › sheet › cell**. Claims that can't be verified are removed.

**Stack:** Python standard library + Google Cloud only (Cloud Run, Cloud Storage, Pub/Sub, BigQuery, Vertex AI Gemini). The only pip packages are Google's SDKs (`google-genai`, `google-cloud-bigquery`, `google-cloud-storage`, optional `google-adk`).

---

## Architecture

```mermaid
flowchart LR
  subgraph Ingestion pipeline
    U[Upload .xlsx] --> GCS[(GCS raw bucket<br/>tenants/&lt;id&gt;/...)]
    GCS -- OBJECT_FINALIZE --> PS[Pub/Sub topic]
    PS -- push + OIDC --> W[Cloud Run worker]
    PS -. 5 failed attempts .-> DLQ[Dead-letter topic]
    W --> V[Validate] --> I[Idempotency] --> P[Parse<br/>stdlib zip+xml] --> X[Extract<br/>tables / text / images] --> E[Enrich<br/>Gemini captions + embeddings] --> L[Load]
  end
  L --> BQT[(BigQuery<br/>typed sheet tables<br/>per tenant)]
  L --> BQV[(BigQuery<br/>chunks + images<br/>with embeddings)]
  E --> GCSA[(GCS assets)]
  subgraph Q&A
    C[Client] --> GW[API Gateway<br/>JWT → tenant] --> API[Cloud Run API]
    API --> PL[Planner<br/>Gemini writes SQL] --> T{Tools in parallel}
    T --> SQL[Guarded SQL] --> BQT
    T --> TS[Text vector search] --> BQV
    T --> IS[Image vector search] --> BQV
    T --> CO[Composer<br/>claims + evidence ids] --> VE[Verifier<br/>numbers + citations] --> C
  end
```

## Repo map (one line each)

| Path | What it does |
|---|---|
| `src/excelrag/config.py` | Typed, immutable settings read once from env vars. |
| `src/excelrag/container.py` | Composition root: builds and wires every component for the `gcp` or `memory` backend. |
| `src/excelrag/cli.py` | Operator commands: `bootstrap`, `upload`, `backfill`, `ask`. |
| `domain/models.py` | Pure entities: workbook, cells, tables, chunks, images, evidence, citations, answers. |
| `domain/ports.py` | Interfaces (BlobStore, Embedder, LLM, repositories, cache) that business logic depends on. |
| `common/logging.py` | JSON logs with severity, trace and tenant that Cloud Logging understands. |
| `common/resilience.py` | Retry decorator with exponential backoff + jitter for transient errors. |
| `common/cache.py` | Thread-safe LRU cache with TTL. |
| `common/vectors.py` | Cosine similarity for the in-memory backend. |
| `ingestion/xlsx_reader.py` | Stdlib `.xlsx` parser: streams cells, decodes dates, reads merged ranges and image anchors, blocks zip bombs/DTDs. |
| `ingestion/layout.py` | Fills merged cells, finds the real header row, names and types columns. |
| `ingestion/chunker.py` | Splits long text into overlapping, sentence-aware chunks. |
| `ingestion/extractors.py` | One strategy per modality: tables (+catalog), text rows/cells, images with row context. |
| `ingestion/pipeline.py` | Ordered stages + manifest status + observers. |
| `ingestion/events.py` | Turns GCS/Pub/Sub events into documents; the tenant comes from the object path. |
| `adapters/gcp_storage.py` | Cloud Storage implementation of BlobStore. |
| `adapters/gcp_vertex.py` | Gemini 4 (schema-enforced JSON, seed, thinking level), image captioning/OCR, `gemini-embedding-2` embeddings. |
| `adapters/gcp_bigquery.py` | Manifest, per-tenant typed tables, catalog, atomic doc swaps, `VECTOR_SEARCH`. |
| `adapters/memory.py` | SQLite/in-memory implementations + offline fakes for tests and local runs. |
| `adapters/sqlite_tables.py` | Builds per-document SQLite snapshots and merges them into one tenant DB. |
| `adapters/snapshot.py` | Planet-scale table repo: GCS snapshots, in-process SQL, LRU of hot tenants, query time budget. |
| `adapters/gcp_spanner.py` | Spanner control plane: manifest, catalog + snapshot pointers, search metadata, shared answer cache. |
| `adapters/gcp_vector_search.py` | Vertex AI Vector Search with tenant restricts; content fetched from Spanner by id. |
| `qa/planner.py` | Gemini picks tools and writes SQL from the tenant's table catalog; repairs failed SQL once. |
| `qa/sql_guard.py` | Allows only one read-only SELECT on this tenant's tables, always with a LIMIT. |
| `qa/tools.py` | SQL, text-search and image-search tools that return evidence with exact cell citations. |
| `qa/composer.py` | Gemini writes the answer as claims, each tied to evidence ids (sees top images too). |
| `qa/verifier.py` | Deterministic check: citations exist and every number appears in the cited evidence. |
| `qa/service.py` | Facade: plan → tools in parallel → compose → verify (1 retry) → cached cited answer. |
| `qa/prompts.py` | Versioned prompts and JSON schemas. |
| `web/http.py` | Tiny threaded HTTP framework on `http.server` (routing, JSON, limits, request ids). |
| `web/auth.py` | Tenant from a verified JWT, API Gateway claims, an API key, or a dev header; rejects wrong-cell traffic. |
| `web/api.py` | Public API: `/v1/chat`, `/v1/documents`, `/v1/assets`, `/healthz`, chat UI. |
| `web/worker.py` | Pub/Sub push target: ack on success/permanent error, 5xx on transient error so it retries. |
| `web/static/index.html` | Chat UI with numbered citations, SQL shown, cited images inline. |
| `agents/excel_qa/agent.py` | Google ADK agent over the same service, for `adk web` / `adk eval`. |
| `evals/excel_qa/` | ADK golden set + criteria (trajectory, answer match, hallucinations). |
| `infra/setup.sh` | One-shot gcloud provisioning: APIs, buckets, IAM, BigQuery, Cloud Run, Pub/Sub + DLQ. |
| `infra/gateway/openapi.yaml` | API Gateway config that validates JWTs and forwards tenant claims. |
| `infra/bigquery_vector_indexes.sql` | Optional IVF vector indexes for large tenants. |
| `infra/scale/setup_cell.sh` | Provisions one planet-scale cell: Spanner (autoscaling), Vector Search, worker, multi-region API, global LB, Cloud Armor. |
| `infra/scale/vector_search_index.json` | Vector Search index config (768-d, dot product, streaming updates). |
| `cloudbuild.yaml` | CI/CD: tests → build → push → deploy worker and API. |
| `Dockerfile` | One non-root image; `SERVICE=api` or `SERVICE=worker`. |
| `scripts/make_sample_workbook.py` | Generates a demo workbook (numbers, dates, long text, merged title, images) with stdlib. |
| `tests/` | `unittest` suite: reader, layout, pipeline, SQL guard, verifier, Q&A flow, API, auth, events, snapshots, caches. |

## Design patterns (one line each)

| Pattern | Where | Why |
|---|---|---|
| Ports & Adapters (Hexagonal) | `domain/ports.py`, `adapters/` | Business logic never imports a cloud SDK; swap GCP ↔ in-memory. |
| Repository | `TableRepository`, `VectorRepository`, `ManifestRepository` | Storage details stay behind one interface. |
| Adapter | `gcp_vertex.py`, `gcp_storage.py` | Wraps Google SDKs to match our interfaces. |
| Pipeline + Template Method | `ingestion/pipeline.py` | Each stage does one job; the runner handles timing, status and errors. |
| Strategy | `extractors.py`, `qa/tools.py`, `web/auth.py` | Add a modality, tool or auth mode without touching the others. |
| Observer | `PipelineListener` | Logging/metrics hook into stages without coupling. |
| Factory / Composition Root | `container.py` | All wiring in one place; lazy singletons per process. |
| Facade | `qa/service.py` | One `ask()` call hides plan/retrieve/compose/verify. |
| Decorator | `@retry` | Cross-cutting retry policy. |
| Singleton (cached) | `get_settings()`, clients | One client per process, thread-safe. |
| Cell-based architecture | `infra/scale/`, `CELL_ID` | Independent stacks; capacity and failures scale per cell. |
| Immutable snapshot + pointer swap | `snapshot.py`, `SpannerCatalogStore` | Atomic, lock-free updates for readers. |
| Two-tier cache | `TieredCache` | Local speed with a shared hit rate; L2 outages are harmless. |
| Single-flight loading | `SnapshotTableRepository._tenant_db` | One load per tenant per instance, no stampede. |

## Data pipeline (one line per stage)

1. **Validate**: accept only `.xlsx`/`.xlsm`.
2. **Idempotency**: doc id = hash(tenant + file path); same bytes already READY → skip; else mark PROCESSING.
3. **Parse**: stream sheets with `zipfile` + `iterparse`; dates become ISO strings; formulas use cached values.
4. **Extract**: tables with typed columns + `_row`, text chunks per row and long cell, images with anchor cell + row context.
5. **Enrich**: images uploaded to GCS and captioned/OCR'd by Gemini; all text embedded in parallel batches.
6. **Load**: sheet tables loaded with BigQuery load jobs; catalog/chunks/images swapped per document in one transaction.
7. **Status**: manifest row READY/FAILED with per-stage metrics; failures retry via Pub/Sub, then go to the DLQ.

Re-uploading the same file is a no-op. Uploading a changed file replaces that document atomically, so readers never see half a document.

## How accuracy is enforced

- **Numbers come from SQL, not the LLM:** the planner must put every SUM/AVG/COUNT in SQL, which BigQuery executes.
- **SQL guard:** only one read-only SELECT on the caller's tenant tables, with a forced LIMIT and a bytes-billed cap.
- **Evidence ids:** every retrieved fact carries its citation (row lookups cite `B6:E6`, aggregates cite the column range plus the SQL).
- **Structured answer:** Gemini returns schema-enforced JSON claims, each with evidence ids. Gemini 4 ignores temperature, so repeatability comes from the schema, a fixed seed, a set thinking level, and the deterministic verifier below, not from sampling settings.
- **Deterministic verifier:** a claim is dropped if it cites an unknown id or contains a number missing from its cited evidence (display rounding and % allowed). One retry with feedback, then only verified sentences are returned.
- **Honest refusals:** no evidence, or nothing verifiable → `not_found`, never a guess.

## Scale: three backends, one codebase

Pick with `EXCELRAG_BACKEND`. Business logic is identical; only the adapters change.

| Backend | Data plane for SQL | Vectors | Control plane | Use it for |
|---|---|---|---|---|
| `memory` | SQLite in process | in-memory | in-memory | tests, laptop demo |
| `gcp` | BigQuery (per-tenant datasets) | BigQuery `VECTOR_SEARCH` | BigQuery | up to roughly thousands of questions/min; simplest to run |
| `scale` | **SQLite snapshots in every API instance** | **Vertex AI Vector Search** | **Spanner** | very large scale (target: 100 billion users) |

### Planet-scale design (`EXCELRAG_BACKEND=scale`)

```mermaid
flowchart LR
  C[Client<br/>JWT: tenant_id + cell] --> DNS[cell-N.api.example.com]
  DNS --> LB[Global HTTPS LB<br/>+ Cloud Armor rate limit]
  LB --> R1[API us-central1] & R2[API europe-west1] & R3[API asia-south1]
  R1 --> L1[(L1 answer cache<br/>+ hot tenant SQLite DBs<br/>in memory)]
  R1 --> SP[(Spanner<br/>catalog · snapshot pointers ·<br/>shared answer cache · manifest)]
  R1 --> VS[(Vector Search<br/>tenant restricts)]
  R1 --> G[Gemini 4]
  W[Ingestion worker] --> GCS[(GCS<br/>immutable SQLite snapshots)]
  W --> SP
  W --> VS
  GCS -. loaded on first use .-> R1
```

- **No central SQL database in the query path.** One client's Excel data is small (KB–MB). Ingestion writes each document's tables as an immutable SQLite file to GCS. Each API instance loads a client's files once into an in-memory SQLite database (stdlib) and runs queries locally in milliseconds. Read capacity grows linearly with instances.
- **Atomic updates.** A new snapshot is uploaded first, then the Spanner pointer flips in one transaction. Instances notice the new version within about 15 s and reload; queries never see half a file.
- **Spanner is the control plane only:** catalog, snapshot pointers, manifest, search metadata and the shared answer cache. It handles point reads with single-digit-ms latency and autoscales (managed autoscaler, 1k → 100k processing units).
- **Vector Search** gives ANN search with a `tenant_id` restrict on every datapoint and every query. Spanner returns the text by id.
- **Two-tier answer cache.** L1 is in-process. L2 is Spanner, shared by all instances and regions, with expired rows removed automatically by a TTL policy. Repeated questions skip Gemini entirely, and that's where most of the cost saving comes from at this scale.
- **Cells.** Each cell (`infra/scale/setup_cell.sh`) is a fully independent stack: Spanner, Vector Search, buckets, worker, and API in several regions behind one global load balancer. Each client is assigned to one cell, and the `cell` claim in their JWT names it; an API that receives another cell's tenant returns `421`. Adding cells adds capacity linearly, and a failure stays inside one cell.
- **Protection.** Cloud Armor throttles each caller, and every SQL query has a time budget (runaway queries are stopped). Uploads are queued in Pub/Sub with retries and a dead-letter queue. Instances use single-flight loading, so one slow load doesn't stampede GCS.

### Capacity math for 100 billion users (1 question/user/day)

| | Value |
|---|---|
| Average load | ~1.2M questions/s (peak ~3–4M/s) |
| API instances (80 concurrent, ~3 s per question) | ~45k average, ~150k at peak, across cells and regions |
| Cells needed (~10k questions/s each) | ~120 average, ~400 at peak |
| SQL | in-process, so it adds no shared load |
| Spanner per cell | ~3 point reads per question → ~30k reads/s per cell; well within an autoscaled instance |
| Gemini | the real limit. Every cache hit saves 3 calls; the rest need Provisioned Throughput and quota raises |
| Gemini cost with no cache | ~$80B/month at $0.027/question. A 90% cache hit rate brings it to ~$8B |

**Honest limits:** Gemini capacity and cost dominate at this scale, and no code change removes them. Next levers: a "fast path" that answers simple lookups with SQL templates without calling the planner; semantic (near-duplicate) caching; smaller models for planning.

## Run locally (no cloud)

```bash
python3 scripts/make_sample_workbook.py
python3 -m unittest discover -s tests          # 34 tests, offline
```

Local server (in-memory storage, real Gemini for Q&A; needs `gcloud auth application-default login`):

```bash
pip install -r requirements.txt
EXCELRAG_BACKEND=memory AUTH_MODE=none GOOGLE_CLOUD_PROJECT=<your-project> \
LOCAL_SEED_DIR=sample_data PYTHONPATH=src python3 -m excelrag.web.api
# open http://localhost:8080
```

## Deploy to GCP

```bash
PROJECT_ID=<your-project> REGION=us-central1 bash infra/setup.sh
PYTHONPATH=src GOOGLE_CLOUD_PROJECT=<your-project> python3 -m excelrag.cli upload sample_data/retail_demo.xlsx --tenant demo
PYTHONPATH=src GOOGLE_CLOUD_PROJECT=<your-project> python3 -m excelrag.cli ask "Which West order had the highest revenue?" --tenant demo
```

Then deploy API Gateway with `infra/gateway/openapi.yaml`, and connect `cloudbuild.yaml` to the repo for CI/CD.

Planet-scale cell (after the steps above have built the image and service accounts):

```bash
PROJECT_ID=<p> CELL_ID=cell-0 DOMAIN=cell-0.api.example.com JWT_AUDIENCE=<identity-platform-project> \
  bash infra/scale/setup_cell.sh
```

## API

| Method | Path | Body / headers | Returns |
|---|---|---|---|
| POST | `/v1/chat` | `{"question": "..."}` | `status`, `answer`, `claims[]`, `citations{}` |
| POST | `/v1/documents` | raw file, `X-File-Name` | `202 queued` (GCP) or pipeline result (local) |
| GET | `/v1/assets?uri=` | — | cited image (own tenant only) |
| GET | `/healthz` | — | liveness |

Example answer:

```json
{
  "status": "answered",
  "answer": "Trail Runner X brought in 24000.",
  "claims": [{"text": "Trail Runner X brought in 24000.", "evidence_ids": ["T1.1"]}],
  "citations": {"T1.1": {"label": "retail_demo.xlsx › Sales › B6:E6",
                          "detail": "SELECT product, revenue_usd, _row FROM ... WHERE region='West' ..."}}
}
```

## Evals

```bash
adk eval agents/excel_qa evals/excel_qa/golden.test.json --config_file_path evals/excel_qa/test_config.json
```

## Models (Dec 2026)

| Role | Default | Why | Price per 1M tokens (global endpoint) |
|---|---|---|---|
| Planner, composer, image captions | `gemini-4-hydrogen` | Fast, low-cost Gemini 4 tier; JSON schema output; vision | $1.50 in / $7.50 out |
| Harder reasoning (optional) | `gemini-4-neon` | Mid tier between Hydrogen and Carbon | $3 in / $15 out |
| Embeddings | `gemini-embedding-2` | GA multimodal embeddings, MRL down to 768 dims | $0.20 in |

- Vertex endpoint is `global` (`GOOGLE_CLOUD_LOCATION`), because these models are served on `global`/`us`/`eu`, not single regions. Regional endpoints cost about 10% more.
- **Gemini 4 API changes:** temperature/top_p are ignored, and `thinking_budget` / `MINIMAL` thinking return 400. The code uses `LLM_THINKING_LEVEL` (default `LOW`) instead. Thinking tokens bill at the output rate, so keep it LOW unless answers need deeper reasoning.
- **Switching models:** set `LLM_MODEL=gemini-4-neon` (or any newer model). No code change.

## Cost (rough monthly, Gemini 4 Hydrogen)

Assumes about 8k input + 2k output/thinking tokens per question, which is about $0.027 per question.

| | 1k questions | 10k questions | 50k questions |
|---|---|---|---|
| Gemini 4 Hydrogen | ~$27 | ~$270 | ~$1,350 |
| BigQuery (SQL + vector search) | $0 (free tier) | ~$0–15 | ~$60–90 |
| Cloud Run + storage + build/logging | ~$2 | ~$3 | ~$10 |
| **Total** | **~$30** | **~$275–290** | **~$1,420–1,450** |

One-time ingestion of about 50 workbooks with 2,000 images costs about $12 (captions + embeddings). Moving to Neon roughly doubles the Gemini line.

## Known limits

- `.xls` (pre-2007 binary) isn't supported; convert to `.xlsx`.
- One table per sheet: sheets with several separate tables side by side are read as one wide table.
- Native Excel charts aren't images; their source data is still queryable.
- Formulas use the value Excel last saved; files saved without calculated values (rare) show empty cells.
