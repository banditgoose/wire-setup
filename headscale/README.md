# Wire section of a headscale policy

## What this is

`policy.example.hujson` is the Wire part of a [headscale](https://github.com/juanfont/headscale)
tailnet policy: `tagOwners` for `tag:wire` and `tag:wire-probe`, grants whose only destination is
`tag:wire`, and `tests`. It holds placeholders only (`<ADMIN_USER>@`, `<PROBE_USER>@`). Keep the
copy with your real identities private.

The rest of this repo (DEPLOY.md) is written for Tailscale's own service, where each Wire hostname
is a Tailscale Service with its own address and certificate. Headscale has no Tailscale Services:
every Wire hostname resolves to the one Wire node, and you terminate TLS for the six names
yourself. This repo doesn't set that up. What it does carry for headscale is this policy section,
its lint, and a headscale mode in the checks (`HS_URL` and `TLS_ADDR` in `site.env`).

Why per port: with one node and no `svc:` addresses, access is scoped per port on `tag:wire`.
All members get the Wire ports and nothing else. ssh (22) and one admin-only tool port (1994 in
the example; replace or drop it) go to the admin identity only. `tag:wire-probe` has no grant at
all, so a node carrying it must reach nothing.

This file is a section, not a policy. Do not apply it on its own: headscale loads one policy, and
a policy holding only Wire grants denies everything else, which can cut off your other devices.

Lint it any time, from the repo root:

```sh
python3 -I checks/policy_lint.py --public headscale/policy.example.hujson   # the example: placeholders only
python3 -I checks/policy_lint.py my-policy.hujson             # your copy: WARN while placeholders remain
python3 -I checks/policy_lint.py --applied my-policy.hujson   # once real names are filled in
python3 -I checks/policy_lint.py --selftest
```

The lint expects the ports of the example. If yours differ, set `POLICY_MEMBER_PORTS`,
`POLICY_ADMIN_PORTS` or `WIRE_TAG` (see the top of `checks/policy_lint.py`).

## Before applying

- headscale server running, v0.29 or later (upgrade one minor version at a time).
- The Wire node is enrolled and carries `tag:wire`.
- `site.env` has `TS_DOMAIN`, `TS_IP`, `HS_URL` and `TLS_ADDR` for your headscale tailnet.
- Copy the example, replace `<ADMIN_USER>@` with your own headscale user and `<PROBE_USER>@` with
  a dedicated non-admin user. The TLS port in the grant (443) must be the port your TLS
  terminator listens on.
- The grants were written for headscale 0.29 and have not been proven against a live headscale
  from this repo. Treat the first apply as a test: keep the rollback below at hand.

## Apply

1. Save the current policy first: `headscale policy get > policy.prev.hujson` on the server (or
   copy the policy file it loads). Keep `policy.prev.hujson` until the new policy is proven.
2. Merge the Wire section into the full tailnet policy. Never apply the section alone.
3. Run `headscale policy check` with the merged file (confirm the file flag with
   `headscale policy check --help`). If it rejects the `tests` block, drop that block and rely on
   the probe.
4. `headscale policy set` with the merged file (or reload, if the policy is file-mode).
5. From your own device confirm that ssh to the Wire node still works.

## Rollback

Re-apply `policy.prev.hujson` with `headscale policy set` over the server's public SSH address,
not through the tailnet: a broken policy can cut the tailnet path to the server. Then re-check
ssh from your own device.

## Probe

A policy is only proven by trying it from identities that should and should not get through.
This repo has no script for that; by hand it takes two throwaway nodes.

Once: create a non-admin user for the probe (`headscale users create`). It must not be the
admin, or it would match the admin grant and reach port 22.

For each run, create two single-use ephemeral pre-auth keys with a short expiry (1 h): one for
the probe user and one with `--tags tag:wire-probe`. Confirm the flag spelling with
`headscale preauthkeys create --help` (`--user` takes an id in 0.29). Never leave such keys
lying around, and never schedule the probe.

Then, on any machine that can reach the headscale server, start one userspace node per key (its
own state directory and socket, so it doesn't touch an installed tailscaled):

```sh
d=$(mktemp -d)
tailscaled --tun=userspace-networking --state="$d/state" --socket="$d/sock" \
  --socks5-server=127.0.0.1:1055 &
tailscale --socket="$d/sock" up --login-server="$HS_URL" --auth-key="<key>" --hostname=wire-probe
# one TCP attempt per port through the node's SOCKS5 proxy; "connected" or "no connection"
for p in 443 3478 22 1994; do
  curl -s -o /dev/null -m 8 --socks5 127.0.0.1:1055 "http://$TS_IP:$p/"; rc=$?
  case $rc in 7|28|97) echo "$p no connection";; *) echo "$p connected (curl exit $rc)";; esac
done
tailscale --socket="$d/sock" logout; kill %1; rm -rf "$d"
```

Expected:

| Node | tcp/443 | tcp/3478 | tcp/22 | tcp/1994 |
|---|---|---|---|---|
| probe user (granted, the positive control) | connected | connected | no connection | no connection |
| `tag:wire-probe` (denied) | no connection | no connection | no connection | no connection |

Run the granted node first. If it can't reach 443 and 3478, the probe setup or the grant is
broken, and "no connection" from the denied node proves nothing. The loop above is a sketch that
has not been run from this repo: check on the granted node that your curl reports a blocked port
with one of the exit codes it lists. UDP ports are not probed this
way; the lint and the headscale `tests` block cover them.

## Calling grants

Members get five entries on `tag:wire`: `tcp:443`, `tcp:3478`, `udp:3478`, `udp:61000-61099`
(coturn relay range, `TURN_MIN_PORT`-`TURN_MAX_PORT`) and `udp:32768-60999` (sftd media).
headscale takes one port or range per `ip` entry, so the combined calling grant from DEPLOY.md is
split. Only member to `tag:wire` is granted. If relayed calls fail in one direction on headscale,
a `tag:wire` to `autogroup:member` UDP grant may be needed; the example does not add it.
