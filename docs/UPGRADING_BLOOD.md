# Upgrading Blood in Marrow (`0.0.30` → `1.0`)

> **Policy Reference:** [`docs/REQUIREMENTS.md`](./REQUIREMENTS.md) — Section 6 (`NFR-UPG-01` – `NFR-UPG-05`, `AC-UPG-01` – `AC-UPG-04`, Debt Register).  
> **Goal:** Upgrade the pinned Blood toolchain safely in a single PR with **zero breaking changes** to downstream user operators.

---

## Preconditions

- Start from a clean working tree on a dedicated branch (e.g., `chore/blood-0.0.24`).
- Confirm the current baseline passes before touching any files:
  ```sh
  blood check && blood lint && blood test
  ```

---

## Step-by-Step Upgrade Procedure

### 1. Check Available Releases & Changelog
Inspect available Blood updates and review upstream release notes for syntax changes, `std` signature changes, or `pkg/*` breaking updates:
```sh
blood update --check
```

### 2. Install the Target Toolchain
Install the target version (keeping the prior version available for instant rollback):
```sh
blood toolchain install <NEW_VERSION>
blood toolchain list
```

### 3. Bump the Single Toolchain Pin & Refresh Dependencies
Edit **only** root [`workspace.blood`](../workspace.blood) (`NFR-UPG-03` — never duplicate `toolchain:` in member `package.blood` files):

The same change has to update the downloads and digests in `Dockerfile` and `scripts/ci-tools.sh`, and the defaults in `cmd/marrow`. `scripts/toolchain-pins.sh` checks that they agree.

```blood
Workspace {
    members: ["pkg/core", "pkg/schema", ...]
    toolchain: "<NEW_VERSION>"
}
```
Then refresh workspace package dependencies and `package.lock`:
```sh
blood pkg update
```

### 4. Run Automated Migrations (If Provided by Blood)
If the Blood release ships automated syntax/API rewrite passes or lint autofixes, preview and apply them first:
```sh
# Run any release-announced rewrite pass (example):
blood rewrite --pass <PASS_NAME>

# Preview, then apply lint autofixes:
blood lint --fix --dry-run
blood lint --fix
```

### 5. Full Compiler & Lint Sweep
Collect every type, ownership, and capability diagnostic across the workspace in one pass:
```sh
blood check --all-errors
```
- Fix breaking `pkg/*` or `std` changes **strictly inside Marrow's internal adapter modules** (`NFR-UPG-01`, `NFR-UPG-04`). Do **not** push Blood `0.x` churn into `marrow.*` public APIs or user reconciler signatures.
- Re-run `blood check && blood lint` until both exit `0` with `0` warnings (and `blood build` for any binary targets such as `cmd/marrow` and `examples/*`).

### 6. Public API Leak Audit (`AC-UPG-01` / `NFR-UPG-01`)
Inspect every public signature across Marrow library packages to verify no external/pre-alpha Blood `pkg/*` types (`yaml.*`, `http.*`, `tls.*`, `verify.*`, `metrics.*`, `otel.*`, `schedule.*`, `ratelimit.*`, `diff.*`, `watch.*`), `std.crypto.*`/`SipKey`, or FFI/TLS internals (`std.ffi.*`, `CurlTls`) leaked into `marrow.*` `pub` APIs:
```sh
blood map --sig 'marrow.*'
```
Quick leak scan (must return **0** matches on `pub` signatures):
```sh
(blood map --sig 'marrow.*'; blood map --sig 'examples.cronjob.*') | grep -E '(^|[^a-zA-Z0-9_.])(yaml|http|tls|verify|metrics|otel|schedule|ratelimit|diff|watch)\.[A-Z]|std\.crypto\.|SipKey|std\.ffi\.|CurlTls' || echo "CLEAN: no leaked external types"
```
Also verify capability isolation (`AC-UPG-02`): confirm all pure/reconciler packages (`pkg/core`, `pkg/schema`, `pkg/cron`, `pkg/kube`, `pkg/k8s`, `pkg/ctrl`, `pkg/verify`, `pkg/webhook`, `examples/cronjob`) still declare `caps: []` via `marrow doctor`.

