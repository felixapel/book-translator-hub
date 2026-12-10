# ADR-026: Gate Rust stable promotion and the v2.5 maintenance line

- Status: Proposed
- Date: 2026-12-09
- Implements: [ADR-022](ADR-022-incremental-rust-runtime.md) and the [M7 qualification gate](../maintainers/rust-runtime-parity.md#support-milestone-gates-and-unresolved-decisions)
- Extends: [ADR-001](ADR-001-gitea-release-authority.md), [ADR-008](ADR-008-source-only-releases.md), [ADR-011](ADR-011-containerized-unraid-bootstrap.md), [ADR-012](ADR-012-community-applications-image.md)
- Amends: [ADR-024](ADR-024-python-free-runtime-image.md) ("operator selection of the Rust image" and "any default, release, tag or Community Applications change" non-goals) and [ADR-025](ADR-025-rehearsed-engine-switch.md) §1 ("Commands" and "Default unchanged" clauses), for a qualified stable v3 line only; the journaled pair remains for v2-origin installs until they move by reinstall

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
  object and peeled commit before the tag is pushed to Gitea; that
  pre-gate GitHub object is a mirror object, not a source release. The
  Gitea release record is created only after the gates pass, and a
  failed gate leaves the version burnt: fix forward under a new
  version. Never move, recreate or silently substitute a published tag
  or image version.
- Use the validator from protected main before executing candidate tag
  code. Gitea runs the workflow definition from the tagged commit's tree
  (`.gitea/workflows/release.yml` at that tree), while the trusted
  preflight job checks out the validator from `main` (`ref: main`), so one
  trusted preflight on main validates both tag families. Route by family,
  not ancestry alone: a commit ancestral to both main and
  `maintenance/v2.5` (for example the origin commit) is routed by version
  family — `v3.*` requires major 3 and main ancestry. While the §3 policy
  state is `inactive` (a missing policy file also counts as `inactive`),
  a `v2.5.*` tag cut from protected main follows the existing
  protected-main ancestry rule and runs main's full unconditional tag
  workflow, Rust jobs included (no `if:`), still rejecting prerelease
  and unknown families. Once `active`, `v2.5.*` requires maintenance
  ancestry, the `release.yml` pin and the next unused patch. An
  existing published tag is never re-tagged. v3 tags point at ancestors
  of protected main and run the main-line v3 tag workflow with Rust and
  Python gates; active `v2.5.x` tags point at `maintenance/v2.5`
  commits. The maintenance policy file (§3) pins the sha256 of
  `.gitea/workflows/release.yml` in the recorded origin commit's tree.
  For trees that still run the preflight, the trusted preflight applies
  the pin only to active `v2.5.*` tags (rejecting a `release.yml` sha256
  mismatch as drift) and the v3 job-set check only to `v3.*` tags
  (rejecting a tree that lacks any required v3 job: `backend`,
  `frontend`, `reference-parity`, `rust-candidate`, `rust-audit`,
  `docker-smoke`). The "Python-only gates" guarantee therefore applies
  only to active maintenance tags: the pinned origin `release.yml` has
  only `preflight`, `backend`, `frontend`, `docker-smoke`. The v3 Rust
  gates assert engine `rust` and version equal to the tag, never major 3.
  Because Gitea executes the workflow from the tagged tree, a tree that
  omits the `preflight` job would evade these checks; its presence is
  guaranteed only by review and branch protection. The primary control is
  that only reviewed, branch-protected content reaches either line and
  only the release operator may create `v*` tags. Per-route tag
  protection limits tag creation to named users or teams by name
  pattern; it cannot require status checks or workflow gates to pass.
  Keep matching version surfaces (`VERSION` equals the tag, so
  `v2.5.4` cannot tag the `v2.5.3` commit), an empty `Unreleased`
  section, exact checked-out SHA, approved branch ancestry and mirror
  identity checks. Workflows carry no `if:` job or step conditionals;
  required contexts must pass unconditionally. A failure or unavailable
  authority blocks publication.
- Retain the source-built managed distribution and the reviewed
  containerized Unraid operator bootstrap. The Rust runtime and retained
  Python operator must come from the exact validated release source.
  No host compiler, mutably tagged prebuilt runtime, extra registry,
  host binary, architecture expansion or new signing mechanism is
  authorized. A distribution fallback needs a separate accepted decision.
- Keep alpha, beta and RC as untagged exact-SHA qualification stages. No
  new prerelease `VERSION`, published prerelease tag or CA prerelease
  image. The historical annotated `v2.3.0-rc.1` tag and its Gitea
  prerelease (see the `2.3.0-rc.1` entry in [CHANGELOG.md](../../CHANGELOG.md))
  stay immutable and are not a precedent for a new prerelease route.
  Before enabling the new stable policy, the trusted preflight must
  enforce that restriction, not merely rely on the current GHCR input
  validation.

### 2. Qualify the exact stable release candidate

- [ADR-023](ADR-023-runtime-admin-image-abi.md),
  [ADR-024](ADR-024-python-free-runtime-image.md) and
  [ADR-025](ADR-025-rehearsed-engine-switch.md) are `Status: Accepted`
  (2026-12-10). This ADR retains their commitments. Require all applicable
  ADR-022 milestones, including the approved cold-build/resource and
  retained-input qualification, image inventory, real role smokes,
  managed split/hub cross-revision rollback and the separate local
  immutable-image CA rollback rehearsal, plus their outstanding owner-run
  qualification evidence: the stock-host acceptance in ADR-024 §8 and the
  physical switch/rollback acceptance in ADR-025. The local
  immutable-image CA rollback rehearsal satisfies M6a; the
  published-digest forward/back/forward rehearsal in §4 is an M7
  CA-promotion gate.
- Retain the current compatibility matrix and historical migration
  boundaries. A later reviewed implementation must make the stable v3
  managed path build and operate the Python-free Rust runtime while
  retaining the Python operator and stock-Unraid bootstrap for ordinary
  supported installation. Qualify the stable default transition,
  provider reconfiguration, doctor, uninstall, uninstall + reinstall
  fix-forward and documented recovery.
  Do not silently turn the candidate switch's host prerequisites into a
  new requirement for ordinary stock-Unraid installation. Fresh v3
  install, lifecycle and uninstall + reinstall fix-forward on the stock
  host, for split and hub and through the containerized Unraid bootstrap,
  are M7 gates; `switch-engine` through the bootstrap stays M6b, because
  the containerized fallback refuses `switch-engine` today.
- Engine selection has two modes. For a fresh install (no install
  record) it is a pure function of the validated release identity: the
  major version of `ReleaseIdentity.version` from the validated checkout
  (`btctl_core.py`). Major 3 selects Rust, major 2 selects Python and
  any other major is refused. Selection never comes from an environment
  variable, tag substring, branch or ambient host state. An existing
  install resolves its engine from the journal and the recorded image;
  the release identity is not consulted. A fresh v3 install is an
  install record whose recorded `version` has major 3 and whose ADR-025
  journal has no v2-origin record. A recorded major-2 version, or a
  recorded image labeled `python` or unlabeled, is a v2 install: a v3
  operator refuses it unless the journal records a v2-origin conversion.
  The journal takes precedence over the label; any disagreement fails
  closed. `doctor`, `uninstall` and `reconfigure` read the engine with
  the existing `runtime_image_contract` reader (`ENGINE_LABEL` =
  `io.book-translator.engine`, `btctl_docker.py`), which treats
  unlabeled images as legacy Python, and verify the
  `io.book-translator.revision` label (`LABEL_REVISION_KEY`) against the
  recorded revision. The `org.opencontainers.image.revision` label baked
  into the Dockerfiles is not the operator's check. A missing or
  unreadable recorded image fails closed before mutation for `install`
  and `reconfigure`, is a failed check for `doctor`, and does not change
  `uninstall`: it keeps today's journaled-Rust behavior, resolving the
  engine from the journal (`resolve_engine`, `btctl_engine.py`) and
  removing only state-owned runtime objects. Split state records the
  image tag and hub state records `resources.hub.image_id` today; both
  resolve by inspecting the recorded image, so no state-shape change is
  needed. The accepted stable v3 line passes `Dockerfile.rust` explicitly
  to the existing exact-source image builder and keeps the
  engine-qualified image name, engine label, verified image ID and
  existing state shape. The stock-Unraid dispatcher must carry the same
  policy through its containerized operator and preserve the existing
  archive/identity checks; no host Python, Git or compiler may be newly
  required for ordinary install. `adopt` stays Python. Only the stable
  default-selection gate retires the candidate-only
  `--accept-candidate-engine` requirement, and only for fresh v3
  installs and their owned lifecycle operations; `switch-engine`
  conversions from v2 keep requiring it. Cross-revision conversion
  remains explicit and journaled under ADR-025; no implied migration,
  relabeling or automatic fallback of an existing v2 deployment. A fresh
  v3 Rust install has no supported path back to Python. On a fresh v3
  install both `switch-engine --engine python` and `rollback-engine`
  refuse. `install` accepts an archived `uninstalled`/`rolled_back`
  state only when the install ID and data path match, and refuses a
  lower checkout version than the archived one, failing closed before
  any change. `uninstall` keeps reader data, the translation database
  and the ADR-025 journal; the journal lives in
  `<BT_BACKUP_DIR>/engine-switch/<install name>/`, outside the state
  dir. A v2-origin journaled install that is uninstalled and reinstalled
  from a v3 checkout becomes a v3 install: its journal is archived
  (kept), and from then on both commands refuse, because a pre-switch
  snapshot would lose newer data. The pair remains for v2-origin
  installs until they move by reinstall. A fresh v3.x moves to a later
  v3.y only by `btctl uninstall` followed by `btctl install` from the
  newer exact v3 checkout on the same identity and data path — no new
  update command, and `upgrade` stays the v2.1.4-only migration. Users
  who have not upgraded stay on the v2.5 maintenance line for its
  window. Until this change is separately
  approved and qualified, retain the current Python default and candidate
  opt-in.
- Before creating a v3 tag, land a separate protected policy/workflow
  change that makes the v3 tag gates validate the intended Rust artifact.
  Preserve the backend/frontend and existing applicable image/ownership
  checks; add the Rust reference-parity, candidate, audit, Rust image
  inventory/role and engine-switch gates behind trusted preflight, with
  no `if:` conditionals. Require explicit engine/image/version/revision
  assertions so a Python runtime cannot pass as the v3 Rust release
  artifact. Retain engine-appropriate Python gates for the maintenance
  line. Do not weaken or conditionally skip required checks on an
  unavailable runner.
- This ADR pins the exact context mapping; the implementation PR must
  implement it as written. Protected-main v3 promotion and the v3 tag
  workflow must both require `backend`, `frontend`, `reference-parity`,
  `rust-candidate`, `rust-audit` and `docker-smoke` (tag `preflight`
  remains a prerequisite). The v3 tag Docker gate must add the paired
  differential test, Rust inventory, Rust role/CA/hub and admin ABI
  smokes, the split/hub engine-switch rehearsals and local CA rollback,
  which exact-commit CI already runs; `release.yml` has none of them
  today. It must also qualify ordinary stable managed split/hub
  install/lifecycle, bootstrap and historical migration behavior.
  Preserve Python-only smokes that exercise the retained reference or
  operator as Python-only evidence; do not run a Python-only image probe
  such as `edge-trust-smoke.sh` against Rust and count it as Rust proof.
  For the Rust artifact, the replaced edge checks are the Rust-image
  `container-smoke.sh` forwarded-identity edge checks; the replaced
  session checks are the `container-smoke.sh` and
  `hub-container-smoke.sh` reader-session checks
  (`ca-container-smoke.sh` uses `/fixture/login` in `cwa_session` mode,
  not the reader session).
  A native Rust browser/session smoke is still missing and must be
  added by
  the tag-gate implementation step; no such script exists today, so name
  it only when that step creates it. Minimum content:
  - Drive the Rust image's own retained nginx/proxy route in Chromium,
    reusing the browser flow of the existing native fixture
    (`tests/integration/edge_trust_browser.cjs`) but launching the Rust
    image's own entrypoint, not the Python fixture entrypoint that
    fixture launches today.
  - Log in through the reader-session mechanism the `container-smoke.sh`
    and `hub-container-smoke.sh` smokes already exercise:
    `POST /bt-api/session` through the retained proxy, issuing the
    HttpOnly `__Host-bt-session` cookie.
  - Assert the authenticated reader session works in the browser: the
    cookie is HttpOnly and absent from `document.cookie`, and a fresh
    cookie is issued after the proof is cleared.
  - Run in both `ci.yml` copies (byte-identical outside the docker-smoke
    runner block, per `test_ci_contract`) and in the v3 `release.yml`,
    added in the same PR as the tag gates.
  Record the mapping for every
  existing gate, not silent deletion. The active maintenance tag retains
  its Python-only `backend`, `frontend`, `docker-smoke` and trusted
  maintenance `preflight` gates. The exact required contexts and
  engine-appropriate replacements must be independently reviewed before
  enabling either new release route.
- An owner-reviewed release PR updates all version surfaces to `3.0.0`
  (or the next unused stable v3 patch if fixing forward) and its
  changelog. On the exact resulting protected main commit, require the
  `backend`, `frontend`, `reference-parity`, `rust-candidate`,
  `rust-audit` and `docker-smoke` contexts on that exact commit,
  independent review and stock-host/browser acceptance. (Owner-only forge
  step) Set the protected-main required contexts to those six, configure
  per-route `v*` tag protection, and record the settings and date in the
  authoritative release issue. This step is standing protection:
  configure it before the release PR is approved. Record the immutable
  commit, image IDs and result in the release issue. Never reuse
  physical or CI evidence
  from a different commit. Local source-only results are supplemental
  evidence.
- The tag is pushed to the GitHub mirror first, then to Gitea
  ([release runbook](../maintainers/release.md)); source publication —
  the Gitea release record — happens only after those gates pass. The
  tag workflow must then pass the full applicable gate matrix (the
  required contexts above) before the v3 source release is declared
  qualified. Do not rerun a failed gate to hide its failure or promote
  an unqualified tag. A failed gate leaves the version burnt: fix
  forward under a new immutable version.

### 3. Maintain a narrow v2.5 line after stable cutover

- Until the approved stable v3 cutover, v2 fixes stay on protected main.
  Record the peeled commit of the last approved, mirror-verified
  annotated stable v2.5 tag at cutover in the maintenance policy file
  (below). That is v2.5.3 (`ddcaa33fe59b3e2785658202a48a308776c4b0d0`)
  only if no later stable v2.5 release exists. After the first
  successfully qualified v3 stable source release, and only after the
  trusted maintenance validator and branch policy are approved and in
  place, create protected `maintenance/v2.5` from that exact recorded
  commit. The frozen v2.5.3 parity baseline is a separate immutable
  reference and is not changed by the maintenance branch point.
- Apply the existing branch protection guarantees to the maintenance
  line, including review, required checks, no direct/force pushes and no
  automatic deletion of the long-lived maintenance branch. (Owner-only
  forge step) Protect `maintenance/v2.5` with branch deletion disabled
  in its protection rule, protect all release tags per route, and record
  the settings and date in the release issue. Verify authoritative forge
  configuration before use.
- Every v2.5.x fix is a reviewed PR to `maintenance/v2.5`, normally a
  cherry-pick from main that references the original PR. A fix that
  cannot be a cherry-pick requires an owner-approved exception recorded
  in the release issue. No fix carries `.gitea/workflows/release.yml`
  (that file stays at the origin tree's version; split any cherry-pick
  that would change it); main is never merged into the maintenance
  branch. The owner approves creating the branch and each maintenance
  release; the release operator tags the approved commit.
- Maintain only critical correctness/security fixes and reviewed pin
  refreshes or cold-build repairs for six calendar months. The clock
  starts at `published_at` of the first qualified v3 Gitea release
  record; a tag whose workflow fails, or that gets no qualified release
  record, does not start it (a later qualified stable fix-forward tag
  does). The window ends six calendar months after the start, clamped to
  the last day of the target month when that month lacks the start day.
  Record the exact start and end in the release issue. An extension is
  an owner-reviewed PR that changes the end date in the policy file
  before expiry. No new feature, state schema, reader, host or
  architecture support.
- Before creating the maintenance branch, land and qualify trusted-policy
  support for the fixed maintenance line. The policy file is
  `docs/maintainers/maintenance-policy.json` on protected main (created
  by the validator implementation step in "Implementation sequence"),
  parsed with the standard library only; the trusted preflight reads it
  and it holds: `state` (`inactive` or `active`), `branch`, `family`,
  `origin_commit`, `window_end` (YYYY-MM-DD), `release_yml_sha256` (the
  sha256 of `.gitea/workflows/release.yml` in the recorded origin
  commit's tree) and optional `next_patch`. `inactive` needs only
  `state`, `branch` and `family`; the other fields are ignored.
  `active` requires all of them except `next_patch`. Missing, null or
  malformed values, an unknown state or unparseable JSON fail closed; a
  missing file still means `inactive`. `inactive` disables the
  maintenance route: `v2.5.*` follows the §1 protected-main rule.
  `active` enables it: the validator fails closed on a missing branch,
  wrong family, non-ancestry to the maintenance line, a non-next patch,
  an expired window or a `release.yml` sha256 mismatch. The window is
  checked against the preflight runner's UTC date, which must be on or
  before `window_end` (inclusive). Maintenance ancestry is checked
  against `refs/remotes/origin/<branch>` in the candidate checkout
  (fetch-depth 0); a missing ref fails closed. A missing required v3 job
  fails the v3 route (§1), not the maintenance validator. Once `active`,
  new stable `v2.5.<patch>` releases are restricted to the approved
  protected maintenance ancestry and exactly the next patch:
  `next_patch` when the policy file sets it (a deliberate skip is an
  owner-reviewed policy PR recorded in the release issue), otherwise
  (highest mirrored `v2.5.*` release tag) + 1. The v2.5-era
  `release.yml` wrapper never changes, so the validator CLI is
  append-only: existing flags keep their meaning and new inputs take
  safe defaults from the trusted checkout or the policy file. New
  stable v3 releases remain on
  protected main. Do not accept an operator-selected arbitrary branch or
  widen ancestry based on candidate-controlled configuration. Confirm
  the required contexts on the exact commit (Python `backend`,
  `frontend`, `docker-smoke` plus the trusted maintenance `preflight`
  for the maintenance route), immutable mirror identity and the matching
  Python tag gate. Once `active`, a missing branch, missing evidence,
  unsupported version family or expired window fails closed. The release
  issue links the policy commit. Keep historical tag verification and
  existing published identities intact.
- Each maintenance patch follows the ordinary source release runbook and
  refreshes cold-build evidence against the documented archive and image
  build limits. Continue periodic pin and build availability review
  during the support window. Record whether a CA patch image is
  separately needed; do not silently change a certified template's
  digest.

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
- The published-digest forward/back/forward rehearsal is an M7
  CA-promotion gate; the local immutable-image rehearsal satisfies M6a.
  On a disposable stock host, rehearse the prior certified digest and the
  new Rust digest forward/back/forward over the same scratch data and
  prove non-sensitive DRM-free EPUB translation and retained data. Only
  then update the certified digest-pinned template and listing through
  the existing process. On failure, retain the prior template digest and
  fix forward. Do not move source tags, overwrite image versions or use a
  mutable alias.

## Required review and acceptance order

1. Owner reviews this proposal, including the untagged candidate policy,
   source-only stable distribution, fixed maintenance origin/window,
   separate CA promotion and immutable rollback rules. ADR-023 through
   ADR-025 are already accepted (2026-12-10); accepting this ADR retains
   their commitments and requires their outstanding owner-run
   qualification evidence (§2). It authorizes no release or deployment.
   Acceptance itself is a PR that updates this ADR's status and date,
   `docs/decisions/README.md` and the pinned status in
   `tests/python/test_docs_contract.py` in the same change.
2. Independently review and implement the trusted release-policy gates,
   stable engine selection and matching CI/tag checks in scoped PRs. Test
   positive cases and fail-closed handling of missing evidence, invalid
   release families/ancestry, wrong engine/identity, and unavailable
   gates. Record exact-commit results. Keep the current default until
   qualification and the cutover change are approved.
3. (Owner-only forge step, in this order) Do the §2 owner-only contexts
   step (protected-main required contexts and per-route `v*` tag
   protection, recorded with date in the release issue).
4. (Owner-only) Finish physical stock-host qualification per ADR-024 §8
   and explicitly approve the stable release PR/cutover; run the
   required gates fresh on its exact protected merge commit — fresh
   evidence for that commit, never overwriting a failed result. Only
   the release operator may publish the verified annotated tag and
   source release following the runbook.
5. After the first qualified stable v3 cutover, confirm the fixed release
   rules and protected maintenance validator are in force before creating
   the v2.5 maintenance line or issuing any maintenance tag; when the
   branch is created, (owner-only forge step) protect
   `maintenance/v2.5` with branch deletion disabled in its protection
   rule. Independently approve and qualify CA publication/promotion, if
   desired.

## Implementation sequence

Ordered scoped PRs. Steps marked owner-only need the owner's action.

1. Accept this ADR (docs plus the `test_docs_contract.py` pin; see
   "Required review and acceptance order" item 1).
2. Fail-closed trusted preflight on main: reject prerelease versions and
   tags (including unknown families), route the v3 and `v2.5.x` families,
   and read `docs/maintainers/maintenance-policy.json`, created by this
   step with state `inactive`; a missing file also counts as `inactive`.
   While `inactive`, a `v2.5.x` tag cut from protected main follows the
   protected-main ancestry rule and runs main's full unconditional tag
   workflow, Rust jobs included (no `if:`); once `active`, ancestry,
   family, next-patch, pin and window checks fail closed. No `if:`
   conditionals are added.
3. v3 tag gates in `.gitea/workflows/release.yml` without `if:`,
   implementing the §2 context mapping exactly, including the missing
   native Rust browser/session smoke. Mirror any `ci.yml` change in both
   CI copies per `test_ci_contract`. (Owner-only forge step: the §2
   contexts step.)
4. Stable engine selection (§2), with the default left at Python until
   the version PR.
5. `v3.0.0` version PR, then owner stock-Unraid/browser acceptance on the
   exact commit (owner-only), then the tag: GitHub mirror first, then
   Gitea.
6. Maintenance activation: an owner-reviewed PR merged to protected main
   sets `maintenance-policy.json` to `state: active` with
   `origin_commit`, `window_end` and `release_yml_sha256` (§3);
   separately, the owner (owner-only forge step) creates
   and protects `maintenance/v2.5` with branch deletion disabled in its
   protection rule. Both are recorded in the release issue.
7. CA Rust publication and promotion (§4), each step separately gated.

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
protection work. A fresh v3 install is fix-forward only by uninstall +
reinstall (§2): there is no supported path back to Python, and both
`switch-engine --engine python` and `rollback-engine` refuse. The
journaled pair remains for v2-origin installs until they move by
reinstall; a reinstalled v3 install keeps its archived journal but the
pair refuses, because a pre-switch snapshot would lose newer data.
CA digest rollback remains a
separate digest-pinned operation. No production action or new release is
implied by this proposed record.
