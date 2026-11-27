#!/usr/bin/env python3
"""Static lint for the headscale Wire policy section (HARD-02, plan 08-05).

Usage: python3 -I checks/policy_lint.py [--public|--applied] FILE
       python3 -I checks/policy_lint.py --selftest
Env:   POLICY_MEMBER_PORTS (default: tcp:443 tcp:3478 udp:3478 udp:61000-61099 udp:32768-60999)
       POLICY_ADMIN_PORTS  (default: tcp:22 tcp:1994)
       WIRE_TAG            (default: tag:wire)
Exit status 1 when any ERROR was printed.
"""
import json
import os
import re
import sys

DEFAULT_MEMBER = "tcp:443 tcp:3478 udp:3478 udp:61000-61099 udp:32768-60999"
DEFAULT_ADMIN = "tcp:22 tcp:1994"
PROBE_TAG = "tag:wire-probe"


def default_cfg():
    return {
        "member": os.environ.get("POLICY_MEMBER_PORTS", DEFAULT_MEMBER).split(),
        "admin": os.environ.get("POLICY_ADMIN_PORTS", DEFAULT_ADMIN).split(),
        "wire_tag": os.environ.get("WIRE_TAG", "tag:wire"),
    }


IP_RE = re.compile(r"^(tcp|udp):([0-9]+)(?:-([0-9]+))?$")
TEST_RE = re.compile(r"^tag:[A-Za-z0-9_-]+:[0-9]{1,5}$")
PLACEHOLDER_RE = re.compile(r"<[A-Z][A-Z0-9_]*>@?")
PLACEHOLDER_ID_RE = re.compile(r"^<[A-Z][A-Z0-9_]*>@$")
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
IPV4_RE = re.compile(r"\b[0-9]{1,3}(?:\.[0-9]{1,3}){3}\b")
IDENT_RE = re.compile(r"[^\s\"',\[\]{}:]*@[^\s\"',\[\]{}]*")
BAD_ENDPOINTS = ("*", "autogroup:danger-all")


def _strip_comments(text):
    return "\n".join(l for l in text.split("\n") if not l.lstrip().startswith("//"))


def _nonempty_list(v):
    return isinstance(v, list) and len(v) > 0 and all(isinstance(x, str) for x in v)


def _check_ip(entry):
    """Return an error detail for one grant ip entry, or None."""
    m = IP_RE.match(entry)
    if not m:
        return "%r is not proto:port or proto:lo-hi (tcp/udp, one range per entry, no commas, no bare *)" % entry
    lo = int(m.group(2))
    hi = int(m.group(3)) if m.group(3) else lo
    if not (1 <= lo <= 65535 and 1 <= hi <= 65535):
        return "%r has a port outside 1-65535" % entry
    if lo > hi:
        return "%r is a reversed range" % entry
    return None


def _is_user(ident):
    return "@" in ident and not ident.startswith("tag:") and not ident.startswith("autogroup:")


