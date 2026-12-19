# Release runbook

Gitea is the source, branch, tag and release authority. GitHub is a public
mirror and publishes the matching GHCR image used by Community Applications.
Release tags are protected, annotated and immutable. Never recreate or move a
published `v*` tag.

## Persistent prerequisites

- Gitea `main` rejects direct and force pushes and requires the six
  [ADR-026](../decisions/ADR-026-rust-release-and-maintenance-policy.md)
  contexts: `backend`, `frontend`, `reference-parity`, `rust-candidate`,
  `rust-audit` and `docker-smoke`.
- `v*` tags are protected and restricted to the release operator.
- Gitea automatically deletes merged branches.
- The trusted Docker runner is online; Actions are not manually rerun to hide a
  failing or unavailable gate.
- GitHub `main` and release tags mirror exact Gitea objects.
- The GHCR package is public before anonymous digest verification.

## Mirror authority

Enable publication only after testing the sync app in a disposable mirror.
Keep GitHub write access exclusive to that app. Protect workflow files, restrict
Actions and package access, and limit the `ghcr-release` environment to protected
main with independent reviewers. Deny self-approval. Apply four active repository
rulesets in the following order with exact includes and no excludes.

| Include | Rules | Always-bypass actor |
| --- | --- | --- |
| `refs/heads/main` | creation, update | sync GitHub App only |
| `refs/heads/main` | non_fast_forward, deletion | none |
| `refs/tags/v*` | creation | sync GitHub App only |
| `refs/tags/v*` | update, deletion | none |

