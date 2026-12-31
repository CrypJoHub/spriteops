import json, os, sys, threading
from http.server import BaseHTTPRequestHandler, HTTPServer
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from spriteops import boxstore

FILES = {}
class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def _j(self, obj, code=200):
        b = json.dumps(obj).encode()
        self.send_response(code); self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b))); self.end_headers()
        self.wfile.write(b)
    def do_GET(self):
        assert "Authorization" not in self.headers  # gateway attaches it
        if self.path.startswith("/2.0/folders/0/items"):
            return self._j({"entries": [{"id": "f1", "type": "folder",
                                         "name": "SpriteOps Archive"}]})
        if self.path.startswith("/2.0/folders/f1/items"):
            return self._j({"entries": [
                {"id": k, "type": "file", "name": v[0], "size": len(v[1])}
                for k, v in FILES.items()]})
        if self.path.startswith("/2.0/files/"):
            fid = self.path.split("/")[3]
            b = FILES[fid][1]
            self.send_response(200); self.send_header("Content-Length", str(len(b)))
            self.end_headers(); return self.wfile.write(b)
        self._j({}, 404)
    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        assert body.index(b'name="attributes"') < body.index(b'name="file"')
        name = json.loads(body.split(b"\r\n\r\n")[1].split(b"\r\n")[0])["name"]
        content = body.split(b"\r\n\r\n", 2)[2].rsplit(b"\r\n--", 1)[0]
        FILES["99"] = (name, content)
        self._j({"entries": [{"id": "99", "name": name, "size": len(content)}]}, 201)

srv = HTTPServer(("127.0.0.1", 0), H)
threading.Thread(target=srv.serve_forever, daemon=True).start()
os.environ["BOX_GATEWAY_URL"] = f"http://127.0.0.1:{srv.server_port}"

def test_roundtrip_no_token():
    r = boxstore.roundtrip()
    assert r["listed"] and r["download_matches"]
    assert r["uploaded"]["sha256"] == r["download_sha256"]

def test_status():
    st = boxstore.status()
    assert st["connected"] and st["token_on_sprite"] is False
    assert st["file_count"] >= 1

if __name__ == "__main__":
    test_roundtrip_no_token(); test_status(); print("box tests ok")
