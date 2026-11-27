#!/usr/bin/env python3
"""Calling probe (stdlib only).

1. Logs in as the persistent e2e team owner that wire_e2e.py keeps (registered on the very first
   run only; see "Accounts and cleanup" there) and fetches GET /calls/config/v2 from brig. The
   session is logged out again in teardown, so a run leaves nothing behind: no row in brig.user,
   no cookie. That makes the probe safe to run as often as you like.
2. Checks the TURN URIs (and, with --expect-sft, the SFT URL) that clients will receive.
3. Uses the credentials brig issued (Wire "zrest" username + HMAC-SHA512 password) for a real
   TURN Allocate against coturn over UDP and TCP, then checks:
   - the relayed address is the tailnet IP and inside the configured relay port range
   - CreatePermission for a tailnet peer (100.64/10) succeeds
   - CreatePermission for a non-tailnet peer is refused (403)
   and deletes the allocation again.
This proves brig and coturn share the secret and the peer policy works for tailnet clients.

Site values come from site.env (TS_IP, NODE_IP; the domain and the ingress URL via wire_e2e); the
environment overrides TS_IP. Optional, environment only: CALLS_TEST_PEER_IP (a peer coturn must
allow; default 100.64.0.1, first address of the CGNAT range every tailnet IP lies in; no packet
is sent to it) and CALLS_DENY_PEER_IP (a peer coturn must refuse; default NODE_IP, the cluster
node). Nothing site-specific is hardcoded here.

Usage: python3 -I calls_probe.py [--expect-sft] [--min-port 61000 --max-port 61099]
"""
import argparse
import hashlib
import hmac
import os
import socket
import struct
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import wire_e2e as w  # noqa: E402  (Api, Run, open_sessions, step, finish)

TS_IP = os.environ.get("TS_IP") or w.S["TS_IP"]
ALLOW_PEER = os.environ.get("CALLS_TEST_PEER_IP") or "100.64.0.1"
DENY_PEER = os.environ.get("CALLS_DENY_PEER_IP") or w.S["NODE_IP"]
MAGIC = 0x2112A442
A_USERNAME, A_MI, A_ERR, A_LIFETIME, A_PEER, A_REALM, A_NONCE, A_RELAYED, A_TRANSPORT = (
    0x0006, 0x0008, 0x0009, 0x000D, 0x0012, 0x0014, 0x0015, 0x0016, 0x0019)
ALLOCATE, REFRESH, CREATE_PERM = 0x0003, 0x0004, 0x0008


def attr(t, v):
    return struct.pack("!HH", t, len(v)) + v + b"\0" * ((4 - len(v) % 4) % 4)


def xor_addr(ip, port):
    x = struct.unpack("!I", socket.inet_aton(ip))[0] ^ MAGIC
    return struct.pack("!BBH", 0, 1, port ^ (MAGIC >> 16)) + struct.pack("!I", x)


def parse(msg):
    mtype, mlen = struct.unpack("!HH", msg[:4])
    attrs, i = {}, 20
    while i < 20 + mlen:
        t, ln = struct.unpack("!HH", msg[i:i + 4])
        attrs.setdefault(t, msg[i + 4:i + 4 + ln])
        i += 4 + ln + (4 - ln % 4) % 4
    return mtype, attrs


def build(mtype, attrs, key=None):
    tid = os.urandom(12)
    body = b"".join(attrs)
    if key is not None:  # MESSAGE-INTEGRITY over header(len incl. MI) + attrs
        hdr = struct.pack("!HHI", mtype, len(body) + 24, MAGIC) + tid
        body += attr(A_MI, hmac.new(key, hdr + body, hashlib.sha1).digest())
    return struct.pack("!HHI", mtype, len(body), MAGIC) + tid + body


