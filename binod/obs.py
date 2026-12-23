"""Binod observability: structured events, shipped to a local OpenObserve when one is configured.

Everything is written locally first (events.jsonl and the other state files), so nothing is lost
while OpenObserve is down or not installed. ship() runs from the watcher loop: it reads each
source from where it last stopped and posts new lines to OpenObserve's JSON ingest API, moving
its offset only after a successful post.

Streams (all in OpenObserve's "default" org):
  binod_events    job lifecycle, scans, usage readings, desk commands (emit() below)
  binod_activity  every desk message and log-only event (activity.jsonl)
  binod_denials   guard refusals (logs/denials.jsonl)
  binod_posts     the post-once ledger (posts.jsonl)
  binod_log       the watcher's own log lines (logs/binod.log)
  binod_failures  failure cards (failures table, by id)
Claude Code's own OpenTelemetry (per worker: tool calls, API requests, tokens, errors) goes to
OpenObserve's OTLP endpoint directly; otel_env() sets that up.

Config: an env file (default ~/.config/binod/openobserve.env) with ZO_ROOT_USER_EMAIL,
ZO_ROOT_USER_PASSWORD, ZO_HTTP_ADDR, ZO_HTTP_PORT. Missing file = shipping off.
"""
from __future__ import annotations

import base64
import datetime as dt
import json
import os
import re
import sqlite3
import urllib.error
import urllib.request
from pathlib import Path

ENV_FILE = Path(os.environ.get("BINOD_O2_ENV", Path.home() / ".config/binod/openobserve.env"))
ORG = "default"
CHUNK = 500
FILES = {  # path relative to the state dir -> stream
    "events.jsonl": "binod_events",
    "activity.jsonl": "binod_activity",
    "logs/denials.jsonl": "binod_denials",
    "posts.jsonl": "binod_posts",
    "logs/binod.log": "binod_log",
}
LOG_LINE = re.compile(r"^(\d{4}-\d{2}-\d{2}T[\d:]+(?:\.\d+)?[+-]\d{2}:\d{2}) (.*)$")
_STATE: Path | None = None
# Secret-shaped text never belongs in a log: query parameters named like credentials (token, code,
# key, secret, signature, password, auth) and long opaque strings that mix letters and digits.
SECRET_PARAM = re.compile(r"(?i)(?<=[?&])((?:[\w.-]*[_.-])?(?:token|code|key|secret|sig|signature|password|passwd|auth|credentials?)s?)=[^\s'\"&]+")
LONG_OPAQUE = re.compile(r"[A-Za-z0-9_\-+/=]{32,}")


def redact(text: str) -> str:
    text = SECRET_PARAM.sub(r"\1=[redacted]", str(text))

    def opaque(m):
        w = m.group(0)
        if re.fullmatch(r"[0-9a-fA-F-]+", w):
            return w  # commit shas and uuids are ids, not secrets
        if "__" in w or "/" in w.strip("/") and w.count("/") > 1 or not (re.search(r"\d", w) and re.search(r"[A-Za-z]", w)):
            return w  # tool names, paths, plain words
        return "[redacted]" if len(set(w)) > 12 else w
    return LONG_OPAQUE.sub(opaque, text)


def init(state: Path) -> None:
    global _STATE
    _STATE = state


def emit(kind: str, **fields) -> None:
    """Append one structured event (never raises: observability must not break Binod)."""
    if _STATE is None:
        return
    rec = {"at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"), "kind": kind}
    rec.update({k: v for k, v in fields.items() if v is not None})
    try:
        with open(_STATE / "events.jsonl", "a") as f:
            f.write(json.dumps(rec, default=str) + "\n")
    except OSError:
        pass


