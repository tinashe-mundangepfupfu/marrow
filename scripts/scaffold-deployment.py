#!/usr/bin/env python3
"""Scaffold Kustomize and Helm for a namespaced Marrow project, with its webhook server if it has one.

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
parser.add_argument("--leader-elect", action="store_true",
                    help="run two replicas that elect a leader through a Lease")
parser.add_argument("--webhook-certs", choices=("cert-manager", "secret"),
                    help="where the webhook certificate comes from: cert-manager in the cluster, or a "
                    "Secret that you create. Required if the project has webhooks")
parser.add_argument("--service-monitor", action="store_true",
                    help="add a ServiceMonitor to deploy/config. Needs the Prometheus operator")
args = parser.parse_args()
project = args.dir.resolve()
target = project / "deploy"
if target.exists() or target.is_symlink():
    parser.error("deploy already exists. Move it aside and review the new scaffold separately.")
cfg = json.loads((project / "marrow.json").read_text())
name = cfg["name"]
if not re.fullmatch(r"[a-z](?:[a-z0-9-]{0,54}[a-z0-9])?", name):
    parser.error("use a lowercase DNS label starting with a letter, at most 56 characters")
if not cfg["apis"] or any(api["scope"] != "Namespaced" for api in cfg["apis"]):
    parser.error("requires namespaced APIs")
crds = sorted({f'{api["plural"]}.{api["group"]}.yaml' for api in cfg["apis"]})
if not all(re.fullmatch(r"[a-z0-9][a-z0-9.-]+\.yaml", f) for f in crds):
    parser.error("invalid CRD name")
hook = f"{name}-webhook"
hook_modes = [mode for mode, key in (("mutating", "defaulting"), ("validating", "validating"))
              if any(webhook.get(key) for webhook in cfg.get("webhooks") or [])]
if hook_modes and not args.webhook_certs:
    parser.error("this project has webhooks, so choose where their certificate comes from: "
                 "--webhook-certs cert-manager, or --webhook-certs secret for a Secret that you create")
if args.webhook_certs and not hook_modes:
    parser.error("--webhook-certs is for projects with webhooks, and this one has none")
if hook_modes and len(hook) > 63:
    parser.error("with webhooks, use a name of at most 55 characters")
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
namespace = f"{name}-system"
role = (source / "rbac/role.yaml").read_text()
metadata = f"metadata:\n  name: {name}-manager-role\n  namespace: {namespace}\n"
if "\nkind: Role\n" not in role or metadata not in role:
    parser.error(f"config/rbac/role.yaml must be a Role {name}-manager-role in {namespace}")
role = role.replace(metadata, f"metadata:\n  name: {name}\n  namespace: {namespace}\n", 1)


def replace(text, original, replacement):
    if text.count(original) != 1:
        parser.error(f"unexpected manifest format, expected exactly one {original!r}")
    return text.replace(original, replacement)


def adapt(path):
    text = path.read_text().replace("marrow-cronjob", name)
    # A base that already elects a leader needs no change.
    if path.name == "deployment.yaml" and args.leader_elect and "- --leader-elect\n" not in text:
        text = replace(text, "  replicas: 1\n", "  replicas: 2\n")
        text = replace(text, "    type: Recreate\n", "    type: RollingUpdate\n    rollingUpdate:\n"
                       "      maxUnavailable: 0\n      maxSurge: 1\n")
        text = replace(text, "            - 0.0.0.0:8081\n",
                       "            - 0.0.0.0:8081\n            - --leader-elect\n")
    return text


def split_once(text, marker):
    if text.count(marker) != 1:
        parser.error(f"unexpected reference chart, expected exactly one {marker!r}")
    start = text.index(marker)
    return text[:start], text[start:]


RELEASE = "{{ .Release.Namespace }}"


def user_roles(ns):
    """Roles to bind to people. Nothing binds them, so installing them grants nothing."""
    apis = sorted({(api["plural"], api["group"]) for api in cfg["apis"]})
    plurals = [plural for plural, _ in apis]
    documents = []
    for plural, group in apis:
        label = plural if plurals.count(plural) == 1 else f"{plural}-{group.replace('.', '-')}"
        for level, verbs in (
                ("admin", ["*"]),
                ("editor", ["create", "delete", "get", "list", "patch", "update", "watch"]),
                ("viewer", ["get", "list", "watch"])):
            documents.append(f"""apiVersion: rbac.authorization.k8s.io/v1
kind: Role
metadata:
  name: {name}-{label}-{level}
  namespace: "{ns}"
rules:
  - apiGroups: ["{group}"]
    resources: ["{plural}"]
    verbs: {json.dumps(verbs)}
  - apiGroups: ["{group}"]
    resources: ["{plural}/status"]
    verbs: ["get"]
