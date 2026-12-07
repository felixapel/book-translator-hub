# ADR-022: Incrementally qualify a Rust runtime

- Status: Proposed
- Date: 2026-12-07

## Context

The released Python runtime and Python operator are the reference for
translation, scoped persistence, reader authority and lifecycle behavior.
Reimplementing everything at once would make it difficult to distinguish
contract regressions from implementation changes. The parity corpus is
defined in the [migration contract guide](../maintainers/rust-runtime-parity.md).
The reference is the immutable release at commit
`ddcaa33fe59b3e2785658202a48a308776c4b0d0`.

## Proposed decision

- Target a Python-free **runtime** for v3.0, including runtime supervision,
  configuration and local administrative commands. Keep the supported Python
  operator and public Bash dispatcher through v3.0. A compiled operator is a
  separately qualified v3.x milestone. Retain Nginx, JavaScript, SQLite and
  existing reader/provider support; there is no simultaneous frontend rewrite.
- Build a small Cargo workspace with domain/config, storage, provider, HTTP
  and runtime boundaries. Begin with candidate-only execution on separate
  roots/ports. Axum/Tokio, Serde, Reqwest/Rustls and Rusqlite are candidates,
  not approved version selections. Validate exact dependencies, TLS/CA
  semantics, SQLite linkage and package inputs before accepting the workspace.
- Preserve the v2 state schemas and storage contracts (ADR-003, ADR-009,
  ADR-010, ADR-020); no shared concurrent writers or new durable root entries.
  Require byte-exact golden tests for persisted identities and encodings,
  not approximate matches. Wire JSON equivalence permits only documented
  nondeterminism. Re-login may renew a session, never rename a durable tenant.
- Retain one independently supervised API per enabled reader with bounded
  admission, blocking work and storage connections. Keep equivalent resource
  bounds and auth/consent policy; decide worker/panic recovery and shutdown
  behavior before starting M1. No production transport overrides for testing.
- M4.5 introduces a versioned, local-only administrative image command and
  engine-qualified immutable image identity in a compatible v2 patch.
  No public admin endpoint. Freeze exact state fields unless a prerequisite
  compatible rollback operator has been separately qualified.
- Candidate build defaults: Linux amd64, exact toolchain and lockfile,
  separate Dockerfile/identity, source-built runtime under the existing
  operator/bootstrap policy of [ADR-008](ADR-008-source-only-releases.md)
  and [ADR-011](ADR-011-containerized-unraid-bootstrap.md). Retain both
  runtime and operator source as long as the respective engine is supported.
  A stock Unraid host must not require a compiler, Python or Node.
- Before changing defaults, demonstrate cold source build within the
  existing install timeout on a declared minimum supported host and a
  resource-capped equivalent. If infeasible, stop and review a different
  distribution model; no unreviewed host binary, mutable registry tag,
  unsupported host relaxation or weakened package pins. Qualify a durable
  crate and OS package retention/snapshot strategy.
- Keep the current stable main/tag path and immutable v2 releases during
  additive migration. Untagged candidates identify the exact source
  revision; no prerelease VERSION/tag or new publication path until a
  separate fail-closed release policy is accepted. Preserve
  [ADR-001](ADR-001-gitea-release-authority.md) and
  [ADR-012](ADR-012-community-applications-image.md) guarantees.
- A separately reviewed cross-revision workflow must prove v2 to Rust to v2
  to Rust with retained data, immutable ownership evidence and consistent
  private snapshots. Existing historical upgrade/rollback commands are not
  presumed to be a general release switch. Digest-pinned CA rollback is a
  separate rehearsal.

## Proposed M0 decision matrix

These are candidate-policy recommendations for owner approval, not changes
to already published support or release behavior.

