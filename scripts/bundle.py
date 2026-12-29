"""Render dist/install.yaml and dist/webhook.yaml, or emit a safe namespaced removal manifest."""
import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--uninstall", action="store_true", help="omit CRD and Namespace and write to stdout")
args = parser.parse_args()
image = os.environ.get("IMG")
with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    shutil.copytree("config", root / "config")
    overlay = {
        "apiVersion": "kustomize.config.k8s.io/v1beta1",
        "kind": "Kustomization",
        "resources": ["config/base" if args.uninstall else "config/default"],
    }
    if args.uninstall:
        overlay["namespace"] = "marrow-system"
    elif image:
        match = re.fullmatch(
            r"([a-z0-9._/-]+(?::[0-9]+/[a-z0-9._/-]+)?)"
            r"(?::([\w][\w.-]{0,127})|@(sha256:[0-9a-f]{64}))",
            image, re.ASCII,
        )
        if not match:
            raise SystemExit("IMG must be a tagged or digest-pinned image")
        repo, tag, digest = match.groups()
        overlay["images"] = [{
            "name": "ghcr.io/tinashe-mundangepfupfu/marrow-cronjob",
            "newName": repo,
            ("newTag" if tag else "digest"): tag or digest,
        }]

    def render():
        (root / "kustomization.yaml").write_text(json.dumps(overlay))
        return subprocess.check_output(["kubectl", "kustomize", tmp])

    if args.uninstall:
        sys.stdout.buffer.write(render())
        sys.exit()
    for name, target in (("install", "config/default"), ("webhook", "config/webhook")):
        overlay["resources"] = [target]
        result = render()
        if image and f"image: {image}\n".encode() not in result:
            raise SystemExit("Kustomize did not apply IMG")
        Path("dist").mkdir(exist_ok=True)
        Path(f"dist/{name}.yaml").write_bytes(result)
