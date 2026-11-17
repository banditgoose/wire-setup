# Operations

Run all commands as `WIRE_USER` from the repo, unless marked `sudo`.

## Health checks

```sh
checks/run-all.sh                    # host tailscale k8s wire persistence calls, ~3 min, harmless
checks/run-all.sh wire               # one layer
checks/persist-test.sh               # DISRUPTIVE: seed data, restart the cluster, verify (5-15 min down)
```
`check-wire.sh` registers throwaway `@example.com` users each run. They are harmless but show up in
the team-less user list. The VM can't reach its own Tailscale Service addresses, so the checks
go through the ingress with the public Host headers. To test the real names, run
`python3 checks/wire_e2e.py --public --brig <url>` from another tailnet device.

## Users

- There is no outgoing email. When the app asks for a verification code: `bin/wire-code.sh user@example.org`.
  For a password reset: `bin/wire-code.sh --reset user@example.org`.
- Team owners invite people in team settings (`https://teams.<TS_DOMAIN>`). Invitation mails aren't
  sent either: get the join link with `bin/wire-invite-link.sh invitee@example.org` and pass it on.
  Opening it creates the account inside the team; the email code comes from `wire-code.sh`.
  The *Open Wire* button on the final page only launches the desktop app (`wire://`); without it a
  blank tab opens. Send people to `https://webapp.<TS_DOMAIN>` instead.
- Clients: browser `https://webapp.<TS_DOMAIN>`; desktop and Android via
  `https://nginz-https.<TS_DOMAIN>/deeplink.html`. Only tailnet members can connect.

## Boot and shutdown

`/etc/init.d/wire-cluster` (log `/var/log/wire-cluster.log`):
- **start:** `minikube start`, then `lib/wire-after-boot.sh`. That waits for the datastores and
  checks that the schema exists (re-running migrations only if it's missing). Then it restarts the
  Wire services in order, **nginz last**, because nginz caches backend addresses at startup. Wire is
  usable about 5–10 min after boot; the log ends with `done`.
- **stop:** flushes Cassandra and PostgreSQL (`lib/wire-before-stop.sh`), then `minikube stop`.

`/etc/init.d/wire-calls` (log `/var/log/wire-calls.log`) waits for the tailnet IP, then starts coturn (and sftd).

## Backups

```sh
bin/wire-backup.sh                       # ~2 min, Wire stays up; to BACKUP_DIR, keeps the newest 7
bin/wire-backup.sh --label before-upgrade   # labelled backups are never rotated away
```
Each backup holds a Cassandra snapshot and schema, a PostgreSQL dump, MinIO's files (all uploads),
RabbitMQ definitions, the Kubernetes DB secret, and `WIRE_DATA/deploy/values` **including all secrets**.
Elasticsearch isn't backed up; it is rebuilt from Cassandra.

Schedule it (`crontab -e` as WIRE_USER):
```
30 3 * * * /home/wire/wire-tailnet/bin/wire-backup.sh >> /home/wire/wire-backup.log 2>&1
```
`BACKUP_DIR` is on the same disk by default. Copy it elsewhere (rsync, restic, ...) and encrypt it.

## Restore

- **Into the running system** (bad data, mistaken deletes): `bin/wire-restore.sh BACKUP_DIR/<stamp> --yes`.
  This replaces Cassandra, PostgreSQL and MinIO contents and rebuilds the search index; 10–20 min down.
  **Never run as a drill** against the live system. It has only been tested in parts.
- **Total loss** (new VM or `minikube delete`): steps 1–5 of DEPLOY.md, then unpack the backup's
  `deploy-values.tgz` into `WIRE_DATA/deploy/` **before** `bin/deploy-wire.sh` (it then reuses those
  secrets instead of generating new ones), deploy, then run `bin/wire-restore.sh`.

## Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| Web app loads, but nothing arrives live; websocket 502 | nginz started before cannon and kept a stale address | `kubectl --context k8s-wire rollout restart deploy/nginz` (`lib/wire-after-boot.sh` does this) |
| Everyone gets HTTP 429 together | nginz rate-limits by the last X-Forwarded-For entry | already fixed: `compute-full-forwarded-for: false` in `lib/customize-values.py`. Don't change it |
| `deploy-wire.sh` times out on wire-server | database migrations are slow on this disk | re-run it; it continues |
| Pods stay Pending after an upgrade | 4 vCPU: CPU *requests* add up, rolling updates need headroom | lower requests in `lib/customize-values.py`, re-run deploy |
| Cassandra restarted by itself | health check (`nodetool`) timed out under heavy I/O | probes already relaxed (~5 min of slack); with persistent volumes no data is lost. Fix the disk (DEPLOY.md step 0) |
| Helm complains about `ServiceMonitor` | no Prometheus operator here | all serviceMonitors are disabled in `lib/customize-values.py`; re-run deploy |
| `https://<name>.<TS_DOMAIN>` times out **on the VM** | a Tailscale service host can't reach its own service addresses | test from another device |
| `docker: permission denied` | group `docker` not active in your session | log out and in |
| Calls connect but have no media | UDP blocked by the tailnet policy | grants in DEPLOY.md step 2; `checks/check-calls.sh` |
| Lost a verification code / no email | no mail by design | `bin/wire-code.sh` |
| Android app: "An error occurred" on the deeplink, or network errors even for normal sign-in, while Chrome works | Android *Private DNS* is on; with Tailscale up, apps that use the system resolver can't resolve anything (Chrome has its own resolver). The app sends 0 bytes | Settings → Network & internet → Private DNS → **Off** (Automatic is not enough), then retry. Check that no automation app turns it back on |

Logs: `kubectl --context k8s-wire logs deploy/brig` (also galley, nginz, cannon, ...), `docker logs wire-coturn`, the two `/var/log/wire-*.log`.

## Performance

The disk is the bottleneck, not CPU or RAM. If `checks/check-host.sh` warns about I/O wait, fix the
virtual disk settings (DEPLOY.md step 0) before anything else. Don't run heavy jobs (image loads,
large copies) while the cluster is starting or migrating.

## Changing settings

Edit `lib/customize-values.py` (or the generated files under `WIRE_DATA/deploy/values/`), then
`bin/deploy-wire.sh`. That re-applies every override and upgrades the charts, and is safe to re-run.
It never regenerates secrets unless you pass `--regen-values` **and** delete `secrets.yaml`. Don't:
new secrets lock Wire out of its existing data.

## Upgrading Wire (not yet tested)

1. `bin/wire-backup.sh --label before-upgrade`
2. Set the new `WIRE_ARTIFACT` and `WSD_COMMIT` in `site.env` (from wire-server-deploy's releases), then `bin/fetch-wire.sh`.
3. `mv WIRE_DATA/deploy/charts WIRE_DATA/deploy/charts.old && cp -a WIRE_DATA/artifact/charts WIRE_DATA/deploy/`
4. `bin/create-cluster.sh` (the cluster already exists, so it only loads the new images), then `bin/deploy-wire.sh`.
5. `checks/run-all.sh`. Read Wire's release notes first: some releases need manual migration steps.

## Removing it

`sudo bin/install-calls.sh uninstall`, `sudo service wire-cluster stop`,
`minikube delete -p <MK_PROFILE>` (**deletes all data**), `sudo tailscale serve reset`,
`sudo update-rc.d -f wire-cluster remove && sudo rm /etc/init.d/wire-cluster /etc/default/wire-tailnet`,
then delete `WIRE_DATA`.
