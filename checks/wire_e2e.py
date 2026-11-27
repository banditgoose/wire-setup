#!/usr/bin/env python3
"""End-to-end test of a Wire backend through its public HTTP API (stdlib only).

Default target: the ingress NodePort on the minikube node, with Host headers set to the
public Tailscale names (same path Tailscale Serve uses).

Site values come from site.env (lib/siteenv.py): TS_DOMAIN, the ingress URL (http://NODE_IP:31772
unless INGRESS_URL is set) and MK_PROFILE (kubectl context for the brig port-forward). The
environment overrides the first two: DOMAIN and INGRESS_URL. Nothing site-specific is hardcoded here.

Accounts and cleanup
  Wire never removes a row from brig.user: deleting a user or a team only turns the row into
  a tombstone (status "deleted"; wire-server libs/wire-subsystems Wire/UserStore/Cassandra.hs,
  updateUserToTombstone). A test that registers users on every run therefore grows that table
  for ever, whatever it deletes afterwards. So this test keeps ONE team owner and ONE member:
  registered on the first run, credentials in $WIRE_E2E_STATE (default
  ~/.local/state/wire-monitor/e2e-accounts.json, mode 600), logged in again on every later run.
  calls_probe.py uses the same owner. Growth of brig.user: +2 rows once, then 0 per run.
  Everything a run creates on top (2 sessions, 2 temporary clients, 1 conversation, 1 asset) is deleted
  again in teardown, also after a failed step, Ctrl-C or SIGTERM. A teardown step that fails
  fails the run. What a killed run (SIGKILL, power loss) leaves behind is swept by the next run.
  Brig's internal API (activation and invitation codes, via a `kubectl port-forward` that this
  script starts) is needed only while registering.

Usage:
  python3 -I wire_e2e.py                      # via the ingress on the cluster node
  python3 -I wire_e2e.py --public             # via the real https://<svc>.<TS_DOMAIN> names
                                              # (must run on ANOTHER tailnet device; registering
                                              # there needs --brig URL)
  python3 -I wire_e2e.py --brig http://127.0.0.1:18082   # use an existing brig port-forward
  python3 -I wire_e2e.py --fresh              # also test activation, registration and invitation
                                              # with a throwaway owner + team + member, then delete
                                              # the team. Leaves 2 tombstone rows in brig.user per
                                              # run: run it by hand (after an upgrade), never from cron.
Exit code 0 = all steps passed.
"""
import argparse
import base64
import contextlib
import fcntl
import hashlib
import json
import os
import re
import signal
import socket
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from types import SimpleNamespace
from urllib.parse import urlsplit

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "lib"))
from siteenv import S  # noqa: E402

