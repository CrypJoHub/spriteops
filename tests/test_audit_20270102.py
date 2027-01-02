"""2027-01-02 audit fixes: anonymous /api/box must not leak archived
file names/sizes/hashes/Box IDs, and the public Hack-mas tracker must
show SpriteOps submitted 2026-12-31 (checklist 5/5, post linked)."""
import json, os, sys, tempfile, threading, urllib.request
os.environ["SPRITEOPS_DATA"] = tempfile.mkdtemp(prefix="spriteops-audit-")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from http.server import ThreadingHTTPServer
from spriteops import core
from spriteops.server import H


def _get(port, path):
    with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}",
                                timeout=10) as r:
        return json.load(r)


def test_anonymous_box_and_tracker():
    # Seed an archived row the way _archive_to_box does.
    c = core.db()
    c.execute("INSERT INTO box_archive(ts,artifact_path,box_id,name,size,"
              "sha256) VALUES(?,?,?,?,?,?)",
              (1.0, "/x/secret-digest.md", "999", "secret-digest.md",
               439, "deadbeef"))
    c.commit(); c.close()
    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        box = _get(srv.server_port, "/api/box")
        for k in ("archived", "files", "folder_id"):
            assert k not in box, (k, box)
        assert "secret-digest" not in json.dumps(box)
        assert "deadbeef" not in json.dumps(box)
        hack = _get(srv.server_port, "/api/hackathon")["hackathons"]
        assert hack == []  # owner tracker never on anonymous dashboard
        hack = core.state({"role": "owner"})["hackathons"]
        assert len(hack) == 1 and hack[0]["repo"] == "CrypJoHub/spriteops"
        assert all(x["done"] for x in hack[0]["checklist"]), hack
        assert hack[0]["post_url"].startswith("https://x.com/")
        assert "Submitted 2026-12-31" in hack[0]["next_action"]
    finally:
        srv.shutdown()


if __name__ == "__main__":
    test_anonymous_box_and_tracker()
    print("audit 2027-01-02 tests ok")
