#!/usr/bin/env python3
"""Persistence: switch the in-cluster datastores from emptyDir to PersistentVolumeClaims
(minikube's default `standard` StorageClass = hostPath under the node's
/tmp/hostpath-provisioner, which is bind-mounted from the cluster's docker volume (named after MK_PROFILE) and so
survives `minikube stop/start` and VM reboots; only `minikube delete` wipes it).

What it changes (idempotent; run AFTER customize-values.py):
  values/databases-ephemeral  cassandra persistence (10Gi), elasticsearch persistence (5Gi)
  values/fake-aws             minio (fake-aws-s3 = assets) persistence (20Gi, PVC kept on uninstall),
                              Recreate strategy (no two minio pods on one volume)
  values/postgresql           primary persistence (5Gi)
  values/rabbitmq             persistence (2Gi), clustering.forceBoot (single node, unclean stop)
  charts/databases-ephemeral/charts/elasticsearch-ephemeral
                              the chart has NO persistence option (emptyDir mounted at /data, which
                              ES does not even use): templates/es.yaml is replaced by a version with
                              an optional PVC at /usr/share/elasticsearch/data + Recreate strategy,
                              and templates/pvc.yaml is added. Default stays emptyDir.
Not changed (ephemeral on purpose): redis (gundeck presence, rebuilt on reconnect),
fake-aws-sqs/sns (queues/topics recreated at start), smtp.

Usage (with $WIRE_DATA/venv-ansible/bin/python, which has PyYAML; bin/deploy-wire.sh runs it):
    persistence-values.py            # apply
    persistence-values.py --check    # exit 1 if not applied
    persistence-values.py --revert   # restore originals from $WIRE_DATA/deploy/pre-persistence/
Env WIRE_DEPLOY_DIR overrides $WIRE_DATA/deploy (to test against a scratch copy).
"""
import hashlib
import os
import shutil
import sys

import yaml

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from siteenv import S  # noqa: E402

DEPLOY = os.environ.get("WIRE_DEPLOY_DIR", S["DEPLOY"])
VALUES = os.path.join(DEPLOY, "values")
ES_CHART = os.path.join(DEPLOY, "charts/databases-ephemeral/charts/elasticsearch-ephemeral")
BACKUP_DIR = os.path.join(DEPLOY, "pre-persistence")  # originals, mirrored by relative path
MARKER = "wire-tailnet persistence"

OVERRIDES = {
    "databases-ephemeral": {
        "cassandra-ephemeral.cassandra-ephemeral.persistence.enabled": True,
        "cassandra-ephemeral.cassandra-ephemeral.persistence.size": "10Gi",
        "elasticsearch-ephemeral.persistence": {"enabled": True, "size": "5Gi"},
        # Cassandra probe relaxation (nodetool timeouts under load) lives in customize-values.py.
    },
    "fake-aws": {
        "fake-aws-s3.minio.persistence.enabled": True,
        "fake-aws-s3.minio.persistence.size": "20Gi",
        "fake-aws-s3.minio.persistence.annotations": {"helm.sh/resource-policy": "keep"},
        "fake-aws-s3.minio.deploymentUpdate.type": "Recreate",
    },
    "postgresql": {
        "postgresql.primary.persistence.enabled": True,
        "postgresql.primary.persistence.size": "5Gi",
    },
    "rabbitmq": {
        "rabbitmq.persistence.enabled": True,
        "rabbitmq.persistence.size": "2Gi",
        "rabbitmq.clustering.forceBoot": True,
    },
}

ES_YAML = """{{/* %(marker)s: persistence support added by wire/deploy/persistence-values.py */}}
{{- $p := .Values.persistence | default dict }}
apiVersion: apps/v1
kind: Deployment
metadata:
  name: {{ template "fullname" . }}
  labels:
    app: {{ template "fullname" . }}
    chart: "{{ .Chart.Name }}-{{ .Chart.Version }}"
    release: "{{ .Release.Name }}"
    heritage: "{{ .Release.Service }}"
    component: {{ template "fullname" . }}
spec:
  replicas: 1
  {{- if $p.enabled }}
  strategy:
    type: Recreate
  {{- end }}
  selector:
    matchLabels:
      component: {{ template "fullname" . }}
  template:
    metadata:
      labels:
        component: {{ template "fullname" . }}
    spec:
      containers:
      - name: es
        image: "{{ .Values.image.repository }}:{{ .Values.image.tag }}"
        env:
        - name: MAX_HEAP_SIZE
          value: "2048"
        - name: HEAP_NEWSIZE
          value: "800M"
        - name: "bootstrap.system_call_filter"
          value: "false"
        - name: "discovery.type"
          value: "single-node"
        - name: "action.auto_create_index"
          value: ".watches,.triggered_watches,.watcher-history-*,pod-*,node-*"
        - name: "xpack.security.enabled"
          value: "true"
        - name: "ELASTIC_PASSWORD"
          value: {{ .Values.secrets.password }}
        {{- if $p.enabled }}
        # entrypoint runs as root: chown the data dir to uid 1000 before dropping privileges
        - name: TAKE_FILE_OWNERSHIP
          value: "true"
        {{- end }}
        {{- if .Values.tls.enabled }}
        - name: "xpack.security.http.ssl.enabled"
          value: "true"
        - name: "xpack.security.http.ssl.certificate"
          value: "certs/tls.crt"
        - name: "xpack.security.http.ssl.key"
          value: "certs/tls.key"
        {{- end }}
        ports:
        - containerPort: 9200
          name: http
          protocol: TCP
        - containerPort: 9300
          name: transport
          protocol: TCP
        volumeMounts:
        - name: storage
          mountPath: {{ if $p.enabled }}/usr/share/elasticsearch/data{{ else }}/data{{ end }}
        {{- if .Values.tls.enabled }}
        - name: certificate
          mountPath: /usr/share/elasticsearch/config/certs
        {{- end }}
        resources:
{{ toYaml .Values.resources | indent 12 }}
      volumes:
        {{- if $p.enabled }}
        - name: storage
          persistentVolumeClaim:
            claimName: {{ template "fullname" . }}-data
        {{- else }}
        - emptyDir:
            medium: ""
          name: "storage"
        {{- end }}
        {{- if .Values.tls.enabled }}
        - name: certificate
          secret:
            secretName: {{ template "fullname" . }}-certificate
        {{- end }}
""" % {"marker": MARKER}

