"""Exercise a fresh operator project with a real CLI. No Kubernetes context required."""
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
VENDORED = ("core", "schema", "kube", "k8s", "ctrl", "verify", "webhook", "kube_http", "kube_ffitls",
            "ctrl_http")
WEBHOOK_VENDORED = ("webhook_http", "webhook_tls")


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


def vendor(project, packages):
    for package in packages:
        shutil.copytree(ROOT / "pkg" / package, project / "vendor" / package)
    run("blood", "pkg", "lock", cwd=project)


def new_project(cli, project):
    """The order users follow: init, create twice, vendor, lock. Then manifests can be generated."""
    project.mkdir()
    init = (cli, "init", "--domain", "acme.test", "--name", "widget-op", "--dir", project)
    api = (cli, "create", "api", "--group", "apps", "--version", "v1",
           "--kind", "Widget", "--dir", project)
    run(*init)
    run(*api)
    run(cli, "create", "api", "--group", "apps", "--version", "v1", "--kind", "Gadget", "--dir", project)
    assert "blood pkg lock" in fails(cli, "gen", "manifests", "--dir", project)
    assert not (project / "config").exists()
    vendor(project, VENDORED)
    shutil.copyfile(ROOT / "LICENSE", project / "vendor/LICENSE")
    return init, api


def check_lease_rules(text, name, namespace):
    """Lease rights stay inside `namespace`, and only `create` applies to more than one lease.

    Kustomize, Helm and Marrow indent lists differently.
    """
    verbs = set()
    for document in re.split(r"^---$", text, flags=re.M):
        for rule in re.split(r"^ *- apiGroups:$", document, flags=re.M)[1:]:
            if "- leases\n" not in rule:
                continue
            assert re.search(r"^kind: Role$", document, re.M), "lease rule outside a Role"
            assert re.search(f'^  namespace: "?{namespace}"?$', document, re.M), document
            found = set(re.findall(r"^ *- (get|create|update|patch|list|watch|delete|\*)$", rule, re.M))
            only_own = re.search(f"^ *resourceNames:\n *- {name}-leader\n *[a-z]", rule, re.M)
            assert found == {"create"} or only_own, rule
            verbs |= found
    assert verbs == {"get", "create", "update"}, verbs


def check_cluster_scope(cli, project):
    """A cluster-scoped API needs a ClusterRole, which must not contain the lease rule."""
    project.mkdir()
    run(cli, "init", "--domain", "acme.test", "--name", "widget-op", "--dir", project)
    run(cli, "create", "api", "--group", "apps", "--version", "v1", "--kind", "Widget",
        "--scope", "cluster", "--dir", project)
    vendor(project, VENDORED)
    run(cli, "gen", "manifests", "--dir", project)
    run(cli, "gen", "manifests", "--dir", project, "--check")
    roles = {path.name: path.read_text() for path in (project / "config/rbac").iterdir()}
    check_lease_rules("---\n".join(roles.values()), "widget-op", "widget-op-system")
    assert "kind: ClusterRole\n" in roles["role.yaml"] and "widgets/status" in roles["role.yaml"]
    readme = (project / "README.md").read_text()
    for filename in roles:
        assert f"config/rbac/{filename}" in readme, filename
    check_project_tools(cli, project)


def check_manager(project):
    """The generated manager is a real one: it parses the operator flags and looks for a cluster."""
    run("blood", "build", "widget_op.manager.main", "-o", "manager", cwd=project)
    manager = project / "manager"
    crds = run(manager, "--print-crd").split("---\n")
    assert ["widgets", "gadgets"] == [re.search("^  name: ([a-z]+)[.]apps[.]acme[.]test$", crd, re.M)[1] for crd in crds]
    role = (project / "config/rbac/role.yaml").read_text()
    assert run(manager, "--print-rbac") == role
    env = {"PATH": "/usr/bin:/bin", "HOME": str(project), "KUBECONFIG": str(project / "missing")}
    result = subprocess.run([manager], capture_output=True, text=True, env=env, timeout=30)
    assert result.returncode == 1 and "invalid config field 'cluster'" in result.stderr, result
    assert "requires an HTTPS server" in fails(manager, "--ffi-tls", "--server", "http://127.0.0.1:1")
    assert "cannot be used with" in fails(manager, "--ffi-tls", "--blood-tls")
    manager.unlink()


def check_stub_manager(cli, project):
    """Without an API the manager must fail instead of pretending to run."""
    project.mkdir()
    run(cli, "init", "--domain", "acme.test", "--name", "empty-op", "--dir", project)
    vendor(project, VENDORED)
    run("blood", "build", "empty_op.manager.main", "-o", "manager", cwd=project)
    assert "marrow create api" in fails(project / "manager")


