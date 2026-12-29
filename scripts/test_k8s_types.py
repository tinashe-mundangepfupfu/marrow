#!/usr/bin/env python3
"""Offline tests of scripts/k8s_types.py with a small API definition."""
import contextlib
import io
import json
from pathlib import Path
import runpy
import sys
import tempfile
import unittest
from unittest.mock import patch

SCRIPT = Path(__file__).with_name("k8s_types.py")
tool = runpy.run_path(str(SCRIPT))
REF = "#/components/schemas/"
WIDGET = "io.k8s.api.apps.v1.Widget"
SPEC = "io.k8s.api.apps.v1.WidgetSpec"
PORT = "io.k8s.api.core.v1.Port"


def ref(name):
    return {"allOf": [{"$ref": REF + name}], "default": {}, "description": f"the {name.rsplit('.')[-1]}"}


def document():
    text = {"type": "string", "description": "text"}
    return {
        "paths": {
            "/apis/apps/v1/widgets": {"post": {}},
            "/apis/apps/v1/namespaces/{namespace}/widgets": {"post": {"x-kubernetes-group-version-kind": {
                "group": "apps", "version": "v1", "kind": "Widget"}}},
        },
        "components": {"schemas": {
            WIDGET: {
                "description": "A Widget.", "type": "object", "required": ["spec"],
                "x-kubernetes-group-version-kind": [{"group": "apps", "version": "v1", "kind": "Widget"}],
                "properties": {"apiVersion": text, "kind": text, "spec": ref(SPEC),
                               "metadata": ref(tool["META"] + "ObjectMeta")},
            },
            SPEC: {
                "description": "The spec.", "type": "object", "required": ["type"],
                "properties": {
                    "type": text,
                    "clusterIPs": {"type": "array", "items": {"type": "string"}, "description": "two\nlines",
                                   "x-kubernetes-list-type": "set"},
                    "ports": {"type": "array", "items": {"$ref": REF + PORT}, "description": "ports",
                              "x-kubernetes-list-type": "map", "x-kubernetes-list-map-keys": ["port", "protocol"],
                              "x-kubernetes-patch-strategy": "merge", "x-kubernetes-patch-merge-key": "port"},
                    "data": {"type": "object", "additionalProperties": {"type": "string", "format": "byte"},
                             "description": "data"},
                },
            },
            PORT: {
                "type": "object", "required": ["port"], "description": "A port.",
                "properties": {"port": {"type": "integer", "format": "int32", "description": "port"},
                               "big": {"type": "integer", "format": "int64", "description": "big"},
                               "on": {"type": "boolean", "description": "on", "default": True}},
            },
            tool["META"] + "ObjectMeta": {"type": "object", "properties": {}},
        }},
    }


APPS = '''namespace marrow.k8s

/// A Widget.
@derive(std.Eq, std.Show, std.Default, std.Json)
@std.Json(rename_all: "camelCase")
pub struct Widget {
    /// `apiVersion` and `kind`. Items of a list from the API server have neither.
    @std.Json(flatten)
    pub type_meta: marrow.core.TypeMeta,
    /// Name, namespace, labels and the other standard metadata.
    pub metadata: marrow.core.ObjectMeta = marrow.core.ObjectMeta {},
    /// the WidgetSpec
    @std.Json(default)
    pub spec: WidgetSpec,
}

/// Constructs a `Widget` from its name and the fields that the API requires.
pub fn Widget.new(ns: str, name: str, move spec: WidgetSpec) -> Widget {
    Widget {
        type_meta: marrow.core.TypeMeta.new("apps/v1", "Widget"),
        metadata: marrow.core.ObjectMeta.named(ns, name),
        spec: move spec,
    }
}

impl marrow.kube.Resource for Widget {
    fn gvk() -> marrow.core.Gvk { marrow.core.Gvk.new("apps", "v1", "Widget") }
    fn gvr() -> marrow.core.Gvr { marrow.core.Gvr.new("apps", "v1", "widgets") }
    fn is_namespaced() -> bool { true }
    fn meta(obj: Widget) -> view marrow.core.ObjectMeta { obj.metadata }
}

/// The spec.
@derive(std.Eq, std.Show, std.Default, std.Json)
@std.Json(rename_all: "camelCase")
pub struct WidgetSpec {
    /// text
    @std.Json(default)
    pub r#type: str,
    /// two
    /// lines
    ///
    /// List type: set.
    @std.Json(omit_empty, rename: "clusterIPs")
    pub cluster_ips: Option<Vec<str>> = .None,
    /// ports
    ///
    /// List type: map (keys: port, protocol).
    /// Patch strategy: merge (key: port).
    @std.Json(omit_empty)
    pub ports: Option<Vec<Port>> = .None,
    /// data
    @std.Json(omit_empty)
    pub data: Option<marrow.core.StringMap> = .None,
}
'''
CORE = '''namespace marrow.k8s

/// A port.
@derive(std.Eq, std.Show, Copy, std.Default, std.Json)
@std.Json(rename_all: "camelCase")
pub struct Port {
    /// port
    @std.Json(default)
    pub port: i32,
    /// big
    @std.Json(omit_empty)
    pub big: Option<i64> = .None,
    /// on
    ///
    /// API server default: true.
    @std.Json(omit_empty)
    pub on: Option<bool> = .None,
}
'''


