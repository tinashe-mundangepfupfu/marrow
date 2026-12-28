# Marrow — Phases 4–6 Consolidated Requirements & Acceptance Criteria

> **Version:** 1.1 (Phases 4–6 Complete — In Final Full-Workspace QA Audit)  
> **Phases Covered:** Phase 4 (`pkg/verify`), Phase 5 (`pkg/webhook`, `pkg/webhook_http`), Phase 6 (`cmd/marrow`, `examples/cronjob`, & `Transport.FfiTls` Hardening)  
> **Target Toolchain:** Blood `0.0.23` (pinned solely in root [`workspace.blood`](../workspace.blood))  
> **Parent PRD:** [`docs/REQUIREMENTS.md`](./REQUIREMENTS.md) (Sections 4.3–4.5 & Section 6 Upgradeability Policy)  
> **Architecture Source:** [`PLAN.md`](../PLAN.md)  
> **Status:** Implemented & Committed on `main` — In Final Full-Workspace QA Exit Gate Audit  
> **Lexicon-Aligned Public Names (Verified):** `marrow.verify.{Config, Verdict}`, `marrow.webhook.{Rule, Endpoint, ValidatingConfigSpec, MutatingConfigSpec}`, `marrow.kube.http.{FfiTls, FfiTlsDriver, FfiTlsConfig}`

---

## 1. Phase 4 — Formal Reconciler Verification Harness (`pkg/verify`)

