import json
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from app.api.main import create_app
from app.services.evidence_guard import digest, verify_claims
from app.services.evidence_store import EvidenceStore
from app.services.observability import Telemetry, span, record_usage
from app.services.review_policy import review_policy
from app.services.workflow_runtime import WorkflowRuntime, WorkflowConflict
from app.persistence.job_queue import JobQueue
from app.tools.retrieval_tool import RetrievalTool
from app.tools.external.medication_evidence_tool import PublicMedicationEvidenceTool
from app.tools.external.rxnorm_tool import RxNormTool
from app.tools.external.dailymed_tool import DailyMedLabelTool
from app.tools.external.openfda_tool import OpenFdaDrugLabelTool
from tests.test_end_to_end import complete_case
from tests.test_external_tools import fake_drug_fetcher


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setenv("DISCHARGE_LLM_ENABLED", "false")
    monkeypatch.setenv("EXTERNAL_EVIDENCE_ENABLED", "false")
    monkeypatch.setenv("LANGSMITH_TRACING", "false")
    monkeypatch.delenv("REVIEW_API_TOKEN", raising=False)


def make_runtime(tmp_path):
    return WorkflowRuntime(tmp_path / "runtime.db")


def approve(result):
    return {"decision": "approve", "reviewer_id": "synthetic-reviewer", "expected_revision": result["state"]["draft_revision"], "acknowledged_findings": result["state"]["review_policy"]["requires_confirmation"]}


def test_quote_anchor_does_not_confuse_presence_with_semantic_support():
    doc = {"evidence_id": "source", "content": "Follow the documented plan.", "version": "v1"}
    instructions = {"care_instructions": ["Follow the documented plan."], "care_instruction_evidence": [["source"]], "citations": [{"claim_type": "care", "claim_index": 0, "evidence_id": "source", "source_hash": digest(doc["content"]), "quote": doc["content"]}]}
    result = verify_claims(instructions, [doc])
    assert not result["findings"]
    anchor = result["anchors"][0]
    assert doc["content"][anchor["start"]:anchor["end"]] == anchor["quote"]
    instructions["care_instructions"] = ["This medicine is safe for everyone."]
    assert verify_claims(instructions, [doc])["findings"][0]["code"] == "claim_support_unconfirmed"
    instructions["citations"][0]["source_hash"] = "old-version"
    assert verify_claims(instructions, [doc])["findings"][0]["code"] == "citation_anchor_missing"


def test_unrelated_retrieval_has_no_generic_fallback():
    assert RetrievalTool().retrieve("zzyyxx_unrelated_123") == []


def test_document_versions_require_new_review_and_expire(tmp_path):
    store = EvidenceStore(tmp_path / "evidence.db")
    first = store.put_document("drug-warning", "Original reviewed wording.", "https://example.org/source", {"keywords": ["example"]})
    assert not store.documents(True)
    store.review(first, "approve", "reviewer", "Teaching content checked")
    assert store.documents(True)[0]["evidence_id"] == first
    second = store.put_document("drug-warning", "Changed source wording.", "https://example.org/source", {"keywords": ["example"]})
    assert first != second and not store.documents(True)
    store.review(second, "approve", "reviewer", "New version checked")
    with store.connect() as db:
        db.execute("UPDATE evidence_documents SET expires_at='2000-01-01' WHERE evidence_id=?", (second,))
    assert not store.documents(True)
    with pytest.raises(ValueError, match="expired"):
        store.review(second, "approve", "reviewer", "Cannot approve stale source")


def test_public_evidence_local_first_refresh_and_approved_rag(tmp_path):
    calls = []
    def fetch(url, params):
        calls.append(url)
        return fake_drug_fetcher(url, params)
    store_path = tmp_path / "evidence.db"
    tool = PublicMedicationEvidenceTool(cache_path=tmp_path / "api.db", evidence_path=store_path,
        rxnorm=RxNormTool(fetcher=fetch), dailymed=DailyMedLabelTool(fetcher=fetch), openfda=OpenFdaDrugLabelTool(fetcher=fetch))
    first = tool.enrich([{"name": "Amlodipine"}])
    second = tool.enrich([{"name": "Amlodipine"}])
    assert len(calls) == 3
    assert second["external_drug_evidence"][0]["evidence_cache"] == "hit"
    evidence_id = first["external_drug_evidence"][0]["document_ids"][0]
    store = EvidenceStore(store_path)
    assert evidence_id not in {d["evidence_id"] for d in RetrievalTool(evidence_path=store_path).retrieve("Amlodipine warning")}
    store.review(evidence_id, "approve", "reviewer", "Synthetic warning checked")
    assert evidence_id in {d["evidence_id"] for d in RetrievalTool(evidence_path=store_path).retrieve("Synthetic label warning")}
    with store.connect() as db:
        db.execute("UPDATE drug_snapshots SET expires_at='2000-01-01'")
    tool.enrich([{"name": "Amlodipine"}])
    assert len(calls) == 6


