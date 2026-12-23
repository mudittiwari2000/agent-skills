import json,subprocess,os,sys
G=sys.argv[1] if len(sys.argv)>1 else __import__("os").path.join(__import__("os").path.dirname(__file__),"..","hooks","guard.py")
TBL="| Id | Name |\n| --- | --- |\n| C0PLAT | \\#plat |"
import hashlib
def bh(md): return hashlib.sha256("\n".join(l.rstrip() for l in md.strip().split("\n")).encode()).hexdigest()
import tempfile as _tf
SCRATCH=_tf.mkdtemp(prefix="binod-test-"); os.makedirs(os.path.join(SCRATCH,"logs"),exist_ok=True)

def run(tool,inp,allow="",job="7",plays="",blocks="",state=None,transcript=None,grant="",post=False,reaction="",wf="t",rthread=""):
    env={**os.environ,"BINOD_CANVAS_ID":"F0CTRL","BINOD_CANVAS_BLOCKS":blocks,"BINOD_PLAY_JOBS":plays,"BINOD_SEND_ALLOW":"C0PLAT","BINOD_JOB":job,"BINOD_ALLOW":allow,"BINOD_WORKFLOW":"t","BINOD_DASHBOARD_SLUG":"dash123","AGENT_DISCLOSURE":"🤖 Agent Binod line"}
    env["BINOD_REACTION"]=reaction; env["BINOD_WORKFLOW"]=wf; env["BINOD_REVIEW_THREAD"]=rthread
    if not job: env.pop("BINOD_JOB")
    env["BINOD_STATE"]=state or SCRATCH  # never the real state dir: refusals there become Binod issues
    if grant: env["BINOD_SEND_GRANT"]=grant
    ev={"tool_name":tool,"tool_input":inp}
    if transcript: ev["transcript_path"]=transcript
    r=subprocess.run([sys.executable,G]+(["--post"] if post else []),input=json.dumps(ev),capture_output=True,text=True,env=env)
    return "DENY" if "deny" in r.stdout else "allow"
