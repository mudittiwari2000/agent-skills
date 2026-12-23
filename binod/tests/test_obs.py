"""obs.py: redaction and log parsing (python3 tests/test_obs.py)."""
import pathlib, sys
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import obs

CASES = [
    ("login failed: 'wZI660y-9FTMVXyABCDEFGHIJKLMNOPQRSTUVWXYZabcdef0123'", "login failed: '[redacted]'"),
    ("https://x/?user_code=ABCD-EFGH&access_token=abc123xyz&x=1", "https://x/?user_code=[redacted]&access_token=[redacted]&x=1"),
    ("merge_requests?author_username=someone.dev&updated_after=2026-12-15T13:45:21Z", None),
    ("select:mcp__claude_ai_Slack__slack_read_channel", None),
    ("session f515a86d-78db-48fa-9a51-14c0d53cafd7 sha 8a86819ec6969bcc98080e05286ef364b4f650df", None),
    ("/srv/app/agent/prompts/worker.md", None),
    ("Zq7Lm2Xv9Rt4Wn8Ks3Pd6Hy1Bc5Fg0Ja", "[redacted]"),
    ("job 12 -> done ($0.39)", None),
]
ok = 0
for text, want in CASES:
    got = obs.redact(text); want = text if want is None else want
    good = got == want; ok += good
    print("OK  " if good else "FAIL", text[:60], "->", got[:60])
rec = obs._parse("binod_log", "2026-12-23T13:18:01+00:00 job 42 started pid 9")
good = rec["job"] == 42 and rec["_timestamp"] > 0; ok += good
print("OK  " if good else "FAIL", "log line parsed with job id")
total = len(CASES) + 1
print(f"{ok} / {total}"); sys.exit(ok != total)
