#!/usr/bin/env python3
"""Generate the Kubernetes types in pkg/k8s from the OpenAPI v3 files of one Kubernetes release.

Without --input the files are downloaded from the release tag. Their SHA-256 is always checked.
To add a kind, add it to KINDS. For a new release, change VERSION, run with --print-hashes and
review the new hashes with the diff.
"""
import argparse
import hashlib
import json
from pathlib import Path
import re
import sys
import textwrap
import urllib.request

VERSION = "v1.38.0"
URL = "https://raw.githubusercontent.com/kubernetes/kubernetes/{version}/api/openapi-spec/v3/{file}"
INPUTS = {
    "api__v1_openapi.json": "ce6d013164ff142312b1bb1117d4671c18ce66b87be7940abcd636f4a165603c",
    "apis__apps__v1_openapi.json": "5eee593af88e1a712290902258432861e27d009a7f36fc3033ac5b121d3ec55f",
    "apis__autoscaling__v2_openapi.json": "7ceb86ecf5b070634996f39f9870c1cc4e4aa3eb9cbc85be8e509a498a7fb53d",
    "apis__batch__v1_openapi.json": "718989488dda4f4cf0c7bbe9e7357eec5667f97e9a10e004f0e49b13d5205467",
    "apis__networking.k8s.io__v1_openapi.json": "82d5bfec502e731609fc00439124ac952870efd578b08224b7d4d2c7491799e9",
    "apis__policy__v1_openapi.json": "6b67440bb23a9f2bf41dcef1f2ea6aebd44e3a079b9e8dc9ea7269bf2a0695f7",
    "apis__rbac.authorization.k8s.io__v1_openapi.json": "8610bf4724fed5077f7915c6e90b684da7d00eb987813ee1402ed660b98330d7",
}
API = "io.k8s.api."
META = "io.k8s.apimachinery.pkg.apis.meta.v1."
KINDS = [
    "apps.v1.DaemonSet", "apps.v1.Deployment", "apps.v1.StatefulSet",
    "autoscaling.v2.HorizontalPodAutoscaler", "batch.v1.CronJob", "batch.v1.Job",
    "core.v1.ConfigMap", "core.v1.PersistentVolumeClaim", "core.v1.Pod", "core.v1.Secret",
    "core.v1.Service", "core.v1.ServiceAccount", "networking.v1.Ingress",
    "networking.v1.NetworkPolicy", "policy.v1.PodDisruptionBudget", "rbac.v1.Role",
    "rbac.v1.RoleBinding",
]
# Schemas with a hand-written Blood type, or that are plain text in JSON.
WRITTEN = {
    META + "ObjectMeta": "marrow.core.ObjectMeta",
    META + "OwnerReference": "marrow.core.OwnerReference",
    META + "ManagedFieldsEntry": "marrow.core.ManagedFieldsEntry",
    META + "Time": "str",
    META + "MicroTime": "str",
    "io.k8s.apimachinery.pkg.api.resource.Quantity": "Quantity",
    "io.k8s.apimachinery.pkg.util.intstr.IntOrString": "IntOrString",
}
# Kinds whose Show is hand-written, because the derived one would print secrets into logs.
CUSTOM_SHOW = {"Secret"}
RESERVED = {"from", "namespace", "type"}
SCALARS = {
    ("string", None): "str", ("string", "byte"): "str", ("string", "date-time"): "str",
    ("boolean", None): "bool", ("integer", "int32"): "i32", ("integer", "int64"): "i64",
}
WIDTH = 100


def stop(message):
    raise SystemExit(f"error: {message}")


def load_inputs(folder, print_hashes):
    documents = []
    for name, expected in INPUTS.items():
        if folder:
            data = (folder / name).read_bytes()
        else:
            with urllib.request.urlopen(URL.format(version=VERSION, file=name), timeout=60) as answer:
                data = answer.read()
        actual = hashlib.sha256(data).hexdigest()
        if print_hashes:
            print(f'    "{name}": "{actual}",')
        elif actual != expected:
            stop(f"{name}: SHA-256 is {actual}, expected {expected}")
        documents.append(json.loads(data))
    return documents


def merge(documents):
    """Every schema by its full name, and the REST resource of every kind."""
    schemas, resources = {}, {}
    for document in documents:
        for name, schema in document["components"]["schemas"].items():
            schemas.setdefault(name, schema)
        for path, item in document["paths"].items():
            match = re.fullmatch(r"/apis?/(?:[^/]+/)?[^/{]+(/namespaces/\{namespace\})?/([a-z]+)", path)
            gvk = item.get("post", {}).get("x-kubernetes-group-version-kind")
            if match and gvk:
                key = gvk["group"], gvk["version"], gvk["kind"]
                if key not in resources or match[1]:
                    resources[key] = match[2], bool(match[1])
    return schemas, resources


