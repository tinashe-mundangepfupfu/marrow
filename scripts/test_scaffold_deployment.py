"""Exercise a fresh operator project with a real CLI. No Kubernetes context required."""
import base64
import http.server
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import threading

ROOT = Path(__file__).resolve().parents[1]
VENDORED = ("core", "schema", "kube", "k8s", "ctrl", "verify", "webhook", "kube_http", "kube_ffitls",
            "ctrl_http")
WEBHOOK_VENDORED = ("webhook_http", "webhook_tls")


def run(*cmd, cwd=None, env=None):
    result = subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True)
    assert result.returncode == 0, f"{cmd} failed:\n{result.stdout}\n{result.stderr}"
    return result.stdout


def fails(*cmd, cwd=None, env=None):
    result = subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True)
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
        assert "        name: widget-op-webhook\n        namespace: widget-op-system\n" in text
    replace(project / "pkg/reconciler/widget_webhook.blood", '"/validate-', '"/changed-')
    assert "validating.yaml" in fails(cli, "gen", "manifests", "--dir", project, "--check")
    run(cli, "gen", "manifests", "--dir", project)
    assert "/changed-" in (project / "config/webhook/validating.yaml").read_text()


def scaffold(cli, project, *options):
    return (sys.executable, ROOT / "scripts/scaffold-deployment.py", "--dir", project, "--cli", cli,
            "--image", IMAGE, *options)


IMAGE = "registry.acme.test/widget:dev"
HOOK, NAMESPACE = "widget-op-webhook", "widget-op-system"
CONFIGURATIONS = {"MutatingWebhookConfiguration", "ValidatingWebhookConfiguration"}
CERT_MANAGER = {("Issuer", f"{HOOK}-selfsigned"), ("Issuer", f"{HOOK}-ca"),
                ("Certificate", f"{HOOK}-ca"), ("Certificate", HOOK)}


def parse(lines, indent=0):
    """Parse the YAML that Kustomize prints: block style, and lists indented like their key."""
    def scalar(text):
        if text == "|":
            block = []
            while lines and (not lines[0].strip() or lines[0].startswith(" " * (indent + 1))):
                block.append(lines.pop(0).strip())
            return "\n".join(block)
        if text[:1] in ('"', "{", "[") or re.fullmatch(r"-?[0-9]+|true|false|null", text):
            return json.loads(text)
        return text[1:-1].replace("''", "'") if text[:1] == "'" else text

    def here():
        return lines and len(lines[0]) - len(lines[0].lstrip()) == indent

    if lines[0][indent:].startswith("- "):
        items = []
        while here() and lines[0][indent:].startswith("- "):
            item = lines[0][indent + 2:]
            if re.match(r"[^\s\"'{\[]+:( |$)", item):
                lines[0] = " " * (indent + 2) + item
                items.append(parse(lines, indent + 2))
            else:
                lines.pop(0)
                items.append(scalar(item))
        return items
    out = {}
    while here() and not lines[0][indent:].startswith("- "):
        key, value = re.fullmatch(r"([^\s:]+):(?: (.*))?", lines.pop(0).strip()).groups()
        if value is not None:
            out[key] = scalar(value)
        else:
            out[key] = parse(lines, len(lines[0]) - len(lines[0].lstrip()))
    assert not lines or len(lines[0]) - len(lines[0].lstrip()) < indent or here(), lines[0]
    return out


def kustomize(directory):
    """Objects by (kind, name). CRDs hold folded text, which `parse` does not know."""
    objects = {}
    for document in run("kubectl", "kustomize", directory).split("\n---\n"):
        if "\nkind: CustomResourceDefinition\n" in document:
            continue
        found = parse(document.rstrip("\n").split("\n"))
        key = found["kind"], found["metadata"]["name"]
        assert key not in objects, key
        objects[key] = found
    return objects


def helm(chart, scratch, *values):
    """Objects of a chart in the namespace team-a. Kustomize brings them into the one form `parse` reads."""
    scratch.mkdir(exist_ok=True)
    (scratch / "all.yaml").write_text(
        run("helm", "template", "w", chart, "--namespace", "team-a", *values))
    (scratch / "kustomization.yaml").write_text("resources: [all.yaml]\n")
    return kustomize(scratch)


