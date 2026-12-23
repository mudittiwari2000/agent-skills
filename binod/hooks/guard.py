#!/usr/bin/env python3
"""PreToolUse guard for Agent Binod worker sessions.

Loaded only through `claude --settings binod/worker-settings.json`, and a no-op
unless BINOD_JOB is set, so interactive sessions are never affected.

It classifies each tool call into a category and allows it only when the job's
BINOD_ALLOW list includes that category:

  git_push       git push (feature branches only; see ALWAYS_BLOCKED)
  gitlab_write   MR notes, replies, resolves, MR create/update, glab api writes
  jira_write     comments, transitions, field updates
  slack_send     messages, replies, reactions, canvases (posts as the user)
  slack_draft    unsent drafts the user sends themselves (no longer checked: drafts are
                 allowed in every job, to any conversation, since 17 Dec 2026)
  artifact_write publishing or editing claude.ai artifacts
  canvas_sync    replace control-canvas tables with the exact content Binod prepared (internal)
  ci_play        playing a manual CI job, and only the job ids the user approved
                 (BINOD_PLAY_JOBS); retries, cancels and new pipelines are refused
  artifact_status  (scan only) dashboard status/ and commands/ documents

Some actions are blocked for every job: merging or approving MRs, creating or
pushing tags, pushing to protected branches, asking the user a question (no
one is there), scheduling cron jobs, editing Binod's own config, hooks or the
Slack allowlist, and writing the dashboard's config.

Top-level Slack posts are made once (18 Dec 2026, a testing request went out twice):
a post naming a ticket, MR or release tag is refused when any Binod job already sent
or drafted a top-level message about it in that conversation in the last 24 hours
(the owner may have sent the draft), and a send needs a read of the conversation in
this session first, so the job sees what people already posted by hand. The owner's
`approve N` for that conversation (BINOD_SEND_GRANT) overrides both. Successful sends
and drafts are written to $BINOD_STATE/posts.jsonl by this script run as a
PostToolUse hook (`guard.py --post`).

Anything posted without the user reading it first (gitlab notes and replies,
Slack messages, Jira comments) must carry the disclosure marker
(BINOD_DISCLOSURE_MARKER, default "Agent Binod"). The mr-review posting scripts
add it themselves from AGENT_DISCLOSURE; other routes are checked here.
"""

import hashlib
import json
import os
import re
import shlex
import sys
from pathlib import Path

JOB = os.environ.get("BINOD_JOB")
ALLOW = set(filter(None, os.environ.get("BINOD_ALLOW", "").split(",")))
MARKER = os.environ.get("BINOD_DISCLOSURE_MARKER", "Agent Binod")
DASHBOARD = os.environ.get("BINOD_DASHBOARD_SLUG", "")
PLAY_JOBS = set(filter(None, os.environ.get("BINOD_PLAY_JOBS", "").split(",")))
PROTECTED = os.environ.get("BINOD_PROTECTED_BRANCHES", "main,master,develop").split(",")
SELF_PATHS = [p for p in os.environ.get("BINOD_SELF_PATHS", "").split(":") if p] + [
    "/.claude/settings.json", "/agent-skills/binod/", "slack-send-allowlist", "/.local/state/binod/config.json",
]


TOOL_NAME = ""


def log_denial(reason):
    """Every refusal goes to logs/denials.jsonl, so the job's failure card can show exactly what was refused."""
    try:
        state = os.environ.get("BINOD_STATE")
        if state and JOB:
            from datetime import datetime, timezone
            with open(os.path.join(state, "logs", "denials.jsonl"), "a") as f:
                f.write(json.dumps({"at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "job": JOB,
                                    "workflow": os.environ.get("BINOD_WORKFLOW"), "tool": TOOL_NAME,
                                    "reason": reason[:400]}) + "\n")
    except Exception:  # noqa: BLE001
        pass


def decide(reason=None):
    if reason:
        log_denial(reason)
        print(json.dumps({"hookSpecificOutput": {
            "hookEventName": "PreToolUse", "permissionDecision": "deny",
            "permissionDecisionReason": f"[Binod guard] {reason}"}}))
    sys.exit(0)


def need(cat, what):
    if cat not in ALLOW:
        decide(f"{what} needs '{cat}', which this job ({os.environ.get('BINOD_WORKFLOW')}) does not have. "
               "Stop and finish with status needs_approval, describing exactly this action in approval_ask.")