DOMAIN = os.environ.get("DOMAIN") or S["TS_DOMAIN"]
INGRESS = os.environ.get("INGRESS_URL") or S["INGRESS"]
STATE = os.environ.get("WIRE_E2E_STATE") or os.path.join(
    os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"), "wire-monitor", "e2e-accounts.json")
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
        iu = urlsplit(INGRESS)
        tls = iu.scheme == "https"
        s = socket.create_connection((iu.hostname, iu.port or (443 if tls else 80)), timeout=15)
        if tls:
            s = ssl.create_default_context().wrap_socket(s, server_hostname=iu.hostname)
        host = f"nginz-ssl.{DOMAIN}"
        extra = f"X-Forwarded-Proto: https\r\nX-Forwarded-For: {FAKE_CLIENT_IP}\r\n"
    s.sendall((f"GET {path} HTTP/1.1\r\nHost: {host}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
               f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n{extra}\r\n").encode())
    first = s.recv(4096).decode(errors="replace").split("\r\n")[0]
    s.close()
    return first


def hget(headers, name):
    """Header lookup that ignores case (the ingress may lower-case names)."""
    return next((v for k, v in headers.items() if k.lower() == name.lower()), None)


def label(body):
    return body.get("label") if isinstance(body, dict) else None


class Run:
    """Per-run context: the API handle, brig's internal API (port-forward started on first use)
    and the teardown stack (last created, first deleted)."""

    def __init__(self, api, brig=None):
        self.api, self._brig, self.pf, self.lock, self._undo = api, brig, None, None, []

    def brig(self):
        if not self._brig:
            self.pf, self._brig = start_port_forward()
            step("brig internal port-forward", self._brig is not None)
        return self._brig

    def defer(self, name, fn):
        """fn() -> (ok, detail); runs in teardown and is reported as a step."""
        self._undo.append((name, fn))

    def teardown(self):
        while self._undo:
            name, fn = self._undo.pop()
            try:
                ok, detail = fn()
            except Exception as e:  # noqa: BLE001
                ok, detail = False, repr(e)
            step(f"teardown: {name}", ok, "" if ok else str(detail))
        if self.pf:
            self.pf.terminate()
            self.pf = None


def teardown_on_sigterm():
    """Turn SIGTERM (`timeout`, monitor.sh) into SystemExit, so that `finally: run.teardown()` still runs."""
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))


@contextlib.contextmanager
def uninterrupted():
    """Hold SIGTERM and Ctrl-C back while something is created and its teardown is queued.
    Interrupted in between, the request may have succeeded on the server with nobody left who
    knows what to delete (an uploaded asset cannot be found again). The signal is delivered
    as soon as the block ends; the request timeout (30s) bounds the delay."""
    sigs = {signal.SIGTERM, signal.SIGINT}
    signal.pthread_sigmask(signal.SIG_BLOCK, sigs)
    try:
        yield
    finally:
        signal.pthread_sigmask(signal.SIG_UNBLOCK, sigs)


def load_state():
    try:
        with open(STATE) as f:
            st = json.load(f)
    except (OSError, ValueError):
        return {}
    return st if isinstance(st, dict) and st.get("domain") == DOMAIN else {}


def save_state(st):
    tmp = f"{STATE}.{os.getpid()}.tmp"
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
        json.dump(st, f, indent=1)
    os.replace(tmp, STATE)


def lock_state():
    """One run at a time on the shared accounts (the sweep of a second run would delete the
    clients of the first). Also proves the state directory is writable before anything is registered."""
    os.makedirs(os.path.dirname(STATE), mode=0o700, exist_ok=True)
    f = open(STATE + ".lock", "w")
    fcntl.flock(f, fcntl.LOCK_EX)
    return f


def login(run, P, acct, who, keep=False):
    """POST /login -> (status, access token, body). The session cookie this creates is logged
    out in teardown (keep=True: the account itself gets deleted instead)."""
    waited = 0
    while True:
        with uninterrupted():
            st, hd, r = run.api.json("POST", "nginz-https", f"{P}/login", {"email": acct["email"], "password": acct["password"]})
            tok = r.get("access_token") if isinstance(r, dict) else None
            if st == 200 and tok and not keep:
                m = re.search(r"zuid=[^;,\s]+", hget(hd, "Set-Cookie") or "")

                def logout():
                    if not m:
                        return False, "login set no zuid cookie"
                    st2, _, b = run.api.req("POST", "nginz-https", f"{P}/access/logout", token=tok, headers={"Cookie": m.group(0)})
                    return st2 == 200, f"HTTP {st2} {b[:200]!r}"
                run.defer(f"log out {who}", logout)
        # Brig checks passwords at most 5 times in a burst per user, then once a minute
        # (setPasswordHashingRateLimit.userLimit). Runs in quick succession hit that: wait it out.
        if st != 429 or waited >= 90:
            return st, tok, r
        ra = hget(hd, "Retry-After") or ""
        nap = min(max(int(ra) + 2 if ra.isdigit() else 0, 10), 62)
        print(f"info  login of the e2e {who} is rate limited by brig (HTTP 429): retrying in {nap}s", flush=True)
        time.sleep(nap)
        waited += nap


def register_owner(run, P, tag):
    """Activate and register a team owner -> {"email", "password"} or None."""
    api, brig = run.api, run.brig()
    if not brig:
        return None
    acct = {"email": f"e2e-owner-{tag}@example.com", "password": "E2e-" + uuid.uuid4().hex}
    st, _, _b = api.json("POST", "nginz-https", f"{P}/activate/send", {"email": acct["email"]})
    step("send activation code (owner)", st == 200, f"HTTP {st} {_b if st != 200 else ''}")
    try:
        code = brig_internal(brig, f"/i/users/activation-code?email={acct['email']}")["code"]
        step("read activation code via brig internal", True)
    except Exception as e:  # noqa: BLE001
        step("read activation code via brig internal", False, str(e))
        return None
    st, _, u = api.json("POST", "nginz-https", f"{P}/register",
                        {"name": f"E2E Owner {tag}", "email": acct["email"], "password": acct["password"],
                         "email_code": code, "team": {"name": f"E2E Team {tag}", "icon": "default"}})
    return acct if step("register team owner", st == 201, f"HTTP {st} {u if st != 201 else ''}") else None


def register_member(run, P, tag, tok_a, tid):
    """Invite a member into the owner's team and register it -> {"email", "password"} or None."""
    api, brig = run.api, run.brig()
    if not brig:
        return None
    acct = {"email": f"e2e-member-{tag}@example.com", "password": "E2e-" + uuid.uuid4().hex}
    st, _, inv = api.json("POST", "nginz-https", f"{P}/teams/{tid}/invitations",
                          {"email": acct["email"], "role": "member"}, token=tok_a)
    if not step("owner invites member", st == 201, f"HTTP {st} {inv if st != 201 else ''}"):
        return None
    inv_id = inv.get("id") or inv.get("invitation_id")
    try:
        tcode = brig_internal(brig, f"/i/teams/invitation-code?team={tid}&invitation_id={inv_id}")["code"]
        step("read invitation code via brig internal", True)
    except Exception as e:  # noqa: BLE001
        step("read invitation code via brig internal", False, str(e))
        return None
    st, _, ub = api.json("POST", "nginz-https", f"{P}/register",
                         {"name": f"E2E Member {tag}", "email": acct["email"], "password": acct["password"], "team_code": tcode})
    return acct if step("register invited member", st == 201, f"HTTP {st} {ub if st != 201 else ''}") else None


def delete_team(run, P, tid, owner, tok):
    """--fresh only: delete the throwaway team (galley then deletes its members through brig)
    and wait until the owner can no longer log in."""
    st, _, b = run.api.req("DELETE", "nginz-https", f"{P}/teams/{tid}", {"password": owner["password"]}, token=tok)
    if st != 202:
        return False, f"HTTP {st} {b[:200]!r}"
    for nap in (2, 3, 10, 45):  # 4 attempts: with the login before, still inside brig's burst of 5 password checks
        time.sleep(nap)
        st = run.api.req("POST", "nginz-https", f"{P}/login", {"email": owner["email"], "password": owner["password"]})[0]
        if st == 403:
            return True, ""
    return False, f"team deletion accepted, but the owner can still log in after 60s (HTTP {st})"


def open_sessions(run, P, need_member=True, fresh=False):
    """Log in as the e2e owner (and member), registering them first when there are none yet.
    Returns a namespace (owner, member, team, reused) or None when a step failed (already reported).
    owner/member carry email, password, token, id."""
    api, tag = run.api, uuid.uuid4().hex[:8]
    state = {}
    if not fresh:
        try:
            run.lock = lock_state()
        except OSError as e:
            step("state directory for the e2e accounts usable", False, f"{STATE}: {e}")
            return None
        state = load_state()

    def gone(st, r, who):
        if st == 403 and label(r) == "invalid-credentials":
            print(f"info  stored e2e {who} is not accepted by this backend (restored or wiped?): registering a new one", flush=True)
            return True
        return False

    def self_of(tok):
        st, _, me = api.json("GET", "nginz-https", f"{P}/self", token=tok)
        return (st, me) if isinstance(me, dict) else (st, {})

    owner, tok_a = state.get("owner"), None
    reused = bool(owner)
    if owner:
        st, tok_a, r = login(run, P, owner, "owner")
        if gone(st, r, "owner"):
            owner, state, reused = None, {}, False
        elif not step("owner login", st == 200 and tok_a, f"HTTP {st} {r if st != 200 else ''}"):
            return None
    if not owner:
        owner = register_owner(run, P, tag)
        if not owner:
            return None
        state = {"domain": DOMAIN, "owner": owner}
        if not fresh:
            save_state(state)  # before anything else can fail: an account that is not recorded is a leaked one
        st, tok_a, r = login(run, P, owner, "owner", keep=fresh)
        if not step("owner login", st == 200 and tok_a, f"HTTP {st} {r if st != 200 else ''}"):
            return None
    st, me = self_of(tok_a)
    tid = me.get("team")
    if not step("owner /self has a team", st == 200 and tid, f"team={tid}"):
        return None
    if fresh:
        run.defer("delete throwaway team and its 2 users", lambda: delete_team(run, P, tid, owner, tok_a))
    s = SimpleNamespace(team=tid, reused=reused, member=None,
                        owner=SimpleNamespace(token=tok_a, id=me["qualified_id"]["id"], **owner))
    if not need_member:
        return s

    member, tok_b = state.get("member"), None
    if member:
        st, tok_b, r = login(run, P, member, "member")
        if gone(st, r, "member"):
            member = None
        elif not step("member login", st == 200 and tok_b, f"HTTP {st} {r if st != 200 else ''}"):
            return None
    if not member:
        s.reused = False
        member = register_member(run, P, tag, tok_a, tid)
        if not member:
            return None
        if not fresh:
            save_state(dict(state, member=member))
        st, tok_b, r = login(run, P, member, "member", keep=fresh)
        if not step("member login", st == 200 and tok_b, f"HTTP {st} {r if st != 200 else ''}"):
            return None
    st, me = self_of(tok_b)
    if not step("member /self is in the owner's team", st == 200 and me.get("team") == tid, f"HTTP {st} team={me.get('team')}"):
        return None
    s.member = SimpleNamespace(token=tok_b, id=me["qualified_id"]["id"], **member)
    return s


def sweep(api, P, s):
    """Delete what an interrupted earlier run left on the persistent accounts: their "e2e"
    clients and the conversations of the e2e team (the team exists for this test only).
    Returns (removed, not removed)."""
    res = []
    for u in (s.owner, s.member):
        _, _, cl = api.json("GET", "nginz-https", f"{P}/clients", token=u.token)
        for c in cl if isinstance(cl, list) else []:
            if c.get("label") == "e2e":
                res.append(api.req("DELETE", "nginz-https", f"{P}/clients/{c['id']}", {"password": u.password}, token=u.token)[0])
    _, _, cv = api.json("GET", "nginz-https", f"{P}/teams/{s.team}/conversations", token=s.owner.token)
    for c in cv.get("conversations", []) if isinstance(cv, dict) else []:
        res.append(api.req("DELETE", "nginz-https", f"{P}/teams/{s.team}/conversations/{c['conversation']}", token=s.owner.token)[0])
    return res.count(200), len(res) - res.count(200)


def steps(run, a):
    api = run.api
    run_id = uuid.uuid4().hex[:8]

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
        return
    ver = max(v["supported"])
    step(f"backend domain is {DOMAIN}", v.get("domain") == DOMAIN, f"domain={v.get('domain')} supported={v['supported']}")
    P = f"/v{ver}"

    # 2+3. team owner and member: the persistent pair, or (first run, --fresh) newly registered
    s = open_sessions(run, P, fresh=a.fresh)
    if not s:
        return
    A, B, tid = s.owner, s.member, s.team
    if s.reused:
        print(f"info  accounts: reusing {A.email} + {B.email} ({STATE})", flush=True)
        n, bad = sweep(api, P, s)
        if n or bad:
            print(f"info  leftovers of an interrupted run: {n} removed, {bad} not removed (next run tries again)", flush=True)
    else:
        print("info  accounts: " + ("throwaway (--fresh), deleted in teardown" if a.fresh else f"newly registered, saved to {STATE}"), flush=True)

    # 4. websocket (cannon via nginz-ssl)
    first = ws_handshake(api, B.token)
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

    def delete(path, tok, body=None):
        st, _, b = api.req("DELETE", "nginz-https", path, body, token=tok)
        return st == 200, f"HTTP {st} {b[:200]!r}"

    def add_client(u, who):
        # A temporary client: same endpoint, prekey validation and message delivery as a permanent
        # one, but brig adds and deletes it without checking the password again (only the first
        # client of a type is free to add; a permanent one always needs the password to delete),
        # and a user holds at most one. That keeps a run at ONE password check per user (the login),
        # inside brig's limit of 5 in a burst, and a leftover is replaced by the next run anyway.
        pk = lambda i: {"id": i, "key": base64.b64encode(prekey_bundle(i)).decode()}  # noqa: E731
        with uninterrupted():
            st, _, c = api.json("POST", "nginz-https", f"{P}/clients",
                                {"type": "temporary", "class": "desktop", "password": u.password, "label": "e2e",
                                 "prekeys": [pk(i) for i in range(1, 6)], "lastkey": pk(65535)}, token=u.token)
            if st == 201 and isinstance(c, dict) and "id" in c:
                run.defer(f"delete {who} client", lambda: delete(f"{P}/clients/{c['id']}", u.token, {}))
        return st, c

    st, ca = add_client(A, "owner")
    step("owner registers client", st == 201, f"HTTP {st} {ca if st != 201 else ''}")
    st, cb = add_client(B, "member")
    step("member registers client", st == 201, f"HTTP {st} {cb if st != 201 else ''}")
    if not (isinstance(ca, dict) and isinstance(cb, dict) and "id" in ca and "id" in cb):
        return

    # 6. conversation + message
    with uninterrupted():
        st, _, conv = api.json("POST", "nginz-https", f"{P}/conversations",
                               {"qualified_users": [{"id": B.id, "domain": DOMAIN}], "name": f"e2e-{run_id}",
                                "team": {"teamid": tid, "managed": False}, "access": ["invite", "code"],
                                "access_role": ["team_member", "non_team_member", "guest", "service"],
                                "conversation_role": "wire_member"}, token=A.token)
        cid = conv["qualified_id"]["id"] if st in (200, 201) and isinstance(conv, dict) else None
        if cid:
            run.defer("delete conversation", lambda: delete(f"{P}/teams/{tid}/conversations/{cid}", A.token))
    if not step("owner creates conversation with member", bool(cid), f"HTTP {st} {conv if not cid else ''}"):
        return
    # The member is long-lived, so its queue holds older notifications: read only what comes after this point.
    st, _, last = api.json("GET", "nginz-https", f"{P}/notifications/last?client={cb['id']}", token=B.token)
    since = f"&since={last['id']}" if st == 200 and isinstance(last, dict) and last.get("id") else ""
    payload = base64.b64encode(f"hello-{run_id}".encode()).decode()
    # ignore_missing: a client that a sweep could not remove yet must not block the delivery to this run's client
    st, _, mr = api.json("POST", "nginz-https", f"{P}/conversations/{cid}/otr/messages?ignore_missing=true",
                         {"sender": ca["id"], "recipients": {B.id: {cb["id"]: payload}}},
                         token=A.token, headers={"Z-Connection": f"e2e-{run_id}"})
    step("owner sends OTR message", st == 201, f"HTTP {st} {mr if st != 201 else ''}")
    got = False
    for _ in range(10):
        st, _, n = api.json("GET", "nginz-https", f"{P}/notifications?client={cb['id']}&size=500{since}", token=B.token)
        evs = [e for x in (n.get("notifications", []) if isinstance(n, dict) else []) for e in x.get("payload", [])]
        if any(e.get("type") == "conversation.otr-message-add" and e.get("data", {}).get("text") == payload for e in evs):
            got = True
            break
        time.sleep(1)
    step("member receives the message (notifications)", got)

    # 7. asset upload + download through fake S3 (assets.<domain>)
    blob = os.urandom(256 * 1024)
    meta = json.dumps({"public": False, "retention": "volatile"}).encode()
    bnd = "e2e" + run_id
    body = (f"--{bnd}\r\nContent-Type: application/json; charset=utf-8\r\nContent-Length: {len(meta)}\r\n\r\n").encode() + meta + \
           (f"\r\n--{bnd}\r\nContent-Type: application/octet-stream\r\nContent-Length: {len(blob)}\r\n"
            f"Content-MD5: {base64.b64encode(hashlib.md5(blob).digest()).decode()}\r\n\r\n").encode() + blob + f"\r\n--{bnd}--\r\n".encode()

    def delete_asset(dom, key):
        ok, detail = delete(f"{P}/assets/{dom}/{key}", A.token)
        if not ok:
            return ok, detail
        st2 = api.req("GET", "nginz-https", f"{P}/assets/{dom}/{key}", token=A.token)[0]
        return st2 == 404, f"asset still answers HTTP {st2} after DELETE"

    with uninterrupted():
        st, _, asset = api.json("POST", "nginz-https", f"{P}/assets", raw=body, ctype=f"multipart/mixed; boundary={bnd}", token=A.token)
        uploaded = st == 201 and isinstance(asset, dict) and "key" in asset
        if uploaded:
            key, dom = asset["key"], asset.get("domain", DOMAIN)
            run.defer("delete asset (gone from S3: GET 404)", lambda: delete_asset(dom, key))
    if step("upload 256 KiB asset", uploaded, f"HTTP {st} {asset if not uploaded else ''}"):
        st, hd, _ = api.req("GET", "nginz-https", f"{P}/assets/{dom}/{key}", token=A.token)
        loc = hget(hd, "Location")
        step("asset GET redirects to S3", st == 302 and loc, f"HTTP {st} -> {loc}")
        if loc:
            u = urlsplit(loc)
            if api.public:
                rq = urllib.request.Request(loc)
            else:
                rq = urllib.request.Request(f"{INGRESS}{u.path}?{u.query}",
                                            headers={"Host": u.netloc, "X-Forwarded-Proto": "https"})
            try:
                with urllib.request.urlopen(rq, timeout=30) as r:
                    data = r.read()
                step(f"download asset from {u.netloc}", data == blob, f"{len(data)} bytes")
            except Exception as e:  # noqa: BLE001
                step("download asset from S3", False, str(e))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--public", action="store_true")
    ap.add_argument("--brig", help="brig internal base URL (default: start a port-forward when registering)")
    ap.add_argument("--fresh", action="store_true",
                    help="register throwaway accounts and delete their team afterwards (2 tombstone rows in brig.user per run)")
    a = ap.parse_args()
    teardown_on_sigterm()
    run = Run(Api(a.public), a.brig)
    try:
        steps(run, a)
    finally:
        run.teardown()
    finish(None)


def finish(pf):
    if pf:
        pf.terminate()
    passed = sum(1 for _, ok in RESULTS if ok)
    failed = len(RESULTS) - passed
    print(f"\nwire_e2e: {passed} passed, {failed} failed")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
