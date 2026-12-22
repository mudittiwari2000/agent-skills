"""Re-reviews: when the MR sensors and the chat scan queue another review of the same MR."""
import json, os, sys, tempfile, time
os.environ["BINOD_STATE"] = tempfile.mkdtemp()
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import binod as b

ME, URL, PATH = "me", "https://gitlab.example.com/g/p/-/merge_requests/7", "projects/g%2Fp/merge_requests/7"
PROF = {"gitlab_username": ME, "slack_user_id": "U0ME", "slack_desk_channel_id": "C0DESK", "scan_tools": ["x"], "work_dir": "/tmp"}
CFG = {**b.load_config(), "mode": "live", "watch_channels": [{"id": "C0REV", "name": "#rev", "purpose": "all"}]}
b.notify = lambda *a, **k: None
b.log = lambda *a, **k: None
b.gitlab_allowed = lambda cfg, mr: True
gl = {}


def fake_glab(path, tries=3):
    gl["calls"].append(path)
    if path == PATH:
        return {"sha": gl["sha"], "state": gl["state"], "author": {"username": gl.get("author", "ann")}}
    if path.startswith(PATH + "/discussions"):
        return gl["discs"]
    if path == "user":
        return {"id": 1}
    if "reviewer_username" in path and gl.get("reviewer"):
        return [{"web_url": URL, "sha": gl["sha"], "title": "t", "author": {"username": "ann", "name": "Ann"}}]
    return []


b.glab = fake_glab
note = lambda who, resolved=False: {"resolvable": True, "resolved": resolved, "author": {"username": who}}
OPEN, ANSWERED, RESOLVED = ({"notes": [note(ME)]}, {"notes": [note(ME), note("ann")]}, {"notes": [note(ME, True), note("ann", True)]})


def fresh(discs, sha="new", state="opened", **kw):
    """A database with one finished review of commit `old`, asked for in chat."""
    if b.DB_PATH.exists():
        b.DB_PATH.unlink()
    con = b.db()
    gl.clear(); gl.update(sha=sha, state=state, discs=discs, calls=[], **kw)
    b.meta_set(con, "gitlab_seeded", True)
    b.meta_set(con, f"reviewed-sha:{URL}", "old")
    con.execute("INSERT INTO jobs (workflow,target,lock,source,payload,status,created,started) VALUES ('mr-review',?,?,'slack',?,'done',?,?)",
                (URL, f"mr-review:{URL}", json.dumps({"channel_id": "C0REV", "thread_ts": "1.0", "permalink": "https://chat/p1"}), b.iso(), b.iso()))
    con.commit()
    return con


def queued(con):
    return con.execute("SELECT COUNT(*) FROM jobs WHERE status='queued'").fetchone()[0]


def tick(*a, **k):
    con = fresh(*a, **k); b.gitlab_tick(con, PROF, CFG); b.gitlab_tick(con, PROF, CFG)
    return con


def ask(con, ts, **kw):
    b.handle_item(con, PROF, CFG, {"kind": "review_request", "channel_id": "C0REV", "ts": ts, "thread_ts": "1.0", "mr_url": URL,
                                   "from_id": "U0ANN", "from_name": "Ann", "text": "comments resolved", "permalink": "https://chat/p2", **kw})


cases = []
con = tick([RESOLVED, ANSWERED])
cases.append(("new commit, all threads answered: one job", queued(con), 1))
cases.append(("the re-review keeps the chat thread", json.loads(con.execute("SELECT payload FROM jobs WHERE status='queued'").fetchone()[0])["thread_ts"], "1.0"))
cases.append(("an unanswered thread: none", queued(tick([RESOLVED, OPEN])), 0))
cases.append(("no thread of mine: none", queued(tick([{"notes": [note("bob")]}])), 0))
cases.append(("same commit: none", queued(tick([RESOLVED], sha="old")), 0))
cases.append(("my own MR: none", queued(tick([RESOLVED], author=ME)), 0))
con = tick([RESOLVED], state="merged")
cases.append(("merged: none, and polled once only", (queued(con), gl["calls"].count(PATH)), (0, 1)))
cases.append(("as a GitLab reviewer too: one job, not two", queued(tick([RESOLVED], reviewer=True)), 1))
cases.append(("GitLab reviewer, commit already reviewed: none", queued(tick([RESOLVED], sha="old", reviewer=True)), 0))
for reviewer in (False, True):
    con = fresh([RESOLVED], reviewer=reviewer)
    con.execute("INSERT INTO jobs (workflow,target,lock,status,created) VALUES ('mr-review',?,?,'running',?)", (URL, f"mr-review:{URL}", b.iso())); con.commit()
    b.gitlab_tick(con, PROF, CFG)
    during = queued(con)
    con.execute("UPDATE jobs SET status='done' WHERE status='running'"); con.commit()
    b.gitlab_tick(con, PROF, CFG)
    cases.append((f"push during a review waits, then runs (reviewer={reviewer})", (during, queued(con)), (0, 1)))

con = fresh([]); later = time.time() + 60
b.mark_seen(con, f"review-slack:{URL}")
ask(con, f"{later:.6f}")
cases.append(("a second chat request for the same MR runs", queued(con), 1))
con = fresh([]); ask(con, f"{time.time() - 600:.6f}")
cases.append(("a request older than the finished review is covered", queued(con), 0))

# dispatch records the commit a review starts from, but not on a resume
b.usage_gate = lambda *a: ("ok", "", None)
b.worker_cmd = lambda prof, cfg, j: (["true"], dict(os.environ), "sid")
for attempts, want in ((0, "head"), (1, "old")):
    con = fresh([], sha="head")
    con.execute("INSERT INTO jobs (workflow,target,lock,status,created,attempts) VALUES ('mr-review',?,?,'queued',?,?)", (URL, f"mr-review:{URL}", b.iso(), attempts)); con.commit()
    b.RUNNING.clear(); b.dispatch(con, PROF, {**CFG, "workflows": {**CFG["workflows"], "mr-review": {**CFG["workflows"]["mr-review"], "work_hours_only": False}}})
    cases.append((f"commit recorded at start (attempts={attempts})", b.meta_get(con, f"reviewed-sha:{URL}"), want))

# scan: the prompt formats, and old messages in the 2-day window are never acted on
con = fresh([]); last = time.time() - 300; got = []; prompts = []
b.meta_set(con, "last_scan_epoch", last)
item = lambda ts, kind="mention": {"kind": kind, "channel_id": "C0REV", "ts": ts}
b.run_claude = lambda prompt, **k: prompts.append(prompt) or {"structured": {"items": [
    item(f"{last - 7200:.6f}"), item(f"{last + 10:.6f}"), item("446930", "jira_mention")]}}
b.handle_item = lambda con, prof, cfg, it: got.append(it["ts"])
b.scan(con, PROF, CFG)
cases.append(("scan drops old messages, keeps new ones and Jira", got, [f"{last + 10:.6f}", "446930"]))
cases.append(("scan reads two days of parents", f"oldest {last - 2 * 86400:.6f}" in prompts[0], True))
day = b.dt.datetime.fromtimestamp(last - 90 - 86400).strftime("%Y-%m-%d")
cases.append(("searches start a day earlier", prompts[0].count(f"after:{day}"), 2))

bad = [c for c in cases if c[1] != c[2]]
for c in cases:
    print("OK  " if c[1] == c[2] else "FAIL", c[0], c[1])
print(len(cases) - len(bad), "/", len(cases))
sys.exit(1 if bad else 0)
