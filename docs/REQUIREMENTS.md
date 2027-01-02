# Marrow — Product Requirements Document (PRD)

> **Version:** 1.4 (Phases 1–6 Implemented — Final QA Exit Gate Audit)  
> **Target Toolchain:** Blood `0.0.30` (pinned in root `workspace.blood`)\
> **Architecture Source:** [`PLAN.md`](../PLAN.md)  
> **Phase 2 Detailed Spec:** [`PHASE2_REQUIREMENTS.md`](./PHASE2_REQUIREMENTS.md) (Signed Off)  
> **Phase 3 Detailed Spec:** [`PHASE3_REQUIREMENTS.md`](./PHASE3_REQUIREMENTS.md) (Signed Off)  
> **Phases 4–6 Detailed Spec:** [`PHASE4_6_REQUIREMENTS.md`](./PHASE4_6_REQUIREMENTS.md) (In Final QA Audit)  
> **Upgrade Playbook:** [`UPGRADING_BLOOD.md`](./UPGRADING_BLOOD.md)  
> **Status:** All Phases (1–6) Implemented on `main` — Final Workspace QA Exit Gate Audit

---

## 1. Product Vision & DX Charter ("Better Than Kubebuilder")

### 1.1 Vision
**Marrow** is a verified, effect-typed Kubernetes operator framework written natively in **Blood**. It is **not** a Go-to-Blood port of Kubebuilder. Instead, Marrow eliminates Kubebuilder's structural failure modes—comment-marker drift, `DeepCopy` codegen, slow/flaky `envtest` clusters, leaked workqueue keys and goroutines, untestable ambient I/O, and unverified distributed edge cases—by building directly on Blood's typed effects (`needs`/`provide`), compile-time capability sandboxing (`caps: []`), linear types, zero-GC arena execution, deterministic virtual-time concurrency, and built-in model checking (`pkg/verify`).

### 1.2 Measurable DX Charter

Every phase and API decision MUST be evaluated against these non-negotiable DX targets:

| ID | Charter Pillar | Kubebuilder Baseline (Go) | Marrow Measurable Standard |
|---|---|---|---|
| **DX-001** | **Inner-Loop Speed** | `make manifests && make generate` + 10–30 s `envtest` startup (`etcd` + `kube-apiserver`). | `<= 5 min` from `marrow init` to first passing reconciler test; `< 100 ms` per deterministic reconciler test suite with zero external binaries. |
| **DX-002** | **Zero Boilerplate Drift** | `zz_generated.deepcopy.go` + fragile `//+kubebuilder:rbac` / `//+kubebuilder:validation` comment markers that silently drift from code. | `0` `DeepCopy` files (structural `.clone()`); `0` magic comment markers. CRD schemas and minimal RBAC manifests are derived from typed Blood code. |
| **DX-003** | **Single Source of Truth** | Separate validation logic across CRD YAML, admission webhooks, and reconciler code. | One typed Blood definition + `marrow.schema` spec drives CRD OpenAPI v3 YAML, admission validation, and reconciler invariants. |
| **DX-004** | **Hermetic Deterministic Testing** | Hidden `time.Now()`, HTTP calls, and background goroutines cause flaky CI tests. | Reconciler packages declare `caps: []`; the compiler rejects direct OS/network/clock access. Tests wire `Api.Memory` + `Tasks.Deterministic` + `SimClock` with 100% seed reproducibility (`--replay bt1_...`). |
| **DX-005** | **Push-Button Formal Verification** | Manual integration tests miss `409 Conflict` storms, `410 Gone` relists, non-idempotency, and finalizer deadlocks. | `marrow verify` exhaustively explores cluster interleavings and faults, proving 5 universal operator invariants and shrinking counterexamples to minimal replay traces. |
| **DX-006** | **Typestate Lifecycle Safety** | Hand-rolled `DeletionTimestamp` checks, finalizer strings, `ObservedGeneration` stamping, and accidental `spec` writes during status updates. | Separate `apply` and `cleanup` hooks with automatic finalizer fencing, typed `StatusPatch<S>` (cannot mutate `spec`), automatic `ObservedGeneration`, and no-op status diff skipping. |
| **DX-007** | **Compile-Time Leak Prevention** | Forgotten `queue.Done(item)`, leaked watch streams, and split-brain workers after leader lease loss. | `linear struct` types (`WorkTicket`, `WatchHandle`, `LeaseGuard`) + `scope`/`race` make unresolved queue items, unclosed watches, and unjoined workers compile-time errors. |
| **DX-008** | **Actionable Diagnostics & Clean Artifacts** | Cryptic `controller-gen` stack traces; noisy YAML diffs. | Every schema, validation, and API error names the exact offending path and remediation hint; emitted CRD/RBAC YAML is minimal, deterministic, and git-diff-friendly. |
| **DX-009** | **Painless Blood Evolution & Upgradeability** | Breaking Go/controller-runtime major bumps force manual rewrites across every operator's reconcilers, imports, and codegen flags. | Operator authors upgrade across Blood `0.x -> 1.0` by bumping Marrow and running `marrow doctor`. `0` user operator files break on Blood `0.x` `pkg/*` churn; Marrow absorbs toolchain changes inside localized internal adapter modules. |

---

## 2. Core Personas & Developer Journeys

### 2.1 Operator Author (Application / Platform Engineer)
- **Goals:** Define CRDs, implement reliable reconcile/cleanup logic quickly, test edge cases locally without spinning up a cluster, and ship a tiny, low-memory binary.
- **Target Journey:**
  1. Scaffolds a workspace via `marrow init` and an API via `marrow create api` (gets `caps: []` reconciler package, schema definition, and pre-wired `marrow.verify` test).
  2. Declares resource types and OpenAPI v3 schema once in fluent Blood code (`pkg/schema`).
  3. Implements `apply` and `cleanup` using typed `ObjectMeta`, `Condition`, `ReconcileOutcome`, and `CleanupOutcome`—no raw finalizer boilerplate or `DeepCopy`.
  4. Iterates with `blood test` in milliseconds using `Api.Memory` and `SimClock` (testing backoff, cron schedules, `409`/`410` faults deterministically).
  5. Runs `marrow verify` to mathematically prove convergence, idempotency, and finalizer termination.
  6. Runs `marrow gen manifests` to produce clean, reviewable CRD and least-privilege RBAC YAML.

### 2.2 CI / SRE Maintainer
- **Goals:** Fast, non-flaky CI pipelines; zero manifest drift in PRs; predictable memory/CPU footprints; safe leader failover and graceful shutdown under load.
- **Target Journey:**
  1. Runs `blood test`, `blood check`, `blood lint`, and `marrow verify` in CI without installing `etcd`, `kube-apiserver`, or `kind`.
  2. Gates PRs on deterministic manifest freshness (`marrow gen --check`)—byte-identical YAML guarantees zero spurious diffs.
  3. Enforces zero-allocation hot-path regressions via `@budget(max_heap_allocs: 0)` tests and `blood bench`.
  4. Operates production binaries with built-in `/healthz`, `/readyz`, Prometheus `/metrics`, OpenTelemetry spans, and `LeaseGuard`-fenced shutdown.