def config(env_file: Path = ENV_FILE) -> dict | None:
    try:
        kv = dict(ln.split("=", 1) for ln in env_file.read_text().splitlines() if "=" in ln and not ln.startswith("#"))
    except OSError:
        return None
    if not kv.get("ZO_ROOT_USER_EMAIL") or not kv.get("ZO_ROOT_USER_PASSWORD"):
        return None
    tok = base64.b64encode(f"{kv['ZO_ROOT_USER_EMAIL']}:{kv['ZO_ROOT_USER_PASSWORD']}".encode()).decode()
    return {"url": f"http://{kv.get('ZO_HTTP_ADDR', '127.0.0.1')}:{kv.get('ZO_HTTP_PORT', '5080')}",
            "auth": f"Basic {tok}"}


def otel_env(job_id, workflow, env_file: Path = ENV_FILE) -> dict:
    """Env that makes a claude -p worker export its OpenTelemetry to OpenObserve, tagged with the job.
    Prompt text stays out (OTEL_LOG_USER_PROMPTS unset); tool names and results' metadata go in."""
    c = config(env_file)
    if not c:
        return {}
    return {
        "CLAUDE_CODE_ENABLE_TELEMETRY": "1",
        "OTEL_METRICS_EXPORTER": "otlp",
        "OTEL_LOGS_EXPORTER": "otlp",
        "OTEL_EXPORTER_OTLP_PROTOCOL": "http/json",
        "OTEL_EXPORTER_OTLP_ENDPOINT": f"{c['url']}/api/{ORG}",
        "OTEL_EXPORTER_OTLP_HEADERS": "Authorization=" + c["auth"] + ",stream-name=claude_code",
        "OTEL_METRIC_EXPORT_INTERVAL": "30000",
        "OTEL_LOGS_EXPORT_INTERVAL": "5000",
        "OTEL_LOG_TOOL_DETAILS": "1",
        "OTEL_RESOURCE_ATTRIBUTES": f"service.name=binod-worker,binod.job={job_id},binod.workflow={workflow}",
    }


