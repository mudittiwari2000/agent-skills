#!/usr/bin/env python3
"""Agent Binod: an always-on local agent that runs your daily engineering skills.

Three layers, cheapest first:

  sensors     GitLab is polled with `glab api` (no model calls). Slack, Jira and
              the control dashboard are read by a short, read-mostly Haiku run
              ("scan") every few minutes, because those are only reachable
              through Claude connectors.
  dispatcher  Events become jobs in a SQLite queue: deduplicated, locked per
              target, capped in concurrency, gated by work hours, pause, mode
              (shadow|live) and each workflow's autonomy.
  workers     Each job is a full, unmodified `claude -p` session (never --bare),
              so plugins, hooks, skills, connectors and auto-memory all load.
              A worker ends with a structured verdict: done, waiting (the
              dispatcher resumes the same session later), needs_approval (you
              approve from Slack or the dashboard, then the session resumes with
              wider permissions) or blocked/failed.

Hard limits are enforced by hooks/guard.py, loaded only into worker sessions
through --settings, so interactive sessions are unaffected.

Usage:
  binod.py watch                 run forever (tmux / Task Scheduler start this)
  binod.py tick                  one GitLab poll
  binod.py scan                  one Slack/Jira/dashboard scan
  binod.py status                health, queue and recent jobs
  binod.py run WORKFLOW TARGET [--text T]   enqueue by hand (bypasses dedup)
  binod.py approve ID | reject ID
  binod.py pause | resume | mode shadow|live
  binod.py config                print the effective config as JSON
  binod.py notify-test
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import shlex
import sqlite3
import subprocess
import sys
import time
import urllib.parse
import uuid
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent))
import failures as fl  # noqa: E402
import usage as us  # noqa: E402
import obs  # noqa: E402
import issues as iss  # noqa: E402

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
STATE = Path(os.environ.get("BINOD_STATE", Path.home() / ".local/state/binod"))
OVERLAY = Path(os.environ.get("AGENT_SKILLS_OVERLAY", Path.home() / ".config/agent-skills/overlay"))
PROFILE_PATH = Path(os.environ.get("BINOD_PROFILE", OVERLAY / "overlays/binod/profile.json"))
CONFIG_PATH = STATE / "config.json"           # mirror of the dashboard's config/main
RUNTIME_PATH = STATE / "runtime.json"         # paused / mode: changed by commands only, never by config sync
RUNTIME_KEYS = ("paused", "mode")
DB_PATH = STATE / "binod.db"
LOGS = STATE / "logs"
HEARTBEAT = STATE / "heartbeat"
obs.init(STATE)

TERMINAL = {"done", "failed", "blocked", "rejected", "skipped", "shadow", "notified"}
ACTIVE = {"queued", "running", "sleeping", "awaiting_approval"}


# ───────────────────────── config ─────────────────────────

def deep_merge(base: dict, over: dict) -> dict:
    out = dict(base)
    for k, v in (over or {}).items():
        out[k] = deep_merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


def load_profile() -> dict:
    """Machine/org facts (ids, paths, commands). Never edited from the dashboard."""
    if not PROFILE_PATH.exists():
        sys.exit(f"binod: no profile at {PROFILE_PATH}; copy binod/profile.example.json there")
    return json.loads(PROFILE_PATH.read_text())


def load_config() -> dict:
    """Policy the user controls from the dashboard (lists, autonomy, hours)."""
    cfg = json.loads((HERE / "config.default.json").read_text())
    if CONFIG_PATH.exists():
        cfg = deep_merge(cfg, json.loads(CONFIG_PATH.read_text()))
    if RUNTIME_PATH.exists():
        cfg.update(json.loads(RUNTIME_PATH.read_text()))
    return cfg


def save_config(cfg: dict) -> None:
    STATE.mkdir(parents=True, exist_ok=True)
    tmp = CONFIG_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(cfg, indent=2, sort_keys=True))
    tmp.replace(CONFIG_PATH)


# ───────────────────────── state db ─────────────────────────

def sqlite_ro() -> sqlite3.Connection:
    """A plain reader on the queue, for helpers that aren't handed the watcher's connection."""
    con = sqlite3.connect(DB_PATH, timeout=30)
    con.row_factory = sqlite3.Row
    return con


def db() -> sqlite3.Connection:
    STATE.mkdir(parents=True, exist_ok=True)
    LOGS.mkdir(exist_ok=True)
    con = sqlite3.connect(DB_PATH, timeout=30)
    con.row_factory = sqlite3.Row
    con.executescript(
        """
        CREATE TABLE IF NOT EXISTS seen (key TEXT PRIMARY KEY, at TEXT);
        CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);
        CREATE TABLE IF NOT EXISTS jobs (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          workflow TEXT, target TEXT, lock TEXT, source TEXT, payload TEXT,
          status TEXT, session_id TEXT, allow TEXT, prompt TEXT,
          created TEXT, started TEXT, finished TEXT, wake_at TEXT,
          summary TEXT, approval_ask TEXT, links TEXT,
          cost_usd REAL DEFAULT 0, turns INTEGER DEFAULT 0, attempts INTEGER DEFAULT 0, pid INTEGER
        );
        """
    )
    fl.init(con)
    iss.init(con)
    return con


def now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def iso(t: dt.datetime | None = None) -> str:
    return (t or now()).isoformat(timespec="seconds")


def meta_get(con, k, default=None):
    r = con.execute("SELECT v FROM meta WHERE k=?", (k,)).fetchone()
    return json.loads(r["v"]) if r else default


def meta_set(con, k, v):
    con.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (k, json.dumps(v)))
    con.commit()


def seen(con, key) -> bool:
    return con.execute("SELECT 1 FROM seen WHERE key=?", (key,)).fetchone() is not None


def mark_seen(con, key):
    con.execute("INSERT OR IGNORE INTO seen VALUES (?,?)", (key, iso()))
    con.commit()


# ───────────────────────── notify ─────────────────────────

def record_activity(status, headline, lines=(), links=(), level="action") -> None:
    """Every desk message and every log-only event, newest last, for `activity` and digests."""
    try:
        with open(STATE / "activity.jsonl", "a") as f:
            f.write(json.dumps({"at": iso(), "level": level, "status": status, "headline": headline,
                                "lines": [str(x)[:500] for x in lines][:8], "links": list(links)[:5]}) + "\n")
    except OSError as e:
        log(f"activity log failed: {e}")


def notify(prof: dict, status: str, headline: str, lines=(), links=(), code=None, level="action") -> None:
    """Post to the agent desk through agent-alerts' notify.py (bot webhook pings the phone).

    level "action" goes to the desk: things the owner must do or decide, and work done for them.
    level "log" is activity with nothing to act on (a scan that needed no reply, the watcher
    starting, settings applied). It stays out of the desk (user, 23 Dec 2026): it goes to
    activity.jsonl, the `activity` desk command, and to a separate log channel when the
    profile sets notify.log_webhook_cmd."""
    record_activity(status, headline, lines, links, level)
    n = prof.get("notify", {})
    wh = n.get("webhook_cmd") if level == "action" else n.get("log_webhook_cmd")
    if not wh:
        log(f"[{level}] {headline}")
        return
    script = (HERE.parent / n.get("script", "skills/agent-alerts/scripts/notify.py")).resolve()
    try:
        url = subprocess.run(wh, capture_output=True, text=True, timeout=20).stdout.strip()
    except Exception as e:  # noqa: BLE001
        log(f"notify: webhook lookup failed: {e}")
        return
    if not url:
        log("notify: empty webhook url")
        return
    cmd = [sys.executable, str(script), "--skill", "binod", "--repo", prof.get("label", "agent desk"),
           "--status", status, "--headline", headline[:300]]
    for ln in lines:
        cmd += ["--line", str(ln)[:2900]]
    for label, href in links:
        cmd += ["--link", f"{label}={href}"]
    if code:
        cmd += ["--code", code[0], code[1][:2900]]
    if not _post(cmd, url):
        with open(STATE / "notify_backlog.jsonl", "a") as f:
            f.write(json.dumps(cmd) + "\n")


def _post(cmd, url) -> bool:
    r = subprocess.run(cmd, env={**os.environ, "NOTIFY_WEBHOOK_URL": url}, capture_output=True, text=True)
    if r.returncode:
        log(f"notify failed: {r.stdout.strip()} {r.stderr.strip()}")
    return not r.returncode


def flush_notify_backlog(prof) -> None:
    """Resend desk alerts that failed (network blips), oldest first; stop at the first failure."""
    p = STATE / "notify_backlog.jsonl"
    if not p.exists() or not p.stat().st_size:
        return
    cmds = [json.loads(l) for l in p.read_text().splitlines() if l.strip()]
    try:
        url = subprocess.run(prof["notify"]["webhook_cmd"], capture_output=True, text=True, timeout=20).stdout.strip()
    except Exception:  # noqa: BLE001
        return
    sent = 0
    for c in cmds:
        if not url or not _post(c, url):
            break
        sent += 1
    p.write_text("".join(json.dumps(c) + "\n" for c in cmds[sent:]))
    if sent:
        log(f"notify backlog: resent {sent}, {len(cmds) - sent} left")


def log(msg: str) -> None:
    LOGS.mkdir(parents=True, exist_ok=True)
    line = f"{iso()} {obs.redact(msg)}"
    with open(LOGS / "binod.log", "a") as f:
        f.write(line + "\n")
    if sys.stderr.isatty():
        print(line, file=sys.stderr)


# ───────────────────────── policy ─────────────────────────

def in_work_hours(cfg: dict) -> bool:
    wh = cfg["work_hours"]
    t = dt.datetime.now(ZoneInfo(wh["tz"]))
    if t.isoweekday() not in wh["days"]:
        return False
    return wh["start"] <= t.strftime("%H:%M") < wh["end"]


def person_allowed(cfg: dict, user_id: str) -> bool:
    p = cfg["people"]
    if any(x.get("id") == user_id for x in p.get("deny", [])):
        return False
    if p.get("mode", "everyone") == "allowlist":
        return any(x.get("id") == user_id for x in p.get("allow", []))
    return True


def gitlab_allowed(cfg: dict, mr: dict) -> bool:
    g = cfg["gitlab"]
    path = mr.get("references", {}).get("full", "") or mr.get("web_url", "")
    if any(p and p in path for p in g.get("projects_deny", [])):
        return False
    if g.get("projects_allow") and not any(p in path for p in g["projects_allow"]):
        return False
    if (mr.get("author") or {}).get("username") in g.get("authors_deny", []):
        return False
    if g.get("skip_drafts", True) and (mr.get("draft") or mr.get("work_in_progress")):
        return False
    return True


# ───────────────────────── enqueue ─────────────────────────

def enqueue(con, prof, cfg, workflow, target, key=None, source="gitlab", payload=None, force=False) -> int | None:
    wf = cfg["workflows"].get(workflow)
    if not wf:
        log(f"unknown workflow {workflow}")
        return None
    if key and not force:
        if seen(con, key):
            return None
        mark_seen(con, key)
    if not wf.get("enabled", True) and not force:
        log(f"skip disabled {workflow} {target}")
        return None
    lock = f"{workflow}:{target}"
    if payload and payload.get("permalink"):
        # A chat request for work Binod already queued from GitLab: attach the thread so the
        # worker replies there (it raced the GitLab sensor, or arrived while the job waited).
        for row in con.execute("SELECT id,payload FROM jobs WHERE lock=? AND status IN "
                               "('queued','sleeping','awaiting_approval','shadow','notified')", (lock,)).fetchall():
            old = json.loads(row[1] or "{}")
            if not old.get("permalink"):
                con.execute("UPDATE jobs SET payload=? WHERE id=?", (json.dumps({**payload, **old,
                            "permalink": payload["permalink"], "channel_id": payload.get("channel_id"),
                            "ts": payload.get("ts"), "thread_ts": payload.get("thread_ts")}), row[0]))
                con.commit()
                log(f"job {row[0]}: attached chat thread {payload['permalink']}")
                if not force:
                    return row[0]
    if not force and con.execute(
        "SELECT 1 FROM jobs WHERE lock=? AND status IN ('queued','running','sleeping','awaiting_approval')", (lock,)
    ).fetchone():
        log(f"skip duplicate active {lock}")
        return None

    autonomy = wf.get("autonomy", "notify")
    status = "queued"
    if cfg.get("mode", "shadow") == "shadow" and not force:
        status = "shadow"
    elif autonomy == "notify" and not force:
        status = "notified"
    cur = con.execute(
        "INSERT INTO jobs (workflow,target,lock,source,payload,status,allow,created) VALUES (?,?,?,?,?,?,?,?)",
        (workflow, target, lock, source, json.dumps(payload or {}), status,
         ",".join(wf.get("allow", []) if autonomy == "auto" else
                  [c for c in wf.get("allow", []) if c == "slack_draft"]), iso()),
    )
    con.commit()
    jid = cur.lastrowid
    log(f"job {jid} {workflow} {target} -> {status}")
    obs.emit("job_queued", job=jid, workflow=workflow, target=target, source=source, status=status)
    if status in ("shadow", "notified"):
        verb = "would run" if status == "shadow" else "needs you"
        txt = (payload or {}).get("text", "")
        notify(prof, "waiting", f"#{jid} {verb}: {workflow} · {short(target)}",
               lines=[f"source: {source}"] + ([f"“{txt[:400]}”"] if txt else []) +
               (["Shadow mode: nothing ran. Say `run {}` in the desk to run it.".format(jid)] if status == "shadow" else []),
               links=[("Open", target)] if target.startswith("http") else [])
    return jid


def short(target: str) -> str:
    m = re.search(r"/([^/]+)/-/merge_requests/(\d+)", target)
    return f"{m.group(1)}!{m.group(2)}" if m else target[:80]


# ───────────────────────── GitLab sensor ─────────────────────────

def glab(path: str, tries: int = 3):
    """GET through glab; network blips (DNS, TLS, dial timeouts) are retried a few times."""
    for i in range(tries):
        r = subprocess.run(["glab", "api", path], capture_output=True, text=True, timeout=60)
        if not r.returncode:
            return json.loads(r.stdout or "null")
        if i < tries - 1 and re.search(r"timeout|dial tcp|TLS handshake|connection reset|no such host|50[234]", r.stderr, re.I):
            time.sleep(5 * (i + 1))
            continue
        raise RuntimeError(f"glab api {path}: {' '.join(r.stderr.split())[:300]}")


def mr_api_path(url: str) -> str | None:
    m = re.match(r"https://[^/]+/(.+)/-/merge_requests/(\d+)$", url or "")
    return f"projects/{m.group(1).replace('/', '%2F')}/merge_requests/{m.group(2)}" if m else None


def review_active(con, url: str) -> bool:
    """A review of this MR is waiting or running. Its sensors hold off without marking the commit as
    seen, so a push made meanwhile is picked up on a later tick instead of being lost."""
    return con.execute("SELECT 1 FROM jobs WHERE lock=? AND status IN ('queued','running','sleeping','awaiting_approval')",
                       (f"mr-review:{url}",)).fetchone() is not None


def gitlab_tick(con, prof, cfg) -> int:
    me = prof["gitlab_username"]
    seeding = not meta_get(con, "gitlab_seeded", False)
    events: list[tuple] = []  # (workflow, target, key, payload)

    # 1. MRs where I am a reviewer: new, or new commits since the last review.
    if cfg["workflows"]["mr-review"].get("enabled", True):
        for mr in glab(f"merge_requests?scope=all&state=opened&reviewer_username={me}&per_page=100"):
            if (mr.get("author") or {}).get("username") == me or not gitlab_allowed(cfg, mr):
                continue
            if not seeding and (review_active(con, mr["web_url"])
                                or meta_get(con, f"reviewed-sha:{mr['web_url']}") == mr.get("sha")):
                continue
            events.append(("mr-review", mr["web_url"], f"review:{mr['web_url']}:{mr.get('sha')}",
                           {"title": mr["title"], "author": mr["author"]["name"]}))

        # 1b. MRs reviewed from a chat request (I may not be a GitLab reviewer): review again once there
        # is a new commit and every thread I opened is resolved or answered.
        cutoff = iso(now() - dt.timedelta(days=14))
        for row in con.execute("SELECT payload, target, MAX(id) FROM jobs WHERE workflow='mr-review' AND status='done' "
                               "AND created > ? GROUP BY target", (cutoff,)).fetchall():
            url, old_sha = row["target"], meta_get(con, f"reviewed-sha:{row['target']}")
            path = mr_api_path(url)
            if not (path and old_sha) or review_active(con, url):
                continue
            try:
                mr = glab(path)
                if mr["state"] in ("merged", "closed"):
                    meta_set(con, f"reviewed-sha:{url}", None)  # finished: stop polling it
                if mr["state"] != "opened" or mr["sha"] == old_sha or mr["author"]["username"] == me:
                    continue
                discs = glab(f"{path}/discussions?per_page=100")
            except (RuntimeError, subprocess.TimeoutExpired) as e:
                log(str(e))
                continue
            threads = [[n for n in d["notes"] if n.get("resolvable")] for d in discs]
            threads = [t for t in threads if t and t[0]["author"]["username"] == me]
            if not threads or any(not t[0].get("resolved") and t[-1]["author"]["username"] == me for t in threads):
                continue  # nothing was asked for, or the author still owes an answer
            chat = json.loads(row["payload"] or "{}")
            events.append(("mr-review", url, f"review:{url}:{mr['sha']}",
                           {k: chat.get(k) for k in ("channel_id", "ts", "thread_ts", "from_id", "from_name",
                                                     "text", "permalink")}))

    # 2. My open MRs: new unresolved threads from someone else.
    mine = glab(f"merge_requests?scope=all&state=opened&author_username={me}&per_page=100")
    for mr in mine:
        try:
            discs = glab(f"projects/{mr['project_id']}/merge_requests/{mr['iid']}/discussions?per_page=100")
        except RuntimeError as e:
            log(str(e))
            continue
        open_ids = [
            n["id"] for d in discs for n in d.get("notes", [])
            if n.get("resolvable") and not n.get("resolved") and not n.get("system")
            and (n.get("author") or {}).get("username") != me
        ]
        if open_ids:
            events.append(("mr-comments", mr["web_url"], f"comments:{mr['web_url']}:{max(open_ids)}",
                           {"title": mr["title"], "open_threads": len(open_ids)}))
        if mr.get("draft") or mr.get("work_in_progress"):
            continue  # your drafts aren't ready; conflicts and pipelines matter once they are
        # 2b. Main moved on and the MR now conflicts (often the version bump).
        if mr.get("has_conflicts") and "mr-conflicts" in cfg["workflows"]:
            events.append(("mr-conflicts", mr["web_url"], f"conflicts:{mr['web_url']}:{mr.get('sha')}", {"title": mr["title"]}))
        # 2c. The MR's latest pipeline failed.
        if "mr-pipeline" in cfg["workflows"]:
            try:
                hp = (glab(f"projects/{mr['project_id']}/merge_requests/{mr['iid']}") or {}).get("head_pipeline") or {}
            except RuntimeError as e:
                log(str(e)); hp = {}
            if hp.get("status") == "failed" and hp.get("sha") == mr.get("sha"):
                events.append(("mr-pipeline", mr["web_url"], f"pipeline:{mr['web_url']}:{hp.get('id')}",
                               {"title": mr["title"], "pipeline_url": hp.get("web_url")}))

    # 3. My MRs merged recently -> follow to dev.
    since = (now() - dt.timedelta(hours=6)).strftime("%Y-%m-%dT%H:%M:%SZ")
    for mr in glab(f"merge_requests?scope=all&state=merged&author_username={me}&updated_after={since}&per_page=50"):
        events.append(("monitor-dev-ci", mr["web_url"], f"merged:{mr['web_url']}", {"title": mr["title"]}))

    # 4. Tags I pushed -> follow to stage.
    uid = meta_get(con, "gitlab_uid") or glab("user")["id"]
    meta_set(con, "gitlab_uid", uid)
    day = (now() - dt.timedelta(days=1)).strftime("%Y-%m-%d")
    for ev in glab(f"users/{uid}/events?action=pushed&after={day}&per_page=100"):
        pd = ev.get("push_data") or {}
        if pd.get("ref_type") == "tag" and pd.get("action") == "created":
            proj = ev.get("project_id")
            key = f"tag:{proj}:{pd['ref']}"
            events.append(("monitor-stage-ci", f"{pd['ref']}", key,
                           {"project_id": proj, **({} if seeding or seen(con, key) else tag_mr(proj, pd["ref"]))}))

    if seeding:
        for _, _, key, _ in events:
            mark_seen(con, key)
        meta_set(con, "gitlab_seeded", True)
        log(f"gitlab: seeded {len(events)} existing events (nothing enqueued on first run)")
        return 0
    n = 0
    for wf, target, key, payload in events:
        if enqueue(con, prof, cfg, wf, target, key=key, source="gitlab", payload=payload):
            n += 1
    meta_set(con, "last_gitlab", iso())
    return n


def tag_mr(proj, ref) -> dict:
    """The MR a release tag was cut from (tag commit -> its merge request), so a stage job and the
    dev job for the same change know about each other (jobs 87/88, 18 Dec 2026)."""
    try:
        sha = (glab(f"projects/{proj}/repository/tags/{urllib.parse.quote(ref, safe='')}") or {}).get("commit", {}).get("id")
        mrs = glab(f"projects/{proj}/repository/commits/{sha}/merge_requests") if sha else []
        if mrs:
            return {"mr_url": mrs[0]["web_url"], "title": mrs[0].get("title", "")}
    except Exception as e:  # noqa: BLE001
        log(f"tag {ref}: no MR found ({e})")
    return {}


JIRA_RE = re.compile(r"\b[A-Z][A-Z0-9]{1,9}-\d{2,}\b")


def change_keys(j) -> set:
    """What a job is about: MR URLs and Jira keys from its target, payload and title."""
    p = json.loads(j["payload"] or "{}")
    keys = {x for x in (j["target"], p.get("mr_url")) if x and "/-/merge_requests/" in str(x)}
    keys |= set(JIRA_RE.findall(" ".join(str(x) for x in (j["target"], p.get("title"), p.get("text")) if x)))
    return keys


def related_jobs(con, j) -> list:
    """Other unfinished jobs about the same MR or ticket."""
    mine = change_keys(j)
    if not mine:
        return []
    rows = con.execute("SELECT * FROM jobs WHERE id<>? AND status IN ('queued','running','sleeping','awaiting_approval')",
                       (j["id"],)).fetchall()
    return [r for r in rows if change_keys(r) & mine]


def related_note(rel) -> str:
    if not rel:
        return ""
    lines = "\n".join(f"- #{r['id']} {r['workflow']} · {short(r['target'])} ({r['status']})" for r in rel)
    return ("\nOther Binod jobs are working on the same MR or ticket right now:\n" + lines +
            "\nDon't repeat what they cover (a stage watch, a testing or review request, a push to the branch). "
            "If the owner asks you for something one of them is doing, say that job has it and leave it there.\n")


# ───────────────────────── Slack / Jira / dashboard scan ─────────────────────────

SCAN_SCHEMA = {
    "type": "object",
    "required": ["items", "canvas_markdown", "slack_read"],
    "properties": {
        "slack_read": {"type": "boolean", "description": "true only if the Slack read tools actually ran"},
        "canvas_markdown": {"type": ["string", "null"]},
        "items": {"type": "array", "items": {"type": "object", "required": ["kind", "channel_id", "ts"], "properties": {
            "kind": {"enum": ["desk_command", "dm", "mention", "review_request", "help_request", "jira_mention"]},
            "channel_id": {"type": "string"}, "ts": {"type": "string"}, "thread_ts": {"type": ["string", "null"]},
            "from_id": {"type": ["string", "null"]}, "from_name": {"type": ["string", "null"]},
            "text": {"type": "string"}, "permalink": {"type": ["string", "null"]},
            "mr_url": {"type": ["string", "null"]}, "jira_key": {"type": ["string", "null"]}}}},
        "notes": {"type": ["string", "null"]},
    },
}


def usage_gate(con, prof, cfg):
    """(state, reason, until) from the newest plan-usage reading; tells the desk when it changes."""
    st, why, until = us.verdict(us.current(STATE), cfg.get("usage_hold_at", 0.90), cfg.get("usage_stop_at", 0.97))
    prev = meta_get(con, "usage_state", "ok")
    if st != prev:
        meta_set(con, "usage_state", st)
        when = dt.datetime.fromtimestamp(until, ZoneInfo(cfg.get("work_hours", {}).get("tz", "UTC"))).strftime("%a %H:%M") if until else "the reset"
        if st == "ok":
            notify(prof, "ok", "Plan usage is back under the limit; Binod carries on")
        elif st == "hold":
            notify(prof, "waiting", f"Binod is holding new jobs: {why}",
                   lines=[f"Running jobs finish; queued ones wait until {when}. Extra usage is left for your own sessions."])
        else:
            notify(prof, "blocked", f"Binod has stopped: {why}",
                   lines=[f"Running jobs were paused and resume by themselves after {when}; scans stop too, and desk "
                          "messages are picked up then. Binod never uses extra usage."])
    return st, why, until


def read_stream(jid, logf: Path) -> None:
    """Record rate-limit events a running worker has written since the last look."""
    off = STREAM_OFFSETS.get(jid, 0)
    try:
        with open(logf, errors="ignore") as f:
            f.seek(off)
            chunk = f.read()
    except OSError:
        return
    nl = chunk.rfind("\n")
    if nl < 0:
        return
    STREAM_OFFSETS[jid] = off + len(chunk[:nl + 1].encode())
    us.record_lines(STATE, chunk[:nl + 1])


def stream_result(text: str) -> dict:
    """The final result object from stream-json output (or plain json output, for old logs)."""
    for line in reversed(text.splitlines()):
        if '"type":"result"' in line.replace(" ", ""):
            try:
                return json.loads(line)
            except Exception:  # noqa: BLE001
                continue
    try:
        return json.loads(text[text.index("{"):])
    except Exception:  # noqa: BLE001
        return {}


STREAM_OFFSETS: dict = {}
USAGE_STOPPED: dict = {}  # job id -> epoch to resume at, for workers stopped at the plan limit


def status_snapshot(con, cfg) -> dict:
    rows = con.execute("SELECT * FROM jobs ORDER BY id DESC LIMIT 25").fetchall()
    today = dt.date.today().isoformat()
    spent = con.execute("SELECT COALESCE(SUM(cost_usd),0) s FROM jobs WHERE created >= ?", (today,)).fetchone()["s"]
    return {
        "updated": iso(), "mode": cfg.get("mode"), "paused": cfg.get("paused"),
        "health": {"heartbeat": HEARTBEAT.read_text().strip() if HEARTBEAT.exists() else None,
                   "last_gitlab": meta_get(con, "last_gitlab"), "last_scan": meta_get(con, "last_scan"),
                   "auth_ends": meta_get(con, "auth_ends")},
        "spent_today_usd": round(spent, 2),
        "plan_usage": us.describe(us.current(STATE)),
        "jobs": [{"id": r["id"], "workflow": r["workflow"], "target": r["target"], "status": r["status"],
                  "created": r["created"], "summary": (r["summary"] or "")[:600],
                  "approval_ask": r["approval_ask"], "cost_usd": round(r["cost_usd"] or 0, 2)} for r in rows],
    }


def scan(con, prof, cfg) -> bool:
    """One Slack/Jira/canvas intake run. False when Slack couldn't be read (retry soon)."""
    if usage_gate(con, prof, cfg)[0] == "stop":
        return True  # even a small Haiku scan would be extra usage past the limit
    last = meta_get(con, "last_scan_epoch") or (time.time() - 30 * 60)
    oldest = f"{last - 90:.6f}"  # overlap; dedup by channel:ts
    scan_n = (meta_get(con, "scan_count") or 0) + 1
    tmpl = (HERE / "prompts/scan.md").read_text()
    prompt = fill(tmpl,
        owner_id=prof["slack_user_id"], desk_id=prof["slack_desk_channel_id"],
        oldest=oldest, oldest_date=dt.datetime.fromtimestamp(last - 90).strftime("%Y-%m-%d"),
        # Slack's after:DATE leaves out DATE itself, so search from the day before; ts > oldest narrows it.
        search_after=dt.datetime.fromtimestamp(last - 90 - 86400).strftime("%Y-%m-%d"),
        followup_oldest=f"{last - 2 * 86400:.6f}",
        watch=json.dumps(cfg["watch_channels"]), canvas_id=prof.get("control_canvas_id") or "",
        include_dms="yes" if (cfg["people"].get("mode") == "everyone" or cfg["people"].get("allow")) else "no",
        include_jira="yes" if (scan_n % max(1, cfg.get("jira_every_n_scans", 3)) == 0 and cfg["jira"].get("enabled")) else "no",
        jira_projects=", ".join(cfg["jira"].get("projects", [])), jira_account_id=prof.get("jira_account_id") or "",
    )
    tools = ",".join(prof["scan_tools"])
    out = run_claude(prompt, model=cfg.get("scan_model", "haiku"), schema=SCAN_SCHEMA, allowed=tools,
                     permission_mode="dontAsk", name=None, job_env={"BINOD_JOB": "scan", "BINOD_ALLOW": ""},
                     timeout=420, log_name=f"scan-{int(time.time())}")
    meta_set(con, "scan_count", scan_n)
    if out is None:
        notify_once(con, prof, "scan-failed", "failed", "Slack/dashboard scan failed (see logs)")
        return False
    res = out.get("structured") or {}
    if res.get("slack_read") is False or (not res and out.get("structured") is None):
        # Slack wasn't read (the connector didn't load in that run). Don't move the scan window on,
        # or anything posted in it is never seen; retry in a minute and tell the desk if it persists.
        misses = (meta_get(con, "scan_misses") or 0) + 1
        meta_set(con, "scan_misses", misses)
        log(f"scan: Slack not read (attempt {misses}); window kept from {oldest}: {(res.get('notes') or '')[:200]}")
        obs.emit("scan_miss", attempt=misses)
        if misses >= 3:
            notify_once(con, prof, "scan-slack-missing", "failed",
                        f"Binod couldn't read Slack in {misses} scans in a row; messages wait until it can (nothing is skipped)")
        return False
    meta_set(con, "scan_misses", 0)
    meta_set(con, "last_scan_epoch", time.time())
    meta_set(con, "last_scan", iso())

    # control canvas -> validated config (last good config stays on any error)
    md = res.get("canvas_markdown")
    if md:
        import canvas as cv
        new, errs = cv.parse(md, set(cfg["workflows"]))
        if errs:
            key = "canvas-errs:" + "|".join(errs)
            if not seen(con, key):
                mark_seen(con, key)
                notify(prof, "blocked", "Control canvas: fix these lines (last good settings stay in force)",
                       lines=["• " + e for e in errs[:15]])
        elif canvas_hold_blocks(con, prof, cfg, new):
            log("scan: canvas apply held until it shows the desk allowlist change")
        else:
            # The scan model copies the canvas text; apply a change only when two scans in a
            # row return identical settings, so a copying slip never changes policy.
            digest = json.dumps(new, sort_keys=True)
            if meta_get(con, "canvas_pending") == digest:
                apply_dashboard_config(con, prof, cfg, new)
                cfg = load_config()
            meta_set(con, "canvas_pending", digest)
    elif prof.get("control_canvas_id"):
        log(f"scan: canvas not read: {res.get('notes')}")
    for it in res.get("items", []):
        if is_stale(it, last - 90):
            log(f"scan: ignored an old {it['kind']} ({it['channel_id']}:{it['ts']})")
            continue
        key = f"slack:{it['channel_id']}:{it['ts']}"
        if seen(con, key):
            continue
        mark_seen(con, key)
        handle_item(con, prof, cfg, it)
    return True