def need_disclosure(text, what):
    if MARKER.lower() not in (text or "").lower():
        line = os.environ.get("BINOD_DISCLOSURE_SLACK" if "Slack" in what else "AGENT_DISCLOSURE", "")
        decide(f"{what} is posted without the user reading it first, so it must start with the disclosure "
               f"line. Add this as the first line and retry: {line}")


def referenced_files(cmd):
    """Text of files a command posts from: body=@file, --input file, -F x=@file."""
    out = []
    for m in re.finditer(r"(?:=@|--input\s+)([^\s'\"]+)", cmd):
        p = Path(os.path.expanduser(m.group(1)))
        if m.group(1) != "-" and p.is_file() and p.stat().st_size < 2_000_000:
            out.append(p.read_text(errors="ignore"))
    return "\n".join(out)


def segments(cmd):
    """Split a shell script into its simple commands at unquoted ; && || | and newlines."""
    out, cur, q, i = [], "", None, 0
    while i < len(cmd):
        ch = cmd[i]
        if q:
            cur += ch
            if ch == "\\" and q == '"' and i + 1 < len(cmd):
                cur += cmd[i + 1]; i += 1
            elif ch == q:
                q = None
        elif ch in "'\"":
            q = ch; cur += ch
        elif ch == "\\" and i + 1 < len(cmd):
            cur += ch + cmd[i + 1]; i += 1
        elif ch in ";|\n" or (ch == "&" and cmd[i + 1:i + 2] == "&"):
            out.append(cur); cur = ""
            if cmd[i + 1:i + 2] in ("&", "|") and ch in "&|":
                i += 1
        else:
            cur += ch
        i += 1
    out.append(cur)
    return [x for x in out if x.strip()]


def is_self(path):
    path = path.strip("'\"")
    return any(p in path or p in path.rstrip("/") + "/" for p in SELF_PATHS)


def writes_self(cmd):
    """Does any command in the script write to Binod's own files? Checked per command, following cd
    (relative paths are resolved against it), so a 2>/dev/null or a read elsewhere in the script no
    longer counts as a write."""
    cwd = ""

    def full(t):
        t = t.strip("'\"")
        return t if t.startswith(("/", "~")) or not cwd else cwd.rstrip("/") + "/" + t

    for seg in segments(cmd):
        c = " ".join(seg.split())
        m = re.match(r"(?:\S+=\S+\s+)*cd\s+(\S+)", c)
        if m:
            cwd = full(m.group(1)) + "/"
            c = c[m.end():].lstrip()
            if not c:
                continue
        targets = [t for t in re.findall(r"(?<![0-9&<])>>?\s*([^\s;|&<>]+)", c) if t != "/dev/null" and not t.startswith("&")]
        if any(is_self(full(t)) for t in targets):
            return True
        if re.search(r"\btee\b|\bsed\s+(-\w*i|--in-place)|\bmv\b|\bcp\b|\brm\b|\bchmod\b|\btruncate\b|\bln\b|\bpatch\b|\bgit\s+apply\b", c) and (
                is_self(cwd) or any(is_self(full(w)) for w in c.split()[1:] if not w.startswith("-"))):
            return True
    return False


def in_review_thread(tool, dest, ts):
    """An mr-review job may reply in the thread where its review was requested (DMs included), and react
    on that message, nowhere else in that conversation (user, 16 Dec 2026). The watcher sets
    BINOD_REVIEW_THREAD=<channel>:<thread ts> from the job's own record, not from the worker."""
    rt = os.environ.get("BINOD_REVIEW_THREAD", "")
    return bool(rt and ts and os.environ.get("BINOD_WORKFLOW") == "mr-review"
                and tool in ("slack_send_message", "slack_add_reaction") and rt == f"{dest}:{ts}")