def check_server(objects, ns, certs):
    """The Deployment and everything that has to find it."""
    webhook, manager = objects["Deployment", HOOK]["spec"], objects["Deployment", "widget-op"]["spec"]
    pod = webhook["template"]["spec"]
    container, = pod["containers"]
    labels = webhook["template"]["metadata"]["labels"]
    service = objects["Service", HOOK]["spec"]
    policy = objects["NetworkPolicy", HOOK]["spec"]
    for selector in (webhook["selector"]["matchLabels"], service["selector"],
                     policy["podSelector"]["matchLabels"],
                     objects["PodDisruptionBudget", HOOK]["spec"]["selector"]["matchLabels"],
                     pod["topologySpreadConstraints"][0]["labelSelector"]["matchLabels"]):
        assert selector == labels, selector
    assert objects["Service", "widget-op"]["spec"]["selector"] != labels, "the manager's Service"
    for kind, name in objects:
        assert kind in CONFIGURATIONS | {"Namespace"} or objects[kind, name]["metadata"]["namespace"] == ns, name

    assert webhook["replicas"] == 2 and objects["PodDisruptionBudget", HOOK]["spec"]["minAvailable"] == 1
    # Whoever waits for the rollout also waits until the control plane can reach the new Pods.
    assert webhook["minReadySeconds"] == 5
    assert container["image"] == manager["template"]["spec"]["containers"][0]["image"] == IMAGE
    ports = {port["name"]: port["containerPort"] for port in container["ports"]}
    assert ports == {"https": 9443, "health": 8081}
    assert service["ports"] == [{"name": "https", "port": 443, "targetPort": "https"}]
    assert policy["ingress"] == [{"ports": [{"port": "https"}]}]
    assert policy["policyTypes"] == ["Ingress", "Egress"] and "egress" not in policy
    for probe in ("readinessProbe", "livenessProbe"):
        assert container[probe]["httpGet"] == {"path": "/healthz", "port": "health"}
    assert pod["automountServiceAccountToken"] is False and "serviceAccountName" not in pod
    assert pod["securityContext"]["runAsNonRoot"] is True
    assert container["securityContext"] == {"allowPrivilegeEscalation": False, "readOnlyRootFilesystem": True,
                                            "capabilities": {"drop": ["ALL"]}}
    volume, = pod["volumes"]
    mount, = container["volumeMounts"]
    assert volume["name"] == mount["name"] and volume["secret"]["secretName"] == f"{HOOK}-tls"
    assert container["command"] == ["/webhook", f"--cert-path={mount['mountPath']}/tls.crt",
                                    f"--key-path={mount['mountPath']}/tls.key", "--health-addr=0.0.0.0:8081"]

    found = {key for key in objects if key[0] in ("Issuer", "Certificate")}
    assert found == (CERT_MANAGER if certs == "cert-manager" else set()), found
    if certs == "secret":
        return
    serving = objects["Certificate", HOOK]["spec"]
    assert serving["secretName"] == volume["secret"]["secretName"]
    assert serving["dnsNames"] == [f"{HOOK}.{ns}.svc"]
    # From the serving certificate over its issuer to the CA, and from there to the self-signed issuer.
    issuer = objects["Issuer", serving["issuerRef"]["name"]]["spec"]
    authority, = (item["spec"] for key, item in objects.items()
                  if key[0] == "Certificate" and item["spec"]["secretName"] == issuer["ca"]["secretName"])
    assert authority["isCA"] is True
    assert objects["Issuer", authority["issuerRef"]["name"]]["spec"] == {"selfSigned": {}}


