"""Plan-usage guard: Binod works only inside the subscription's included usage.

Claude Code reports the plan's rate-limit state in two places, and Binod reads both:

- `rate_limit_event` lines in `claude -p --output-format stream-json --verbose` output (every
  worker and scan run): status, isUsingOverage, and utilization 0..1 per window (five_hour,
  seven_day) with resetsAt.
- the statusline's `rate_limits` (used_percentage 0..100, resets_at) from interactive sessions,
  which the owner's statusline script copies to $BINOD_STATE/usage-statusline.json. That keeps the
  reading fresh while Binod is idle and the owner is using Claude.

The newest reading wins. Windows whose reset time has passed count as empty. Binod holds new jobs
at `usage_hold_at` (share of a window, default 0.90), and at `usage_stop_at` (default 0.97), on any
sign of extra usage (isUsingOverage) or on a non-allowed status it stops everything, scans
included, until that window resets. Extra usage stays available to interactive sessions only.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

OK_STATUSES = {"allowed", "allowed_warning"}


def _file(state: Path) -> Path:
    return Path(state) / "usage.json"


def from_event(ev: dict, at: float | None = None) -> dict | None:
    """A stream-json rate_limit_event -> snapshot."""
    info = (ev or {}).get("rate_limit_info") or {}
    if not info:
        return None
    wins = {}
    for name, w in (info.get("unifiedWindows") or {}).items():
        if isinstance(w, dict) and w.get("utilization") is not None:
            wins[name] = {"util": float(w["utilization"]), "resets": w.get("resetsAt") or info.get("resetsAt")}
    if not wins and info.get("rateLimitType"):
        wins[info["rateLimitType"]] = {"util": float(info.get("utilization") or 0), "resets": info.get("resetsAt")}
    return {"at": at or time.time(), "source": "binod", "status": info.get("status"),
            "overage": bool(info.get("isUsingOverage")), "overage_status": info.get("overageStatus"),
            "resets": info.get("resetsAt"), "windows": wins}


def from_statusline(js: dict) -> dict | None:
    """The statusline copy: {"at": epoch, "rate_limits": {"five_hour": {"used_percentage", "resets_at"}, ...}}."""
    rl = (js or {}).get("rate_limits") or {}
    wins = {k: {"util": float(v["used_percentage"]) / 100, "resets": v.get("resets_at")}
            for k, v in rl.items() if isinstance(v, dict) and v.get("used_percentage") is not None}
    if not wins:
        return None
    return {"at": float(js.get("at") or 0), "source": "your Claude sessions", "status": None,
            "overage": False, "windows": wins}


def record(state: Path, snap: dict | None) -> None:
    if not snap:
        return
    p = _file(state)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(snap))
    os.replace(tmp, p)


LIMIT_TEXT = ("hit your session limit", "hit your weekly limit", "hit your usage limit", "requires usage credits",
              "out of usage credits", "usage limit reached")


def limit_snapshot(ev: dict) -> dict | None:
    """Documented limit signals: an error result that names the limit, or an api_retry event
    waiting on a usage limit (CLAUDE_CODE_RETRY_WATCHDOG)."""
    if ev.get("type") == "result" and ev.get("is_error") and \
            any(t in str(ev.get("result", "")).lower() for t in LIMIT_TEXT):
        return {"at": time.time(), "source": "a limit error", "status": "rejected", "overage": True,
                "resets": time.time() + 3600, "windows": {}}
    ul = ev.get("usage_limit") if ev.get("subtype") == "api_retry" else None
    if ul or (ev.get("subtype") == "api_retry" and ev.get("error") == "billing_error"):
        return {"at": time.time(), "source": "a limit retry", "status": "rejected", "overage": True,
                "resets": (ul or {}).get("resets_at") or time.time() + 3600, "windows": {}}
    return None


def record_lines(state: Path, text: str) -> int:
    """Record the plan-usage signals in a chunk of stream-json output; returns how many.
    rate_limit_event is what Claude Code prints today but isn't documented, so the documented
    limit signals count too."""
    n = 0
    for line in text.splitlines():
        if not ('"rate_limit_event"' in line or '"api_retry"' in line or ('"result"' in line and '"is_error":true' in line.replace(" ", ""))):
            continue
        try:
            ev = json.loads(line)
        except Exception:  # noqa: BLE001
            continue
        snap = from_event(ev) if ev.get("type") == "rate_limit_event" else limit_snapshot(ev)
        if snap:
            record(state, snap)
            n += 1
    return n


def current(state: Path) -> dict | None:
    snaps = []
    for name, conv in (("usage.json", lambda d: d), ("usage-statusline.json", from_statusline)):
        p = Path(state) / name
        try:
            s = conv(json.loads(p.read_text()))
        except Exception:  # noqa: BLE001
            s = None
        if s:
            snaps.append(s)
    return max(snaps, key=lambda s: s.get("at") or 0) if snaps else None


def verdict(snap: dict | None, hold_at: float = 0.90, stop_at: float = 0.97, now: float | None = None):
    """-> (state, reason, until_epoch). state: ok | hold (no new jobs) | stop (nothing at all)."""
    if not snap:
        return "ok", "", None
    now = now or time.time()
    live = {k: w for k, w in (snap.get("windows") or {}).items() if not w.get("resets") or w["resets"] > now}
    label = {"five_hour": "5-hour", "seven_day": "weekly"}
    worst = max(live.items(), key=lambda kv: kv[1]["util"], default=None)
    pending = (snap.get("resets") or 0) > now  # the event's own window hasn't reset yet
    if snap.get("overage"):
        full = [w["resets"] for w in live.values() if w["util"] >= stop_at and w.get("resets")]
        if full or pending:
            return "stop", "the plan limit is reached and further use would be extra usage", max(full or [snap.get("resets")])
    if snap.get("status") and snap["status"] not in OK_STATUSES and pending:
        return "stop", f"the plan reports '{snap['status']}'", snap.get("resets")
    if worst:
        name, w = worst
        pct = f"{w['util'] * 100:.0f}%"
        if w["util"] >= stop_at:
            return "stop", f"the {label.get(name, name)} plan limit is at {pct}", w.get("resets")
        if w["util"] >= hold_at:
            return "hold", f"the {label.get(name, name)} plan limit is at {pct}", w.get("resets")
    return "ok", "", None


def describe(snap: dict | None, now: float | None = None) -> str:
    if not snap:
        return "no reading yet"
    now = now or time.time()
    label = {"five_hour": "5h", "seven_day": "7d"}
    parts = []
    for k, w in sorted((snap.get("windows") or {}).items()):
        if w.get("resets") and w["resets"] <= now:
            parts.append(f"{label.get(k, k)} 0% (reset)")
        else:
            parts.append(f"{label.get(k, k)} {w['util'] * 100:.0f}%")
    age = int((now - (snap.get("at") or now)) / 60)
    return f"{', '.join(parts)} ({snap.get('source')}, {age} min ago)"
