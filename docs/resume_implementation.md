# Resume implementation and reproduction

This is a synthetic teaching and engineering application. Workflow severity is
not a patient clinical-risk score. Final human approval remains mandatory.

## Isolated environment

Run commands from the repository root. The verified Windows environment uses
Python 3.11.15. Runtime and test package versions are captured in
`requirements-lock.txt`; Linux deployment of this new revision has not been
verified. No existing Conda environment needs to be modified.

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m pip check
.\.venv\Scripts\python.exe -m uvicorn app.api.main:app --port 8000
```

Copy `.env.example` only for a new installation. Do not overwrite an existing
`.env` or commit credentials. Offline operation needs no API key. The optional
OpenAI provider requires `OPENAI_API_KEY` and `DISCHARGE_LLM_ENABLED=true`.
The old Conda environment's OpenAI SDK was incompatible with its LangChain
adapter; use the isolated environment and lock rather than that environment.

## Durable messages and review recovery

The dashboard now enqueues creation and review operations. A SQLite-backed
message queue stores payloads, status, attempts, idempotency keys and renewable
leases. This is a real durable queue implementation, not Redis, Celery or a
claim of exactly-once transport. The default embedded consumer allows a single
web-service demonstration without another paid service. For a separate process:

```powershell
$env:DISCHARGE_QUEUE_EMBEDDED='false'
.\.venv\Scripts\python.exe -m uvicorn app.api.main:app --port 8000
# In a second terminal, use the same database path:
.\.venv\Scripts\python.exe -m app.worker --database app/data/discharge_agent.db
```

The standalone worker can also use `--once`. It claims messages atomically and
renews the lease while working. If a process crashes, a later worker can reclaim
an expired lease, up to three attempts. An application exception marks a job
failed rather than blindly retrying a validation conflict.

* `POST /jobs/cases`: case submission, requires `Idempotency-Key`, returns 202.
* `GET /jobs/{id}`: persisted state/result; available after process recreation.
* `POST /cases/{id}/review-jobs`: requires an idempotency key and
  `expected_revision` in the review JSON.
* Existing synchronous case and review endpoints remain for API compatibility.

The browser stores only the pending job ID and submission fingerprint/key in
session storage; it reconnects after a reload. Same-key/different-payload enqueue
is rejected. Review receipts keyed by case/revision prevent duplicate decisions
from re-running finalization. Conflicting decisions and stale revisions return
409. Checkpoint recovery reconciles a graph result committed before the public
case snapshot was written. It is not restoration of a sleeping Python process.

An OS file lock plus an in-process lock serializes graph writes across direct
requests and worker processes. This deliberately retains SQLite's single-writer
architecture. It is not a horizontally scalable worker cluster. Queue records,
checkpoints and snapshots all require durable disk to survive container loss;
Render's existing ephemeral demo deployment does not provide that guarantee.

## Evidence lifecycle and local-first retrieval

Public lookup first reads a fresh medication snapshot from `EvidenceStore`.
On a miss it calls the existing read-only RxNorm/DailyMed/openFDA adapters.
Failures are not saved as successful reusable snapshots. The original API cache
remains a transport cache; refreshing from an old cached response cannot extend
the original retrieval freshness indefinitely.

openFDA fields are persisted as immutable, content-hashed 1,000-character
chunks. Metadata records label ID, source field offset/hash, retrieval time and
product applicability scope. New versions require review and superseded versions
are retired. Expired and unapproved documents are excluded from RAG.

* `GET /evidence/documents`: candidate and approved source snapshots.
* `POST /evidence/documents/{id}/review`: typed approve/retire/reject decision,
  reviewer identity and reason. Expired content must be refreshed before approval.

Only approved, fresh chunks enter local retrieval along with the curated local
corpus. Retrieved snippets include content hashes. A no-match query returns no
evidence instead of silently returning generic guidance. Retrieval remains
lexical; no vector database or embedding-quality improvement is claimed.
Drug ingredient matches and label candidates are not verified product selection.
The reviewer must check formulation, combination ingredients and applicability.

## Evidence Post Hook

The provider returns claim-indexed exact quotes, source IDs and source hashes.
`verify_claims` runs after generation and after reviewer editing. It verifies
that a quote can be found in the persisted retrieved text with the expected
hash, and records start/end offsets and version. Exports carry these anchors,
warnings, review policy/revision and acknowledged findings.

Exact reproduction is labelled `extractive`. A valid quotation attached to a
paraphrase is labelled `requires_semantic_review`: text presence alone is not
semantic entailment or clinical applicability. Missing or tampered anchors and
unconfirmed support produce reviewer findings. Unsupported dose/frequency and
other existing high-severity checks still stop the workflow.

Offline drafting now copies approved evidence text and produces real anchors,
rather than assigning generic citations to unrelated fixed sentences. This is
an intentionally conservative baseline, not evidence of model generation quality.

## Versioned review policy

Operational scores are explicit developer-authored weights: a high-severity
finding scores 100, a warning scores 40, no findings score 0. Configurable
`REVIEW_ENHANCED_THRESHOLD` (default 30) and `REVIEW_STOP_THRESHOLD` (default 80)
select standard/enhanced/stop lanes. Invalid thresholds fail closed. A hard
high-severity finding cannot be downgraded by configuration.

All final plans require approval. Warnings require explicit
`acknowledged_findings` before API approval. Edits create a new review revision
and rerun evidence/safety checks. The dashboard refuses approval of unapplied
edits. Existing legacy drafts without the new review policy must be resubmitted.
These thresholds are not learned/calibrated clinical risk estimates, and no
review-time saving is established without an actual user study.

## Observability and optional LangSmith

Local spans are always available for instrumented API/worker execution:

* `GET /observability/summary`: per-operation counts, errors, P50/P95 durations,
  tool outcomes, cache hits, tokens, missing-usage counts and estimated costs.
* `GET /observability/runs/{run_id}`: workflow/node/tool/hook span hierarchy.
  Queued jobs use the job ID as the run ID.

OpenAI raw usage metadata is captured before structured parsing errors are
handled. Provider retries are disabled; one failed call falls back to an
extractive draft. Missing usage and price data are unknown, not zero. To estimate
cost, explicitly set `LLM_INPUT_USD_PER_MILLION`,
`LLM_OUTPUT_USD_PER_MILLION` and `LLM_PRICE_VERSION`. These are configured prices,
not a current-price lookup or billing reconciliation.

Optional LangSmith export uses the installed SDK's trace contexts. Set
`LANGSMITH_TRACING=true`, `LANGSMITH_API_KEY` and `LANGSMITH_PROJECT`, then restart
the application/worker. Manual span export includes metadata and usage, not raw
case inputs. Automatic graph and model tracing is suppressed inside manual spans
to prevent full case state or prompts from entering a second tracing channel.
Manual child spans explicitly enable export while preserving their parent.

Cloud delivery was verified on 2026-12-01 using the local queued API and the first
bundled synthetic case. The workflow reached `awaiting_review` using
`openai_structured:gpt-4.1-mini`. LangSmith readback confirmed all 15 local spans,
1,145 input tokens, 361 output tokens, a 6.77-second workflow and zero cloud span
errors. Every cloud input was empty and outputs contained only status and usage;
no automatic LangGraph trace was present. This is a single smoke check, not a
latency or accuracy benchmark. See `output/evaluation/langsmith-verification.json`
for the run URL and readback evidence. All 51 tests passed, including a real-SDK
regression test that ensures automatic callbacks cannot upload case payloads.
The configured credentials remain in the ignored local `.env`; Render has not
been configured with these credentials by this verification.

`REVIEW_API_TOKEN` optionally protects review, queue, source-review and metrics
operations using a bearer token. This is a shared demonstration token, not
verified clinician identity, complete RBAC or private patient-data hosting.

## Evaluation

```powershell
$env:DISCHARGE_LLM_ENABLED='false'
$env:EXTERNAL_EVIDENCE_ENABLED='false'
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe -m app.evaluation.benchmark --output output/evaluation/offline.json
node tests/test_demo_case_ui.cjs
```

The benchmark reports explicit numerators/denominators, configuration, source
digest and dependency-lock digest. It separates workflow correctness from final
plan completion: a correct escalation is not a completed approved plan.

It also reports fixture-specific detection/false-positive results, extractive
text support, independent anchor tampering cases, tool outcomes and a separate
mock-cache experiment. The seven supplied cases are developer-authored synthetic
fixtures, not a held-out clinical benchmark. Offline extractive support is true
by construction and must not be advertised as LLM semantic accuracy.

`--live` uses configured providers and can consume API credits. Live measurements
must be labelled separately. LangSmith is optional and cost pricing is explicit.
No accuracy, cost saving, workload benefit or clinical safety number is invented.

## Scope of this revision

The implementation closes the resume's engineering gaps in source reuse,
Post Hook anchors, threshold configuration, durable queued review, tracing and
repeatable metrics. It does not implement autonomous ReAct, multi-agent reasoning,
clinical discharge decisions, production authentication or a high-QPS cluster.
Publishing the source to GitHub does not deploy the historical Render demo.
Render deployment and persistent-storage configuration need separate verification;
the running historical demo must not be described as this release until updated.
