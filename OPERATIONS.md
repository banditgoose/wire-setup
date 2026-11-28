# Operations

Run all commands as `WIRE_USER` from the repo, unless marked `sudo`.

## Health checks

```sh
checks/run-all.sh                    # host tailscale k8s wire persistence calls, ~3 min, harmless
checks/run-all.sh wire               # one layer
checks/persist-test.sh               # DISRUPTIVE: seed data, restart the cluster, verify (5-15 min down)
```
No check needs root or calls `sudo`. A layer that could test nothing exits 3 and shows as `SKIP`,
never as `PASS`.

The two tests that log in to Wire (`wire_e2e.py` in the `wire` layer, `calls_probe.py` in `calls`)
keep one team owner and one member, `e2e-…@example.com` in a team named `E2E Team …`. They are
registered on the first run; the credentials are in `~/.local/state/wire-monitor/e2e-accounts.json`
(mode 600). Wire never removes a user row, it only marks it deleted, so registering new users on
every run would grow the user table for ever. Every later run logs in as those two and deletes what
it created (sessions, clients, the conversation, the asset), also after a failure, Ctrl-C or SIGTERM.
Leave the two accounts and their team alone. If they are gone (restore, wipe), the next run
registers a new pair.
- `SKIP_E2E=1 checks/run-all.sh` leaves both tests out: nothing logs in to Wire.
- `python3 -I checks/wire_e2e.py --fresh` also tests activation, registration and invitation with a
  throwaway owner, team and member, then deletes the team. That leaves two deleted rows per run: run
  it by hand after an upgrade, never from cron.

`check-tailscale.sh` checks the certificates clients really get: each name must be in the node's
`CertDomains`, and a TLS handshake (`openssl s_client`) must return a certificate that is valid for
the name for at least 14 more days (`CERT_MIN_DAYS`). It connects to the Service's own tailnet
address; if the VM can't reach that address, the check is a WARN, and `TLS_ADDR` in `site.env` names
another address to use. With `HS_URL` set (headscale, see `headscale/README.md`) the Tailscale
Services checks are left out and `TLS_ADDR` is required.

Apart from that handshake the VM doesn't use its own Tailscale Service addresses: the checks go
through the ingress with the public Host headers. To test the real names end to end, run
`python3 -I checks/wire_e2e.py --public` from another tailnet device that has this repo and `site.env`.
Copy `e2e-accounts.json` to the same path there first, so it logs in as the same two accounts.
Without it the run has to register a new pair, which needs brig's internal API (`--brig <url>`).

## Monitoring