PVC_YAML = """{{/* %(marker)s: added by wire/deploy/persistence-values.py */}}
{{- $p := .Values.persistence | default dict }}
{{- if $p.enabled }}
apiVersion: v1
kind: PersistentVolumeClaim
metadata:
  name: {{ template "fullname" . }}-data
  labels:
    app: {{ template "fullname" . }}
    release: "{{ .Release.Name }}"
  annotations:
    helm.sh/resource-policy: keep
spec:
  accessModes:
    - ReadWriteOnce
  resources:
    requests:
      storage: {{ $p.size | default "5Gi" | quote }}
  {{- with $p.storageClass }}
  storageClassName: {{ . | quote }}
  {{- end }}
{{- end }}
""" % {"marker": MARKER}


def deep_set(d, path, value):
    *parents, leaf = path.split(".")
    for p in parents:
        d = d.setdefault(p, {})
        if d is None:
            raise SystemExit(f"cannot set {path}: parent is null")
    d[leaf] = value


def deep_get(d, path):
    for p in path.split("."):
        if not isinstance(d, dict) or p not in d:
            return None
        d = d[p]
    return d


def backup_once(path):
    b = os.path.join(BACKUP_DIR, os.path.relpath(path, DEPLOY))
    if os.path.exists(path) and not os.path.exists(b):
        os.makedirs(os.path.dirname(b), exist_ok=True)
        shutil.copy2(path, b)


def apply_values(check):
    missing = 0
    for chart, sets in OVERRIDES.items():
        path = os.path.join(VALUES, chart, "values.yaml")
        with open(path) as f:
            data = yaml.safe_load(f) or {}
        bad = [k for k, v in sets.items() if deep_get(data, k) != v]
        if not bad:
            print(f"ok        {chart}/values.yaml")
            continue
        if check:
            print(f"MISSING   {chart}/values.yaml: {', '.join(bad)}")
            missing += 1
            continue
        backup_once(path)
        for k, v in sets.items():
            deep_set(data, k, v)
        with open(path, "w") as f:
            f.write(f"# wire-tailnet overrides applied by customize-values.py + persistence-values.py ({MARKER})\n")
            yaml.safe_dump(data, f, default_flow_style=False, sort_keys=False)
        print(f"updated   {chart}/values.yaml")
    return missing


def patch_es_chart(check):
    es = os.path.join(ES_CHART, "templates/es.yaml")
    pvc = os.path.join(ES_CHART, "templates/pvc.yaml")
    vals = os.path.join(ES_CHART, "values.yaml")
    with open(es) as f:
        cur = f.read()
    patched = MARKER in cur and os.path.exists(pvc)
    with open(vals) as f:
        v = yaml.safe_load(f) or {}
    has_default = isinstance(v.get("persistence"), dict)
    if patched and has_default:
        print("ok        elasticsearch-ephemeral chart (persistence-capable)")
        return 0
    if check:
        print("MISSING   elasticsearch-ephemeral chart patch")
        return 1
    if MARKER not in cur:
        # Sanity check: only replace the vendored template we have read (emptyDir at /data).
        if "emptyDir" not in cur or "mountPath: /data" not in cur or "kind: Deployment" not in cur:
            raise SystemExit(f"{es} does not look like the vendored template (checked against Wire 5.34.0 and 5.35.0); refusing to patch")
        backup_once(es)
        print(f"          original es.yaml sha256 {hashlib.sha256(cur.encode()).hexdigest()[:16]} saved under {BACKUP_DIR}")
        with open(es, "w") as f:
            f.write(ES_YAML)
    with open(pvc, "w") as f:
        f.write(PVC_YAML)
    if not has_default:
        backup_once(vals)
        with open(vals, "a") as f:
            f.write("\n# wire-tailnet persistence: off by default (emptyDir); enabled from values/databases-ephemeral\n"
                    "persistence:\n  enabled: false\n  size: 5Gi\n  storageClass: \"\"\n")
    print("patched   elasticsearch-ephemeral chart (templates/es.yaml, templates/pvc.yaml, values.yaml)")
    return 0


def revert():
    n = 0
    for root, _dirs, files in os.walk(BACKUP_DIR):
        for fn in files:
            src = os.path.join(root, fn)
            dst = os.path.join(DEPLOY, os.path.relpath(src, BACKUP_DIR))
            shutil.copy2(src, dst)
            print(f"restored  {os.path.relpath(dst, DEPLOY)}")
            n += 1
    pvc = os.path.join(ES_CHART, "templates/pvc.yaml")
    if os.path.exists(pvc):
        os.remove(pvc)
        print("removed   elasticsearch-ephemeral/templates/pvc.yaml")
    print(f"{n} file(s) restored. NOTE: reverting values does not move data; see OPERATIONS.md.")


if __name__ == "__main__":
    arg = sys.argv[1] if len(sys.argv) > 1 else ""
    if arg == "--revert":
        revert()
        sys.exit(0)
    check = arg == "--check"
    rc = apply_values(check) + patch_es_chart(check)
    sys.exit(1 if rc else 0)