def test_spans_tokens_missing_usage_and_price_version(tmp_path, monkeypatch):
    metrics = Telemetry(tmp_path / "metrics.db")
    monkeypatch.setenv("LLM_INPUT_USD_PER_MILLION", "1")
    monkeypatch.setenv("LLM_OUTPUT_USD_PER_MILLION", "2")
    monkeypatch.setenv("LLM_PRICE_VERSION", "synthetic-test-price")
    with metrics.run("one"):
        with span("model", "llm") as attrs:
            record_usage(attrs, {"input_tokens": 100, "output_tokens": 50})
        with span("model", "llm") as attrs:
            record_usage(attrs, None)
    summary = metrics.summary()["model"]
    assert summary["input_tokens"] == 100 and summary["output_tokens"] == 50
    assert summary["estimated_cost_usd"] is None
    assert summary["known_cost_subtotal_usd"] == pytest.approx(.0002)
    assert summary["usage_missing"] == summary["cost_unknown"] == 1
    assert all(row["parent_id"] for row in metrics.spans("one") if row["name"] == "model")


def test_optional_langsmith_export_uses_redacted_inputs(tmp_path, monkeypatch):
    from contextlib import contextmanager
    import langsmith
    exports = []
    class Run:
        def end(self, **kwargs):
            exports.append(kwargs)
    @contextmanager
    def fake_trace(name, **kwargs):
        assert kwargs["inputs"] == {}
        yield Run()
    monkeypatch.setattr(langsmith, "trace", fake_trace)
    monkeypatch.setenv("LANGSMITH_TRACING", "true")
    monkeypatch.setenv("LANGSMITH_API_KEY", "synthetic-test-key")
    with Telemetry(tmp_path / "trace.db").run("test-run"):
        with span("model", "llm") as attrs:
            record_usage(attrs, {"input_tokens": 4, "output_tokens": 2})
    assert any(x["outputs"]["usage_metadata"] == {"input_tokens": 4, "output_tokens": 2, "total_tokens": 6} for x in exports)


def test_cloud_spans_suppress_automatic_case_payload_tracing(tmp_path, monkeypatch):
    from langchain_core.runnables import RunnableLambda
    from langsmith import Client, run_trees
    starts, updates = [], []
    client = Client(api_key="synthetic-key", auto_batch_tracing=False)
    monkeypatch.setattr(Client, "create_run", lambda self, **kwargs: starts.append(kwargs))
    monkeypatch.setattr(Client, "update_run", lambda self, *args, **kwargs: updates.append(kwargs))
    monkeypatch.setattr(run_trees, "get_cached_client", lambda **kwargs: client)
    monkeypatch.setenv("LANGSMITH_TRACING", "true")
    monkeypatch.setenv("LANGSMITH_API_KEY", "synthetic-key")
    marker = "private-case-payload-must-stay-local"
    echo = RunnableLambda(lambda payload: {"echo": payload})
    with Telemetry(tmp_path / "private-trace.db").run("privacy-regression"):
        assert echo.invoke({"case": marker}) == {"echo": {"case": marker}}
        with span("safe.tool", "tool"):
            echo.invoke({"case": marker})
    assert {run["name"] for run in starts} == {"workflow", "safe.tool"}
    assert all(run["inputs"] == {} for run in starts)
    assert marker not in json.dumps([starts, updates], default=str)
    assert next(run for run in starts if run["name"] == "safe.tool")["parent_run_id"]


def test_hard_stops_cannot_be_lowered_by_policy_configuration(monkeypatch):
    monkeypatch.setenv("REVIEW_ENHANCED_THRESHOLD", "50")
    monkeypatch.setenv("REVIEW_STOP_THRESHOLD", "100")
    assert review_policy([{"code": "conflict", "severity": "high"}])["lane"] == "stop"
    monkeypatch.setenv("REVIEW_ENHANCED_THRESHOLD", "100")
    with pytest.raises(ValueError):
        review_policy([])


