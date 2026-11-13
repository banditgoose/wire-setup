#!/usr/bin/env python3
"""End-to-end test of a Wire backend through its public HTTP API (stdlib only).

Default target: the ingress NodePort on the minikube node, with Host headers set to the
public Tailscale names (same path Tailscale Serve uses). Brig's internal API (activation and
invitation codes) is reached through a `kubectl port-forward` that this script starts.

Usage:
  python3 -I wire_e2e.py                      # via the ingress on the cluster node (site.env NODE_IP)
  python3 -I wire_e2e.py --public             # via the real https://<svc>.<TS_DOMAIN> names
                                              # (must run on ANOTHER tailnet device; needs --brig URL)
  python3 -I wire_e2e.py --brig http://127.0.0.1:18082   # use an existing brig port-forward
Exit code 0 = all steps passed.
"""
import argparse
import base64
import hashlib
import json
import os
import socket
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "lib"))
from siteenv import S  # noqa: E402

DOMAIN = S["TS_DOMAIN"]
INGRESS = S["INGRESS"]
RESULTS = []
FAKE_CLIENT_IP = "100.64.%d.%d" % tuple(os.urandom(2))  # CGNAT range, like tailnet IPs


def step(name, ok, detail=""):
    RESULTS.append((name, ok))
    tag = "PASS" if ok else "FAIL"
    print(f"{tag}  {name}{('  -- ' + detail) if detail else ''}", flush=True)
    return ok


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


OPENER = urllib.request.build_opener(NoRedirect)


class Api:
    def __init__(self, public):
        self.public = public

    def url(self, svc, path):
        if self.public:
            return f"https://{svc}.{DOMAIN}{path}", {}
        # Mimic Tailscale Serve: a per-run fake tailnet client IP, so nginz's per-IP rate limits
        # treat each test run as a distinct client (as they do real users).
        return f"{INGRESS}{path}", {"Host": f"{svc}.{DOMAIN}", "X-Forwarded-Proto": "https",
                                    "X-Forwarded-For": FAKE_CLIENT_IP}

    def req(self, method, svc, path, body=None, token=None, headers=None, raw=None, ctype=None):
        url, h = self.url(svc, path)
        h = dict(h)
        if token:
            h["Authorization"] = f"Bearer {token}"
        data = None
        if raw is not None:
            data = raw
            h["Content-Type"] = ctype or "application/octet-stream"
        elif body is not None:
            data = json.dumps(body).encode()
            h["Content-Type"] = "application/json"
        h.update(headers or {})
        r = urllib.request.Request(url, data=data, method=method, headers=h)
        try:
            with OPENER.open(r, timeout=30) as resp:
                return resp.status, dict(resp.headers), resp.read()
        except urllib.error.HTTPError as e:
            return e.code, dict(e.headers), e.read()

    def json(self, *a, **k):
        st, hd, b = self.req(*a, **k)
        try:
            return st, hd, json.loads(b or b"null")
        except ValueError:
            return st, hd, b[:300]


def brig_internal(base, path):
    with urllib.request.urlopen(base + path, timeout=15) as r:
        return json.loads(r.read())