### 2.3 Security Auditor / Platform Security Lead
- **Goals:** Verify least-privilege RBAC, prove business logic cannot exfiltrate data or access host resources directly, mitigate HashDoS on untrusted cluster inputs, and understand TLS trust boundaries.
- **Target Journey:**
  1. Inspects `package.blood` manifests (`marrow doctor`): verifies `pkg/core`, `pkg/schema`, and user reconciler packages declare `caps: []`, proving at compile time they cannot open sockets, read files, or spawn processes.
  2. Reviews emitted RBAC YAML derived directly from typed `needs { ... }` resource capabilities rather than unchecked developer comments.
  3. Confirms untrusted Kubernetes metadata (`labels`, `annotations`) and admission inputs use HashDoS-resistant maps (`std.SecureMap`).
  4. Reviews explicit transport wiring: `Transport.BloodHttp` for local/dev clusters vs `Transport.FfiTls` (system libcurl, the default of managers, or AWS-LC) while Blood's native TLS remains pre-alpha.

---

## 3. Phase 1 Detailed Requirements (`workspace.blood`, `pkg/core`, `pkg/schema`)

### 3.1 Phase 1 Scope Boundary
- **In Scope:** Root `workspace.blood`, `pkg/core` (`caps: []`), `pkg/schema` (`caps: []`), comprehensive `Pure` unit test suites, `@budget(max_heap_allocs: 0)` hot-path verification, and deterministic Kubernetes `apiextensions.k8s.io/v1` CRD + `rbac.authorization.k8s.io/v1` RBAC YAML generation.
- **Out of Scope (Deferred to Phases 2–6):** Live HTTP/TLS transport, `Api.Memory`, Informers/WorkQueue, `Manager`, `pkg/verify` harness, Admission Webhooks, `cmd/marrow` CLI binary, and `examples/cronjob` controller runtime.

### 3.2 Workspace & Package Manifests

| ID | Requirement |
|---|---|
| **FR-101** | **Workspace Manifest:** Root `workspace.blood` MUST pin `toolchain: "0.0.23"` and register `pkg/core` and `pkg/schema` as workspace members in a layout extensible to `pkg/kube`, `pkg/ctrl`, `pkg/verify`, `pkg/webhook`, `cmd/marrow`, and `examples/cronjob`. |
| **FR-102** | **`pkg/core` Manifest:** `pkg/core/package.blood` MUST declare `caps: []` and depend only on Blood `std` (no host I/O, network, clock, or external binary dependencies). All public items live under `namespace marrow.core`. |
| **FR-103** | **`pkg/schema` Manifest:** `pkg/schema/package.blood` MUST declare `caps: []`, depend on `pkg/core` (and `pkg/yaml` if compatible with `caps: []` for YAML encoding/verification). All public items live under `namespace marrow.schema`. |

### 3.3 `pkg/core` Functional Requirements

| ID | Requirement |
|---|---|
| **FR-104** | **Resource & Object Identifiers:** Provide `Gvk` (`group`, `version`, `kind`), `Gvr` (`group`, `version`, `resource`), and `NamespacedName` (`ns` serialized as JSON `"namespace"`, `name`) with `@derive(Eq, Ord, Hash, Show)` and JSON serialization: <br>• `gvk.api_version() -> str` returns `"$version"` when `group` is empty (core `v1` group) and `"$group/$version"` otherwise. <br>• `Gvk.from_api_version(api_version, kind)` parses `"v1"` and `"apps/v1"` accurately (rejecting empty version or multiple `/`). <br>• `NamespacedName.key()` formats `"$ns/$name"` when `ns` is non-empty and `"$name"` for cluster-scoped objects; `NamespacedName.write_key_into(mut buf: std.bytes.Bytes)` writes without heap allocation. <br>• `NamespacedName.parse(key)` round-trips both namespaced and cluster-scoped keys. |
| **FR-105** | **`TypeMeta` & `ObjectMeta`:** Provide Kubernetes `v1`-compatible `TypeMeta` (`api_version`, `kind`) and `ObjectMeta` (`name`, `ns` serialized as JSON `"namespace"`, `uid`, `resource_version`, `generation`, `creation_timestamp`, `deletion_timestamp`, `labels`, `annotations`, `finalizers`, `owner_references`). <br>• Wire JSON MUST use exact Kubernetes camelCase keys (`apiVersion`, `namespace`, `resourceVersion`, `creationTimestamp`, `deletionTimestamp`, `ownerReferences`) and omit empty/unset optional fields (`namespace`, `uid`, `resourceVersion`, `generation == 0`, `creationTimestamp`, `deletionTimestamp`, empty maps/lists). |
| **FR-106** | **`OwnerReference`:** Provide `OwnerReference` (`api_version`, `kind`, `name`, `uid`, `controller: Option<bool>`, `block_owner_deletion: Option<bool>`) with wire JSON keys (`apiVersion`, `blockOwnerDeletion`) and ergonomic constructor `OwnerReference.controller_of(gvk, name, uid)` setting `controller: .Some(true)` and `block_owner_deletion: .Some(true)`. |
| **FR-107** | **`Condition` & `ConditionStatus`:** Provide `ConditionStatus` (`.True`, `.False`, `.Unknown`, serializing to `"True"`, `"False"`, `"Unknown"`) and `Condition` (`r#type` or `cond_type` serialized as JSON `"type"`, `status`, `observed_generation`, `last_transition_time`, `reason`, `message`). Provide helper operations on `Vec<Condition>`: <br>• `find_condition(conds, cond_type) -> Option<view Condition>` (borrowing, zero-clone). <br>• `is_condition_true(conds, cond_type) -> bool`. <br>• `upsert_condition(mut conds, next: Condition) -> bool`: inserts if absent, updates in place if present, **preserves existing `last_transition_time` when `status` is unchanged**, updates `last_transition_time` when `status` changes, and returns `true` iff any field changed (enabling no-op status patch skipping in Phase 3). |
| **FR-108** | **`ObjectList<T>` & `ListMeta`:** Provide `ListMeta` (`resource_version`, `continue_token` serialized as JSON `"continue"`, `remaining_item_count` serialized as `"remainingItemCount"`) and generic `ObjectList<T>` (`api_version`, `kind`, `metadata: ListMeta`, `items: Vec<T>`), supporting Kubernetes list JSON round-trips. |
| **FR-109** | **`StatusError` & `StatusReason`:** Provide `StatusReason` covering Kubernetes API error reasons (`.BadRequest`, `.Unauthorized`, `.Forbidden`, `.NotFound`, `.AlreadyExists`, `.Conflict`, `.Gone`, `.Invalid`, `.TooManyRequests`, `.Timeout`, `.InternalError`, `.ServiceUnavailable`, `.Unknown`) and `StatusError` (`code: u16`, `reason: StatusReason`, `message: str`, `retry_after_seconds: Option<u64>`, `resource: Option<str>`). <br>• Provide classification predicates: `is_not_found()`, `is_already_exists()`, `is_conflict()`, `is_gone()`, `is_invalid()`, `is_rate_limited()`, `is_retryable()` (`429`, `500`, `503`, `504`, `Timeout`). <br>• Parse from Kubernetes `metav1.Status` JSON payloads cleanly. |
| **FR-110** | **Patch & Server-Side Apply Primitives:** Provide `PatchType` (`.Merge`, `.StrategicMerge`, `.JsonPatch`, `.ServerSideApply`) with `.content_type() -> str` returning exact Kubernetes MIME types (`application/merge-patch+json`, `application/strategic-merge-patch+json`, `application/json-patch+json`, `application/apply-patch+yaml` / `application/apply-patch+json`), plus `ApplyOptions` (`field_manager: str`, `force: bool = false`). |
| **FR-111** | **Reconcile & Cleanup Outcomes:** Provide `ReconcileOutcome` (`.Done`, `.Requeue`, `.RequeueAfter(std.time.Duration)`) and `CleanupOutcome` (`.Cleaned`, `.RetryAfter(std.time.Duration)`) with `Eq` and `Show`. |
| **FR-112** | **Metadata & Finalizer Ergonomics:** Provide methods on `ObjectMeta`: <br>• `is_deleting() -> bool` (`deletion_timestamp.is_some()`). <br>• `has_finalizer(name: str) -> bool`. <br>• `add_finalizer(mut meta, name: str) -> bool` (idempotent; no duplicates; returns `true` iff inserted). <br>• `remove_finalizer(mut meta, name: str) -> bool` (returns `true` iff removed). <br>• Borrowing lookups `label(key: str) -> Option<view str>` and `annotation(key: str) -> Option<view str>`, plus fluent mutators/builders (`with_label`, `with_annotation`, `with_finalizer`, `with_owner`). |
| **FR-113** | **Zero-Copy JSON Metadata Extractor:** Provide `ObjectMetaSummary` (`api_version`, `kind`, `name`, `namespace`, `uid`, `resource_version`, `generation: u64`, `is_deleting: bool`) and a `std.json.Cursor`-based extractor (`peek_meta(raw: [u8]) -> ObjectMetaSummary fails { MetaParseError }`) plus a zero-alloc scanner callback/helper that reads core routing fields directly from raw Kubernetes JSON bytes without building a full JSON DOM. |
| **FR-114** | **Kubernetes Naming Validation:** Provide pure validators returning structured `ValidationError` (with `field`, `value`, `reason`, `hint`): <br>• `validate_dns1123_label(s)` (`1..=63` chars, `[a-z0-9-]`, starts/ends alphanumeric). <br>• `validate_dns1123_subdomain(s)` (`1..=253` chars, dot-separated DNS-1123 labels). <br>• `validate_qualified_name(s)` (optional DNS-1123 subdomain prefix + `/` + `1..=63` `[A-Za-z0-9_.-]` name starting/ending alphanumeric, used for label/annotation keys and finalizers). |