def reference(prop):
    """The full name of the schema that `prop` refers to, or None."""
    if len(prop.get("allOf", [])) == 1:
        prop = prop["allOf"][0]
    return prop["$ref"].rsplit("/", 1)[1] if "$ref" in prop else None


def references(node):
    if isinstance(node, dict):
        if "$ref" in node:
            yield node["$ref"].rsplit("/", 1)[1]
        node = list(node.values())
    if isinstance(node, list):
        for value in node:
            yield from references(value)


def reachable(schemas, kinds):
    found, todo = set(), list(kinds)
    while todo:
        name = todo.pop()
        if name in found or name in WRITTEN:
            continue
        found.add(name)
        todo += references(schemas[name])
    return sorted(found)


def short(name):
    return name.rsplit(".", 1)[1]


def snake(name):
    """clusterIPs -> cluster_ips, awsElasticBlockStore -> aws_elastic_block_store."""
    words = re.findall(r"[A-Z]+s(?![a-z])|[A-Z]+(?![a-z])|[A-Z]?[a-z0-9]+", name)
    if "".join(words) != name:
        stop(f"cannot split the field name {name}")
    return "_".join(words).lower()


def camel(name):
    first, *rest = name.split("_")
    return first + "".join(word.capitalize() for word in rest)


def blood_type(prop):
    target = reference(prop)
    if target:
        return WRITTEN.get(target) or short(target)
    kind = prop.get("type")
    if kind == "array":
        return f"Vec<{blood_type(prop['items'])}>"
    if kind == "object":
        value = blood_type(prop["additionalProperties"])
        # Keys come from other people's objects, so both types resist hash flooding.
        maps = {"str": "marrow.core.StringMap", "Quantity": "ResourceList"}
        return maps.get(value) or stop(f"no map type for {value}")
    return SCALARS.get((kind, prop.get("format"))) or stop(f"no Blood type for {prop}")


def comment(text, indent=""):
    lines = []
    for paragraph in text.strip().split("\n"):
        paragraph = " ".join(paragraph.split())
        lines += textwrap.wrap(paragraph, WIDTH - len(indent) - 4, break_long_words=False,
                               break_on_hyphens=False) or [""]
    return [f"{indent}/// {line}".rstrip() for line in lines]


def facts(prop):
    """What the schema says about a field beyond its description."""
    if prop.get("default") not in (None, "", 0, False, {}):
        yield f"API server default: {json.dumps(prop['default'])}."
    if "x-kubernetes-list-type" in prop:
        keys = ", ".join(prop.get("x-kubernetes-list-map-keys", []))
        yield f"List type: {prop['x-kubernetes-list-type']}{f' (keys: {keys})' if keys else ''}."
    if "x-kubernetes-map-type" in prop:
        yield f"Map type: {prop['x-kubernetes-map-type']}."
    if "x-kubernetes-patch-strategy" in prop:
        key = prop.get("x-kubernetes-patch-merge-key")
        yield f"Patch strategy: {prop['x-kubernetes-patch-strategy']}{f' (key: {key})' if key else ''}."


def ident(name):
    blood = snake(name)
    return f"r#{blood}" if blood in RESERVED else blood


def field(name, prop, required):
    attributes = ["default" if required else "omit_empty"]
    if camel(snake(name)) != name:
        attributes.append(f'rename: "{name}"')
    kind = blood_type(prop)
    lines = comment(prop.get("description", "") or f"The API definition does not describe `{name}`.", "    ")
    extra = "\n".join(facts(prop))
    lines += ["    ///", *comment(extra, "    ")] if extra else []
    lines.append(f"    @std.Json({', '.join(attributes)})")
    lines.append(f"    pub {ident(name)}: {kind}," if required else f"    pub {ident(name)}: Option<{kind}> = .None,")
    return lines


def copies(schemas, prop):
    """Whether the Blood type of `prop` holds only numbers and booleans. The linter wants Copy then."""
    target = reference(prop)
    if target:
        return target not in WRITTEN and all(
            copies(schemas, inner) for inner in schemas[target].get("properties", {}).values())
    return prop.get("type") in ("integer", "boolean")