def check_glab_write(c):
    glab_write = re.search(r"\bglab\s+mr\s+(note|create|update|close|reopen|comment)\b", c) or (
        re.search(r"\bglab\s+api\b", c) and (
            re.search(r"(-X|--method)\s*['\"]?(POST|PUT|PATCH|DELETE)", c, re.I) or
            (re.search(r"\s(-f|-F|--field|--raw-field|--input)(\s|=)", c) and not re.search(r"(-X|--method)\s*['\"]?GET", c, re.I))))
    if not glab_write:
        return
    need("gitlab_write", "A GitLab write")
    resolve_only = (re.search(r"(-X|--method)\s*['\"]?PUT", c, re.I) and re.search(r"discussions/(?:[0-9a-f]+|\$\{?\w+\}?)(\?resolved=(true|false))?(?![\w/])", c)
                    and re.search(r"resolved=(true|false)", c) and not re.search(r"\bbody\b|--input|=@", c))
    if resolve_only:
        return  # resolving or reopening a thread posts no text, so no disclosure is needed
    if re.search(r"(notes|discussions)\b|mr\s+note|mr\s+comment", c):
        need_disclosure(c + "\n" + referenced_files(c), "A GitLab comment")


def check_bash(cmd):
    # Normalise git global options (git -C dir / -c k=v / --git-dir=x) so "git -C x push" reads "git push".
    c = " ".join(cmd.split())
    c = re.sub(r"\bgit((?:\s+-[Cc]\s+\S+|\s+--(?:git-dir|work-tree|namespace)[=\s]\S+|\s+--no-pager|\s+--bare)+)\s+", "git ", c)
    if writes_self(cmd):
        decide("Binod jobs may not change Binod's config, hooks, settings or the Slack allowlist.")
    if re.search(r"\bgit\s+tag\b(?!\s+(-l|--list|-n|--contains|--points-at)\b)\s+\S", c) or \
       re.search(r"\bgit\s+push\b.*(--tags|refs/tags/|--mirror)", c) or re.search(r"\bglab\s+release\s+create\b", c):
        decide("Creating or pushing tags is the user's job (never create release tags).")
    if re.search(r"\bglab\s+mr\s+(merge|approve|revoke)\b", c) or re.search(r"merge_requests/\d+/(merge|approve|unapprove)\b", c):
        decide("Binod never merges or approves MRs; the user does.")
    if re.search(r"\bgit\s+push\b.*\s(-f|--force)\b", c) and "--force-with-lease" not in c:
        decide("Use --force-with-lease, never --force.")
    if re.search(r"\bgit\s+push\b", c):
        tokens = re.split(r"\s+", c[c.index("git push"):].split("&&")[0].split(";")[0])
        if any(t.split(":")[-1] in PROTECTED for t in tokens[2:] if not t.startswith("-")):
            decide("Pushing to a protected branch is never allowed.")
        need("git_push", "git push")
    check_ci(c)
    if re.search(r"(gitlab_review\.py)\s+(post|inline)\b", c) and "--dry-run" not in c:
        need("gitlab_write", "Posting a review to GitLab")
        return  # the script adds the disclosure itself
    if re.search(r"jira_review\.py\s+comment\b", c):
        need("jira_write", "Posting a review comment to Jira")
        return
    # Judge each command of a script on its own: flags and paths from a neighbouring read-only command
    # (glab mr view -F json, grep -F, a GET on .../notes) must not make another one look like a post.
    for seg in segments(cmd):
        check_glab_write(" ".join(seg.split()))
    if re.search(r"\bcurl\b.*atlassian\.net.*(-X\s*(POST|PUT|DELETE)|--data|-d\s)", c, re.I):
        need("jira_write", "A Jira write")
    if re.search(r"\bcurl\b.*slack\.com/api/(chat\.|reactions\.)", c):
        decide("Post to Slack through the Slack tools so the send guard sees it.")


def block_hash(md):
    """Same normalisation as canvas.block_hash."""
    norm = "\n".join(ln.rstrip() for ln in str(md or "").strip().replace("\r\n", "\n").split("\n"))
    return hashlib.sha256(norm.encode()).hexdigest()


def check_canvas_sync(inp):
    """The canvas-sync job may only replace sections of the control canvas with the exact
    tables the watcher rendered after a desk allowlist change (hashes in BINOD_CANVAS_BLOCKS)."""
    cid, blocks = os.environ.get("BINOD_CANVAS_ID", ""), set(filter(None, os.environ.get("BINOD_CANVAS_BLOCKS", "").split(",")))
    if not cid or str(inp.get("canvas_id", "")) != cid:
        decide("canvas_sync may edit only the control canvas.")
    secs = inp.get("sections") or ([{"edit_type": inp.get("action"), "section_id": inp.get("section_id"),
                                     "content": inp.get("content")}] if inp.get("action") else [])
    if not secs:
        decide("canvas_sync needs explicit section replacements.")
    for sec in secs:
        if sec.get("edit_type") != "replace" or not sec.get("section_id"):
            decide("canvas_sync may only replace existing sections, never append, prepend or delete.")
        if block_hash(sec.get("content")) not in blocks:
            decide("canvas_sync may only write the exact tables Binod prepared; copy them byte for byte.")


