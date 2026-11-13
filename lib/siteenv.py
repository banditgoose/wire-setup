"""site.env for the Python scripts (same values lib/common.sh exports)."""
import os

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def load():
    path = os.path.join(REPO, "site.env")
    env = {}
    with open(path) as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip().strip('"').strip("'")
    env["DEPLOY"] = os.path.join(env["WIRE_DATA"], "deploy")
    env["ARTIFACT_DIR"] = os.path.join(env["WIRE_DATA"], "artifact")
    env["INGRESS"] = f"http://{env['NODE_IP']}:31772"
    return env


S = load()
