"""Desk vs activity log routing (python3 tests/test_notify.py)."""
import json, pathlib, sys, tempfile
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import binod as b

tmp = pathlib.Path(tempfile.mkdtemp()); b.STATE = tmp; b.LOGS = tmp / "logs"
posted = []
b._post = lambda cmd, url: posted.append(cmd) or True
b.subprocess.run = (lambda real: (lambda c, **k: real(["echo", "https://hooks.example/x"], **k)))(b.subprocess.run)
ok = 0; total = 0
def check(name, cond):
    global ok, total
    total += 1; ok += bool(cond); print(("OK  " if cond else "FAIL"), name)

prof = {"notify": {"webhook_cmd": ["x"]}}
b.notify(prof, "ok", "nothing to do", level="log")
check("log level not posted without a log channel", not posted)
b.notify(prof, "waiting", "needs your OK")
check("action posted to the desk", len(posted) == 1)
b.notify({"notify": {"webhook_cmd": ["x"], "log_webhook_cmd": ["y"]}}, "ok", "scan quiet", level="log")
check("log level posted when a log channel is set", len(posted) == 2)
rows = [json.loads(x) for x in (tmp / "activity.jsonl").read_text().splitlines()]
check("everything recorded in activity.jsonl", [r["level"] for r in rows] == ["log", "action", "log"])
print(f"{ok} / {total}"); sys.exit(ok != total)
