# Discharge Planning Agent

## Resume-standard engineering revision

The local engineering revision adds a durable SQLite message queue, revisioned
and idempotent review, evidence snapshots with approval/freshness gates, an
original-quote Post Hook, configurable review thresholds, local span/token
metrics, optional LangSmith export, and reproducible evaluation. Start with
[implementation and reproduction](docs/resume_implementation.md).

Use the isolated `.venv` and locked dependencies for this revision. The browser
now submits queued jobs and reconnects after reload. The embedded consumer is
enabled by default; `python -m app.worker` runs the consumer in a separate process.
Final human approval remains required, including the standard review lane.

The historical Render demo below requires a separate deployment to receive this
revision. LangSmith cloud delivery was verified with a synthetic local run;
configure your own credentials to export traces. Local metrics need no account.
The release checks passed 51 pytest items, the dashboard JavaScript check and
all seven expected synthetic workflow paths. See the
[evaluation report](output/evaluation/offline-release-check.json).

This project is a LangGraph-based, simulated discharge-planning prototype. It is
an assistive teaching demonstration, not clinical decision support, and must not
be used with real patient data.

## Project Structure

- `app/graph` - workflow and graph nodes
- `app/tools` - deterministic retrieval and safety tools
- `app/schemas` - Pydantic schemas
- `app/data/knowledge_base` - simulated knowledge data
- `app/data/synthetic_cases` - positive and safety-focused demo cases
- `app/data/demo_cases` - seven bundled presentation inputs, available in the dashboard
- `app/api` - local reviewer API and OpenAPI interface
- `app/persistence` - SQLite case and audit snapshots
- `tests` - test cases

## Quick Start

1. Create a virtual environment
2. Install dependencies:
   ```bash
   pip install -r requirements.txt
   ```
3. Run the demo. It pauses at an explicit human-review checkpoint and resumes
   only with the demo review decision:
   ```bash
   python app/graph/demo.py
   ```

4. Run all synthetic safety cases:
   ```bash
   python -m app.evaluation.run_cases
   ```

5. Start the local reviewer API, then open `http://127.0.0.1:8000/docs`:
   ```bash
   uvicorn app.api.main:app --reload
   ```

   Open `http://127.0.0.1:8000/` for the structured reviewer dashboard. It
   provides case-list/risk filtering, evidence and safety cards, limited draft
   editing, and explicit review actions. Select one of the seven **Built-in demo
   cases** to fill the JSON editor, or upload a local synthetic `.json` case or
   paste JSON. All wait for the same **Create
   draft** confirmation button and use the validated case-submission workflow;
   mixing both inputs is blocked. Medication reminders remain read-only.

## Render demonstration deployment

Live demo: **https://discharge-agent-demo.onrender.com**

API documentation: https://discharge-agent-demo.onrender.com/docs

The repository includes a free Render Blueprint in `render.yaml`, pinned runtime
dependencies in `requirements-render.txt`, and [deployment and presentation
instructions](docs/render_deployment.md). Import the private repository into
Render and deploy the Blueprint. The demo uses one Uvicorn worker and deterministic
drafting by default in a new Blueprint. The current online demo enables
`gpt-4.1-mini` through service-side environment variables; API keys are never
included in the case catalogue. Free-service SQLite data is temporary and is lost on restart,
redeploy, or idle spin-down; open the dashboard before the presentation to warm it up.

For a demonstration from another computer, choose **Built-in demo cases**, inspect
the filled JSON and select **Create draft**. No download or local file is needed.
The catalogue is served read-only at `GET /demo-cases`; loading it makes no model
call and creates no saved case. This revision submits through `POST /jobs/cases`
and the normal safety and human-review gates; `POST /cases` remains available
for synchronous API compatibility. New idempotency keys create new jobs.

## Prototype capabilities

The prototype includes:
- Pydantic-validated simulated cases and structured final output
- a stateful LangGraph workflow with a resumable reviewer interrupt
- transparent local retrieval with evidence metadata
- deterministic checks for medication reconciliation, allergy conflicts,
  duplicate medication entries, missing evidence, and workflow-bypass text
- a deterministic medication reconciliation and reminder tool: it produces
  traceable schedule items only from supplied discharge-order fields, flags
  missing PRN indication/limit, and never calculates a dose or administration time
- high-risk escalation that cannot auto-finalize
- append-only in-memory audit events and positive/negative unit tests
- SQLite persistence for case snapshots and audit events
- a local reviewer dashboard with submit, inspect, evidence, safety, and review controls
- FHIR R4-shaped synthetic Bundle export for MedicationRequest, AllergyIntolerance, and CarePlan mapping drafts
- six versioned simulated guidance documents and three synthetic demo cases

## Optional controlled LLM mode

The default draft generator is deterministic. To opt in to structured OpenAI
generation, copy `.env.example` to `.env`, set `DISCHARGE_LLM_ENABLED=true`,
and provide your own `OPENAI_API_KEY`. The default model is `gpt-4.1-mini`,
with a 500-output-token and 20-second limit. The LLM receives only a minimized
synthetic discharge context and approved local evidence; it may write only care
and warning text. Medication schedules and follow-up tasks always come from
validated input. An API/model/validation failure automatically falls back to the
deterministic generator, and every output still passes grounding, safety checks,
and mandatory human review.

## Optional public external evidence tools

Set `EXTERNAL_EVIDENCE_ENABLED=true` to make the medication workflow perform
real, read-only calls to public **RxNav/RxNorm**, **DailyMed**, and **openFDA**
services. Only the medication name and a confirmed RxCUI are sent externally;
the system never sends patient identifiers, notes, diagnoses, allergies, doses,
or discharge summaries. Results are cached locally in
`app/data/external_evidence_cache.db` and presented as reviewer evidence, not
as prescribing advice. Service failure, ambiguity, or no terminology match
requires reviewer confirmation and never causes a guessed result.

The local API also exposes `POST /evidence/literature-search` for a generic
topic-only PubMed bibliography search. Its results are explicitly unapproved
curation candidates and are never added directly to runtime RAG or discharge
instructions.

## Safety boundary

The system only restates the supplied medication and follow-up plan. It does not
diagnose, prescribe, alter dosages, calculate administration times, modify
records, or infer missing clinical facts. Medication reminders cannot be edited
as free text: they must be regenerated from reconciled source fields. A reviewer
must explicitly approve every finalized plan.

## Project documentation

- [Architecture](docs/architecture.md)
- [Evaluation results](docs/evaluation_results.md)
- [Project report](docs/project_report.md)
- [Prototype governance boundary](docs/governance.md)
- [Knowledge curation workflow](docs/knowledge_curation_workflow.md)
