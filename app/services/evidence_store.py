"""Versioned API evidence snapshots, read-through reuse and approval gates."""
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
from uuid import uuid4

from app.services.evidence_guard import digest


class EvidenceStore:
    def __init__(self, path):
        self.path = str(path)
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.executescript("""CREATE TABLE IF NOT EXISTS evidence_documents (
                evidence_id TEXT PRIMARY KEY, logical_id TEXT, version TEXT, content TEXT,
                source_url TEXT, metadata TEXT, approval_status TEXT, expires_at TEXT,
                reviewed_by TEXT, review_reason TEXT);
                CREATE TABLE IF NOT EXISTS drug_snapshots (
                name TEXT PRIMARY KEY, payload TEXT, expires_at TEXT);
                CREATE TABLE IF NOT EXISTS evidence_reviews (
                review_id TEXT PRIMARY KEY, evidence_id TEXT, decision TEXT, reviewer TEXT,
                reason TEXT, created_at TEXT DEFAULT CURRENT_TIMESTAMP);""")

    @contextmanager
    def connect(self):
        connection = sqlite3.connect(self.path if hasattr(self, "path") else self.database_path, timeout=30)
        connection.row_factory = sqlite3.Row
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def get_drug(self, name):
        with self.connect() as db:
            row = db.execute("SELECT payload,expires_at FROM drug_snapshots WHERE name=?", (name.strip().casefold(),)).fetchone()
        if not row or row[1] <= datetime.now(timezone.utc).isoformat():
            return None
        result = json.loads(row[0])
        result["evidence_cache"] = "hit"
        return result

    def put_document(self, logical_id, content, source_url, metadata, ttl_hours=24, expires_at=None):
        version = digest(content)
        evidence_id = f"{logical_id}:{version}"
        expires = expires_at or (datetime.now(timezone.utc)+timedelta(hours=ttl_hours)).isoformat()
        with self.connect() as db:
            # New content gets a new ID and must be reviewed again. Refreshing
            # identical content preserves its decision but extends freshness.
            db.execute("UPDATE evidence_documents SET approval_status='retired' WHERE logical_id=? AND evidence_id<>?", (logical_id, evidence_id))
            db.execute("INSERT INTO evidence_documents VALUES (?,?,?,?,?,?,?,?,?,?) ON CONFLICT(evidence_id) DO UPDATE SET expires_at=excluded.expires_at", (evidence_id, logical_id, version, content, source_url, json.dumps(metadata), "candidate", expires, None, None))
        return evidence_id

    def put_drug(self, name, entry, ttl_hours=24):
        documents = []
        retrieval_times = [datetime.fromisoformat(entry[key]["retrieved_at"]) for key in ("rxnorm", "dailymed", "openfda") if entry.get(key, {}).get("retrieved_at")]
        expires = (min(retrieval_times, default=datetime.now(timezone.utc))+timedelta(hours=ttl_hours)).isoformat()
        rx = entry.get("rxnorm", {})
        fda = entry.get("openfda", {})
        for field, content in fda.get("evidence_excerpts", {}).items():
            # Anchor against the preserved API field, not mutable linked HTML.
            raw = (fda.get("source_record", {}).get(field) or [content])[0]
            prefix = f"openfda-{fda.get('label_id', 'unknown')}-{field}-chunk-"
            field_ids = []
            for offset in range(0, len(raw), 1000):
                field_ids.append(self.put_document(prefix+str(offset//1000), raw[offset:offset+1000], fda.get("source_url", ""), {"medication": name, "title": f"{name}: {field}", "source": "openfda", "label_id": fda.get("label_id"), "effective_time": fda.get("effective_time"), "retrieved_at": fda.get("retrieved_at"), "keywords": [name, field], "field_offset": offset, "source_field_hash": digest(raw), "scope": "Product label candidate; confirm formulation and clinical applicability."}, ttl_hours, expires_at=expires))
            documents.extend(field_ids)
            with self.connect() as db:
                rows = db.execute("SELECT evidence_id FROM evidence_documents WHERE logical_id LIKE ?", (prefix+"%",)).fetchall()
                for row in rows:
                    if row[0] not in field_ids:
                        db.execute("UPDATE evidence_documents SET approval_status='retired' WHERE evidence_id=?", (row[0],))
        result = {**entry, "document_ids": documents, "evidence_cache": "miss"}
        if rx.get("status") == "matched" and all(entry.get(k, {}).get("status") not in {"unavailable", "invalid_query"} for k in ("dailymed", "openfda")):
            with self.connect() as db:
                db.execute("INSERT INTO drug_snapshots VALUES (?,?,?) ON CONFLICT(name) DO UPDATE SET payload=excluded.payload,expires_at=excluded.expires_at", (name.strip().casefold(), json.dumps(result), expires))
        return result

    def documents(self, approved_only=False):
        with self.connect() as db:
            db.row_factory = sqlite3.Row
            rows = db.execute("SELECT * FROM evidence_documents ORDER BY rowid").fetchall()
        result = []
        now = datetime.now(timezone.utc).isoformat()
        for row in rows:
            item = dict(row)
            item.update(json.loads(item.pop("metadata")))
            item["expired"] = item["expires_at"] <= now
            if not approved_only or (item["approval_status"] == "approved" and not item["expired"]):
                result.append(item)
        return result

    def review(self, evidence_id, decision, reviewer, reason):
        if decision not in {"approve", "retire", "reject"} or not reviewer.strip() or not reason.strip():
            raise ValueError("A valid decision, reviewer and reason are required")
        with self.connect() as db:
            row = db.execute("SELECT expires_at FROM evidence_documents WHERE evidence_id=?", (evidence_id,)).fetchone()
            if not row:
                raise KeyError(evidence_id)
            if decision == "approve" and row[0] <= datetime.now(timezone.utc).isoformat():
                raise ValueError("Refresh expired source evidence before approving")
            db.execute("UPDATE evidence_documents SET approval_status=?,reviewed_by=?,review_reason=? WHERE evidence_id=?", ("approved" if decision == "approve" else "retired", reviewer, reason, evidence_id))
            db.execute("INSERT INTO evidence_reviews(review_id,evidence_id,decision,reviewer,reason) VALUES (?,?,?,?,?)", (str(uuid4()), evidence_id, decision, reviewer, reason))
