# wire-tailnet

Self-hosted [Wire](https://github.com/wireapp/wire-server) (end-to-end encrypted messaging, files,
calls) for a small group, on one VM, reachable **only over a Tailscale tailnet**. Nothing is
exposed to the internet: Tailscale provides the names, the TLS certificates and the access control.

It uses Wire's own single-node release (the "wiab-demo": Helm charts on a minikube cluster) and
replaces public DNS, Let's Encrypt and port forwarding with Tailscale Services. The scripts here
are the glue and the fixes that setup needed.

- **Install:** [DEPLOY.md](DEPLOY.md), 9 steps, about one working day (mostly waiting on downloads and the disk).
- **Run it:** [OPERATIONS.md](OPERATIONS.md) covers checks, monitoring, users, backups, restore, reboots, upgrades and troubleshooting.
- **Bridges** (optional, separate repo `wire-bridges`): for example a Telegram channel mirror that runs next to Wire.

## What you get

| Works | Doesn't |
|---|---|
| Web app, desktop app, Android app (custom backend via deeplink) | Email: no outgoing mail. Verification codes are read with `bin/wire-code.sh` |
| Teams, groups, messages, images, files | Mobile push notifications. Android can keep its own connection open instead; on iOS, messages and calls arrive only while Wire is open |
| 1:1 audio/video calls; group calls with `sftd` (step 9) | Federation, SSO/LDAP (Wire supports SAML SSO; not set up here), high availability |
| Data on persistent volumes; nightly backup script | Access from outside the tailnet (by design) |
| Channels (MLS), once enabled per team (OPERATIONS.md) | |

Tested on Devuan 6 (Debian 13 base, SysV init) on Proxmox, Wire 5.35.0 (upgraded from 5.34.0), Tailscale 1.104,
4 vCPU / 12 GB RAM / 100 GB disk. Debian 13 with systemd should work unchanged but hasn't been tested.

## How it fits together

```
 tailnet devices (browser, desktop, Android)
      │  HTTPS/WSS to 6 Tailscale Service names        │  calls: UDP/TCP 3478 + relay ports
      │  webapp.<tailnet>.ts.net, nginz-https..., ...   │  straight to the VM's tailnet IP
 ┌────▼─────────────────────── VM ─────────────────────▼────────────────────────┐
 │ tailscaled ── Serve: TLS ends here, plain HTTP on ──┐   coturn (+ sftd)       │
 │                                                     │   Docker, host network, │
 │ Docker                                              │   bound to TS_IP only   │
 │  └ minikube container (NODE_IP) ◄── NodePort 31772 ─┘                         │
 │     Kubernetes, one node:                                                     │
 │       ingress-nginx ─► webapp · team-settings · account-pages                 │
 │                    ─► nginz (API gateway) ─► brig galley gundeck cannon       │
 │                                              cargohold spar background-worker │
 │                    ─► MinIO (S3 for files)                                    │
 │       Cassandra · Elasticsearch · PostgreSQL · RabbitMQ · MinIO               │
 │         on persistent volumes ─► Docker volume ─► VM disk                     │
 │       Redis, fake SQS/SNS, demo SMTP: transient                               │
 │ init scripts: wire-cluster (start, ordered restart, clean stop), wire-calls   │
 └───────────────────────────────────────────────────────────────────────────────┘
```

Why the pieces are where they are:
- **Tailscale Services** give each Wire hostname its own tailnet address and certificate. Wire
  needs six hostnames under one domain, and it uses the tailnet's MagicDNS domain as its own.
- **minikube with the docker driver** brings its own systemd and containerd inside a container.
  That is what lets this run on a SysV host, and it's Wire's own single-node path.
- **Calls run outside the cluster.** Tailscale Services carry TCP only, the cluster container
  can't publish UDP ports after creation, and Wire's coturn chart refuses tailnet (100.64/10) addresses.

## Layout

```
site.env.example   all site settings (copy to site.env)
bin/               steps you run, in DEPLOY.md order, plus wire-code / wire-backup / wire-restore /
                   upgrade-wire / install-monitor
checks/            run-all.sh and one check per layer; wire_e2e.py is an API end-to-end test;
                   monitor.sh is the cron monitor (alerts through ntfy)
lib/               used by bin/ and the init scripts: value overrides, boot logic, init scripts, templates
headscale/         example policy section and notes for running the tailnet on headscale
```

Everything generated or secret lives outside the repo, in `WIRE_DATA`: the release charts,
the generated Helm values and **secrets**, and the Ansible venv. Back that directory up.
Wire's images and data live in docker (the minikube node's volume).
