# Agent Binod

An always-on agent that runs on your own machine and does your daily engineering workflows for you, using the skills in this repo and any Claude Code plugin you already use. You control it from your phone through Slack.

It uses only the unmodified `claude` CLI on a Claude subscription. Every job is a normal Claude Code session, never `--bare`, so your plugins, MCP servers, claude.ai connectors, hooks, skills and auto-memory all load exactly as they do when you type. A job can be resumed from the terminal at any time with `claude --resume <session id>`.

## How it works

```
GitLab ──glab api, every 3 min, no model calls──┐
Slack DMs / mentions / review channels ─┐       │
agent-desk commands, control canvas ────┼─ Haiku scan, every 5 min ──┤
Jira mentions ──────────────────────────┘                            ▼
                                       queue (SQLite): dedup · lock per MR/ticket · ≤3 at once
                                       · work hours · pause · shadow/live · autonomy per workflow
                                                                     ▼
                                   claude -p worker (full session) + guard hook
                                   verdict: done | waiting → resumed later
                                            | needs_approval → "approve 12" | blocked | failed
                                                                     ▼
                                   agent desk alert (bot webhook → phone notification)
```

| Event | Workflow | Default autonomy |
|---|---|---|
| You're a reviewer on an MR, or it gets new commits | `mr-review` | auto: reviews and posts on the MR |
| An MR review is requested in a watched channel | `mr-review` | auto |
| An MR you reviewed gets a new commit and all your threads are resolved or answered, or its author says so in the request's thread | `mr-review` | auto: re-reviews |
| New unresolved threads on your MR | `mr-comments` (mr-comment-resolution) | auto: fixes, pushes, replies on the MR and in the review thread (switch to approve on the canvas to hold pushes) |
| Someone asks for help or a question in a watched `all` channel (e.g. #platform-devs) | `channel-help` | auto: investigates and replies in the thread when sure and harmless (disclosure line + Binod's reaction emoji); otherwise the exact reply waits for `approve N` in the desk. Skips messages for someone else or another agent, ones already answered, and agent posts; at most 6 jobs per thread a day |
| Your ready MR conflicts with its target branch | `mr-conflicts` | auto: merges the target in, re-bumps the version, runs the checks and pushes (stops if a check fails) |
| Your ready MR's latest pipeline failed | `mr-pipeline` | auto: classifies the failure, fixes and pushes a code failure; flaky or infra failures are reported for you to retry; never retries jobs |
| Your MR merges | `monitor-dev-ci` | auto |
| You push a tag | `monitor-stage-ci` | auto |
| A DM or @mention for you | `slack-ask` | auto: investigates, leaves an **unsent draft** reply |
| `ship PROJ-123` in the desk | `ship-it` | auto, only when you ask; never picks tickets itself |
| Anything else you type in the desk | `command` | auto: treated like a prompt in the terminal |
| Weekly | `weekly-review` | reads the work log, proposes the next automations |

### Safety, enforced by hooks rather than the prompt

`hooks/guard.py` is loaded only into worker sessions (`--settings worker-settings.json`), so interactive sessions are unaffected. It allows a call only when the job's permissions include its category: `git_push`, `gitlab_write`, `jira_write`, `slack_send` or `artifact_write`. Unsent Slack drafts are allowed in every job, to any conversation (Binod's guard and the Slack send guard), so a refused send always leaves a ready draft where it belongs.