def check_ci(c):
    """CI actions: play only an approved manual job; never retry, cancel, erase or start pipelines."""
    play = [m.group(1) for m in re.finditer(r"\bglab\s+(?:ci\s+trigger|job\s+play)\s+(?:\S+\s+)*?(\d+)\b", c)]
    play += [m.group(1) for m in re.finditer(r"jobs/(\d+)/play\b", c)]
    if re.search(r"\bglab\s+(ci\s+(trigger|retry|run|cancel|delete)|job\s+(play|retry|cancel))\b", c) or \
       re.search(r"jobs/\d+/(play|retry|cancel|erase)\b|pipelines/\d+/(retry|cancel)\b|/pipeline(\?|\b(?!s))|trigger/pipeline", c):
        if not play or re.search(r"\bglab\s+ci\s+(retry|run|cancel|delete)\b|\bglab\s+job\s+(retry|cancel)\b|"
                                 r"jobs/\d+/(retry|cancel|erase)\b|pipelines/\d+/(retry|cancel)\b|trigger/pipeline", c):
            decide("Binod never retries, cancels or starts pipelines. To play a manual job, finish needs_approval "
                   "with that job in play_jobs; the user approves it with `play N`.")
        need("ci_play", "Playing a CI job")
        bad = [j for j in play if j not in PLAY_JOBS]
        if bad:
            decide(f"Job(s) {', '.join(bad)} were not approved (approved: {', '.join(sorted(PLAY_JOBS)) or 'none'}). "
                   "Finish needs_approval with the exact job in play_jobs.")


# ── post ledger: one top-level post per ticket / MR / tag per conversation ──
REF_RES = [
    (re.compile(r"\b([A-Z][A-Z0-9]{1,9}-\d{2,})\b"), "{}"),                 # Jira key
    (re.compile(r"merge_requests/(\d+)"), "!{}"),                             # MR link
    (re.compile(r"(?<![\w&!])!(\d{3,})\b"), "!{}"),                           # !10248
    (re.compile(r"\b([A-Za-z][\w.-]*-v\d+\.\d+\.\d+)\b"), "{}"),          # release tag
]
LEDGER_HOURS = 24
READ_MINUTES = 30


def post_refs(text):
    refs = set()
    for rx, fmt in REF_RES:
        refs |= {fmt.format(m) for m in rx.findall(text or "")}
    return sorted(refs)


def ledger_path():
    state = os.environ.get("BINOD_STATE")
    return Path(state) / "posts.jsonl" if state else None


def ledger_entries(dest, refs):
    p = ledger_path()
    if not p or not p.exists() or not refs:
        return []
    from datetime import datetime, timedelta, timezone
    cut = datetime.now(timezone.utc) - timedelta(hours=LEDGER_HOURS)
    out = []
    for line in p.read_text(errors="ignore").splitlines():
        try:
            e = json.loads(line)
            if e.get("channel") == dest and not e.get("thread_ts") and set(e.get("refs") or []) & set(refs) \
                    and datetime.fromisoformat(e["at"]) >= cut:
                out.append(e)
        except Exception:  # noqa: BLE001
            continue
    return out


def read_recently(transcript, dest):
    """True when this session read the conversation (slack_read_channel / _thread, or a search
    scoped to it) in the last READ_MINUTES."""
    try:
        from datetime import datetime, timedelta, timezone
        cut = datetime.now(timezone.utc) - timedelta(minutes=READ_MINUTES)
        lines = Path(transcript).read_text(errors="ignore").splitlines()
    except Exception:  # noqa: BLE001
        return False
    for line in reversed(lines):
        if '"tool_use"' not in line or dest not in line:
            continue
        try:
            e = json.loads(line)
            if datetime.fromisoformat(e["timestamp"].replace("Z", "+00:00")) < cut:
                return False
            for c in e.get("message", {}).get("content") or []:
                if c.get("type") == "tool_use" and re.search(r"slack_(read_channel|read_thread|search)", c.get("name", "")) \
                        and dest in json.dumps(c.get("input")):
                    return True
        except Exception:  # noqa: BLE001
            continue
    return False