def test_warning_approval_requires_confirmation_and_revision(tmp_path):
    runtime = make_runtime(tmp_path)
    result = runtime.submit(complete_case())
    decision = approve(result)
    with pytest.raises(WorkflowConflict, match="Confirm"):
        runtime.review(result["case_id"], {**decision, "acknowledged_findings": []}, 1)
    with pytest.raises(WorkflowConflict, match="revision"):
        runtime.review(result["case_id"], decision, 99)
    final = runtime.review(result["case_id"], decision, 1)
    assert final["workflow_status"] == "finalized"
    assert runtime.review(result["case_id"], decision, 1) == final


def test_concurrent_conflicting_decisions_only_apply_once(tmp_path):
    first = make_runtime(tmp_path)
    result = first.submit(complete_case())
    second = make_runtime(tmp_path)
    decisions = [approve(result), {**approve(result), "decision": "reject"}]
    def review(pair):
        runtime, payload = pair
        try:
            return runtime.review(result["case_id"], payload, 1)["workflow_status"]
        except WorkflowConflict:
            return "conflict"
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(review, zip([first, second], decisions)))
    assert results.count("conflict") == 1
    assert set(results) <= {"finalized", "rejected", "conflict"}


def test_queue_idempotency_expired_lease_and_stale_worker(tmp_path):
    queue = JobQueue(tmp_path / "jobs.db")
    job = queue.enqueue("submit", {"value": 1}, "request-key")
    assert queue.enqueue("submit", {"value": 1}, "request-key")["id"] == job["id"]
    with pytest.raises(ValueError):
        queue.enqueue("submit", {"value": 2}, "request-key")
    first = queue.claim(.01)
    time.sleep(.02)
    second = queue.claim(60)
    with pytest.raises(RuntimeError, match="lease"):
        queue.finish(first["id"], first["lease_owner"], result={})
    queue.finish(second["id"], second["lease_owner"], result={"done": True})
    assert queue.get(job["id"])["attempts"] == 2


def test_submit_recovers_checkpoint_without_duplicate_generation(tmp_path, monkeypatch):
    runtime = make_runtime(tmp_path)
    job = runtime.queue.enqueue("submit", complete_case(), "submit-crash")
    runtime.queue.claim(.01)
    original = runtime.repository.save_state
    monkeypatch.setattr(runtime.repository, "save_state", lambda *a: (_ for _ in ()).throw(RuntimeError("injected snapshot crash")))
    with pytest.raises(RuntimeError):
        runtime.submit(job["payload"], job["case_id"])
    monkeypatch.setattr(runtime.repository, "save_state", original)
    time.sleep(.02)
    recovered = runtime.work_once()
    assert recovered["status"] == "succeeded"
    events = recovered["result"]["state"]["audit_log"]
    assert sum(e["node"] == "generate_discharge_instructions" for e in events) == 1


def test_review_recovers_after_checkpoint_before_snapshot(tmp_path, monkeypatch):
    runtime = make_runtime(tmp_path)
    result = runtime.submit(complete_case())
    original = runtime.repository.save_state
    monkeypatch.setattr(runtime.repository, "save_state", lambda *a: (_ for _ in ()).throw(RuntimeError("injected snapshot crash")))
    with pytest.raises(RuntimeError):
        runtime.review(result["case_id"], approve(result), 1)
    monkeypatch.setattr(runtime.repository, "save_state", original)
    restored = make_runtime(tmp_path).review(result["case_id"], approve(result), 1)
    assert restored["workflow_status"] == "finalized"
    assert sum(e["node"] == "finalize_discharge_plan" for e in restored["state"]["audit_log"]) == 1


