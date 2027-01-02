# Contributing to Marrow

Thank you for contributing to Marrow! Marrow is built on strict compile-time guarantees, zero-boilerplate developer experience, and painless upgrades as Blood evolves toward `1.0`.

---

## Local Development Workflow

1. Install the pinned Blood toolchain listed in [`workspace.blood`](workspace.blood) (`0.0.30`).
2. Run fast inner-loop tests on the package you are editing:
   ```sh
   blood test pkg/core
   blood test --engine vm pkg/ctrl
   ```
3. Before opening a pull request, run the full finish gate across the entire workspace:
   ```sh
   blood check
   blood lint
   blood test
   for p in core schema kube k8s cron ctrl verify webhook; do blood test --engine vm pkg/$p; done
   blood test --engine vm examples/cronjob
   blood build marrow.cli.main -o /tmp/marrow && /tmp/marrow doctor && rm -f /tmp/marrow
   ```
4. After a change to `config/`, the chart or a script, also run the tests for it. The kind and webhook runs need Docker.
   ```sh
   make manifests && python3 scripts/test_manifests.py
   python3 scripts/test_k8s_types.py && python3 scripts/k8s_types.py --check   # downloads the API definition
   python3 scripts/test_verify_release.py && python3 scripts/test_release_order.py
   python3 scripts/load/run.py soak --minutes 1      # after make manager
   python3 scripts/load/run.py tls                   # needs a Python with TLS 1.3
   python3 scripts/load/run.py one-cpu               # Linux only
   scripts/test-webhook-tls.sh plain                 # Linux containers
   make test-e2e IMG=marrow-cronjob:dev              # three disposable kind clusters
   ```

---

## Architectural & Quality Invariants (PR Checklist)

Every pull request must uphold these invariants:

1. **Strict `caps: []` Isolation (`NFR-UPG-03`):**
   - Pure packages (`pkg/core`, `pkg/schema`, `pkg/cron`, `pkg/kube`, `pkg/ctrl`, `pkg/verify`, `pkg/webhook`, `examples/cronjob`) MUST keep `caps: []`.
   - Host I/O (`http`, `tls`, filesystem, env, process) belongs exclusively in adapter/binary packages (`pkg/*_http`, `pkg/*tls`, `cmd/marrow`, the example binaries).
2. **Anti-Corruption Facades — Zero External Type Leaks (`AC-UPG-01`):**
   - External/first-party `pkg/*` types (`yaml.*`, `http.*`, `tls.*`, `verify.*`, `std.crypto.*`, `watch.*`, `metrics.*`, `otel.*`) MUST NOT appear in any `pub` signature of `marrow.*` or `examples.*`.
   - Audit locally with:
     ```sh
     blood map --sig 'marrow.*'
     ```
3. **Zero Lint Findings & Future-Proof Blood Syntax (`AC-UPG-03`):**
   - Always write explicit `pub` or `priv` on every top-level item and struct field.
   - Use free `priv fn` helpers for package-private functions shared with sibling `*_tests.blood`.
   - Never call `str.clear()` in library or test code (it demotes `Pure` tests to uncacheable `HostEffectful`; reuse `std.bytes.Bytes.clear()` instead).
   - Put `@budget(max_heap_allocs: 0)` ONLY on `priv fn` test wrappers, never on exported library leaves.
   - Document every `pub` type, variant, field, trait, service, layer, and function with `///` doc comments.
4. **Single-Point Toolchain Pinning (`AC-UPG-02`):**
   - Pin `toolchain` exclusively in root [`workspace.blood`](workspace.blood)—never in member `package.blood` files.
   - When bumping Blood versions, follow [`docs/UPGRADING_BLOOD.md`](docs/UPGRADING_BLOOD.md) and update the Blood Pre-1.0 Debt Register in [`docs/REQUIREMENTS.md`](docs/REQUIREMENTS.md).
