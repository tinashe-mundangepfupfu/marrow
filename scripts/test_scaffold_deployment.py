"""Render both fresh operator packages using a real CLI. No Kubernetes context required."""
from pathlib import Path
import subprocess
import sys
import tempfile


def run(*cmd):
    return subprocess.check_output(cmd, text=True)


def check_scaffold(cli):
    with tempfile.TemporaryDirectory() as tmp:
        project = Path(tmp) / "demo"
        project.mkdir()
        run(cli, "init", "--domain", "acme.test", "--name", "widget-op", "--dir", project)
        run(cli, "create", "api", "--group", "apps", "--version", "v1",
            "--kind", "Widget", "--dir", project)
        run(cli, "gen", "manifests", "--dir", project)
        image = "registry.acme.test/widget:dev"
        cmd = [sys.executable, Path(__file__).with_name("scaffold-deployment.py"),
               "--dir", project, "--image", image, "--cli", cli]
        rbac = project / "config/rbac/role.yaml"
        original = rbac.read_text()
        rbac.write_text(original + "# simulate stale permissions\n")
        assert subprocess.run(cmd, capture_output=True).returncode
        assert not (project / "deploy").exists()
        rbac.write_text(original)
        run(*cmd)
        deploy = project / "deploy"
        run("helm", "lint", deploy / "chart")
        resources = [run("kubectl", "kustomize", deploy / "config"),
                     run("helm", "template", "widget", deploy / "chart", "--include-crds",
                         "--namespace", "widget-op-system")]
        for rendered in resources:
            for required in ("widgets.apps.acme.test", "widgets/status", "kind: RoleBinding",
                             "kind: Role\n", "widget-op-system", image):
                assert required in rendered, required
            for forbidden in ("marrow-cronjob", "batch.example.io", "kind: ClusterRole",
                              "- jobs", "- events", "marrow-system", "tinashe-mundangepfupfu"):
                assert forbidden not in rendered, forbidden
        attempt = subprocess.run(cmd, capture_output=True, text=True)
        assert attempt.returncode and "already exists" in attempt.stderr
    print("Fresh project Kustomize and Helm scaffold passed")


if __name__ == "__main__":
    check_scaffold(sys.argv[1])
