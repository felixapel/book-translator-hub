# ADR-026: Gate Rust stable promotion and the v2.5 maintenance line

- Status: Proposed
- Date: 2026-12-09
- Implements: [ADR-022](ADR-022-incremental-rust-runtime.md) and the [M7 qualification gate](../maintainers/rust-runtime-parity.md#support-milestone-gates-and-unresolved-decisions)
- Extends: [ADR-001](ADR-001-gitea-release-authority.md), [ADR-008](ADR-008-source-only-releases.md), [ADR-011](ADR-011-containerized-unraid-bootstrap.md), [ADR-012](ADR-012-community-applications-image.md)

## Context

The Rust runtime is an additive candidate, not a released engine. Its
source-only qualification, image ABI, role checks and cross-revision
rehearsals do not by themselves certify an installation on stock hardware.
The current tag workflow repeats the Python gates, while the Rust gates
run on exact-commit CI. Simply changing `VERSION` and tagging the candidate
would not prove the intended Rust release artifact passed the tag gates.
The current release ancestry rule also accepts only the protected main
line; it does not authorize a second maintenance release line.

This proposal defines the policy and implementation prerequisites for a
future stable cutover. It changes no current workflow, branch, version,
default engine, publication path or support claim. Acceptance of this ADR
would authorize reviewed policy implementation, not a release or deployment.

## Proposed decision

### 1. Keep one release authority and immutable source identity

- Gitea remains authoritative. GitHub mirrors the same annotated tag
  object and peeled commit before the tag is pushed to Gitea. Never move,
  recreate or silently substitute a published tag or image version.
- Use the validator from protected main before executing candidate tag
  code. Keep matching version surfaces, an empty `Unreleased` section,
  exact checked-out SHA, approved branch ancestry and mirror identity
  checks. A failure or unavailable authority blocks publication.
- Retain the source-built managed distribution and the reviewed
  containerized Unraid operator bootstrap. The Rust runtime and retained
  Python operator must come from the exact validated release source.
  No host compiler, mutably tagged prebuilt runtime, extra registry,
  host binary, architecture expansion or new signing mechanism is
  authorized. A distribution fallback needs a separate accepted decision.
- Keep alpha, beta and RC as untagged exact-SHA qualification labels. No
  prerelease `VERSION`, published prerelease tag or CA prerelease image.
  Before enabling the new stable policy, the trusted preflight must
  enforce that restriction, not merely rely on the current GHCR input
  validation.

### 2. Qualify the exact stable release candidate

- Accept [ADR-023](ADR-023-runtime-admin-image-abi.md),
  [ADR-024](ADR-024-python-free-runtime-image.md) and
  [ADR-025](ADR-025-rehearsed-engine-switch.md) through their own reviews.
  Require all applicable ADR-022 milestones, including the approved
  cold-build/resource and retained-input qualification, image inventory,
  real role smokes, managed split/hub cross-revision rollback and the
  separate local immutable-image CA rollback rehearsal.
- Retain the current compatibility matrix and historical migration
  boundaries. A later reviewed implementation must make the stable v3
  managed path build and operate the Python-free Rust runtime while
  retaining the Python operator and stock-Unraid bootstrap for ordinary
  supported installation. Qualify the stable default transition,
  provider reconfiguration, doctor, uninstall and documented recovery.
  Do not silently turn the candidate switch's host prerequisites into a
  new requirement for ordinary stock-Unraid installation.
- Proposed stable selection mechanism: the validated release identity and
  reviewed operator policy select the default engine for a fresh install,
  not an environment variable, substring of an image tag or ambient host
  configuration. The accepted stable v3 line selects Rust for both split
  and hub installs and passes `Dockerfile.rust` explicitly to the existing
  exact-source image builder. The v2.5 line continues selecting Python.
  Keep the engine-qualified image name, engine label, verified image ID
  and existing state shape. The stock-Unraid dispatcher must carry the
  same policy through its containerized operator and preserve the existing
  archive/identity checks; no host Python, Git or compiler may be newly
  required for ordinary install. Only the stable default-selection gate
  retires the candidate-only `--accept-candidate-engine` requirement and
  journal-only Rust refusal for qualified fresh v3 installs and their
  owned lifecycle operations. Cross-revision conversion remains explicit
  and journaled under ADR-025; no implied migration, relabeling or automatic
  fallback of an existing v2 deployment. Until this change is separately
  approved and qualified, retain the current Python default and candidate
  opt-in.
- Before creating a v3 tag, land a separate protected policy/workflow
  change that makes the v3 tag gates validate the intended Rust artifact.
  Preserve the backend/frontend and existing applicable image/ownership
  checks; add the Rust reference-parity, candidate, audit, Rust image
  inventory/role and engine-switch gates behind trusted preflight. Require
  explicit engine/image/version/revision assertions so a Python runtime
  cannot pass as the v3 Rust release artifact. Retain engine-appropriate
  Python gates for the maintenance line. Do not weaken or conditionally
  skip required checks on an unavailable runner.
- Pin the exact context mapping in the implementation PR. Protected-main
  v3 promotion and the v3 tag workflow must both require `backend`,
  `frontend`, `reference-parity`, `rust-candidate`, `rust-audit` and
  `docker-smoke` (tag `preflight` remains a prerequisite). The Docker gate
  retains the paired differential test, Rust inventory, Rust role/CA/hub
  and admin ABI smokes, the split/hub engine-switch rehearsals and local
  CA rollback. It must also qualify ordinary stable managed split/hub
  install/lifecycle, bootstrap and historical migration behavior. Preserve
  Python-only smokes that exercise the retained reference or operator as
  labeled Python evidence; do not run a Python-only image probe such as
  `edge-trust-smoke.sh` against Rust and count it as Rust proof. For the
  Rust artifact, require the reviewed replacement edge/session behavior
  checks instead; record the mapping for every existing gate, not silent
  deletion. The v2.5 maintenance tag retains its Python `backend`,
  `frontend`, `docker-smoke` and trusted `preflight` gates. The exact
  required contexts and engine-appropriate replacements must be
  independently reviewed before enabling either new release route.
- An owner-reviewed release PR updates all version surfaces to `3.0.0`
  (or the next unused stable v3 patch if fixing forward) and its changelog.
  On the exact resulting protected main commit, require
  the natural backend, frontend, reference-parity, Rust candidate, Rust
  audit and Docker smoke checks, independent review and stock-host/browser
  acceptance. Record the immutable commit, image IDs and result in the
  authoritative release issue. Never reuse physical or CI evidence from
  a different commit. Local source-only results are supplemental evidence.
- Perform source publication only after those gates; the natural tag
  workflow must then pass the full applicable gate matrix before the v3
  source release is declared qualified. Do not rerun a failed gate to hide
  its failure or promote an unqualified tag. Fix forward under a new
  immutable version if a published tag fails.

### 3. Maintain a narrow v2.5 line after stable cutover

- Until the approved stable v3 cutover, v2 fixes stay on protected main.
  Record the peeled commit of the last approved, mirror-verified annotated
  stable v2.5 tag at cutover. That is v2.5.3 only if no later stable v2.5
  release exists. After the first successfully qualified v3 stable source
  release, and only after the trusted maintenance validator and branch
  policy are approved and in place, create protected `maintenance/v2.5`
  from that exact recorded commit.
  The frozen v2.5.3 parity baseline is a separate immutable reference and
  is not changed by the maintenance branch point.
- Apply the existing branch protection guarantees to the maintenance
  line, including review, required checks, no direct/force pushes and no
  automatic deletion of the long-lived maintenance branch. Protect all
  release tags and verify authoritative forge configuration before use.
- Maintain only critical correctness/security fixes and reviewed pin
  refreshes or cold-build repairs for six calendar months from the first
  qualified v3 stable Gitea release date. A failed `v3.0.0` tag does
  not start the support clock; a later qualified stable fix-forward tag
  does. Record the exact start and end in the release
  issue. An extension requires an explicit owner-reviewed decision before
  expiry. No new feature, state schema, reader, host or architecture support.
- Before creating the maintenance branch, land and qualify trusted-policy
  support for the fixed maintenance line, including its origin and
  fail-closed inactive-state checks. New stable `v2.5.<patch>` releases are
  restricted to the approved protected maintenance ancestry and next
  unused patch version; new stable v3 releases remain on protected main.
  Do not accept an operator-selected arbitrary branch or widen ancestry
  based on candidate-controlled configuration. Confirm required natural
  checks on the exact commit, immutable mirror identity and the matching
  Python tag gate. A missing branch, missing evidence, unsupported version
  family or expired maintenance window fails closed. Keep historical tag
  verification and existing published identities intact.
- Each maintenance patch follows the ordinary source release runbook and
  refreshes cold-build evidence against the documented archive and image
  build limits. Continue periodic pin and build availability review during
  the support window. Record whether a CA patch image is separately needed;
  do not silently change a certified template's digest.

### 4. Keep Community Applications promotion separate

- Local image-ID rollback evidence is required before managed Rust stable
  promotion but cannot certify a published GHCR digest. Continue the
  existing certified CA digest until a separate Rust CA publication and
  rollback gate passes. This sequencing avoids needing a published Rust
  digest before an immutable stable source tag exists.
- A reviewed future manual publication change must build the intended
  engine from the exact qualified stable source tag. Preserve all ADR-012
  protections: immutable version, public package, anonymous digest pull,
  image identity, high/critical scans, SBOM/provenance attestations and
  pre/post-push smoke checks. Neither this ADR nor a v3 source tag alone
  approves publishing the Rust CA image.
- On a disposable stock host, rehearse the prior certified digest and the
  new Rust digest forward/back/forward over the same scratch data and prove
  authentic EPUB translation and retained data. Only then update the
  certified digest-pinned template and listing through the existing process.
  On failure, retain the prior template digest and fix forward. Do not move
  source tags, overwrite image versions or use a mutable alias.

## Required review and acceptance order

1. Owner reviews this proposal, including the untagged candidate policy,
   source-only stable distribution, fixed maintenance origin/window,
   separate CA promotion and immutable rollback rules. Accepting this ADR
   neither accepts ADR-023 through ADR-025 nor authorizes a release.
2. Independently review and implement the trusted release-policy gates,
   stable engine selection and matching CI/tag checks in scoped PRs. Test
   positive cases and fail-closed handling of missing evidence, invalid
   release families/ancestry, wrong engine/identity, and unavailable gates.
   Record exact-commit results. Keep the current default until qualification
   and the cutover change are approved.
3. Finish physical qualification and explicitly approve the stable release
   PR/cutover; rerun the required gates on its exact protected merge commit.
   Only the release operator may publish the verified annotated tag and
   source release following the runbook.
4. After the first qualified stable v3 cutover, confirm the fixed release
   rules and protected maintenance validator are in force before creating
   the v2.5 maintenance line or issuing any maintenance tag. Independently
   approve and qualify CA publication/promotion, if desired.

## Alternatives considered

- Publish alpha/beta/RC tags now: rejected because the existing policy has no
  qualified prerelease publication or maintenance routing.
- Rely on Python tag checks plus a local Rust test run: rejected; the tagged
  artifact needs its own exact identity and Rust qualification.
- Use a prebuilt managed Rust image or compiled operator immediately:
  deferred to separate distribution or M6b decisions, respectively.
- Publish maintenance fixes from arbitrary refs or keep v2 fixes on v3 main:
  rejected; the bounded maintenance line needs protected, explicit provenance.

## Consequences

The source implementation can stay additive while release qualification
is incomplete. A failed physical gate, missing retained build input, or
unapproved policy keeps the v2 release/default in place. The maintenance
line adds a bounded period of independent Python qualification and branch
protection work. Managed-engine rollback continues under ADR-025; CA
rollback remains a separate digest-pinned operation. No production action or
new release is implied by this proposed record.
