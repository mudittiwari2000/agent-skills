"""Build Binod's OpenObserve dashboard and load it (python3 dashboards/build.py [--print]).

Panels are SQL over the streams obs.py ships (binod_events, binod_failures, binod_denials,
binod_log) and Claude Code's own OpenTelemetry (claude_code, tagged binod_job/binod_workflow).
Re-running replaces the dashboard. claude-code.dashboard.json is OpenObserve's community
Claude Code dashboard (github.com/openobserve/dashboards), loaded alongside.
"""
import copy, json, pathlib, re, sys, urllib.request, urllib.error

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
import obs  # noqa: E402

TEMPLATE = json.loads((HERE / "claude-code.dashboard.json").read_text())["tabs"][0]["panels"][0]
FINAL = "status IN ('done','blocked','failed','awaiting_approval','rejected','notified','expired')"
JOBS = f"\"binod_events\" WHERE kind IN ('job_finished','job_backfill') AND {FINAL}"
WORKER = "\"claude_code\" WHERE binod_job IS NOT NULL AND binod_job <> '0'"


def table_cols(sql):
    """Column names of a SELECT, for table panels (OpenObserve renders only the listed columns)."""
    body = re.search(r"SELECT (.*?) FROM ", sql, re.S).group(1)
    parts, depth, cur = [], 0, ""
    for ch in body:
        depth += ch == "("; depth -= ch == ")"
        if ch == "," and depth == 0:
            parts.append(cur); cur = ""
        else:
            cur += ch
    parts.append(cur)
    return [re.split(r"\s+AS\s+", c.strip(), flags=re.I)[-1].strip('"') for c in parts]


def panel(n, typ, title, sql, stream, x=(), y=(), breakdown=(), w=12, h=8, xpos=0, ypos=0, unit=None, desc="", decimals=0):
    p = copy.deepcopy(TEMPLATE)
    p.update(id=f"Panel_ID{n}", type=typ, title=title, description=desc)
    p["config"]["unit"] = unit
    p["config"]["decimals"] = decimals
    p["config"]["show_symbol"] = typ == "line"
    p["config"]["wrap_table_cells"] = typ == "table"
    q = p["queries"][0]
    q["query"] = sql
    q["fields"].update(stream=stream, stream_type="logs",
                       x=[{"label": l, "alias": f"x_axis_{i+1}", "column": f"x_axis_{i+1}", "color": None} for i, l in enumerate(x)],
                       y=[{"label": l, "alias": f"y_axis_{i+1}", "column": f"y_axis_{i+1}", "color": None,
                           "aggregationFunction": "count", "isDerived": False} for i, l in enumerate(y)],
                       breakdown=[{"label": l, "alias": f"breakdown_{i+1}", "column": f"breakdown_{i+1}", "color": None}
                                  for i, l in enumerate(breakdown)])
    if typ == "table":
        q["fields"]["x"] = [{"label": c.replace("_", " "), "alias": c, "column": c, "color": None, "isDerived": False}
                            for c in table_cols(sql)]
    p["layout"] = {"x": xpos, "y": ypos, "w": w, "h": h, "i": n, "moved": False}
    return p