def lint(text, cfg, public=False, applied=False):
    """Return (errors, warnings) for policy text."""
    errs, warns = [], []
    body = _strip_comments(text)
    try:
        pol = json.loads(body)
    except ValueError as e:
        return ["ERROR parse: %s (comments only on their own lines, no trailing commas)" % e], []
    if not isinstance(pol, dict):
        return ["ERROR parse: top level must be an object"], []

    wire = cfg["wire_tag"]
    member_ports = set(cfg["member"])
    admin_ports = set(cfg["admin"])

    for k in pol:
        if k not in ("tagOwners", "grants", "tests"):
            errs.append("ERROR toplevel: unknown key %r (only tagOwners, grants, tests)" % k)

    owners = pol.get("tagOwners")
    if not isinstance(owners, dict):
        errs.append("ERROR tagOwners: missing or not an object")
        owners = {}
    for tag in (wire, PROBE_TAG):
        if not _nonempty_list(owners.get(tag)):
            errs.append("ERROR tagOwners: %s needs a non-empty owner list" % tag)

    grants = pol.get("grants")
    if not isinstance(grants, list) or not grants:
        errs.append("ERROR grants: missing or empty")
        grants = []

    member_union = set()
    admin_granted = set()
    for i, g in enumerate(grants):
        tag = "grants[%d]" % i
        if not isinstance(g, dict) or set(g) != {"src", "dst", "ip"}:
            errs.append("ERROR grant: %s must have exactly the keys src, dst, ip" % tag)
            continue
        if not all(_nonempty_list(g[k]) for k in ("src", "dst", "ip")):
            errs.append("ERROR grant: %s src, dst and ip must be non-empty string lists" % tag)
            continue
        if g["dst"] != [wire]:
            errs.append("ERROR dst: %s destination must be exactly [%s] (Wire section only, D-14), got %s" % (tag, wire, g["dst"]))
        for side in ("src", "dst"):
            for ent in g[side]:
                if ent in BAD_ENDPOINTS:
                    errs.append("ERROR wildcard: %s %s uses %s" % (tag, side, ent))
        if PROBE_TAG in g["src"] or PROBE_TAG in g["dst"]:
            errs.append("ERROR probe: %s references %s, which must have no grant (D-17)" % (tag, PROBE_TAG))
        valid_ip = []
        for ent in g["ip"]:
            bad = _check_ip(ent)
            if bad:
                errs.append("ERROR ip: %s %s" % (tag, bad))
            else:
                valid_ip.append(ent)
        if "autogroup:member" in g["src"]:
            if g["src"] != ["autogroup:member"]:
                errs.append("ERROR src: %s mixes autogroup:member with other sources %s" % (tag, g["src"]))
            member_union.update(valid_ip)
        else:
            for ent in g["src"]:
                if ent in BAD_ENDPOINTS or ent == PROBE_TAG:
                    continue  # already reported
                if not _is_user(ent):
                    errs.append("ERROR admin-src: %s source %r must be a user identity (no tag, no autogroup)" % (tag, ent))
            for ent in valid_ip:
                if ent not in member_ports and ent not in admin_ports:
                    errs.append("ERROR admin-port: %s grants %s, which is neither a member port nor an admin port" % (tag, ent))
                if ent in admin_ports and all(_is_user(s) for s in g["src"]):
                    admin_granted.add(ent)

    for ent in sorted(member_ports - member_union):
        errs.append("ERROR member-port: missing member grant %s (D-11)" % ent)
    for ent in sorted(member_union - member_ports):
        errs.append("ERROR member-port: members must not be granted %s (D-11, D-13)" % ent)
    for ent in sorted(admin_ports - admin_granted):
        errs.append("ERROR admin-port: %s is not granted to any user identity (D-13)" % ent)

    tests = pol.get("tests")
    if tests is not None:
        if not isinstance(tests, list):
            errs.append("ERROR tests: must be a list")
        else:
            for i, t in enumerate(tests):
                tag = "tests[%d]" % i
                if not isinstance(t, dict) or not isinstance(t.get("src"), str):
                    errs.append("ERROR tests: %s needs a string src" % tag)
                    continue
                for k in t:
                    if k not in ("src", "accept", "deny", "proto"):
                        errs.append("ERROR tests: %s unknown key %r" % (tag, k))
                if "proto" in t and t["proto"] not in ("tcp", "udp"):
                    errs.append("ERROR tests: %s proto must be tcp or udp" % tag)
                for k in ("accept", "deny"):
                    if k in t:
                        if not isinstance(t[k], list) or not all(isinstance(x, str) and TEST_RE.match(x) for x in t[k]):
                            errs.append("ERROR tests: %s %s entries must look like tag:NAME:PORT" % (tag, k))

    seen = []
    for m in PLACEHOLDER_RE.finditer(body):
        if m.group(0) not in seen:
            seen.append(m.group(0))
    for tok in seen:
        if applied:
            errs.append("ERROR placeholder: %s (not allowed with --applied)" % tok)
        else:
            warns.append("WARN placeholder: %s" % tok)

    if public:
        for m in EMAIL_RE.finditer(text):
            errs.append("ERROR public: email-like string %s" % m.group(0))
        for m in IPV4_RE.finditer(text):
            errs.append("ERROR public: IPv4 literal %s" % m.group(0))
        if "ts.net" in text:
            errs.append("ERROR public: ts.net name present")
        for m in IDENT_RE.finditer(text):
            tok = m.group(0)
            if not PLACEHOLDER_ID_RE.match(tok) and not EMAIL_RE.fullmatch(tok):
                errs.append("ERROR public: identity %s is not a <PLACEHOLDER>@ token" % tok)
        if not seen:
            errs.append("ERROR public: no placeholder present (example must use <...> tokens)")
    return errs, warns


