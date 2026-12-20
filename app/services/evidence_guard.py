"""Post-generation hook: reproducible quote anchors, never clinical validation."""
from hashlib import sha256
from app.services.observability import observed


def digest(text):
    return sha256(text.encode("utf-8")).hexdigest()


@observed("hook.verify_evidence")
def verify_claims(instructions, documents):
    by_id = {item["evidence_id"]: item for item in documents}
    anchors, findings = [], []
    quotes = instructions.get("citations", [])
    for kind, field, mapping in (("care", "care_instructions", "care_instruction_evidence"), ("warning", "warning_notes", "warning_note_evidence")):
        for index, claim in enumerate(instructions.get(field, [])):
            ids = (instructions.get(mapping, []) + [[]]*(index+1))[index]
            refs = [q for q in quotes if q.get("claim_type") == kind and q.get("claim_index") == index]
            valid = []
            for ref in refs:
                doc = by_id.get(ref.get("evidence_id"))
                if not doc or doc["evidence_id"] not in ids:
                    continue
                content, quote = doc.get("content", ""), ref.get("quote", "")
                start = content.find(quote) if quote.strip() else -1
                if start < 0 or ref.get("source_hash") != digest(content):
                    continue
                valid.append({"claim_type": kind, "claim_index": index, "evidence_id": doc["evidence_id"], "version": doc.get("version"), "source_hash": digest(content), "start": start, "end": start+len(quote), "quote": quote, "support_status": "extractive" if claim.strip() == quote.strip() else "requires_semantic_review"})
            anchors.extend(valid)
            if not valid:
                findings.append(finding("citation_anchor_missing", "No valid original-text anchor supports this claim.", kind, index))
            elif not any(x["support_status"] == "extractive" for x in valid):
                findings.append(finding("claim_support_unconfirmed", "Quoted text exists, but paraphrase support requires reviewer confirmation.", kind, index))
    return {"anchors": anchors, "findings": findings, "claims": len(instructions.get("care_instructions", []))+len(instructions.get("warning_notes", [])), "extractive_supported": len({(a["claim_type"], a["claim_index"]) for a in anchors if a["support_status"] == "extractive"})}


def finding(code, message, kind, index):
    return {"code": code, "severity": "warning", "message": message, "affected_field": f"{kind}[{index}]", "required_action": "review", "evidence": []}