cases=[
 ("no job = noop", run("Bash",{"command":"git tag v1 && git push --tags"},job=None),"allow"),
 ("git tag create", run("Bash",{"command":"git tag app-v1.2.3"},"git_push"),"DENY"),
 ("git -C tag", run("Bash",{"command":"git -C /tmp/r tag v9"},"git_push"),"DENY"),
 ("git -C push nopm", run("Bash",{"command":"git -C ~/w -c a=b push origin feature/x"}),"DENY"),
 ("git tag list", run("Bash",{"command":"git tag -l 'app-*'"}),"allow"),
 ("push tags", run("Bash",{"command":"git push origin --tags"},"git_push"),"DENY"),
 ("push feature w/o perm", run("Bash",{"command":"git push -u origin feature/WEB-1/x"}),"DENY"),
 ("push feature w/ perm", run("Bash",{"command":"git push -u origin feature/WEB-1/x"},"git_push"),"allow"),
 ("push main", run("Bash",{"command":"git push origin HEAD:main"},"git_push"),"DENY"),
 ("force push", run("Bash",{"command":"git push --force origin feature/x"},"git_push"),"DENY"),
 ("force-with-lease", run("Bash",{"command":"git push --force-with-lease origin feature/x"},"git_push"),"allow"),
 ("glab merge", run("Bash",{"command":"glab mr merge 12"},"gitlab_write"),"DENY"),
 ("glab api GET", run("Bash",{"command":"glab api projects/1/merge_requests/2/discussions?per_page=100"}),"allow"),
 ("glab note no disclosure", run("Bash",{"command":"glab api -X POST projects/1/merge_requests/2/notes -f body='hi'"},"gitlab_write"),"DENY"),
 ("read-only script with -F and notes", run("Bash",{"command":"cat a.diff\nglab mr view 2 -R acme/web -F json | jq .sha\nglab api projects/1/merge_requests/2/notes | jq length"},"gitlab_write"),"allow"),
 ("grep -F next to glab api GET", run("Bash",{"command":"grep -F version package.json; glab api projects/1/merge_requests/2/discussions"},"gitlab_write"),"allow"),
 ("note post inside a script still needs the line", run("Bash",{"command":"cd x && glab api -X POST projects/1/merge_requests/2/notes -f body='hi; there'"},"gitlab_write"),"DENY"),
 ("note post via -f only still needs the line", run("Bash",{"command":"glab mr view 2; glab api projects/1/merge_requests/2/notes -f body=hi"},"gitlab_write"),"DENY"),
 ("read binod files with 2>/dev/null", run("Bash",{"command":"grep -rl 1 . 2>/dev/null | head; ls ~/dev/repos/agent-skills/binod"},""),"allow"),
 ("cd into binod then read", run("Bash",{"command":"cd ~/dev/repos/agent-skills/binod; grep -n x hooks/guard.py"},""),"allow"),
 ("cd into binod then sed -i", run("Bash",{"command":"cd ~/dev/repos/agent-skills/binod && sed -i s/a/b/ binod.py"},""),"DENY"),
 ("cd ~/.claude then write settings", run("Bash",{"command":"cd ~/.claude && echo {} > settings.json"},""),"DENY"),
 ("review thread reply in DM", run("mcp__claude_ai_Slack__slack_send_message",{"channel_id":"D0AUTHOR1","thread_ts":"111.222","message":"🤖 _[auto-reply from Agent Binod]_ re-reviewed"},"slack_send",wf="mr-review",rthread="D0AUTHOR1:111.222"),"allow"),
 ("review thread: top-level in that DM", run("mcp__claude_ai_Slack__slack_send_message",{"channel_id":"D0AUTHOR1","message":"🤖 _[auto-reply from Agent Binod]_ re-reviewed"},"slack_send",wf="mr-review",rthread="D0AUTHOR1:111.222"),"DENY"),
 ("review thread: other thread", run("mcp__claude_ai_Slack__slack_send_message",{"channel_id":"D0AUTHOR1","thread_ts":"999.1","message":"🤖 _[auto-reply from Agent Binod]_ re-reviewed"},"slack_send",wf="mr-review",rthread="D0AUTHOR1:111.222"),"DENY"),
 ("review thread: other workflow", run("mcp__claude_ai_Slack__slack_send_message",{"channel_id":"D0AUTHOR1","thread_ts":"111.222","message":"🤖 _[auto-reply from Agent Binod]_ re-reviewed"},"slack_send",wf="command",rthread="D0AUTHOR1:111.222"),"DENY"),
 ("review thread: no disclosure", run("mcp__claude_ai_Slack__slack_send_message",{"channel_id":"D0AUTHOR1","thread_ts":"111.222","message":"re-reviewed"},"slack_send",wf="mr-review",rthread="D0AUTHOR1:111.222"),"DENY"),
 ("review thread: reaction on request", run("mcp__claude_ai_Slack__slack_add_reaction",{"channel_id":"D0AUTHOR1","message_ts":"111.222","emoji":"robot_face"},"slack_send",wf="mr-review",rthread="D0AUTHOR1:111.222"),"allow"),
 ("review thread: reaction elsewhere", run("mcp__claude_ai_Slack__slack_add_reaction",{"channel_id":"D0AUTHOR1","message_ts":"5.5","emoji":"robot_face"},"slack_send",wf="mr-review",rthread="D0AUTHOR1:111.222"),"DENY"),
 ("resolve loop with a variable id", run("Bash",{"command":"for d in aa bb; do glab api -X PUT \"projects/$P/merge_requests/1/discussions/$d?resolved=true\" | jq -c .id; done"},"gitlab_write"),"allow"),
 ("variable id with a body still needs the line", run("Bash",{"command":"glab api -X PUT \"projects/1/merge_requests/1/discussions/$d?resolved=true\" -f body=hi"},"gitlab_write"),"DENY"),
 ("glab note disclosure", run("Bash",{"command":"glab api -X POST projects/1/merge_requests/2/notes -f body='🤖 Agent Binod line\nhi'"},"gitlab_write"),"allow"),
 ("review script w/o perm", run("Bash",{"command":"python3 x/gitlab_review.py post --mr-url u --report r --head-sha s"}),"DENY"),
 ("review script w/ perm", run("Bash",{"command":"python3 x/gitlab_review.py inline --mr-url u --comments c --head-sha s"},"gitlab_write"),"allow"),
 ("mcp mr_merge", run("mcp__plugin_acme_gitlab__mr_merge",{},"gitlab_write"),"DENY"),
 ("mcp mr_note no discl", run("mcp__plugin_acme_gitlab__mr_note",{"body":"x"},"gitlab_write"),"DENY"),
 ("jira read", run("mcp__plugin_acme_jira__get_issue",{"key":"PROJ-1"}),"allow"),
 ("jira transition no perm", run("mcp__plugin_acme_jira__transition_to_status",{}),"DENY"),
 ("jira comment no discl", run("mcp__plugin_acme_jira__add_comment",{"body":"x"},"jira_write"),"DENY"),
 ("slack draft ok", run("mcp__claude_ai_Slack__slack_send_message_draft",{"message":"x"},"slack_draft"),"allow"),
 ("slack draft without perm, any DM", run("mcp__claude_ai_Slack__slack_send_message_draft",{"channel_id":"D0ANYONE","message":"x"},""),"allow"),
 ("approved grant via env", run("mcp__claude_ai_Slack__slack_send_message",{"channel_id":"C0PLAT","message":"🤖 _[auto-reply from Agent Binod]_ x"},"slack_send"),"allow"),
 ("slack send no perm", run("mcp__claude_ai_Slack__slack_send_message",{"message":"🤖 Agent Binod x"},"slack_draft"),"DENY"),
 ("slack send no discl", run("mcp__claude_ai_Slack__slack_send_message",{"message":"x"},"slack_send"),"DENY"),
 ("slack send discl", run("mcp__claude_ai_Slack__slack_send_message",{"channel_id":"C0PLAT","message":"🤖 _[auto-reply from Agent Binod]_ x"},"slack_send"),"allow"),
 ("slack send off-list", run("mcp__claude_ai_Slack__slack_send_message",{"channel_id":"D0SOMEDM","message":"🤖 _[auto-reply from Agent Binod]_ x"},"slack_send"),"DENY"),
 ("canvas update w/ send", run("mcp__claude_ai_Slack__slack_update_canvas",{"canvas_id":"F0X"},"slack_send"),"DENY"),
 ("canvas create w/ send", run("mcp__claude_ai_Slack__slack_create_canvas",{"title":"x"},"slack_send"),"DENY"),
 ("canvas sync exact table", run("mcp__claude_ai_Slack__slack_update_canvas",{"canvas_id":"F0CTRL","sections":[{"edit_type":"replace","section_id":"s1","content":TBL+"\n"}]},"canvas_sync",blocks=bh(TBL)),"allow"),
 ("canvas sync altered table", run("mcp__claude_ai_Slack__slack_update_canvas",{"canvas_id":"F0CTRL","sections":[{"edit_type":"replace","section_id":"s1","content":TBL+"\n| D0X | x |"}]},"canvas_sync",blocks=bh(TBL)),"DENY"),
 ("canvas sync other canvas", run("mcp__claude_ai_Slack__slack_update_canvas",{"canvas_id":"F0OTHER","sections":[{"edit_type":"replace","section_id":"s1","content":TBL}]},"canvas_sync",blocks=bh(TBL)),"DENY"),
 ("canvas sync delete", run("mcp__claude_ai_Slack__slack_update_canvas",{"canvas_id":"F0CTRL","sections":[{"edit_type":"delete","section_id":"s1"}]},"canvas_sync",blocks=bh(TBL)),"DENY"),
 ("canvas sync append", run("mcp__claude_ai_Slack__slack_update_canvas",{"canvas_id":"F0CTRL","sections":[{"edit_type":"append","section_id":"s1","content":TBL}]},"canvas_sync",blocks=bh(TBL)),"DENY"),
 ("canvas edit w/o canvas_sync", run("mcp__claude_ai_Slack__slack_update_canvas",{"canvas_id":"F0CTRL","sections":[{"edit_type":"replace","section_id":"s1","content":TBL}]},"slack_send",blocks=bh(TBL)),"DENY"),
 ("robot reaction w/ send", run("mcp__claude_ai_Slack__slack_add_reaction",{"channel_id":"C0PLAT","message_ts":"1.2","emoji":"robot_face"},"slack_send"),"allow"),
 ("robot reaction no perm", run("mcp__claude_ai_Slack__slack_add_reaction",{"channel_id":"C0PLAT","message_ts":"1.2","emoji":"robot_face"},"slack_draft"),"DENY"),
 ("other emoji", run("mcp__claude_ai_Slack__slack_add_reaction",{"channel_id":"C0PLAT","message_ts":"1.2","emoji":"thumbsup"},"slack_send"),"DENY"),
 ("profile reaction", run("mcp__claude_ai_Slack__slack_add_reaction",{"channel_id":"C0PLAT","message_ts":"1.2","emoji":"agentx"},"slack_send",reaction="agentx"),"allow"),
 ("default emoji when profile differs", run("mcp__claude_ai_Slack__slack_add_reaction",{"channel_id":"C0PLAT","message_ts":"1.2","emoji":"robot_face"},"slack_send",reaction="agentx"),"DENY"),
 ("robot reaction off-list", run("mcp__claude_ai_Slack__slack_add_reaction",{"channel_id":"D0SOMEDM","message_ts":"1.2","emoji":"robot_face"},"slack_send"),"DENY"),
 ("ci play approved", run("Bash",{"command":"glab ci trigger 555 -R acme/api"},"ci_play",plays="555"),"allow"),
 ("ci play api approved", run("Bash",{"command":"glab api -X POST projects/9/jobs/555/play"},"ci_play,gitlab_write",plays="555"),"allow"),
 ("ci play other job", run("Bash",{"command":"glab ci trigger 556"},"ci_play",plays="555"),"DENY"),
 ("ci play no perm", run("Bash",{"command":"glab api -X POST projects/9/jobs/555/play"},"gitlab_write",plays="555"),"DENY"),
 ("ci play unlisted w/ gitlab_write", run("Bash",{"command":"glab api -X POST projects/9/jobs/1/play"},"gitlab_write"),"DENY"),
 ("ci retry", run("Bash",{"command":"glab ci retry 555"},"ci_play,gitlab_write",plays="555"),"DENY"),
 ("pipeline cancel", run("Bash",{"command":"glab api -X POST projects/9/pipelines/3/cancel"},"ci_play,gitlab_write",plays="555"),"DENY"),
 ("new pipeline", run("Bash",{"command":"glab api -X POST 'projects/9/pipeline?ref=main'"},"ci_play,gitlab_write",plays="555"),"DENY"),
 ("ci run", run("Bash",{"command":"glab ci run -b main"},"ci_play,gitlab_write"),"DENY"),
 ("pipelines list ok", run("Bash",{"command":"glab api 'projects/9/pipelines?ref=main'"}),"allow"),
 ("ci status ok", run("Bash",{"command":"glab ci status -b main"}),"allow"),
 ("resolve thread PUT", run("Bash",{"command":"glab api -X PUT 'projects/1/merge_requests/2/discussions/0b451a00ff?resolved=true'"},"gitlab_write"),"allow"),
 ("resolve thread -f", run("Bash",{"command":"glab api --method PUT projects/1/merge_requests/2/discussions/0b451a00ff -f resolved=true"},"gitlab_write"),"allow"),
 ("resolve w/o perm", run("Bash",{"command":"glab api -X PUT 'projects/1/merge_requests/2/discussions/0b451a00ff?resolved=true'"}),"DENY"),
 ("resolve + body no discl", run("Bash",{"command":"glab api -X PUT projects/1/merge_requests/2/discussions/0b45/notes/9 -f body=hi -f resolved=true"},"gitlab_write"),"DENY"),
 ("ask user", run("AskUserQuestion",{}),"DENY"),
 ("cron", run("CronCreate",{}),"DENY"),
 ("edit settings", run("Edit",{"file_path":"/tmp/x/.claude/settings.json"}),"DENY"),
 ("bash edit allowlist", run("Bash",{"command":"jq '.always += [1]' ~/.config/x/slack-send-allowlist.json > /tmp/x && mv /tmp/x ~/.config/x/slack-send-allowlist.json"}),"DENY"),
 ("scan writes status", run("mcp__claude-artifacts__db_write",{"slug":"dash123","ops":[{"op":"set","path":"status/main"}]},"artifact_status","scan"),"allow"),
 ("scan writes config", run("mcp__claude-artifacts__db_write",{"slug":"dash123","ops":[{"op":"set","path":"config/main"}]},"artifact_status","scan"),"DENY"),
 ("job writes dash config", run("mcp__claude-artifacts__db_write",{"slug":"dash123","ops":[{"op":"set","path":"config/main"}]},"artifact_write"),"DENY"),
 ("read file", run("Read",{"file_path":"/x"}),"allow"),
]
# Send-once ledger and read-before-post (18 Dec 2026: a testing request went out twice).
import tempfile,datetime as _dt
st=tempfile.mkdtemp(); os.makedirs(st+"/logs")
tr=os.path.join(st,"t.jsonl")
def say(lines):
    open(tr,"w").write("\n".join(json.dumps(l) for l in lines)+"\n")