def check_registration(objects, server, project, ns, certs, kinds, ca, suffix=""):
    """The configurations against the Service, the CRDs and the routes of the server program."""
    routes = set(re.findall(r"reconciler[.](\w+)_path", (project / "cmd/webhook/main.blood").read_text()))
    assert {key for key in objects if key[0] in CONFIGURATIONS} == {
        (f"{mode}WebhookConfiguration", f"widget-op-{mode.lower()}-webhook-configuration{suffix}")
        for mode in ("Mutating", "Validating")}
    called = set()
    for (kind, _), item in objects.items():
        if kind not in CONFIGURATIONS:
            continue
        annotations = item["metadata"].get("annotations", {})
        if certs == "cert-manager":
            assert annotations == {"cert-manager.io/inject-ca-from": f"{ns}/{HOOK}"}, annotations
            assert ("Certificate", HOOK) in server
        else:
            assert annotations == {}, annotations
        assert len(item["webhooks"]) == len(kinds)
        for webhook, api in zip(item["webhooks"], kinds):
            verb = "mutate" if kind.startswith("Mutating") else "validate"
            assert webhook["name"] == f"{verb[0]}{api}.apps.acme.test"
            client = webhook["clientConfig"]
            assert base64.b64decode(re.sub(r"\s", "", client["caBundle"]), validate=True) == ca
            assert client["service"] == {
                "name": HOOK, "namespace": ns, "path": f"/{verb}-apps-acme-test-v1-{api}",
                "port": server["Service", HOOK]["spec"]["ports"][0]["port"]}
            called.add(f"{api}_{verb}")
            rule, = webhook["rules"]
            assert rule == {"apiGroups": ["apps.acme.test"], "apiVersions": ["v1"],
                            "operations": ["CREATE", "UPDATE"], "resources": [f"{api}s"]}
            assert (project / f"config/crd/{api}s.apps.acme.test.yaml").is_file()
            assert webhook["namespaceSelector"] == {"matchLabels": {"kubernetes.io/metadata.name": ns}}
            assert webhook["failurePolicy"] == "Fail" and webhook["timeoutSeconds"] == 5
            assert "deletionTimestamp" in webhook["matchConditions"][0]["expression"]
    assert called == routes, (called, routes)


CA = b"-----BEGIN CERTIFICATE-----\n" + base64.encodebytes(bytes(range(256)) * 4) + b"-----END CERTIFICATE-----\n"
CA_VALUE = ("--set-string", f"webhook.caBundle={base64.b64encode(CA).decode()}")
REGISTER = ("--set", "webhook.register=true")


def check_kustomize_webhooks(project, certs, kinds):
    deploy = project / "deploy"
    server = kustomize(deploy / "config")
    assert not CONFIGURATIONS & {kind for kind, _ in server}, "applied before the server is ready"
    check_server(server, NAMESPACE, certs)
    registration, ca = deploy / "registration", deploy / "registration/ca.crt"
    assert "ca.crt: no such file" in fails("kubectl", "kustomize", registration)
    for wrong in (b"", b"-----BEGIN PRIVATE KEY-----\n"):
        ca.write_bytes(wrong)
        assert "is out of bounds" in fails("kubectl", "kustomize", registration)
    # One CA, and two of them during a rotation.
    for bundle in (CA + CA, CA):
        ca.write_bytes(bundle)
        objects = kustomize(registration)
        assert {kind for kind, _ in objects} == CONFIGURATIONS, "only the configurations"
        check_registration(objects, server, project, NAMESPACE, certs, kinds, bundle)
    for mode in ("mutating", "validating"):
        # Applied alone, the API server refuses the file: this is not base64.
        placeholder = re.search(r'caBundle: "(.+)"', (registration / f"{mode}.yaml").read_text())[1]
        assert " " in placeholder