### 1.1 Package & Capability Isolation
- **`pkg/verify`** (`package "marrow_verify"`, **`caps: []`**, `namespace marrow.verify`): pure, deterministic model-checking and property-shrinking harness built on `marrow_core`, `marrow_kube`, `marrow_ctrl` (and optionally Blood's `pkg/verify` strictly behind an internal adapter so zero `verify.*` types appear in `marrow.verify` `pub` signatures per `NFR-UPG-01` / `AC-UPG-01`).

### 1.2 Functional Requirements (`FR-401` – `FR-406`)

| ID | Requirement |
|---|---|
| **FR-401** | **`ReconcilerModel` & Deterministic Cluster Explorer (`Harness`):** Provide a pure `caps: []` deterministic state-machine explorer driving `MemoryCluster` + `Api.Faults` + `Controller` (over `pub shareable service ReconcileHandler`) across composable `ClusterAction`s: <br>• `.Reconcile(key: NamespacedName)` <br>• `.UserSpecUpdate { key, patch_json }` <br>• `.UserDelete(key)` <br>• `.ChildDeleted { gvr, key }` <br>• `.InjectConflict409` / `.InjectGone410` / `.InjectTransient503` <br>• `.DuplicateDelivery(key)` <br>• `.AdvanceClock(delta_ms: u64)`. <br>Supports bounded BFS/DFS exploration AND deterministic seeded randomized exploration (`VerifyConfig { seed, trials, max_steps, max_faults }`) with 100% reproducibility on both native and `--engine vm`. |
| **FR-402** | **5 Built-In Opt-In Universal Operator Invariants (`InvariantSet`):** Provide a one-call verification suite (`verify_reconciler(cfg, invariants) -> VerifyReport`) checking any subset (or `.all()`) of: <br>1. **Idempotency:** After convergence, re-reconciling performs **`0` mutating API calls** (`cluster.write_count()` delta `== 0`). <br>2. **Convergence (Liveness):** Under fair scheduling after injected faults cease, every active resource reaches `Ready=True` with `observedGeneration == generation` within `max_quiesce_steps`. <br>3. **Finalizer Termination:** After `.UserDelete(key)` is issued, bounded fair reconciliation cleans up external/child state and purges the object from `MemoryCluster` (proving no finalizer deadlock). <br>4. **No Orphaned Children:** Every child resource in watched `child_gvrs` either carries a valid `OwnerReference` pointing to an existing owner UID or is deleted during parent cleanup. <br>5. **Conflict Safety:** Under arbitrary `409 Conflict` injection during `apply`/`cleanup`/`patch_status`, no `.spec`/`.status` corruption occurs and convergence still holds once conflicts cease. |
| **FR-403** | **Automatic Counterexample Shrinking:** When any invariant fails, the harness MUST automatically shrink the failing `Vec<ClusterAction>` (delta-debugging / subsequence & action-simplification passes) to a **minimal reproducing sequence** that still violates the same invariant. |
| **FR-404** | **Readable Counterexample Trace & Deterministic Replay Token:** On failure, `VerifyFailure` (`Show`) prints: (a) violated invariant name + reason, (b) original vs shrunk step count, (c) numbered step-by-step action trace with key state/RV/condition diffs, and (d) a deterministic replay token/seed (`VerifyToken` / `--seed <N>` or `--replay <token>`) plus `replay(token)` API so any CI failure reproduces locally in milliseconds. |
| **FR-405** | **Mutation-Proof / Self-Check Hook (`assert_breaks`):** Provide `expect_violation(cfg, expected_invariant)` (wrapping Blood `verify.breaks` or Marrow's own assertion helper) so operator authors and CI can prove their verification suite actually catches deliberate regressions (e.g., forgetting finalizer removal). |
| **FR-406** | **Anti-Corruption Facade (`NFR-UPG-01`):** Any use of Blood's upstream `pkg/verify` MUST stay strictly internal; `marrow.verify` `pub` APIs expose exclusively Marrow-owned types (`ClusterAction`, `Invariant`, `VerifyConfig`, `VerifyReport`, `VerifyFailure`, `VerifyToken`). |

### 1.3 Phase 4 DX Requirements (`DX-401` – `DX-403`)

| ID | Requirement |
|---|---|
| **DX-401** | **<= 15 Lines to Formally Verify a Controller:** Wiring all 5 universal invariants onto any `ReconcileHandler` takes `<= 15` lines of Blood in a standard `test` block—no external model-checker DSL or separate TLA+ spec. |
| **DX-402** | **Instant Local Diagnosis:** Shrunk counterexamples fit in `< 10` lines of output, naming the exact invariant, minimal action list, and copy-pasteable replay command. |
| **DX-403** | **VM & Native Parity:** Verification suites run identically under `blood test` and `blood test --engine vm` with zero wall-clock sleeps (`caps: []`). |

### 1.4 Phase 4 Acceptance Criteria (`AC-401` – `AC-406`)

| ID | Verification Check (Pass/Fail) |
|---|---|
| **AC-401** | `pkg/verify` declares `caps: []`, compiles cleanly, and passes `blood check`, `blood lint`, `blood test`, and `blood test --engine vm` with `0` warnings. |
| **AC-402** | A reference well-behaved controller (with finalizer, child resource with `OwnerReference`, `Ready` condition, `ObservedGeneration`, no-op status skip) passes all 5 universal invariants (`Idempotency`, `Convergence`, `FinalizerTermination`, `NoOrphanedChildren`, `ConflictSafety`) across multi-seed exploration. |
| **AC-403** | Shrinking reduces a synthetic long failing sequence (e.g., `>= 10` actions with noise) to a minimal counterexample (`<= 3` actions) that reliably reproduces the exact invariant violation. |
| **AC-404** | Replaying a failure via its emitted `VerifyToken`/seed reproduces the identical failure trace 100% deterministically across repeated runs. |
| **AC-405** | `blood map --sig 'pkg/verify/**'` confirms `0` leaked upstream `verify.*` types in `marrow.verify` `pub` signatures (`AC-UPG-01`). |
| **AC-406** | **3-Bug Mutation Proof:** Deliberately injecting 3 classic operator bugs—(1) infinite reconcile loop (non-convergent requeue), (2) missing finalizer removal / deadlock on delete, and (3) non-idempotent child creation / status write on every reconcile—is caught, classified under the exact violated invariant, and shrunk automatically by `marrow.verify`. |

---

## 2. Phase 5 — Admission & Conversion Webhooks (`pkg/webhook`, `pkg/webhook_http`)

### 2.1 Package & Capability Isolation
- **`pkg/webhook`** (`package "marrow_webhook"`, **`caps: []`**, `namespace marrow.webhook`): pure Kubernetes admission & conversion wire types, RFC 6902 JSON Patch diffing, schema-driven validation, and typed handler dispatch (`marrow_core`, `marrow_schema`).
- **`pkg/webhook_http`** (`package "marrow_webhook_http"`, minimal host `caps`, `namespace marrow.webhook.http`): `WebhookServerConfig`, `CertReloader`, `priv layer WebhookApp: http.App` tested socketlessly via `http.Call.Loopback`, and `serve_webhooks` (zero `http.*` / `tls.*` / `watch.*` types leaked into `pub` signatures per `AC-UPG-01`).

### 2.2 Functional Requirements (`FR-501` – `FR-506`)

| ID | Requirement |
|---|---|
| **FR-501** | **Kubernetes `AdmissionReview` & `ConversionReview` Types:** Provide exact Kubernetes wire-JSON models in `pkg/webhook`: <br>• `admission.k8s.io/v1`: `AdmissionReview`, `AdmissionRequest` (`uid`, `kind`, `resource`, `ns` as JSON `"namespace"`, `name`, `operation: Operation` [`.Create` \| `.Update` \| `.Delete` \| `.Connect`], `object_json`, `old_object_json`, `dry_run`), `AdmissionResponse` (`uid`, `allowed: bool`, `status: Option<StatusError>`, `patch_b64: Option<str>`, `patch_type: Option<str>`, `warnings: Vec<str>`). <br>• `apiextensions.k8s.io/v1`: `ConversionReview`, `ConversionRequest` (`uid`, `desired_api_version`, `objects_json: Vec<str>`), `ConversionResponse` (`uid`, `converted_objects_json: Vec<str>`, `result_status`). |
| **FR-502** | **Pure RFC 6902 JSON Patch Diff Engine:** Provide `JsonPatchOp` (`.Add { path, value_json }`, `.Replace { path, value_json }`, `.Remove { path }`) and `diff_json_patch(old_json: str, new_json: str) -> Vec<JsonPatchOp>` (with RFC 6901 JSON Pointer escaping for `~` → `~0` and `/` → `~1`) plus deterministic JSON encoding and base64 encoding for `AdmissionResponse.patch_b64` (`patchType: "JSONPatch"`). If `old_json` and `new_json` are semantically equal, emit `0` patch ops and omit `patch`/`patchType`. |
| **FR-503** | **Typed Admission & Conversion Dispatch:** Provide pure service/dispatch helpers (`ValidatingHandler`, `MutatingHandler`, `ConversionHandler` + typed bridges `handle_validate<T>`, `handle_mutate<T>`, `handle_convert<From, To>`): <br>• `handle_validate`: decodes `AdmissionRequest.object_json` (and `old_object_json` on `.Update`), invokes validator, returns `AdmissionReview` echoing exact `request.uid` with `allowed: true` (and optional warnings) or `allowed: false` + `422 Invalid` / `403 Forbidden` `StatusError`. <br>• `handle_mutate`: decodes object, runs defaulter/mutator, computes minimal RFC 6902 JSON Patch via `diff_json_patch`, base64-encodes it, and returns `AdmissionReview` with `allowed: true` + `patchType: "JSONPatch"`. <br>• `handle_convert`: converts every object in `ConversionRequest.objects_json` to `desired_api_version` or returns a structured failure status if any conversion fails. |
| **FR-504** | **Single-Source-of-Truth `marrow.schema.Schema` Runtime Validator (`DX-003`):** Provide `validate_against_schema(schema: marrow.schema.Schema, object_json: str, old_object_json: Option<str>) -> Vec<ValidationError>` validating incoming admission JSON directly against the exact `marrow.schema.Schema` used to emit CRD YAML (type checks, `required`, `minimum`/`maximum`, `minLength`/`maxLength`, `enum`, `minItems`/`maxItems`, and immutability on `.Update` when `.immutable()` is set). |
| **FR-505** | **Webhook Manifest Spec (`ValidatingWebhookConfig` / `MutatingWebhookConfig`):** Provide declarative builders emitting valid `admissionregistration.k8s.io/v1` YAML (`ValidatingWebhookConfiguration`, `MutatingWebhookConfiguration`) via `pkg/schema` / `pkg/webhook` so Phase 6 `marrow gen manifests` emits drift-free webhook manifests. |
| **FR-506** | **Live Webhook HTTP Server & Cert Hot-Reload (`pkg/webhook_http`):** Provide: <br>• `WebhookServerConfig` (`bind_addr`, `cert_path`, `key_path`, route paths for `/validate`, `/mutate`, `/convert`, `/healthz`). <br>• `CertReloader`: loads TLS cert/key PEM pair, detects file content/mtime changes cleanly (reload-safe without dropping server state; rejects invalid/empty PEM updates while keeping the last valid cert active). <br>• `priv layer WebhookApp: http.App` routing `POST /validate`, `POST /mutate`, `POST /convert`, and `GET /healthz`, returning `400 Bad Request` on malformed JSON, `404` on unknown routes, `405` on wrong HTTP methods; tested socketlessly via `http.Call.Loopback`; exposes `serve_webhooks` with zero `http.*`/`tls.*`/`watch.*` types in `pub` signatures. |

### 2.3 Phase 5 DX Requirements (`DX-501` – `DX-503`)

| ID | Requirement |
|---|---|
| **DX-501** | **Zero Manual JSON Patch Authoring:** Mutating webhooks simply mutate a typed Blood struct (`defaulter(mut obj)`); Marrow automatically computes, escapes, and base64-encodes the minimal RFC 6902 JSON Patch. |
| **DX-502** | **Single-Source Validation:** Authors reuse their existing `marrow.schema.Schema` directly inside validating webhooks—eliminating divergence between CRD OpenAPI YAML and webhook validation. |
| **DX-503** | **Socketless Millisecond Webhook Tests:** Full HTTP `AdmissionReview` and `ConversionReview` round-trip tests run via `http.Call.Loopback` in milliseconds with zero TLS certs or open ports required. |

### 2.4 Phase 5 Acceptance Criteria (`AC-501` – `AC-506`)

| ID | Verification Check (Pass/Fail) |
|---|---|
| **AC-501** | `pkg/webhook` (`caps: []`) and `pkg/webhook_http` compile cleanly and pass `blood check`, `blood lint`, and `blood test` with `0` warnings; `blood map --sig 'pkg/webhook**'` confirms `0` leaked `http.*`, `tls.*`, `yaml.*`, or `watch.*` types (`AC-UPG-01`). |
| **AC-502** | `AdmissionReview` & `ConversionReview` wire JSON tests round-trip real Kubernetes `admission.k8s.io/v1` and `apiextensions.k8s.io/v1` fixtures accurately, always echoing `request.uid`. |
| **AC-503** | `diff_json_patch` generates minimal valid RFC 6902 patches for add/replace/remove, nested objects, arrays, and RFC 6901 `~`/`/` key escaping, and emits empty patch on no-op mutations. |
| **AC-504** | `validate_against_schema` enforces `required`, types, numeric/string/array bounds, `enum`, and `.immutable()` field rejection on `.Update` using the exact `marrow.schema.Schema` definition. |
| **AC-505** | `CertReloader` unit tests (via `TempDir`) verify initial load, hot-reload detection when cert/key PEM changes, and safe fallback preserving previous cert on malformed reload. |
| **AC-506** | `pkg/webhook_http` `http.Call.Loopback` tests verify: (a) validating allow + reject (`allowed: false` + `422`), (b) mutating defaulting returning valid base64 RFC 6902 JSON Patch, (c) multi-version CRD conversion (`v1alpha1` → `v1`), and (d) `400`/`404`/`405` error handling. |

---

## 3. Phase 6 — Developer CLI (`cmd/marrow`), Reference Operator (`examples/cronjob`), & Hardening

### 3.1 Functional Requirements (`FR-601` – `FR-606`)

| ID | Requirement |
|---|---|
| **FR-601** | **`marrow` CLI (`cmd/marrow`, `package "marrow_cli"`, binary `marrow`):** Built with `@derive(cli.Command)` providing 6 subcommands with clean exit codes (`0` success, non-zero actionable stderr on failure): <br>• `marrow init --domain <d> --name <n> [--dir <path>]`: scaffolds a Blood operator workspace (`workspace.blood` pinned to `0.0.23`, hermetic `caps: []` API/reconciler package, thin `cmd/manager` binary package, multi-stage distroless/scratch `Dockerfile`, and starter tests). <br>• `marrow create api --group <g> --version <v> --kind <K> [--plural <p>] [--dir <path>]`: scaffolds typed `<Kind>Spec`/`<Kind>Status` implementing `Resource`, `marrow.schema.CrdSpec`, typestate `ReconcileHandler`, and a pre-wired `marrow.verify` proof test file! <br>• `marrow create webhook --group <g> --version <v> --kind <K> [--defaulting] [--validating] [--dir <path>]`: scaffolds typed webhook handlers + socketless loopback test. <br>• `marrow gen manifests [--dir <path>] [--out <dir>] [--check]`: emits deterministic `config/crd/`, `config/rbac/`, and `config/webhook/` YAML; `--check` exits non-zero with a clear diff summary if on-disk manifests have drifted (`DX-002`). <br>• `marrow verify [--dir <path>] [--seed <n>]`: invokes `blood test --engine vm` across verification suites and prints a concise summary of proved invariants. <br>• `marrow doctor [--dir <path>]`: checks Blood toolchain version match against `workspace.blood`, single-point `toolchain:` pinning (`NFR-UPG-03`), `caps: []` isolation audit on pure/reconciler packages, and optional `kubectl`/`kind` availability. |
| **FR-602** | **Reference Operator (`examples/cronjob`, `caps: []` reconciler + runnable manager):** Complete Blood port + upgrade of the Kubebuilder CronJob tutorial: <br>• `CronJob` CRD via `marrow.schema.CrdSpec` (`batch.marrow.io/v1`, `schedule`, `startingDeadlineSeconds`, `concurrencyPolicy` [`Allow` \| `Forbid` \| `Replace`], `suspend`, `successfulJobsHistoryLimit`, `failedJobsHistoryLimit`, `/status` subresource, printer columns). <br>• Pure cron expression parser (`minute hour dom month dow`, `*`, `*/n`, ranges, lists) & deterministic `next_scheduled_time(expr, after_epoch_secs)` calculator. <br>• Typestate `CronJob` `ReconcileHandler` (`apply` + `cleanup` with finalizer): creates owned `Job` children with controller `OwnerReference`, enforces `Allow`/`Forbid`/`Replace` concurrency policy, prunes completed/failed jobs beyond history limits, updates `CronJobStatus` (`active`, `lastScheduleTime`, `Ready` condition, `ObservedGeneration`), and returns `.RequeueAfter(next_tick)` deterministically. |
| **FR-603** | **CronJob Deterministic Virtual-Time & Formal Verification Suite:** <br>• `SimClock` virtual-time scheduling tests advancing across multiple cron ticks verifying `Allow`, `Forbid`, `Replace`, `suspend: true`, and history-limit pruning in milliseconds. <br>• Formal `marrow.verify` proof tests proving all 5 universal invariants (`Idempotency`, `Convergence`, `FinalizerTermination`, `NoOrphanedChildren`, `ConflictSafety`) on the real `CronJob` reconciler! |
| **FR-604** | **`Transport.FfiTls` Production TLS Contract & Bridge (`DEBT-004` Hardening):** Provide a clean, audited-TLS-ready contract/package (`pkg/kube_ffitls` or `FfiTlsConfig` + `extern service` C-ABI contract over `service marrow.kube.Transport`) documenting and testing the drop-in TLS adapter boundary for OpenSSL/rustls (supporting CA bundle, client-cert mTLS, and custom verification policies that `pkg/tls` lacks per `DEBT-004`/`DEBT-005`) without leaking any C/FFI types into `marrow.kube` `pub` signatures. |
| **FR-605** | **Performance & Allocation Guardrails (`@budget` + Benchmarks):** Add a consolidated benchmark / allocation-guard test suite across `pkg/core` (metadata lookup, key formatting, cursor peek), `pkg/kube` (watch frame header scan), `pkg/ctrl` (predicate & queue hot paths), and `examples/cronjob` (single reconcile hot path) verifying zero-alloc hot paths via private `@budget(max_heap_allocs: 0)` wrappers and recording baseline metrics. |
| **FR-606** | **Native Binary Build & End-to-End Packaging:** `blood build` produces a working native `marrow` CLI binary (`cmd/marrow`) and `examples/cronjob` manifests/binary; `marrow doctor` passes cleanly against the Marrow workspace itself and against a freshly `marrow init`-ed workspace! |

### 3.2 Phase 6 DX Requirements (`DX-601` – `DX-604`)

| ID | Requirement |
|---|---|
| **DX-601** | **< 5-Minute End-to-End Onboarding (`DX-001`):** Running `marrow init` → `marrow create api` → `marrow gen manifests` → `marrow doctor` inside a temp directory produces a clean, readable, zero-boilerplate operator workspace (`caps: []` reconciler, `0` DeepCopy files, `0` magic comments). |
| **DX-602** | **CI Drift Detection Out of the Box:** `marrow gen manifests --check` exits `0` when fresh and non-zero with the exact drifted filename when edited, directly replacing `make manifests && git diff --exit-code`. |
| **DX-603** | **Clear `marrow doctor` Security & Upgradeability Report:** `marrow doctor` prints a clear pass/fail checklist (Toolchain pin, `caps: []` reconciler isolation, cluster tooling status) with remediation commands for any failure. |
| **DX-604** | **Showcase-Quality Reference Operator:** `examples/cronjob` serves as Marrow's living comparison against Kubebuilder's CronJob tutorial—demonstrating shorter code, zero DeepCopy/comment markers, millisecond virtual-time tests, and formal invariant proofs. |

### 3.3 Phase 6 Acceptance Criteria (`AC-601` – `AC-608`)

| ID | Verification Check (Pass/Fail) |
|---|---|
| **AC-601** | `blood build` compiles the `marrow` CLI binary (`cmd/marrow`) cleanly with `0` errors and `0` warnings. |
| **AC-602** | End-to-end CLI tests (in `TempDir`) pass for `marrow init`, `marrow create api`, `marrow create webhook`, `marrow gen manifests`, `marrow gen manifests --check` (both clean exit `0` and drift-detected non-zero), and `marrow doctor`. |
| **AC-603** | `marrow doctor` passes on the Marrow workspace itself and catches a deliberate `caps: [.Net]` violation in a reconciler package or duplicate `toolchain:` pin. |
| **AC-604** | `examples/cronjob` core/reconciler package declares `caps: []`, emits valid `apiextensions.k8s.io/v1` CRD + `rbac.authorization.k8s.io/v1` ClusterRole YAML, and passes all cron parser, `Allow`/`Forbid`/`Replace` concurrency, history-limit pruning, and `SimClock` virtual-time tests. |
| **AC-605** | `examples/cronjob` passes all 5 universal `marrow.verify` invariants (`Idempotency`, `Convergence`, `FinalizerTermination`, `NoOrphanedChildren`, `ConflictSafety`) on both native and `--engine vm`. |
| **AC-606** | `Transport.FfiTls` bridge/facade compiles, passes unit tests verifying config/mTLS validation and `Transport` service wiring, and leaks `0` FFI/C types into `marrow.kube` public signatures. |
| **AC-607** | Allocation & hot-path guard suite passes all `@budget(max_heap_allocs: 0)` wrappers across `pkg/core`, `pkg/kube`, `pkg/ctrl`, and `examples/cronjob`. |
| **AC-608** | Full workspace release gate: `blood check`, `blood lint`, `blood test`, and `blood test --engine vm` (on all pure packages) exit `0` with `0` errors and `0` warnings across every member in `workspace.blood`. |

---

## 4. Standing Upgradeability & Final Release Gate (`AC-UPG-01` – `AC-UPG-04`)

Mandatory for Product Owner sign-off on **each** of Phases 4, 5, and 6 (per [`docs/REQUIREMENTS.md` Section 6.2](./REQUIREMENTS.md#62-standing-product-owner-upgradeability-gate-ac-upg-01--ac-upg-04)):

| ID | Gate Verification |
|---|---|
| **AC-UPG-01** | `blood map --sig 'pkg/**'` confirms **`0`** leaked external Blood `pkg/*` types (`yaml.*`, `http.*`, `tls.*`, `verify.*`, `metrics.*`, `otel.*`, `schedule.*`, `ratelimit.*`, `diff.*`, `watch.*`, `cli.*`) or `std.crypto.*` types in any `marrow.*` library `pub` signature. |
| **AC-UPG-02** | Root `workspace.blood` is the **sole** `toolchain: "0.0.23"` pin; all 7 pure packages (`pkg/core`, `pkg/schema`, `pkg/kube`, `pkg/ctrl`, `pkg/verify`, `pkg/webhook`, `examples/cronjob`) declare **`caps: []`**; host capabilities remain isolated strictly in `pkg/kube_http` (including `ffitls.blood`), `pkg/ctrl_http`, `pkg/webhook_http`, and `cmd/marrow`. |
| **AC-UPG-03** | `blood check` and `blood lint` pass with `0` errors and `0` warnings across the entire workspace, with explicit `pub`/`priv` visibility and zero deprecated Blood syntax. |
| **AC-UPG-04** | [`docs/REQUIREMENTS.md` Section 6.3](./REQUIREMENTS.md#63-blood-pre-10-debt-register) Debt Register updated at each phase closeout with any new Blood `v0.0.23` constraints discovered (e.g., `pkg/verify`, `pkg/watch`, `@derive(cli.Command)`, or `extern service` FFI details). |
