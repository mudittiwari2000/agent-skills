"""Failure cards: what failed, why, how to unblock it, how to stop it happening again.

Every job that ends blocked or failed (or asks for approval because something failed) gets a card.
The worker's own diagnosis (verdict.failure) is combined with signals the watcher finds itself,
so a card exists even when the worker crashed, timed out or gave no verdict:

  - guard refusals the guard logged to logs/denials.jsonl for this job
  - known error patterns in this run's session transcript (403 scope, expired SSO, hook gates...)
  - the watcher's own facts (killed on timeout, no verdict)

Cards are stored in the `failures` table; a repeat of the same signature within 7 days is flagged,
because a failure that comes back is a Binod gap to fix, not something to unblock again.
"""
import datetime as dt
import hashlib
import json
import re
from pathlib import Path

CATEGORIES = ["guard_denied", "hook_gate", "login_expired", "token_scope", "permission_denied",
              "merge_conflict", "ci_failed", "tool_error", "external_down", "timeout", "no_verdict",
              "needs_decision", "binod_bug", "other"]

LABEL = {
    "guard_denied": "Binod's guard refused an action",
    "hook_gate": "A workflow gate (hook) refused a step",
    "login_expired": "A login expired",
    "token_scope": "A token lacks the access needed",
    "permission_denied": "Claude Code's permission check refused a command",
    "merge_conflict": "Merge conflict",
    "ci_failed": "CI failed",
    "tool_error": "A tool or API call failed",
    "external_down": "An outside service was down or rate-limited",
    "timeout": "The job ran out of time",
    "no_verdict": "The worker ended without a verdict",
    "needs_decision": "Needs a decision only you can make",
    "binod_bug": "A bug in Binod",
    "other": "Something else",
}

# Default unblock/prevent text when the worker gives none. {jid} is filled in.
DEFAULTS = {
    "guard_denied": ("If the action is fine, reply `approve {jid}`; it gets a one-run grant.",
                     "If this action should always be allowed, change the workflow's permissions on the control canvas."),
    "hook_gate": ("Satisfy the gate (usually rerun QA or checks), then `resume {jid}`.",
                  "Make sure the workflow's prompt runs the gate's prerequisite before the gated step."),
    "login_expired": ("Tap the login link in the desk (or say `login aws`); the job resumes by itself.",
                      "Nothing to fix in Binod: logins expire. The link flow handles it."),
    "token_scope": ("Workers fall back to the CLI; if it still fails, `resume {jid}`.",
                    "Give the token the missing scope, or keep the CLI fallback."),
    "permission_denied": ("`resume {jid}`; the worker should resend the command in plain syntax.",
                          "Avoid compound shell commands the permission check can't parse."),
    "merge_conflict": ("Binod's mr-conflicts workflow resolves it; or `resume {jid}` after resolving.", ""),
    "ci_failed": ("Look at the failed job; mr-pipeline fixes code failures, infra ones need a retry from you.", ""),
    "tool_error": ("`resume {jid}` to retry.", "If it repeats, the tool or its config needs fixing."),
    "external_down": ("`resume {jid}` once the service is back.", ""),
    "timeout": ("`resume {jid}` to continue from where it stopped.",
                "Raise the workflow's timeout on the control canvas if this kind of job is normally long."),
    "no_verdict": ("`resume {jid}`; the session keeps its context.", "If it repeats, it is a Binod bug."),
    "needs_decision": ("Answer in the desk: `#{jid} <your answer>`, or `approve {jid}`.", ""),
    "binod_bug": ("Ask a Claude session to fix Binod; then `resume {jid}`.", "Fix the bug in agent-skills/binod."),
    "other": ("Read the summary; `resume {jid}` or `#{jid} <instructions>`.", ""),
}

# (category, pattern) checked against this run's tool results, first match per category kept.
SIGNALS = [
    ("token_scope", r"insufficient_scope|requires higher privileges than provided by the access token"),
    ("login_expired", r"Token has expired and refresh failed|ExpiredToken|SSO session .* expired|aws sso login"),
    ("hook_gate", r"PreToolUse:\S+ hook error: [^\"\\]{0,160}"),
    ("permission_denied", r"The action was NOT performed|This requires explicit approval"),
    ("merge_conflict", r"CONFLICT \(content\)|Automatic merge failed"),
    ("external_down", r"\b(429|rate.?limit|overloaded_error|503 Service Unavailable)\b"),
    ("tool_error", r"\b(401 Unauthorized|500 Internal Server Error|ECONNRESET|ETIMEDOUT)\b"),
]


def schema() -> dict:
    return {"type": ["object", "null"],
            "description": "fill when status is blocked or failed, or needs_approval because something failed",
            "properties": {
                "step": {"type": "string", "description": "the step or tool that failed, e.g. 'open MR (mr_create)'"},
                "category": {"enum": CATEGORIES},
                "cause": {"type": "string", "description": "the root cause in one sentence, not the symptom"},
                "evidence": {"type": "string", "description": "the exact error line or fact that shows it"},
                "unblock": {"type": "string", "description": "exactly what the owner can do or reply to unblock it"},
                "prevent": {"type": "string", "description": "what would stop it happening again (a Binod/skill/config change)"},
            }}


def init(con) -> None:
    con.executescript("""
        CREATE TABLE IF NOT EXISTS failures (
          id INTEGER PRIMARY KEY AUTOINCREMENT, job_id INTEGER, at TEXT, workflow TEXT, target TEXT,
          status TEXT, category TEXT, step TEXT, cause TEXT, evidence TEXT, unblock TEXT, prevent TEXT,
          signals TEXT, signature TEXT, repeats INTEGER DEFAULT 0);
        CREATE INDEX IF NOT EXISTS failures_sig ON failures(signature, at);
        CREATE INDEX IF NOT EXISTS failures_job ON failures(job_id);
    """)