""")
    return "---\n".join(documents)


def service_monitor(ns):
    return f"""apiVersion: monitoring.coreos.com/v1
kind: ServiceMonitor
metadata:
  name: {name}
  namespace: "{ns}"
spec:
  selector:
    matchLabels:
      app.kubernetes.io/name: {name}
  endpoints:
    - port: metrics
      path: /metrics
"""


def certificate(ns, secret):
    """The CA outlives the serving certificate, so a renewal does not change what the API server
    has to trust. A self-signed serving certificate would break every write during each renewal."""
    def document(kind, resource, spec):
        return (f"apiVersion: cert-manager.io/v1\nkind: {kind}\nmetadata:\n  name: {resource}\n"
                f'  namespace: "{ns}"\nspec:\n{spec}')
    return "---\n".join((
        document("Issuer", f"{hook}-selfsigned", "  selfSigned: {}\n"),
        document("Certificate", f"{hook}-ca", f"""  isCA: true
  commonName: {name}
  secretName: {hook}-ca
  duration: 87600h
  issuerRef:
    kind: Issuer
    name: {hook}-selfsigned
"""),
        "# To use a CA of your own, change the issuerRef of the Certificate below and remove the rest.\n"
        + document("Issuer", f"{hook}-ca", f"  ca:\n    secretName: {hook}-ca\n"),
        document("Certificate", hook, f"""  secretName: {secret}
  dnsNames:
    - "{hook}.{ns}.svc"
  usages:
    - digital signature
    - key encipherment
    - server auth
  issuerRef:
    kind: Issuer
    name: {hook}-ca
"""),
    ))


def registration(mode, ns):
    """The webhook configuration that the project's code printed, completed for the cluster."""
    path = source / f"webhook/{mode}.yaml"
    text = path.read_text()
    service = f"        name: {hook}\n        namespace: {namespace}\n"
    webhooks = len(re.findall(r"^  - name: ", text, re.M))
    services = re.findall(f"^      service:\n{service}        path: /.*\n        port: 443$", text, re.M)
    if not webhooks or len(services) != webhooks:
        parser.error(f"every webhook in {path} must use the Service {hook} in {namespace} on port 443. "
                     "Correct pkg/reconciler and run 'marrow gen manifests'")
    if args.webhook_certs == "cert-manager":
        annotation = f'    cert-manager.io/inject-ca-from: "{ns}/{hook}"\n'
        if "\n  annotations:\n" in text:
            text = replace(text, "\n  annotations:\n", "\n  annotations:\n" + annotation)
        else:
            text = replace(text, "\nwebhooks:\n", f"\n  annotations:\n{annotation}webhooks:\n")
    if "\n    timeoutSeconds: " not in text:
        timeout = re.search(r"^    timeoutSeconds: .+\n",
                            (root / f"config/webhook/{mode}.yaml").read_text(), re.M)
        text = re.sub(r"^    failurePolicy: .+\n", lambda found: found[0] + timeout[0], text, flags=re.M)
    return text


def registration_template(mode):
    text = registration(mode, RELEASE)
    # Cluster-wide names, so that two namespaces can hold a release.
    text = re.sub(r"^  name: (.+)$", rf"  name: \1-{RELEASE}", text, count=1, flags=re.M)
    text = text.replace(f"        namespace: {namespace}\n", f'        namespace: "{RELEASE}"\n')
    text = text.replace(f"        kubernetes.io/metadata.name: {namespace}\n",
                        f'        kubernetes.io/metadata.name: "{RELEASE}"\n')
    text = text.replace("    clientConfig:\n", "    clientConfig:\n"
                        '      caBundle: {{ include "marrow.webhookCa" . | quote }}\n')
    text = re.sub(r"^    failurePolicy: (.+)$",
                  r'    failurePolicy: {{ default "\1" .Values.webhook.failurePolicy | quote }}',
                  text, flags=re.M)
    kind = f"{mode.capitalize()}WebhookConfiguration"
    resource = re.search(r"^  name: (.+)-\{\{", text, re.M)[1]
    return (f'{{{{- if and .Values.webhook.enabled (include "marrow.webhookRegister" '
            f'(list . "{kind}" "{resource}")) }}}}\n{text}{{{{- end }}}}\n')


