"""Minimal reviewer API and local UI for simulated teaching cases only."""

from pathlib import Path
from typing import Any
from contextlib import asynccontextmanager
import os
import threading
import secrets
from fastapi import Header, Depends
from app.services.workflow_runtime import WorkflowRuntime, WorkflowConflict

from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

from app.schemas.patient_schema import PatientCaseInput, ReviewDecision
from app.tools.external.pubmed_tool import PubMedEvidenceTool
from app.api.reviewer_ui import render_reviewer_ui
from app.services.demo_cases import list_demo_cases
from app.interoperability.fhir_mapper import build_synthetic_bundle
from app.services.knowledge_curation import (
    KnowledgeCandidateCreate, KnowledgeCurationRepository, KnowledgeReviewDecision,
)


class CaseSubmission(BaseModel):
    case: PatientCaseInput


class EvidenceSearchRequest(BaseModel):
    """A generic topic only; never submit a patient narrative to PubMed."""

    topic: str
    limit: int = 5


def _public_state(state: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in state.items() if key != "__interrupt__"}


def create_app(database_path: str | Path | None = None, curation_path: str | Path | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(application):
        stop = threading.Event()
        def consume():
            while not stop.is_set():
                try:
                    job = runtime.work_once()
                except Exception as exc:
                    import logging
                    logging.getLogger(__name__).error("Queue polling failed: %s", type(exc).__name__)
                    job = None
                if job is None:
                    stop.wait(.5)
        worker = None
        if os.getenv("DISCHARGE_QUEUE_EMBEDDED", "true").lower() == "true":
            worker = threading.Thread(target=consume, daemon=True)
            worker.start()
        yield
        stop.set()
        if worker:
            worker.join(timeout=5)

    app = FastAPI(title="Simulated Discharge Planning Agent", version="0.2.0", lifespan=lifespan)
    resolved_database_path = Path(database_path or Path("app/data/discharge_agent.db"))
    runtime = WorkflowRuntime(resolved_database_path)
    app.state.runtime = runtime
    repository = runtime.repository
    curation_repository = KnowledgeCurationRepository(curation_path)

    def authorize(authorization: str | None = Header(default=None)):
        token = os.getenv("REVIEW_API_TOKEN")
        if token and not secrets.compare_digest(authorization or "", "Bearer "+token):
            raise HTTPException(401, "Reviewer API token required")

    @app.exception_handler(WorkflowConflict)
    async def conflict_handler(request, exc):
        from fastapi.responses import JSONResponse
        return JSONResponse(status_code=409, content={"detail": str(exc)})

    @app.get("/", response_class=HTMLResponse)
    def reviewer_ui() -> str:
        return render_reviewer_ui()

    @app.get("/demo-cases")
    def demo_cases() -> list[dict[str, Any]]:
        """Bundled synthetic inputs; running one still requires POST /cases."""
        return list_demo_cases()

    @app.post("/cases")
    def submit_case(submission: CaseSubmission) -> dict[str, Any]:
        return runtime.submit(submission.case.model_dump(mode="json"))

    @app.post("/jobs/cases", status_code=202)
    def enqueue_case(submission: CaseSubmission, idempotency_key: str = Header(...), auth=Depends(authorize)):
        try:
            return public_job(runtime.queue.enqueue("submit", submission.case.model_dump(mode="json"), idempotency_key))
        except ValueError as exc:
            raise HTTPException(409, str(exc))

    def public_job(job):
        return {key: job[key] for key in ("id", "case_id", "kind", "status", "attempts", "result", "error", "created_at", "updated_at")}

    @app.get("/jobs/{job_id}")
    def get_job(job_id: str, auth=Depends(authorize)):
        job = runtime.queue.get(job_id)
        if job is None:
            raise HTTPException(404, "Job not found")
        return public_job(job)

    @app.post("/cases/{case_id}/review-jobs", status_code=202)
    def enqueue_review(case_id: str, decision: ReviewDecision, idempotency_key: str = Header(...), auth=Depends(authorize)):
        if decision.expected_revision is None:
            raise HTTPException(422, "expected_revision is required for queued review")
        if repository.get_case(case_id) is None:
            raise HTTPException(404, "Case not found")
        try:
            return public_job(runtime.queue.enqueue("review", {"decision": decision.model_dump(mode="json"), "expected_revision": decision.expected_revision}, idempotency_key, case_id))
        except ValueError as exc:
            raise HTTPException(409, str(exc))

    @app.get("/observability/summary")
    def metrics(auth=Depends(authorize)):
        return runtime.telemetry.summary()

    @app.get("/observability/runs/{run_id}")
    def spans(run_id: str, auth=Depends(authorize)):
        return runtime.telemetry.spans(run_id)

    @app.get("/evidence/documents")
    def source_documents(auth=Depends(authorize)):
        return runtime.evidence.documents()

    @app.post("/evidence/documents/{evidence_id}/review")
    def review_source(evidence_id: str, decision: KnowledgeReviewDecision, auth=Depends(authorize)):
        try:
            runtime.evidence.review(evidence_id, decision.decision, decision.reviewer_id, decision.review_reason)
            return {"evidence_id": evidence_id, "decision": decision.decision}
        except KeyError:
            raise HTTPException(404, "Evidence not found")
        except ValueError as exc:
            raise HTTPException(409, str(exc))

    @app.get("/cases")
    def list_cases() -> list[dict[str, Any]]:
        return repository.list_cases()

    @app.get("/cases/{case_id}")
    def get_case(case_id: str) -> dict[str, Any]:
        case = repository.get_case(case_id)
        if case is None:
            raise HTTPException(status_code=404, detail="Case not found")
        return case

    @app.get("/cases/{case_id}/fhir-r4-bundle")
    def get_synthetic_fhir_bundle(case_id: str) -> dict[str, Any]:
        case = repository.get_case(case_id)
        if case is None:
            raise HTTPException(status_code=404, detail="Case not found")
        return build_synthetic_bundle(case["state"]["validated_case"], case["state"])

    def finalized_case_or_error(case_id: str) -> dict[str, Any]:
        case = repository.get_case(case_id)
        if case is None:
            raise HTTPException(status_code=404, detail="Case not found")
        if case["workflow_status"] != "finalized":
            raise HTTPException(
                status_code=409,
                detail="Only a clinician-approved finalized plan can be exported",
            )
        return case

    @app.get("/cases/{case_id}/export/final-plan.json")
    def export_final_plan_json(case_id: str) -> dict[str, Any]:
        """Export only the approved final plan, not a pending draft."""
        case = finalized_case_or_error(case_id)
        return case["state"]["final_discharge_plan"]

    @app.get("/cases/{case_id}/export/fhir-r4-bundle.json")
    def export_final_plan_fhir_bundle(case_id: str) -> dict[str, Any]:
        """Export a synthetic FHIR R4-shaped bundle after approval only."""
        case = finalized_case_or_error(case_id)
        return build_synthetic_bundle(case["state"]["validated_case"], case["state"])

    @app.post("/cases/{case_id}/review")
    def review_case(case_id: str, decision: ReviewDecision, auth=Depends(authorize)) -> dict[str, Any]:
        try:
            return runtime.review(case_id, decision.model_dump(mode="json"), decision.expected_revision)
        except KeyError:
            raise HTTPException(404, "Case not found")

    @app.post("/evidence/literature-search")
    def literature_search(request: EvidenceSearchRequest) -> dict[str, Any]:
        """Retrieve unapproved bibliography candidates for offline curation.

        Results are intentionally not inserted into the runtime RAG knowledge
        base and cannot change a discharge plan until separately reviewed.
        """
        return PubMedEvidenceTool().search_for_curation(request.topic, request.limit)

    @app.get("/knowledge/candidates")
    def list_knowledge_candidates(status: str | None = None) -> list[dict[str, Any]]:
        return curation_repository.list(status)

    @app.post("/knowledge/candidates")
    def submit_knowledge_candidate(candidate: KnowledgeCandidateCreate) -> dict[str, Any]:
        return curation_repository.submit(candidate)

    @app.post("/knowledge/{evidence_id}/review")
    def review_knowledge_candidate(evidence_id: str, decision: KnowledgeReviewDecision) -> dict[str, Any]:
        try:
            reviewed = curation_repository.review(evidence_id, decision)
        except ValueError as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
        if reviewed is None:
            raise HTTPException(status_code=404, detail="Evidence item not found")
        return reviewed

    return app


app = create_app()
