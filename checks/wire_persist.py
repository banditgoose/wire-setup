#!/usr/bin/env python3
"""Persistence proof for Wire, built on wire_e2e.py's API helpers (stdlib only).

  python3 -I wire_persist.py seed   [--state FILE]   # create team/users/clients/conv/message/asset, save ids
  (restart minikube or reboot the VM)
  python3 -I wire_persist.py verify [--state FILE]   # same objects must still be there afterwards

seed and verify each print PASS/FAIL lines and exit non-zero on any failure.
What verify proves, per store:
  brig/Cassandra   password login of both users, /self team, member's client still registered
  galley/Cassandra conversation by id, team membership
  gundeck/Cassandra the undelivered OTR message is still in the member's notification stream
  cargohold+MinIO  the asset uploaded before the restart downloads with the same sha256
  Elasticsearch    the member is still found by name search (only if seed found it)
  whole stack      websocket handshake, and a new message can be sent after the restart
State file (default ~/.cache/wire-persist-test.json, mode 600) holds the test password.
"""
import argparse
import base64
import hashlib
import json
import os
import sys
import time
import urllib.parse
import urllib.request
import uuid

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import wire_e2e as e  # noqa: E402  (Api, step, RESULTS, port-forward, websocket helpers)

DEFAULT_STATE = os.path.expanduser("~/.cache/wire-persist-test.json")


def cbor_uint(n, major=0):
    mt = major << 5
    if n < 24:
        return bytes([mt | n])
    if n < 256:
        return bytes([mt | 24, n])
    return bytes([mt | 25]) + n.to_bytes(2, "big")


def prekey_bundle(pid):
    # Same Proteus PreKeyBundle encoding as wire_e2e.py (brig validates it).
    b32 = lambda: bytes([0x58, 32]) + os.urandom(32)  # noqa: E731
    return (bytes([0xA5]) + cbor_uint(0) + cbor_uint(1) + cbor_uint(1) + cbor_uint(pid)
            + cbor_uint(2) + bytes([0xA1]) + cbor_uint(0) + b32()
            + cbor_uint(3) + bytes([0xA1]) + cbor_uint(0) + bytes([0xA1]) + cbor_uint(0) + b32()
            + cbor_uint(4) + bytes([0xF6]))


def done(pf):
    if pf:
        pf.terminate()
    passed = sum(1 for _, ok in e.RESULTS if ok)
    failed = len(e.RESULTS) - passed
    print(f"\nwire_persist: {passed} passed, {failed} failed")
    sys.exit(1 if failed else 0)


def api_version(api):
    st, _, v = api.json("GET", "nginz-https", "/api-version")
    if not e.step("GET /api-version", st == 200 and isinstance(v, dict), f"HTTP {st}"):
        return None
    return f"/v{max(v['supported'])}"


def login(api, P, email, pw):
    st, _, r = api.json("POST", "nginz-https", f"{P}/login", {"email": email, "password": pw})
    return st, (r.get("access_token") if isinstance(r, dict) else None)


def find_message(api, P, tok, client, payload, tries=10):
    for _ in range(tries):
        st, _, n = api.json("GET", "nginz-https", f"{P}/notifications?client={client}&size=1000", token=tok)
        evs = [x for y in (n.get("notifications", []) if isinstance(n, dict) else []) for x in y.get("payload", [])]
        if any(x.get("type") == "conversation.otr-message-add" and x.get("data", {}).get("text") == payload for x in evs):
            return True, st
        time.sleep(1)
    return False, st


def search(api, P, tok, name, want_id, tries=15):
    for _ in range(tries):
        st, _, r = api.json("GET", "nginz-https", f"{P}/search/contacts?q={urllib.parse.quote(name)}&size=10", token=tok)
        docs = r.get("documents", []) if isinstance(r, dict) else []
        if any((d.get("qualified_id") or {}).get("id", d.get("id")) == want_id for d in docs):
            return True
        time.sleep(1)
    return False


def download_asset(api, P, tok, dom, key):
    st, hd, _ = api.req("GET", "nginz-https", f"{P}/assets/{dom}/{key}", token=tok)
    loc = hd.get("Location") or hd.get("location")
    if st != 302 or not loc:
        return None, f"HTTP {st}"
    u = urllib.parse.urlsplit(loc)
    rq = urllib.request.Request(f"{e.INGRESS}{u.path}?{u.query}", headers={"Host": u.netloc, "X-Forwarded-Proto": "https"})
    with urllib.request.urlopen(rq, timeout=30) as r:
        return r.read(), "ok"


def send_message(api, P, tok, cid, sender, uid_b, cb, text, run):
    payload = base64.b64encode(text.encode()).decode()
    st, _, mr = api.json("POST", "nginz-https", f"{P}/conversations/{cid}/otr/messages",
                         {"sender": sender, "recipients": {uid_b: {cb: payload}}},
                         token=tok, headers={"Z-Connection": f"persist-{run}"})
    return st, payload, mr


