#!/usr/bin/env python3
"""Single pass over the Wire artifact's containers-helm.tar; pipe each image tar into
`docker exec -i <node> ctr -n k8s.io images import -`.
Usage: python3 -I load-images.py BUNDLE_TAR NODE [--all]
Default skips monitoring, cert-manager, LDAP and calling images (calls run on the host, see install-calls.sh)."""
import os
import re
import subprocess
import sys
import tarfile

TAR, NODE = sys.argv[1], sys.argv[2]
SKIP = re.compile(r"loki|opentelemetry|prometheus|kube-state-metrics|node-exporter|k8s-sidecar"
                  r"|cert-manager|step-ca|ldap-scim|sftd|coturn")
load_all = "--all" in sys.argv
ok = bad = skipped = 0
with tarfile.open(TAR, "r|") as tf:  # streaming mode: one sequential read of the 19 GB tar
    for m in tf:
        name = m.name.split("/")[-1]
        if not m.isfile() or not name.endswith(".tar"):
            continue
        if not load_all and SKIP.search(name):
            skipped += 1
            print("skip ", name, flush=True)
            continue
        p = subprocess.Popen(
            ["docker", "exec", "-i", NODE, "ctr", "-n", "k8s.io", "images", "import", "--all-platforms", "-"],
            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        f = tf.extractfile(m)
        while chunk := f.read(1 << 20):
            p.stdin.write(chunk)
        p.stdin.close()
        err = p.stderr.read().decode().strip()
        rc = p.wait()
        if rc == 0:
            ok += 1
            print("ok   ", name, f"{m.size >> 20}M", flush=True)
        else:
            bad += 1
            print("FAIL ", name, err.splitlines()[-1] if err else rc, flush=True)
print(f"loaded={ok} failed={bad} skipped={skipped}")
sys.exit(1 if bad else 0)
