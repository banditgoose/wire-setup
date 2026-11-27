# Deploy

Nine steps from an empty VM to a checked, working Wire. Each step ends with a check, so don't
start the next step until it passes. Times were measured on the reference VM (slow virtual disk).
Run the long steps inside `tmux` or `screen`.

`root:` means run with sudo as an admin. `wire:` means run as `WIRE_USER` (default `wire`), who
needs no sudo. All commands run from the repo directory.

## 0. Before you start

- **VM:** 4 vCPU, 12 GB RAM, 100 GB disk, Debian 13 or Devuan 6, amd64. Less RAM won't fit.
- **Disk speed matters most.** Cassandra and the image import are fsync-heavy. On Proxmox set the
  disk to *VirtIO SCSI single*, `cache=writeback`, `iothread=1`, `discard=on`. On a slow disk,
  database setup took 12–40 min and one health-check timeout once killed Cassandra (fixed in `lib/`).
- **Tailscale:** admin rights on the tailnet (policy file, Services), and Tailscale 1.86 or newer.
- **Internet access from the VM** for apt, GitHub, Wire's S3 bucket (8.2 GB) and Docker Hub (one
  small image, the reaper's kubectl, isn't in Wire's bundle).
- **Decide your tailnet domain now.** Wire uses it as its permanent federation domain.

## 1. Host  (root, 10 min)

```sh
git clone <this repo> /home/wire/wire-tailnet   # any path; WIRE_USER must be able to read it
cd /home/wire/wire-tailnet
cp site.env.example site.env && $EDITOR site.env      # TS_IP can wait until step 2
sudo bin/install-host.sh
```
This installs Tailscale and Docker CE from their official repos, creates `WIRE_USER` in group
`docker`, and sets kernel settings and swap. On Devuan it also adds a SysV init script for tailscaled.

## 2. Tailscale  (admin console + root, 20 min)

1. **Policy file** (admin console → Access controls). Merge these in. The `grants` matter only if you
   don't have an allow-all rule. The reference tailnet still had one, so these grants on their own are untested.
   ```jsonc
   "tagOwners": { "tag:wire": ["autogroup:admin"] },
   "autoApprovers": { "services": {
     "svc:nginz-https": ["tag:wire"], "svc:nginz-ssl": ["tag:wire"], "svc:webapp": ["tag:wire"],
     "svc:assets": ["tag:wire"], "svc:teams": ["tag:wire"], "svc:account": ["tag:wire"],
     "svc:sftd": ["tag:wire"]            // only for group calls (step 9)
   }},
   "grants": [
     { "src": ["autogroup:member"], "dst": ["svc:nginz-https", "svc:nginz-ssl", "svc:webapp",
       "svc:assets", "svc:teams", "svc:account", "svc:sftd"], "ip": ["tcp:443"] },
     // calls: TURN, relay ports, sftd media (kernel ephemeral range)
     { "src": ["autogroup:member"], "dst": ["tag:wire"],
       "ip": ["udp:3478", "tcp:3478", "udp:61000-61099", "udp:32768-60999"] }
   ]
   ```
2. **Join the node:** `sudo tailscale up --advertise-tags=tag:wire`. In the admin console, open the
   machine → *Disable key expiry*.
3. **site.env:** set `TS_IP` (`tailscale ip -4`) and check that `TS_DOMAIN` matches the MagicDNS suffix.
4. **Define 6 services** (admin console → Services → *Define a service*): `nginz-https`, `nginz-ssl`,
   `webapp`, `assets`, `teams`, `account`, each on `tcp:443`.

Check: `checks/check-host.sh` (as wire, after logging in again so group `docker` applies).

## 3. Tools  (wire, 5 min)

```sh
bin/install-tools.sh
```
This installs minikube 1.35.0, kubectl 1.28.2 and helm 3.15.0 (checksums verified) into `~/.local/bin`,
plus the Ansible venv in `WIRE_DATA`. Log out and in again so `~/.local/bin` is on PATH.

## 4. Cluster  (wire, 10 min)

