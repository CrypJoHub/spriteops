"""Two-user report/manual-wake/ask/admin isolation."""
import json, os, sys, tempfile, threading, urllib.error, urllib.request
os.environ.setdefault("SPRITEOPS_DATA", tempfile.mkdtemp(prefix="spriteops-isolation-"))
os.environ.setdefault("SPRITEOPS_SECRET", "test-secret-isolation")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from http.server import ThreadingHTTPServer
from spriteops import core, flycontrol
from spriteops.server import H

GH = {"repo":"CrypJoHub/spriteops","source":"your connected GitHub (alice)",
 "branch":"main","private":False,"pushed_at":"2026-12-31T00:00:00Z",
 "open_issues":0,"commits":[],"latest_commit":None,
 "prs":{"created":0,"updated":0,"closed":0},
 "issues":{"created":0,"updated":0,"closed":0}}

def test_report_redaction():
    owner = core.repo_report("CrypJoHub/spriteops","today",can_global=True,
        github_data=GH,file_mtimes={"spriteops/core.py":1798870000},
        checkpoint_data=[])
    assert "Live Sprite app" in owner and "global watchlist" in owner
    for user in ({"login":"alice","token":"a"}, None):
        r = core.repo_report("CrypJoHub/spriteops","today",user=user,
            can_global=False,github_data=GH,
            file_mtimes={"spriteops/core.py":1798870000},checkpoint_data=[])
        assert "live app files changed" not in r
        assert "global watchlist;" not in r and "unsynced" not in r
        assert "not visible to another user" in r

def test_two_users_manual_wake_and_ask():
    seen=[]
    orig=core.fetch_repo_as
    def fake(repo,user):
        seen.append((repo,user["login"]))
        return [{"repo":repo,"kind":"issue","number":1,"title":user["login"]+" issue",
                 "state":"open","labels":[],"author":user["login"],
                 "updated_at":"2027-01-02T00:00:00Z","url":"https://example.invalid/1"}]
    core.fetch_repo_as=fake
    try:
        alice={"login":"alice","token":"a"}; bob={"login":"bob","token":"b"}
        ra=core.workspace_watch("alice/app","ws-alice",alice)
        rb=core.workspace_watch("bob/app","ws-bob",bob)
        assert "alice issue" in ra["digest"] and "bob" not in ra["digest"]
        assert "bob issue" in rb["digest"] and "alice" not in rb["digest"]
        sa=core.state({"role":"member","workspace_id":"ws-alice","github":alice})
        sb=core.state({"role":"member","workspace_id":"ws-bob","github":bob})
        assert [w["repo"] for w in sa["watchlist"]]==["alice/app"]
        assert [w["repo"] for w in sb["watchlist"]]==["bob/app"]
        assert sa["snapshots"][0]["repo"]=="alice/app"
        assert sb["snapshots"][0]["repo"]=="bob/app"
        # Cached owner history cannot select owner repo for bob.
        hist=[{"role":"assistant","text":"Report on CrypJoHub/spriteops live changed"}]
        r=core.ask("and yesterday?",bob,history=hist,actor_role="member",
                   identity={"scope":"ws:ws-bob","workspace_id":"ws-bob"})
        assert "CrypJoHub/spriteops" not in r["answer"] or "won't default" in r["answer"]
        # Manual Wake ask uses bob only.
        r=core.ask("manual wake",bob,actor_role="member",
                   identity={"scope":"ws:ws-bob","workspace_id":"ws-bob"})
        assert "bob/app" in r["answer"] and "alice" not in r["answer"]
        assert seen[-1]==("bob/app","bob")
    finally:
        core.fetch_repo_as=orig

def test_admin_identity():
    assert flycontrol.is_admin({"login":"CrypJoHub"},None)
    assert flycontrol.is_admin(None,{"email":flycontrol.OWNER_EMAIL,
                                     "email_verified":True,"id":"u1"})
    assert not flycontrol.is_admin({"login":"alice"},
        {"email":flycontrol.OWNER_EMAIL,"email_verified":False,"id":"u2"})
    assert not flycontrol.is_admin({"login":"alice"},
        {"email":"alice@example.com","email_verified":True,"id":"u3"})

def test_http_two_users():
    orig=core.fetch_repo_as
    core.fetch_repo_as=lambda repo,user:[]
    srv=ThreadingHTTPServer(("127.0.0.1",0),H)
    threading.Thread(target=srv.serve_forever,daemon=True).start()
    def req(path,cookie=None,body=None):
        r=urllib.request.Request(f"http://127.0.0.1:{srv.server_port}{path}",
            data=json.dumps(body).encode() if body is not None else None,
            headers={"Content-Type":"application/json",
                     **({"Cookie":cookie} if cookie else {})},
            method="POST" if body is not None else "GET")
        try:
            with urllib.request.urlopen(r,timeout=10) as x:return x.status,json.load(x)
        except urllib.error.HTTPError as e:return e.code,json.load(e)
    try:
        ca="spriteops_session="+core.create_session("alice","a")
        cb="spriteops_session="+core.create_session("bob","b")
        assert req("/api/watchlist",ca,{"repo":"alice/app"})[0]==200
        assert req("/api/watch",ca,{"repo":"alice/app"})[0]==200
        _,sa=req("/api/state",ca); _,sb=req("/api/state",cb); _,sn=req("/api/state")
        assert [w["repo"] for w in sa["watchlist"]]==["alice/app"]
        assert sb["watchlist"]==[] and sn["watchlist"]==[]
        assert sn["snapshots"]==[] and sn["hackathons"]==[]
        assert req("/api/watch",None,{"repo":"alice/app"})[0]==401
        assert req("/api/fly",ca)[0]==403
        _,me=req("/api/me",ca); assert me["is_admin"] is False
    finally:
        srv.shutdown(); core.fetch_repo_as=orig

if __name__=="__main__":
    test_report_redaction(); test_two_users_manual_wake_and_ask()
    test_admin_identity(); test_http_two_users()
    print("report isolation tests ok")