SCHEMAS = '''namespace marrow.k8s

/// The schema of a type as OpenAPI text. `$ref` holds the name of another type.
priv fn schema_text(name: str) -> str {
    match name {
        "Widget" => r##"{"type":"object","required":["spec"],"properties":{
"apiVersion":{"type":"string"},
"kind":{"type":"string"},
"spec":{"$ref":"WidgetSpec"},
"metadata":{"$ref":"ObjectMeta"}}}"##
        "WidgetSpec" => r##"{"type":"object","required":["type"],"properties":{
"type":{"type":"string"},
"clusterIPs":{"type":"array","x-kubernetes-list-type":"set","items":{"type":"string"}},
"ports":{"type":"array","x-kubernetes-list-type":"map","x-kubernetes-list-map-keys":["port","protocol"],"items":{"$ref":"Port"}},
"data":{"type":"object","additionalProperties":{"type":"string","format":"byte"}}}}"##
        "Port" => r##"{"type":"object","required":["port"],"properties":{
"port":{"type":"integer","format":"int32"},
"big":{"type":"integer","format":"int64"},
"on":{"type":"boolean","default":true}}}"##
        _ => ""
    }
}

impl marrow.schema.TypeSchema for Widget { fn json_schema() -> std.json.Value { resolve_type("Widget") } }
impl marrow.schema.TypeSchema for WidgetSpec { fn json_schema() -> std.json.Value { resolve_type("WidgetSpec") } }
impl marrow.schema.TypeSchema for Port { fn json_schema() -> std.json.Value { resolve_type("Port") } }
'''


class K8sTypesTest(unittest.TestCase):
    def generate(self, source):
        return tool["generate"](*tool["merge"]([source]), ["apps.v1.Widget"])

    def test_generated_text(self):
        files = self.generate(document())
        self.assertEqual({"apps_v1.blood", "core_v1.blood", "generated_tests.blood", "type_schemas.blood"}, set(files))
        self.assertEqual(tool["HEADER"] + APPS, files["apps_v1.blood"])
        self.assertEqual(tool["HEADER"] + CORE, files["core_v1.blood"])
        self.assertEqual(tool["HEADER"] + SCHEMAS, files["type_schemas.blood"])
        self.assertIn('{"port":2147483647,"big":9223372036854775807,"on":true}', files["generated_tests.blood"])

    def test_refuses_what_it_cannot_translate(self):
        for change, message in (
            (lambda s: s[SPEC]["properties"].update(x={"type": "number"}), "no Blood type"),
            (lambda s: s[SPEC]["properties"].update(cluster_ips={"type": "string"}), "cannot split"),
            (lambda s: s[SPEC]["properties"].update(p=ref("io.k8s.api.batch.v1.Port"))
             or s.update({"io.k8s.api.batch.v1.Port": s[PORT]}), "need different names"),
        ):
            source = document()
            change(source["components"]["schemas"])
            with self.assertRaisesRegex(SystemExit, message):
                self.generate(source)

    def test_defaults_of_optional_fields_only(self):
        source = document()
        properties = source["components"]["schemas"][PORT]["properties"]
        properties["port"]["default"] = 0
        properties["big"]["default"] = 0
        text = self.generate(source)["type_schemas.blood"]
        self.assertIn('"port":{"type":"integer","format":"int32"}', text)
        self.assertIn('"big":{"type":"integer","format":"int64","default":0}', text)

    def test_field_names(self):
        for wire, blood in (("clusterIPs", "cluster_ips"), ("imageID", "image_id"), ("runAsUser", "run_as_user"),
                            ("nonResourceURLs", "non_resource_urls"), ("fsGroup", "fs_group"),
                            ("awsElasticBlockStore", "aws_elastic_block_store")):
            self.assertEqual(blood, tool["snake"](wire))

    def test_input_with_another_hash_is_refused(self):
        with tempfile.TemporaryDirectory() as folder:
            for name in tool["INPUTS"]:
                (Path(folder) / name).write_text(json.dumps(document()))
            with self.assertRaisesRegex(SystemExit, "SHA-256"):
                tool["load_inputs"](Path(folder), False)

    def test_check_reports_drift_and_leftovers_without_writing(self):
        with tempfile.TemporaryDirectory() as folder:
            package = Path(folder) / "pkg/k8s"
            package.mkdir(parents=True)
            patches = {"load_inputs": lambda *_: [document()], "KINDS": ["apps.v1.Widget"],
                       "__file__": str(Path(folder) / "scripts/k8s_types.py")}

            def run(*options):
                with patch.dict(tool["main"].__globals__, patches), patch.object(
                    sys, "argv", ["k8s_types.py", *options]
                ), contextlib.redirect_stdout(io.StringIO()):
                    tool["main"]()

            with self.assertRaisesRegex(SystemExit, "apps_v1.blood, core_v1.blood"):
                run("--check")
            self.assertEqual([], list(package.iterdir()))
            run()
            run("--check")
            written = package / "core_v1.blood"
            written.write_text(written.read_text().replace("i32", "i64"))
            (package / "old_v1.blood").write_text(tool["HEADER"])
            (package / "ours.blood").write_text("namespace marrow.k8s\n")
            with self.assertRaisesRegex(SystemExit, "core_v1.blood, old_v1.blood"):
                run("--check")
            run()
            run("--check")
            self.assertEqual({"apps_v1.blood", "core_v1.blood", "generated_tests.blood", "ours.blood", "type_schemas.blood"},
                             {path.name for path in package.iterdir()})


if __name__ == "__main__":
    unittest.main()