class Turn:
    def __init__(self, host, port, tcp):
        self.tcp = tcp
        self.s = socket.socket(socket.AF_INET, socket.SOCK_STREAM if tcp else socket.SOCK_DGRAM)
        self.s.settimeout(5)
        self.s.connect((host, port))
        self.key = self.realm = self.nonce = self.user = None

    def rt(self, msg):
        for _ in range(3 if not self.tcp else 1):
            self.s.send(msg)
            try:
                if not self.tcp:
                    return parse(self.s.recv(2048))
                hdr = self._recvn(20)
                return parse(hdr + self._recvn(struct.unpack("!H", hdr[2:4])[0]))
            except socket.timeout:
                continue
        raise TimeoutError("no answer from TURN server")

    def _recvn(self, n):
        b = b""
        while len(b) < n:
            c = self.s.recv(n - len(b))
            if not c:
                raise ConnectionError("TURN TCP connection closed")
            b += c
        return b

    def auth_attrs(self):
        return [attr(A_USERNAME, self.user.encode()), attr(A_REALM, self.realm), attr(A_NONCE, self.nonce)]

    def request(self, mtype, attrs):
        """Authenticated request; refreshes the nonce once on 438 (stale nonce)."""
        for _ in range(2):
            t, a = self.rt(build(mtype, attrs + self.auth_attrs(), self.key))
            code = err_code(a)
            if code == 438 and A_NONCE in a:
                self.nonce = a[A_NONCE]
                continue
            return t, a, code
        return t, a, code

    def allocate(self, user, password):
        t, a = self.rt(build(ALLOCATE, [attr(A_TRANSPORT, b"\x11\0\0\0")]))
        if err_code(a) != 401 or A_REALM not in a:
            return None, f"expected 401 challenge, got type=0x{t:04x} err={err_code(a)}"
        self.user, self.realm, self.nonce = user, a[A_REALM], a[A_NONCE]
        self.key = hashlib.md5(f"{user}:{self.realm.decode()}:{password}".encode()).digest()
        t, a, code = self.request(ALLOCATE, [attr(A_TRANSPORT, b"\x11\0\0\0")])
        if t != 0x0103:
            return None, f"allocate failed: err={code} {a.get(A_ERR, b'')[4:].decode(errors='replace')}"
        v = a[A_RELAYED]
        port = struct.unpack("!H", v[2:4])[0] ^ (MAGIC >> 16)
        ip = socket.inet_ntoa(struct.pack("!I", struct.unpack("!I", v[4:8])[0] ^ MAGIC))
        return (ip, port), ""

    def permission(self, peer_ip):
        t, a, code = self.request(CREATE_PERM, [attr(A_PEER, xor_addr(peer_ip, 9))])
        return t == 0x0108, code

    def close(self):
        try:
            self.request(REFRESH, [attr(A_LIFETIME, struct.pack("!I", 0))])
        except Exception:  # noqa: BLE001
            pass
        self.s.close()


def err_code(a):
    v = a.get(A_ERR)
    return (v[2] & 7) * 100 + v[3] if v else None


def probe(run, a):
    step, api = w.step, run.api
    st, _, v = api.json("GET", "nginz-https", "/api-version")
    if not step("GET /api-version", st == 200 and isinstance(v, dict), f"HTTP {st}"):
        return
    P = f"/v{max(v['supported'])}"
    s = w.open_sessions(run, P, need_member=False)  # persistent owner; logout is queued for teardown
    if not s:
        return

    st, _, cfg = api.json("GET", "nginz-https", f"{P}/calls/config/v2", token=s.owner.token)
    if not step("GET /calls/config/v2", st == 200 and isinstance(cfg, dict), f"HTTP {st} {cfg if st != 200 else ''}"):
        return
    ice = cfg.get("ice_servers") or []
    urls = sorted(u for s in ice for u in s.get("urls", []))
    want = sorted([f"turn:{TS_IP}:3478", f"turn:{TS_IP}:3478?transport=tcp"])
    step("TURN URIs point at the tailnet IP", urls == want, f"got {urls}")
    sft = sorted(u for s in (cfg.get("sft_servers") or []) for u in s.get("urls", []))
    if a.expect_sft:
        step("sft_servers = sftd.<domain>", sft == [f"https://sftd.{w.DOMAIN}:443"], f"got {sft}")
    else:
        print(f"info  sft_servers={sft} (not checked; use --expect-sft for group calls)")

    for s in ice:
        user, cred = s.get("username"), s.get("credential")
        for u in s.get("urls", []):
            tcp = "transport=tcp" in u
            hostport = u.split(":", 1)[1].split("?")[0]
            host, port = hostport.rsplit(":", 1)
            tag = "TCP" if tcp else "UDP"
            t = None
            try:
                try:
                    t = Turn(host, int(port), tcp)
                    relayed, err = t.allocate(user, cred)
                except Exception as e:  # noqa: BLE001
                    step(f"TURN/{tag} allocate at {hostport}", False, repr(e))
                    continue
                if not step(f"TURN/{tag} allocate with brig credentials", relayed is not None, err):
                    continue
                rip, rport = relayed
                step(f"TURN/{tag} relay address {rip}:{rport} on tailnet IP, port in {a.min_port}-{a.max_port}",
                     rip == TS_IP and a.min_port <= rport <= a.max_port)
                ok, c = t.permission(ALLOW_PEER)
                step(f"TURN/{tag} permission for tailnet peer {ALLOW_PEER} allowed", ok, f"err={c}")
                ok, c = t.permission(DENY_PEER)
                step(f"TURN/{tag} permission for non-tailnet peer {DENY_PEER} refused (403)", (not ok) and c == 403, f"err={c}")
            finally:
                if t:
                    t.close()  # also releases the allocation


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--expect-sft", action="store_true", help="require sft_servers = https://sftd.<domain>:443")
    ap.add_argument("--min-port", type=int, default=61000)
    ap.add_argument("--max-port", type=int, default=61099)
    ap.add_argument("--brig", help="existing brig internal URL (default: start a port-forward, first run only)")
    a = ap.parse_args()
    w.teardown_on_sigterm()
    run = w.Run(w.Api(False), a.brig)
    try:
        probe(run, a)
    finally:
        run.teardown()
    w.finish(None)


if __name__ == "__main__":
    main()