def check_helm_webhooks(project, certs, kinds, scratch):
    chart = project / "deploy/chart"
    run("helm", "lint", chart)
    template = ("helm", "template", "w", chart, "--namespace", "team-a")
    assert "set webhook.register to false until" in fails(*template)
    assert "set webhook.register to false until" in fails(*template, "--set", "webhook.register=yes")
    assert "needs webhook.caBundle" in fails(*template, *REGISTER)
    assert "needs webhook.caBundle" in fails(*template, *REGISTER, "--set", "webhook.caBundle=Q0E=")
    server = helm(chart, scratch, "--set", "webhook.register=false")
    assert not CONFIGURATIONS & {kind for kind, _ in server}
    check_server(server, "team-a", certs)
    objects = helm(chart, scratch, *REGISTER, *CA_VALUE)
    check_server(objects, "team-a", certs)
    check_registration(objects, objects, project, "team-a", certs, kinds, CA, "-team-a")
    assert NAMESPACE not in run(*template, *REGISTER, *CA_VALUE)
    off = helm(chart, scratch, "--set", "webhook.enabled=false")
    assert not [name for _, name in off if name.startswith(HOOK)]
    options = ("--set", "webhook.failurePolicy=Ignore,webhook.replicaCount=1,serviceMonitor.enabled=true",
               "--set", "webhook.allowFrom[0].ipBlock.cidr=10.0.0.0/16", "--set", "webhook.certSecretName=own")
    changed = helm(chart, scratch, *REGISTER, *CA_VALUE, *options)
    assert {webhook["failurePolicy"] for key, item in changed.items() if key[0] in CONFIGURATIONS
            for webhook in item["webhooks"]} == {"Ignore"}
    assert ("PodDisruptionBudget", HOOK) not in changed
    assert changed["NetworkPolicy", HOOK]["spec"]["ingress"][0]["from"] == [{"ipBlock": {"cidr": "10.0.0.0/16"}}]
    assert changed["Deployment", HOOK]["spec"]["template"]["spec"]["volumes"][0]["secret"]["secretName"] == "own"
    if certs == "cert-manager":
        assert changed["Certificate", HOOK]["spec"]["secretName"] == "own"
    check_service_monitor(changed)


def check_service_monitor(objects):
    monitor = objects["ServiceMonitor", "widget-op"]["spec"]
    service = objects["Service", "widget-op"]
    assert monitor["selector"]["matchLabels"] == service["metadata"]["labels"]
    assert monitor["endpoints"] == [{"path": "/metrics", "port": service["spec"]["ports"][0]["name"]}]
    assert "labels" not in objects["Service", HOOK]["metadata"], "would be scraped too"


def check_user_roles(objects, plurals):
    roles = {key[1]: item["rules"] for key, item in objects.items()
             if key[0] == "Role" and key[1] != "widget-op"}
    assert set(roles) == {f"widget-op-{plural}-{level}" for plural in plurals
                          for level in ("admin", "editor", "viewer")}
    for plural in plurals:
        for level, verbs in (("admin", {"*"}), ("viewer", {"get", "list", "watch"}), (
                "editor", {"create", "delete", "get", "list", "patch", "update", "watch"})):
            rules = roles[f"widget-op-{plural}-{level}"]
            assert [(rule["apiGroups"], rule["resources"]) for rule in rules] == [
                (["apps.acme.test"], [plural]), (["apps.acme.test"], [f"{plural}/status"])]
            assert set(rules[0]["verbs"]) == verbs and rules[1]["verbs"] == ["get"]


