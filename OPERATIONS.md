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
- Optional, so team admins can see invitation URLs themselves: put the team id in `INVITE_URL_TEAMS`
  (site.env), run `bin/deploy-wire.sh`, then enable the team feature with the commands from
  [Team features](#team-features-channels): `curl -sX PUT $G/exposeInvitationURLsToTeamAdmin/unlocked` and
  `curl -sX PATCH $G/exposeInvitationURLsToTeamAdmin -H "$J" -d '{"status":"enabled"}'`.
  Team settings 4.23.2 (Wire 5.34) showed no link even then; 4.24.1 (Wire 5.35) is unverified.
- Clients: browser `https://webapp.<TS_DOMAIN>`; desktop and Android via
  `https://nginz-https.<TS_DOMAIN>/deeplink.html`. Only tailnet members can connect.

## Team features (channels)

Channels are off on the server by default and need MLS. The web app flags (`FEATURE_ENABLE_CHANNELS`,
`FEATURE_ENABLE_CHANNELS_HISTORY_SHARING`) are already set by `lib/customize-values.py`; the team
features are switched per team through galley's internal API (stored in Cassandra, so they survive
upgrades). Done by hand on the reference VM; the commands below are that, generalized:
```sh
kubectl --context k8s-wire exec cassandra-ephemeral-0 -- cqlsh -e 'SELECT team, name FROM galley.team'
T=<team id>     # from that list (check-wire.sh's throwaway "E2E Team ..." entries are in it too)
kubectl --context k8s-wire port-forward svc/galley 18080:8080 >/dev/null & sleep 2
G=http://127.0.0.1:18080/i/teams/$T/features; J='Content-Type: application/json'
curl -s $G/mls; echo; curl -s $G/channels; echo                     # current state
curl -sX PUT $G/mls/unlocked; curl -sX PUT $G/channels/unlocked
curl -sX PATCH $G/mls -H "$J" -d '{"status":"enabled","config":{"protocolToggleUsers":[],
  "defaultProtocol":"mls","supportedProtocols":["proteus","mls"],"allowedCipherSuites":[2],"defaultCipherSuite":2}}'
curl -sX PATCH $G/channels -H "$J" -d '{"status":"enabled","config":
  {"allowed_to_create_channels":"team-members","allowed_to_open_channels":"team-members"}}'
kill %1
```
New conversations then default to MLS; existing (Proteus) ones stay as they are. Channel history
sharing only covers messages sent after an admin enables it for a channel. Don't enable
`preventAdminlessGroups`: Wire's 5.35 release notes say it has known bugs.
SSO (SAML) works with Wire 5.35 but isn't set up by this repo (needs an IdP, `FEATURE_ENABLE_SSO` for
the web app, the team feature `sso` and an IdP registered with spar).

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
| `reaper` pod crashloops: `set: Illegal option -o pipefail` | values pin bitnamilegacy/kubectl (Wire 5.35 bundle template) | `lib/customize-values.py` replaces reaper's values with `{}`; re-run `bin/deploy-wire.sh` (a manual `helm upgrade` needs `--reset-values`) |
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
For a single chart by hand: `helm --kube-context k8s-wire upgrade <chart> WIRE_DATA/deploy/charts/<chart>
--reset-values -f WIRE_DATA/deploy/values/<chart>/values.yaml` (plus `-f .../secrets.yaml` if it has one).

## Upgrading Wire

Tested once, 5.34.0 → 5.35.0 on the reference VM (2026-11-17), with the equivalent of these scripts
(not with these scripts themselves). Loading the new images ran while Wire kept working; the switch
itself (charts, migrations, ordered restart) took 4 min, and every check passed afterwards. Upgrade one
release at a time, only to a release that has its own wiab-demo bundle.

1. **Read the release notes** of wire-server (CHANGELOG) and wire-server-deploy for every version in
   between: some releases need manual steps or new values.
2. **Find the pins.** The bundle hash is `artifact_hash` in wire-server-deploy's
   `ansible/inventory/demo/host.yml` on the release branch (e.g. `release-5.35`); `WSD_COMMIT` is that
   branch's commit. Put both in `site.env` (`WIRE_ARTIFACT=wire-server-deploy-static-demo-<hash>`), and
   the bundle's coturn/sftd tags (`WIRE_DATA/artifact/versions/containers_helm_images.json` after step 4)
   in `COTURN_IMAGE`/`SFTD_IMAGE`.
3. `bin/wire-backup.sh --label before-upgrade`. Cassandra migrations are forward-only: going back
   later means restoring this backup.
4. `bin/fetch-wire.sh`: streams the new bundle; loads only images the node doesn't have yet. Wire stays up.
   The previous bundle's values templates are kept in `WIRE_DATA/artifact.prev`.
5. `bin/upgrade-wire.sh`: refuses to go on if the values templates changed between the two bundles
   (merge what applies into `WIRE_DATA/deploy/values`, then `--templates-checked`); swaps in the new
   charts (old ones kept as `WIRE_DATA/deploy/charts.<old hash>`), keeps values and secrets, then runs
   `bin/deploy-wire.sh`. Downtime: the migrations, minutes to an hour on a slow disk.
6. `sudo bin/install-calls.sh coturn` (or `sftd` if you run group calls): restarts calls on the new images.
7. `checks/run-all.sh`, then a message, a file and a call from two devices.

Things that bit the 5.35 upgrade and are now handled in `lib/customize-values.py`:
- **reaper crashloop** `set: Illegal option -o pipefail`: the bundle's values template pins an old kubectl
  image. The values are replaced with `{}` (chart default `alpine/kubectl`, pulled from Docker Hub).
- The web app image no longer needs pinning: 5.35 ships `2026-09-07.1`, which fixed incoming video in
  browser group calls.

**Manual `helm upgrade`:** when the values you pass are empty (like reaper's `{}`), `helm upgrade`
silently reuses the release's previous values, here the broken image pin. Always pass
`--reset-values` (Ansible's helm module, used by `bin/deploy-wire.sh`, does that by default).

**Rollback** (if the new release misbehaves before you've used it): `helm --kube-context k8s-wire rollback <release>`
per chart, `mv` the old charts back, old pins in `site.env`; if wire-server's migrations ran, restore the
`before-upgrade` backup (Restore, above).

## Removing it

`sudo bin/install-calls.sh uninstall`, `sudo service wire-cluster stop`,
`minikube delete -p <MK_PROFILE>` (**deletes all data**), `sudo tailscale serve reset`,
`sudo update-rc.d -f wire-cluster remove && sudo rm /etc/init.d/wire-cluster /etc/default/wire-tailnet`,
then delete `WIRE_DATA`.