def seed(args):
    api = e.Api(False)
    P = api_version(api)
    if not P:
        return done(None)
    pf, brig = e.start_port_forward()
    if not e.step("brig internal port-forward", brig is not None):
        return done(pf)
    run = time.strftime("%Y%m%d%H%M%S") + "-" + uuid.uuid4().hex[:4]
    pw = "Persist-" + uuid.uuid4().hex
    owner, member = f"persist-owner-{run}@example.com", f"persist-member-{run}@example.com"
    member_name = f"Persist Member {run}"

    st, _, b = api.json("POST", "nginz-https", f"{P}/activate/send", {"email": owner})
    e.step("send activation code (owner)", st == 200, f"HTTP {st}")
    try:
        code = e.brig_internal(brig, f"/i/users/activation-code?email={owner}")["code"]
    except Exception as ex:  # noqa: BLE001
        e.step("read activation code", False, str(ex))
        return done(pf)
    st, _, u = api.json("POST", "nginz-https", f"{P}/register",
                        {"name": f"Persist Owner {run}", "email": owner, "password": pw, "email_code": code,
                         "team": {"name": f"Persist Team {run}", "icon": "default"}})
    if not e.step("register team owner", st == 201, f"HTTP {st} {u if st != 201 else ''}"):
        return done(pf)
    st, tok_a = login(api, P, owner, pw)
    if not e.step("owner login", st == 200 and tok_a, f"HTTP {st}"):
        return done(pf)
    st, _, me = api.json("GET", "nginz-https", f"{P}/self", token=tok_a)
    tid, uid_a = me.get("team"), me["qualified_id"]["id"]

    st, _, inv = api.json("POST", "nginz-https", f"{P}/teams/{tid}/invitations", {"email": member, "role": "member"}, token=tok_a)
    if not e.step("invite member", st == 201, f"HTTP {st}"):
        return done(pf)
    inv_id = inv.get("id") or inv.get("invitation_id")
    tcode = e.brig_internal(brig, f"/i/teams/invitation-code?team={tid}&invitation_id={inv_id}")["code"]
    st, _, ub = api.json("POST", "nginz-https", f"{P}/register",
                         {"name": member_name, "email": member, "password": pw, "team_code": tcode})
    if not e.step("register member", st == 201, f"HTTP {st}"):
        return done(pf)
    uid_b = ub["qualified_id"]["id"] if "qualified_id" in ub else ub["id"]
    st, tok_b = login(api, P, member, pw)
    e.step("member login", st == 200 and tok_b, f"HTTP {st}")

    def add_client(tok):
        pk = lambda i: {"id": i, "key": base64.b64encode(prekey_bundle(i)).decode()}  # noqa: E731
        return api.json("POST", "nginz-https", f"{P}/clients",
                        {"type": "permanent", "class": "desktop", "password": pw, "label": "persist-test",
                         "prekeys": [pk(i) for i in range(1, 6)], "lastkey": pk(65535)}, token=tok)

    st, _, ca = add_client(tok_a)
    e.step("owner registers client", st == 201, f"HTTP {st}")
    st, _, cb = add_client(tok_b)
    e.step("member registers client", st == 201, f"HTTP {st}")
    if not (isinstance(ca, dict) and isinstance(cb, dict) and "id" in ca and "id" in cb):
        return done(pf)

    st, _, conv = api.json("POST", "nginz-https", f"{P}/conversations",
                           {"qualified_users": [{"id": uid_b, "domain": e.DOMAIN}], "name": f"persist-{run}",
                            "team": {"teamid": tid, "managed": False}, "access": ["invite", "code"],
                            "access_role": ["team_member", "non_team_member", "guest", "service"],
                            "conversation_role": "wire_member"}, token=tok_a)
    if not e.step("create conversation", st in (200, 201), f"HTTP {st}"):
        return done(pf)
    cid = conv["qualified_id"]["id"]
    st, payload, mr = send_message(api, P, tok_a, cid, ca["id"], uid_b, cb["id"], f"before-restart-{run}", run)
    e.step("owner sends OTR message", st == 201, f"HTTP {st} {mr if st != 201 else ''}")
    ok, _ = find_message(api, P, tok_b, cb["id"], payload)
    e.step("member sees the message in notifications", ok)

    blob = os.urandom(512 * 1024)
    meta = json.dumps({"public": False, "retention": "persistent"}).encode()
    bnd = "persist" + run.replace("-", "")
    body = (f"--{bnd}\r\nContent-Type: application/json; charset=utf-8\r\nContent-Length: {len(meta)}\r\n\r\n").encode() + meta + \
           (f"\r\n--{bnd}\r\nContent-Type: application/octet-stream\r\nContent-Length: {len(blob)}\r\n"
            f"Content-MD5: {base64.b64encode(hashlib.md5(blob).digest()).decode()}\r\n\r\n").encode() + blob + f"\r\n--{bnd}--\r\n".encode()
    st, _, asset = api.json("POST", "nginz-https", f"{P}/assets", raw=body, ctype=f"multipart/mixed; boundary={bnd}", token=tok_a)
    if not e.step("upload 512 KiB asset (retention persistent)", st == 201, f"HTTP {st}"):
        return done(pf)
    data, why = download_asset(api, P, tok_a, asset.get("domain", e.DOMAIN), asset["key"])
    e.step("asset downloads before restart", data == blob, why)
    found = search(api, P, tok_a, member_name, uid_b)
    if not found:
        print("WARN  member not found by search before restart (ES check skipped in verify)")

    state = {"run": run, "password": pw, "owner": owner, "member": member, "member_name": member_name,
             "tid": tid, "uid_a": uid_a, "uid_b": uid_b, "client_a": ca["id"], "client_b": cb["id"],
             "cid": cid, "payload": payload, "asset_key": asset["key"], "asset_domain": asset.get("domain", e.DOMAIN),
             "asset_sha256": hashlib.sha256(blob).hexdigest(), "search_found": found, "seeded_at": time.time()}
    os.makedirs(os.path.dirname(args.state), exist_ok=True)
    fd = os.open(args.state, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(state, f, indent=1)
    print(f"state saved to {args.state} (run {run})")
    return done(pf)


def verify(args):
    with open(args.state) as f:
        s = json.load(f)
    print(f"verifying run {s['run']} seeded {time.strftime('%F %T', time.localtime(s['seeded_at']))}")
    api = e.Api(False)
    P = api_version(api)
    if not P:
        return done(None)
    st, tok_a = login(api, P, s["owner"], s["password"])
    if not e.step("owner logs in with the pre-restart password (brig)", st == 200 and tok_a, f"HTTP {st}"):
        return done(None)
    st, tok_b = login(api, P, s["member"], s["password"])
    if not e.step("member logs in with the pre-restart password (brig)", st == 200 and tok_b, f"HTTP {st}"):
        return done(None)
    st, _, me = api.json("GET", "nginz-https", f"{P}/self", token=tok_a)
    e.step("owner still in the same team", st == 200 and me.get("team") == s["tid"], f"team={me.get('team') if isinstance(me, dict) else st}")
    st, _, c = api.json("GET", "nginz-https", f"{P}/clients/{s['client_b']}", token=tok_b)
    e.step("member's client still registered (brig)", st == 200, f"HTTP {st}")
    st, _, conv = api.json("GET", "nginz-https", f"{P}/conversations/{e.DOMAIN}/{s['cid']}", token=tok_a)
    e.step("conversation still exists (galley)", st == 200 and isinstance(conv, dict) and conv.get("name") == f"persist-{s['run']}", f"HTTP {st}")
    st, _, tm = api.json("GET", "nginz-https", f"{P}/teams/{s['tid']}/members", token=tok_a)
    ids = [m.get("user") for m in (tm.get("members", []) if isinstance(tm, dict) else [])]
    e.step("member still in team (galley)", s["uid_b"] in ids, f"HTTP {st} members={len(ids)}")
    ok, st = find_message(api, P, tok_b, s["client_b"], s["payload"], tries=3)
    e.step("pre-restart message still in member's notifications (gundeck)", ok, f"HTTP {st}")
    try:
        data, why = download_asset(api, P, tok_a, s["asset_domain"], s["asset_key"])
        e.step("pre-restart asset downloads, same sha256 (cargohold + minio)",
               data is not None and hashlib.sha256(data).hexdigest() == s["asset_sha256"], why)
    except Exception as ex:  # noqa: BLE001
        e.step("pre-restart asset downloads (cargohold + minio)", False, str(ex))
    if s.get("search_found"):
        e.step("member still found by name search (elasticsearch)", search(api, P, tok_a, s["member_name"], s["uid_b"]))
    else:
        print("SKIP  search check (seed could not find the member either)")
    first = e.ws_handshake(api, tok_b)
    e.step("websocket /await via nginz-ssl", " 101 " in first + " ", first)
    st, payload, mr = send_message(api, P, tok_a, s["cid"], s["client_a"], s["uid_b"], s["client_b"],
                                   f"after-restart-{s['run']}", s["run"])
    e.step("new message in the old conversation after restart", st == 201, f"HTTP {st} {mr if st != 201 else ''}")
    ok, _ = find_message(api, P, tok_b, s["client_b"], payload)
    e.step("member receives the new message", ok)
    return done(None)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("mode", choices=["seed", "verify"])
    ap.add_argument("--state", default=DEFAULT_STATE)
    a = ap.parse_args()
    seed(a) if a.mode == "seed" else verify(a)