def transcript(session_id: str) -> Path | None:
    if not session_id:
        return None
    hits = list((Path.home() / ".claude/projects").glob(f"*/{session_id}.jsonl"))
    return hits[0] if hits else None


def run_results(session_id: str, since: str | None) -> list[str]:
    """Tool-result texts from this run of the session (entries at or after `since`)."""
    p = transcript(session_id)
    if not p:
        return []
    out = []
    for line in p.open(errors="replace"):
        if '"tool_result"' not in line:
            continue
        try:
            e = json.loads(line)
        except Exception:  # noqa: BLE001
            continue
        if since and str(e.get("timestamp", "")) < since.replace("+00:00", ""):
            continue
        for c in (e.get("message") or {}).get("content") or []:
            if isinstance(c, dict) and c.get("type") == "tool_result":
                t = c.get("content")
                out.append(t if isinstance(t, str) else json.dumps(t))
    return out


def denials(state: Path, jid: int, since: str | None) -> list[dict]:
    f = state / "logs/denials.jsonl"
    if not f.exists():
        return []
    rows = []
    for line in f.open(errors="replace"):
        try:
            d = json.loads(line)
        except Exception:  # noqa: BLE001
            continue
        if str(d.get("job")) == str(jid) and (not since or d.get("at", "") >= since):
            rows.append(d)
    return rows


def signals(state: Path, j, facts: list[str]) -> list[tuple[str, str]]:
    """(category, evidence) the watcher can see for itself, most specific first."""
    found = [(c, e) for c, e in facts]
    for d in denials(state, j["id"], j["started"])[-3:]:
        found.append(("guard_denied", f"{d.get('tool', '?')}: {d.get('reason', '')[:200]}"))
    texts = run_results(j["session_id"], j["started"])
    seen = {c for c, _ in found}
    for cat, pat in SIGNALS:
        if cat in seen:
            continue
        for t in reversed(texts):  # newest first: the failure is usually near the end
            m = re.search(pat, t, re.I)
            if m:
                s = max(0, m.start() - 80)
                found.append((cat, re.sub(r"\s+", " ", t[s:m.end() + 120]).replace("\\n", " ").strip()[:260]))
                seen.add(cat)
                break
    return found


TOOL_RE = re.compile(r"\b(mcp__[\w-]+|glab \w+(?: \w+)?|git \w+|aws \w+|[a-z]+_[a-z_]+)\b")


def signature(category: str, step: str, evidence: str, workflow: str) -> str:
    """Same kind of failure on the same tool = same signature, however the worker worded it."""
    m = TOOL_RE.search(f"{step or ''} {evidence or ''}")
    key = f"{category}|{m.group(1) if m else workflow}"
    return hashlib.sha1(key.encode()).hexdigest()[:12]


def build(con, state: Path, j, v: dict, facts: list[str] | None = None) -> dict | None:
    """Make and store the card for a job that just ended. Returns it, or None when nothing failed."""
    status = v.get("status")
    f = v.get("failure") or {}
    sig = signals(state, j, [("timeout", x) if x.startswith("killed") else ("no_verdict", x) for x in facts or []])
    if status not in ("blocked", "failed") and not f:
        return None
    cat = f.get("category") if f.get("category") in CATEGORIES else (sig[0][0] if sig else
                                                                   ("needs_decision" if status == "blocked" else "other"))
    jid = j["id"]
    d_unblock, d_prevent = DEFAULTS.get(cat, DEFAULTS["other"])
    card = {
        "job_id": jid, "at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "workflow": j["workflow"], "target": j["target"], "status": status, "category": cat,
        "step": f.get("step") or "", "cause": f.get("cause") or (v.get("summary") or "").split("\n")[0][:300],
        "evidence": f.get("evidence") or (sig[0][1] if sig else ""),
        "unblock": f.get("unblock") or d_unblock.format(jid=jid),
        "prevent": f.get("prevent") or d_prevent.format(jid=jid),
        "signals": json.dumps(sig[:5]),
    }
    card["signature"] = signature(cat, card["step"], card["evidence"], card["workflow"])
    week = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=7)).isoformat(timespec="seconds")
    card["repeats"] = con.execute("SELECT COUNT(*) FROM failures WHERE signature=? AND at>=? AND job_id!=?",
                                  (card["signature"], week, jid)).fetchone()[0]
    cols = list(card)
    con.execute(f"INSERT INTO failures({','.join(cols)}) VALUES({','.join('?' * len(cols))})", [card[c] for c in cols])
    con.commit()
    return card


def lines(card: dict) -> list[str]:
    """The card as desk lines (Slack mrkdwn)."""
    out = [f"*What failed:* {card['step'] or card['workflow']} — {LABEL.get(card['category'], card['category'])}",
           f"*Why:* {card['cause']}"]
    if card.get("evidence"):
        out.append(f"*Evidence:* `{card['evidence'][:240]}`")
    out.append(f"*Unblock:* {card['unblock']}")
    if card.get("prevent"):
        out.append(f"*Prevent:* {card['prevent']}")
    if card.get("repeats"):
        out.append(f":repeat: *Seen {card['repeats'] + 1} times in 7 days* — this is a gap in Binod to fix, not just to unblock.")
    sig = [c for c, _ in json.loads(card.get("signals") or "[]") if c != card["category"]]
    if sig:
        out.append("_Other signals: " + ", ".join(dict.fromkeys(LABEL.get(c, c) for c in sig)) + "_")
    return out


def latest(con, jid: int):
    return con.execute("SELECT * FROM failures WHERE job_id=? ORDER BY id DESC LIMIT 1", (jid,)).fetchone()