5. **Clean Commit History:**
   - Use [Conventional Commits](https://www.conventionalcommits.org/) (`feat(ctrl): ...`, `fix(kube): ...`, `docs: ...`, `ci: ...`).
   - Keep commits atomic and bisectable (do not commit `.blood/`, local paths, or temporary build outputs).

---

## Security & Pre-Alpha TLS Note

Blood `0.0.30`'s `pkg/tls`, its AWS-LC binding `tls.awslc` and `pkg/http/tls` are unaudited pre-alpha. Do not expose `pkg/tls` internals in public Marrow APIs; TLS clients implement `marrow.kube.http.FfiTlsDriver` (`pkg/kube_http/ffitls.blood`), as `LibcurlDriver` and `AwsLcDriver` do. A program can provide `AwsLcDriver` only directly in `main`, and its package has to list `tls.awslc`.

## CI and release integrity

Review workflow, lockfile, compiler and native source changes before running them locally. CI runs untrusted PR code on disposable runners with read-only repository access. Do not pass credentials to PR jobs, use privileged PR triggers, or interpolate event text into shell scripts. Use quoted environment variables and validate input against the expected format. Keep the checkout action pinned to a full commit and review any new SHA before adding it to the repository Actions allowlist. When upgrading Blood, update the digests for AMD64 and ARM64 in `scripts/ci-tools.sh` and the `Dockerfile` and the version check in `ci.yml` alongside the workspace pin.

Every job with a compiler or a cluster runs on AMD64 (`ubuntu-24.04`) and on ARM64 (`ubuntu-24.04-arm`), because both are released. ARM64 has its own code generation, treats `char` as unsigned and orders memory accesses more freely, so the compiler tests, the C code under the sanitizers and the kind tests can each fail there alone. The jobs run in parallel, so the wait stays as long as the slowest job, about 22 minutes for the sanitizers. A fault that only the release finds is expensive: the tag cannot be moved, so the version number is lost.

A pull request that changes only `docs/` and the Markdown files in the root skips the long jobs. Everything runs on main. The job `CI passed` succeeds only when every other job passed, or was skipped for that reason, so it is the one check that the rule for main needs to require. A release needs every job to have run on its pull request and on main, so a pull request with only text cannot be released directly.

Record the full PR head SHA independently when reviewing the diff. From a trusted copy of the preflight script, run the following before merging, substituting the PR number and recorded SHA.

```sh
python3 scripts/verify-release.py --pr-only "$PR_NUMBER" "$REVIEWED_SHA"
```

Merge the reviewed tree into an up-to-date main using a signed merge or squash commit. Wait for the push workflow, then repeat without `--pr-only`.

```sh
python3 scripts/verify-release.py "$PR_NUMBER" "$REVIEWED_SHA"
```

The second check requires GitHub signature verification, matching Git trees, every CI job successful on each revision, and the merge commit at the tip of main. If GitHub drops the PR association after merge, the script matches the job names and exact URLs from the latest CI attempt against `gh pr checks`. When you add or rename a CI job, update `JOBS` in the script. `scripts/test_verify_release.py` fails otherwise. If the tree or branch changed, review the new revision. After approval, create an annotated tag on that exact verified merge commit. Signing the tag is optional: the release workflow requires GitHub's signature on the merge commit, and it signs the image, the chart and the checksums itself. It refuses a lightweight tag and a tag on any other commit. Do not merge anything else to main until the release is drafted. This read-only script does not merge or publish. It cannot prevent branch rewrites or guarantee the identity of every contributor. Use server-side rules to require reviews, checks and verified signatures and block force pushes when available.

### The release chain

`release.yml` runs `scripts/release.sh build` and `test` once for each architecture, each on a runner of that architecture, and `publish` once at the end. Jobs hand on digests only. The images travel through the registry, where a digest names exact bytes.

| Step | What goes wrong without it |
|---|---|
| 1. `verify`: annotated tag on the tip of main, signed merge, every CI job passed on both architectures | Unreviewed or untested code gets released |
| 2. `build`: push by digest only, with SBOM and provenance | With a tag, users could install an image that no test has seen |
| 3. `build`: the registry returns the same bytes, one image of this architecture and its attestation | A wrong runner or a missing SBOM is found only after the tests, or never |
| 4. `test`: pull that digest without a token, compare the version of both programs, run every kind scenario | A broken image for one architecture reaches users. With a token, the tested code could publish |
| 5. `test`: hand on the tested digest and the checksum of the chart content, only after the tests | Nobody can tell which bytes passed |
| 6. `publish`: every job succeeded, main has not moved, no draft exists | One architecture is missing or untested, or a version changes after its release |
| 7. `publish`: built digest = tested digest, and the chart has the tested content | An image or chart that was swapped after the test gets published |
| 8. `publish`: read both images again and compare their digest, architecture and attestation | AMD64 and ARM64 change places, and nodes start the wrong program |
| 9. `publish`: the index holds exactly what the two digests hold. Push it by digest | An index with one architecture, or with something untested, passes unnoticed |
| 10. `publish`: sign the index and each image | Users cannot tell our images from others. Nothing untested ever has our signature |
| 11. `publish`: tag the version and compare its digest | The version could name something else than the signed index |
| 12. `publish`: push the chart, sign it, pull it by version and compare | Users could get another chart than the tested one |
| 13. `publish`: write the index digest into the manifests, sign the checksums, draft the pre-release | A manifest could install an image that is not in this release |

`scripts/test_release_order.py` runs these jobs with fake tools, as `release.yml` connects them. When you change a step, break it on purpose and see that test fail. It cannot check GitHub's runners and permissions, GHCR or cosign.