Optional. `bin/install-monitor.sh` (as `WIRE_USER`, no root) writes `~/.config/wire-monitor/ntfy.env`
and adds three lines to the user crontab; the previous crontab is saved in `logs/`. Alerts go to an
[ntfy](https://ntfy.sh) topic: install the ntfy app and subscribe to the topic
(`grep NTFY_TOPIC ~/.config/wire-monitor/ntfy.env`).

| Schedule | Mode | What runs |
|---|---|---|
| every 15 min | `light` | disk, memory, swap, backup age and archives, pod health. One `kubectl` call, a second or two |
| hourly, minute 7 | `full` | check layers `host tailscale k8s wire calls` with `SKIP_E2E=1` |
| daily, 04:15 | `e2e` | check layers `wire calls persistence` with the two Wire logins and the TURN probe |

The end-to-end test and the TURN probe run once a day, not hourly: the hourly run must never log in
to Wire or leave anything in it. Change the layers with `MONITOR_FULL_LAYERS` / `MONITOR_E2E_LAYERS`
in the cron line (on headscale, drop `tailscale` until `TLS_ADDR` is set).

A key fails when:

| Key | Fails when | Override |
|---|---|---|
| `disk` | free space on `/` is below 15 % | `DISK_MIN_FREE_PCT` |
| `mem` | MemAvailable is below 500 MB | `MEM_MIN_AVAIL_MB` |
| `swap` | more than 75 % of swap is used (no swap passes) | `SWAP_MAX_USED_PCT` |
| `backup` | the newest completed backup in `BACKUP_DIR` is older than 26 h, there is none, or one of `cassandra-snapshot.tgz`, `postgres.dump`, `s3-export.tgz` is missing or empty | `BACKUP_MAX_AGE_H` |
| `pods` | `kubectl` fails, there are no pods, a container is in CrashLoopBackOff, one was OOM-killed in the last 30 min, or containers restarted since the previous run: 5 in total or 3 on one container | `OOM_WINDOW_MIN`, `POD_MAX_RESTART_DELTA`, `POD_MAX_RESTART_SINGLE` |
| `layer:NAME` | that check layer exits non-zero in the hourly run | |
| `daily:NAME` | that check layer exits non-zero in the daily run | |
| `bridge`, `sync` | only if a Telegram bridge (repo `wire-bridges`) or a directory sync job is installed on the VM and it is down or logging errors. Both pass as "not installed" otherwise | |

The value at the threshold passes (exactly 15 % free is fine).

- **Alerts on change only.** One message when a key goes from PASS to FAIL, one when it recovers, and
  a reminder after 24 h of failing. One message per run covers every change. If the message can't be
  delivered, nothing is recorded and the next run tries again.
- **Messages carry no details.** An ntfy topic on ntfy.sh is public to anyone who knows its name, so a
  message holds only key names, fixed wording and numbers: no domain, address, host, pod or user name
  and no check output. The details are on the VM: `logs/monitor.log` (every run),
  `logs/monitor-last-MODE.log` (output of the last hourly or daily run) and
  `logs/monitor-last-fail-MODE.log` (output of the last run that had a failing layer; a later good run
  doesn't overwrite it).
- **The topic is a secret**: 40 random characters, in a mode 600 file outside the repo, never printed
  by the scripts. Rotate it if it was ever shown or pasted somewhere: edit `NTFY_TOPIC` (keep it 32+
  random characters) and subscribe to the new one. For your own ntfy server set `NTFY_URL`, and
  `NTFY_TOKEN` if it needs one.
- **Maintenance:** `touch ~/.local/state/wire-monitor/maintenance` pauses checks and alerts, for
  example during an upgrade. Remove the file when done. A flag older than 6 h is ignored, so a
  forgotten one can't mute the monitor for good.
- **Blind spot:** if the VM or cron is down, nothing runs and nothing is sent. Silence doesn't mean
  healthy. There is no heartbeat message. `checks/monitor.sh --check-install` fails when the last run
  is older than 20 min, but someone has to run it.

`checks/monitor.sh --check-install` checks the cron lines, `ntfy.env` and that the monitor ran lately.
`checks/monitor.sh --selftest` tests the alert logic with temp files only; run it after changing
`checks/monitor_state.py`. The monitor only reads and measures. It never changes the cluster.
To remove it, delete the `wire-monitor` lines from the crontab (`crontab -e`).

## Running without passwordless sudo

Nothing here needs a `NOPASSWD` sudoers rule, and you shouldn't keep one for `WIRE_USER` or for an
automation account. Check with `sudo -n -k true`: it must fail.

- **Root steps are run by a person, with a password.** These are the `sudo bin/install-*.sh` and
  `sudo bin/serve-wire.sh` steps from DEPLOY.md, `sudo service wire-cluster|wire-calls stop|start`,
  and apt upgrades. Run them in a terminal as an admin.
- **Everything recurring runs as `WIRE_USER` without root:** the checks, the monitor, backups, the
  restore, deploys and upgrades (`bin/deploy-wire.sh`, `bin/upgrade-wire.sh`). They need group `docker`
  and the kubeconfig, nothing else.
- **Group `docker` is root-equivalent** (a container can mount `/`). `WIRE_USER` has to be in it for
  minikube's docker driver. Treat that account like root: no shared password, no extra services
  running as it.
- **Checks read no root-only file.** The coturn config `/etc/wire-calls/turnserver.conf` stays
  `root:65534 0640`. That brig and coturn share the TURN secret is proven by `calls_probe.py`, which
  allocates a relay with credentials brig issued. Certificates are checked with a TLS handshake.
- **The init log is world-readable.** `/var/log/wire-cluster.log` is 0644 (the init script sets
  `umask 022`). After pulling this change, run `sudo bin/install-boot.sh` once to install the new
  init script.
- `checks/persist-test.sh` restarts the cluster through the init script, so it asks for your sudo
  password once. It refuses to start without a terminal, before it seeds any data.
  `checks/persist-test.sh --via minikube` does the same test without root.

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
T=<team id>     # from that list (the checks' own "E2E Team ..." is in it too; leave that one alone)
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

## Host firewall (optional)

`lib/hostfw/` filters host INPUT with its own nft table `inet hostfw` (policy drop; accepts loopback,
established, ICMP, all of `tailscale0`, UDP 41641, the docker/minikube bridges, TCP 22 everywhere and
DHCP). It never runs `flush ruleset`, so Docker's and tailscaled's tables are untouched; FORWARD and
OUTPUT are not hooked. Boot persistence is SysV (`/etc/init.d/hostfw` in rcS, state in
`/run/hostfw.state`). Apply with an automatic revert, check from a new session, then confirm:
```sh
sudo lib/hostfw/hostfw-apply.sh apply 300   # loads now; deleted again after 300 s unless confirmed
# from a NEW session: ssh over LAN and tailnet, open the web app, run checks/run-all.sh
sudo lib/hostfw/hostfw-apply.sh confirm     # installs /etc/nftables.conf + /etc/init.d/hostfw
sudo lib/hostfw/hostfw-apply.sh revert      # or: uninstall (also removes the init script)
```
The before-state (ruleset, iptables-save, listeners) is saved in `/var/backups/hostfw/<time>/`. Never
replace this with a stock `/etc/nftables.conf` (its `flush ruleset` wipes Docker's and Tailscale's
rules). Locked out: from the VM console, `nft delete table inet hostfw`.

## Boot and shutdown

`/etc/init.d/wire-cluster` (log `/var/log/wire-cluster.log`):
- **start:** `minikube start`, then `lib/wire-after-boot.sh`. That waits for the datastores and
  checks that the schema exists (re-running migrations only if it's missing). Then it restarts the
  Wire services in order, **nginz last**, because nginz caches backend addresses at startup. Wire is
  usable about 5–10 min after boot; the log ends with `done`.
  If Cassandra isn't Ready after 15 min, or is Ready but doesn't answer CQL for 5 min, the script
  stops with an `ERROR` line and does nothing else: it can't tell a missing schema from a broken
  Cassandra, and it must not run migrations against a broken one. The same if nginz doesn't come
  back. Fix the cause, then run `lib/wire-after-boot.sh` again as `WIRE_USER`.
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

The script fails, and leaves no backup folder, if the Cassandra snapshot holds no sstable, if the
PostgreSQL dump is empty or not a `pg_dump` archive, or if an archive can't be read. A failed RabbitMQ
export is only a warning (noted in `MANIFEST.txt`); the restore doesn't use it. `MANIFEST.txt` lists
a sha256 for every file, which the restore verifies.

Schedule it (`crontab -e` as WIRE_USER):
```
30 3 * * * /home/wire/wire-tailnet/bin/wire-backup.sh >> /home/wire/wire-backup.log 2>&1
```
`BACKUP_DIR` is on the same disk by default. Copy it elsewhere and encrypt it. Built-in option (off by
default): set `WIRE_BACKUP_OFFSITE` (an rsync target, e.g. `user@host:/srv/wire-offsite`) and
`WIRE_BACKUP_GPG_RECIPIENT` (a public key in WIRE_USER's gpg keyring) in `site.env`; each new backup is
then pushed as `<name>.tar.gpg`. It refuses to send anything unencrypted; a failed copy exits 4 and
writes `FAILED` to `BACKUP_DIR/.offsite-status` (the local backup is complete either way). Without
credentials on the VM: let an offsite host pull `BACKUP_DIR` (borg/borgmatic or rsync over ssh).

## Restore

- **Into the running system** (bad data, mistaken deletes): `bin/wire-restore.sh BACKUP_DIR/<stamp> --yes`.
  This replaces Cassandra, PostgreSQL and MinIO contents and rebuilds the search index; 10–20 min down.
  **Never run as a drill** against the live system. It has only been tested in parts.
  - Before it touches anything it verifies the checksums and that every archive it needs is there,
    non-empty and readable. If that fails, nothing was changed.
  - After that, any failure stops it with a non-zero exit and **leaves Wire scaled to 0**, so
    half-restored data is never served. That includes a single Cassandra table that fails to import
    and a search index that can't be deleted. Fix the cause and run it again: every step starts from
    scratch.
  - Take a fresh `bin/wire-backup.sh --label before-restore` first if the current data is worth
    anything: a restore can only be undone from another backup.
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
`--reset-values` (Ansible's helm module, used by `bin/deploy-wire.sh`, does that by default, and
`lib/wire-after-boot.sh` passes it when it has to re-run the migrations).

**Re-running with the same release:** Ansible's helm module skips a release whose chart and values
didn't change. So `bin/deploy-wire.sh` on an unchanged deployment upgrades nothing and re-runs no
migration hook. To force wire-server through its hooks again (for example to rehearse an upgrade):
```sh
helm --kube-context k8s-wire upgrade wire-server WIRE_DATA/deploy/charts/wire-server --reset-values \
  -f WIRE_DATA/deploy/values/wire-server/values.yaml -f WIRE_DATA/deploy/values/wire-server/secrets.yaml \
  --wait --timeout 60m
```
then `lib/wire-after-boot.sh` for the ordered restart.

**Rollback.** One rule: `helm rollback` is fine for a stateless chart, never for wire-server once
its migrations ran.
- **Stateless charts** (webapp, account-pages, team-settings): `helm --kube-context k8s-wire history <chart>`,
  then `helm --kube-context k8s-wire rollback <chart> <revision>`. Tested on the reference VM
  (2026-11-26) with webapp, using plain helm commands: an upgrade with the same chart, then a
  rollback to the starting revision; the checks passed afterwards.
- **wire-server:** Cassandra migrations are forward-only. If they ran, don't roll back: restore the
  `before-upgrade` backup (Restore, above), `mv` the old charts back (`WIRE_DATA/deploy/charts.<old hash>`)
  and put the old pins in `site.env`. This path is documented but has not been exercised end to end.
- If the upgrade stopped before wire-server's migrations, `mv` the old charts back, restore the old
  pins and run `bin/deploy-wire.sh`.
- Calling images: `sudo bin/install-calls.sh uninstall`, set the previous `COTURN_IMAGE`/`SFTD_IMAGE`,
  install again.

Pause the monitor for the upgrade (Monitoring, maintenance flag) and remove the flag when you stop.

## Removing it

Remove the `wire-monitor` and backup lines from `WIRE_USER`'s crontab, then
`sudo bin/install-calls.sh uninstall`, `sudo service wire-cluster stop`,
`minikube delete -p <MK_PROFILE>` (**deletes all data**), `sudo tailscale serve reset`,
`sudo update-rc.d -f wire-cluster remove && sudo rm /etc/init.d/wire-cluster /etc/default/wire-tailnet`,
then delete `WIRE_DATA`.
