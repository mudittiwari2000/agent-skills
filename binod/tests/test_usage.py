"""Plan-usage guard: Binod uses only the plan's included usage."""
import json, os, sys, tempfile, time
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import usage as us

T = 1_000_000.0
ev = lambda util5, util7=0.1, over=False, status="allowed": {"type": "rate_limit_event", "rate_limit_info": {
    "status": status, "resetsAt": T + 3600, "rateLimitType": "five_hour", "overageStatus": "allowed", "isUsingOverage": over,
    "unifiedWindows": {"five_hour": {"utilization": util5, "resetsAt": T + 3600, "status": status},
                       "seven_day": {"utilization": util7, "resetsAt": T + 86400 * 3, "status": "allowed"}}}}
V = lambda snap, now=T: us.verdict(snap, 0.90, 0.97, now)[0]
cases = [
    ("plenty left", V(us.from_event(ev(0.5), T)), "ok"),
    ("hold at 90%", V(us.from_event(ev(0.91), T)), "hold"),
    ("stop at 97%", V(us.from_event(ev(0.98), T)), "stop"),
    ("weekly window counts", V(us.from_event(ev(0.2, 0.95), T)), "hold"),
    ("overage flag stops at once", V(us.from_event(ev(0.5, over=True), T)), "stop"),
    ("rejected status stops", V(us.from_event(ev(0.5, status="rejected"), T)), "stop"),
    ("window reset clears it", V(us.from_event(ev(0.99), T), T + 3700), "ok"),
    ("overage clears after reset", V(us.from_event(ev(1.0, over=True), T), T + 3700), "ok"),
    ("statusline reading", V(us.from_statusline({"at": T, "rate_limits": {"five_hour": {"used_percentage": 92, "resets_at": T + 60}}})), "hold"),
    ("stop until the window resets", us.verdict(us.from_event(ev(0.99), T), 0.9, 0.97, T)[2], T + 3600),
    ("no reading means ok", V(None), "ok"),
]
st = tempfile.mkdtemp()
lines = "\n".join(json.dumps(x) for x in [{"type": "assistant", "message": {"content": [{"type": "text", "text": "You've hit your session limit, says the doc"}]}}, ev(0.3)])
us.record_lines(st, lines)
cases.append(("text in a reply is not a limit", V(us.current(st)), "ok"))
us.record_lines(st, json.dumps({"type": "result", "is_error": True, "result": "You've hit your session limit · resets 3pm"}))
cases.append(("limit error result stops", us.verdict(us.current(st))[0], "stop"))
open(os.path.join(st, "usage-statusline.json"), "w").write(json.dumps({"at": time.time() + 5, "rate_limits": {"five_hour": {"used_percentage": 10, "resets_at": time.time() + 999}}}))
cases.append(("newest reading wins", us.verdict(us.current(st))[0], "ok"))
os.remove(os.path.join(st, "usage-statusline.json"))
us.record_lines(st, json.dumps({"type": "system", "subtype": "api_retry", "error": "rate_limit", "usage_limit": {"resets_at": time.time() + 500}}))
cases.append(("api_retry usage_limit stops", us.verdict(us.current(st))[0], "stop"))
bad = [c for c in cases if c[1] != c[2]]
for c in cases:
    print("OK  " if c[1] == c[2] else "FAIL", c[0], c[1])
print(len(cases) - len(bad), "/", len(cases))
sys.exit(1 if bad else 0)