# ---- selftest -------------------------------------------------------------

def _base():
    return {
        "tagOwners": {"tag:wire": ["<ADMIN_USER>@"], "tag:wire-probe": ["<ADMIN_USER>@"]},
        "grants": [
            {"src": ["autogroup:member"], "dst": ["tag:wire"], "ip": ["tcp:443"]},
            {"src": ["autogroup:member"], "dst": ["tag:wire"], "ip": ["tcp:3478"]},
            {"src": ["autogroup:member"], "dst": ["tag:wire"], "ip": ["udp:3478"]},
            {"src": ["autogroup:member"], "dst": ["tag:wire"], "ip": ["udp:61000-61099"]},
            {"src": ["autogroup:member"], "dst": ["tag:wire"], "ip": ["udp:32768-60999"]},
            {"src": ["<ADMIN_USER>@"], "dst": ["tag:wire"], "ip": ["tcp:22", "tcp:1994"]},
        ],
        "tests": [
            {"src": "<PROBE_USER>@", "accept": ["tag:wire:443"], "deny": ["tag:wire:22"]},
            {"src": "<PROBE_USER>@", "proto": "udp", "accept": ["tag:wire:3478"]},
        ],
    }


def _mut(fn):
    p = _base()
    fn(p)
    return json.dumps(p, indent=2)


def _real(p):
    """Replace placeholders by plain identities so --applied can pass."""
    s = json.dumps(p, indent=2)
    return s.replace("<ADMIN_USER>@", "admin@").replace("<PROBE_USER>@", "probe@")


