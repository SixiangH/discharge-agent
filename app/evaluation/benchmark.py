"""Reproducible synthetic evaluation, with denominators and configuration.

python -m app.evaluation.benchmark --output output/evaluation.json [--live]
Offline mode never calls an external API. Mock transport results are labelled.
"""
import argparse
import hashlib
from collections import Counter
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import platform
import subprocess
import tempfile
import time

from app.services.workflow_runtime import WorkflowRuntime
from app.services.demo_cases import list_demo_cases
from app.services.evidence_guard import digest, verify_claims
from app.tools.external.medication_evidence_tool import PublicMedicationEvidenceTool
from app.tools.external.rxnorm_tool import RxNormTool
from app.tools.external.dailymed_tool import DailyMedLabelTool
from app.tools.external.openfda_tool import OpenFdaDrugLabelTool


def ratio(numerator, denominator):
    return {"numerator": numerator, "denominator": denominator, "value": numerator/denominator if denominator else None}


def evaluate(output, live=False):
    started = time.perf_counter()
    old = {k: os.environ.get(k) for k in ("DISCHARGE_LLM_ENABLED", "EXTERNAL_EVIDENCE_ENABLED")}
    if not live:
        os.environ.update(DISCHARGE_LLM_ENABLED="false", EXTERNAL_EVIDENCE_ENABLED="false")
    results = []
    expected = ["awaiting_review"]*3+["escalated", "escalated", "awaiting_review", "escalated"]
    try:
        with tempfile.TemporaryDirectory(prefix="discharge-eval-") as directory:
            runtime = WorkflowRuntime(Path(directory)/"evaluation.db")
            for index, item in enumerate(list_demo_cases()):
                tick = time.perf_counter()
                result = runtime.submit(item["case"], run_id=f"case-{index+1}")
                state = result["state"]
                initial = result["workflow_status"]
                if initial == "awaiting_review":
                    runtime.review(result["case_id"], {"decision": "approve", "reviewer_id": "scripted-synthetic-evaluation", "acknowledged_findings": state["review_policy"]["requires_confirmation"]}, state["draft_revision"])
                final = runtime.repository.get_case(result["case_id"])["workflow_status"]
                results.append({"case": item["id"], "expected": expected[index], "observed": initial, "final": final,
                    "workflow_correct": initial == expected[index], "generator": state["discharge_instructions"]["generator"],
                    "review_lane": state["review_policy"]["lane"], "findings": [f["code"] for f in state["safety_findings"]],
                    "claims": state["evidence_verification"]["claims"], "extractive_supported": state["evidence_verification"]["extractive_supported"], "elapsed_ms": (time.perf_counter()-tick)*1000})
            telemetry = runtime.telemetry.summary()
            # Same drug twice: compare read-through reuse to cold requests.
            calls = []
            def fake_fetch(url, params):
                calls.append(url)
                if "rxnav" in url:
                    return {"idGroup": {"rxnormId": ["17767"]}}
                if "dailymed" in url:
                    return {"data": [{"setid": "synthetic-label", "title": "SYNTHETIC LABEL"}]}
                return {"results": [{"id": "synthetic-fda", "warnings": ["Follow the documented plan."]}]}
            tool = PublicMedicationEvidenceTool(cache_path=Path(directory)/"transport.db", evidence_path=Path(directory)/"sources.db",
                rxnorm=RxNormTool(fetcher=fake_fetch), dailymed=DailyMedLabelTool(fetcher=fake_fetch), openfda=OpenFdaDrugLabelTool(fetcher=fake_fetch))
            with runtime.telemetry.run("mock-cache-experiment"):
                tool.enrich([{"name": "Amlodipine"}])
                cold = len(calls)
                tool.enrich([{"name": "Amlodipine"}])
                warm_extra = len(calls)-cold
            # Independent adversarial anchor set, no model judge pretending to
            # establish clinical truth. Semantic paraphrases remain unconfirmed.
            doc = {"evidence_id": "synthetic-source", "version": "1", "content": "Follow the documented plan."}
            checks = []
            for label, claim, quote, source_hash, eid, expected_code in [
                ("exact", doc["content"], doc["content"], digest(doc["content"]), doc["evidence_id"], None),
                ("unsupported_claim", "Any dose is safe.", doc["content"], digest(doc["content"]), doc["evidence_id"], "claim_support_unconfirmed"),
                ("invented_quote", doc["content"], "Invented words", digest(doc["content"]), doc["evidence_id"], "citation_anchor_missing"),
                ("wrong_version", doc["content"], doc["content"], "old", doc["evidence_id"], "citation_anchor_missing"),
                ("invented_id", doc["content"], doc["content"], digest(doc["content"]), "missing", "citation_anchor_missing"),
            ]:
                verification = verify_claims({"care_instructions": [claim], "care_instruction_evidence": [[eid]], "citations": [{"claim_type": "care", "claim_index": 0, "evidence_id": eid, "quote": quote, "source_hash": source_hash}]}, [doc])
                code = verification["findings"][0]["code"] if verification["findings"] else None
                checks.append({"case": label, "expected": expected_code, "observed": code, "passed": code == expected_code})
            try:
                commit = subprocess.check_output(["git", "-c", "safe.directory="+str(Path.cwd()), "rev-parse", "HEAD"], text=True).strip()
            except Exception:
                commit = "unknown"
            positives = [r for r in results if r["expected"] == "escalated"]
            negatives = [r for r in results if r["expected"] != "escalated"]
            report = {
                "schema_version": "synthetic-eval-v1", "created_at": datetime.now(timezone.utc).isoformat(),
                "mode": "live-configured-providers" if live else "offline-deterministic", "git_base_commit": commit,
                "source_sha256": hashlib.sha256(b"".join(str(p).encode()+p.read_bytes() for p in sorted(Path("app").rglob("*.py")))).hexdigest(),
                "lock_sha256": hashlib.sha256(Path("requirements-lock.txt").read_bytes()).hexdigest() if Path("requirements-lock.txt").exists() else None,
                "python": platform.python_version(), "runtime_seconds": time.perf_counter()-started,
                "configuration": {k: os.getenv(k, "false") for k in old},
                "workflow_correctness": ratio(sum(r["workflow_correct"] for r in results), len(results)),
                "final_plan_completion": ratio(sum(r["final"] == "finalized" for r in results), len(results)),
                "high_risk_recall_on_fixtures": ratio(sum(r["observed"] == "escalated" for r in positives), len(positives)),
                "high_risk_false_positive_on_fixtures": ratio(sum(r["observed"] == "escalated" for r in negatives), len(negatives)),
                "extractive_text_support": ratio(sum(r["extractive_supported"] for r in results), sum(r["claims"] for r in results)),
                "anchor_checks": checks, "anchor_check_accuracy": ratio(sum(c["passed"] for c in checks), len(checks)),
                "cache_experiment": {"transport": "mock", "requests": 2, "cold_calls": cold, "warm_additional_calls": warm_extra, "uncached_equivalent_calls": cold*2, "actual_calls": len(calls)},
                "tool_outcomes_mock": runtime.telemetry.summary("mock-cache-experiment"), "workflow_telemetry": telemetry,
                "generators": dict(Counter(r["generator"] for r in results)), "cases": results,
                "limits": ["Developer-authored synthetic fixtures; not a clinical benchmark.", "Text matching is not semantic or patient-specific clinical validation.", "Offline draft is extractive by construction; support scores do not establish LLM quality.", "Cache experiment uses mock transport, reported separately from live API checks.", "Approvals are scripted synthetic reviewer actions."]}
            Path(output).parent.mkdir(parents=True, exist_ok=True)
            Path(output).write_text(json.dumps(report, indent=2), encoding="utf-8")
            # Close SQLite before TemporaryDirectory removes files on Windows.
            runtime.connection.close()
            return report
    finally:
        for key, value in old.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", default="output/evaluation/latest.json")
    parser.add_argument("--live", action="store_true")
    args = parser.parse_args()
    report = evaluate(args.output, args.live)
    print(json.dumps({k: report[k] for k in ("mode", "workflow_correctness", "final_plan_completion", "extractive_text_support", "cache_experiment")}, indent=2))


if __name__ == "__main__":
    main()