def start_port_forward():
    kubectl = os.path.expanduser("~/.local/bin/kubectl")
    p = subprocess.Popen([kubectl, "--context", S["MK_PROFILE"], "port-forward", "svc/brig", "18082:8080"],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(30):
        try:
            socket.create_connection(("127.0.0.1", 18082), timeout=1).close()
            return p, "http://127.0.0.1:18082"
        except OSError:
            time.sleep(1)
    p.terminate()
    return None, None


def ws_handshake(api, token):
    """Open a WebSocket to cannon via nginz-ssl and expect 101."""
    key = base64.b64encode(os.urandom(16)).decode()
    path = f"/await?access_token={token}"
    if api.public:
        host = f"nginz-ssl.{DOMAIN}"
        proxy = os.environ.get("https_proxy") or os.environ.get("HTTPS_PROXY")
        if proxy:  # tunnel through an HTTP CONNECT proxy (e.g. a userspace tailscaled)
            from urllib.parse import urlsplit
            pu = urlsplit(proxy)
            raw = socket.create_connection((pu.hostname, pu.port), timeout=15)
            raw.sendall(f"CONNECT {host}:443 HTTP/1.1\r\nHost: {host}:443\r\n\r\n".encode())
            resp = raw.recv(4096).decode(errors="replace")
            if " 200" not in resp.split("\r\n")[0]:
                return "proxy CONNECT failed: " + resp.split("\r\n")[0]
        else:
            raw = socket.create_connection((host, 443), timeout=15)
        s = ssl.create_default_context().wrap_socket(raw, server_hostname=host)
        extra = ""
    else:
        s = socket.create_connection((S["NODE_IP"], 31772), timeout=15)
        host = f"nginz-ssl.{DOMAIN}"
        extra = f"X-Forwarded-Proto: https\r\nX-Forwarded-For: {FAKE_CLIENT_IP}\r\n"
    s.sendall((f"GET {path} HTTP/1.1\r\nHost: {host}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
               f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n{extra}\r\n").encode())
    first = s.recv(4096).decode(errors="replace").split("\r\n")[0]
    s.close()
    return first


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--public", action="store_true")
    ap.add_argument("--brig", help="brig internal base URL (default: start a port-forward)")
    a = ap.parse_args()
    api = Api(a.public)
    pf = None
    run = uuid.uuid4().hex[:8]
    pw = "E2e-" + uuid.uuid4().hex

    # 0. front-ends
    for svc, needle in (("webapp", b"<html"), ("teams", b"<html"), ("account", b"<html")):
        st, _, b = api.req("GET", svc, "/")
        step(f"{svc} serves HTML", st == 200 and needle in b.lower(), f"HTTP {st}")

    # 0b. client config for desktop/mobile apps
    st, _, dl = api.json("GET", "nginz-https", "/deeplink.json")
    ep = dl.get("endpoints", {}) if isinstance(dl, dict) else {}
    step("deeplink.json served with tailnet endpoints",
         st == 200 and ep.get("backendURL") == f"https://nginz-https.{DOMAIN}"
         and ep.get("backendWSURL") == f"https://nginz-ssl.{DOMAIN}", f"HTTP {st} title={dl.get('title') if isinstance(dl, dict) else ''}")

    # 1. API version
    st, _, v = api.json("GET", "nginz-https", "/api-version")
    if not step("GET /api-version", st == 200 and isinstance(v, dict), f"HTTP {st} {v if st != 200 else ''}"):
        return finish(pf)
    ver = max(v["supported"])
    step(f"backend domain is {DOMAIN}", v.get("domain") == DOMAIN, f"domain={v.get('domain')} supported={v['supported']}")
    P = f"/v{ver}"

    if a.brig:
        brig = a.brig
    else:
        pf, brig = start_port_forward()
        if not step("brig internal port-forward", brig is not None):
            return finish(pf)

    # 2. owner registration with team
    owner = f"e2e-owner-{run}@example.com"
    st, _, _b = api.json("POST", "nginz-https", f"{P}/activate/send", {"email": owner})
    step("send activation code (owner)", st == 200, f"HTTP {st} {_b if st != 200 else ''}")
    try:
        code = brig_internal(brig, f"/i/users/activation-code?email={owner}")["code"]
        step("read activation code via brig internal", True)
    except Exception as e:  # noqa: BLE001
        step("read activation code via brig internal", False, str(e))
        return finish(pf)
    st, hd, u = api.json("POST", "nginz-https", f"{P}/register",
                         {"name": f"E2E Owner {run}", "email": owner, "password": pw, "email_code": code,
                          "team": {"name": f"E2E Team {run}", "icon": "default"}})
    if not step("register team owner", st == 201, f"HTTP {st} {u if st != 201 else ''}"):
        return finish(pf)

    def login(email):
        st, _, r = api.json("POST", "nginz-https", f"{P}/login", {"email": email, "password": pw})
        return st, (r.get("access_token") if isinstance(r, dict) else None), r

    st, tok_a, r = login(owner)
    if not step("owner login", st == 200 and tok_a, f"HTTP {st} {r if st != 200 else ''}"):
        return finish(pf)
    st, _, me = api.json("GET", "nginz-https", f"{P}/self", token=tok_a)
    tid = me.get("team") if isinstance(me, dict) else None
    step("owner /self has a team", st == 200 and tid, f"team={tid}")
    uid_a = me["qualified_id"]["id"]

    # 3. invite + register member
    member = f"e2e-member-{run}@example.com"
    st, _, inv = api.json("POST", "nginz-https", f"{P}/teams/{tid}/invitations",
                          {"email": member, "role": "member"}, token=tok_a)
    if not step("owner invites member", st == 201, f"HTTP {st} {inv if st != 201 else ''}"):
        return finish(pf)
    inv_id = inv.get("id") or inv.get("invitation_id")
    try:
        tcode = brig_internal(brig, f"/i/teams/invitation-code?team={tid}&invitation_id={inv_id}")["code"]
        step("read invitation code via brig internal", True)
    except Exception as e:  # noqa: BLE001
        step("read invitation code via brig internal", False, str(e))
        return finish(pf)
    st, _, ub = api.json("POST", "nginz-https", f"{P}/register",
                         {"name": f"E2E Member {run}", "email": member, "password": pw, "team_code": tcode})
    if not step("register invited member", st == 201, f"HTTP {st} {ub if st != 201 else ''}"):
        return finish(pf)
    st, tok_b, r = login(member)
    step("member login", st == 200 and tok_b, f"HTTP {st}")
    uid_b = ub["qualified_id"]["id"] if "qualified_id" in ub else ub["id"]

    # 4. websocket (cannon via nginz-ssl)
    first = ws_handshake(api, tok_b)
    step("websocket /await via nginz-ssl", " 101 " in first + " ", first)

    # 5. clients
    def cbor_uint(n, major=0):
        mt = major << 5
        if n < 24:
            return bytes([mt | n])
        if n < 256:
            return bytes([mt | 24, n])
        return bytes([mt | 25]) + n.to_bytes(2, "big")

    def prekey_bundle(pid):
        # Proteus PreKeyBundle as brig parses it (wire-api Prekey.hs):
        # {0: version, 1: prekey id, 2: {0: identity key}, 3: {0: {0: public key}}, 4: null}
        b32 = lambda: bytes([0x58, 32]) + os.urandom(32)  # noqa: E731
        return (bytes([0xA5]) + cbor_uint(0) + cbor_uint(1) + cbor_uint(1) + cbor_uint(pid)
                + cbor_uint(2) + bytes([0xA1]) + cbor_uint(0) + b32()
                + cbor_uint(3) + bytes([0xA1]) + cbor_uint(0) + bytes([0xA1]) + cbor_uint(0) + b32()
                + cbor_uint(4) + bytes([0xF6]))

    def add_client(tok):
        pk = lambda i: {"id": i, "key": base64.b64encode(prekey_bundle(i)).decode()}  # noqa: E731
        st, _, c = api.json("POST", "nginz-https", f"{P}/clients",
                            {"type": "permanent", "class": "desktop", "password": pw, "label": "e2e",
                             "prekeys": [pk(i) for i in range(1, 6)], "lastkey": pk(65535)}, token=tok)
        return st, c

    st, ca = add_client(tok_a)
    step("owner registers client", st == 201, f"HTTP {st} {ca if st != 201 else ''}")
    st, cb = add_client(tok_b)
    step("member registers client", st == 201, f"HTTP {st} {cb if st != 201 else ''}")
    if not (isinstance(ca, dict) and isinstance(cb, dict) and "id" in ca and "id" in cb):
        return finish(pf)

    # 6. conversation + message
    st, _, conv = api.json("POST", "nginz-https", f"{P}/conversations",
                           {"qualified_users": [{"id": uid_b, "domain": DOMAIN}], "name": f"e2e-{run}",
                            "team": {"teamid": tid, "managed": False}, "access": ["invite", "code"],
                            "access_role": ["team_member", "non_team_member", "guest", "service"],
                            "conversation_role": "wire_member"}, token=tok_a)
    if not step("owner creates conversation with member", st in (200, 201), f"HTTP {st} {conv if st not in (200, 201) else ''}"):
        return finish(pf)
    cid = conv["qualified_id"]["id"]
    payload = base64.b64encode(f"hello-{run}".encode()).decode()
    st, _, mr = api.json("POST", "nginz-https", f"{P}/conversations/{cid}/otr/messages",
                         {"sender": ca["id"], "recipients": {uid_b: {cb["id"]: payload}}},
                         token=tok_a, headers={"Z-Connection": f"e2e-{run}"})
    step("owner sends OTR message", st == 201, f"HTTP {st} {mr if st != 201 else ''}")
    got = False
    for _ in range(10):
        st, _, n = api.json("GET", "nginz-https", f"{P}/notifications?client={cb['id']}&size=500", token=tok_b)
        evs = [e for x in (n.get("notifications", []) if isinstance(n, dict) else []) for e in x.get("payload", [])]
        if any(e.get("type") == "conversation.otr-message-add" and e.get("data", {}).get("text") == payload for e in evs):
            got = True
            break
        time.sleep(1)
    step("member receives the message (notifications)", got)

    # 7. asset upload + download through fake S3 (assets.<domain>)
    blob = os.urandom(256 * 1024)
    meta = json.dumps({"public": False, "retention": "volatile"}).encode()
    bnd = "e2e" + run
    body = (f"--{bnd}\r\nContent-Type: application/json; charset=utf-8\r\nContent-Length: {len(meta)}\r\n\r\n").encode() + meta + \
           (f"\r\n--{bnd}\r\nContent-Type: application/octet-stream\r\nContent-Length: {len(blob)}\r\n"
            f"Content-MD5: {base64.b64encode(hashlib.md5(blob).digest()).decode()}\r\n\r\n").encode() + blob + f"\r\n--{bnd}--\r\n".encode()
    st, _, asset = api.json("POST", "nginz-https", f"{P}/assets", raw=body, ctype=f"multipart/mixed; boundary={bnd}", token=tok_a)
    if step("upload 256 KiB asset", st == 201, f"HTTP {st} {asset if st != 201 else ''}"):
        key = asset["key"]
        dom = asset.get("domain", DOMAIN)
        st, hd, _ = api.req("GET", "nginz-https", f"{P}/assets/{dom}/{key}", token=tok_a)
        loc = hd.get("Location") or hd.get("location")
        step("asset GET redirects to S3", st == 302 and loc, f"HTTP {st} -> {loc}")
        if loc:
            if api.public:
                rq = urllib.request.Request(loc)
            else:
                from urllib.parse import urlsplit
                u = urlsplit(loc)
                rq = urllib.request.Request(f"{INGRESS}{u.path}?{u.query}",
                                            headers={"Host": u.netloc, "X-Forwarded-Proto": "https"})
            try:
                with urllib.request.urlopen(rq, timeout=30) as r:
                    data = r.read()
                step(f"download asset from {urllib.parse.urlsplit(loc).netloc}", data == blob, f"{len(data)} bytes")
            except Exception as e:  # noqa: BLE001
                step("download asset from S3", False, str(e))
    return finish(pf)


def finish(pf):
    if pf:
        pf.terminate()
    passed = sum(1 for _, ok in RESULTS if ok)
    failed = len(RESULTS) - passed
    print(f"\nwire_e2e: {passed} passed, {failed} failed")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    import urllib.parse  # noqa: F401
    main()
