# CRD schemas from Blood types

`Schema.of<T>()` makes the CRD schema from the type that your operator reads. You write a field once.

```blood
/// How many copies may run.
pub type Replicas = u32 where self >= 1 && self <= 50
pub type HostName = str where std.text.char_count(self) >= 1 && std.text.char_count(self) <= 253

@derive(std.Eq, std.Show, std.Json, marrow.schema.TypeSchema)
@std.Json(rename_all: "camelCase")
pub struct WebSpec {
    /// Name under which the site is served.
    pub host: HostName,
    /// Number of pods.
    pub replicas: Replicas = 2,
    /// Arguments of the container.
    @std.Json(omit_empty)
    pub args: Vec<str> = [],
}

pub fn web_spec_schema() -> marrow.schema.Schema {
    marrow.schema.Schema.of<WebSpec>()
        .at("host") { move f => f.pattern("^[a-z0-9.-]+$").immutable() }
}
```

The type and every struct and enum in it need `std.Json` and `marrow.schema.TypeSchema`. Mistakes do not stop the chain. `CrdSpec.validate`, `CrdSpec.to_yaml` and therefore `marrow gen manifests` report them with the path of the field.

## What comes from the type

| In the CRD | From |
|---|---|
| Names, types, nested objects, lists, maps | The fields and `@std.Json(rename, rename_all, flatten, transparent)` |
| `enum` | An enum without data. If every variant has data, an object with exactly one property |
| `description` | The doc comment of the field, otherwise that of its type |
| `minimum`, `maximum`, `format` | The integer type and refinements. The format is `int32` if every allowed value fits, and `float` for an `f32` |
| `minLength`, `maxLength` | Refinements of the text length |
| `required` | A field without a default that is no `Option`. If the spec has one, the spec itself is required |
| `nullable` | An `Option` without `omit_empty`, because it is written as `null` |
| `default` | See [Defaults](#defaults) |

## Refinements

The CRD and the operator refuse the same values, because both rules come from the type. The API server is stricter in two places: it refuses a `u64` above 9223372036854775807, and it compares an `f32` before the operator rounds it.

| Rule | In the CRD |
|---|---|
| `self >= 1`, `self > 0`, `self <= 50`, `self < 51`, `self == 7`, also with the number first | `minimum`, `maximum` |
| The same on `f64` with whole numbers, for example `self > 0.0` | `minimum`, `maximum`, with `exclusiveMinimum` for `>` |
| `>=`, `<=` and `==` on `f32` with whole numbers | `minimum`, `maximum` |
| `std.text.char_count(self) <= 63` | `maxLength`, `minLength` |
| Several of these joined with `&&` | All of them |

Everything else is an error: whole numbers beyond 2^53, which the API server would round, `\|\|`, `!=`, `!`, `%`, calculations, fractions such as `0.5`, named constants such as `self <= MAX` (Blood shows the name, not the value), and functions of your own. Blood hides a rule that calls a method, such as `self.len() <= 63` or `self.starts_with("a")`. `len` would also be wrong: it counts bytes, and Kubernetes counts characters.

For such a rule, say the same thing yourself and confirm it. Marrow cannot check that the two agree.

```blood
.at("size") { move f => f.cel("self % 2 == 0", "must be even").covers_rule() }
```

If a *required* field has such a rule, Marrow cannot find out the defaults of the other fields. The error then asks for `Schema.from_example(WebSpec { host: .. })`, with only the required fields set.

Limits of Blood 0.0.30:

- `Vec` cannot be refined. Use `.at("ports") { move f => f.max_items(10) }`.
- A refined text, and a rule with `||` or `%`, cannot have a default. Make the field required, or use a plain type and `.at(..)`.
- `Option<Replicas>` and `Vec<Replicas>` do not compile. Wrap the refined type in a struct with one field and `@std.Json(transparent)`. The bounds then follow it into lists, maps and options.

## Defaults

The API server writes a default into the stored object, when the object is created or changed. So:

- Users see it with `kubectl get -o yaml`.
- A new field with a default also appears in old objects when they are read.
- If you change a default later, objects that already store the old one keep it. The operator cannot tell a stored default from a value that the user chose.

A default of the type goes into the CRD if the type would write it into JSON. The user then sees the value that the operator uses. It does not go in if the field is empty and has `@std.Json(omit_empty)`, which says that empty and missing are the same.

- `.at("replicas") { move f => f.without_defaults() }` keeps a default out. The operator still uses it, and a new version of the operator can change it for all objects that do not set the field.
- `.require("image")` makes a field required although the type has a default.
- Use `Schema.of<WebStatus>().without_defaults()` for a status. Only the operator writes it.

A field with `.immutable()` should have no default. Otherwise an object that does not set the field stores the default, and nobody can set it later. For an empty text, use `@std.Json(omit_empty)`.

A default that breaks a rule of its own field is an error, because the API server refuses such a CRD.

## What a type cannot say

`.at(path)` changes one place. Names are those in the JSON, `[]` stands for the items of a list and `.*` for the values of a map: `ports[].name`, `limits.*`.

| Kubebuilder marker | Marrow |
|---|---|
| Field types, `Enum`, `Minimum`, `Maximum`, `MinLength`, `MaxLength`, `Required`, `Optional`, `default` | From the type |
| `ExclusiveMinimum`, `ExclusiveMaximum` | From the type, or `.exclusive_minimum()`, `.exclusive_maximum()` |
| `Pattern`, `Format` | `.pattern(..)`, `.format(..)` |
| `XValidation`, `+k8s:immutable` | `.cel(rule, message)`, `.cel_rule(..)`, `.immutable()` |
| `MinItems`, `MaxItems`, `MinProperties`, `MaxProperties` | `.min_items(..)`, `.max_items(..)`, `.min_properties(..)`, `.max_properties(..)` |
| `listType`, `listMapKey`, `mapType`, `structType` | `.list_type(.Map).list_map_keys([..])`, `.map_type(.Atomic)`. `Vec<marrow.core.Condition>` has its key already |
| `nullable` | From the type, or `.nullable()` |
| `XIntOrString` | `marrow.k8s.IntOrString` as the type of the field |
| `Schemaless`, `PreserveUnknownFields` | `std.json.Value` as the type of the field, or `.preserve_unknown_fields()` |
| `EmbeddedResource` | `.at(..) { move _f => Schema.embedded_resource() }` |
| `Type` | `.at(..)` with a schema of your own |
| `ExactlyOneOf` | An enum in which every variant has data, or `.cel(..)` |
| `AtMostOneOf`, `AtLeastOneOf` | `.cel(..)` |
| `printcolumn`, `subresource`, `resource`, `storageversion`, `unservedversion`, `deprecatedversion`, `metadata` | Methods of `CrdVersion` and `CrdSpec` |
| `MultipleOf` | `.cel("self % 5 == 0", ..)` |
| `UniqueItems` | `.list_type(.Set)`. The API server refuses `uniqueItems` |
| `title`, `example`, `externalDocs`, `selectablefield` | Missing |

A wrong path is an error, and so is a bound that is wider than that of the type. Marrow does not notice when `.at(..)` loosens the type in another way: an excluded limit that becomes included, `.nullable()` on a field that is no `Option`, a required member or a bound inside a schema of your own, or a replaced rule. The API server then stores objects that the operator refuses to decode, so nobody reconciles them.

## Kubernetes types in a spec

Types of `marrow.k8s`, such as `PodTemplateSpec` or `ResourceRequirements`, work like your own. Their required fields, list keys, formats and defaults come from the API definition of Kubernetes. They have no descriptions: with them, one `PodSpec` alone has more than 320 kB, and `kubectl apply` refuses a CRD with more than 262 kB.

A CRD with one `PodTemplateSpec` has about 65 kB. `marrow gen manifests` tells you when a CRD needs `kubectl apply --server-side`, and refuses one that is too large for the API server.

## Schemas by hand

`Schema.object().req(..).opt(..)` still works, for example for an enum whose variants have different shapes. `marrow.schema.check_type<T>(schema)` in a test then finds names, types and enum values in which the type and the schema differ.

## What Marrow does not check

Marrow applies the rules of the API server for structural schemas. The rest you see when you apply the CRD. `kubectl apply --dry-run=server` shows it without changing anything.

- **The cost of a CEL rule.** The API server estimates it from the largest value that the schema allows, and refuses the CRD with `estimated rule cost exceeds budget`. A simple rule on one text passes, also without a length limit. A rule that compares or searches text in a list or map without limits does not, nor does one with a loop in a loop. Set `max_len`, `max_items` and `max_properties` on everything that the rule reads:

  ```blood
  .at("hosts[]") { move f => f.max_len(253) }
  .at("hosts") { move f => f.max_items(20).cel("self.all(x, self.exists_one(y, y == x))", "no duplicates") }
  ```
- **CEL rules and patterns** are not compiled. Patterns are Go regular expressions, which have no lookahead.
- **A default** is not compared with a pattern or a CEL rule. The API server refuses the CRD if the default breaks the pattern.
