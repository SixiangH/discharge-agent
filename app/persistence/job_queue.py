"""Durable SQLite message queue with idempotent enqueue and renewable leases."""
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import sqlite3
import time
from uuid import uuid4


class JobQueue:
    def __init__(self, path):
        self.path = str(path)
        with self.connect() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS jobs (
                id TEXT PRIMARY KEY, idempotency_key TEXT UNIQUE, payload_hash TEXT,
                kind TEXT, case_id TEXT, payload TEXT, status TEXT, attempts INTEGER DEFAULT 0,
                lease_until REAL, lease_owner TEXT, result TEXT, error TEXT,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP, updated_at TEXT DEFAULT CURRENT_TIMESTAMP)""")

    @contextmanager
    def connect(self):
        connection = sqlite3.connect(self.path if hasattr(self, "path") else self.database_path, timeout=30)
        connection.row_factory = sqlite3.Row
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def enqueue(self, kind, payload, key, case_id=None):
        if not key or len(key) > 200:
            raise ValueError("Idempotency-Key is required and must be at most 200 characters")
        encoded = json.dumps({"kind": kind, "case_id": case_id, "payload": payload}, sort_keys=True)
        fingerprint = hashlib.sha256(encoded.encode()).hexdigest()
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            old = db.execute("SELECT * FROM jobs WHERE idempotency_key=?", (key,)).fetchone()
            if old:
                if old["payload_hash"] != fingerprint:
                    raise ValueError("Idempotency key already used with different input")
                return self._decode(old)
            job_id = str(uuid4())
            db.execute("INSERT INTO jobs(id,idempotency_key,payload_hash,kind,case_id,payload,status) VALUES (?,?,?,?,?,?,?)", (job_id, key, fingerprint, kind, case_id or str(uuid4()), json.dumps(payload), "queued"))
        return self.get(job_id)

    def get(self, job_id):
        with self.connect() as db:
            row = db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        return self._decode(row) if row else None

    @staticmethod
    def _decode(row):
        item = dict(row)
        for field in ("payload", "result"):
            item[field] = json.loads(item[field]) if item[field] else None
        return item

    def claim(self, lease_seconds=60, max_attempts=3):
        now, owner = time.time(), str(uuid4())
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("UPDATE jobs SET status='failed',error='lease_attempts_exhausted' WHERE status='running' AND lease_until<? AND attempts>=?", (now, max_attempts))
            row = db.execute("SELECT id FROM jobs WHERE (status='queued' OR (status='running' AND lease_until<?)) AND attempts<? ORDER BY created_at,rowid LIMIT 1", (now, max_attempts)).fetchone()
            if not row:
                return None
            db.execute("UPDATE jobs SET status='running',attempts=attempts+1,lease_until=?,lease_owner=?,updated_at=CURRENT_TIMESTAMP WHERE id=?", (now+lease_seconds, owner, row["id"]))
        return self.get(row["id"])

    def renew(self, job_id, owner, seconds=60):
        with self.connect() as db:
            return db.execute("UPDATE jobs SET lease_until=? WHERE id=? AND lease_owner=? AND status='running'", (time.time()+seconds, job_id, owner)).rowcount == 1

    def finish(self, job_id, owner, result=None, error=None):
        with self.connect() as db:
            updated = db.execute("UPDATE jobs SET status=?,result=?,error=?,lease_until=NULL,updated_at=CURRENT_TIMESTAMP WHERE id=? AND lease_owner=? AND status='running'", ("failed" if error else "succeeded", json.dumps(result) if result is not None else None, error, job_id, owner)).rowcount
        if not updated:
            raise RuntimeError("Job lease lost; stale worker cannot commit a result")
