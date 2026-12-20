"""Versioned operational thresholds; not a patient clinical risk score."""
import os


def review_policy(findings):
    score = max((100 if f["severity"] == "high" else 40 for f in findings), default=0)
    enhanced = int(os.getenv("REVIEW_ENHANCED_THRESHOLD", "30"))
    stop = int(os.getenv("REVIEW_STOP_THRESHOLD", "80"))
    if not 0 < enhanced < stop <= 100:
        raise ValueError("Review thresholds must satisfy 0 < enhanced < stop <= 100")
    # Hard safety findings can never be bypassed by a threshold configuration.
    lane = "stop" if any(f["severity"] == "high" for f in findings) or score >= stop else "enhanced" if score >= enhanced else "standard"
    return {"policy_version": "workflow-review-v1", "score": score, "enhanced_threshold": enhanced, "stop_threshold": stop, "lane": lane, "requires_final_approval": True, "requires_confirmation": [f["code"] for f in findings if f["severity"] != "high"], "clinical_risk_score": False}