def check_manifests_follow_code(cli, project, init, api):
    gen = (cli, "gen", "manifests", "--dir", project)
    types = project / "pkg/reconciler/widget_types.blood"
    crd = project / "config/crd/widgets.apps.acme.test.yaml"
    role = project / "config/rbac/role.yaml"
    run(*gen)
    run(*gen, "--check")
    check_lease_rules(role.read_text(), "widget-op", "widget-op-system")
    assert (project / "config/crd/gadgets.apps.acme.test.yaml").is_file()
    for required in ("widgets/status", "widgets/finalizers", "gadgets/status", "- configmaps", "- events"):
        assert role.read_text().count(required) == 1, required

    replace(types, '    pub message: str = "",\n',
            '    pub message: str = "",\n    /// Image to run.\n    pub image: str = "",\n')
    replace(types, ".max_len(1024)", ".max_len(77)")
    replace(types, '        .opt("message"',
            '        .opt("image", marrow.schema.Schema.string())\n        .opt("message"')
    before = snapshot(project)
    assert "drifted: " + str(crd) in fails(*gen, "--check")
    assert snapshot(project) == before, "--check must not write"
    run(*gen)
    assert "maxLength: 77\n" in crd.read_text() and "image:\n" in crd.read_text()
    run(*gen, "--check")

    # Each API lists its own rights, and the role holds them once.
    events = '        marrow.schema.PolicyRule.for_gvr(marrow.core.Gvr.core("v1", "events"), [.Create]),\n'
    gadgets = project / "pkg/reconciler/gadget_types.blood"
    replace(types, events, "")
    run(*gen, "--check")
    replace(gadgets, events, "")
    assert "drifted: " + str(role) in fails(*gen, "--check")
    run(*gen)
    assert "- events" not in role.read_text() and "- leases" in role.read_text()
    for path in (types, gadgets):
        replace(path, "    ]\n}\n", events + "    ]\n}\n")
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
    vendor(project, WEBHOOK_VENDORED)
    run(cli, "gen", "manifests", "--dir", project)
    for mode in ("validating", "mutating"):
        text = (project / f"config/webhook/{mode}.yaml").read_text()
        assert f"name: widget-op-{mode}-webhook-configuration\n" in text
        assert "widget-op-webhook-service" in text
    replace(project / "pkg/reconciler/widget_webhook.blood", '"/validate-', '"/changed-')
    assert "validating.yaml" in fails(cli, "gen", "manifests", "--dir", project, "--check")
    run(cli, "gen", "manifests", "--dir", project)
    assert "/changed-" in (project / "config/webhook/validating.yaml").read_text()
    shutil.rmtree(project / "deploy")
    assert "docs/WEBHOOKS.md" in run(sys.executable, ROOT / "scripts/scaffold-deployment.py", "--dir",
                                     project, "--image", "widget:dev", "--cli", cli)


def check_project_tools(cli, project):
    run("blood", "check", cwd=project)
    run("blood", "lint", cwd=project)
    assert "verify: PASS" in run(cli, "verify", "--dir", project)
    assert "Summary: OK" in run(cli, "doctor", "--dir", project)


def render_deployment(project):
    """Return the Kustomize and the Helm output of deploy/."""
    deploy = project / "deploy"
    assert "webhook" not in (deploy / "chart/values.yaml").read_text()
    run("helm", "lint", deploy / "chart")
    return [run("kubectl", "kustomize", deploy / "config"),
            run("helm", "template", "widget", deploy / "chart", "--include-crds",
                "--namespace", "widget-op-system")]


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
    for rendered in render_deployment(project):
        check_lease_rules(rendered, "widget-op", "widget-op-system")
        for required in ("widgets.apps.acme.test", "gadgets.apps.acme.test", "widgets/status", "gadgets/status", "kind: RoleBinding",
                         "kind: Role\n", "widget-op-system", "- events", "- leases",
                         "maxLength: 77\n", "- configmaps", image):
            assert required in rendered, required
        for forbidden in ("marrow-cronjob", "batch.example.io", "kind: ClusterRole",
                          "- jobs", "marrow-system", "tinashe-mundangepfupfu"):
            assert forbidden not in rendered, forbidden
        for document in base_kinds():
            assert f"kind: {document}\n" in rendered, document
    assert "already exists" in fails(*cmd)

    shutil.rmtree(project / "deploy")
    run(*cmd, "--leader-elect")
    for rendered in render_deployment(project):
        assert rendered.count("- --leader-elect\n") == 1
        for required in ("  replicas: 2\n", "maxUnavailable: 0", "maxSurge: 1"):
            assert required in rendered, required
        assert "Recreate" not in rendered


def base_kinds():
    """Every kind in config/base has to reach scaffolded projects."""
    for path in (ROOT / "config/base").glob("*.yaml"):
        kind = next(line for line in path.read_text().splitlines() if line.startswith("kind: "))
        if kind != "kind: Kustomization":
            yield kind.removeprefix("kind: ")


def check_scaffold(cli):
    with tempfile.TemporaryDirectory() as tmp:
        project = Path(tmp).resolve() / "demo"
        init, api = new_project(cli, project)
        check_manifests_follow_code(cli, project, init, api)
        check_manager(project)
        check_project_tools(cli, project)
        check_deployment(cli, project)
        check_webhooks(cli, project)
        check_project_tools(cli, project)
        check_cluster_scope(cli, Path(tmp).resolve() / "cluster")
        check_stub_manager(cli, Path(tmp).resolve() / "empty")
    print("Fresh project manager, manifests, verify, doctor, Kustomize and Helm scaffold passed")


if __name__ == "__main__":
    check_scaffold(str(Path(sys.argv[1]).resolve()))