def is_stale(it: dict, oldest: float) -> bool:
    """The scan reads older messages to find new thread replies; never act on the older ones."""
    if it["kind"] == "jira_mention":
        return False  # its ts is a comment id
    try:
        return float(it["ts"]) <= oldest
    except (TypeError, ValueError):
        return False


def notify_once(con, prof, key, status, headline):
    k = f"notified:{key}:{dt.date.today()}"
    if not seen(con, k):
        mark_seen(con, k)
        notify(prof, status, headline)


def apply_dashboard_config(con, prof, cfg, new: dict) -> None:
    new = {k: v for k, v in new.items() if k not in RUNTIME_KEYS + ("updated_at",)}
    old = json.loads(CONFIG_PATH.read_text()) if CONFIG_PATH.exists() else {}
    if json.dumps(new, sort_keys=True) == json.dumps(old, sort_keys=True):
        return
    save_config(new)
    changed = sorted(k for k in set(new) | set(old) if json.dumps(new.get(k), sort_keys=True) != json.dumps(old.get(k), sort_keys=True))
    log(f"config updated from control canvas: {changed}")
    if "slack_allowlist" in changed:
        sync_slack_allowlist(prof, new.get("slack_allowlist") or {})
    notify(prof, "ok", "Settings updated from the control canvas", lines=[", ".join(changed)], level="log")