**Observability (optional, local).** Binod writes structured events locally (`events.jsonl`: jobs queued, started and finished, scans, plan-use readings, desk commands; plus `activity.jsonl`, `logs/denials.jsonl`, `posts.jsonl`, `logs/binod.log` and the `failures` table). If a local [OpenObserve](https://openobserve.ai) is set up, `obs.py` ships all of them to it every minute, and workers and scans export Claude Code's own OpenTelemetry there too (tool decisions, API requests, tokens, errors; prompt and response text stay redacted), tagged with the job and workflow. Setup: put the OpenObserve binary at `~/.local/opt/openobserve/openobserve` and an env file at `~/.config/binod/openobserve.env` (`ZO_ROOT_USER_EMAIL`, `ZO_ROOT_USER_PASSWORD`, `ZO_HTTP_ADDR=127.0.0.1`, `ZO_HTTP_PORT=5080`, `ZO_DATA_DIR`, `ZO_COMPACT_DATA_RETENTION_DAYS=30`, `ZO_INGEST_ALLOWED_UPTO=720`, `ZO_TELEMETRY=false`); `binod-up` then runs it in tmux session `binod-obs`. `python3 dashboards/build.py` loads the "Binod overview" dashboard (outcomes, failure cards, guard refusals, run times, plan use, scans, worker tool calls, watcher errors) and OpenObserve's community Claude Code dashboard. Everything Binod logs goes through `obs.redact()`, which blanks credential-named URL parameters and long opaque tokens. Without OpenObserve nothing changes: the files are still written.

**Bug backlog.** Binod files its own problems as issues (`issues.py`, table `issues`): every failure card, guard refusal, watcher error, missed scan and rejected log row, plus `bug <text>` from you in the desk. The same problem raises a count instead of a new row, and an issue that comes back after it was fixed reopens as a regression. Every evening after work hours the `binod-improve` job works through the open ones: it root-causes each from the transcripts and logs, makes the fix in a scratch clone with a test, and leaves a proposal (`$BINOD_STATE/proposals/B<id>-*.md` plus a `.patch`). It never edits live Binod (the guard blocks that); a person applies proposals in a Claude session ("apply the Binod proposals") and marks them `fixed B12 <commit>` (or `binod.py issue fixed 12 <commit>`). `bugs` in the desk lists the open issues, the daily summary counts them, and the dashboard has "Open Binod issues" at the top.

**Health.** Every 5 minutes the watcher expires approvals nobody answered in 48 hours and shadow jobs older than a day (they held their MR or ticket lock and made a bare `approve` ambiguous; `run N` brings one back), and alerts the desk, at most once a day each, when the same failure comes back 3 times in 24 hours, the guard refuses the same rule 3 times, a sleeping job misses its wake-up by 30 minutes, or logs stop reaching OpenObserve. Once per work day it posts a daily summary: jobs by outcome, what waits for you, failures with their proposed fix, the most-refused guard rules, expired jobs and plan use (`binod.py summary` posts one now). A separate watchdog (tmux session `binod-watchdog`) tells the desk when the watcher stops ticking for 15 minutes, which the watcher can't report itself.

**Review-request threads.** An `mr-review` job started from a Slack review request may reply in that request's thread even when it is a DM, and react on the request: nothing else in that conversation. The watcher takes the thread from the job's own record and writes a thread-scoped grant, which both guards honour only for a thread reply there.

**The desk is for action items.** A message goes to the agent desk only when you have to do or decide something (approvals, blocked or failed jobs, logins, usage holds) or when work was done for you: a finished job you asked for from the desk, or one whose worker set `for_owner` (a draft to send, a tag to create, an MR to approve, something posted or pushed for you). Everything else (a Slack ask that needed no reply, canvas settings applied) is log-only: it goes to `$BINOD_STATE/activity.jsonl` and the `activity` command, and to a separate Slack channel if the profile sets `notify.log_webhook_cmd`.

**Plan usage only, never extra usage.** Binod runs on the subscription's included usage and leaves any extra usage (paid usage credits) to your own sessions. Claude Code has no per-process switch for that, so Binod enforces it itself. Workers and scans run with `--output-format stream-json`, and every `rate_limit_event` (status, `isUsingOverage`, use of the 5-hour and weekly windows) is read while the run is going. Your statusline copies its `rate_limits` to `$BINOD_STATE/usage-statusline.json`, so the reading stays fresh while you use Claude yourself. The newest reading wins (`usage.py`). At *Hold new jobs at plan use* (90% by default) no new job starts. At *Stop Binod at plan use* (97%), on `isUsingOverage`, on a limit error, or on an `api_retry` waiting on a usage limit (`CLAUDE_CODE_RETRY_WATCHDOG=1`), running workers are stopped and put to sleep until the window resets, then resume in their own sessions. Scans stop too, and desk messages are picked up after. `status` shows the current reading. Fable isn't offered for workers and is refused for subagents, because headless Fable bills usage credits without asking. The dollar figures in job summaries are Claude Code's list-price estimates, not money spent. Only claude.ai's Settings > Usage can turn extra usage off for good, and that applies to every Claude surface.

**Post once.** A top-level Slack post that names a ticket, MR or release tag is refused when any Binod job already sent or drafted one about it in that conversation in the last 24 hours (you may have sent the draft yourself), and every top-level send needs a read of that conversation earlier in the session, so the job sees what people posted by hand. Thread replies are exempt. Sends and drafts are logged to `$BINOD_STATE/posts.jsonl` by the same script as a PostToolUse hook. `approve N` for that conversation is the override. Jobs on the same MR or ticket also see each other: a tag job is linked to the MR it was cut from, and each worker is told which other jobs are already active on its change so it doesn't repeat their stage watch, request or push.

Some things are blocked for every job: merging or approving MRs, creating or pushing tags, pushing to protected branches, `--force` without lease, asking a question (nobody is there), scheduling crons, and editing Binod's config, hooks, settings or the Slack allowlist.

**Disclosure.** Anything posted without you reading it first (MR notes and replies, Slack messages, Jira comments) must carry the disclosure line, for example `🤖 Auto-posted by Agent Binod, <you>'s agent…` (the Slack line can open with a custom emoji instead; set `disclosure.slack` in the profile). Binod's only Slack reaction is the profile's `reaction` emoji (default `robot_face`). The guard refuses a post without it, and the review-posting scripts add it themselves from `AGENT_DISCLOSURE`. Drafts you send yourself carry no line.

`python3 tests/test_guard.py` runs the guard's decision table.

## Control from your phone

In your agent-desk channel:

| You type | Binod does |
|---|---|
| `status` | Mode, plan usage, last 10 jobs |
| `activity` (or `logs`, `activity 30`) | The last log-only events: jobs that finished with nothing for you, settings applied. They are kept out of the desk |
| `approve 12` / `reject 12` | Resumes job 12 with its approval permissions, or drops it. Approving is the override: the Slack conversation ids (C…/D…/G…) in the job's "On approval" line become a send grant for that job alone, in both guards (`job_grants` in the Slack send allowlist, removed when the run ends, 3 h at most) |
| `resume 12 [note]` | Continues blocked or failed job 12 in its own session once you've unblocked it (a bare `resume` only unpauses Binod) |
| `login aws` (any name in the profile's `logins`) | Starts a device-code login and posts the link to the desk, so you can log in from your phone. Every 30 min in work hours the watcher also checks each login and, if it has lapsed, posts the link before a job needs it (at most every 2 h; `"watch": false` in the profile turns it off). Jobs that finished blocked with `needs_login` get the link automatically and resume by themselves once the login works |
| `#12 <message>` | Goes into job 12's own session, like a follow-up in the terminal: a stopped job carries on with it, a running one gets it when its run ends. No parallel job on the same branch |
| (automatic) token health | Every 6 h the watcher checks the profile's `token_checks` (e.g. the GitLab CLI and GitLab MCP tokens: scopes, expiry) and warns in the desk. When an MCP write fails on a token's scope, workers use the skill's CLI fallback (`glab`), with the same gates |
| `why 12` | Shows job 12's failure card: what failed, why (with the evidence line), how to unblock it, and what would stop it recurring. Every blocked or failed job posts its card automatically; the same failure twice in 7 days is flagged as a Binod gap. Cards combine the worker's diagnosis with what the watcher finds itself (guard refusals in `logs/denials.jsonl`, error patterns in the run's transcript, timeouts, missing verdicts) and are kept in the `failures` table |
| `send` / `approve` with no number | Approves the one waiting job; lists them when more than one waits |
| `run 12` | Runs a job that shadow mode or `notify` autonomy held back |
| `play 12` | Approves job 12 when it waits on a manual CI job (a stage gate): the guard then lets it play exactly the job ids it listed, nothing else |
| `pause` / `resume` | Stops or restarts new jobs (running ones finish) |
| `mode live` / `mode shadow` | Shadow mode tells you what it *would* run and runs nothing |
| `ship PROJ-123` (or `ship-it <ticket link>`) | Runs ship-it on the Jira key found in the message |
| "add Sunil's DM to the allowlist" (any message about the allowlist, reply list or people lists) | An `allowlist` job resolves the Slack ids (read-only); the watcher applies the change to Binod's lists and the Slack send allowlist (a reply-list add of a conversation is mirrored into Always, so both guards agree), and a `canvas-sync` job writes the same tables onto the control canvas (the guard lets it write only those exact tables). Ambiguous asks come back as `approve N` |
| `canvas reset` | Drops a stuck canvas hold so the canvas wins again |
| `review <MR url>` | Reviews that MR now |
| anything else | A full session handles it, e.g. "suggest stories about the billing page" |

**Control canvas.** A Slack canvas in the desk channel holds the settings: watched channels and their purpose, people allow and deny lists, GitLab project and author filters, per-workflow enabled, autonomy, model, timeout and permissions, the Slack send allowlist, work hours, intervals and the plan-usage lines. Binod reads it at every scan and validates it with `canvas.py`, a deterministic parser. If a line is wrong it tells you which one and keeps the last good settings. `python3 canvas.py render config.json` prints a fresh canvas.

## Setup

1. Copy `profile.example.json` to `<overlay>/overlays/binod/profile.json` (or point `BINOD_PROFILE` at it). Fill in your GitLab username, Slack user id, desk channel id, the webhook lookup command, the disclosure lines and the control canvas id.
2. Put your settings in `~/.local/state/binod/config.json`; `config.default.json` holds the defaults. Then render the canvas (`python3 canvas.py render ~/.local/state/binod/config.json`), paste it into a canvas in the desk channel, and put its id in the profile.
3. Machine PATH goes in `~/.config/binod/env`. Start with `bin/binod-up` and watch with `tmux attach -t binod`.
4. Start on boot:
   - **WSL:** a Startup-folder `.vbs` that runs `wsl.exe -- bash -lc "…/binod-up --hold"`, plus `vmIdleTimeout=-1` in `.wslconfig` and no sleep on AC power.
   - **macOS:** a launchd agent.
   - **Linux:** a systemd user unit.
5. Optional: register `hooks/worklog.py` for `UserPromptSubmit` and `PostToolUse` (matcher `Skill`) in your user settings. It feeds the weekly review.

Run in shadow mode for a day, read the desk, then `mode live`.

## Files

`binod.py` (watcher, queue, workers, CLI) · `canvas.py` · `hooks/guard.py` · `hooks/worklog.py` · `worker-settings.json` · `prompts/worker.md` (rules appended to every job) · `prompts/scan.md` (the Haiku intake scan) · `config.default.json` · `bin/binod-up`.

State lives in `~/.local/state/binod/`: `binod.db`, `config.json`, `runtime.json`, `worklog.jsonl`, `logs/`.

## Compared with a cron'd `claude -p` prompt

A common first version, like the Doby/Champak setup, runs one big prompt on Haiku every 10 minutes and keeps its send rules in the prompt. Binod differs in five ways:

- It only calls a model when something happened (GitLab is polled for free).
- Every job runs on the right model with the full skills.
- It keeps each session, so waiting and approval resume with full context.
- It enforces permissions and disclosure with hooks.
- It learns from a work log what to automate next.