def check_once(tool, inp, transcript):
    if inp.get("thread_ts"):
        return  # thread replies (review rounds, answers) legitimately repeat
    dest = str(inp.get("channel_id") or inp.get("channel") or "")
    grant = set(filter(None, os.environ.get("BINOD_SEND_GRANT", "").split(",")))
    if dest in grant:
        return  # the owner approved this send for this job
    refs = post_refs(inp.get("message") or inp.get("text") or "")
    prior = ledger_entries(dest, refs)
    if tool == "slack_send_message_draft":
        prior = [e for e in prior if e.get("kind") == "send"]  # replacing a draft is fine; re-drafting a sent post isn't
    if prior:
        e = prior[-1]
        who = "sent" if e.get("kind") == "send" else "left a draft of (the owner may have sent it)"
        decide(f"Job #{e.get('job')} ({e.get('workflow')}) already {who} a top-level message about "
               f"{', '.join(sorted(set(e.get('refs') or []) & set(refs)))} in {dest} at {e.get('at')}. Don't post it again. "
               "Read the conversation to see what went out; if something is genuinely still missing, finish needs_approval "
               f"with \"Send in {dest}: <why>\" so the owner decides.")
    if tool != "slack_send_message_draft" and transcript and not read_recently(transcript, dest):
        decide(f"Before a top-level post in {dest}, read it (slack_read_channel, last day or so) to check the owner or "
               "someone else hasn't already posted this (e.g. sent your draft by hand). If it's already there, don't post; "
               "otherwise retry the send.")


def record_post(ev):
    """PostToolUse: remember successful Slack sends and drafts."""
    name, inp = ev.get("tool_name", ""), ev.get("tool_input") or {}
    tool = name.rsplit("__", 1)[-1]
    if not name.startswith("mcp__claude_ai_Slack__") or tool not in ("slack_send_message", "slack_send_message_draft",
                                                                       "slack_schedule_message"):
        return
    p = ledger_path()
    if not p:
        return
    from datetime import datetime, timezone
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "a") as f:
        f.write(json.dumps({"at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "job": JOB,
                            "workflow": os.environ.get("BINOD_WORKFLOW"),
                            "kind": "draft" if tool.endswith("_draft") else "send",
                            "channel": str(inp.get("channel_id") or inp.get("channel") or ""),
                            "thread_ts": inp.get("thread_ts") or None,
                            "refs": post_refs(inp.get("message") or inp.get("text") or "")}) + "\n")


JIRA_READ = re.compile(r"__(get_|list_|search_|download_|validate_|health_check|qrspi_list|qrspi_download)")