def sync_slack_allowlist(prof, lists: dict, by: str = "user (control canvas)") -> None:
    """Mirror dashboard always/drafts lists into the Slack send-guard allowlist.
    self/once/used stay untouched; only the user edits the dashboard."""
    path_cmd = prof.get("slack_allowlist_path_cmd")
    if not path_cmd:
        return
    p = Path(subprocess.run(path_cmd, capture_output=True, text=True).stdout.strip())
    if not p.exists():
        return
    cur = json.loads(p.read_text())
    stamp = dt.date.today().isoformat()
    for k in ("always", "drafts"):
        if k in lists:
            prev = {e.get("id"): e for e in cur.get(k, [])}
            cur[k] = [{**prev.get(e["id"], {"granted": stamp, "by": by}), **{x: v for x, v in e.items() if v}}
                      for e in lists[k]]
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(cur, indent=2))
    os.chmod(tmp, 0o600)
    tmp.replace(p)
    log("slack allowlist synced from dashboard")


def review_thread(j):
    """(channel, thread ts) of the Slack message that asked for this mr-review, from the job's own record."""
    if j["workflow"] != "mr-review":
        return None
    p = json.loads(j["payload"] or "{}")
    ch, ts = p.get("channel_id"), p.get("thread_ts") or p.get("ts")
    return (ch, ts) if ch and ts and SLACK_ID_RE.match(str(ch)) else None


def job_grants(prof, jid: int, ids=(), reason: str = "", thread=None) -> None:
    """Write (ids given) or clear (no ids) a job's temporary grants in the Slack send-guard allowlist.
    The guard honours .job_grants[] only for that BINOD_JOB and before expires. thread=(channel, ts)
    adds a thread-scoped grant (reply in that thread only) for an mr-review job's pointer reply."""
    path_cmd = prof.get("slack_allowlist_path_cmd")
    if not path_cmd:
        return
    p = Path(subprocess.run(path_cmd, capture_output=True, text=True).stdout.strip())
    if not p.exists():
        return
    cur = json.loads(p.read_text())
    keep = [g for g in cur.get("job_grants", []) if str(g.get("job")) != str(jid)
            and g.get("expires", "") > iso()]
    exp = iso(now() + dt.timedelta(hours=3))
    keep += [{"id": i, "job": str(jid), "expires": exp, "by": "user (agent desk approve)",
              "reason": reason.strip()[:300]} for i in ids]
    if thread:
        keep += [{"id": thread[0], "job": str(jid), "thread_ts": thread[1], "expires": exp,
                  "by": "user standing rule (16 Dec 2026)", "reason": "mr-review pointer reply in the review-request thread"}]
    if keep == cur.get("job_grants", []):
        return
    cur["job_grants"] = keep
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(cur, indent=2))
    os.chmod(tmp, 0o600)
    tmp.replace(p)


QUIET_DONE = {"canvas-sync"}
SLACK_ID_RE = re.compile(r"^[UWCDG][A-Z0-9]{6,}$")


def apply_allowlist_changes(con, prof, changes: list, quote: str, jid: int) -> None:
    """Apply list changes the owner asked for in the agent desk. Only the watcher writes
    these files; jobs never can (the guard blocks Binod's own config and the allowlist)."""
    import canvas as cv
    full, saved = load_config(), (json.loads(CONFIG_PATH.read_text()) if CONFIG_PATH.exists() else {})
    stamp, done, errs, touched = dt.date.today().isoformat(), [], [], set()
    # A reply-list add is useless without the Slack send guard's grant too (job 70, 17 Dec 2026):
    # mirror every reply_in add of a conversation id into always. Removals are not mirrored, so
    # revoking Binod never revokes the owner's own standing grant.
    have = {(c.get("list"), str(c.get("id", "")).strip()) for c in changes}
    changes = list(changes) + [{**c, "list": "always"} for c in changes
                               if c.get("list") == "reply_in" and c.get("op") == "add"
                               and re.match(r"^[CDG]", str(c.get("id", "")).strip())
                               and ("always", str(c.get("id", "")).strip()) not in have]
    for ch in changes:
        key, cid, op = ch.get("list"), str(ch.get("id", "")).strip(), ch.get("op")
        if key not in cv.LISTS or op not in ("add", "remove") or not SLACK_ID_RE.match(cid):
            errs.append(f"skipped {op} {cid or '?'} on {key}: not a valid list change"); continue
        rows = cv.get_list(full, key)
        name = (ch.get("name") or "").strip() or cid
        if op == "add":
            row = {"id": cid, "name": name}
            if key in ("always", "drafts"):
                row["reason"] = (f'User ({stamp}) in the agent desk: "{quote.strip()[:300]}"'
                                 + (f" Scope: {ch['reason'].strip()[:200]}" if ch.get("reason") else ""))
            rows = [r for r in rows if r.get("id") != cid] + [row]
            done.append(f"+ {name} ({cid}) → {cv.LISTS[key][1]}")
        else:
            if not any(r.get("id") == cid for r in rows):
                errs.append(f"{name} ({cid}) was not on {cv.LISTS[key][1]}"); continue
            rows = [r for r in rows if r.get("id") != cid]
            done.append(f"− {name} ({cid}) from {cv.LISTS[key][1]}")
        path = cv.LISTS[key][0]
        for tgt in (full, saved):
            cur = tgt
            for k in path[:-1]:
                cur = cur.setdefault(k, {})
            cur[path[-1]] = rows
        touched.add(key)
    if touched:
        save_config({k: v for k, v in saved.items() if k not in RUNTIME_KEYS})
        if touched & {"always", "drafts"}:
            sync_slack_allowlist(prof, full.get("slack_allowlist") or {}, by="user (agent desk)")
        start_canvas_sync(con, prof, load_config(), touched, jid)
    log(f"allowlist from desk (job {jid}): {done} {errs}")
    notify(prof, "ok" if done else "blocked", "Allowlist updated from the desk" if done else "Allowlist not changed",
           lines=done + errs + (["The control canvas is being updated to match; canvas edits wait until it is."] if touched else []))