### 3.4 `pkg/schema` Functional Requirements

| ID | Requirement |
|---|---|
| **FR-115** | **Declarative OpenAPI v3 Schema DSL:** Provide `Schema` supporting all Kubernetes structural OpenAPI v3 constructs: <br>• Primitives: `Schema.string()`, `Schema.integer()`, `Schema.int32()`, `Schema.int64()`, `Schema.number()`, `Schema.boolean()`, `Schema.int_or_string()` (`x-kubernetes-int-or-string: true`). <br>• Composites: `Schema.object()` (with `.prop(name, schema)`, `.required_prop(name, schema)`, `.additional_properties(schema)`, `.preserve_unknown_fields()`), `Schema.array(item_schema)` (`.min_items(n)`, `.max_items(n)`, `.unique_items()`). <br>• Constraints & Metadata: `.description(text)`, `.min_length(n)`, `.max_length(n)`, `.pattern(regex)`, `.format(fmt)`, `.min(n)`, `.max(n)`, `.enum_strings(vals)`, `.default_str(v)` / `.default_int(v)` / `.default_bool(v)`, `.nullable()`. |
| **FR-116** | **CEL Validation & Immutability:** Support Kubernetes `x-kubernetes-validations` via `.x_validation(rule, message)` and `.x_validation_optional_old_self(rule, message, optional_old_self)`, plus first-class `.immutable()` shorthand emitting `{ rule: "self == oldSelf", message: "field is immutable" }`. |
| **FR-117** | **`CrdSpec` Model:** Represent Kubernetes `apiextensions.k8s.io/v1` `CustomResourceDefinition`: `group`, `plural`, `singular`, `kind`, `list_kind`, `short_names: Vec<str>`, `categories: Vec<str>`, `scope: ResourceScope` (`.Namespaced` \| `.Cluster`), `versions: Vec<CrdVersion>`, `labels`, and `annotations`. |
| **FR-118** | **`CrdVersion`, Subresources & Printer Columns:** Represent each CRD version: `name` (e.g., `"v1"`), `served: bool`, `storage: bool`, `deprecated: bool`, `deprecation_warning: Option<str>`, `spec_schema: Schema`, `status_schema: Option<Schema>` (auto-wrapped into a valid root structural OpenAPI v3 object with `apiVersion`, `kind`, `metadata`, `spec`, and optional `status`), `subresources` (`status: bool`, optional `scale: ScaleSubresource { spec_replicas_path, status_replicas_path, label_selector_path }`), and `printer_columns: Vec<PrinterColumn>` (`name`, `col_type`, `json_path`, `description`, `priority`). |
| **FR-119** | **Structural CRD Validation:** `CrdSpec.validate() -> () fails { marrow.schema.Error }` MUST reject invalid CRDs before YAML emission, checking: <br>1. `group` is a valid DNS-1123 subdomain; `plural` is a valid DNS-1123 label; `kind` is non-empty ASCII alphanumeric starting uppercase. <br>2. `versions` is non-empty; all version names are unique and valid DNS-1123 labels. <br>3. **Exactly one** version has `storage: true`. <br>4. Every schema node satisfies structural rules (valid bounds `min <= max`, `min_length <= max_length`, `min_items <= max_items`, non-empty `enum` when present, non-empty CEL `rule`, required property names exist in `properties` unless `preserve_unknown_fields` is set). <br>5. Every `PrinterColumn` has a valid Kubernetes type (`string`, `integer`, `number`, `boolean`, `date`) and a `json_path` starting with `.`. <br>6. Schema recursion depth does not exceed `MAX_SCHEMA_DEPTH` (64). |
| **FR-120** | **CRD YAML Serialization:** `CrdSpec.to_yaml() -> str fails { marrow.schema.Error }` runs `validate()` first and emits valid, deterministic `apiextensions.k8s.io/v1` `CustomResourceDefinition` YAML with proper YAML escaping/quoting (handling booleans/numbers/reserved YAML words like `"True"`, `"yes"`, `"on"`, `"v1"`, colons, regexes, and multi-line or quote-containing CEL rules safely). |
| **FR-121** | **Typed RBAC Model:** Provide `Verb` (`.Get`, `.List`, `.Watch`, `.Create`, `.Update`, `.Patch`, `.Delete`, `.DeleteCollection`, `.All`), `PolicyRule` (`api_groups`, `resources`, `resource_names`, `verbs`), `ClusterRoleSpec` (`name`, `labels`, `annotations`, `rules`), and `RoleSpec` (`name`, `ns` emitted as YAML `"namespace:"`, `labels`, `annotations`, `rules`). Provide ergonomic helpers: <br>• `PolicyRule.for_gvr(gvr, verbs)` <br>• `PolicyRule.read_only(gvr)` (`get`, `list`, `watch`) <br>• `PolicyRule.for_status(gvr)` (`"${gvr.resource}/status"` with `get`, `patch`, `update`) <br>• `PolicyRule.for_finalizers(gvr)` (`"${gvr.resource}/finalizers"` with `update`). |
| **FR-122** | **RBAC Canonicalization & Deduplication:** `canonicalize_rules(rules: Vec<PolicyRule>) -> Vec<PolicyRule>` MUST deduplicate identical verbs/groups/resources, merge rules sharing the same `(api_groups, resources, resource_names)`, and sort rules and their verb/group/resource lists deterministically so emitted RBAC is minimal and diff-stable. |
| **FR-123** | **RBAC & Multi-Document YAML Emission:** `ClusterRoleSpec.to_yaml()` and `RoleSpec.to_yaml()` validate non-empty names/rules/verbs and emit valid `rbac.authorization.k8s.io/v1` YAML. Provide `join_yaml_documents(docs: Vec<str>) -> str` emitting standard `---\n`-delimited multi-document Kubernetes manifests. |