### 7. Run Full Test & Verification Suite
Execute native dev, deterministic VM, and targeted release-mode tests (see [Test Tiers & Execution Modes](#test-tiers--execution-modes) below), including `@budget(max_heap_allocs: 0)` hot-path guards:
```sh
blood test
blood test --engine vm pkg/core
blood test --engine vm pkg/schema
blood test --engine vm pkg/kube
blood test --engine vm pkg/k8s
blood test --engine vm pkg/cron
blood test --engine vm pkg/ctrl
blood test --engine vm pkg/verify
blood test --engine vm pkg/webhook
blood test --engine vm examples/cronjob
marrow verify --engine native --release --target pkg/core
marrow doctor
```
Verify example operators (`examples/*`) compile and pass all tests with **0** edits to user reconciler logic (`NFR-UPG-04`).

### 8. Review & Update the Blood Pre-1.0 Debt Register (`AC-UPG-04`)
Open [`docs/REQUIREMENTS.md`](./REQUIREMENTS.md#63-blood-pre-10-debt-register) and check every active `DEBT-NNN` entry:
- **Retire** any workaround no longer needed (e.g., if `pkg/yaml` adds a deterministic block-YAML AST builder for `DEBT-003`, or once Blood native TLS is formally audited for `DEBT-004`).
- **Log** any new Blood `0.x` limitation or adapter workaround introduced during this upgrade with its owner package, insulation layer, and retirement trigger.
- Update the `Target Toolchain` header in `docs/REQUIREMENTS.md`.

### 9. Commit & Ship
Commit the upgrade as a self-contained PR (`workspace.blood`, `package.lock`, localized internal adapter updates, and `docs/REQUIREMENTS.md` Debt Register updates). Include a one-line downstream migration note confirming whether user operators require any changes (at best none in `pkg/reconciler`; the generated files always carry the version, see [Upgrade an operator project](#upgrade-an-operator-project)).

### Notes from the `0.0.28` → `0.0.30` upgrade

- On ARM64, use Clang 18 or newer, or Apple Clang 17 or newer. The x86-64 minimum remains Clang 16.
- Refresh the generated files, vendored packages and lockfile using [Upgrade an operator project](#upgrade-an-operator-project). Reconciler code needs no changes for Marrow.
- Blood 0.0.29 moved YAML parsing to `yaml.Doc.parse`. The kubeconfig reader expects one document. Only the manifest bundle tests opt into `yaml.Options { documents: .Stream }`.
- Native dependencies use `Ffi.links`. The webhook server still links OpenSSL only on Linux.

### Notes from the `0.0.26` → `0.0.28` upgrade

A project that an earlier `marrow init` made does need changes this time. See [Upgrade an operator project](#upgrade-an-operator-project).

- Every root `Grant` in `workspace.blood` needs `source: .Blood`.
- HTTP functions that can open a connection now need a `tls.Tls` service. That stays inside `pkg/kube_http`: `BloodHttp` provides `tls.Disabled` and refuses `https://`, and `AwsLcDriver` provides AWS-LC.
- The manager program parses its flags first and then provides `LibcurlDriver` or `AwsLcDriver` in `main`. For the second one its `package.blood` has to list `tls.awslc`.
- The first build downloads the AWS-LC archive from `anoma.ly`, checked against a SHA-256 digest that Blood pins. A build without network access has to run `blood pkg fetch` before.

### Notes from the `0.0.23` → `0.0.26` upgrade

- `http.ClientReactorCore` submit calls now raise `ClientError`, and closing takes a mode. Both changes stay inside `pkg/kube_http`.
- A package must declare every package it names. `pkg/kube_http` lists `tls` directly, so workspaces that use it drop the `Grant` for `["http", "tls"]`. The lock step rejects the redundant grant.
- `std.sys.IoKind` and `http.RequestError` gained variants, which exhaustive matches must cover.
- User operators that do not use those APIs need only the new toolchain pin.

---

## Upgrade an Operator Project

The version of Blood is in several generated files: `workspace.blood`, `marrow.json` and the `Dockerfile`, which also has the digests. If one of them stays behind, the image does not build, or a later `marrow create` puts the old version back. So generate them again instead of editing each one. Your types and reconcilers in `pkg/reconciler` stay as they are.

1. Commit your project, so that `git diff` shows what the next steps change.
2. Install the new Blood, build the new `marrow`, and set `MARROW` to the new Marrow checkout.
3. In an empty directory, repeat the commands that made your project, with the new `marrow`. `marrow.json` lists the name, the domain, every API and every webhook:
   ```sh
   fresh=$(mktemp -d)
   marrow init --domain example.io --name my-op --dir "$fresh"
   marrow create api --group shop --version v1 --kind Order --dir "$fresh"
   marrow create webhook --group shop --version v1 --kind Order --defaulting --validating --dir "$fresh"
   ```
4. From your project, take over the generated files, but not `pkg/`:
   ```sh
   cp -R "$fresh/workspace.blood" "$fresh/marrow.json" "$fresh/Dockerfile" "$fresh/cmd" .
   git diff workspace.blood marrow.json Dockerfile cmd
   ```
   If you had changed one of them yourself, put your change back in. Your `README.md` still names the old versions. Copy that too if you never edited it.
5. Replace the Marrow packages. Others in `vendor/` stay as they are:
   ```sh
   : "${MARROW:?set it to your Marrow checkout}"
   for pkg in vendor/*/; do
       pkg=${pkg%/}; from="$MARROW/pkg/${pkg#vendor/}"
       if [ -d "$from" ]; then rm -r "$pkg" && cp -R "$from" vendor/; fi
   done
   blood pkg lock
   ```
6. Check the result, then build the image as before:
   ```sh
   marrow gen manifests
   blood check
   marrow verify
   marrow doctor
   ```

---

## Test Tiers & Execution Modes

Blood `0.0.30` separates native binary tests from deterministic VM-fiber tests. Choosing the right execution tier keeps inner-loop feedback fast while preserving formal verification soundness:

| Mode | Command | Compilation / Engine | Best Used For | Notes & Constraints |
|---|---|---|---|---|
| **Default test run** | `blood test [TARGET]` | Automatic engine selection | Fast inner-loop unit tests across all packages (`pkg/core`, `pkg/schema`, `pkg/kube`, `cmd/marrow`, `@budget(max_heap_allocs: 0)` guards). | Blood selects the engine for each test. Use `--engine native` to require native execution on a compatible target. |
| **Deterministic VM** | `blood test --engine vm [TARGET]` | Blood VM + deterministic scheduler | Required for `std.tasks.Tasks.Deterministic`, `std.tasks.SimClock` virtual-time fiber interleavings, and `marrow.verify` exhaustive formal proofs (`pkg/cron`, `pkg/ctrl`, `pkg/verify`, `pkg/webhook`, `examples/cronjob`). | Supports `--seed N` and `--replay bt1_...` for 100% reproducible counterexamples. Cannot be combined with `--release` in Blood `0.0.30`. |
| **Native Release** | `blood test --release [TARGET]` | Native `--release` (`-O2`) | Release-optimized verification of pure/native packages, hot-path codecs, and allocation budgets (`pkg/core`, `pkg/schema`, `cmd/marrow`). | By design in Blood `0.0.30`, `--release` refuses VM-fiber (`Tasks.Deterministic`/`SimClock`) tests — target native packages or run VM suites separately. |

The VM gate covers all nine capability-free packages. Blood 0.0.30 needs an explicit simulated clock read in the Kubernetes service tests to select the deterministic runtime. Without it, the VM refuses the in-memory and scripted cases as host effects. Use `blood test pkg/kube` or `blood test --engine vm pkg/kube` for all cases. Forcing `--engine native` refuses the simulated ones, which are most of them. A native-only subset such as `blood test --engine native pkg/kube/types_tests.blood` remains available.

### Using `marrow verify` Across Modes

`marrow verify` wraps `blood test` with explicit engine selection, optional `--release`, optional `--target`, and `--seed` forwarding:

```sh
# 1. Run deterministic proofs on a pure target with the default VM engine
marrow verify --target pkg/verify
marrow verify --seed 12345 --target examples/cronjob

# 2. Optimized native release tests on pure/native targets
marrow verify --engine native --release --target pkg/core
marrow verify --engine native --release --target pkg/schema

# 3. Preview the exact underlying blood command without executing it
marrow verify --engine native --release --target pkg/core --dry-run
```

Without a target, `marrow verify` requests VM execution for the whole workspace. In Marrow itself, host and FFI tests need native execution. Use `blood test` for the whole workspace and the eight targeted VM commands above for deterministic coverage.

If `--release` is accidentally paired with `--engine vm` (or the default VM engine), `marrow verify` exits `1` immediately with an actionable hint directing you to `marrow verify --engine native --release` instead of failing mid-run inside `blood test`.

---

## Rollback Procedure

If a regression is discovered after upgrading:
1. Revert the upgrade commit (`workspace.blood`, `package.lock`, and adapter changes).
2. Confirm the prior toolchain is still installed (`blood toolchain list`) and re-verify:
   ```sh
   blood check && blood lint && blood test
   ```
