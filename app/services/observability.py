"""Privacy-minimised local spans and optional LangSmith export."""
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from functools import wraps
import json
import os
from pathlib import Path
import sqlite3
import time
from uuid import uuid4

_runtime = ContextVar("telemetry_runtime", default=None)
_parent = ContextVar("telemetry_parent", default=None)


class Telemetry:
    def __init__(self, path):
        self.path = str(path)
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS spans (
                span_id TEXT PRIMARY KEY, run_id TEXT, parent_id TEXT, name TEXT,
                kind TEXT, duration_ms REAL, status TEXT, attributes TEXT, created_at TEXT DEFAULT CURRENT_TIMESTAMP)""")

    @contextmanager
    def connect(self):
        connection = sqlite3.connect(self.path if hasattr(self, "path") else self.database_path, timeout=30)
        connection.row_factory = sqlite3.Row
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    @contextmanager
    def run(self, run_id):
        from langsmith import tracing_context
        token = _runtime.set((self, run_id))
        try:
            # LangGraph's automatic callbacks include the complete case state.
            # Only the explicitly redacted spans below may export cloud data.
            with tracing_context(enabled=False), span("workflow", "chain"):
                yield
        finally:
            _runtime.reset(token)

    def spans(self, run_id=None):
        with self.connect() as db:
            db.row_factory = sqlite3.Row
            rows = db.execute("SELECT * FROM spans" + (" WHERE run_id=?" if run_id else "") + " ORDER BY created_at,rowid", (run_id,) if run_id else ()).fetchall()
        return [{**dict(row), "attributes": json.loads(row["attributes"])} for row in rows]

    def summary(self, run_id=None):
        rows = self.spans(run_id)
        groups = {}
        for row in rows:
            key = row["name"]
            group = groups.setdefault(key, {"calls": 0, "errors": 0, "duration_ms": 0, "input_tokens": 0, "output_tokens": 0, "usage_missing": 0, "estimated_cost_usd": 0.0, "cost_unknown": 0, "cache_hits": 0, "outcomes": {}, "samples_ms": []})
            group["calls"] += 1
            group["errors"] += row["status"] == "error"
            group["duration_ms"] += row["duration_ms"]
            group["samples_ms"].append(row["duration_ms"])
            attrs = row["attributes"]
            group["cache_hits"] += bool(attrs.get("cache_hit", False))
            if "outcome" in attrs:
                group["outcomes"][attrs["outcome"]] = group["outcomes"].get(attrs["outcome"], 0)+1
            for field in ("input_tokens", "output_tokens"):
                group[field] += attrs.get(field, 0)
            if row["kind"] == "llm":
                group["usage_missing"] += not attrs.get("usage_recorded", False)
                if attrs.get("estimated_cost_usd") is None:
                    group["cost_unknown"] += 1
                else:
                    group["estimated_cost_usd"] += attrs["estimated_cost_usd"]
        import math
        for group in groups.values():
            samples = sorted(group.pop("samples_ms"))
            group["known_cost_subtotal_usd"] = group["estimated_cost_usd"]
            if group["cost_unknown"]:
                group["estimated_cost_usd"] = None
            group["p50_ms"] = samples[max(0, math.ceil(len(samples)*.5)-1)]
            group["p95_ms"] = samples[max(0, math.ceil(len(samples)*.95)-1)]
        return groups


@contextmanager
def _cloud_trace(name, kind, run_id):
    from langsmith import trace, tracing_context
    with tracing_context(enabled=True):
        with trace(name, run_type=kind, inputs={}, metadata={"run_id": run_id},
                   project_name=os.getenv("LANGSMITH_PROJECT", "discharge-agent")) as exported:
            # Preserve this manual parent, but disable automatic callbacks for
            # work performed inside it, including graph and model invocations.
            with tracing_context(enabled=False):
                yield exported


@contextmanager
def span(name, kind="chain"):
    runtime = _runtime.get()
    attrs = {}
    start = time.perf_counter()
    span_id, parent_id = str(uuid4()), _parent.get()
    token = _parent.set(span_id)
    status = "ok"
    external = nullcontext()
    if os.getenv("LANGSMITH_TRACING", "false").lower() == "true" and os.getenv("LANGSMITH_API_KEY"):
        external = _cloud_trace(name, kind, runtime[1] if runtime else "standalone")
    import logging
    exported, entered = None, False
    try:
        try:
            exported = external.__enter__()
            entered = True
        except Exception as export_error:
            attrs["tracing_error_type"] = type(export_error).__name__
        yield attrs
    except BaseException as exc:
        status = "paused" if type(exc).__name__ == "GraphInterrupt" else "error"
        if status == "error":
            attrs["error_type"] = type(exc).__name__
        raise
    finally:
        _parent.reset(token)
        if exported is not None:
            try:
                exported.end(outputs={"status": status, "usage_metadata": {"input_tokens": attrs.get("input_tokens", 0), "output_tokens": attrs.get("output_tokens", 0), "total_tokens": attrs.get("input_tokens", 0)+attrs.get("output_tokens", 0)} if attrs.get("usage_recorded") else None}, metadata=attrs, error=attrs.get("error_type"))
            except Exception as export_error:
                attrs["tracing_error_type"] = type(export_error).__name__
        if entered:
            try:
                # Do not send provider exception text or traceback to tracing.
                external.__exit__(None, None, None)
            except Exception as export_error:
                attrs["tracing_error_type"] = type(export_error).__name__
        if runtime:
            telemetry, run_id = runtime
            try:
                with telemetry.connect() as db:
                    db.execute("INSERT INTO spans(span_id,run_id,parent_id,name,kind,duration_ms,status,attributes) VALUES (?,?,?,?,?,?,?,?)", (span_id, run_id, parent_id, name, kind, (time.perf_counter()-start)*1000, status, json.dumps(attrs)))
            except Exception as storage_error:
                logging.getLogger(__name__).error("Telemetry storage failed: %s", type(storage_error).__name__)


def observed(name, kind="chain"):
    def decorate(function):
        @wraps(function)
        def wrapper(*args, **kwargs):
            with span(name, kind):
                return function(*args, **kwargs)
        return wrapper
    return decorate


def record_usage(attrs, metadata):
    if not metadata:
        attrs["usage_recorded"] = False
        return
    attrs.update(input_tokens=metadata.get("input_tokens", metadata.get("prompt_tokens", 0)), output_tokens=metadata.get("output_tokens", metadata.get("completion_tokens", 0)), usage_recorded=True)
    rates = (os.getenv("LLM_INPUT_USD_PER_MILLION"), os.getenv("LLM_OUTPUT_USD_PER_MILLION"))
    attrs["price_version"] = os.getenv("LLM_PRICE_VERSION", "unconfigured")
    attrs["estimated_cost_usd"] = (attrs["input_tokens"]*float(rates[0])+attrs["output_tokens"]*float(rates[1]))/1e6 if all(rates) else None