| Decision | Recommendation and exit criterion |
|---|---|
| Stable scope | Runtime-only Rust for v3.0; retained Python btctl and shell launcher. M6b is separate v3.x. |
| Legacy/profile scope | Retain the exact current compatibility matrix, including v2.1.4 historical migration from CWA 3.1.4, split state schemas 1/2/3, hub schema 3, both managed host profiles, existing CWA/Kavita auth/provider variants and the separate CA image. Do not certify additional versions or platforms; a narrower support prerequisite requires its own accepted ADR. |
| Admission | Start the candidate with one API process per reader and no more than eight active API handlers per reader (including streams), matching the reference worker/thread envelope. Preserve the reference socket backlog (Gunicorn 2048), queue waiting and current route admission responses; do not introduce a new pending-queue rejection or health exemption without approved wire changes. Start with bounded DB work no greater than the eight reference request threads, with a serialized write strategy as a candidate design, not assumed equivalence. Qualify SQLite busy/transaction and overload behavior in M1/M2. Preserve per-reader API/auth/provider budgets and deadlines. |
| Supervision | Keep a per-reader master/worker restart boundary: a failed or timed-out worker is restarted within that reader, not a reason to stop unrelated readers. Fatal master/monitor failure retains role-specific behavior below. A panic with uncertain state terminates the worker, allowing restart; no catch-and-continue after an uncertain write or task state. Qualify boot failure, watchdog, restart and graceful cache flush against the reference in M1/M5. |
| Cold source build | Retain source-built managed runtime and existing operator bootstrap by default. Proposed feasibility cohort: stock supported x86_64 Unraid, plus a capped equivalent with 4 CPU slots, 8 GiB RAM and 20 GiB disposable build space. This is the proposed M1 qualification floor for the equivalent build, not an asserted historical v2 minimum. Measure available space in Docker storage/vDisk as well as host space. Measure exact source and toolchain, peak resources, cold network/cached inputs against the existing 1,800-second image-build timeout and 120-second archive limit. Use a test-only source-archive build with an explicit candidate Dockerfile/target; managed selection remains gated by M4.5. Keep vendored inputs in versioned, checksummed build artifacts outside the v2 source archive; qualify offline reconstruction and OS snapshots before adoption. |
| Fallback | If cold build, linkage or retained immutable crate/OS inputs cannot be qualified on the proposed host class, stop candidate promotion and keep the verified local v2 image ID, source revision and private backup available; do not assume a historical cold rebuild remains possible. Consider a digest-qualified prebuilt managed runtime only under a separate distribution ADR extending ADR-008/012 without weakening provenance, exact operator/image identity or rollback. No silent automatic fallback or unreviewed host binary. |
| Maintenance | Proposed: v2 fixes remain on protected main during additive migration; after approved stable v3.0 cutover, maintain an explicit v2.5 line for critical correctness/security fixes for six months, with an owner-reviewed extension if needed. Do not create the maintenance branch, change ancestry rules or publish a v2 maintenance tag until a new fail-closed release-policy gate authorizes it. Require periodic cold-build validation and reviewed pin-refresh patches while maintaining v2. |
| Candidate labels | Untagged exact-SHA local candidates through alpha/beta/RC qualification; no prerelease VERSION bump, mutable production tag or published RC path under the current policy. Any later prerelease policy must preserve Gitea authority, mandatory CI and mirror identity, separate CA digest promotion and attestations. A local CA smoke on an exact-SHA candidate is candidate evidence only; certified installation/listing requires a separately published anonymous digest and the accepted release policy. |

Reference role boundaries that the candidate must preserve:

| Role | Worker/master binding and failure | Stop behavior |
|---|---|---|
| Managed split API | One Gunicorn master and one eight-thread worker, private network bind 0.0.0.0; worker respawn is reader-local; fatal master exits container | API SIGTERM and graceful flush; external proxy is a separate process/container |
| Managed hub | One master/eight-thread worker per reader, loopback bind; supervisor monitors each master and Nginx every second; any child exit stops hub and returns exit status or 1 | SIGTERM API, SIGQUIT Nginx, ten-second wait per child then kill/reap |
| Combined/CA | One master/eight-thread worker, loopback API; monitor checks every five seconds; child death exits container 1 | SIGTERM API; Nginx SIGQUIT on deliberate stop, SIGTERM after child death; current wait is not ten-second bounded |

The hub worker watchdog is max(120, ceil(request deadline + 30)); the shell
entrypoint derives the timeout from whole-second values and falls back to
120 for other spellings. Candidate watchdogs and restart behavior must
be proven without introducing a broader failure blast radius. Any deliberate
tightening, including a finite combined-role drain bound, needs a reviewed
behavioral decision rather than an implicit claim of existing parity.

M1 go/no-go requires owner acceptance of this matrix plus independent
review of the reference corpus and proposed policy. The toolchain/dependency
versions and actual distribution choice remain conditional on the M1
measured build spike. No owner approval of production changes is inferred
from adding this proposal.

The owner approved staged reference-fixture extraction as described in the
[parity guide](../maintainers/rust-runtime-parity.md#staged-extraction-and-residual-acceptance-gates).
M0 must inventory the remaining assertions, assign fixture sources and
verification methods, and review the core corpus and its explicit gaps.
Extract the remaining equivalent assertions before the affected candidate
behavior is implemented; shared contracts are due at their first use.
The M2 identity registry entry gate and all subsequent parity/acceptance
gates remain unchanged. This sequencing decision does not accept the
policy matrix or change the status of this ADR.

## Alternatives considered

- Full Rust rewrite for v3.0: higher coupling between runtime and installer,
  recovery and stock-host distribution; defer pending runtime qualification.
- Incremental Python tuning only: less migration effort and a valid fallback
  if parity or distribution feasibility cannot be demonstrated.
- Replace Nginx/SQLite or the overlay concurrently: not necessary to test the
  runtime hypothesis; adds unrelated behavior and operational risks.

## Consequences and acceptance conditions

The v2 product remains supportable while the candidate gains parity.
Performance gains are hypotheses, not acceptance evidence. Preserve
existing supported deployment and legacy schema readers until an explicit,
reviewed policy changes them.

This record does not supersede any accepted ADR while Proposed. Before M1,
resolve the full contract ledger, staged fixture and baseline acceptance, legacy
support scope, release maintenance window and policy, distribution fallback
and minimum host envelope, and admission/supervision decision. Obtain fresh
independent runtime/storage, provider/API and operator/release reviews.
Publish experimental prereleases or promote a candidate only after the
separate release-policy and physical acceptance gates.