REGISTER_HELPERS = """
{{/*
Prints a text if the webhooks are to be registered. Arguments: the root, and the kind and the name
of the configuration without the namespace. The API server rejects writes as soon as a webhook is
registered that does not answer, so the first registration needs a server that is ready. `lookup`
finds nothing without a cluster, as in `helm template`, and then this is not checked.
*/}}
{{- define "marrow.webhookRegister" -}}
{{- $root := index . 0 -}}
{{- $ns := $root.Release.Namespace -}}
{{- $register := toString $root.Values.webhook.register -}}
{{- if not (has $register (list "true" "false")) -}}
{{- fail "set webhook.register to false until the webhook server is ready, then to true. Every upgrade needs it too, because false removes the webhooks" -}}
{{- end -}}
{{- if eq $register "true" -}}
{{- if lookup "v1" "Namespace" "" "kube-system" -}}
{{- $server := lookup "apps/v1" "Deployment" $ns "@HOOK@" -}}
{{- $registered := lookup "admissionregistration.k8s.io/v1" (index . 1) "" (printf "%s-%s" (index . 2) $ns) -}}
{{- if not (or $registered (dig "status" "availableReplicas" 0 $server)) -}}
{{- fail "no replica of @HOOK@ is ready, so registering the webhooks would block writes. Install with webhook.register=false first and wait for it" -}}
{{- end -}}
{{- end -}}
true
{{- end -}}
{{- end -}}

{{/* Without a CA the API server would trust only public ones, and every write would be rejected. */}}
{{- define "marrow.webhookCa" -}}
{{- $ca := toString .Values.webhook.caBundle -}}
{{- if not (contains "-----BEGIN CERTIFICATE-----" (b64dec $ca)) -}}
{{- fail "webhook.register=true needs webhook.caBundle, the CA certificate as base64 PEM" -}}
{{- end -}}
{{- $ca -}}
{{- end -}}
"""


def webhook_values(text):
    """The reference values, with registration as an explicit step and the policy left to the code."""
    text = replace(text, "docs/WEBHOOKS.md. Off by default.", "docs/WEBHOOKS.md in the Marrow checkout.")
    text = replace(text, "  enabled: false\n", """  enabled: true
  # Required, true or false. false runs the server without sending it any request. Set true once the
  # server is ready, and on every upgrade after that: going back to false removes the webhooks.
  register: ""
""")
    start, end = text.index("  # Set exactly one:"), text.index("  # Fail rejects")
    text = text[:start] + """  # Needed to register: the CA certificate as base64 PEM.
  caBundle: ""
""" + text[end:]
    if args.webhook_certs == "cert-manager":
        text = re.sub(r"^  # A kubernetes.io/tls Secret, .+$", "  # The Secret that cert-manager writes.",
                      text, flags=re.M)
    return replace(text, "  failurePolicy: Fail\n",
                   '  # Empty keeps the policy of each webhook in your code.\n  failurePolicy: ""\n')


def label_service(text):
    """A ServiceMonitor finds its Service by label."""
    return replace(text, f"  name: {name}\nspec:\n",
                   f"  name: {name}\n  labels:\n    app.kubernetes.io/name: {name}\nspec:\n")


