"""issues.py: filing, dedup, regressions, collection (python3 tests/test_issues.py)."""
import json, pathlib, sqlite3, sys, tempfile
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import issues as iss
import failures as fl

tmp = pathlib.Path(tempfile.mkdtemp()); (tmp / "logs").mkdir()
con = sqlite3.connect(tmp / "t.db"); con.row_factory = sqlite3.Row
con.execute("CREATE TABLE meta (k TEXT PRIMARY KEY, v TEXT)"); fl.init(con); iss.init(con)
ok = total = 0
def check(name, cond):
    global ok, total
    total += 1; ok += bool(cond); print("OK  " if cond else "FAIL", name)

a = iss.file(con, "watcher", "watcher: loop error 12", key="loop error 12", at="2026-12-20T10:00:00+00:00")
b = iss.file(con, "watcher", "watcher: loop error 99", key="loop error 99", at="2026-12-20T11:00:00+00:00")
check("numbers don't split an issue", a == b)
check("count rises", con.execute("SELECT count FROM issues WHERE id=?", (a,)).fetchone()[0] == 2)
iss.set_status(con, a, "fixed", fixed_in="abc123")
con.execute("UPDATE issues SET fixed_at='2026-12-21T00:00:00+00:00' WHERE id=?", (a,))
iss.file(con, "watcher", "watcher: loop error 7", key="loop error 7", at="2026-12-22T00:00:00+00:00")
r = con.execute("SELECT status, regressions FROM issues WHERE id=?", (a,)).fetchone()
check("comes back after a fix -> reopened as regression", r["status"] == "open" and r["regressions"] == 1)
iss.set_status(con, a, "wontfix")
check("bad status refused", not iss.set_status(con, a, "maybe"))

(tmp / "logs/denials.jsonl").write_text(json.dumps({"at": "2026-12-22T01:00:00+00:00", "job": "5", "workflow": "mr-review",
                                                    "tool": "Bash", "reason": "A GitLab comment is posted without the line"}) + "\n")
(tmp / "logs/binod.log").write_text("2026-12-22T01:00:00+00:00 job 5 started pid 1\n"
                                    "2026-12-22T01:01:00+00:00 loop error: KeyError('x')\n"
                                    "2026-12-22T01:02:00+00:00 scan: Slack not read (attempt 1); window kept\n")
n = iss.collect(con, tmp)
kinds = sorted(r[0] for r in con.execute("SELECT kind FROM issues WHERE first_seen >= '2026-12-22T01'"))
check("collect files refusal, watcher error and scan miss", kinds == ["refusal", "scan", "watcher"])
check("collect is incremental", iss.collect(con, tmp) == 0)
with open(tmp / "logs/binod.log", "a") as f:
    f.write("2026-12-22T02:00:00+00:00 loop error: KeyError('x')\n")
iss.collect(con, tmp)
check("a new line raises the same issue", con.execute("SELECT count FROM issues WHERE kind='watcher' AND first_seen >= '2026-12-22T01'").fetchone()[0] == 2)
print(f"{ok} / {total}"); sys.exit(ok != total)