### 3.5 Phase 1 Developer Experience Requirements (`DX-101` – `DX-108`)

| ID | Requirement |
|---|---|
| **DX-101** | **Minimal-Boilerplate Fluent Builders:** Building a realistic multi-field CRD (e.g., `CronJob` with schedule pattern, concurrency enum, history limits with min/max, default values, CEL immutability, `/status` subresource, and 3 printer columns) MUST require `<= 45` lines of clean Blood code. |
| **DX-102** | **Smart Ergonomic Defaults:** <br>• `ObjectMeta.named(ns, name)` and `ObjectMeta.cluster_scoped(name)` construct valid metadata in one expression without specifying empty optional fields. <br>• `CrdSpec.new(group, kind, plural)` auto-populates `singular` (lowercased `kind`), `list_kind` (`"${kind}List"`), `scope: .Namespaced`, and emitted `metadata.name` (`"${plural}.${group}"`), all overridable via builder methods. <br>• `CrdVersion.new("v1", spec_schema)` defaults to `served: true, storage: true`. |
| **DX-103** | **Clean, Git-Diff-Friendly YAML:** Emitted YAML uses 2-space indentation, Kubernetes-idiomatic top-level key order (`apiVersion`, `kind`, `metadata`, `spec` / `rules`), omits unset optional fields (never emits `shortNames: []` or `deprecationWarning: null`), and ends with a single trailing newline. |
| **DX-104** | **Actionable Structured Errors:** `marrow.schema.Error`, `ValidationError`, and `MetaParseError` expose structured fields (`path: str`, `message: str`, `hint: str`) and implement `Show` with concise, human-actionable formatting (e.g., `crd.versions: expected exactly 1 storage version, found 2 (v1alpha1, v1) — set storage(false) on older versions`). |
| **DX-105** | **Zero-Surprise Borrowing:** Common read paths (`meta.label("app")`, `meta.annotation("...")`, `find_condition(conds, "Ready")`, `NamespacedName.write_key_into`) borrow via `view` or write into caller buffers rather than silently cloning. |
| **DX-106** | **Idiomatic Blood Style & Zero Stutter:** Follow `blood guide naming` strictly (`marrow.core.ObjectMeta`, not `marrow.core.CoreObjectMeta`; `Owner.Companion` methods; `pub` exports, `priv` helpers; zero bare new items; zero `blood lint` warnings). |
| **DX-107** | **First-Class Docs:** Every `pub` type, variant, and function in `pkg/core` and `pkg/schema` carries a concise `///` doc comment so `blood show --docs` and `blood map --docs` serve as instant offline documentation. |
| **DX-108** | **Zero-Adapter Kubernetes Wire Fidelity:** `pkg/core` JSON encoding/decoding matches upstream Kubernetes `v1` wire schemas verbatim so Phase 2 (`pkg/kube`) and Phase 5 (`pkg/webhook`) consume `pkg/core` types directly without shadow DTOs. |

### 3.6 Phase 1 Non-Functional Requirements (`NFR-101` – `NFR-107`)

| ID | Requirement |
|---|---|
| **NFR-101** | **Strict Hermeticity (`caps: []`):** Both `pkg/core` and `pkg/schema` MUST compile with `caps: []` in `package.blood`. No host I/O, network, process, environment, or wall-clock dependencies may be reachable. |
| **NFR-102** | **Zero-Allocation Hot Paths (`@budget(max_heap_allocs: 0)`):** Key formatting into `std.bytes.Bytes` (`NamespacedName.write_key_into`), metadata lookup (`label`, `annotation`, `has_finalizer`), and raw JSON cursor scanning (`peek_meta` / cursor field reader for inline-SSO values `<= 23` bytes) MUST be verified under `@budget(max_heap_allocs: 0)` **on private test wrapper functions** (per Blood v0.0.23 compiler guidance, avoiding `@budget` on exported hot leaves). |
| **NFR-103** | **HashDoS-Safe Untrusted Metadata Maps:** `ObjectMeta.labels` and `ObjectMeta.annotations` MUST use a `std.SecureMap`-backed map (or a `StringMap` wrapper over `std.SecureMap` initialized with deterministic seed in `caps: []` pure code and randomized seed at Phase 2/5 ingress—see Open Decision OD-1) rather than unseeded `std.Map`, while emitting deterministically sorted keys in JSON/YAML. |
| **NFR-104** | **Pure, Cacheable Test Suite:** All Phase 1 tests MUST stay in Blood's `Pure` cacheable test tier—no filesystem/clock side effects and **no `str.clear()`** (which taints `Pure` tests to `HostEffectful`; reuse `std.bytes.Bytes.clear()` or fresh inline `str` instead). |
| **NFR-105** | **Strict Blood `v0.0.23` Compliance:** Zero deprecated forms (`let mut`, `copy struct`, `region`, `recur`, `/* */`, `@derive(Clone)`), zero `blood check` errors, zero `blood lint` warnings (including `unwired_export`, `assertless_test`, `silent_catch`). |
| **NFR-106** | **Byte-for-Byte Determinism:** Repeated JSON/YAML serialization of equivalent `ObjectMeta`, `CrdSpec`, `ClusterRoleSpec`, and `RoleSpec` instances—including after different insertion orders of labels, annotations, or RBAC rules—MUST produce byte-for-byte identical output. |
| **NFR-107** | **Bounded Stack Depth:** All recursive schema traversal (validation, YAML rendering) MUST guard recursion depth against `MAX_SCHEMA_DEPTH = 64` and fail gracefully with `marrow.schema.Error` (Blood does not guarantee tail-call elimination). |

### 3.7 Phase 1 Acceptance Criteria (`AC-101` – `AC-112`)

QA signs off on Phase 1 when **every** criterion below passes:

| ID | Verification Check (Pass/Fail) |
|---|---|
| **AC-101** | `blood test`, `blood check`, and `blood lint` all exit `0` across the workspace with `0` errors and `0` warnings. |
| **AC-102** | `pkg/core/package.blood` and `pkg/schema/package.blood` both declare `caps: []`; negative verification confirms referencing `std.sys.Fs` or `std.sys.Clock` inside either package fails compilation. |
| **AC-103** | Real Kubernetes `v1` JSON fixtures (camelCase keys, omitted empty fields, nested `ownerReferences`, `ListMeta.continue`, `metav1.Status` 404/409/410/422/429 errors) decode and round-trip losslessly through `pkg/core` types. |
| **AC-104** | `upsert_condition` test suite proves: (a) insert sets `lastTransitionTime`, (b) same-status update preserves `lastTransitionTime`, (c) status flip updates `lastTransitionTime`, (d) identical re-upsert returns `false` (no-op). |
| **AC-105** | `ObjectMeta` lifecycle helpers pass tests for `is_deleting()`, idempotent `add_finalizer`, `remove_finalizer` (present & absent), and borrowing `label()`/`annotation()` lookups. |
| **AC-106** | `std.json.Cursor` metadata extractor passes on minimal objects, complex nested specs (skipping large unrelated fields), deleting objects, and rejects malformed JSON with a typed `MetaParseError`. |
| **AC-107** | Private `@budget(max_heap_allocs: 0)` test wrappers pass for `NamespacedName.write_key_into`, `ObjectMeta` label/annotation/finalizer lookups, and `Cursor` field extraction. |
| **AC-108** | A realistic `CronJob` `CrdSpec` (with nested objects, enum, min/max, pattern, default, CEL `.immutable()`, `/status` + `/scale` subresources, and 3 printer columns) emits valid `apiextensions.k8s.io/v1` YAML that round-trip parses cleanly via `pkg/yaml` and matches expected structural schema snapshots. |
| **AC-109** | `CrdSpec.validate()` rejects every invalid case with an actionable `marrow.schema.Error` naming path + hint: bad group, bad plural, 0 versions, 0 storage versions, 2 storage versions, duplicate version names, `min > max`, `min_length > max_length`, bad printer column type/JSONPath, and depth `> 64`. |
| **AC-110** | `ClusterRoleSpec` and `RoleSpec` emit valid `rbac.authorization.k8s.io/v1` YAML; duplicate/overlapping `PolicyRule`s are merged and sorted canonically; `join_yaml_documents` emits valid multi-document YAML. |
| **AC-111** | Determinism tests confirm 100% byte-identical output across repeated runs and shuffled label/annotation/rule insertion orders. |
| **AC-112** | DX line-count check: the `CronJob` CRD schema fixture test builds the complete spec in `<= 45` lines of idiomatic Blood using fluent builders. |

---

## 4. Phases 2–6 High-Level Requirements & DX Milestones

Phase 1 types and conventions are designed to compose cleanly without breaking rewrites across Phases 2–6.

### 4.1 Phase 2 — Typed Kubernetes Client & In-Memory Cluster (`pkg/kube`, `pkg/kube_http`)
> **Detailed Specification & Acceptance Criteria:** See [`docs/PHASE2_REQUIREMENTS.md`](./PHASE2_REQUIREMENTS.md) (`FR-201`–`FR-221`, `DX-201`–`DX-206`, `NFR-201`–`NFR-205`, `AC-201`–`AC-212`, `AC-UPG-01`–`AC-UPG-04`).

- **FR-201:** Define `service marrow.kube.Api` (typed `get`, `list`, `create`, `update`, `patch`, `apply` SSA, `status_patch`, `delete`, `watch -> linear struct WatchHandle`) and fine-grained capability traits (`Read<T>`, `Write<T>`, `StatusWrite<T>`, `Watch<T>`) so reconcilers declare minimal `needs` that directly drive RBAC generation.
- **FR-202:** Implement authoritative **`Api.Memory`** (the `envtest` replacement) enforcing monotonic `resourceVersion`, `409 Conflict` optimistic concurrency, `deletionTimestamp` + finalizer deletion blocking, `/status` subresource isolation, `generation` bumps on `spec` change, `OwnerReference` GC simulation, watch fan-out, and `410 Gone` compaction.
- **FR-203:** Implement composable fault-injection wrapping layer `Api.Faults` (`409`, `410`, `429`, `503`, watch drops, event reordering) driven by deterministic seeds.
- **FR-204:** Implement `service marrow.kube.Transport` + `Transport.BloodHttp` (kubeconfig & in-cluster ServiceAccount auth, chunked watch streaming via `std.json.Cursor` with Bookmark support).
- **DX-201 Milestone:** Users test full CRUD/watch/finalizer/conflict flows against `Api.Memory` in `< 10 ms`, and smoke-test the exact same code against a local `kind` cluster by swapping only the `provide { ... }` block.

### 4.2 Phase 3 — Controller Runtime, Linear WorkQueue & Manager (`pkg/ctrl`, `pkg/ctrl_http`)
> **Detailed Specification & Acceptance Criteria:** See [`docs/PHASE3_REQUIREMENTS.md`](./PHASE3_REQUIREMENTS.md) (`FR-301`–`FR-319`, `DX-301`–`DX-306`, `NFR-301`–`NFR-305`, `AC-301`–`AC-312`, `AC-UPG-01`–`AC-UPG-04`).

- **FR-301:** Deduplicating `WorkQueue<K>` backed by `pkg/ratelimit` + `pkg/schedule` where `pop()` returns `linear struct WorkTicket<K>` (compile-time guarantee of `.ack()`, `.requeue()`, `.requeue_after(d)`, or `.forget()`).
- **FR-302:** List-then-watch `Informer` / `Reflector` / indexed `Store<T>` with automatic `410 Gone` relist, bookmark tracking, `view` reads, and composable predicates (`GenerationChanged`, `LabelChanged`, `AnnotationChanged`).
- **FR-303:** Typestate `ResourceController` runner executing inside `provide { std.mem.Arena }` with configurable timeout, automatic finalizer fencing (`apply` vs `cleanup`), typed `StatusPatch<S>` (cannot mutate `spec`), automatic `ObservedGeneration`, no-op status diff skipping (`pkg/diff`), and composable middleware layers (`Api.Metrics`, `Api.Log`, `Api.Trace`).
- **FR-304:** `coordination.k8s.io/v1` leader election returning `linear struct LeaseGuard`; `Manager.run` uses `race` + `scope` so lease loss or SIGTERM cancels `scope_token()` and joins all workers cleanly. Health/metrics HTTP server exposes `/healthz`, `/readyz`, `/metrics`.
- **DX-301 Milestone:** Zero-sleep deterministic VM tests (`Tasks.Deterministic` + `SimClock`) prove backoff, deduplication, `410 Gone` recovery, and lease-loss fencing in milliseconds.