def struct(schemas, full, resource):
    name, schema = short(full), schemas[full]
    properties = dict(schema.get("properties", {}))
    show = "" if name in CUSTOM_SHOW else " std.Show,"
    lines = comment(schema.get("description", "") or f"The API definition does not describe `{name}`.")
    copy = " Copy," if all(copies(schemas, prop) for prop in properties.values()) else ""
    lines += [f"@derive(std.Eq,{show}{copy} std.Default, std.Json)", '@std.Json(rename_all: "camelCase")',
              f"pub struct {name} {{"]
    if resource:
        group, version, plural, namespaced = resource
        lines += ["    /// `apiVersion` and `kind`. Items of a list from the API server have neither.",
                  "    @std.Json(flatten)", "    pub type_meta: marrow.core.TypeMeta,",
                  "    /// Name, namespace, labels and the other standard metadata.",
                  "    pub metadata: marrow.core.ObjectMeta = marrow.core.ObjectMeta {},"]
        for key in ("apiVersion", "kind", "metadata"):
            del properties[key]
    names = [snake(key) for key in properties]
    if len(set(names)) != len(names):
        stop(f"{name} has two fields with the same Blood name")
    required = schema.get("required", [])
    for key, prop in properties.items():
        lines += field(key, prop, key in required)
    lines.append("}")
    if resource:
        api_version = f"{group}/{version}" if group else version
        needed = [(ident(key), blood_type(prop)) for key, prop in properties.items() if key in required]
        parameters = "".join(f", move {key}: {kind}" for key, kind in needed)
        lines += ["", f"/// Constructs a `{name}` from its name and the fields that the API requires.",
                  f"pub fn {name}.new(ns: str, name: str{parameters}) -> {name} {{", f"    {name} {{",
                  f'        type_meta: marrow.core.TypeMeta.new("{api_version}", "{name}"),',
                  "        metadata: marrow.core.ObjectMeta.named(ns, name),",
                  *(f"        {key}: move {key}," for key, _ in needed), "    }", "}",
                  "", f"impl marrow.kube.Resource for {name} {{",
                  f'    fn gvk() -> marrow.core.Gvk {{ marrow.core.Gvk.new("{group}", "{version}", "{name}") }}',
                  f'    fn gvr() -> marrow.core.Gvr {{ marrow.core.Gvr.new("{group}", "{version}", "{plural}") }}',
                  f"    fn is_namespaced() -> bool {{ {str(namespaced).lower()} }}",
                  f"    fn meta(obj: {name}) -> view marrow.core.ObjectMeta {{ obj.metadata }}", "}"]
    return lines


def schema_node(prop, optional):
    """The part of an OpenAPI schema that a CRD can contain, without its description."""
    target = reference(prop)
    if target:
        node = {"$ref": short(target)}
        prop = {key: value for key, value in prop.items() if key != "$ref"}
    else:
        node = {key: prop[key] for key in ("type", "format") if key in prop}
    for key in ("x-kubernetes-list-type", "x-kubernetes-list-map-keys", "x-kubernetes-map-type"):
        if key in prop:
            node[key] = prop[key]
    # The empty value of a required field, of a list item or of an object is no default of the API.
    if optional and prop.get("default") not in (None, {}):
        node["default"] = prop["default"]
    if "items" in prop:
        node["items"] = schema_node(prop["items"], optional=False)
    if "additionalProperties" in prop:
        node["additionalProperties"] = schema_node(prop["additionalProperties"], optional=False)
    return node


def schema_text(schema):
    """The schema of one type as JSON, with one property on each line."""
    compact = {"ensure_ascii": False, "separators": (",", ":")}
    required = schema.get("required", [])
    head = {"type": "object"}
    if "x-kubernetes-map-type" in schema:
        head["x-kubernetes-map-type"] = schema["x-kubernetes-map-type"]
    if required:
        head["required"] = required
    lines = [f"{json.dumps(key)}:{json.dumps(schema_node(prop, optional=key not in required), **compact)}"
             for key, prop in schema.get("properties", {}).items()]
    return json.dumps(head, **compact)[:-1] + ',"properties":{' + ",\n".join(["", *lines])[1:] + "}}"


def type_schemas(schemas, names):
    """The schemas of all types, for a CRD whose spec contains one of them."""
    lines = ["/// The schema of a type as OpenAPI text. `$ref` holds the name of another type.",
             "priv fn schema_text(name: str) -> str {", "    match name {"]
    lines += [f'        "{short(full)}" => r##"{schema_text(schemas[full])}"##' for full in names]
    lines += ['        _ => ""', "    }", "}", ""]
    lines += [f"impl marrow.schema.TypeSchema for {short(full)} "
              f'{{ fn json_schema() -> std.json.Value {{ resolve_type("{short(full)}") }} }}' for full in names]
    return HEADER + "namespace marrow.k8s\n\n" + "\n".join(lines) + "\n"


HEADER = f"""\
// Generated by scripts/k8s_types.py from the OpenAPI v3 definition of Kubernetes {VERSION}. Do not edit.
// The descriptions are Copyright The Kubernetes Authors, licensed under the Apache License 2.0 (see
// LICENSE). They were changed: re-wrapped, and turned into comments on Blood types.
"""


