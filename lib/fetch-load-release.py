#!/usr/bin/env python3
"""One streaming pass over Wire's release bundle (.tgz from Wire's S3). Neither the 8 GB .tgz nor its
19 GB image tar ever lands on disk:
  - charts/, values/, versions/, bin/  -> extracted to OUTDIR (about 20 MB)
  - containers-helm.tar               -> each image is imported into the minikube node's containerd,
                                         skipping images the node already has (so an upgrade only loads
                                         what changed); sftd/coturn go to the host's docker instead
                                         (calls run on the host, see bin/install-calls.sh);
                                         monitoring, cert-manager and LDAP images are skipped (not deployed).
Writes OUTDIR/.complete only if every image loaded and the download finished.
Usage (as WIRE_USER, the cluster must be running; bin/fetch-wire.sh runs it):
    python3 -I fetch-load-release.py URL OUTDIR NODE [--dry-run]
--dry-run extracts charts/values but only lists the images it would load."""
import os
import re
import subprocess
import sys
import tarfile

URL, OUT, NODE = sys.argv[1], sys.argv[2], sys.argv[3]
DRY = "--dry-run" in sys.argv
SKIP = re.compile(r"loki|opentelemetry|prometheus|kube-state-metrics|node-exporter|k8s-sidecar"
                  r"|cert-manager|step-ca|ldap-scim")
HOST = re.compile(r"_sftd_|_coturn_")
KEEP_DIRS = ("charts/", "values/", "versions/", "bin/")


def present_refs():
    """Image tar names (bundle naming: registry_repo_tag.tar) already in the node or in host docker."""
    out = subprocess.run(["docker", "exec", NODE, "ctr", "-n", "k8s.io", "images", "ls", "-q"],
                         capture_output=True, text=True, check=True).stdout.split()
    out += subprocess.run(["docker", "images", "--format", "{{.Repository}}:{{.Tag}}"],
                          capture_output=True, text=True, check=True).stdout.split()
    names = set()
    for ref in out:
        if "@sha256" in ref or ref.startswith("sha256:"):
            continue
        for r in (ref, re.sub(r"^docker\.io/(library/)?", "", ref)):
            names.add(r.replace("/", "_").replace(":", "_") + ".tar")
    return names


def pipe(cmd, f):
    p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    while chunk := f.read(1 << 20):
        p.stdin.write(chunk)
    p.stdin.close()
    err = p.stderr.read().decode().strip()
    return p.wait(), err


have = present_refs()
os.makedirs(OUT, exist_ok=True)
curl = subprocess.Popen(["curl", "-fsSL", "--retry", "5", "--retry-delay", "10", URL], stdout=subprocess.PIPE)
stats = dict(extracted=0, loaded=0, host=0, present=0, skipped=0, failed=0)
seen_images = False
with tarfile.open(fileobj=curl.stdout, mode="r|gz") as outer:
    for m in outer:
        rel = m.name.split("/", 1)[1] if m.name.startswith("./") else m.name
        if any(rel.startswith(d) for d in KEEP_DIRS):
            if m.isdir() or m.isfile():
                outer.extract(m, OUT, filter="data")
                stats["extracted"] += m.isfile()
            continue
        if rel != "containers-helm.tar" or not m.isfile():
            continue
        seen_images = True
        inner = tarfile.open(fileobj=outer.extractfile(m), mode="r|")
        for im in inner:
            name = im.name.split("/")[-1]
            if not im.isfile() or not name.endswith(".tar"):
                continue
            if SKIP.search(name):
                stats["skipped"] += 1; print("skip   ", name, flush=True); continue
            if name in have:
                stats["present"] += 1; print("present", name, flush=True); continue
            if DRY:
                print("would  ", name, f"{im.size >> 20}M", flush=True); continue
            f = inner.extractfile(im)
            if HOST.search(name):
                rc, err = pipe(["docker", "load"], f); key = "host"
            else:
                rc, err = pipe(["docker", "exec", "-i", NODE, "ctr", "-n", "k8s.io", "images", "import",
                                "--all-platforms", "-"], f); key = "loaded"
            if rc == 0:
                stats[key] += 1; print(f"{key:7}", name, f"{im.size >> 20}M", flush=True)
            else:
                stats["failed"] += 1; print("FAIL   ", name, err.splitlines()[-1] if err else rc, flush=True)
curl.stdout.close()
rc = curl.wait()
print(stats, "curl rc", rc)
if not seen_images:
    print("ERROR: bundle had no containers-helm.tar"); sys.exit(1)
for d in ("charts", "values"):
    if not os.path.isdir(os.path.join(OUT, d)):
        print(f"ERROR: bundle had no {d}/"); sys.exit(1)
if rc or stats["failed"]:
    sys.exit(1)
if not DRY:
    open(os.path.join(OUT, ".complete"), "w").close()