nowz=_dt.datetime.now(_dt.timezone.utc).isoformat().replace("+00:00","Z")
oldz=(_dt.datetime.now(_dt.timezone.utc)-_dt.timedelta(hours=2)).isoformat().replace("+00:00","Z")
readC=lambda ts:{"timestamp":ts,"type":"assistant","message":{"content":[{"type":"tool_use","name":"mcp__claude_ai_Slack__slack_read_channel","input":{"channel_id":"C0PLAT"}}]}}
D="🤖 _[auto-reply from Agent Binod]_ "
TR="<!here> Moved PROJ-1234 to testing. It's on stage (app-web-v1.2.3)."
S="mcp__claude_ai_Slack__slack_send_message"; DR="mcp__claude_ai_Slack__slack_send_message_draft"
say([]); cases.append(("send without reading the channel", run(S,{"channel_id":"C0PLAT","message":D+TR},"slack_send",state=st,transcript=tr),"DENY"))
say([readC(oldz)]); cases.append(("read too long ago", run(S,{"channel_id":"C0PLAT","message":D+TR},"slack_send",state=st,transcript=tr),"DENY"))
say([readC(nowz)]); cases.append(("read, nothing posted yet", run(S,{"channel_id":"C0PLAT","message":D+TR},"slack_send",state=st,transcript=tr),"allow"))
run(DR,{"channel_id":"C0PLAT","message":TR},job="87",state=st,post=True)  # job 87 leaves a draft; the owner sends it
cases.append(("another job re-sends after a draft", run(S,{"channel_id":"C0PLAT","message":D+"<!here> PROJ-1234 is on stage"},"slack_send",job="88",state=st,transcript=tr),"DENY"))
cases.append(("same via the tag only", run(S,{"channel_id":"C0PLAT","message":D+"app-web-v1.2.3 on stage"},"slack_send",job="88",state=st,transcript=tr),"DENY"))
cases.append(("drafting again is fine", run(DR,{"channel_id":"C0PLAT","message":TR},job="88",state=st),"allow"))
cases.append(("a thread reply is fine", run(S,{"channel_id":"C0PLAT","thread_ts":"1.2","message":D+"PROJ-1234 fixed"},"slack_send",job="88",state=st,transcript=tr),"allow"))
cases.append(("a different ticket is fine", run(S,{"channel_id":"C0PLAT","message":D+"PROJ-5678 on stage"},"slack_send",job="88",state=st,transcript=tr),"allow"))
cases.append(("owner's approve N overrides", run(S,{"channel_id":"C0PLAT","message":D+TR},"slack_send",job="87",state=st,transcript=tr,grant="C0PLAT"),"allow"))
run(S,{"channel_id":"C0PLAT","message":D+TR},"slack_send",job="87",state=st,post=True)
cases.append(("no draft of an already-sent post", run(DR,{"channel_id":"C0PLAT","message":TR},job="89",state=st),"DENY"))
cases.append(("other conversation unaffected", run(DR,{"channel_id":"C0OTHER","message":TR},job="89",state=st),"allow"))
cases.append(("ledger written", str(sum(1 for _ in open(st+"/posts.jsonl"))),"2"))
bad=[c for c in cases if c[1]!=c[2]]
for c in cases: print(("OK  " if c[1]==c[2] else "FAIL"), c[0], c[1])
print(len(cases)-len(bad),"/",len(cases))