def dashboard():
    P = []
    a = P.append
    # Row 1: headline numbers
    a(panel(1, "metric", "Jobs finished", f"SELECT COUNT(*) AS \"y_axis_1\" FROM {JOBS}", "binod_events", y=["Jobs"], w=12, h=6, xpos=0, ypos=0))
    a(panel(2, "metric", "Blocked or failed (%)",
            f"SELECT ROUND(100.0 * SUM(CASE WHEN status IN ('blocked','failed') THEN 1 ELSE 0 END) / NULLIF(COUNT(*),0), 1) AS \"y_axis_1\" FROM {JOBS}",
            "binod_events", y=["%"], w=12, h=6, xpos=12, ypos=0, unit="percent", decimals=1))
    a(panel(3, "metric", "Guard refusals", "SELECT COUNT(*) AS \"y_axis_1\" FROM \"binod_denials\"", "binod_denials", y=["Refusals"], w=12, h=6, xpos=24, ypos=0))
    a(panel(4, "metric", "Plan use now, 5-hour (%)",
            "SELECT ROUND(100 * util_five_hour, 0) AS \"y_axis_1\" FROM \"binod_events\" WHERE kind = 'usage' ORDER BY _timestamp DESC LIMIT 1",
            "binod_events", y=["%"], w=12, h=6, xpos=36, ypos=0, unit="percent"))
    # Row 2: jobs over time and by workflow
    a(panel(5, "stacked", "Jobs per day by outcome",
            f"SELECT histogram(_timestamp, '1 day') AS \"x_axis_1\", COUNT(*) AS \"y_axis_1\", status AS \"breakdown_1\" FROM {JOBS} GROUP BY x_axis_1, breakdown_1 ORDER BY x_axis_1",
            "binod_events", x=["Day"], y=["Jobs"], breakdown=["Outcome"], w=24, h=9, xpos=0, ypos=6))
    a(panel(6, "stacked", "Jobs by workflow and outcome",
            f"SELECT workflow AS \"x_axis_1\", COUNT(*) AS \"y_axis_1\", status AS \"breakdown_1\" FROM {JOBS} GROUP BY x_axis_1, breakdown_1 ORDER BY y_axis_1 DESC",
            "binod_events", x=["Workflow"], y=["Jobs"], breakdown=["Outcome"], w=24, h=9, xpos=24, ypos=6))
    # Row 3: failures
    a(panel(7, "table", "Recent failure cards",
            "SELECT at, job_id, workflow, category, cause, unblock, prevent, repeats FROM \"binod_failures\" ORDER BY _timestamp DESC LIMIT 50",
            "binod_failures", w=32, h=10, xpos=0, ypos=15, desc="Every blocked or failed job's diagnosis; repeats > 0 means the same failure came back (a Binod gap)."))
    a(panel(8, "pie", "Failure categories",
            "SELECT category AS \"x_axis_1\", COUNT(*) AS \"y_axis_1\" FROM \"binod_failures\" GROUP BY x_axis_1 ORDER BY y_axis_1 DESC",
            "binod_failures", x=["Category"], y=["Failures"], w=16, h=10, xpos=32, ypos=15))
    # Row 4: guard refusals and time per workflow
    a(panel(9, "table", "Guard refusals by rule",
            "SELECT workflow, tool, SUBSTR(reason, 1, 140) AS rule, COUNT(*) AS times, MAX(at) AS last FROM \"binod_denials\" GROUP BY workflow, tool, rule ORDER BY times DESC LIMIT 30",
            "binod_denials", w=28, h=9, xpos=0, ypos=25, desc="What the guard refused. A rule refused again and again usually means a prompt or skill should say it up front."))
    a(panel(10, "bar", "Start to finish per workflow, avg (min)",
            f"SELECT workflow AS \"x_axis_1\", ROUND(AVG(run_s) / 60.0, 1) AS \"y_axis_1\" FROM {JOBS} AND run_s IS NOT NULL GROUP BY x_axis_1 ORDER BY y_axis_1 DESC",
            "binod_events", x=["Workflow"], y=["Minutes"], w=20, h=9, xpos=28, ypos=25))
    # Row 5: plan usage and scans
    a(panel(11, "line", "Plan use over time (%)",
            "SELECT histogram(_timestamp) AS \"x_axis_1\", ROUND(100 * MAX(util_five_hour), 0) AS \"y_axis_1\", ROUND(100 * MAX(util_seven_day), 0) AS \"y_axis_2\" FROM \"binod_events\" WHERE kind = 'usage' GROUP BY x_axis_1 ORDER BY x_axis_1",
            "binod_events", x=["Time"], y=["5-hour", "Weekly"], w=24, h=8, xpos=0, ypos=34, unit="percent"))
    a(panel(12, "line", "Scan duration (s)",
            "SELECT histogram(_timestamp) AS \"x_axis_1\", ROUND(AVG(duration_s), 0) AS \"y_axis_1\" FROM \"binod_events\" WHERE kind = 'scan' GROUP BY x_axis_1 ORDER BY x_axis_1",
            "binod_events", x=["Time"], y=["Seconds"], w=24, h=8, xpos=24, ypos=34))
    # Row 6: inside the workers (Claude Code telemetry)
    a(panel(13, "stacked", "Worker tool calls by workflow",
            f"SELECT binod_workflow AS \"x_axis_1\", COUNT(*) AS \"y_axis_1\", tool_name AS \"breakdown_1\" FROM {WORKER} AND event_name = 'tool_decision' GROUP BY x_axis_1, breakdown_1 ORDER BY y_axis_1 DESC",
            "claude_code", x=["Workflow"], y=["Calls"], breakdown=["Tool"], w=24, h=9, xpos=0, ypos=42))
    a(panel(14, "table", "Worker tool calls refused or failing",
            f"SELECT binod_job, binod_workflow, tool_name, decision, source, COUNT(*) AS times FROM {WORKER} AND event_name = 'tool_decision' AND decision <> 'accept' GROUP BY binod_job, binod_workflow, tool_name, decision, source ORDER BY times DESC LIMIT 30",
            "claude_code", w=24, h=9, xpos=24, ypos=42))
    # Row 7: recent jobs and watcher errors
    a(panel(15, "table", "Recent jobs",
            f"SELECT at, job, workflow, status, source, ROUND(run_s / 60.0, 1) AS run_min, turns, attempts, target FROM {JOBS} ORDER BY _timestamp DESC LIMIT 50",
            "binod_events", w=28, h=10, xpos=0, ypos=51))
    a(panel(16, "table", "Watcher errors and warnings",
            "SELECT at, msg FROM \"binod_log\" WHERE msg LIKE '%error%' OR msg LIKE '%failed%' OR msg LIKE '%timeout%' OR msg LIKE '%refused%' ORDER BY _timestamp DESC LIMIT 50",
            "binod_log", w=20, h=10, xpos=28, ypos=51))
    # Row 0 (top): the bug backlog
    for q in P:
        q["layout"]["y"] += 10
    COLS = ("CONCAT('B', CAST(id AS VARCHAR)) AS issue, last_value(status ORDER BY _timestamp) AS status, kind, workflow, "
            "MAX(count) AS times, MAX(regressions) AS regressions, MAX(last_seen) AS last_seen, title, "
            "last_value(root_cause ORDER BY _timestamp) AS root_cause FROM \"binod_issues\" GROUP BY id, kind, workflow, title ")
    a(panel(17, "table", "Open Binod issues", "SELECT " + COLS +
            "HAVING last_value(status ORDER BY _timestamp) IN ('open','proposed') ORDER BY regressions DESC, times DESC LIMIT 100",
            "binod_issues", w=28, h=10, xpos=0, ypos=0,
            desc="Binod's own bug backlog (issues.py): filed automatically from failures, guard refusals, watcher errors and missed scans; worked on by the daily binod-improve run. `bugs` in the desk lists them."))
    a(panel(18, "table", "All Binod issues", "SELECT " + COLS + "ORDER BY times DESC LIMIT 200",
            "binod_issues", w=20, h=10, xpos=28, ypos=0))
    d = copy.deepcopy(json.loads((HERE / "claude-code.dashboard.json").read_text()))
    d.update(dashboardId="binod_overview", title="Binod overview",
             description="Agent Binod: jobs, outcomes, failure cards, guard refusals, plan use and worker activity. Built by binod/dashboards/build.py.")
    d["tabs"] = [{"tabId": "default", "name": "Overview", "panels": P}]
    d["defaultDatetimeDuration"] = {"type": "relative", "relativeTimePeriod": "7d", "startTime": 0, "endTime": 0}
    return d


def api(c, method, path, body=None):
    req = urllib.request.Request(c["url"] + path, method=method, data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Authorization": c["auth"], "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read() or b"{}")


def load(c, d):
    existing = api(c, "GET", "/api/default/dashboards").get("dashboards", [])
    for e in existing:
        v = next((e[k] for k in e if k.startswith("v") and isinstance(e[k], dict)), {}) or e
        if v.get("title") == d["title"]:
            api(c, "DELETE", f"/api/default/dashboards/{v.get('dashboardId') or e.get('dashboard_id')}")
    return api(c, "POST", "/api/default/dashboards", d)


if __name__ == "__main__":
    d = dashboard()
    if "--print" in sys.argv:
        print(json.dumps(d, indent=1)); sys.exit()
    c = obs.config()
    if not c:
        sys.exit("OpenObserve isn't configured (see obs.py)")
    for dd in (d, json.loads((HERE / "claude-code.dashboard.json").read_text())):
        r = load(c, dd)
        print(dd["title"], "->", (r.get("v5") or r).get("dashboardId", r) if isinstance(r, dict) else r)