class FakeApi(http.server.BaseHTTPRequestHandler):
    """Answers what Helm asks before it installs: discovery, and the objects in `objects` by path."""
    objects = {}
    kinds = {
        "v1": ["Namespace", "Service", "ServiceAccount"],
        "apps/v1": ["Deployment"],
        "policy/v1": ["PodDisruptionBudget"],
        "networking.k8s.io/v1": ["NetworkPolicy"],
        "rbac.authorization.k8s.io/v1": ["Role", "RoleBinding"],
        "admissionregistration.k8s.io/v1": sorted(CONFIGURATIONS),
        "cert-manager.io/v1": ["Certificate", "Issuer"],
    }

    def log_message(self, *_):
        pass

    def do_GET(self):
        path = self.path.split("?")[0]
        version = re.sub("^/apis?/", "", path)
        body = self.objects.get(path)
        if path == "/version":
            body = {"major": "1", "minor": "34", "gitVersion": "v1.34.0"}
        elif path == "/api":
            body = {"kind": "APIVersions", "versions": ["v1"]}
        elif path == "/apis":
            body = {"kind": "APIGroupList", "apiVersion": "v1", "groups": [
                {"name": group.split("/")[0], "versions": [{"groupVersion": group, "version": "v1"}],
                 "preferredVersion": {"groupVersion": group, "version": "v1"}}
                for group in self.kinds if "/" in group]}
        elif version in self.kinds:
            body = {"kind": "APIResourceList", "apiVersion": "v1", "groupVersion": version, "resources": [
                {"name": re.sub("y$", "ie", kind.lower()) + "s", "singularName": "", "kind": kind,
                 "namespaced": kind != "Namespace" and kind not in CONFIGURATIONS, "verbs": ["get"]}
                for kind in self.kinds[version]]}
        data = json.dumps(body or {"kind": "Status", "apiVersion": "v1", "status": "Failure",
                                   "reason": "NotFound", "code": 404}).encode()
        self.send_response(200 if body else 404)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def check_first_registration(chart, scratch):
    """With a cluster, the chart registers webhooks for the first time only when a replica is ready."""
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeApi)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    scratch.mkdir(exist_ok=True)
    config = scratch / "kubeconfig"
    config.write_text(json.dumps({
        "apiVersion": "v1", "kind": "Config", "current-context": "fake",
        "clusters": [{"name": "fake", "cluster": {"server": f"http://127.0.0.1:{server.server_port}"}}],
        "users": [{"name": "fake", "user": {}}],
        "contexts": [{"name": "fake", "context": {"cluster": "fake", "user": "fake"}}]}))
    env = {"PATH": os.environ["PATH"], "HOME": str(scratch), "KUBECONFIG": str(config)}
    render = ("helm", "template", "w", chart, "--namespace", "team-a", "--dry-run=server",
              "--disable-openapi-validation")
    register = (*render, *REGISTER, *CA_VALUE)

    def owned(name):
        return {"name": name, "labels": {"app.kubernetes.io/managed-by": "Helm"}, "annotations": {
            "meta.helm.sh/release-name": "w", "meta.helm.sh/release-namespace": "team-a"}}

    def deployment(available):
        FakeApi.objects[f"/apis/apps/v1/namespaces/team-a/deployments/{HOOK}"] = {
            "apiVersion": "apps/v1", "kind": "Deployment", "metadata": owned(HOOK),
            "status": {"availableReplicas": available} if available else {}}

    FakeApi.objects = {"/api/v1/namespaces/kube-system": {
        "apiVersion": "v1", "kind": "Namespace", "metadata": {"name": "kube-system"}}}
    try:
        run(*render, "--set", "webhook.register=false", env=env)
        assert "no replica of widget-op-webhook is ready" in fails(*register, env=env)
        deployment(0)
        assert "no replica of widget-op-webhook is ready" in fails(*register, env=env)
        deployment(1)
        run(*register, env=env)
        # Registered already: an upgrade has to work while the server is down, to repair it.
        deployment(0)
        for kind in sorted(CONFIGURATIONS):
            assert "no replica of widget-op-webhook is ready" in fails(*register, env=env)
            mode = kind.lower().removesuffix("webhookconfiguration")
            name = f"widget-op-{mode}-webhook-configuration-team-a"
            FakeApi.objects[f"/apis/admissionregistration.k8s.io/v1/{kind.lower()}s/{name}"] = {
                "apiVersion": "admissionregistration.k8s.io/v1", "kind": kind, "metadata": owned(name)}
        run(*register, env=env)
        # cert-manager added its next CA. Helm would fail if the chart asked for another value.
        given, live = CA_VALUE[1].split("=", 1)[1], base64.b64encode(CA + CA).decode()
        registered = [item for path, item in FakeApi.objects.items() if "/admissionregistration" in path]
        for injected in (False, True):
            for item in registered:
                item["webhooks"] = [{"clientConfig": {"caBundle": live}}]
                if injected:
                    item["metadata"]["annotations"]["cert-manager.io/inject-ca-from"] = f"team-a/{HOOK}"
            found = set(re.findall(r'caBundle: "(.+)"', run(*register, env=env)))
            assert found == {live if injected else given}, found
    finally:
        server.shutdown()


