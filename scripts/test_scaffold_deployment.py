"""Exercise a fresh operator project with a real CLI. No Kubernetes context required."""
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
VENDORED = ("core", "schema", "kube", "ctrl", "verify", "webhook")


def run(*cmd, cwd=None):
    result = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True)
    assert result.returncode == 0, f"{cmd} failed:\n{result.stdout}\n{result.stderr}"
    return result.stdout


def fails(*cmd, cwd=None):
    result = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True)
    assert result.returncode, f"{cmd} succeeded:\n{result.stdout}"
    return result.stdout + result.stderr


def replace(path, old, new):
    text = path.read_text()
    assert text.count(old) == 1, f"expected exactly one {old!r} in {path}"
    path.write_text(text.replace(old, new))


def snapshot(project):
    """Every project file except the compiler's own cache."""
    return {path.relative_to(project): path.read_bytes() for path in project.rglob("*")
            if path.is_file() and ".blood" not in path.relative_to(project).parts[:1]}


def new_project(cli, project):
    """The order users follow: init, create, vendor, lock. Only then can manifests be generated."""
    project.mkdir()
    init = (cli, "init", "--domain", "acme.test", "--name", "widget-op", "--dir", project)
    api = (cli, "create", "api", "--group", "apps", "--version", "v1",
           "--kind", "Widget", "--dir", project)
    run(*init)
    run(*api)
    assert "blood pkg lock" in fails(cli, "gen", "manifests", "--dir", project)
    assert not (project / "config").exists()
    for package in VENDORED:
        shutil.copytree(ROOT / "pkg" / package, project / "vendor" / package)
    shutil.copyfile(ROOT / "LICENSE", project / "vendor/LICENSE")
    run("blood", "pkg", "lock", cwd=project)
    return init, api


def check_manifests_follow_code(cli, project, init, api):
    gen = (cli, "gen", "manifests", "--dir", project)
    types = project / "pkg/reconciler/widget_types.blood"
    crd = project / "config/crd/widgets.apps.acme.test.yaml"
    role = project / "config/rbac/role.yaml"
    run(*gen)
    run(*gen, "--check")
    for required in ("widgets/status", "widgets/finalizers", "- events", "- leases"):
        assert required in role.read_text(), required

    replace(types, "    pub replicas: u32 = 1,\n",
            '    pub replicas: u32 = 1,\n    /// Image to run.\n    pub image: str = "",\n')
    replace(types, "@derive(std.Eq, std.Show, std.Json, Copy)\n", "@derive(std.Eq, std.Show, std.Json)\n")
    replace(types, ".max(1000)", ".max(7)")
    replace(types, '        .opt("suspend"',
            '        .opt("image", marrow.schema.Schema.string())\n        .opt("suspend"')
    before = snapshot(project)
    assert "drifted: " + str(crd) in fails(*gen, "--check")
    assert snapshot(project) == before, "--check must not write"
    run(*gen)
    assert "maximum: 7\n" in crd.read_text() and "image:\n" in crd.read_text()
    run(*gen, "--check")

    events = "        .rule(marrow.schema.PolicyRule.for_gvr(events, [.Create, .Patch]))\n"
    replace(types, events, "")
    replace(types, '    let events = marrow.core.Gvr.core("v1", "events")\n', "")
    assert "drifted: " + str(role) in fails(*gen, "--check")
    run(*gen)
    assert "- events" not in role.read_text() and "- leases" in role.read_text()
    replace(types, "    marrow.schema.ClusterRoleSpec.new(role_name)\n",
            '    let events = marrow.core.Gvr.core("v1", "events")\n'
            "    marrow.schema.ClusterRoleSpec.new(role_name)\n" + events)
    run(*gen)

    # The edits above are the kind of work a rerun used to destroy.
    before = snapshot(project)
    for command in (init, api):
        assert "--force" in fails(*command)
        assert snapshot(project) == before, "a refused command must not write"

    good = types.read_text()
    types.write_text(good + "pub fn broken() -> u32 { missing_name }\n")
    before = snapshot(project)
    assert "missing_name" in fails(*gen), "compiler output must reach the user"
    assert snapshot(project) == before
    types.write_text(good)


def check_webhooks(cli, project):
    webhook = (cli, "create", "webhook", "--group", "apps", "--version", "v1",
               "--kind", "Widget", "--dir", project)
    run(*webhook, "--defaulting")
    assert "widget_webhook.blood" in fails(*webhook, "--validating")
    run(*webhook, "--validating", "--force")
    run(cli, "gen", "manifests", "--dir", project)
    for mode in ("validating", "mutating"):
        text = (project / f"config/webhook/{mode}.yaml").read_text()
        assert f"name: widget-op-{mode}-webhook-configuration\n" in text
        assert "widget-op-webhook-service" in text
    replace(project / "pkg/reconciler/widget_webhook.blood", '"/validate-', '"/changed-')
    assert "validating.yaml" in fails(cli, "gen", "manifests", "--dir", project, "--check")
    run(cli, "gen", "manifests", "--dir", project)
    assert "/changed-" in (project / "config/webhook/validating.yaml").read_text()


def check_project_tools(cli, project):
    run("blood", "check", cwd=project)
    run("blood", "lint", cwd=project)
    assert "verify: PASS" in run(cli, "verify", "--dir", project)
    assert "Summary: OK" in run(cli, "doctor", "--dir", project)


def check_deployment(cli, project):
    image = "registry.acme.test/widget:dev"
    cmd = [sys.executable, Path(__file__).with_name("scaffold-deployment.py"),
           "--dir", project, "--image", image, "--cli", cli]
    rbac = project / "config/rbac/role.yaml"
    original = rbac.read_text()
    rbac.write_text(original + "# simulate stale permissions\n")
    fails(*cmd)
    assert not (project / "deploy").exists()
    rbac.write_text(original)
    types = project / "pkg/reconciler/widget_types.blood"
    replace(types, ".scope(.Namespaced)", ".scope(.Cluster)")
    run(cli, "gen", "manifests", "--dir", project)
    assert "not namespaced" in fails(*cmd)
    replace(types, ".scope(.Cluster)", ".scope(.Namespaced)")
    run(cli, "gen", "manifests", "--dir", project)
    run(*cmd)
    deploy = project / "deploy"
    run("helm", "lint", deploy / "chart")
    resources = [run("kubectl", "kustomize", deploy / "config"),
                 run("helm", "template", "widget", deploy / "chart", "--include-crds",
                     "--namespace", "widget-op-system")]
    for rendered in resources:
        for required in ("widgets.apps.acme.test", "widgets/status", "kind: RoleBinding",
                         "kind: Role\n", "widget-op-system", "- events", "- leases",
                         "maximum: 7\n", image):
            assert required in rendered, required
        for forbidden in ("marrow-cronjob", "batch.example.io", "kind: ClusterRole",
                          "- jobs", "marrow-system", "tinashe-mundangepfupfu"):
            assert forbidden not in rendered, forbidden
    assert "already exists" in fails(*cmd)


def check_scaffold(cli):
    with tempfile.TemporaryDirectory() as tmp:
        project = Path(tmp).resolve() / "demo"
        init, api = new_project(cli, project)
        check_manifests_follow_code(cli, project, init, api)
        check_project_tools(cli, project)
        check_deployment(cli, project)
        # Last, because the deployment scaffold does not support webhooks.
        check_webhooks(cli, project)
        check_project_tools(cli, project)
    print("Fresh project manifests, verify, doctor, Kustomize and Helm scaffold passed")


if __name__ == "__main__":
    check_scaffold(str(Path(sys.argv[1]).resolve()))
