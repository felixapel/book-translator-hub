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
resolve the full contract ledger, fixture and baseline acceptance, legacy
support scope, release maintenance window and policy, distribution fallback
and minimum host envelope, and admission/supervision decision. Obtain fresh
independent runtime/storage, provider/API and operator/release reviews.
Publish experimental prereleases or promote a candidate only after the
separate release-policy and physical acceptance gates.