def test_queue_http_worker_restart_and_observability(tmp_path):
    db = tmp_path / "api.db"
    app = create_app(db, tmp_path / "curated.json")
    client = TestClient(app)
    queued = client.post("/jobs/cases", headers={"Idempotency-Key": "case"}, json={"case": complete_case()})
    assert queued.status_code == 202
    job = queued.json()
    assert client.get("/cases").json() == []
    restarted = WorkflowRuntime(db)
    done = restarted.work_once()
    assert done["status"] == "succeeded"
    result = done["result"]
    review = client.post(f"/cases/{result['case_id']}/review-jobs", headers={"Idempotency-Key": "approve"}, json=approve(result))
    assert review.status_code == 202
    assert WorkflowRuntime(db).work_once()["result"]["workflow_status"] == "finalized"
    assert client.get(f"/jobs/{job['id']}").json()["status"] == "succeeded"
    assert "node.safety_check" in client.get("/observability/summary").json()
    assert len(client.get(f"/observability/runs/{job['id']}").json()) > 5


def test_optional_reviewer_token_protects_mutations(tmp_path, monkeypatch):
    monkeypatch.setenv("REVIEW_API_TOKEN", "synthetic-access-token")
    client = TestClient(create_app(tmp_path / "auth.db", tmp_path / "curated.json"))
    assert client.get("/observability/summary").status_code == 401
    assert client.get("/observability/summary", headers={"Authorization": "Bearer synthetic-access-token"}).status_code == 200


def test_separate_worker_process_resumes_durable_submission(tmp_path):
    import subprocess
    import sys
    runtime = make_runtime(tmp_path)
    job = runtime.queue.enqueue("submit", complete_case(), "separate-worker")
    result = subprocess.run([sys.executable, "-m", "app.worker", "--database", str(runtime.path), "--once"], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    assert runtime.queue.get(job["id"])["status"] == "succeeded"
    assert runtime.repository.get_case(job["case_id"])["workflow_status"] == "awaiting_review"


def test_lease_heartbeat_covers_slow_work(tmp_path, monkeypatch):
    runtime = make_runtime(tmp_path)
    job = runtime.queue.enqueue("submit", complete_case(), "slow-worker")
    original = runtime.submit
    def slow(*args):
        time.sleep(.2)
        return original(*args)
    monkeypatch.setattr(runtime, "submit", slow)
    result = runtime.work_once(lease_seconds=.12)
    assert result["status"] == "succeeded"
    assert runtime.queue.get(job["id"])["attempts"] == 1


def test_export_carries_anchors_and_review_policy(tmp_path):
    app = create_app(tmp_path / "export.db", tmp_path / "curated.json")
    client = TestClient(app)
    result = client.post("/cases", json={"case": complete_case()}).json()
    assert client.post(f"/cases/{result['case_id']}/review", json=approve(result)).status_code == 200
    plan = client.get(f"/cases/{result['case_id']}/export/final-plan.json").json()
    assert plan["evidence_verification"]["anchors"]
    assert plan["review_policy"]["requires_final_approval"] is True
    assert plan["acknowledged_findings"] == result["state"]["review_policy"]["requires_confirmation"]


def test_cached_source_cannot_renew_its_own_freshness(tmp_path):
    store = EvidenceStore(tmp_path / "freshness.db")
    old = "2000-01-01T00:00:00+00:00"
    entry = {"rxnorm": {"status": "matched", "rxcui": "123", "retrieved_at": old}, "dailymed": {"status": "matched", "retrieved_at": old}, "openfda": {"status": "matched", "retrieved_at": old, "label_id": "synthetic", "evidence_excerpts": {"warnings": "Old cached wording."}}}
    result = store.put_drug("Synthetic drug", entry)
    assert store.get_drug("Synthetic drug") is None
    assert all(doc["expired"] for doc in store.documents())
    with pytest.raises(ValueError, match="expired"):
        store.review(result["document_ids"][0], "approve", "reviewer", "Cannot renew stale cache")


def test_tracing_export_failure_does_not_break_workflow(tmp_path, monkeypatch):
    from contextlib import contextmanager
    import langsmith
    @contextmanager
    def broken_trace(*args, **kwargs):
        raise OSError("simulated monitoring outage")
        yield
    monkeypatch.setattr(langsmith, "trace", broken_trace)
    monkeypatch.setenv("LANGSMITH_TRACING", "true")
    monkeypatch.setenv("LANGSMITH_API_KEY", "synthetic-key")
    telemetry = Telemetry(tmp_path / "trace-failure.db")
    with telemetry.run("run"):
        with span("operation") as attrs:
            attrs["done"] = True
    rows = telemetry.spans("run")
    assert any(row["attributes"].get("done") for row in rows)
    assert all(row["attributes"].get("tracing_error_type") == "OSError" for row in rows)