### 4.3 Phase 4 — Formal Reconciler Verification Harness (`pkg/verify`)
> **Detailed Specification & Acceptance Criteria:** See [`docs/PHASE4_6_REQUIREMENTS.md`](./PHASE4_6_REQUIREMENTS.md#1-phase-4--formal-reconciler-verification-harness-pkgverify) (`FR-401`–`FR-406`, `DX-401`–`DX-403`, `AC-401`–`AC-406`, `AC-UPG-01`–`AC-UPG-04`).

- **FR-401:** `ReconcilerModel<S, A>` built on Blood's `pkg/verify`, modeling cluster state, watch queues, user mutations/deletions, child deletions, and injected faults (`409`, `410`, `503`, duplicates).
- **FR-402:** 5 opt-in universal operator invariants: (1) Idempotency (`0` writes on converged state), (2) Convergence / Liveness (`Ready=True` and `observedGeneration == generation`), (3) Finalizer Termination (no deadlock on delete), (4) No Orphaned Children, (5) `409 Conflict` Safety.
- **FR-403:** Automatic counterexample shrinking to minimal action sequences emitting copy-pasteable `blood test --replay bt1_...` commands, plus `verify.breaks` mutation-testing hooks.
- **DX-401 Milestone:** Deliberately injecting 3 classic operator bugs (reconcile loop, forgotten finalizer removal, non-idempotent child creation) is caught and shrunk automatically by `marrow.verify`.

### 4.4 Phase 5 — Admission Webhooks (`pkg/webhook`, `pkg/webhook_http`)
> **Detailed Specification & Acceptance Criteria:** See [`docs/PHASE4_6_REQUIREMENTS.md`](./PHASE4_6_REQUIREMENTS.md#2-phase-5--admission--conversion-webhooks-pkgwebhook-pkgwebhook_http) (`FR-501`–`FR-506`, `DX-501`–`DX-503`, `AC-501`–`AC-506`, `AC-UPG-01`–`AC-UPG-04`).

- **FR-501:** `AdmissionReview` (`admission.k8s.io/v1`) and `ConversionReview` (`apiextensions.k8s.io/v1`) server over `pkg/http` with typed `Validator<T>`, `Defaulter<T>` (auto RFC 6902 JSON Patch via `pkg/diff`), and `Converter<From, To>`.
- **FR-502:** Automatic TLS certificate hot-reload (`pkg/watch`) for cert-manager mounts, HashDoS-safe request metadata maps, and socketless loopback testing (`http.Call.Loopback`).
- **DX-501 Milestone:** Webhooks reuse the exact `pkg/core` and `pkg/schema` rules with zero duplicate validation code and test without sockets.

### 4.5 Phase 6 — Developer CLI (`cmd/marrow`), Reference Operator (`examples/cronjob`), & Hardening
> **Detailed Specification & Acceptance Criteria:** See [`docs/PHASE4_6_REQUIREMENTS.md`](./PHASE4_6_REQUIREMENTS.md#3-phase-6--developer-cli-cmdmarrow-reference-operator-examplescronjob--hardening) (`FR-601`–`FR-606`, `DX-601`–`DX-604`, `AC-601`–`AC-608`, `AC-UPG-01`–`AC-UPG-04`).

- **FR-601:** `@derive(cli.Command)` CLI supporting `init`, `create api`, `create webhook`, `gen crds|rbac|manifests [--check]`, `verify`, and `doctor` (checks Blood version, cluster connectivity, and `caps: []` capability isolation audit).
- **FR-602:** Reference `examples/cronjob` operator matching and exceeding the Kubebuilder CronJob tutorial: virtual-time `SimClock` schedule tests, formal `marrow.verify` proofs (concurrency policy, history limits, finalizer cleanup), and live `kind` e2e deployment.
- **FR-603:** Production hardening: optional `Transport.FfiTls` layer (OpenSSL/rustls via `extern service`) until Blood native TLS is production-audited, plus `blood bench` + `blood profile --alloc` suite comparing binary size and idle RSS against Go Kubebuilder.
- **DX-601 Milestone:** Fresh user runs `marrow init` → `marrow create api` → `marrow verify` → `marrow gen manifests` in under 5 minutes with zero manual YAML or boilerplate editing.

### 4.6 Phase 1 → Phases 2–6 Composition Matrix

| Phase 1 Primitive | Consumed By | Stability Contract |
|---|---|---|
| `Gvk`, `Gvr`, `NamespacedName` | Phases 2, 3, 5, 6 | Canonical routing/workqueue keys; zero-alloc `write_key_into` used in Informer & WorkQueue hot paths. |
| `ObjectMeta`, `OwnerReference`, `Condition` | Phases 2, 3, 4, 5, 6 | Exact K8s v1 wire JSON; `upsert_condition` return `bool` drives Phase 3 no-op status skip. |
| `StatusError` / `StatusReason` | Phases 2, 3, 4 | Uniform error classification (`is_conflict`, `is_gone`, `is_retryable`) shared by `Api.Memory`, `BloodHttp`, `Reflector`, and `ReconcilerModel`. |
| `PatchType` / `ApplyOptions` | Phases 2, 3, 5 | Shared by SSA (`Api.apply`), status patches, and JSON Patch mutating webhooks. |
| `ReconcileOutcome` / `CleanupOutcome` | Phases 3, 4, 6 | Direct return types of typestate `apply`/`cleanup` hooks and `ReconcilerModel` assertions. |
| `std.json.Cursor` `peek_meta` | Phases 2, 3 | Reused for zero-copy watch event framing and informer cache indexing. |
| `CrdSpec` / `Schema` / `PolicyRule` | Phases 5, 6 | Drives `marrow gen manifests` and shared admission validation rules. |

---

## 5. Phase 1 Product & DX Decisions (Resolved)

All 5 Blood `v0.0.23` product/DX decisions were verified and resolved during Phase 1 implementation and QA sign-off:

1. **OD-1 — `std.SecureMap` Seeding Under `caps: []` — [Resolved]:**  
   Verified that `std.SecureMap.new()` requires `std.sys.Random` in Blood `v0.0.23`. `pkg/core` wraps `std.SecureMap<str, str>` in `marrow.core.StringMap`, using `std.SecureMap.with_key` (`StringMap.new()` with deterministic seed for `caps: []` pure code/tests; `StringMap.with_seed` / `StringMap.with_seed_bytes` for randomized Phase 2/5 ingress), exposing borrowing `.get_view(k)` and sorted deterministic JSON/`Show` output. Tracked as `DEBT-002`.
2. **OD-2 — `@derive(std.Json)` CamelCase Rename Support — [Resolved]:**  
   Verified that Blood `v0.0.23`'s `@derive(std.Json)` natively supports `@std.Json(rename_all: "camelCase")`, `@std.Json(rename: "...")`, and `@std.Json(omit_empty)`. All `pkg/core` structs keep idiomatic `snake_case` Blood fields (`ns` mapped to `"namespace"`, `api_version` mapped to `"apiVersion"`), using `@derive(std.Json)` where direct and custom `std.Json` impls where Kubernetes omit-empty/conditional wire rules apply (`ObjectMeta`, `Condition`, `ListMeta`, `StatusError`, `StringMap`).
3. **OD-3 — `pkg/yaml` Capabilities & Emitter API — [Resolved]:**  
   Verified that Blood's `pkg/yaml` (`0.1.0`) compiles under `caps: []` and provides `yaml.parse`, but exposes no public AST builder for block-style YAML emission. `pkg/schema` implements an internal deterministic block emitter (`pkg/schema/yaml_emit.blood`) over `std.bytes.Bytes` and round-trip verifies every emitted CRD and RBAC YAML document using `yaml.parse` in tests. Tracked as `DEBT-003`.
4. **OD-4 — Workspace Package Names vs Namespaces — [Resolved]:**  
   `workspace.blood` registers `members: ["pkg/core", "pkg/schema"]` with `toolchain: "0.0.23"`. Package manifests use `Package { name: "marrow_core", caps: [] }` and `Package { name: "marrow_schema", caps: [] }` while source files declare clean namespaces `marrow.core` and `marrow.schema`.
5. **OD-5 — Timestamp Representation in `pkg/core` — [Resolved]:**  
   `creation_timestamp`, `deletion_timestamp`, and `last_transition_time` use `Option<str>` / `str` preserving Kubernetes RFC 3339 wire timestamps verbatim with zero extra dependencies in `pkg/core`. Phase 2/3 scheduling/time math will use `std.time.Duration` / `std.tasks.SimClock` without changing `pkg/core` wire types.

---

## 6. Toolchain Evolution & Upgradeability Policy (`0.0.30` → `1.0`)

Because Blood is pre-1.0 (`0.x`) with no backward-compatibility guarantee across minor compiler or `pkg/*` releases, Marrow treats **toolchain upgradeability as a first-class product requirement**. Upgrading Blood MUST be a localized, mechanical drill inside Marrow's internal adapters—never a breaking rewrite for downstream operator authors.

### 6.1 Standing Cross-Phase Upgradeability Requirements (`NFR-UPG-01` – `NFR-UPG-05`)

| ID | Requirement |
|---|---|
| **NFR-UPG-01** | **Anti-Corruption Facades:** Marrow MUST NEVER expose external or pre-alpha Blood `pkg/*` types (`yaml`, `http`, `http.tls`, `verify`, `metrics`, `otel`, `schedule`, `ratelimit`, `diff`, `watch`) or unstable `std` internal representations in `marrow.*` `pub` type signatures, function parameters, return types, or `fails` rows. Every external dependency sits behind an internal adapter module and a Marrow-owned `pub` type or `service`. Audited at every phase gate via `blood map --sig`. |
| **NFR-UPG-02** | **Target-Future Syntax Day-One:** All Marrow packages MUST use Blood's canonical target-future syntax from day one: explicit `pub` or `priv` on every top-level item and struct field (zero bare items), canonical brace closures (`{ x => ... }`, `A -> B`), leading-dot variants (`.Some(x)`, `.None`), zero deprecated syntax (`let mut`, `copy struct`, `region`, `recur`, `/* */`, `@derive(Clone)`), and `0` `blood lint` findings. |
| **NFR-UPG-03** | Root `workspace.blood` MUST hold the only toolchain pin. Of 16 members, 8 pure packages (`pkg/core`, `pkg/schema`, `pkg/cron`, `pkg/kube`, `pkg/ctrl`, `pkg/verify`, `pkg/webhook`, `examples/cronjob`) and all user reconciler packages MUST retain `caps: []`. Host capabilities stay in the 8 host or binary packages (`pkg/kube_http`, `pkg/kube_ffitls`, `pkg/ctrl_http`, `pkg/webhook_http`, `pkg/webhook_tls`, `cmd/marrow`, `examples/cronjob_manager`, `examples/cronjob_webhook`). |
| **NFR-UPG-04** | **User-Operator Insulation:** `0` user operator files (`apply`/`cleanup` reconcilers, CRD/schema definitions, or `marrow.verify` tests) should require edits when upgrading across Blood `0.x` `pkg/*` breaking changes. Marrow absorbs upstream `pkg/*` and `std` churn inside localized internal adapter modules so operator authors upgrade by bumping Marrow + running `marrow doctor`. |
| **NFR-UPG-05** | **Repeatable Upgrade Drill & Debt Tracking:** Maintain [`docs/UPGRADING_BLOOD.md`](./UPGRADING_BLOOD.md) as a repeatable step-by-step upgrade runbook and keep the **Blood Pre-1.0 Debt Register** (Section 6.3) current at every phase gate—retiring resolved workarounds and recording any new pre-1.0 constraints immediately. |

### 6.2 Standing Product Owner Upgradeability Gate (`AC-UPG-01` – `AC-UPG-04`)

Before Product Owner sign-off on **Phases 2, 3, 4, 5, and 6**, **all four** standing checks MUST pass:

| ID | Standing Phase Gate Check (Pass/Fail) |
|---|---|
| **AC-UPG-01** | Run `blood map --sig` for both `marrow.*` and `examples.cronjob.*`. Public signatures must expose no external package types (including `yaml.*`, `http.*`, `tls.*`, `verify.*`, `metrics.*`, `otel.*`, `schedule.*`, `ratelimit.*`), unstable internals (`std.crypto.*`, `std.ffi.*`, `SipKey`), or private FFI services (`CurlTls`). |
| **AC-UPG-02** | Check all 16 manifests against NFR-UPG-03. Confirm a single workspace toolchain pin, 8 pure members, 8 host or binary members, and no host capabilities in user reconcilers. |
| **AC-UPG-03** | **Future-Proof Syntax & Lint Check:** `blood check` and `blood lint` pass with `0` errors and `0` warnings across the workspace, with explicit `pub`/`priv` visibility and zero deprecated syntax forms. |
| **AC-UPG-04** | **Debt Register Currency Check:** Any new Blood `0.x` workaround or pre-alpha limitation introduced in the phase is logged in Section 6.3 (`DEBT-NNN`) with its owner package, insulation layer, and retirement trigger; any resolved debt is marked retired. |

### 6.3 Blood Pre-1.0 Debt Register

| ID | Blood `0.x` Constraint | Marrow Insulation / Workaround | Owner Package(s) | Retirement Trigger & Status |
|---|---|---|---|---|
| **DEBT-001** | `namespace` is a reserved keyword in Blood (`namespace foo.bar`), so struct fields cannot be named `namespace` without raw-identifier ergonomics friction. | Structs (`NamespacedName`, `ObjectMeta`, `RoleSpec`) use idiomatic field name `ns` with `@std.Json(rename: "namespace")` and YAML `"namespace:"` emission. | `pkg/core`, `pkg/schema` | **Active (Permanent DX choice)** — keep clean `ns` field unless a future Blood release warrants revisiting; wire compatibility is 100% preserved. |
| **DEBT-002** | `std.SecureMap.new()` requires `std.sys.Random`, which violates `caps: []` hermeticity in pure core/reconciler packages. | Wrapped behind `marrow.core.StringMap`: uses `std.SecureMap.with_key` (`StringMap.new()` deterministic seed for `caps: []` code/tests) and `StringMap.with_seed_bytes([u8; 16])` for randomized Phase 2/5 network ingress. | `pkg/core`, `pkg/kube`, `pkg/kube_http`, `pkg/webhook` | **Active (`std.crypto.SipKey` public API watch item: Closed in Phase 2)** — `StringMap.with_seed(SipKey)` removed in Phase 2; only `StringMap.with_seed_bytes([u8; 16])` is public, giving zero `std.crypto.*` public exposure. Continue monitoring `std.SecureMap` stability across Blood `0.x -> 1.0`. |
| **DEBT-003** | Blood `pkg/yaml` (`0.1.0`) is parser/re-emitter only and does not expose a public AST builder for deterministic block-style YAML generation. | Internal deterministic YAML emitter in `pkg/schema/yaml_emit.blood` over `std.bytes.Bytes`, with `yaml.Doc.parse` round-trip verification in `pkg/schema` tests (`pkg/yaml` never appears in `pub` signatures). | `pkg/schema` | **Active** — re-evaluate if `pkg/yaml` adds a public deterministic block-YAML builder before Blood `1.0`; zero public API impact either way. |
| **DEBT-004** | Blood native TLS remains pre-alpha and unaudited. | Operators can provide `LibcurlDriver` with `FfiTls` for outbound Kubernetes requests and streaming watches. The private `CurlTls` service uses system libcurl. `AwsLcDriver` uses AWS-LC through Blood's `tls.awslc`, which is linked statically and also unaudited. Inbound webhook HTTPS uses system OpenSSL 3 through `marrow.webhook.tls`, Linux only, in its own binary. | `pkg/kube_http`, `pkg/kube_ffitls`, `pkg/webhook_tls` | **Closed in v0.2 (IMP-02)** for outbound transport. **Worked around** for inbound webhooks: the C code is new and has had no outside audit. Reassess both FFI dependencies after a native TLS audit. |
| **DEBT-005** | Blood `0.0.23` native TLS lacks client certificates and configurable verification. | `build_ffitls_config` supports client certificates, custom CA bundles and explicit `insecure-skip-tls-verify`. The latter disables both peer and hostname verification. `AwsLcDriver` (Blood `0.0.28`) rejects client certificates and disabled verification: `tls.awslc` has neither. Its TLS server cannot ask for a client certificate either, so webhooks and their optional client certificates stay on OpenSSL. | `pkg/kube_http`, `pkg/kube_ffitls` | **Closed in v0.2 (IMP-02)** via libcurl. Reassess when native TLS supports equivalent configuration. |
| **DEBT-006** | Simple generic traits pass on `0.0.23` and `0.0.25`. Trait operations still reject `needs` rows, by design as of `0.0.28`. | Modeled reconciler dispatch as `pub shareable service ReconcileHandler` with typed `handle_apply_json<T, S>` / `handle_cleanup_json<T>` bridges and pure `StatusResource` / `ObservedGeneration` / `HasConditions` traits—zero `dyn` and zero reflection. | `pkg/ctrl` | **Active** — revisit if Blood adds effect-polymorphic traits before `1.0`. |
| **DEBT-007** | Declaring `std.sys.Clock` or `std.tasks.Tasks` directly on a `layer` in Blood `v0.0.23` charges `.Clock`/`.Scheduler` capabilities at `provide` sites under `caps: []` even when `SimClock`/`Tasks.Deterministic` are provided. | Kept `ApiMetrics`/`ApiLog`/`ApiTrace`/`ApiRetry` layers in `pkg/ctrl` free of `std.sys.Clock`/`std.tasks.Tasks`, using `std.tasks.fiber_now()` on VM / `std.perf.now_ns()` natively for duration timing, plus a `retry_with_backoff` free function for virtual-time backoff sleep. | `pkg/ctrl` | **Active** — revisit if Blood refines virtual-provider capability accounting on layers before `1.0`. |
| **DEBT-008** | The reported restriction on ambient services in `verify.simulate` did not reproduce. | The [standalone test](./BLOOD_UPSTREAM_FEEDBACK.md) passed on `0.0.23` and `0.0.25`. Retain the custom driver until replay, shrinking and coverage parity are verified. | `pkg/verify` | **Not reproduced** — no upstream defect claimed. |
| **DEBT-009** | Stored `fn(...)` function pointers cannot declare `fails` rows (`unsupported:closure` / `fn` restriction; checked again on `0.0.28`). | `pkg/webhook_http`'s `RouteEntry.handler` returns `Result<str, marrow.webhook.Error>`, while inline webhook handler functions (`handle_validate`, `handle_mutate`, `handle_convert`) continue forwarding `fails { marrow.webhook.Error }` cleanly. | `pkg/webhook_http` | **Active** — revisit if Blood adds failure-annotated stored `fn(...)` types before `1.0`. |
| **DEBT-010** | A C call counts as running on Blood's thread pool, which has as many slots as the process has CPUs. A task that waits inside C, or that never waits outside of it, keeps its slot. Blood's own bracket for this, `std.rt.enter_blocking`, is not available to packages (`0.0.28`). | The C code of `marrow.kube.ffitls` never waits: it names the sockets, and Blood waits for them with `std.sys.Poll`. Until v0.5.0 two busy watches could stop nearly all reconciles below 3 CPUs. `scripts/load/run.py one-cpu` checks it. | `pkg/kube_ffitls` | **Active** — keep the rule for every new C call that can wait. |

### 6.4 v0.2 implementation and acceptance

All six items have code or documentation in the workspace. The [live v0.2 report](https://github.com/tinashe-mundangepfupfu/marrow/blob/v0.5.0/docs/benchmark-report-v0.2.html) records the acceptance results and [raw measurements](https://github.com/tinashe-mundangepfupfu/marrow/blob/v0.5.0/docs/benchmark-v0.2.json). The [Blood upgrade guide](./UPGRADING_BLOOD.md) covers verification tiers and the [upstream feedback](./BLOOD_UPSTREAM_FEEDBACK.md) tracks remaining compiler and library limitations.

| Item | Implementation |
|---|---|
| IMP-01 | `ApiCached` serves cached reads and shares `RawCache` with the informer. Active CronJobs return `RequeueAfter` for their next UTC tick. |
| IMP-02 | `pkg/kube_ffitls` supplies the opt-in libcurl driver for client-certificate authentication and streaming watches. |
| IMP-03 | Prometheus duration histograms and `ProcessCollector` expose request timing, process CPU seconds, memory, threads and descriptors. |
| IMP-04 | `pkg/cron` provides reusable scheduling logic. The CronJob manager uses `OperatorArgs`, `OperatorConfig` and `OperatorRuntime`. |
| IMP-05 | `ApiRateLimit` provides optional client-side throttling. |
| IMP-06 | `marrow verify` accepts engine, release and target options. `marrow doctor` recognizes binary entry points and the new packages. |

Managers use `FfiTls` and `LibcurlDriver` for HTTPS by default, with kubeconfig support. `--blood-tls` selects `FfiTls` with `AwsLcDriver`. `BloodHttp` speaks plain HTTP only. `--ffi-tls` is still accepted and refuses a server without HTTPS. The [v0.1 benchmark](https://github.com/tinashe-mundangepfupfu/marrow/blob/v0.5.0/docs/benchmark-report.html) predates these changes.

#### Live acceptance review · 28 December 2026

The release candidate at `444ada1` supersedes the first v0.2 measurements at `03f0e99`. The [evidence file](https://github.com/tinashe-mundangepfupfu/marrow/blob/v0.5.0/docs/benchmark-v0.2.json) retains both runs and the v0.1 baseline.

- [x] All nine functional checks passed for Marrow and Go on direct kind mTLS. Both recorded zero writes during the 20-second steady window. Marrow reconciled zero times and Go reconciled 50 times.
- [x] IMP-01 scheduling and API budget passed. Active schedules fired with periodic resync disabled. Two initial lists, four watch opens and 196 writes totaled **202 requests**, below 210. Non-mutating traffic fell 99.8% from v0.1. In two extra runs with two-second resync, the cache eliminated 100 of 100 GET/LIST calls over 50 reconciles.
- [x] IMP-01 steady CPU snapshot and median both measured 0.0%. The 19 samples ranged from 0 to 1.2%. The process used 0.10 CPU seconds during the window, approximately 0.5% of one core on average.
- [x] IMP-02 verified direct client-certificate authentication and streaming watches without a proxy.
- [x] IMP-03 Prometheus scraped `process_cpu_seconds_total` from the manager. The counter increased from 0.66 to 0.76 seconds over the quiet window. Native histograms, memory, descriptor and thread gauges were also present.
- [x] IMP-04 the manager now occupies **78 lines** including flags and TLS selection through shared helpers. The example totals **934 production lines** against Go’s 970, counting comments and blank lines and excluding manifests, tests, generated code and shared libraries.
- [x] IMP-05 rate limiting is available and tested. A matched-QPS benchmark remains unmeasured.
- [x] IMP-06 CLI routing, test guidance and upstream reproductions are in the repository. Filed [Blood #10750](https://github.com/anomalyco/blood/issues/10750) and [#10751](https://github.com/anomalyco/blood/issues/10751).

#### Local release checks

The workspace passed `blood check`, `blood lint`, all 183 default tests and 128 VM tests across eight pure packages. Both binaries built, all six doctor checks passed, and the two public signature scans found no external type leaks. Linux CPU parsing has fixture coverage. Live collection ran on macOS.

AC-605 exercises the real reconciler with a five-minute virtual horizon for periodic apply timers after injected faults stop. The proof requires a `create` on Jobs and runs under the operator's declared role. Before v0.4.1 the test cluster and the controller used different clocks, so the proof never created a Job. Timers due at the boundary still execute. Retries and finalizer cleanup remain subject to the normal convergence step limit. The default verification configuration continues to drain every timer.

### 6.5 v0.3 deployment and distribution

See the [acceptance criteria and evidence](DEPLOYMENT_REQUIREMENTS.md) and [operator installation guide](DEPLOYMENT.md). Release validation includes separate local kind, hosted CI and registry checks.
