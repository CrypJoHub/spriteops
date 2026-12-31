"""Box archive via Fly Sprites connector gateway.

The Box OAuth token is held by Fly and attached by the gateway outside the
Sprite. This module never sees, stores, or sends a Box credential: every
request goes to the discovered gateway base URL with no Authorization header.
Locally (no Sprite gateway) status reports honestly as not connected.
"""
import hashlib, json, os, re, time, urllib.error, urllib.request, uuid

FOLDER_NAME = "SpriteOps Archive"
_gw = {"ts": 0, "url": None, "name": None}

def gateway():
    if os.environ.get("BOX_GATEWAY_URL"):
        return os.environ["BOX_GATEWAY_URL"].rstrip("/")
    if time.time() - _gw["ts"] < 60:
        return _gw["url"]
    _gw["ts"] = time.time(); _gw["url"] = None; _gw["name"] = None
    try:
        req = urllib.request.Request(
            "http://sprite.internal/v1/gateway/list?provider=box",
            headers={"User-Agent": "SpriteOps"})
        with urllib.request.urlopen(req, timeout=6) as r:
            data = json.load(r)
        for c in data.get("connections", []):
            if c.get("provider") == "box" and c.get("gateway_base_url"):
                _gw["url"] = c["gateway_base_url"].rstrip("/")
                _gw["name"] = c.get("display_name") or "Box"
                break
    except Exception:
        pass
    return _gw["url"]

def _req(method, path, body=None, ctype=None, timeout=30):
    base = gateway()
    if not base:
        raise RuntimeError("Box connector not connected to this Sprite")
    headers = {"User-Agent": "SpriteOps"}  # no Authorization: gateway attaches it
    if ctype:
        headers["Content-Type"] = ctype
    req = urllib.request.Request(base + path, data=body, method=method,
                                 headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"Box gateway {method} {path} -> {e.code}: "
                           f"{e.read()[:200].decode('utf-8', 'replace')}")

def _json(method, path, payload=None):
    body = json.dumps(payload).encode() if payload is not None else None
    _, raw = _req(method, path, body,
                  "application/json" if body else None)
    return json.loads(raw or b"{}")

def list_items(folder_id="0", limit=100):
    d = _json("GET", f"/2.0/folders/{folder_id}/items?limit={limit}"
                     "&fields=id,name,type,size,modified_at,sha1")
    return d.get("entries", [])

def ensure_folder():
    for e in list_items("0"):
        if e.get("type") == "folder" and e.get("name") == FOLDER_NAME:
            return e["id"]
    try:
        d = _json("POST", "/2.0/folders",
                  {"name": FOLDER_NAME, "parent": {"id": "0"}})
        return d["id"]
    except RuntimeError:
        for e in list_items("0"):  # created concurrently / name conflict
            if e.get("type") == "folder" and e.get("name") == FOLDER_NAME:
                return e["id"]
        raise

def upload(name, content, folder_id=None):
    """Upload bytes; attributes part must precede file part (Box rule)."""
    if isinstance(content, str):
        content = content.encode()
    folder_id = folder_id or ensure_folder()
    safe = re.sub(r"[^\w.\- ]+", "-", name)[:180] or "spriteops.md"
    boundary = "spriteops" + uuid.uuid4().hex
    attrs = json.dumps({"name": safe, "parent": {"id": str(folder_id)}})
    body = (
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"attributes\""
        f"\r\n\r\n{attrs}\r\n"
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; "
        f"filename=\"{safe}\"\r\nContent-Type: text/markdown\r\n\r\n"
    ).encode() + content + f"\r\n--{boundary}--\r\n".encode()
    _, raw = _req("POST", "/upload/files/content", body,
                  f"multipart/form-data; boundary={boundary}", timeout=60)
    entries = json.loads(raw or b"{}").get("entries", [])
    if not entries:
        raise RuntimeError("Box upload returned no file entry")
    e = entries[0]
    return {"id": e.get("id"), "name": e.get("name"), "size": e.get("size"),
            "sha1": e.get("sha1"),
            "sha256": hashlib.sha256(content).hexdigest()}

def download(file_id):
    _, raw = _req("GET", f"/2.0/files/{file_id}/content", timeout=60)
    return raw

def status():
    base = gateway()
    if not base:
        return {"connected": False, "provider": "box",
                "note": "Box connector not granted to this Sprite yet.",
                "token_on_sprite": False}
    out = {"connected": True, "provider": "box",
           "account": _gw.get("name") or "Box",
           "folder": FOLDER_NAME, "token_on_sprite": False,
           "via": "Fly Sprites connector gateway (credential held by Fly)"}
    try:
        fid = ensure_folder()
        items = list_items(fid)
        out["folder_id"] = fid
        out["files"] = [{"id": e.get("id"), "name": e.get("name"),
                         "size": e.get("size"),
                         "modified_at": e.get("modified_at")}
                        for e in items if e.get("type") == "file"][:20]
        out["file_count"] = len([e for e in items if e.get("type") == "file"])
    except Exception as e:
        out["error"] = str(e)[:240]
    return out

def roundtrip():
    """Real upload -> list -> download proof, hash-verified."""
    stamp = time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime())
    body = (f"# SpriteOps Box proof\nArchived {stamp} via the Fly Sprites "
            "Box connector gateway. No Box token exists on this Sprite.\n")
    up = upload(f"spriteops-box-proof-{int(time.time())}.md", body)
    fid = ensure_folder()
    listed = [e for e in list_items(fid) if str(e.get("id")) == str(up["id"])]
    got = download(up["id"]).decode("utf-8", "replace")
    return {"uploaded": up, "listed": bool(listed),
            "download_matches": got == body,
            "download_sha256": hashlib.sha256(got.encode()).hexdigest()}