def write_webhooks(config, chart, directory):
    reference_files = root / "config/webhook"
    for path in reference_files.glob("*.yaml"):
        if path.name in ("kustomization.yaml", "mutating.yaml", "validating.yaml"):
            continue
        text = adapt(path)
        if path.name == "deployment.yaml":
            text = re.sub(r"^          image: .+$", f"          image: {args.image}", text, flags=re.M)
        (config / f"webhook-{path.name}").write_text(text)
        template = f"webhook-{path.name}"
        (chart / "templates" / template).write_text(
            adapt(reference / "templates" / template).split("\n", 1)[1])
    if args.webhook_certs == "cert-manager":
        (config / "webhook-certificate.yaml").write_text(certificate(namespace, f"{hook}-tls"))
        (chart / "templates/webhook-certificate.yaml").write_text(
            "{{- if .Values.webhook.enabled }}\n"
            + certificate(RELEASE, "{{ .Values.webhook.certSecretName | quote }}") + "{{- end }}\n")
    directory.mkdir()
    for mode in hook_modes:
        # The API server refuses this caBundle, so the file cannot be applied without the Kustomization.
        (directory / f"{mode}.yaml").write_text(registration(mode, namespace).replace(
            "    clientConfig:\n",
            '    clientConfig:\n      caBundle: "kustomization.yaml puts ca.crt here"\n'))
        (chart / f"templates/webhook-{mode}.yaml").write_text(registration_template(mode))
    (directory / "kustomization.yaml").write_text(
        f"""# Sends the requests to {hook}. Apply this only when its Pods are ready, because writes fail
# while a registered webhook does not answer. Needs the CA certificate as ca.crt in this directory.
apiVersion: kustomize.config.k8s.io/v1beta1
kind: Kustomization
resources:
""" + "".join(f"  - {mode}.yaml\n" for mode in hook_modes) + """# Only the source of the replacement below. local-config keeps it out of the output.
secretGenerator:
  - name: webhook-ca
    files: [ca.crt]
    options:
      disableNameSuffixHash: true
      annotations:
        config.kubernetes.io/local-config: "true"
replacements:
  # Fails unless ca.crt starts with "-----BEGIN CERTIFICATE-----", for example when it is empty. The
  # delimiter is that text in base64. The result goes nowhere.
  - source:
      kind: Secret
      name: webhook-ca
      fieldPath: data.[ca.crt]
      options:
        delimiter: LS0tLS1CRUdJTiBDRVJUSUZJQ0FURS0tLS0t
        index: 1
    targets:
      - select:
          kind: Secret
          name: webhook-ca
        fieldPaths: [metadata.annotations.checked]
        options:
          create: true
  - source:
      kind: Secret
      name: webhook-ca
      fieldPath: data.[ca.crt]
    targets:
""" + "".join(f"""      - select:
          kind: {mode.capitalize()}WebhookConfiguration
        fieldPaths: [webhooks.*.clientConfig.caBundle]
""" for mode in hook_modes))
    (chart / "templates/NOTES.txt").write_text(f"""{{{{- if not .Values.webhook.enabled }}}}
The webhooks are off: webhook.enabled is false.
{{{{- else if eq (toString .Values.webhook.register) "true" }}}}
The webhooks are registered. Pass webhook.register=true and webhook.caBundle on every upgrade.
{{{{- else }}}}
The webhooks are NOT registered, so nothing is validated or defaulted yet. When the Deployment
{hook} is ready, upgrade with webhook.register=true and webhook.caBundle.
{{{{- end }}}}
""")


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
    # The role is the project's own. Everything else follows the base, whatever it contains.
    for filename in sorted(f.name for f in base.glob("*.yaml")):
        if filename in ("kustomization.yaml", "role.yaml"):
            continue
        spec = adapt(base / filename)
        if filename == "deployment.yaml":
            spec = re.sub(r"^          image: .+$", f"          image: {args.image}", spec, flags=re.M)
        template = adapt(reference / "templates" / filename).split("\n", 1)[1]
        if filename == "service.yaml":
            spec, template = label_service(spec), label_service(template)
        (config / filename).write_text(spec)
        (templates / filename).write_text(template)
    (config / "role.yaml").write_text(role)
    (templates / "role.yaml").write_text(role.replace(
        f"  namespace: {namespace}\n", "  namespace: {{ .Release.Namespace | quote }}\n", 1))
    (config / "namespace.yaml").write_text(
        f"apiVersion: v1\nkind: Namespace\nmetadata:\n  name: {namespace}\n")
    (config / "user-roles.yaml").write_text(user_roles(namespace))
    (templates / "user-roles.yaml").write_text(user_roles(RELEASE))
    if args.service_monitor:
        (config / "service-monitor.yaml").write_text(service_monitor(namespace))
    (templates / "service-monitor.yaml").write_text(
        "{{- if .Values.serviceMonitor.enabled }}\n" + service_monitor(RELEASE) + "{{- end }}\n")
    if hook_modes:
        write_webhooks(config, chart, out / "registration")
    (config / "kustomization.yaml").write_text(json.dumps({
        "apiVersion": "kustomize.config.k8s.io/v1beta1",
        "kind": "Kustomization", "namespace": namespace,
        "resources": sorted(f.name for f in config.glob("*.yaml")),
    }, indent=2) + "\n")
    helpers, _ = split_once((reference / "templates/_helpers.tpl").read_text(), "\n{{/* Without a CA")
    (templates / "_helpers.tpl").write_text(
        helpers + (REGISTER_HELPERS.replace("@HOOK@", hook) if hook_modes else ""))
    (chart / "Chart.yaml").write_text(
        f'apiVersion: v2\nname: {name}\nversion: 0.1.0\nappVersion: "{tag}"\n')
    values, hook_values = split_once(
        adapt(reference / "values.yaml").split("\n", 1)[1], "\n# Admission webhooks")
    values = re.sub(r"^  repository: .+$", f'  repository: "{repository}"', values, flags=re.M)
    values += "\n# Needs the Prometheus operator.\nserviceMonitor:\n  enabled: false\n"
    (chart / "values.yaml").write_text(values + (webhook_values(hook_values) if hook_modes else ""))
    out.rename(target)
print(f"Review {target}/config and {target}/chart before installation.")
if hook_modes:
    print(f"Register the webhooks only when the Pods of {hook} are ready, with {target}/registration or "
          "with webhook.register=true. README.md of the project has the commands.")
