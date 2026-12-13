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
| `qa/planner.py` | Gemini picks tools and writes SQL from the tenant's table catalog; repairs failed SQL once. |
| `qa/sql_guard.py` | Allows only one read-only SELECT on this tenant's tables, always with a LIMIT. |
| `qa/tools.py` | SQL, text-search and image-search tools that return evidence with exact cell citations. |
| `qa/composer.py` | Gemini writes the answer as claims, each tied to evidence ids (sees top images too). |
| `qa/verifier.py` | Deterministic check: citations exist and every number appears in the cited evidence. |
| `qa/service.py` | Facade: plan → tools in parallel → compose → verify (1 retry) → cached cited answer. |
| `qa/prompts.py` | Versioned prompts and JSON schemas. |
| `web/http.py` | Tiny threaded HTTP framework on `http.server` (routing, JSON, limits, request ids). |
| `web/auth.py` | Tenant from API key, API Gateway JWT claims, or a dev header. |
| `web/api.py` | Public API: `/v1/chat`, `/v1/documents`, `/v1/assets`, `/healthz`, chat UI. |
| `web/worker.py` | Pub/Sub push target: ack on success/permanent error, 5xx on transient error so it retries. |
| `web/static/index.html` | Chat UI with numbered citations, SQL shown, cited images inline. |
| `agents/excel_qa/agent.py` | Google ADK agent over the same service, for `adk web` / `adk eval`. |
| `evals/excel_qa/` | ADK golden set + criteria (trajectory, answer match, hallucinations). |
| `infra/setup.sh` | One-shot gcloud provisioning: APIs, buckets, IAM, BigQuery, Cloud Run, Pub/Sub + DLQ. |
| `infra/gateway/openapi.yaml` | API Gateway config that validates JWTs and forwards tenant claims. |
| `infra/bigquery_vector_indexes.sql` | Optional IVF vector indexes for large tenants. |
| `cloudbuild.yaml` | CI/CD: tests → build → push → deploy worker and API. |
| `Dockerfile` | One non-root image; `SERVICE=api` or `SERVICE=worker`. |
| `scripts/make_sample_workbook.py` | Generates a demo workbook (numbers, dates, long text, merged title, images) with stdlib. |
| `tests/` | `unittest` suite: reader, layout, pipeline, SQL guard, verifier, Q&A flow, API, auth, events. |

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

## Data pipeline (one line per stage)

1. **Validate**: accept only `.xlsx`/`.xlsm`.
2. **Idempotency**: id = hash(tenant + file bytes); already READY → skip; else mark PROCESSING.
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

## Scale

On "100 billion users": the world population is about 8.3 billion in 2026 (UN World Population Prospects 2024, medium variant), and 10 billion isn't projected until around 2058–2060. So 100 billion is a stress target, not a real user count. What the design does guarantee is **no shared bottleneck in our code**:

- **Stateless services:** API and worker are stateless Cloud Run services that autoscale horizontally (set `--max-instances`, request quota raises per region, and deploy multi-region behind a global load balancer).
- **Decoupled ingestion:** Pub/Sub absorbs upload spikes, retries with backoff, and dead-letters bad files.
- **Tenant isolation:** per-tenant BigQuery datasets for sheet tables; shared tables clustered by `tenant_id`; tenant comes from a verified JWT, never from the request body.
- **Bounded costs:** every query has `maximum_bytes_billed`; answers and catalogs are cached; vector indexes keep search sub-linear for large tenants.
- **Real limits are external:** Vertex AI Gemini QPM/TPM quotas, BigQuery concurrent query slots, and money. Raise quotas, use Provisioned Throughput for Gemini, and BigQuery reservations at high volume.
- **Known next steps at very high volume:** move the manifest to Firestore/Spanner for faster status checks; add a shared cache (Memorystore) across instances; serve hot tenants' vectors from Vertex AI Vector Search.

## Run locally (no cloud)

```bash
python3 scripts/make_sample_workbook.py
python3 -m unittest discover -s tests          # 24 tests, offline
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