def check_tool(name, inp, transcript=None):
    blob = json.dumps(inp)
    if name == "AskUserQuestion":
        decide("No one is at the terminal. Finish with status needs_approval and put your question in approval_ask.")
    if name == "Agent" and "fable" in str(inp.get("model", "")).lower():
        decide("Binod runs only on the plan's included usage, and fable in a headless run bills usage credits. "
               "Use opus, sonnet or haiku for the subagent.")
    if name in ("CronCreate", "ScheduleWakeup", "RemoteTrigger", "EnterPlanMode"):
        decide("Headless job: don't schedule. Finish with status waiting and recheck_in_s; Binod resumes this session.")
    if name in ("Write", "Edit", "NotebookEdit"):
        path = inp.get("file_path", "")
        if any(p in path for p in SELF_PATHS):
            decide("Binod jobs may not change Binod's config, hooks, settings or the Slack allowlist.")
        return
    if re.match(r"^mcp__[^_].*gitlab.*__", name, re.I):
        tool = name.rsplit("__", 1)[1]
        if tool in ("mr_merge",):
            decide("Binod never merges MRs; the user does.")
        if tool in ("mr_note", "mr_reply_to_discussion"):
            need("gitlab_write", "A GitLab comment")
            need_disclosure(blob, "A GitLab comment")
        elif tool in ("mr_resolve_discussion", "mr_create"):
            need("gitlab_write", f"GitLab {tool}")
        return
    if re.match(r"^mcp__[^_].*jira.*__", name, re.I):
        if JIRA_READ.search(name):
            return
        need("jira_write", f"Jira {name.rsplit('__', 1)[1]}")
        if name.endswith(("add_comment", "update_comment")):
            need_disclosure(blob, "A Jira comment")
        return
    if "Atlassian" in name and re.search(r"(create|edit|update|add|transition|delete)", name.rsplit("__", 1)[1], re.I):
        need("jira_write", "An Atlassian write")
        if "comment" in name.lower():
            need_disclosure(blob, "A Jira comment")
        return
    if name.startswith("mcp__claude_ai_Slack__"):
        tool = name.rsplit("__", 1)[1]
        if tool == "slack_send_message_draft":
            check_once(tool, inp, None)
            return  # unsent drafts are allowed in every job, to any conversation (user, 17 Dec 2026)
        elif tool in ("slack_send_message", "slack_schedule_message"):
            need("slack_send", "A Slack message")
            send_ok = set(filter(None, os.environ.get("BINOD_SEND_ALLOW", "").split(",")))
            dest = str(inp.get("channel_id") or inp.get("channel") or "")
            if dest not in send_ok and not in_review_thread(tool, dest, str(inp.get("thread_ts") or "")):
                decide(f"Binod may send only in its own reply list ({', '.join(sorted(send_ok)) or 'empty'}); "
                       f"'{dest}' is not on it. Leave an unsent draft instead, or finish needs_approval.")
            need_disclosure(inp.get("message") or inp.get("text") or blob, "A Slack message")
            check_once(tool, inp, transcript)
        elif tool == "slack_update_canvas" and "canvas_sync" in ALLOW:
            check_canvas_sync(inp)
        elif re.search(r"(create_canvas|update_canvas)", tool):
            decide("Binod jobs don't create or edit canvases; the control canvas is the user's.")
        elif re.search(r"add_reaction", tool):
            # The only reaction Binod adds is its own emoji (profile "reaction", default robot_face)
            # on a message it replied to, so people can see an agent read and answered it.
            need("slack_send", f"Slack {tool}")
            mine = os.environ.get("BINOD_REACTION") or "robot_face"
            if str(inp.get("emoji", "")).strip(":") != mine:
                decide(f"Binod reacts only with :{mine}:, on a message it replied to.")
            send_ok = set(filter(None, os.environ.get("BINOD_SEND_ALLOW", "").split(",")))
            if str(inp.get("channel_id") or "") not in send_ok and not in_review_thread(
                    "slack_add_reaction", str(inp.get("channel_id") or ""), str(inp.get("message_ts") or inp.get("timestamp") or "")):
                decide("Binod reacts only in channels it may reply in.")
        return
    if name.startswith("mcp__claude-artifacts__"):
        tool = name.rsplit("__", 1)[1]
        if tool == "db_write":
            paths = [o.get("path", "") for o in inp.get("ops", [])]
            slug = str(inp.get("slug", ""))
            if DASHBOARD and DASHBOARD in slug:
                if "artifact_status" in ALLOW and all(p.startswith(("status/", "commands/")) for p in paths):
                    return
                decide("Only the user edits the dashboard's config; jobs may write status/ and commands/ only (scan).")
            need("artifact_write", "An artifact database write")
        elif tool in ("publish_version", "publish_files", "edit_version", "delete_artifact", "declare_capabilities",
                      "delete_asset", "upload_asset", "pin_artifact", "unpin_artifact"):
            if DASHBOARD and DASHBOARD in json.dumps(inp):
                decide("Jobs may not change the Binod dashboard page.")
            need("artifact_write", f"Artifact {tool}")
        return
    if name.startswith("mcp__claude_ai_Claude_Docs__") and name.rsplit("__", 1)[1] in ("batch", "update", "create", "delete"):
        need("artifact_write", "A Claude Docs write")


def main():
    if not JOB:
        decide()
    try:
        ev = json.load(sys.stdin)
    except Exception:  # noqa: BLE001
        decide("guard could not read the tool call (fail closed)")
    if "--post" in sys.argv:
        try:
            record_post(ev)
        except Exception:  # noqa: BLE001
            pass
        sys.exit(0)
    name, inp = ev.get("tool_name", ""), ev.get("tool_input") or {}
    global TOOL_NAME
    TOOL_NAME = name
    if name == "Bash":
        check_bash(inp.get("command", ""))
    else:
        check_tool(name, inp, ev.get("transcript_path"))
    decide()


if __name__ == "__main__":
    main()