def start_canvas_sync(con, prof, cfg, keys: set, jid: int) -> None:
    import canvas as cv
    if not prof.get("control_canvas_id"):
        return
    tables = {k: cv.table_md(cfg, k) for k in sorted(keys)}
    meta_set(con, "canvas_sync_hold", {"keys": sorted(keys), "since": iso()})
    text = ("Update Binod's control canvas " + prof["control_canvas_id"] + " so these lists match Binod's settings. "
            "Read the canvas, find the section holding each table below (the table right under the named heading), "
            "and replace each of those sections with the exact table given, byte for byte, in ONE slack_update_canvas call "
            "with edit_type replace. Change nothing else. Read the canvas back to check, then finish done.\n\n"
            + "\n\n".join(f"Heading: {cv.LISTS[k][1]}\nTable:\n{t}" for k, t in tables.items()))
    enqueue(con, prof, cfg, "canvas-sync", f"canvas:{jid}", source="binod",
            payload={"text": text, "canvas_blocks": [cv.block_hash(t) for t in tables.values()]}, force=True)


def canvas_hold_blocks(con, prof, cfg, new: dict) -> bool:
    """True while the canvas still lacks a desk allowlist change (applying it would undo the change)."""
    import canvas as cv
    hold = meta_get(con, "canvas_sync_hold")
    if not hold:
        return False
    ids = lambda c, k: sorted(r.get("id") for r in cv.get_list(c, k))
    if all(ids(new, k) == ids(cfg, k) for k in hold["keys"]):
        meta_set(con, "canvas_sync_hold", None)
        return False
    if hold["since"] < iso(now() - dt.timedelta(minutes=30)):
        notify_once(con, prof, "canvas-sync-stuck", "blocked",
                    "The control canvas still lacks your desk allowlist change; canvas edits are on hold. "
                    "Copy the change onto the canvas, or reply `canvas reset` to let the canvas win.")
    return True


AGENT_POST_RE = re.compile(r"auto-reply from Agent|^\s*:(robot_face|binod|agent-[a-z0-9_-]+):", re.I)
HELP_MAX_PER_THREAD = 6  # channel-help jobs per thread per day


MR_URL_RE = re.compile(r"https://[^\s|>]+/-/merge_requests/\d+")


def handle_item(con, prof, cfg, it: dict) -> None:
    kind = it["kind"]
    review_chans = {c["id"] for c in cfg.get("watch_channels", []) if c.get("purpose") in ("review-requests", "all")}
    help_chans = {c["id"] for c in cfg.get("watch_channels", []) if c.get("purpose") == "all"}
    if kind in ("mention", "review_request") and it.get("channel_id") in review_chans and not it.get("mr_url"):
        m = MR_URL_RE.search(it.get("text") or "")
        if m and re.search(r"\breview", it.get("text") or "", re.I):
            it = {**it, "kind": "review_request", "mr_url": m.group(0)}  # the scan filed a review ask as a mention
            kind = "review_request"
    payload = {k: it.get(k) for k in ("channel_id", "ts", "thread_ts", "from_id", "from_name", "text", "permalink")}
    if kind == "desk_command":
        if it.get("from_id") != prof["slack_user_id"]:
            return
        handle_command(con, prof, cfg, it.get("text", ""), payload, source="desk")
    elif kind == "review_request" and it.get("mr_url"):
        if not payload.get("thread_ts"):
            payload["thread_ts"] = payload.get("ts")
        url = it["mr_url"].split("#")[0].rstrip("/")
        asked = iso(dt.datetime.fromtimestamp(float(it["ts"]), dt.timezone.utc))
        if con.execute("SELECT 1 FROM jobs WHERE lock=? AND status='done' AND started > ?", (f"mr-review:{url}", asked)).fetchone():
            log(f"review request {it['ts']} already covered by a review started after it: {url}"); return
        # Keyed by message, not only by MR, so asking again for the same MR runs again.
        enqueue(con, prof, cfg, "mr-review", url,
                key=f"review-slack:{it['mr_url']}:{it['ts']}", source="slack", payload=payload)
    elif kind in ("help_request", "mention") and it.get("channel_id") in help_chans:
        # Help in a team channel (like a teammate): answer in the thread when sure and harmless,
        # otherwise the exact reply comes to the desk for approval.
        if AGENT_POST_RE.search(it.get("text") or ""):
            return  # never answer another agent's (or our own) post: no agent ping-pong
        if any(x.get("id") == it.get("from_id") for x in cfg["people"].get("deny", [])):
            log(f"ignored help from denied {it.get('from_name')}"); return
        thread = it.get("thread_ts") or it["ts"]
        day_key = f"help-count:{it['channel_id']}:{thread}:{dt.date.today()}"
        n = (meta_get(con, day_key) or 0) + 1
        if n > HELP_MAX_PER_THREAD:
            log(f"help cap reached for thread {thread}"); return
        meta_set(con, day_key, n)
        payload["thread_ts"] = thread
        target = f"{it['channel_id']}:{thread}"
        # A follow-up while a reply is being worked on runs after it (the lock makes it wait) and
        # reads the whole thread; one waiting job per thread is enough.
        if con.execute("SELECT 1 FROM jobs WHERE lock=? AND status IN ('queued','shadow')", (f"channel-help:{target}",)).fetchone():
            log(f"help follow-up folded into the waiting job for {target}"); return
        enqueue(con, prof, cfg, "channel-help", target, source="slack", payload=payload, force=True)
    elif kind in ("dm", "mention", "help_request", "jira_mention"):
        watched = {c["id"] for c in cfg.get("watch_channels", []) if c.get("purpose") in ("questions", "all")}
        uid = it.get("from_id") or ""
        if any(x.get("id") == uid for x in cfg["people"].get("deny", [])):
            log(f"ignored {kind} from denied {it.get('from_name')}"); return
        # Watched channels are handled for anyone not denied; DMs and mentions elsewhere
        # only for people the user allowed (default: nobody).
        if not (kind == "mention" and it.get("channel_id") in watched) and not person_allowed(cfg, uid):
            log(f"ignored {kind} from unlisted {it.get('from_name')}"); return
        target = it.get("permalink") or f"{it['channel_id']}:{it['ts']}"
        enqueue(con, prof, cfg, "slack-ask", target, source=kind, payload=payload)


DESK_RE = re.compile(r"^\s*(approve|go|play|send|reject|no|run|pause|resume|status|mode|login|why|activity|logs|bugs?|fixed|wontfix|ship(?:[\s-]?it)?|review|cancel|canvas)(?![\w-])\s*(.*)$", re.I | re.S)
JIRA_KEY_RE = re.compile(r"\b([A-Z][A-Z0-9]+-\d+)\b")


ALLOWLIST_RE = re.compile(r"\b(allow[\s-]?list|white[\s-]?list|deny[\s-]?list|black[\s-]?list|block[\s-]?list|"
                          r"reply[\s-]?list|may reply in|send list|people (allow|deny))", re.I)


def handle_command(con, prof, cfg, text: str, payload: dict, source: str) -> None:
    text = (text or "").strip()
    m = DESK_RE.match(text)
    obs.emit("desk_command", verb=(m.group(1).lower() if m else "free_text"), source=source)
    verb, rest = (m.group(1).lower(), m.group(2).strip()) if m else ("", text)
    verb = "ship" if verb.startswith("ship") else verb
    num = re.match(r"#?(\d+)\b", rest)
    key = JIRA_KEY_RE.search(rest.upper()) if verb == "ship" else None
    if verb in ("approve", "go", "play", "send") and num:
        approve(con, prof, int(num.group(1)))
    elif verb in ("approve", "go", "play", "send") and len(rest) <= 20:
        # A bare "send" / "approve" means the one job waiting, if there is exactly one.
        waiting = con.execute("SELECT id, workflow, target FROM jobs WHERE status='awaiting_approval' ORDER BY id").fetchall()
        if len(waiting) == 1:
            approve(con, prof, waiting[0]["id"])
        else:
            notify(prof, "blocked", f"{len(waiting)} jobs are waiting; say which one",
                   lines=[f"`approve {w['id']}`: {w['workflow']} {short(w['target'])}" for w in waiting] or ["Nothing is waiting."])
    elif verb in ("reject", "no", "cancel") and num:
        reject(con, prof, int(num.group(1)))
    elif verb == "run" and num:
        promote(con, prof, int(num.group(1)))
    elif verb == "resume" and num:
        # Continue a job that finished blocked or failed, in its own session, once the owner unblocked it.
        jid = int(num.group(1))
        extra = rest[num.end():].strip()
        n = con.execute("UPDATE jobs SET status='queued', finished=NULL, prompt=? WHERE id=? AND status IN ('blocked','failed') "
                        "AND session_id IS NOT NULL",
                        ("The user says you're unblocked" + (f": \"{extra}\"" if extra else "") +
                         ". Continue where you left off. Same rules; finish with a verdict.", jid)).rowcount
        con.commit()
        notify(prof, "ok" if n else "blocked", f"#{jid} resumed" if n else f"#{jid} isn't blocked or failed")
    elif verb == "why" and num:
        jid = int(num.group(1))
        card = fl.latest(con, jid)
        j = con.execute("SELECT * FROM jobs WHERE id=?", (jid,)).fetchone()
        if not j:
            notify(prof, "blocked", f"No job #{jid}")
        elif card:
            notify(prof, "waiting", f"Why #{jid} {j['workflow']} · {short(j['target'])} is {j['status']}", lines=fl.lines(dict(card)))
        else:
            sig = fl.signals(STATE, j, [])
            notify(prof, "ok", f"#{jid} {j['workflow']} is {j['status']}: no failure recorded",
                   lines=[(j["summary"] or "")[:600]] + [f"Signal: {fl.LABEL[c]}: `{e[:200]}`" for c, e in sig[:3]])
    elif verb == "login":
        names = [rest.split()[0]] if rest else list(prof.get("logins") or {})
        for n in names:
            start_login(con, prof, n)
    elif verb == "pause":
        set_cfg(prof, paused=True); notify(prof, "ok", "Paused. Running jobs finish; nothing new starts.")
    elif verb == "resume":
        set_cfg(prof, paused=False); notify(prof, "ok", "Resumed.")
    elif verb == "mode" and rest in ("shadow", "live"):
        set_cfg(prof, mode=rest); notify(prof, "ok", f"Mode: {rest}")
    elif verb == "canvas" and rest == "reset":
        meta_set(con, "canvas_sync_hold", None); notify(prof, "ok", "Canvas hold cleared: the canvas wins from the next scan.")
    elif verb == "bugs" or (verb == "bug" and not rest.strip()):
        rows = iss.open_issues(con, 15)
        notify(prof, "ok", f"Binod issues: {len(rows)} open or proposed", lines=[iss.line(r) for r in rows] or ["none"])
    elif verb == "bug":
        iid = iss.file(con, "manual", rest.strip()[:200], key=rest.strip(), evidence=rest.strip())
        notify(prof, "ok", f"Filed B{iid}; the daily improvement run will look at it")
    elif verb in ("fixed", "wontfix") and re.match(r"[Bb]?\d+", rest):
        m2 = re.match(r"[Bb]?(\d+)\s*(.*)", rest)
        ok = iss.set_status(con, int(m2.group(1)), verb, fixed_in=m2.group(2) or None, notes=m2.group(2) or None)
        con.commit()
        notify(prof, "ok" if ok else "blocked", f"B{m2.group(1)} {'marked ' + verb if ok else 'not found'}")
    elif verb in ("activity", "logs"):
        n = int(rest) if rest.strip().isdigit() else 15
        try:
            rows = [json.loads(x) for x in (STATE / "activity.jsonl").read_text().splitlines()[-200:]]
        except OSError:
            rows = []
        rows = [r for r in rows if r.get("level") == "log"][-min(n, 40):]
        notify(prof, "ok", f"Last {len(rows)} log-only events (not posted here)",
               lines=[f"{r['at'][5:16].replace('T', ' ')} {r['headline']}" for r in rows] or ["none"])
    elif verb == "status":
        s = status_snapshot(con, load_config())
        lines = [f"mode {s['mode']} · paused {s['paused']} · plan usage {s['plan_usage']}"]
        lines += [f"#{j['id']} {j['workflow']} {short(j['target'])}: {j['status']}" for j in s["jobs"][:10]]
        notify(prof, "ok", "Binod status", lines=lines)
    elif verb == "ship" and key:
        enqueue(con, prof, cfg, "ship-it", key.group(1), source=source, payload={**payload, "text": text}, force=True)
    elif verb == "review" and rest.startswith("http"):
        enqueue(con, prof, cfg, "mr-review", rest.split()[0], source=source, payload=payload, force=True)
    elif ALLOWLIST_RE.search(text):
        # List changes are worked out by a read-only job and applied by the watcher itself.
        enqueue(con, prof, cfg, "allowlist", f"desk:{payload.get('ts') or uuid.uuid4().hex[:8]}",
                source=source, payload={**payload, "text": text}, force=True)
    elif (ref := re.match(r"#(\d+)\b", text)) and follow_up(con, prof, int(ref.group(1)), text):
        pass  # a message about job #N goes into that job's own session, like a follow-up in the terminal
    elif text:
        # Free text: a full worker session handles it like a prompt typed in the terminal.
        enqueue(con, prof, cfg, "command", f"desk:{payload.get('ts') or uuid.uuid4().hex[:8]}",
                source=source, payload={**payload, "text": text}, force=True)