def generate(schemas, resources, kinds):
    """The generated files by name."""
    roots = [API + kind for kind in kinds]
    names = reachable(schemas, roots)
    owners = {}
    for full in names:
        other = owners.setdefault(short(full), full)
        if other != full:
            stop(f"{other} and {full} need different names")
    files, table = {}, {}
    for full in names:
        resource = None
        if full in roots:
            gvk = schemas[full]["x-kubernetes-group-version-kind"][0]
            key = gvk["group"], gvk["version"], gvk["kind"]
            resource = (*key[:2], *resources[key])
            table[full] = resource
        group = "_".join(full.split(".")[-3:-1])
        files.setdefault(f"{group}.blood", [HEADER + "namespace marrow.k8s"]).append(
            "\n".join(struct(schemas, full, resource)))
    files["type_schemas.blood"] = [type_schemas(schemas, names).rstrip("\n")]
    files["generated_tests.blood"] = [fixtures(schemas, names, table)]
    return {name: "\n\n".join(parts) + "\n" for name, parts in files.items()}


# The fixtures below read the schemas on their own and share none of the code above that maps fields
# and types. A field that struct() drops or gives the wrong type therefore fails a Blood test.

FULL = {"int32": 2**31 - 1, "int64": 2**63 - 1, "byte": "AAH/", "date-time": "2026-01-02T03:04:05Z",
        "int-or-string": "25%"}
ZERO = {"int32": 0, "int64": 0, "int-or-string": 0}


def example(schemas, schema, name, zero, depth):
    """A value for `schema`: the largest or the empty one. Below `depth` only a few fields are set."""
    if "allOf" in schema:
        schema = schema["allOf"][0]
    if "$ref" in schema:
        name = schema["$ref"].split("/")[-1]
        schema = schemas[name]
    form = schema.get("format")
    if "oneOf" in schema or schema["type"] in ("string", "integer"):
        if zero:
            return ZERO.get(form, "")
        return FULL.get(form, "250m" if "oneOf" in schema else f"{name} \"é\"")
    if schema["type"] == "boolean":
        return not zero
    if schema["type"] == "array":
        return [] if zero else [example(schemas, schema["items"], name, zero, depth)]
    if "additionalProperties" in schema:
        return {} if zero else {"k/1": example(schemas, schema["additionalProperties"], name, zero, depth)}
    if name.endswith(".FieldsV1"):
        return {} if zero else {"f:spec": {".": {}}}
    properties = schema.get("properties", {})
    wanted = set(properties)
    if depth == 0:
        wanted = set(schema.get("required", [])) or set(list(properties)[:0 if zero else 1])
        if "x-kubernetes-group-version-kind" in schema:
            wanted.add("metadata")  # Always written, as the API server does.
    return {key: example(schemas, value, key, zero, max(depth - 1, 0))
            for key, value in properties.items() if key in wanted}


def without_empty_metadata(value):
    """marrow.core.ObjectMeta leaves out its empty fields, as the API server does."""
    if isinstance(value.get("metadata"), dict):
        value["metadata"] = {}
    return value


def fixtures(schemas, names, table):
    lines = [HEADER + "namespace marrow.k8s"]
    for zero, title in ((False, "keeps every field at its largest value"),
                        (True, "keeps every empty value apart from an absent one")):
        for full in names:
            value = example(schemas, {"$ref": full}, full, zero, 1)
            if zero:
                without_empty_metadata(value)
            if full in table:
                group, version, _, _ = table[full]
                value.update(apiVersion=f"{group}/{version}".lstrip("/"), kind=short(full))
            text = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
            check = "check_round_trip" if full in table else "check_type_json"
            lines.append(f'test "{short(full)} {title}" {{\n'
                         f'    {check}<{short(full)}>(r##"{text}"##)?\n}}')
    return "\n\n".join(lines)


def main():
    root = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--check", action="store_true", help="fail on drift without writing")
    parser.add_argument("--input", type=Path, help="folder with the OpenAPI files, instead of a download")
    parser.add_argument("--print-hashes", action="store_true", help="print the SHA-256 of the files and stop")
    args = parser.parse_args()
    documents = load_inputs(args.input, args.print_hashes)
    if args.print_hashes:
        return
    files = generate(*merge(documents), KINDS)
    package = root / "pkg/k8s"
    marker = HEADER.split(" from ")[0]
    old = {path.name for path in package.glob("*.blood") if path.read_text().startswith(marker)}
    drift = [name for name, text in files.items()
             if not (package / name).exists() or (package / name).read_text() != text]
    stale = sorted(old - set(files))
    if args.check:
        if drift or stale:
            stop(f"run scripts/k8s_types.py; out of date in pkg/k8s: {', '.join(sorted(drift) + stale)}")
        return
    for name in drift:
        (package / name).write_text(files[name])
    for name in stale:
        (package / name).unlink()


if __name__ == "__main__":
    main()