```sh
bin/create-cluster.sh
```
This creates minikube (docker driver, containerd, Kubernetes 1.28.2, 4 CPU / 10 GB) on its own docker
network so the node IP is fixed.

Check: `checks/check-k8s.sh`. Expect a FAIL for "boot script" until step 7 and a WARN for ingress until step 6.

## 5. Wire release  (wire, 1–2 h)

```sh
bin/fetch-wire.sh
```
This clones `wireapp/wire-server-deploy` at the pinned commit (for its Ansible playbooks) and streams
the release bundle in one pass: charts and values templates go to `WIRE_DATA/artifact`, about 60
images straight into the cluster node (coturn and sftd into the host's docker). Nothing large is
stored besides the images; it needs 30 GB free under `/var/lib/docker`. The import is disk-bound.
If it fails halfway, re-run it: images already loaded are skipped (the download starts over).
Wire publishes no checksum for the bundle; it comes over HTTPS from Wire's S3 bucket.

## 6. Wire  (wire, 30–60 min)

```sh
bin/deploy-wire.sh
```
This generates values and secrets with Wire's own playbooks, applies `lib/customize-values.py`
(Tailscale Serve headers, per-client rate limits, smaller memory, no Prometheus, calls) and
`lib/persistence-values.py` (persistent volumes), then installs every chart. The overrides also set
the web app's channel flags and replace the reaper's values (their pinned image crashloops on 5.35).
Most of the time goes to `wire-server`'s database migrations. The timeout is 60 min; if it still times out, re-run the script.

Check: `checks/check-wire.sh` (includes an API test: two test accounts in their own team, registered
on the first run and reused afterwards, websocket, encrypted message delivery, file upload/download;
it deletes what it created) and `checks/check-persistence.sh` (a WARN for
"no backup" is expected).

## 7. Publish and start at boot  (root, 5 min)

```sh
sudo bin/serve-wire.sh      # 6 Tailscale Services -> ingress
sudo bin/install-boot.sh    # /etc/init.d/wire-cluster
```
Check: `checks/run-all.sh host tailscale k8s wire`. The service host itself can't reach its
service addresses, so test from **another tailnet device**:

1. Open `https://webapp.<TS_DOMAIN>` → *Create a team*.
2. When it asks for the email code: `bin/wire-code.sh <the address you typed>` (as wire, on the VM).
3. Desktop/Android: open `https://nginz-https.<TS_DOMAIN>/deeplink.html` on that device, or
   point the app at `https://nginz-https.<TS_DOMAIN>/deeplink.json`.

## 8. Calls, 1:1  (root, 5 min)

```sh
sudo bin/install-calls.sh coturn
checks/check-calls.sh       # includes a real TURN allocation over UDP and TCP with brig-issued credentials
```
Then make a 1:1 audio and video call between two devices.

## 9. Group calls (optional)  (admin console + root, 15 min)

On the reference VM (Wire 5.35, set up with the equivalent of these scripts): 3-person audio calls
work, and phone video shows in the browser (that needed the 5.35 web app; with 5.34's it didn't).
1. Define service `sftd` (`tcp:443`). The policy from step 2 already auto-approves it.
2. `sudo bin/install-calls.sh sftd && sudo WITH_SFTD=1 bin/serve-wire.sh`
3. `checks/check-calls.sh`, then from another device:
   `curl -si https://sftd.<TS_DOMAIN>/sft/ | head -1`, which should be any HTTP status except 5xx. Then a call with 3 people.

## After the install

- **Backups:** schedule `bin/wire-backup.sh` and copy the backups off the VM (OPERATIONS.md).
- **Monitoring (optional):** `bin/install-monitor.sh` adds cron checks that alert through ntfy
  (OPERATIONS.md, Monitoring).
- **Reboot once** and run `checks/run-all.sh` about 10 min later. Then run `checks/persist-test.sh`,
  which restarts the cluster and proves your data survives.
- **Channels:** to use them, enable the team features once per team (OPERATIONS.md, Team features).