def follow_up(con, prof, jid: int, text: str) -> bool:
    """Send the owner's desk message into job #jid's session instead of starting a parallel job
    that would work the same branch (jobs 75/78, 17 Dec 2026). False if the job can't take it."""
    j = con.execute("SELECT * FROM jobs WHERE id=?", (jid,)).fetchone()
    if not j or not j["session_id"] or j["status"] in ("rejected",):
        return False
    msg = (f"The owner wrote in the agent desk about this job: \"{text}\"\n"
           "Answer it and act on it, continuing the whole workflow from where you are. Permissions are unchanged: "
           "if it needs one you don't have, finish needs_approval. Same rules; finish with a verdict.")
    waiting_login = j["status"] == "blocked" and (json.loads(j["payload"] or "{}").get("needs_login") or [])
    if j["status"] in ("running", "queued") or waiting_login:
        p = json.loads(j["payload"] or "{}")
        p.setdefault("followups", []).append(text)
        con.execute("UPDATE jobs SET payload=? WHERE id=?", (json.dumps(p), jid)); con.commit()
        notify(prof, "ok", f"#{jid} is waiting for your {', '.join(waiting_login)} login; I'll pass your message on after it"
               if waiting_login else f"#{jid} is working; I'll pass your message on when this run ends")
        return True
    rel = related_jobs(con, j)
    con.execute("UPDATE jobs SET status='queued', finished=NULL, prompt=? WHERE id=?", (msg, jid)); con.commit()
    notify(prof, "ok", f"Passed to #{jid}; it carries on from where it was",
           lines=[f"Also on this change: " + ", ".join(f"#{r['id']} {r['workflow']}" for r in rel) +
                  ". I've told it not to repeat their work."] if rel else [])
    return True


def set_cfg(prof, **kv):
    """Runtime switches (paused, mode). The dashboard shows them from status/main."""
    STATE.mkdir(parents=True, exist_ok=True)
    rt = json.loads(RUNTIME_PATH.read_text()) if RUNTIME_PATH.exists() else {}
    rt.update({k: v for k, v in kv.items() if k in RUNTIME_KEYS})
    RUNTIME_PATH.write_text(json.dumps(rt))


# ───────────────────────── approvals ─────────────────────────

def approve(con, prof, jid: int):
    j = con.execute("SELECT * FROM jobs WHERE id=?", (jid,)).fetchone()
    if not j or j["status"] != "awaiting_approval":
        notify(prof, "blocked", f"#{jid} is not waiting for approval"); return
    wf = load_config()["workflows"][j["workflow"]]
    p = json.loads(j["payload"] or "{}")
    if j["workflow"] == "allowlist" and p.get("allowlist_pending"):
        apply_allowlist_changes(con, prof, p.pop("allowlist_pending"), p.get("text", ""), jid)
        con.execute("UPDATE jobs SET status='done', finished=?, payload=? WHERE id=?", (iso(), json.dumps(p), jid))
        con.commit()
        return
    plays = p.pop("play_pending", None) or []
    extra = {"ci_play"} if plays else set()
    # The owner's approval is the override (17 Dec 2026): the job may send to the Slack
    # conversations its ask names, in Binod's guard and the Slack send guard, until it finishes.
    grant = sorted(set(re.findall(r"\b([CDG](?=[A-Z]*\d)[A-Z0-9]{8,})\b", j["approval_ask"] or "")))
    if grant:
        p["send_grant"] = grant
        extra |= {"slack_send"}
        job_grants(prof, jid, grant, j["approval_ask"] or "")
    p["play_jobs"] = [x["id"] for x in plays]
    allow = ",".join(sorted(set(filter(None, (j["allow"] or "").split(","))) | set(wf.get("allow", []))
                            | set(wf.get("approve_allow", [])) | extra))
    con.execute("UPDATE jobs SET status='queued', allow=?, prompt=?, payload=? WHERE id=?",
                (allow, f"APPROVED by the user. Do exactly what you asked approval for: {j['approval_ask']}\n"
                        + (f"You may play only CI job(s) {', '.join(map(str, p['play_jobs']))}, once each.\n" if plays else "")
                        + "Then finish with your verdict as before.", json.dumps(p), jid))
    con.commit()
    notify(prof, "ok", f"#{jid} approved, resuming" + (f" (may send in {', '.join(grant)})" if grant else ""))


def reject(con, prof, jid: int):
    con.execute("UPDATE jobs SET status='rejected', finished=? WHERE id=? AND status IN ('awaiting_approval','queued','sleeping','shadow')", (iso(), jid))
    con.commit()
    notify(prof, "ok", f"#{jid} rejected")


def promote(con, prof, jid: int):
    """Run a job that shadow mode or notify-only autonomy held back."""
    n = con.execute("UPDATE jobs SET status='queued' WHERE id=? AND status IN ('shadow','notified')", (jid,)).rowcount
    if not n:  # an expired job: run it again, from its own session when it has one
        n = con.execute("UPDATE jobs SET status='queued', finished=NULL, prompt=CASE WHEN session_id IS NULL THEN NULL ELSE ? END "
                        "WHERE id=? AND status='expired'",
                        ("This job expired while waiting and the owner asked to run it again. Things may have moved on: "
                         "re-check the current state first, then continue the workflow and finish with a verdict.", jid)).rowcount
    con.commit()
    notify(prof, "ok" if n else "blocked", f"#{jid} queued" if n else f"#{jid} can't be run again (not held back or expired)")


# ───────────────────────── workers ─────────────────────────

WORKER_SCHEMA = {
    "type": "object",
    "required": ["status", "summary"],
    "properties": {
        "status": {"enum": ["done", "waiting", "needs_approval", "blocked", "failed"]},
        "summary": {"type": "string", "description": "<=5 short bullets, Slack mrkdwn"},
        "recheck_in_s": {"type": ["integer", "null"]},
        "approval_ask": {"type": ["string", "null"], "description": "exactly what will happen on approval"},
        "issue_updates": {"type": "array", "description": "binod-improve only: what you found per Binod issue",
                          "items": {"type": "object", "required": ["id", "status"], "properties": {
                              "id": {"type": "string"}, "status": {"enum": ["open", "proposed", "wontfix"]},
                              "root_cause": {"type": "string"}, "proposed_fix": {"type": "string"},
                              "proposal": {"type": "string", "description": "path of the proposal .md (with its .patch beside it)"},
                              "notes": {"type": "string"}}}},
        "for_owner": {"type": ["string", "null"], "description": "with done: one line on what the owner must do or should know "
                      "(a draft to send, a tag to create, an MR to approve, something posted or pushed for them). "
                      "null when nothing happened that needs them; the job then stays out of the agent desk."},
        "links": {"type": "array", "items": {"type": "object", "properties": {"label": {"type": "string"}, "url": {"type": "string"}}}},
        "allowlist_changes": {"type": "array", "description": "allowlist workflow only: the exact list changes the user asked for",
                              "items": {"type": "object", "required": ["op", "list", "id"], "properties": {
                                  "op": {"enum": ["add", "remove"]},
                                  "list": {"enum": ["reply_in", "always", "drafts", "people_allow", "people_deny"]},
                                  "id": {"type": "string"}, "name": {"type": "string"}, "reason": {"type": "string"}}}},
        "failure": fl.schema(),
        "needs_login": {"type": "array", "items": {"type": "string"},
                        "description": "with blocked: the expired logins that stopped you, by name (e.g. aws); Binod gets the owner logged in and resumes you"},
        "play_jobs": {"type": "array", "description": "with needs_approval: the manual CI jobs to play on approval",
                      "items": {"type": "object", "required": ["id"], "properties": {
                          "id": {"type": "integer"}, "name": {"type": "string"}, "project": {"type": "string"},
                          "url": {"type": "string"}}}},
    },
}


class _Keep(dict):
    def __missing__(self, k):
        log(f"prompt placeholder {{{k}}} has no value (prompt newer than the running code?)")
        return "{" + k + "}"


def fill(tmpl: str, **kw) -> str:
    """str.format that leaves unknown {placeholders} as they are. Prompt files are read on every use
    but the code only at start, so a prompt edited with a new placeholder used to crash the watcher
    loop until a restart (KeyError 'search_after' on 22 Dec, 'jira_account_id' on 23 Dec 2026)."""
    return tmpl.format_map(_Keep(kw))


def build_prompt(cfg, j) -> str:
    wf = cfg["workflows"][j["workflow"]]
    p = json.loads(j["payload"] or "{}")
    tmpl = load_profile().get("workflow_prompts", {}).get(j["workflow"]) or wf["prompt"]
    thread = p.get("permalink") or (f"Slack channel {p['channel_id']}, thread ts {p.get('thread_ts') or p.get('ts')}"
                                    if p.get("channel_id") and p.get("ts") else "")
    return fill(tmpl, target=j["target"], text=p.get("text", ""), permalink=thread,
                               from_name=p.get("from_name", ""), channel_id=p.get("channel_id", ""),
                               ts=p.get("ts", ""), thread_ts=p.get("thread_ts") or p.get("ts", ""),
                               review_channels=", ".join(f"{c.get('name', '')} ({c['id']})" for c in cfg.get("watch_channels", [])
                                                         if c.get("purpose") in ("review-requests", "all")) or "the team's review channel")


