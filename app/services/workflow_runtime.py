"""Shared execution service for direct HTTP and durable queued work."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import sqlite3
import threading
import time
from uuid import uuid4

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.types import Command
from app.graph.workflow import build_graph
from app.persistence.case_repository import CaseRepository
from app.persistence.job_queue import JobQueue
from app.schemas.patient_schema import PatientCaseInput, ReviewDecision
from app.services.observability import Telemetry
from app.services.evidence_store import EvidenceStore


class WorkflowConflict(ValueError):
    pass


_locks = {}
_registry_lock = threading.Lock()


class WorkflowRuntime:
    def __init__(self, path):
        self.path = Path(path).resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with _registry_lock:
            self.lock = _locks.setdefault(str(self.path), threading.RLock())
        self.repository = CaseRepository(self.path)
        self.queue = JobQueue(self.path)
        self.telemetry = Telemetry(self.path.with_suffix(".metrics.db"))
        self.evidence = EvidenceStore(self.path.with_suffix(".evidence.db"))
        with self.exclusive():
            self.connection = sqlite3.connect(self.path, check_same_thread=False, timeout=30)
            self.connection.execute("""CREATE TABLE IF NOT EXISTS review_receipts (
                case_id TEXT, revision INTEGER, decision TEXT, result TEXT,
                PRIMARY KEY(case_id,revision))""")
            self.connection.commit()
            checkpointer = SqliteSaver(self.connection)
            checkpointer.setup()
            self.graph = build_graph(checkpointer, self.evidence.path)

    @contextmanager
    def exclusive(self):
        # One graph writer across HTTP requests AND worker processes. Deliberate
        # single-writer design for SQLite, not a claim of horizontal scalability.
        with self.lock:
            handle = open(str(self.path)+".lock", "a+b")
            handle.seek(0)
            if handle.read(1) == b"":
                handle.write(b"0"); handle.flush()
            handle.seek(0)
            if os.name == "nt":
                import msvcrt
                start = time.monotonic()
                while True:
                    try:
                        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                        break
                    except OSError:
                        if time.monotonic()-start > 120:
                            handle.close()
                            raise TimeoutError("Workflow writer busy")
                        time.sleep(.05)
            else:
                import fcntl
                fcntl.flock(handle, fcntl.LOCK_EX)
            try:
                yield
            finally:
                if os.name == "nt":
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(handle, fcntl.LOCK_UN)
                handle.close()

    @staticmethod
    def config(case_id):
        return {"configurable": {"thread_id": f"case-{case_id}"}}

    def submit(self, payload, case_id=None, run_id=None):
        case_id = case_id or str(uuid4())
        payload = PatientCaseInput.model_validate(payload).model_dump(mode="json")
        with self.exclusive(), self.telemetry.run(run_id or case_id):
            saved = self.repository.get_case(case_id)
            if saved:
                return self.response(saved)
            snapshot = self.graph.get_state(self.config(case_id))
            if snapshot.values:
                # Recover after graph checkpoint committed but public snapshot
                # write failed. Do not restart a completed/paused generation.
                state = snapshot.values if snapshot.values.get("workflow_status") in {"awaiting_review", "escalated", "finalized", "rejected"} else self.graph.invoke(None, self.config(case_id))
            else:
                state = self.graph.invoke({"input_payload": payload}, self.config(case_id))
            self.repository.save_state(case_id, f"case-{case_id}", state)
            return self.response(self.repository.get_case(case_id))

    @staticmethod
    def response(record):
        return {"case_id": record["case_id"], "workflow_status": record["workflow_status"], "review_required": record["workflow_status"] == "awaiting_review", "state": record["state"]}

    def review(self, case_id, payload, expected_revision=None, run_id=None):
        decision = ReviewDecision.model_validate(payload)
        canonical = json.dumps(decision.model_dump(mode="json"), sort_keys=True)
        with self.exclusive(), self.telemetry.run(run_id or case_id+"-review"):
            record = self.repository.get_case(case_id)
            if not record:
                raise KeyError(case_id)
            revision = expected_revision if expected_revision is not None else record["state"].get("draft_revision", 1)
            receipt = self.connection.execute("SELECT decision,result FROM review_receipts WHERE case_id=? AND revision=?", (case_id, revision)).fetchone()
            if receipt:
                if receipt[0] != canonical:
                    raise WorkflowConflict("This draft revision already has a different decision")
                if receipt[1]:
                    return json.loads(receipt[1])
                snapshot = self.graph.get_state(self.config(case_id))
                state = snapshot.values
                if state.get("workflow_status") in {"finalized", "rejected", "escalated"} or state.get("draft_revision", 0) > revision:
                    return self._save_review(case_id, revision, state)
            if record["workflow_status"] != "awaiting_review" or record["state"].get("draft_revision", 1) != revision:
                raise WorkflowConflict("Case is not awaiting this draft revision")
            if "review_policy" not in record["state"]:
                raise WorkflowConflict("Legacy draft must be resubmitted under the current evidence policy")
            required = set(record["state"].get("review_policy", {}).get("requires_confirmation", []))
            if decision.decision == "approve" and not required.issubset(decision.acknowledged_findings):
                raise WorkflowConflict("Confirm all review findings before approval: "+", ".join(sorted(required)))
            self.connection.execute("INSERT OR IGNORE INTO review_receipts(case_id,revision,decision) VALUES (?,?,?)", (case_id, revision, canonical))
            self.connection.commit()
            state = self.graph.invoke(Command(resume=decision.model_dump(mode="json")), self.config(case_id))
            return self._save_review(case_id, revision, state)

    def _save_review(self, case_id, revision, state):
        self.repository.save_state(case_id, f"case-{case_id}", state)
        result = self.response(self.repository.get_case(case_id))
        self.connection.execute("UPDATE review_receipts SET result=? WHERE case_id=? AND revision=?", (json.dumps(result), case_id, revision))
        self.connection.commit()
        return result

    def work_once(self, lease_seconds=60):
        job = self.queue.claim(lease_seconds)
        if not job:
            return None
        stop = threading.Event()
        def heartbeat():
            while not stop.wait(max(.05, lease_seconds/3)):
                if not self.queue.renew(job["id"], job["lease_owner"], lease_seconds):
                    break
        worker = threading.Thread(target=heartbeat, daemon=True)
        worker.start()
        try:
            if job["kind"] == "submit":
                result = self.submit(job["payload"], job["case_id"], job["id"])
            else:
                data = job["payload"]
                result = self.review(job["case_id"], data["decision"], data["expected_revision"], job["id"])
            self.queue.finish(job["id"], job["lease_owner"], result=result)
        except Exception as exc:
            self.queue.finish(job["id"], job["lease_owner"], error=type(exc).__name__)
        finally:
            stop.set(); worker.join(timeout=2)
        return self.queue.get(job["id"])
