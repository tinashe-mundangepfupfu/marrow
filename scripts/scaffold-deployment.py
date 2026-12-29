#!/usr/bin/env python3
"""Scaffold Kustomize and Helm for a wired namespaced Marrow manager.

Copy the Marrow packages to vendor/, then run `blood pkg lock` and `marrow gen manifests` first:
the manifests come from the project's own Blood code.
"""
import argparse
import json
from pathlib import Path
import re
import shutil
import subprocess
import tempfile

root = Path(__file__).resolve().parents[1]
parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--cli", default="marrow", help="trusted Marrow CLI executable")
parser.add_argument("--dir", type=Path, required=True, help="directory containing marrow.json")
parser.add_argument("--image", required=True, help="your manager image with an explicit tag")
args = parser.parse_args()
project = args.dir.resolve()
target = project / "deploy"
if target.exists() or target.is_symlink():
    parser.error("deploy already exists. Move it aside and review the new scaffold separately.")
cfg = json.loads((project / "marrow.json").read_text())
name = cfg["name"]
if not re.fullmatch(r"[a-z](?:[a-z0-9-]{0,54}[a-z0-9])?", name):
    parser.error("use a lowercase DNS label starting with a letter, at most 56 characters")
if not cfg["apis"] or any(api["scope"] != "Namespaced" for api in cfg["apis"]) or cfg.get("webhooks"):
    parser.error("requires namespaced APIs without admission webhooks")
crds = sorted({f'{api["plural"]}.{api["group"]}.yaml' for api in cfg["apis"]})
if not all(re.fullmatch(r"[a-z0-9][a-z0-9.-]+\.yaml", f) for f in crds):
    parser.error("invalid CRD name")
image = re.fullmatch(r"([a-z0-9._/-]+(?::[0-9]+/[a-z0-9._/-]+)?):([\w][\w.-]{0,127})",
                     args.image, re.ASCII)
if not image:
    parser.error("image must include a repository and tag")
repository, tag = image.groups()
subprocess.run([args.cli, "gen", "manifests", "--dir", project, "--check"], check=True)

source = project / "config"
for filename in crds:
    crd = source / "crd" / filename
    # The code decides name and scope, and may have moved on from marrow.json.
    if not crd.is_file() or "\n  scope: Namespaced\n" not in crd.read_text():
        parser.error(f"{crd} is missing or not namespaced")

# Reuse pod hardening and probes, but never inherit the example's API permissions.
base = root / "config/base"
reference = root / "charts/marrow-cronjob"
role = (source / "rbac/role.yaml").read_text().replace("kind: ClusterRole\n", "kind: Role\n", 1)
role = role.replace(f"name: {name}-manager-role\n", f"name: {name}\n", 1)
if "kind: Role\n" not in role or f"  name: {name}\n" not in role:
    parser.error("unexpected generated RBAC format")
namespace = f"{name}-system"


def adapt(path):
    return path.read_text().replace("marrow-cronjob", name)


with tempfile.TemporaryDirectory(dir=project) as tmp:
    out = Path(tmp) / "deploy"
    config, chart = out / "config", out / "chart"
    templates = chart / "templates"
    config.mkdir(parents=True)
    templates.mkdir(parents=True)
    (chart / "crds").mkdir()
    for filename in crds:
        for directory in (config, chart / "crds"):
            shutil.copyfile(source / "crd" / filename, directory / filename)
    for filename in ("account.yaml", "binding.yaml", "service.yaml", "deployment.yaml"):
        spec = adapt(base / filename)
        if filename == "deployment.yaml":
            spec = re.sub(r"^          image: .+$", f"          image: {args.image}", spec, flags=re.M)
        (config / filename).write_text(spec)
        (templates / filename).write_text(adapt(reference / "templates" / filename).split("\n", 1)[1])
    (config / "role.yaml").write_text(role)
    (templates / "role.yaml").write_text(role.replace(
        "metadata:\n", 'metadata:\n  namespace: {{ .Release.Namespace | quote }}\n', 1))
    (config / "namespace.yaml").write_text(
        f"apiVersion: v1\nkind: Namespace\nmetadata:\n  name: {namespace}\n")
    (config / "kustomization.yaml").write_text(json.dumps({
        "apiVersion": "kustomize.config.k8s.io/v1beta1",
        "kind": "Kustomization", "namespace": namespace,
        "resources": sorted(f.name for f in config.glob("*.yaml")),
    }, indent=2) + "\n")
    shutil.copyfile(reference / "templates/_helpers.tpl", templates / "_helpers.tpl")
    (chart / "Chart.yaml").write_text(
        f'apiVersion: v2\nname: {name}\nversion: 0.1.0\nappVersion: "{tag}"\n')
    values = (reference / "values.yaml").read_text().split("\n", 1)[1]
    (chart / "values.yaml").write_text(re.sub(
        r"^  repository: .+$", f'  repository: "{repository}"', values, flags=re.M))
    out.rename(target)
print(f"Review {target}/config and {target}/chart before installation.")