def run_claude(prompt, *, model, schema, allowed=None, permission_mode="bypassPermissions", name=None,
               session_id=None, resume=None, job_env=None, timeout=3600, log_name="job", system=None):
    prof = load_profile()
    cmd = [prof.get("claude_bin", "claude"), "-p", prompt, "--model", model, "--output-format", "stream-json", "--verbose",
           "--json-schema", json.dumps(schema), "--permission-mode", permission_mode,
           "--permission-prompts", "none", "--settings", str(HERE / "worker-settings.json")]
    if allowed:
        cmd += ["--allowedTools", allowed]
    if name:
        cmd += ["--name", name]
    if resume:
        cmd += ["--resume", resume]
    elif session_id:
        cmd += ["--session-id", session_id]
    if system:
        cmd += ["--append-system-prompt", system]
    env = {**os.environ, **profile_env(prof), **obs.otel_env(0, log_name.split("-")[0]), **(job_env or {})}
    logf = LOGS / f"{log_name}.json"
    try:
        r = subprocess.run(cmd, cwd=os.path.expanduser(prof.get("work_dir", "~")), env=env, capture_output=True,
                           text=True, timeout=timeout, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        log(f"{log_name}: timeout after {timeout}s")
        return None
    logf.write_text(r.stdout + ("\n--- stderr ---\n" + r.stderr if r.stderr else ""))
    us.record_lines(STATE, r.stdout)
    data = stream_result(r.stdout)
    if not data:
        log(f"{log_name}: exit {r.returncode}, unparseable output; see {logf}")
        return None
    structured = data.get("structured_output")
    if structured is None:
        try:
            structured = json.loads(re.search(r"\{.*\}", data.get("result", ""), re.S).group(0))
        except Exception:  # noqa: BLE001
            structured = None
    return {"raw": data, "structured": structured, "cost": data.get("total_cost_usd", 0) or 0,
            "turns": data.get("num_turns", 0) or 0, "session_id": data.get("session_id")}


def profile_env(prof) -> dict:
    d = prof.get("disclosure", {})
    return {"AGENT_DISCLOSURE": d.get("markdown", ""), "BINOD_DISCLOSURE_SLACK": d.get("slack", ""),
            "BINOD_DISCLOSURE_MARKER": d.get("marker", "Agent Binod"),
            "BINOD_DASHBOARD_SLUG": prof.get("dashboard_slug") or "", "BINOD_STATE": str(STATE),
            "BINOD_REACTION": prof.get("reaction") or "robot_face",
            # Stop retrying on spend-limit 429s and report usage_limit.resets_at in api_retry events.
            "CLAUDE_CODE_RETRY_WATCHDOG": "1",
            "BINOD_HOOKS": str(HERE / "hooks")}


def worker_cmd(prof, cfg, j) -> tuple[list[str], dict, str]:
    """Build the argv for a worker (run non-blocking with Popen)."""
    wf = cfg["workflows"][j["workflow"]]
    system = fill((HERE / "prompts/worker.md").read_text(),
        job_id=j["id"], workflow=j["workflow"], allow=j["allow"] or "(read-only: no external writes)",
        approve_allow=",".join(sorted(set(wf.get("allow", [])) | set(wf.get("approve_allow", [])))) or "(none)",
        owner=prof.get("owner_name", "the user"), reaction=prof.get("reaction") or "robot_face")
    if wf.get("autonomy") == "approve" and not j["prompt"]:
        system += ("\nThis workflow is set to 'approve': do all the preparation, then finish with needs_approval "
                   "before any push, post or send.\n")
    system += related_note(related_jobs(sqlite_ro(), j))
    resume = j["session_id"] if j["prompt"] else None
    prompt = j["prompt"] or build_prompt(cfg, j)
    sid = j["session_id"] or str(uuid.uuid4())
    cmd = [prof.get("claude_bin", "claude"), "-p", prompt, "--model", wf.get("model", "opus"),
           "--output-format", "stream-json", "--verbose", "--json-schema", json.dumps(WORKER_SCHEMA),
           "--permission-mode", cfg.get("worker_permission_mode", "bypassPermissions"),
           "--permission-prompts", "none", "--settings", str(HERE / "worker-settings.json"),
           "--append-system-prompt", system]
    cmd += ["--resume", resume] if resume else ["--session-id", sid, "--name", f"Binod #{j['id']} · {j['workflow']} · {short(j['target'])}"]
    env = {**os.environ, **profile_env(prof), "BINOD_JOB": str(j["id"]), "BINOD_WORKFLOW": j["workflow"],
           "BINOD_ALLOW": j["allow"] or "",
           "BINOD_REVIEW_THREAD": ":".join(review_thread(j) or ()),
           **obs.otel_env(j["id"], j["workflow"]),
           "BINOD_PLAY_JOBS": ",".join(str(x) for x in json.loads(j["payload"] or "{}").get("play_jobs") or []),
           "BINOD_SEND_ALLOW": ",".join([c["id"] for c in cfg.get("binod_send", []) if c.get("id")]
                                        + (json.loads(j["payload"] or "{}").get("send_grant") or [])),
           "BINOD_SEND_GRANT": ",".join(json.loads(j["payload"] or "{}").get("send_grant") or []),
           "BINOD_CANVAS_ID": prof.get("control_canvas_id") or "",
           "BINOD_CANVAS_BLOCKS": ",".join(json.loads(j["payload"] or "{}").get("canvas_blocks") or [])}
    return cmd, env, sid


BRANCH_WRITERS = {"mr-comments", "mr-conflicts", "mr-pipeline"}
# Jobs that may re-bump an app version: one at a time per project, so two MRs never claim the same number.
VERSION_BUMPERS = {"mr-conflicts"}


def project_of(target: str) -> str:
    return (target or "").split("/-/merge_requests/")[0]

RUNNING: dict[int, tuple[subprocess.Popen, float, Path]] = {}


KILLED: dict = {}  # job id -> why the watcher killed it (for its failure card)


def dispatch(con, prof, cfg) -> None:
    # finish
    for jid, (proc, started, logf) in list(RUNNING.items()):
        read_stream(jid, logf)
    gate, why, until = usage_gate(con, prof, cfg)
    if gate == "stop":
        for jid, (proc, started, logf) in RUNNING.items():
            if jid not in USAGE_STOPPED and proc.poll() is None:
                proc.kill(); log(f"job {jid} stopped at the plan limit ({why})")
                USAGE_STOPPED[jid] = until or time.time() + 3600
    for jid, (proc, started, logf) in list(RUNNING.items()):
        timeout = cfg["workflows"].get(con.execute("SELECT workflow FROM jobs WHERE id=?", (jid,)).fetchone()["workflow"], {}).get("timeout_min", 60) * 60
        if proc.poll() is None:
            if time.time() - started > timeout:
                proc.kill(); log(f"job {jid} killed after {timeout}s")
                KILLED[jid] = f"killed after {timeout // 60} min (the workflow's timeout)"
            continue
        del RUNNING[jid]
        finish(con, prof, jid, logf)
    # wake sleepers
    con.execute("UPDATE jobs SET status='queued' WHERE status='sleeping' AND wake_at <= ?", (iso(),))
    con.commit()
    if cfg.get("paused") or gate != "ok":
        return  # at the hold line no new job starts; only included plan usage is ever used
    free = cfg.get("max_workers", 3) - len(RUNNING)
    if free <= 0:
        return
    running = con.execute("SELECT lock, workflow, target FROM jobs WHERE status='running'").fetchall()
    busy = {r["lock"] for r in running}
    # Jobs that change an MR's branch take turns on the same MR, whatever the workflow.
    branch_busy = {r["target"] for r in running if r["workflow"] in BRANCH_WRITERS}
    bump_busy = {project_of(r["target"]) for r in running if r["workflow"] in VERSION_BUMPERS}
    for j in con.execute("SELECT * FROM jobs WHERE status='queued' ORDER BY id").fetchall():
        if free <= 0:
            break
        if j["lock"] in busy or (j["workflow"] in BRANCH_WRITERS and j["target"] in branch_busy):
            continue
        if j["workflow"] in VERSION_BUMPERS and project_of(j["target"]) in bump_busy:
            continue
        wf = cfg["workflows"].get(j["workflow"], {})
        if wf.get("work_hours_only") and not in_work_hours(cfg):
            continue
        path = mr_api_path(j["target"]) if j["workflow"] == "mr-review" and not j["attempts"] else None
        if path:
            # The head this review starts from (not a resume's); a later push makes the sensors fire again.
            try:
                meta_set(con, f"reviewed-sha:{j['target']}", glab(path)["sha"])
            except (RuntimeError, subprocess.TimeoutExpired) as e:
                log(str(e))
        cmd, env, sid = worker_cmd(prof, cfg, j)
        rt = review_thread(j)
        if rt and "slack_send" in (j["allow"] or ""):
            grant = json.loads(j["payload"] or "{}").get("send_grant") or []
            job_grants(prof, j["id"], grant, "approve", thread=rt)
        logf = LOGS / f"job-{j['id']}-{j['attempts'] + 1}.json"
        out, err = open(logf, "w"), open(logf.with_suffix(".err"), "w")
        proc = subprocess.Popen(cmd, cwd=os.path.expanduser(prof.get("work_dir", "~")), env=env, stdout=out,
                                stderr=err, stdin=subprocess.DEVNULL, start_new_session=True)
        RUNNING[j["id"]] = (proc, time.time(), logf)
        con.execute("UPDATE jobs SET status='running', session_id=?, started=COALESCE(started,?), attempts=attempts+1, pid=?, prompt=NULL WHERE id=?",
                    (sid, iso(), proc.pid, j["id"]))
        con.commit()
        busy.add(j["lock"]); free -= 1
        if j["workflow"] in BRANCH_WRITERS:
            branch_busy.add(j["target"])
        if j["workflow"] in VERSION_BUMPERS:
            bump_busy.add(project_of(j["target"]))
        log(f"job {j['id']} started pid {proc.pid}")
        obs.emit("job_started", job=j["id"], workflow=j["workflow"], target=j["target"], source=j["source"],
                 attempt=j["attempts"] + 1, resumed=bool(j["prompt"]))


def finish(con, prof, jid, logf: Path) -> None:
    j = con.execute("SELECT * FROM jobs WHERE id=?", (jid,)).fetchone()
    text = logf.read_text()
    STREAM_OFFSETS.pop(jid, None)
    us.record_lines(STATE, text[-200000:])
    data = stream_result(text)
    if jid in USAGE_STOPPED:
        until = USAGE_STOPPED.pop(jid)
        con.execute("UPDATE jobs SET status='sleeping', wake_at=?, pid=NULL, cost_usd=?, prompt=? WHERE id=?",
                    (iso(dt.datetime.fromtimestamp(until + 120, dt.timezone.utc)), (j["cost_usd"] or 0) + (data.get("total_cost_usd") or 0),
                     "Binod stopped you at the subscription's usage limit and the limit has now reset. Check what you "
                     "had already done (a step may have half-finished), then continue where you left off. Same rules; "
                     "finish with a verdict.", jid))
        con.commit()
        log(f"job {jid} -> sleeping until the plan limit resets")
        return
    v = data.get("structured_output")
    if v is None:
        try:
            v = json.loads(re.search(r"\{.*\}", data.get("result", ""), re.S).group(0))
        except Exception:  # noqa: BLE001
            err = logf.with_suffix(".err")
            tail = " ".join((err.read_text(errors="replace") if err.exists() else "").split())[-200:]
            v = {"status": "failed", "summary": f"No verdict; see {logf.name}",
                 "no_verdict": f"no verdict (exit output: {tail or 'empty'})"}
    cost = (j["cost_usd"] or 0) + (data.get("total_cost_usd") or 0)
    status = v.get("status", "failed")
    links = [(l.get("label", "link"), l["url"]) for l in v.get("links") or [] if str(l.get("url", "")).startswith("https://")]
    upd = dict(summary=v.get("summary", ""), cost_usd=cost, turns=(j["turns"] or 0) + (data.get("num_turns") or 0),
               links=json.dumps(links), approval_ask=v.get("approval_ask"))
    head = f"#{jid} {j['workflow']} · {short(j['target'])}"
    facts = [x for x in (KILLED.pop(jid, None), v.get("no_verdict")) if x]
    try:
        card = fl.build(con, STATE, j, {**v, "status": status}, facts)
    except Exception as e:  # noqa: BLE001
        card = None
        log(f"failure card for job {jid} failed: {e!r}")
    card_lines = fl.lines(card) if card else []
    fups = json.loads(j["payload"] or "{}").get("followups") or []
    if fups and status in ("done", "blocked", "failed", "waiting"):
        p = json.loads(j["payload"] or "{}"); p["followups"] = []
        con.execute("UPDATE jobs SET payload=? WHERE id=?", (json.dumps(p), jid)); con.commit()
        j = con.execute("SELECT * FROM jobs WHERE id=?", (jid,)).fetchone()
        status, v = "waiting", {**v, "recheck_in_s": 60}
        v["summary"] = v.get("summary", "")  # resumes in a minute with the owner's messages
        meta_set(con, f"followup-{jid}", fups)
    changes = v.get("allowlist_changes") or []
    if j["workflow"] == "allowlist" and changes and j["source"] == "desk":
        p = json.loads(j["payload"] or "{}")
        if status == "done":
            apply_allowlist_changes(con, prof, changes, p.get("text", ""), jid)
        elif status == "needs_approval":
            p["allowlist_pending"] = changes
            con.execute("UPDATE jobs SET payload=? WHERE id=?", (json.dumps(p), jid))
            j = con.execute("SELECT * FROM jobs WHERE id=?", (jid,)).fetchone()
    applied = apply_issue_updates(con, j, v)
    if applied:
        log(f"job {jid} issue updates: {', '.join(applied)}")
    if status == "done" and j["workflow"] in QUIET_DONE:
        con.execute("UPDATE jobs SET status='done', finished=?, summary=?, cost_usd=? WHERE id=?",
                    (iso(), v.get("summary", ""), cost, jid))
        con.commit()
        log(f"job {jid} -> done (${cost:.2f})")
        return
    if status == "waiting" and (j["attempts"] or 0) < 40:
        wake = now() + dt.timedelta(seconds=max(60, min(3600, v.get("recheck_in_s") or 300)))
        fu = meta_get(con, f"followup-{jid}", None)
        upd.update(status="sleeping", wake_at=iso(wake),
                   prompt=("The owner wrote in the agent desk while you were working: "
                           + " / ".join(f'"{x}"' for x in fu) + "\nAnswer and act on it, continuing the whole workflow. "
                           "Same rules; finish with a verdict.") if fu else
                          "Recheck now and continue where you left off. Same rules; finish with a verdict.")
        if fu:
            meta_set(con, f"followup-{jid}", None)
    elif status == "needs_approval":
        plays = [p for p in v.get("play_jobs") or [] if isinstance(p.get("id"), int)]
        p = json.loads(j["payload"] or "{}")
        p["play_pending"] = plays
        upd.update(status="awaiting_approval", payload=json.dumps(p))
        verb = "play" if plays else "approve"
        notify(prof, "waiting", f"{head}: needs your OK",
               lines=[v.get("summary", "")] + card_lines + [f"*On approval:* {v.get('approval_ask') or '?'}"] +
                     [f"Job to play: {x.get('name', '')} ({x.get('project', '')}) #{x['id']}" for x in plays] +
                     [f"Reply `{verb} {jid}` or `reject {jid}` here."],
               links=links + [(f"job {x['id']}", x["url"]) for x in plays if str(x.get("url", "")).startswith("https://")])
    else:
        upd.update(status="done" if status == "done" else ("blocked" if status == "blocked" else "failed"), finished=iso())
        logins = [n for n in v.get("needs_login") or [] if n in (prof.get("logins") or {})] if status == "blocked" else []
        if logins:
            p = json.loads(j["payload"] or "{}")
            p["needs_login"] = logins
            upd["payload"] = json.dumps(p)
        for_owner = (v.get("for_owner") or "").strip()
        quiet = status == "done" and not for_owner and j["source"] != "desk"
        notify(prof, {"done": "ok", "blocked": "blocked"}.get(status, "failed"), f"{head}: {status}",
               level="log" if quiet else "action",
               lines=([f"*For you:* {for_owner}"] if for_owner else []) + [v.get("summary", "")] + card_lines + ([f"Waiting on your {', '.join(logins)} login: a login link follows; "
                                                 f"the job resumes by itself once you've logged in."] if logins else []),
               links=links)
        for n in logins:
            start_login(con, prof, n)
    if upd["status"] != "sleeping":
        job_grants(prof, jid)  # an approval's send grant lasts one run
    sets = ", ".join(f"{k}=?" for k in upd)
    con.execute(f"UPDATE jobs SET {sets} WHERE id=?", (*upd.values(), jid))
    con.commit()
    log(f"job {jid} -> {upd['status']} (${cost:.2f})")
    try:
        jr = con.execute("SELECT * FROM jobs WHERE id=?", (jid,)).fetchone()
        obs.emit(**obs.job_fields(jr, kind="job_finished", verdict=status, for_owner=bool((v.get("for_owner") or "").strip()),
                                  failure_category=card.get("category") if isinstance(card, dict) else None,
                                  run_turns=data.get("num_turns")))
    except Exception as e:  # noqa: BLE001
        log(f"obs emit failed for job {jid}: {e!r}")


# ───────────────────────── logins ─────────────────────────
# A headless worker can't do an interactive login (AWS SSO, ...). Binod runs the profile's device-code
# login itself, posts the link to the desk so the owner can approve it from the phone, and resumes the
# jobs that were blocked on it once the check passes. profile.logins = {name: {check_cmd, login_cmd}}.
LOGINS: dict = {}  # name -> (Popen, started, logfile, posted)


def login_ok(prof, name: str) -> bool:
    spec = (prof.get("logins") or {}).get(name) or {}
    try:
        return subprocess.run(spec["check_cmd"], capture_output=True, timeout=60).returncode == 0
    except Exception:  # noqa: BLE001
        return False


def start_login(con, prof, name: str) -> None:
    spec = (prof.get("logins") or {}).get(name)
    if not spec:
        notify(prof, "blocked", f"No login called '{name}' in the profile"); return
    if name in LOGINS and LOGINS[name][0].poll() is None:
        return  # already waiting for the owner
    if login_ok(prof, name):
        resume_after_login(con, prof, name); return
    logf = LOGS / f"login-{name}.log"
    fh = open(logf, "w")
    proc = subprocess.Popen(spec["login_cmd"], stdout=fh, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                            start_new_session=True)
    LOGINS[name] = (proc, time.time(), logf, False)
    log(f"login {name} started pid {proc.pid}")


def login_tick(con, prof) -> None:
    for name, (proc, started, logf, posted) in list(LOGINS.items()):
        out = logf.read_text() if logf.exists() else ""
        if not posted:
            urls = re.findall(r"https://\S+", out)
            code = re.search(r"\b([A-Z0-9]{4}-[A-Z0-9]{4})\b", out)
            if urls:
                notify(prof, "waiting", f"Log in to {name} so Binod can carry on",
                       lines=[f"Open the link on your phone and approve it" + (f" (code `{code.group(1)}`)." if code else "."),
                              "Blocked jobs resume by themselves once you're in. The link expires in about 10 minutes; "
                              f"say `login {name}` for a new one."],
                       links=[(f"Log in to {name}", urls[-1])])
                LOGINS[name] = (proc, started, logf, True)
        if proc.poll() is None and int(time.time() - started) % 60 < 15 and login_ok(prof, name):
            proc.terminate()  # the owner logged in some other way (e.g. on the laptop)
            proc.wait(timeout=10)
        if proc.poll() is None:
            if time.time() - started > 15 * 60:
                proc.terminate(); log(f"login {name} timed out")
                notify(prof, "blocked", f"The {name} login link expired", lines=[f"Say `login {name}` for a new one."])
                LOGINS.pop(name)
            continue
        LOGINS.pop(name)
        if login_ok(prof, name):
            log(f"login {name} ok")
            resume_after_login(con, prof, name)
        else:
            log(f"login {name} failed: {out[-300:]!r}")
            notify(prof, "failed", f"The {name} login didn't finish", lines=[obs.redact(out.strip()[-300:]), f"Say `login {name}` to retry."])


def login_watch(con, prof, cfg) -> None:
    """Renew logins before a job needs them: in work hours, when a login has lapsed, send the phone link
    (at most every 2 h per login), so jobs don't block first and wait for it."""
    if not in_work_hours(cfg):
        return
    for name, spec in (prof.get("logins") or {}).items():
        if not spec.get("watch", True) or (name in LOGINS and LOGINS[name][0].poll() is None):
            continue
        last = meta_get(con, f"login-nudge-{name}")
        if last and (now() - dt.datetime.fromisoformat(last)).total_seconds() < 2 * 3600:
            continue
        if not login_ok(prof, name):
            meta_set(con, f"login-nudge-{name}", iso())
            log(f"login {name} lapsed; sending the link before a job needs it")
            start_login(con, prof, name)


def resume_after_login(con, prof, name: str) -> None:
    rows = con.execute("SELECT id, payload FROM jobs WHERE status='blocked' AND session_id IS NOT NULL").fetchall()
    ids = []
    for r in rows:
        p = json.loads(r["payload"] or "{}")
        if name in (p.get("needs_login") or []):
            p["needs_login"] = [n for n in p["needs_login"] if n != name]
            if p["needs_login"]:
                continue  # still waiting on another login
            fups, p["followups"] = p.get("followups") or [], []
            con.execute("UPDATE jobs SET status='queued', finished=NULL, payload=?, prompt=? WHERE id=?",
                        (json.dumps(p), f"The owner has logged in to {name} again. Continue the whole workflow from where "
                                        "you stopped. Same rules; finish with a verdict."
                                        + ("\nThey also wrote in the agent desk meanwhile: " + " / ".join(f'"{x}"' for x in fups)
                                           + "\nAct on that too." if fups else ""), r["id"]))
            ids.append(r["id"])
    con.commit()
    notify(prof, "ok", f"{name} login is valid" + (f": resuming {', '.join(f'#{i}' for i in ids)}" if ids else ""))


# ───────────────────────── health ─────────────────────────

def auth_check(con, prof) -> None:
    r = subprocess.run([prof.get("claude_bin", "claude"), "auth", "status", "--text"], capture_output=True, text=True)
    m = re.search(r"Sign-in ends:.*?(\d{4}-\d{2}-\d{2})", r.stdout)
    if not m:
        notify_once(con, prof, "auth", "failed", "Claude login looks invalid: run `claude` then `/login` on the laptop")
        return
    meta_set(con, "auth_ends", m.group(1))
    days = (dt.date.fromisoformat(m.group(1)) - dt.date.today()).days
    if days <= 3:
        notify_once(con, prof, "auth-expiring", "waiting", f"Claude sign-in ends in {days} day(s): run `/login` on the laptop")


def token_check(con, prof) -> None:
    """Warn in the desk when a credential a workflow needs can't do its job: profile.token_checks =
    [{name, cmd, need_scopes, purpose}], cmd prints GitLab-style JSON {scopes, expires_at} (job 78:
    the GitLab MCP token had no api scope, so MR creation failed in every worker)."""
    for t in prof.get("token_checks") or []:
        try:
            d = json.loads(subprocess.run(t["cmd"], capture_output=True, text=True, timeout=60).stdout or "{}")
        except Exception:  # noqa: BLE001
            d = {}
        missing = sorted(set(t.get("need_scopes", [])) - set(d.get("scopes") or []))
        exp = d.get("expires_at") or ""
        days = (dt.date.fromisoformat(exp) - dt.date.today()).days if exp else None
        if not d.get("scopes"):
            notify_once(con, prof, f"token-{t['name']}-bad", "failed", f"{t['name']} token is invalid or unreadable ({t.get('purpose', '')})")
        elif missing:
            notify_once(con, prof, f"token-{t['name']}-scope", "waiting",
                        f"{t['name']} token lacks {', '.join(missing)}: {t.get('purpose', '')}. Workers fall back to the CLI; "
                        "give the token those scopes to stop the detour.")
        elif days is not None and days <= 14:
            notify_once(con, prof, f"token-{t['name']}-exp-{exp}", "waiting", f"{t['name']} token expires {exp} ({days} days)")


def due_reminders(con, prof) -> None:
    rems = meta_get(con, "reminders", [])
    keep = []
    for r in rems:
        if r["at"] <= iso():
            notify(prof, "waiting", f"Reminder: {r['text']}")
        else:
            keep.append(r)
    if len(keep) != len(rems):
        meta_set(con, "reminders", keep)


# ───────────────────────── health: expiry, pattern alerts, daily summary ─────────────────────────

APPROVAL_TTL_H = 48   # an approval nobody answered in 2 days is stale; it also holds its MR/ticket lock
SHADOW_TTL_H = 24


def expire_stale(con) -> list:
    """Expire unanswered approvals and old shadow jobs so they stop holding locks and confusing
    bare `approve`/`send`. They are listed in the daily summary; `run N` re-runs one."""
    now_ = now()
    out = []
    for j in con.execute("SELECT * FROM jobs WHERE status IN ('awaiting_approval','shadow','notified')").fetchall():
        ttl = APPROVAL_TTL_H if j["status"] == "awaiting_approval" else SHADOW_TTL_H
        since = j["finished"] or j["started"] or j["created"]
        try:
            age_h = (now_ - dt.datetime.fromisoformat(since)).total_seconds() / 3600
        except (TypeError, ValueError):
            continue
        if age_h >= ttl:
            con.execute("UPDATE jobs SET status='expired', finished=? WHERE id=?", (iso(), j["id"]))
            out.append(j)
            log(f"job {j['id']} {j['workflow']} expired after {age_h:.0f}h in {j['status']}")
            obs.emit("job_expired", job=j["id"], workflow=j["workflow"], was=j["status"], age_h=round(age_h))
    if out:
        con.commit()
        meta_set(con, "expired_pending", (meta_get(con, "expired_pending", []) or [])
                 + [{"id": j["id"], "workflow": j["workflow"], "target": j["target"], "was": j["status"]} for j in out])
    return out


def recent_denials(hours=24) -> list:
    cut = (now() - dt.timedelta(hours=hours)).isoformat()
    try:
        rows = [json.loads(x) for x in (LOGS / "denials.jsonl").read_text().splitlines()[-500:]]
    except (OSError, ValueError):
        return []
    return [r for r in rows if r.get("at", "") >= cut]


def health_alerts(con, prof) -> None:
    """Pattern alerts to the desk, each at most once a day: a failure that keeps coming back, a guard
    rule refusing the same thing again and again, a job that should have woken but didn't, and
    observability shipping that has stopped."""
    cut = (now() - dt.timedelta(hours=24)).isoformat()
    for f in con.execute("SELECT signature, workflow, category, cause, prevent, COUNT(*) n FROM failures WHERE at >= ? "
                         "GROUP BY signature HAVING n >= 3", (cut,)).fetchall():
        notify_once(con, prof, f"repeat-failure-{f['signature']}", "failed",
                    f"Same failure {f['n']}x in 24h: {f['workflow']} · {f['category']}")
    rules = {}
    for d in recent_denials():
        k = (d.get("workflow"), (d.get("reason") or "")[:90])
        rules[k] = rules.get(k, 0) + 1
    for (wf, why), n in rules.items():
        if n >= 3:
            notify_once(con, prof, f"repeat-refusal-{wf}-{hashlib.sha1(why.encode()).hexdigest()[:8]}", "blocked",
                        f"The guard refused {wf} {n}x in 24h for the same rule: {why}")
    late = (now() - dt.timedelta(minutes=30)).isoformat()
    for j in con.execute("SELECT id, workflow, target FROM jobs WHERE status='sleeping' AND wake_at < ?", (late,)).fetchall():
        notify_once(con, prof, f"late-wake-{j['id']}", "blocked",
                    f"#{j['id']} {j['workflow']} · {short(j['target'])} should have woken 30+ min ago and hasn't")
    last_ok = obs.last_ok(STATE)
    if obs.config() and last_ok and time.time() - last_ok > 15 * 60:
        notify_once(con, prof, "obs-down", "failed",
                    "Logs aren't reaching OpenObserve (15+ min). Binod keeps them locally; check tmux session binod-obs.")


def daily_summary(con, prof, cfg, force=False) -> bool:
    """Once per work day, soon after work starts: the last day in one desk message."""
    tz = ZoneInfo(cfg.get("work_hours", {}).get("tz", "UTC"))
    today = dt.datetime.now(tz).date().isoformat()
    if not force and (meta_get(con, "summary_day") == today or not in_work_hours(cfg)):
        return False
    since = meta_get(con, "summary_since") or (now() - dt.timedelta(hours=24)).isoformat()
    jobs = con.execute("SELECT * FROM jobs WHERE finished >= ? AND status <> 'expired' ORDER BY id", (since,)).fetchall()
    by = {}
    for j in jobs:
        by[j["status"]] = by.get(j["status"], 0) + 1
    lines = [("Jobs: " + ", ".join(f"{n} {k}" for k, n in sorted(by.items(), key=lambda x: -x[1]))) if jobs else "No jobs finished."]
    waiting = con.execute("SELECT id, workflow, target, approval_ask FROM jobs WHERE status='awaiting_approval' ORDER BY id").fetchall()
    if waiting:
        lines.append("*Waiting for you:* " + "; ".join(f"#{w['id']} {w['workflow']}: {(w['approval_ask'] or '')[:80]}" for w in waiting))
    fails = con.execute("SELECT job_id, workflow, category, cause, prevent FROM failures WHERE at >= ? ORDER BY id", (since,)).fetchall()
    for f in fails[:5]:
        lines.append(f"*Failed* #{f['job_id']} {f['workflow']} ({f['category']}): {(f['cause'] or '')[:140]}"
                     + (f" → fix: {(f['prevent'] or '')[:140]}" if f["prevent"] else ""))
    rules = {}
    for d in recent_denials():
        k = (d.get("workflow"), (d.get("reason") or "")[:80])
        rules[k] = rules.get(k, 0) + 1
    for (wf, why), n in sorted(rules.items(), key=lambda x: -x[1])[:3]:
        lines.append(f"*Guard refused* {wf} {n}x: {why}")
    exp = meta_get(con, "expired_pending", []) or []
    if exp:
        lines.append("*Expired unanswered:* " + ", ".join(f"#{e['id']} {e['workflow']}" for e in exp)
                     + " (say `run N` to redo one)")
    new_iss = con.execute("SELECT COUNT(*) FROM issues WHERE first_seen >= ?", (since,)).fetchone()[0]
    top = iss.open_issues(con, 3)
    n_open = con.execute("SELECT COUNT(*) FROM issues WHERE status IN ('open','proposed')").fetchone()[0]
    if n_open:
        lines.append(f"*Binod issues:* {n_open} open ({new_iss} new). Top: " + "; ".join(iss.line(r) for r in top) + " · `bugs` lists them")
    snap = us.current(STATE) or {}
    w = snap.get("windows") or {}
    if w:
        lines.append("Plan use now: " + ", ".join(f"{k.replace('_', ' ')} {round(100 * (v.get('util') or 0))}%" for k, v in w.items()))
    lines.append("Dashboards: http://127.0.0.1:5080 (on the laptop) · `activity` for log-only events")
    notify(prof, "ok", f"Binod daily summary ({len(jobs)} jobs since {since[5:16].replace('T', ' ')} UTC)", lines=lines)
    meta_set(con, "summary_day", today)
    meta_set(con, "summary_since", iso())
    meta_set(con, "expired_pending", [])
    return True


def maybe_improve(con, prof, cfg) -> None:
    """Once a day, after work hours, queue the binod-improve job when there are open issues."""
    wf = cfg["workflows"].get("binod-improve")
    if not wf or not wf.get("enabled", True) or cfg.get("paused"):
        return
    tz = ZoneInfo(cfg.get("work_hours", {}).get("tz", "UTC"))
    t = dt.datetime.now(tz)
    if t.strftime("%H:%M") < wf.get("run_after", cfg.get("work_hours", {}).get("end", "21:00")):
        return
    day = t.date().isoformat()
    if meta_get(con, "improve_day") == day:
        return
    n = con.execute("SELECT COUNT(*) FROM issues WHERE status='open'").fetchone()[0]
    meta_set(con, "improve_day", day)
    if n:
        enqueue(con, prof, cfg, "binod-improve", f"issues:{day}", source="binod", payload={"open": n}, force=True)


def apply_issue_updates(con, j, v) -> list:
    """The binod-improve worker can't write Binod's database; it returns issue_updates and the watcher applies them."""
    done = []
    if j["workflow"] != "binod-improve":
        return done
    for u in v.get("issue_updates") or []:
        try:
            iid = int(str(u.get("id")).lstrip("Bb"))
        except (TypeError, ValueError):
            continue
        st = u.get("status") if u.get("status") in ("open", "proposed", "wontfix") else "open"
        if iss.set_status(con, iid, st, root_cause=u.get("root_cause"), proposed_fix=u.get("proposed_fix"),
                          proposal=u.get("proposal"), notes=u.get("notes")):
            done.append(f"B{iid} {st}")
    con.commit()
    return done


def watchdog() -> None:
    """Runs beside the watcher (tmux session binod-obs): tells the desk when the watcher stops ticking,
    which the watcher can't report itself, and when it is back."""
    prof = load_profile()
    down = False
    while True:
        try:
            age = time.time() - dt.datetime.fromisoformat(HEARTBEAT.read_text().strip()).timestamp()
        except (OSError, ValueError):
            age = 0
        if age > 15 * 60 and not down:
            down = True
            notify(prof, "failed", f"Binod's watcher hasn't ticked for {int(age // 60)} min",
                   lines=["It may be stuck on a long call or have crashed. On the laptop: `tmux attach -t binod`, "
                          "or restart with `tmux kill-session -t =binod; binod/bin/binod-up`."])
        elif age < 5 * 60 and down:
            down = False
            notify(prof, "ok", "Binod's watcher is ticking again")
        time.sleep(120)


class Adopted:
    """A worker still running from before a watcher restart (workers outlive the watcher)."""
    def __init__(self, pid: int):
        self.pid = pid

    def poll(self):
        try:
            with open(f"/proc/{self.pid}/cmdline", "rb") as f:
                alive = b"claude" in f.read()
        except OSError:
            alive = False
        return None if alive else 0

    def kill(self):
        try:
            os.killpg(self.pid, 9)
        except OSError:
            pass


def recover_orphans(con) -> None:
    """Jobs left 'running' by a previous watcher: adopt the worker if it is still alive, so it is
    never started twice; otherwise queue it to resume in place."""
    for j in con.execute("SELECT id, pid, attempts FROM jobs WHERE status='running'").fetchall():
        logf = LOGS / f"job-{j['id']}-{j['attempts']}.json"
        if j["pid"] and Adopted(j["pid"]).poll() is None:
            RUNNING[j["id"]] = (Adopted(j["pid"]), time.time(), logf)
            log(f"job {j['id']} still running (pid {j['pid']}); adopted")
        elif logf.exists() and '"structured_output"' in logf.read_text():
            RUNNING[j["id"]] = (Adopted(-1), time.time(), logf)  # finished while we were down: read its verdict
        else:
            con.execute("UPDATE jobs SET status='queued', prompt=? WHERE id=?",
                        ("Binod restarted while you were working. Check what you already did, continue, and finish with a verdict.", j["id"]))
    con.commit()


def watch() -> None:
    prof, con = load_profile(), db()
    lockf = open(STATE / "watch.lock", "w")
    import fcntl
    try:
        fcntl.flock(lockf, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        sys.exit("binod: another watcher is running")
    recover_orphans(con)
    log("watcher started")
    pending = {n for r in con.execute("SELECT payload FROM jobs WHERE status='blocked'")
               for n in json.loads(r["payload"] or "{}").get("needs_login") or []}
    for n in sorted(pending & set(prof.get("logins") or {})):
        start_login(con, prof, n)
    notify(prof, "ok", "Binod watcher started", lines=[f"mode: {load_config().get('mode')}"])
    next_gl = next_scan = next_auth = next_login = next_obs = next_health = 0.0
    while True:
        cfg = load_config()
        t = time.time()
        HEARTBEAT.write_text(iso())
        try:
            if t >= next_auth:
                auth_check(con, prof); token_check(con, prof); next_auth = t + 6 * 3600
            if t >= next_gl and not cfg.get("paused"):
                gitlab_tick(con, prof, cfg); next_gl = t + cfg.get("gitlab_interval_min", 3) * 60
            if t >= next_scan:
                t0 = time.time()
                ok = scan(con, prof, cfg)
                obs.emit("scan", duration_s=round(time.time() - t0, 1), work_hours=in_work_hours(cfg), ok=ok)
                gap = cfg.get("scan_interval_min", 5) if in_work_hours(cfg) else cfg.get("scan_interval_off_hours_min", 30)
                next_scan = t + (gap * 60 if ok is not False else 60)
            due_reminders(con, prof)
            if t >= next_health:
                iss.collect(con, STATE); expire_stale(con); health_alerts(con, prof); daily_summary(con, prof, cfg)
                maybe_improve(con, prof, cfg)
                next_health = time.time() + 300
            if t >= next_login:
                login_watch(con, prof, cfg); next_login = t + 30 * 60
            login_tick(con, prof)
            flush_notify_backlog(prof)
            dispatch(con, prof, load_config())
            if t >= next_obs:
                snap = us.current(STATE) or {}
                obs.emit("usage", status=snap.get("status"), overage=snap.get("overage"),
                         **{f"util_{k}": w.get("util") for k, w in (snap.get("windows") or {}).items()},
                         gate=meta_get(con, "usage_state", "ok"), running=len(RUNNING))
                obs.ship(STATE, DB_PATH); next_obs = time.time() + 60
        except Exception as e:  # noqa: BLE001
            log(f"loop error: {e!r} {getattr(e, 'filename', '') or ''}")
            notify_once(con, prof, f"loop-{type(e).__name__}", "failed", f"Watcher error: {e!r}"[:280])
        time.sleep(15)


# ───────────────────────── CLI ─────────────────────────

def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd")
    ap.add_argument("args", nargs="*")
    ap.add_argument("--text", default="")
    a = ap.parse_args()
    prof, con, cfg = load_profile(), db(), load_config()
    c = a.cmd
    if c == "watch":
        watch()
    elif c == "tick":
        print(gitlab_tick(con, prof, cfg), "enqueued")
    elif c == "scan":
        scan(con, prof, cfg)
    elif c == "status":
        print(json.dumps(status_snapshot(con, cfg), indent=2))
    elif c == "watchdog":
        watchdog()
    elif c == "issues":
        if not os.environ.get("BINOD_JOB"):
            iss.collect(con, STATE)  # jobs only read; the watcher collects
        rows = con.execute("SELECT * FROM issues ORDER BY status, regressions DESC, count DESC").fetchall() if "all" in a.args \
            else iss.open_issues(con, 200)
        for r in rows:
            print(iss.line(r))
    elif c == "issue":
        # binod.py issue <fixed|wontfix|open|proposed> <id> [commit or note]
        st, iid = a.args[0], int(a.args[1].lstrip("Bb"))
        extra = " ".join(a.args[2:]) or None
        print(iss.set_status(con, iid, st, fixed_in=extra if st == "fixed" else None, notes=extra)); con.commit()
    elif c == "summary":
        daily_summary(con, prof, cfg, force=True)
    elif c == "run":
        wf, target = a.args[0], a.args[1]
        print(enqueue(con, prof, cfg, wf, target, source="cli", payload={"text": a.text}, force=True))
    elif c in ("approve", "reject"):
        (approve if c == "approve" else reject)(con, prof, int(a.args[0]))
    elif c in ("pause", "resume"):
        set_cfg(prof, paused=(c == "pause"))
    elif c == "mode":
        set_cfg(prof, mode=a.args[0])
    elif c == "config":
        print(json.dumps(cfg, indent=2))
    elif c == "remind":  # remind 2026-12-16T15:30:00+00:00 "text"
        rems = meta_get(con, "reminders", [])
        rems.append({"at": dt.datetime.fromisoformat(a.args[0]).astimezone(dt.timezone.utc).isoformat(timespec="seconds"),
                     "text": " ".join(a.args[1:])})
        meta_set(con, "reminders", rems)
        print(rems[-1])
    elif c == "notify-test":
        notify(prof, "ok", "Binod notify test", lines=["If you see this on your phone, alerts work."])
    elif c == "once":  # one dispatch pass, blocking until started jobs finish (for testing)
        dispatch(con, prof, cfg)
        while RUNNING:
            time.sleep(5); dispatch(con, prof, load_config())
    else:
        ap.error(f"unknown command {c}")


if __name__ == "__main__":
    main()
