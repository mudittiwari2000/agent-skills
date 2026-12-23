"""Binod's own bug backlog: every problem Binod hits is filed here, deduplicated, and worked on.

Sources, collected by the watcher every few minutes (collect()):
  failure   failure cards (failures table): a job that ended blocked or failed
  refusal   guard refusals (logs/denials.jsonl): often a prompt or a guard rule that's wrong
  watcher   watcher errors in logs/binod.log (loop errors, timeouts, failed logins/notifies)
  scan      scans that couldn't read Slack
  ingest    rows OpenObserve rejected (logs/obs-rejects.log)
  manual    `bug <text>` from the owner in the agent desk

An issue is keyed by a signature, so the same problem raises its count instead of a new row.
Status: open -> proposed (the improvement job wrote a fix proposal) -> fixed (applied, with the
commit) or wontfix. A fixed issue that happens again after its fix reopens as a regression.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
import sqlite3
from pathlib import Path

STATUSES = ("open", "proposed", "fixed", "wontfix")
WATCHER_RE = re.compile(r"loop error|watcher error|scan: Slack not read|timed? ?out|notify failed|failed:|Traceback|obs emit failed", re.I)


def init(con: sqlite3.Connection) -> None:
    con.executescript(
        """
        CREATE TABLE IF NOT EXISTS issues (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          signature TEXT UNIQUE, kind TEXT, title TEXT, workflow TEXT,
          first_seen TEXT, last_seen TEXT, count INTEGER DEFAULT 1,
          evidence TEXT, jobs TEXT, status TEXT DEFAULT 'open',
          root_cause TEXT, proposed_fix TEXT, proposal TEXT, fixed_in TEXT, fixed_at TEXT,
          regressions INTEGER DEFAULT 0, notes TEXT
        );
        """
    )


def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def _sig(*parts) -> str:
    norm = " ".join(re.sub(r"\d+", "N", str(p or "")).strip().lower() for p in parts)
    return hashlib.sha1(norm.encode()).hexdigest()[:12]


def file(con, kind, title, *, key=None, workflow=None, evidence="", job=None, at=None) -> int:
    """Add an occurrence. Returns the issue id."""
    at = at or _now()
    sig = _sig(kind, workflow, key or title)
    row = con.execute("SELECT * FROM issues WHERE signature=?", (sig,)).fetchone()
    if row is None:
        cur = con.execute(
            "INSERT INTO issues (signature,kind,title,workflow,first_seen,last_seen,count,evidence,jobs,status) "
            "VALUES (?,?,?,?,?,?,1,?,?,'open')",
            (sig, kind, title[:200], workflow, at, at, str(evidence)[:2000], json.dumps([job] if job else [])))
        con.commit()
        return cur.lastrowid
    jobs = json.loads(row["jobs"] or "[]")
    if job and job not in jobs:
        jobs = (jobs + [job])[-20:]
    status, regress = row["status"], row["regressions"] or 0
    if status == "fixed" and row["fixed_at"] and at > row["fixed_at"]:
        status, regress = "open", regress + 1  # it came back after the fix
    con.execute("UPDATE issues SET last_seen=?, count=count+1, evidence=?, jobs=?, status=?, regressions=? WHERE id=?",
                (max(at, row["last_seen"] or ""), str(evidence)[:2000] or row["evidence"], json.dumps(jobs), status, regress, row["id"]))
    con.commit()
    return row["id"]


def _meta_get(con, k, default):
    r = con.execute("SELECT v FROM meta WHERE k=?", (k,)).fetchone()
    return json.loads(r[0]) if r else default


def _meta_set(con, k, v):
    con.execute("INSERT OR REPLACE INTO meta (k, v) VALUES (?, ?)", (k, json.dumps(v)))
    con.commit()


def _tail(path: Path, offset: int):
    """New complete lines since offset, and the new offset."""
    try:
        size = path.stat().st_size
    except OSError:
        return [], offset
    if offset > size:
        offset = 0
    with open(path, "rb") as f:
        f.seek(offset)
        data = f.read(2_000_000)
    end = data.rfind(b"\n")
    if end < 0:
        return [], offset
    return data[:end].decode("utf-8", "replace").splitlines(), offset + end + 1


def collect(con, state: Path) -> int:
    """File new occurrences from every source. Returns how many were filed."""
    n = 0
    offs = _meta_get(con, "issue_offsets", {})
    # failure cards
    last = offs.get("failures_id", 0)
    for f in con.execute("SELECT * FROM failures WHERE id > ? ORDER BY id", (last,)).fetchall():
        file(con, "failure", f"{f['workflow']}: {f['category']}: {(f['cause'] or '')[:120]}", key=f["signature"],
             workflow=f["workflow"], evidence=f"cause: {f['cause']}\nevidence: {f['evidence']}\nprevent: {f['prevent']}",
             job=f["job_id"], at=f["at"])
        offs["failures_id"] = f["id"]; n += 1
    # guard refusals
    lines, offs["denials"] = _tail(state / "logs/denials.jsonl", offs.get("denials", 0))
    for ln in lines:
        try:
            d = json.loads(ln)
        except ValueError:
            continue
        why = (d.get("reason") or "")[:100]
        file(con, "refusal", f"guard refused {d.get('workflow')} ({d.get('tool')}): {why}", key=why,
             workflow=d.get("workflow"), evidence=d.get("reason", ""), job=d.get("job"), at=d.get("at")); n += 1
    # watcher log
    lines, offs["binod_log"] = _tail(state / "logs/binod.log", offs.get("binod_log", 0))
    for ln in lines:
        at, _, msg = ln.partition(" ")
        if not WATCHER_RE.search(msg) or "-> failed" in msg:
            continue  # job outcomes come in as failure cards
        if "scan: Slack not read" in msg:
            file(con, "scan", "scan ran without Slack tools; window kept and retried", key="scan-slack", evidence=msg, at=at)
        else:
            head = re.sub(r"https?://\S+|\b[0-9a-f]{7,}\b|'.*", "", msg)[:90]
            file(con, "watcher", f"watcher: {head.strip()}", key=head, evidence=msg[:1500], at=at)
        n += 1
    # rows OpenObserve refused
    lines, offs["obs_rejects"] = _tail(state / "logs/obs-rejects.log", offs.get("obs_rejects", 0))
    for ln in lines:
        file(con, "ingest", "OpenObserve rejected rows", key=ln[:60], evidence=ln[:1500]); n += 1
    _meta_set(con, "issue_offsets", offs)
    return n


def open_issues(con, limit=50):
    return con.execute("SELECT * FROM issues WHERE status IN ('open','proposed') "
                       "ORDER BY regressions DESC, count DESC, last_seen DESC LIMIT ?", (limit,)).fetchall()


def set_status(con, iid: int, status: str, **fields) -> bool:
    if status not in STATUSES:
        return False
    cols = {"status": status, **{k: v for k, v in fields.items() if k in ("root_cause", "proposed_fix", "proposal", "fixed_in", "notes")}}
    if status == "fixed":
        cols["fixed_at"] = _now()
    sets = ", ".join(f"{k}=?" for k in cols)
    return con.execute(f"UPDATE issues SET {sets} WHERE id=?", (*cols.values(), iid)).rowcount > 0


def line(r) -> str:
    tag = " ⟲regressed" if r["regressions"] else ""
    return f"B{r['id']} [{r['status']}] {r['title'][:110]} ×{r['count']} (last {r['last_seen'][5:16].replace('T', ' ')}){tag}"