def _post(c: dict, stream: str, rows: list) -> bool:
    req = urllib.request.Request(f"{c['url']}/api/{ORG}/{stream}/_json", data=json.dumps(rows, default=str).encode(),
                                 headers={"Authorization": c["auth"], "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            body = json.loads(r.read() or b"{}")
    except (urllib.error.URLError, OSError, ValueError):
        return False
    # 200 can still carry per-row failures (e.g. too-old data); count it sent, but keep the reason.
    bad = [s for s in body.get("status", []) if s.get("failed")]
    if bad:
        try:
            with open((_STATE or Path("/tmp")) / "logs/obs-rejects.log", "a") as f:
                f.write(json.dumps({"stream": stream, "status": bad}, default=str)[:2000] + "\n")
        except OSError:
            pass
    return True


def _stamp(rec: dict) -> dict:
    at = rec.get("at") or rec.get("ts")
    if at:
        try:
            rec["_timestamp"] = int(dt.datetime.fromisoformat(str(at)).timestamp() * 1_000_000)
        except ValueError:
            pass
    return rec


def _parse(stream: str, line: str):
    line = line.strip()
    if not line:
        return None
    if stream == "binod_log":
        m = LOG_LINE.match(line)
        if not m:
            return {"msg": line}
        msg = redact(m.group(2))
        job = re.match(r"(?:\[\w+\] )?job (\d+)", msg)
        return _stamp({"at": m.group(1), "msg": msg, "job": int(job.group(1)) if job else None})
    try:
        rec = json.loads(line)
    except ValueError:
        return {"raw": line[:2000]}
    if not isinstance(rec, dict):
        return {"raw": line[:2000]}
    for k, v in list(rec.items()):  # flatten lists so every field is searchable as text
        if isinstance(v, (list, dict)):
            rec[k] = json.dumps(v, default=str)[:4000]
    return _stamp(rec)


def ship(state: Path, db: Path | None = None, env_file: Path = ENV_FILE) -> dict:
    """Send what's new since the last call. Returns {stream: rows sent}; {} when shipping is off."""
    c = config(env_file)
    if not c:
        return {}
    offp = state / "obs-offsets.json"
    try:
        offs = json.loads(offp.read_text())
    except (OSError, ValueError):
        offs = {}
    sent = {}
    ok_all = True
    for rel, stream in FILES.items():
        p = state / rel
        if not p.exists():
            continue
        size, off = p.stat().st_size, offs.get(rel, 0)
        if off > size:  # rotated or truncated
            off = 0
        if off == size:
            continue
        with open(p, "rb") as f:
            f.seek(off)
            data = f.read(4_000_000)
        end = data.rfind(b"\n")
        if end < 0:
            continue
        rows = [r for r in (_parse(stream, ln) for ln in data[:end].decode("utf-8", "replace").splitlines()) if r]
        ok = all(_post(c, stream, rows[i:i + CHUNK]) for i in range(0, len(rows), CHUNK)) if rows else True
        if not ok:
            ok_all = False
            break  # OpenObserve is down; try again next tick
        offs[rel] = off + end + 1
        sent[stream] = len(rows)
    if db and db.exists():
        try:
            con2 = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
            con2.row_factory = sqlite3.Row
            last = offs.get("failures_id", 0)
            rows = [_stamp(dict(r)) for r in con2.execute("SELECT * FROM failures WHERE id > ? ORDER BY id LIMIT 500", (last,))]
            if rows and _post(c, "binod_failures", rows):
                offs["failures_id"] = rows[-1]["id"]
                sent["binod_failures"] = len(rows)
            # issue backlog: send a row whenever an issue is new or its count/status changed
            seen_iss = offs.get("issues", {})
            try:
                cur = [dict(r) for r in con2.execute("SELECT * FROM issues")]
            except sqlite3.Error:
                cur = []
            changed = [r for r in cur if seen_iss.get(str(r["id"])) != f"{r['count']}:{r['status']}"]
            if changed and _post(c, "binod_issues", [{**r, "at": r["last_seen"], "_timestamp": int(dt.datetime.now().timestamp() * 1e6)} for r in changed]):
                for r in changed:
                    seen_iss[str(r["id"])] = f"{r['count']}:{r['status']}"
                offs["issues"] = seen_iss
                sent["binod_issues"] = len(changed)
            con2.close()
        except sqlite3.Error:
            pass
    tmp = offp.with_suffix(".tmp")
    tmp.write_text(json.dumps(offs))
    tmp.replace(offp)
    if ok_all:
        (state / "obs-last-ok").write_text(str(int(dt.datetime.now().timestamp())))
    return sent


def last_ok(state: Path) -> float | None:
    try:
        return float((state / "obs-last-ok").read_text())
    except (OSError, ValueError):
        return None


def backfill_jobs(state: Path, db: Path) -> int:
    """One-off: emit a job_finished-style event for every job already in the queue, so charts have history."""
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    n = 0
    with open(state / "events.jsonl", "a") as f:
        for j in con.execute("SELECT * FROM jobs ORDER BY id"):
            f.write(json.dumps(job_fields(j, kind="job_backfill", at=j["finished"] or j["started"] or j["created"])) + "\n")
            n += 1
    return n


def job_fields(j, kind: str, at: str | None = None, **extra) -> dict:
    def secs(a, b):
        try:
            return round((dt.datetime.fromisoformat(b) - dt.datetime.fromisoformat(a)).total_seconds())
        except (TypeError, ValueError):
            return None
    rec = {"at": at or dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"), "kind": kind,
           "job": j["id"], "workflow": j["workflow"], "target": j["target"], "source": j["source"],
           "status": j["status"], "attempts": j["attempts"], "turns": j["turns"],
           "cost_usd_estimate": j["cost_usd"], "wait_s": secs(j["created"], j["started"]),
           "run_s": secs(j["started"], j["finished"])}
    rec.update(extra)
    return {k: v for k, v in rec.items() if v is not None}