Set repository variables `GITEA_MIRROR_RULESET_IDS` (four comma-separated
numeric IDs in table order), `GITEA_SYNC_APP_ID` and `GITEA_RELEASE_SIGNER`
(one offline authority's Ed25519 public key). Restrict who can change these
values. Keep the private key off both CI systems. Verify ordinary sync, rejected
unauthorized writes, rejected tag changes and rejected force pushes in the
disposable mirror. Require these controls on all publication paths.

The publishing job refreshes main, the annotated tag and the mirror policies after
environment approval and rechecks the signature immediately before GHCR login.

## Prepare a candidate

Set release coordinates from repository truth:

```bash
VERSION=$(tr -d '\n' < VERSION)
TAG="v${VERSION}"
SHA=$(git rev-parse HEAD)
test "$(git branch --show-current)" != main
git status --short
```

Update `VERSION` and the top section of [CHANGELOG.md](../../CHANGELOG.md) only
when the release itself changes. Durable guides must remain version-neutral
except for the current checkout command in the public README. Candidate status,
acceptance notes and announcement drafts belong in the release issue or pull
request.

Run the maintained local gates from a clean checkout:

```bash
git diff --check
python3 scripts/check_docs.py
python3 -m tests.python.test_translation
python3 -m tests.python.test_hardening
git ls-files -z -- '*.py' | xargs -0 -r python3 -m py_compile
git ls-files -z -- btctl '*.sh' | xargs -0 -r -n 1 bash -n
python3 -m coverage erase
python3 -m coverage run --branch --source=. \
  --omit='.venv/*,tests/*,tools/*' -m unittest discover -v -s tests/python -t .
python3 -m coverage report --precision=1 --show-missing --fail-under=60
node -c static/translator.js
node -c static/loader.js
npm ci
npm audit --audit-level=high
npm test
npm run test:e2e
docker build -t "cwa-translate:${VERSION}-candidate" .
./scripts/container-smoke.sh "cwa-translate:${VERSION}-candidate" release
./scripts/edge-trust-smoke.sh "cwa-translate:${VERSION}-candidate"
./scripts/btctl-lifecycle-smoke.sh "cwa-translate:${VERSION}-candidate" release
./scripts/hub-container-smoke.sh "cwa-translate:${VERSION}-candidate" release-hub
./scripts/hub-btctl-lifecycle-smoke.sh "cwa-translate:${VERSION}-candidate" release-hl
./scripts/admin-abi-smoke.sh "cwa-translate:${VERSION}-candidate" release-abi
./scripts/btctl-bootstrap-smoke.sh release
./scripts/ca-container-smoke.sh "cwa-translate:${VERSION}-candidate" release-ca
docker build -f Dockerfile.rust --build-arg BUILD_VERSION="${VERSION}" --build-arg BUILD_REVISION="$(git rev-parse HEAD)" -t "cwa-translate:${VERSION}-candidate-rust" .
./scripts/rust-image-inventory.sh "cwa-translate:${VERSION}-candidate-rust"
FIXTURE_IMAGE="cwa-translate:${VERSION}-candidate" ./scripts/rust-browser-smoke.sh "cwa-translate:${VERSION}-candidate-rust" release-rs-browser
python3 scripts/release_preflight.py --help
```

Use an independent review for authentication, migration, Docker privilege,
release-workflow or public-interface changes. A required failure blocks the
candidate; fix it on the branch and let protected CI evaluate the new commit.

### Additive Rust candidate gates

For untagged Rust work, keep `VERSION` and the Python default unchanged. In
addition to the normal gates above, require the exact candidate commit's
`reference-parity`, `rust-candidate`, `rust-audit` and `docker-smoke` jobs to
succeed. Confirm the required contexts on the authoritative forge before
merging; a local run is not evidence of branch protection or a remote runner.

The source-only Rust gate includes the frozen reference corpus, formatting,
Clippy, workspace tests, release binaries, non-root candidate lifecycle
(including the real watchdog), M2/M3/M4 and admin ABI replays, and the
cross-engine storage/EPUB round-trip. Use the pinned Python 3.11.15 reference
interpreter and exact dependency lock documented in the
[parity guide](rust-runtime-parity.md). The existing CI scripts are the
canonical entrypoints; do not replace unavailable Docker or advisory checks
with source-only success. Rust audit uses the workflow-pinned `cargo-audit`
and a current advisory database. Physical cold-build, reader and rollback
evidence is recorded separately below; publishing a prerelease or v3 stable
still requires the accepted release and maintenance policy in
[ADR-022](../decisions/ADR-022-incremental-rust-runtime.md).
The separate [accepted release and maintenance policy](../decisions/ADR-026-rust-release-and-maintenance-policy.md)
specifies the required cutover and tag-gate changes. Steps 2–4 (trusted
preflight, v3 tag gates and stable engine selection) and the step-5 `3.0.0`
version change are on `main`, and its six required contexts are set. The
step-5 physical acceptance and the tag remain owner-run.

The tag-triggered release workflow runs the full gate matrix on every tag
cut from protected `main` (ADR-026 step 3): the Python `backend`, `frontend`
and `docker-smoke` gates plus `reference-parity`, `rust-candidate`,
`rust-audit`, the paired Python-vs-Rust differential, the Rust image
inventory, the Rust role/CA/hub and admin-ABI smokes, the native Rust
browser/session smoke, and the split/hub engine-switch and CA
digest-rollback rehearsals. In CI and at tag time, `rust-candidate`,
`rust-audit` and `docker-smoke` start only after `reference-parity`: their
builds starve the shared Unraid host, and the parity scenarios are
timing-sensitive. While the maintenance policy is `inactive`, a `v2.5.*`
tag cut from `main` runs that same full matrix; the Rust gates assert
engine `rust` and version equal to the tag, never a major version.
Only an active maintenance-line tag runs the pinned Python-only workflow
from its origin tree. The frozen v2.5.3 rehearsal baseline is retained
until a separate reviewed baseline decision.

Alpine drops superseded package builds from its mirrors, which breaks the
exact apk pins in the Dockerfiles. The weekly `Alpine pins` workflow on Gitea
checks every pin, including the re-pinned v2.5.3 baseline, against Alpine's
package index and names the build that replaced a withdrawn one. When it
fails, re-pin to that build in the Dockerfile and its contract tests, or in
`scripts/repin-release-baseline.sh` for the baseline, before the next tag.

## Merge and required physical acceptance

Open one scoped Gitea pull request and record the problem, risk, validation and
rollback boundary. Merge only when all required contexts succeed on the exact
head. Then fast-forward the canonical checkout and confirm protected `main` CI
on the exact merge commit.

Before tagging a runtime change, the release operator must run physical
stock-Unraid and browser acceptance on that exact commit. The source-built path
must complete
`plan -> install -> doctor`; the reader must translate a non-sensitive DRM-free
EPUB through the public route. Record host, exact reader version and image,
browser, LLM, commit/digest and result in the release issue without secrets.

Do not copy browser results from a prior candidate. Re-run the authenticated
checks after each runtime-image or checkout change, and hard-refresh/sign in
again after reinstall because reader session keys are regenerated. A healthy
`/ping`, `/health` or `/ready` response is process evidence only, not proof of
translation or browser authentication.

Use this template for the release issue when the physical gate is performed:

```text
Candidate tag:
Commit and image digest:
Unraid version and architecture:
CWA image/tag and immutable image ID:
Kavita image/tag and immutable image ID:
Browser and version:
LLM provider/model:
plan -> install -> doctor:
CWA EPUB/auth/navigation/reload:
Kavita EPUB/auth/navigation/reload:
Manga/PDF inactivity:
CWA/Kavita ports, state, data, keys and backups isolated:
Rollback/fix-forward result:
Secrets/book content included: no
```

For Kavita, prove the exact configured stock version, EPUB route and
`.book-content`, native login exchange, chapter navigation, reload, and
inactivity on manga/PDF routes. New-version OIDC support requires its own
public-browser proof; an isolated native-account fixture alone does not satisfy
this gate. When CWA and Kavita coexist, prove their names, ports, state, data,
backups and lifecycle operations are isolated. Community Applications
candidates require their separate digest-pinned CWA-only checklist.

## Rust runtime image stock-host acceptance (test-only)

[ADR-024](../decisions/ADR-024-python-free-runtime-image.md) needs owner
evidence that the Python-free `Dockerfile.rust` image builds and serves on
the stock Unraid host. Ordinary install and release paths still build the
Python image; only the explicitly accepted M6a engine-switch rehearsal selects
the Rust image. This check changes no published tag, default or managed install.
Run it on a scratch
data directory only. Never point it at an existing installation.

Qualify the cold build first with
[`scripts/rust-cold-build-qualify.sh <commit>`](../../scripts/rust-cold-build-qualify.sh).
It builds a `git archive` of the exact commit on a disposable builder capped at
4 CPUs, 8 GiB RAM and no swap, exports only an OCI archive, removes the builder
and prints the evidence block for the pull request. The host needs Git and
Python 3 (stock Unraid 7 ships neither). `Result: PASS` is required; the build
in step 1 then loads the image for the role checks.

1. **Build from the exact commit:**
   - Export the commit with `git archive <commit>` into an empty directory;
     record the wall time against the 120 s archive limit.
   - Use an isolated cold builder and disposable build storage; do not prune
     shared or production Docker caches. Run `docker build --no-cache -f Dockerfile.rust --build-arg BUILD_VERSION="$(cat VERSION)" --build-arg BUILD_REVISION=<commit> -t bt-rust-acceptance:<short-commit> .`.
     Record whether base images, crates and OS inputs were already cached.
   - Qualify both the stock supported x86_64 host and the approved capped
     equivalent (4 CPU slots, 8 GiB RAM, 20 GiB disposable build space).
     Measure available host space and Docker storage/vDisk separately.
   - Record cold build wall time (limit 1,800 s), peak resource use, network
     fetches, retained-input provenance and the image ID
     (`docker image inspect --format '{{.Id}}'`).
2. **Run each role** with `--read-only --tmpfs /tmp --cap-drop ALL --security-opt no-new-privileges:true`
   and a fresh scratch volume for `/app/data`:
   - `BT_ROLE=api` with token auth: `GET /ping` must answer 200 within 120 s,
     and the container must report healthy.
   - `BT_ROLE=proxy` and `BT_ROLE=all` against the stock CWA container: the
     reader page loads through port 8080 with the overlay.
   - `BT_ROLE=hub` with the stock CWA and, if installed, Kavita readers.
3. **Translate one non-sensitive DRM-free EPUB** through the public route,
   using the LLM provider of the v2 acceptance.
4. **Stop each container** with `docker stop`. It must exit within the grace
   period, and the scratch data directory must hold only `translations.db*`,
   `cleanup_token*` and the reader keys.
5. **Remove** the containers, volumes and the image.

Record the result in the M5 pull request, without secrets or book content:

```text
Commit and image ID:
Unraid version and architecture:
Archive wall time:
Cold build wall time, peak CPU/RAM, host and Docker storage/vDisk:
Capped equivalent and cache/network/input provenance:
api / proxy / all / hub start and health:
CWA (and Kavita) EPUB translation through the public route:
Stop and data-directory contents:
Secrets/book content included: no
```

## Rust engine switch stock-host rehearsal (test-only)

[ADR-025](../decisions/ADR-025-rehearsed-engine-switch.md) needs owner
evidence that a managed install moves to the Rust engine and back on the
stock host. Run it on a scratch install with its own state, data and backup
directories, never on the production install. The commands need host
Python 3.11+ and Git. No tag, default or release changes.

1. **Install v2.5.3** from a clean `v2.5.3` checkout with that checkout's
   `btctl install`. Translate one non-sensitive DRM-free EPUB and add a
   glossary entry and feedback entry for both enabled readers when the hub
   is under test.
2. **Switch** from a clean checkout of the exact candidate commit:
   `btctl switch-engine --env <env> --engine rust --accept-candidate-engine --yes`.
   `btctl doctor` and `btctl doctor --deep` must pass. Reauthenticate through
   the ordinary reader flow if a plugin session needs renewal; the same durable tenant
   must read the earlier cached translation, glossary and feedback without
   new provider work for the cached text. Verify both enabled readers.
3. **Use it:** translate another chapter and write glossary and feedback under Rust.
4. **Roll back** with `btctl rollback-engine --env <env> --yes`. The v2.5.3
   checkout's `btctl doctor` must pass, and both translations must come from
   the cache. Verify the metadata written by both engines and the prior
   ownership state, allowing only the recreated runtime IDs to differ.
5. **Switch again**, then roll back again.
6. **Clean up** with the v2.5.3 `btctl uninstall`. Remove the
   `<BT_BACKUP_DIR>/engine-switch/` directory and the scratch directories
   only after recording the result.

For supplementary ADR-009 legacy-layout qualification, use a separate
synthetic scratch database containing both valid v1 table names with distinct
rows. Prepare it while the scratch runtime is stopped, then repeat the normal
switch and rollback. Record `legacy_tables_preserved` equal to two for the
affected reader and compare both legacy schemas and rows before and after.
The source-only coexistence and mocked operator tests do not establish that
the released legacy runtime can reopen the data on the stock host.

Record the result in the M6a pull request, without secrets or book content:

```text
Candidate commit and Rust image ID:
v2.5.3 image ID:
Unraid version, topology (split/hub) and profile:
switch / doctor / durable tenant kept / re-login / cache and metadata kept:
rollback / v2.5.3 doctor / Rust-written cache and metadata kept / prior state:
forward again / second rollback:
Secrets/book content included: no
```

## Split-to-hub topology rehearsal (test-only)

This separate lifecycle rehearsal exercises the managed Python topology
migration, not an engine switch. Use only scratch deployments on a disposable
Docker host with root, host Python 3.11+ and Git. Neither production reader data
nor existing translator state belongs in this rehearsal. Use the exact candidate
checkout and separately named CWA and Kavita fixture readers, containers,
networks, ports, state, data and backup directories.

The [`topology-migration-smoke.sh`](../../scripts/topology-migration-smoke.sh)
encodes the ordinary both-readers-running variant using synthetic fixtures and
an offline provider. It requires an explicitly approved disposable Docker host,
root, Docker Compose v2, `flock`, `seq` and a clean, root-owned candidate
checkout (or one already trusted by root's Git configuration). On such an
approved host, the root invocation is
`sudo env BT_TOPOLOGY_SMOKE_DISPOSABLE=1 ./scripts/topology-migration-smoke.sh IMAGE PREFIX`,
where `IMAGE` is a locally present candidate Python fixture image. The script
checks the exact checkout identity and prerequisites before creating fixtures;
it does not change Git trust settings. Do not use this command on
the shared production daemon. The script uses unique names, leaves original
revision-scoped image tags alone and removes only its own fixture resources on
success. Both CI workflows and the Gitea tag gate require this rehearsal.
Use one fresh VM and its local Docker socket per job. The runner must be
root or permit noninteractive sudo. Never reuse that VM or its daemon for
another job. Destroy the VM even on failure. Retain the exit result and
sanitized journal checks only. The manual command retains private scratch
evidence on failure for local diagnosis. Workflow configuration alone does
not establish that a real-daemon run passed.

1. Install both split deployments through the managed operator, run `doctor`
   and seed a distinct synthetic translation, glossary entry and feedback entry
   through each ordinary authenticated reader route. Record the source container IDs,
   initial running statuses and durable data identity without exposing key values.
2. Prepare an empty hub data root with separate state and backup directories.
   Use the [topology migration procedure](../install/universal-hub.md#migrate-existing-split-deployments)
   (`migrate-topology` with both source state directories). Confirm the original
   source containers are stopped, not removed, and the hub is healthy.
3. Run `doctor` and `doctor --deep` on the hub. Reauthenticate normally for
   both readers; the same durable tenant must find its own pre-cutover cached
   translation, glossary and feedback. Confirm the two reader databases and
   tenant identities remain separate. Write a distinct new fixture translation
   and metadata in each reader under the hub.
4. Use the documented `rollback-topology` command. The original source container IDs
   must be unchanged and only initially running source roles restored. Verify
   the original pre-cutover data through both split readers after reauthentication.
   The hub's copied data is retained separately; hub-era writes are not copied back
   into the original split databases. Verify the hub-era entries are absent
   from the restored split readers and the retained hub database and tenant
   keys still exist, while its session keys have been removed. Verify both final hub state and migration
   journal report `rolled_back` and the managed hub container is absent.
5. Repeat the confirmed rollback and verify it is a no-op: source container
   IDs, start times and statuses remain unchanged. Record final doctor
   results for the restored split deployments and retain the scratch data until
   evidence has been reviewed.

After the committed cutover, save the private journal as a baseline and run
`python3 scripts/engine_smoke_tools.py topology-journal-check <journal> <state> --status committed`.
After rollback, repeat with `--status rolled_back --prior <committed-journal>`.
This read-only assertion checks the recorded identity, both-reader copy evidence
and unchanged migration journal fields. It does not inspect Docker or prove
that the reader data was served; the live checks above are still necessary.
For the initially stopped role variant, verify that it stays stopped during
rollback, then deliberately start it on the scratch host before requiring
both split readers' doctor and API readback to pass.

Record the candidate commit, fixture image IDs, source container identity and
status checks, migration/rollback state and both-reader data readback in the
qualification issue. Redact credentials, cookies, key material and book text.
The mocked topology regression suite and source contract checks cover
interruption recovery and rehearsal wiring; they are not automated Docker
evidence. Until the real-daemon topology smoke has passed, distinguish the
rehearsal from the existing CI Docker
smokes and from physical stock-reader acceptance.

## Reader connector promotion sequence

Keep audit hardening and a new reader compatibility claim independently
releasable. Ship audit corrections in the next patch release after
its normal gates. Introduce any new reader connector as a release candidate only
after unit, Chromium, container and lifecycle gates pass on the exact candidate. Promote
to stable only after the physical reader checklist above is recorded on that exact code;
otherwise issue a new release candidate and retain candidate status.
Do not add Kavita to Community Applications as part of this sequence.

## Trusted release families and maintenance policy

The validator from protected `main`
([ADR-026](../decisions/ADR-026-rust-release-and-maintenance-policy.md) step 2)
routes each tag by stable version family. Prerelease tags are always rejected.
Every other new stable family besides `v3.*` and `v2.5.*` is also rejected as
unsupported, including a hypothetical `v2.6.*` release from `main` before
cutover and earlier `2.x` minors; only already published historical source
releases are unaffected, because preflight gates new publications only. New
publications from historical families are now gated and rejected (for example
a new `v2.4.x` image).

- `v3.*` (major 3) requires protected-`main` ancestry, and the tagged tree's
  `.gitea/workflows/release.yml` must define `backend`, `frontend`,
  `reference-parity`, `rust-candidate`, `rust-audit` and `docker-smoke`.
  The job scanner skips blank lines and comments between jobs, stops at the
  next top-level key, and accepts unquoted or matching single- or
  double-quoted job keys; a job named only in a comment does not count.
  The step-3 workflow defines all six jobs (each gated by the trusted
  `preflight`), so a tree carrying it passes the job-set check; a tree that
  drops any required job still fails closed.
- `v2.5.*` follows today's protected-`main` ancestry rule while the policy
  state is `inactive` (a missing policy file also counts as `inactive`).
- `v2.5.*` requires the maintenance route while the state is `active`:
  maintenance ancestry (below), version family `2.5`, exactly the next patch,
  the workflow pin, and an unexpired window. Each failure rejects the tag.

The policy file is `docs/maintainers/maintenance-policy.json` on `main`. The
validator reads it from the `main` ref tree, never from the candidate tree.
It takes no release-issue input and no date input; the window check uses the
runner's UTC clock, injectable only in tests. Existing validator flags keep
their meaning under the frozen maintenance workflow wrapper; no new CLI
input is required.

| Field | Shipped while `inactive` | Required while `active` |
|---|---|---|
| `state` | `inactive` | `active` |
| `branch` | `maintenance/v2.5` | same fixed value |
| `family` | `v2.5` | same fixed value |
| `origin_commit` | recorded origin commit | present in the candidate repo |
| `window_end` | absent (clock not started) | end date; that day is still inside |
| `release_yml_sha256` | sha256 of the origin tree workflow | pin matches origin and candidate trees |
| `next_patch` | absent | optional owner-approved skip |

While `inactive`, only `state`, `branch` and `family` are required; the other
fields may be absent and are ignored. While `active`, every field except
`next_patch` is required. The shipped file records the peeled commit of the
current stable tag as the origin, because the six-month clock starts only at
the first qualified `v3` release. A missing, null or malformed required
value, an unknown state, unknown fields, or unparseable JSON rejects every
tag family; only a missing file counts as `inactive`. The next-patch check
lists mirrored stable `v2.5.*` tags with `git ls-remote`, excludes the
candidate tag itself (the mirror-first ordering means it is already
mirrored), and requires the candidate patch to equal the highest remaining
patch plus one, unless `next_patch` replaces that derivation. Maintenance
ancestry reads `refs/remotes/origin/<branch>` in the candidate checkout: a
missing ref fails closed, the origin commit must be an ancestor of the tagged
commit, the tagged commit must not be an ancestor of protected `main`, and
it must be reachable from that ref. The active maintenance route relies on
the frozen v2.5.3 workflow's candidate checkout: it uses `actions/checkout`
with `fetch-depth: 0`, which fetches all heads from the Gitea authority into
`refs/remotes/origin/*`. The pinned workflow hash guarantees that checkout
stays true while the route is active. The GitHub image workflow
(`.github/workflows/publish-image.yml`) is unchanged: it runs the same
preflight against the GitHub mirror's `main` and policy, so the mirror must
be current before a CA publication is dispatched. CA publication routing
belongs to the later ADR step (step 7 owns any change there), and missing
evidence fails closed there too.

## Publish source and mirror

Run the repository preflight with the exact tag, commit and both remote names.
Create one local annotated tag object and verify its object ID and peeled commit.
Push that exact object to the public GitHub mirror first and verify both remote
IDs. Only then push the same tag object to authoritative Gitea; this ordering is
required because the Gitea tag workflow immediately verifies that the public
mirror already contains the identical immutable object. Create release records
from the matching changelog section. Gitea and GitHub source tags must match
exactly; source archives are generated by the forges and are not `btctl`
installation inputs because they lack `.git` identity evidence.

After Gitea approves the exact tag and its required checks succeed, prepare
the approval in a clean checkout of that tag. Verify that `origin` is the
authoritative Gitea remote and that both main refs agree. Use an operator
account allowed to read [ruleset bypass actors](https://docs.github.com/en/rest/repos/rules).
Export the two numeric variables above and set `SIGNING_KEY` to the offline
key path. Use a fresh private directory outside the checkout for each release.

```bash
set -euo pipefail
proof=$(mktemp -d)
python3 scripts/release_preflight.py --tag "$TAG" --sha "$SHA" \
  --main-ref refs/remotes/origin/main --approval-source origin \
  --mirror-url https://github.com/felixapel/book-translator-hub.git > "$proof/release"
cat "$proof/release"
# Stop and verify the tag object, commit, main and ruleset revisions before signing.
ssh-keygen -Y sign -n book-translator-hub-release-v1 -f "$SIGNING_KEY" "$proof/release"
base64 -w0 "$proof/release.sig"
```

Dispatch the reviewed GitHub image workflow on protected main with the exact
tag, peeled commit and base64 signature as `release_approval`. The verifier
uses the repository public key and rechecks the signed ruleset revisions.
Any main or policy change requires a fresh review and signature. Do not
publish a project image from Gitea. Verify the emitted GHCR digest anonymously
and confirm image labels report the same version and revision.

## Image verification and promotion

BuildKit exports a single linux/amd64 OCI layout with SPDX and SLSA statements.
The read-only job verifies the index, platform, labels, statement subjects and
blob digests. It stages the exact index in a disposable loopback registry and
uses its digest for all three smokes and the high/critical Trivy gate. Only a
passing job hands off that layout. The protected job checks the bytes again,
uploads by digest, promotes the same index to the absent version and verifies
anonymous pull, attestations, scan and smoke. Restrict package writers to this
workflow. Treat concurrent writes, missing evidence or a digest mismatch as a
release failure. Never overwrite or recycle a published version.

Run `sh tests/integration/oci-promotion-smoke.sh` with Python 3.11+ and
crane 0.22.1 to rehearse digest preservation on a temporary loopback registry.
The synthetic graph includes an invalid-revision check before tag creation.
Real BuildKit output, Trivy and container smoke tests still require the isolated
runner.

## Community Applications promotion

Treat publication as a second, reversible gate after the source release:

1. Build and publish the combined image from the immutable mirrored tag.
2. Record and anonymously verify its multi-platform manifest digest.
3. Update the separate public `unraid-templates` repository so the XML pins
   `ghcr.io/felixapel/cwa-ebook-translate-plugin@sha256:<digest>`.
4. Validate XML syntax, template fields, icon, support/project links and that no
   API port is exposed.
5. Install that exact template on physical Unraid and complete the browser
   acceptance checklist.
6. Submit or update Community Applications and confirm it is searchable.
7. Only then publish Reddit/forum announcements from the release issue.

If physical acceptance or listing review fails, remove or quarantine the
template update and fix forward. Do not delete or move the source tag or release
to conceal a packaging failure.

## Rollback and historical invariants

- Runtime rollback uses `btctl rollback` only for the exact journaled v2.1.4
  migration described in [lifecycle](../operations/lifecycle.md).
- A bad unreleased candidate is replaced by a new commit.
- A bad published release is superseded by a new patch version; its tag remains.
- CA/template publication is reversible independently of immutable source tags.
- Gitea and GitHub historical `v2.0.0` tag objects intentionally differ. Never
  rewrite either; [ADR-001](../decisions/ADR-001-gitea-release-authority.md)
  records the authority decision.