def check_webhook_readme(project):
    """The names in the commands of the README are those of the generated objects."""
    readme = (project / "README.md").read_text()
    for required in (f"subjectAltName=DNS:{HOOK}.{NAMESPACE}.svc ", f"create secret tls {HOOK}-tls ",
                     f"certificate/{HOOK} ", f"get secret {HOOK}-tls "):
        assert readme.count(required) == 1, required
    for required in (f"rollout status deployment/{HOOK} ", "apply -k deploy/registration\n",
                     "--webhook-certs secret\n", "--webhook-certs cert-manager\n"):
        assert required in readme, required
    urls = re.findall(r"https://\S+/cert-manager\.yaml", readme)
    pinned = re.findall(r"https://\S+/cert-manager\.yaml", (ROOT / "scripts/ci-tools.sh").read_text())
    assert len(urls) == 1 and urls == pinned, (urls, pinned)
    for block in re.findall(r"^```sh\n(.*?)^```$", readme, re.M | re.S):
        if "deploy/registration\n" in block:
            assert block.index(f"rollout status deployment/{HOOK}") < block.index("apply -k deploy/registration")


def check_webhook_deployment(cli, project, scratch):
    """Both certificate modes, with one API and then with two."""
    project.mkdir()
    run(cli, "init", "--domain", "acme.test", "--name", "widget-op", "--dir", project)
    kinds = []
    for kind in ("Widget", "Gadget"):
        api = ("--group", "apps", "--version", "v1", "--kind", kind, "--dir", project)
        run(cli, "create", "api", *api)
        run(cli, "create", "webhook", *api)
        if not kinds:
            vendor(project, (*VENDORED, *WEBHOOK_VENDORED))
        kinds.append(kind.lower())
        run(cli, "gen", "manifests", "--dir", project)
        assert "choose where their certificate comes from" in fails(*scaffold(cli, project))
        assert not (project / "deploy").exists()
        for certs in ("cert-manager", "secret"):
            run(*scaffold(cli, project, "--webhook-certs", certs, "--service-monitor"))
            check_kustomize_webhooks(project, certs, kinds)
            check_helm_webhooks(project, certs, kinds, scratch)
            objects = kustomize(project / "deploy/config")
            check_user_roles(objects, [f"{name}s" for name in kinds])
            check_service_monitor(objects)
            check_first_registration(project / "deploy/chart", scratch)
            (project / "deploy").rename(project / f"deploy-{len(kinds)}-{certs}")
        check_webhook_readme(project)

    # The server listens behind one Service, so a webhook that names another one is refused.
    code = project / "pkg/reconciler/widget_webhook.blood"
    good = code.read_text()
    code.write_text(good.replace(f'"{HOOK}"', '"elsewhere"'))
    run(cli, "gen", "manifests", "--dir", project)
    assert f"must use the Service {HOOK}" in fails(*scaffold(cli, project, "--webhook-certs", "secret"))
    code.write_text(good)
    run(cli, "gen", "manifests", "--dir", project)


def check_project_tools(cli, project):
    run("blood", "check", cwd=project)
    run("blood", "lint", cwd=project)
    assert "verify: PASS" in run(cli, "verify", "--dir", project)
    assert "Summary: OK" in run(cli, "doctor", "--dir", project)


def render_deployment(project):
    """Return the Kustomize and the Helm output of deploy/."""
    deploy = project / "deploy"
    assert "webhook" not in (deploy / "chart/values.yaml").read_text()
    assert "webhook" not in (deploy / "chart/templates/_helpers.tpl").read_text()
    assert not (deploy / "registration").exists()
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
    assert "this one has none" in fails(*cmd, "--webhook-certs", "secret")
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
        check_webhook_deployment(cli, Path(tmp).resolve() / "hooks", Path(tmp).resolve() / "rendered")
        check_stub_manager(cli, Path(tmp).resolve() / "empty")
    print("Fresh project manager, manifests, verify, doctor, Kustomize and Helm scaffold passed")


if __name__ == "__main__":
    check_scaffold(str(Path(sys.argv[1]).resolve()))