def _cases():
    base = json.dumps(_base(), indent=2)
    pub_ok = "// public example header\n" + base
    return [
        # (name, text, kwargs, expect_error, substring that must appear in the output)
        ("valid policy has no errors", base, {}, False, ""),
        ("placeholders only warn by default", base, {}, False, "WARN placeholder: <ADMIN_USER>@"),
        ("star source is an error", _mut(lambda p: p["grants"].__setitem__(0, {"src": ["*"], "dst": ["tag:wire"], "ip": ["tcp:443"]})), {}, True, "ERROR"),
        ("danger-all source is an error", _mut(lambda p: p["grants"].__setitem__(0, {"src": ["autogroup:danger-all"], "dst": ["tag:wire"], "ip": ["tcp:443"]})), {}, True, "autogroup:danger-all"),
        ("member grant with tcp:22 is an error", _mut(lambda p: p["grants"][0]["ip"].append("tcp:22")), {}, True, "tcp:22"),
        ("member grant with extra udp:9999 is an error", _mut(lambda p: p["grants"].insert(0, {"src": ["autogroup:member"], "dst": ["tag:wire"], "ip": ["udp:9999"]})), {}, True, "udp:9999"),
        ("missing member tcp:443 is an error", _mut(lambda p: p["grants"].pop(0)), {}, True, "tcp:443"),
        ("comma ip entry is an error", _mut(lambda p: p["grants"][0].__setitem__("ip", ["tcp:80,443"])), {}, True, "tcp:80,443"),
        ("bare star ip entry is an error", _mut(lambda p: p["grants"][0].__setitem__("ip", ["*"])), {}, True, "ERROR ip"),
        ("port 0 is an error", _mut(lambda p: p["grants"][0]["ip"].append("tcp:0")), {}, True, "tcp:0"),
        ("port 70000 is an error", _mut(lambda p: p["grants"][0]["ip"].append("tcp:70000")), {}, True, "tcp:70000"),
        ("reversed range is an error", _mut(lambda p: p["grants"][0]["ip"].append("udp:2000-1000")), {}, True, "udp:2000-1000"),
        ("wire-probe as grant source is an error", _mut(lambda p: p["grants"].append({"src": ["tag:wire-probe"], "dst": ["tag:wire"], "ip": ["tcp:443"]})), {}, True, "tag:wire-probe"),
        ("missing tagOwners for wire-probe is an error", _mut(lambda p: p["tagOwners"].pop("tag:wire-probe")), {}, True, "tagOwners"),
        ("destination other than tag:wire is an error", _mut(lambda p: p["grants"][0].__setitem__("dst", ["tag:other"])), {}, True, "dst"),
        ("unknown top-level key is an error", _mut(lambda p: p.__setitem__("acls", [])), {}, True, "acls"),
        ("inline comment gives a parse error with hint", base.replace('"tcp:443"', '"tcp:443" // https'), {}, True, "comments only on their own lines"),
        ("tag as admin-port source is an error", _mut(lambda p: p["grants"].append({"src": ["tag:ops"], "dst": ["tag:wire"], "ip": ["tcp:22"]})), {}, True, "tag:ops"),
        ("admin port granted to nobody is an error", _mut(lambda p: p["grants"].pop()), {}, True, "tcp:1994"),
        ("malformed test entry is an error", _mut(lambda p: p["tests"][0].__setitem__("accept", ["wire:443"])), {}, True, "tests"),
        ("--applied with a placeholder is an error", base, {"applied": True}, True, "ERROR placeholder"),
        ("--applied without placeholders passes", _real(_base()), {"applied": True}, False, ""),
        ("--public accepts the placeholder example", pub_ok, {"public": True}, False, ""),
        ("--public rejects an email address", pub_ok.replace("<ADMIN_USER>@", "someone@example.org"), {"public": True}, True, "someone@example.org"),
        ("--public rejects a bare real identity", pub_ok.replace("<PROBE_USER>@", "alice@"), {"public": True}, True, "alice@"),
        ("--public rejects an IPv4 literal", "// node 10.1.2.3\n" + pub_ok, {"public": True}, True, "10.1.2.3"),
        ("--public rejects a ts.net name", "// host x.tail1234.ts.net\n" + pub_ok, {"public": True}, True, "ts.net"),
        ("--public needs at least one placeholder", _real(_base()), {"public": True}, True, "no placeholder present"),
    ]


def selftest():
    cfg = {"member": DEFAULT_MEMBER.split(), "admin": DEFAULT_ADMIN.split(), "wire_tag": "tag:wire"}
    passed = failed = 0
    for name, text, kw, expect_err, needle in _cases():
        errs, warns = lint(text, cfg, **kw)
        out = "\n".join(errs + warns)
        ok = (bool(errs) == expect_err) and (needle in out)
        if ok:
            passed += 1
            print("ok " + name)
        else:
            failed += 1
            print("FAIL " + name + " (errors=%d, want_error=%s, needle=%r)" % (len(errs), expect_err, needle))
    print("policy_lint selftest: %d passed, %d failed" % (passed, failed))
    return 0 if failed == 0 else 1


def main(argv):
    if argv == ["--selftest"]:
        return selftest()
    public = applied = False
    files = []
    for a in argv:
        if a == "--public":
            public = True
        elif a == "--applied":
            applied = True
        elif a.startswith("-"):
            print("usage: policy_lint.py [--public|--applied] FILE | --selftest", file=sys.stderr)
            return 2
        else:
            files.append(a)
    if len(files) != 1:
        print("usage: policy_lint.py [--public|--applied] FILE | --selftest", file=sys.stderr)
        return 2
    with open(files[0], encoding="utf-8") as fh:
        text = fh.read()
    errs, warns = lint(text, default_cfg(), public=public, applied=applied)
    for line in errs + warns:
        print(line)
    print("policy_lint: %s: %d errors, %d warnings" % (files[0], len(errs), len(warns)))
    return 1 if errs else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
