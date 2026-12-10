# ADR-023: Versioned runtime admin command and engine-qualified image identity

- Status: Accepted
- Date: 2026-12-10
- Implements: [ADR-022](ADR-022-incremental-rust-runtime.md) milestone M4.5
- Retains: [ADR-010](ADR-010-btctl-state-and-ownership.md), [ADR-011](ADR-011-containerized-unraid-bootstrap.md)

## Context

The Python operator (`btctl`) reaches into the runtime image through
`btctl_docker.DockerCLI`. Thirteen operations run inline `python -c` source,
`/bin/sh` with `find`/`stat`, or `python /app/hub_runtime.py` inside the image.
Every one assumes a Python interpreter and the Python runtime modules exist
in the image. A Python-free runtime (ADR-022, v3.0) cannot answer them, and
nothing in today's image says which engine it contains.

The operator has to keep working with every image it already manages:
- the verified legacy v2.1.4 image used for migration;
- any image built by an older operator at or before v2.5.3.

The operator's own tests also stay as they are. The 242 operator rows of the
[case ledger](../../tests/parity/fixtures/reference-test-ledger.csv) that are
first required at M4.5 are retained Python reference tests. Their fake Docker
classes implement the installer-facing `DockerCLI` methods with exact
signatures, and the `DockerCLI` contract tests stub `subprocess.run` with a
single result.

## Decision

### 1. Image identity labels

The image declares its own contract with two Dockerfile `LABEL`s. Because
they are part of the image configuration, they are covered by the immutable
image ID:

| Label | Value |
|---|---|
| `io.book-translator.engine` | `python` for the v2 image, `rust` for the candidate |
| `io.book-translator.admin-abi` | Space-separated admin ABI versions the image implements; `1` for now |

- **Image without either label:** treated as a legacy Python image with no
  admin ABI. This covers v2.1.4 through v2.5.3.
- **Image with one label but not the other, an unknown engine, or a malformed
  ABI list:** rejected as an identity mismatch.
- **Identity:** an image is managed by its image ID together with its engine.
  State files gain no fields. The engine is read from the inspected image ID,
  never from a tag.

### 2. Admin command ABI version 1

- **Executable:** `/app/bt-admin`. The Python image ships a script with a
  fixed interpreter shebang; the Rust image ships a binary.
- **Invocation:** without a shell, as `bt-admin 1 <operation> <args...>`. The
  explicit version argument lets one image serve several ABI versions later.
- **Arguments:** mirror the legacy argv. The operator still passes the fixed
  `/data` mount and the same identities.
- **Unknown version, operation or argument shape:** exit 64, with no side
  effects.
- **Exit codes:** `0` success; `3` rejected (unsafe tree, shape, identity or
  value mismatch); `2` a probe could not reach or open its target; any other
  non-zero exit is a failure. The operator still distinguishes only zero from
  non-zero.
- **Output:** stdout is empty except for `inspect-hub-keys`, which prints the
  legacy single-line JSON object. Never print credential values, environment
  values or file contents.

| Operation | Legacy `DockerCLI` method | Execution (unchanged identity, flags and timeout) |
|---|---|---|
| `prepare-data ROOT UID GID` | `prepare_data_directory` | `run`, `0:0` |
| `prepare-hub-data ROOT UID GID READER...` | `prepare_hub_data_directory` | `run`, `0:0`, no network |
| `remove-hub-keys ROOT READER...` | `remove_hub_data_credentials` | `run`, `101:102`, read-only, no capabilities |
| `inspect-hub-keys ROOT UID READER...` | `inspect_hub_data_credentials` | `run`, `101:102`, read-only bind |
| `verify-hub-data ROOT READER...` | `verify_hub_data_directory` | `run`, `101:102`, read-only bind |
| `remove-credential ROOT NAME` | `remove_data_credential` | `run`, `101:102`, read-only, no capabilities |
| `image-version EXPECTED` | `probe_image_version` | `run`, no network, read-only |
| `probe-http URL` | `probe_http` | `exec` in the runtime container |
| `probe-auth URL` | `probe_auth` | `exec` |
| `probe-reader-auth READER URL` | `probe_reader_auth` | `exec` |
| `probe-sqlite PATH` | `probe_sqlite` | `exec` |
| `probe-providers` | `probe_providers` | `exec`, 120 s |
| `probe-hub-providers` | `probe_hub_providers` | `exec`, 240 s |

Notes on the table:
- `prepare-data` takes the runtime UID explicitly. The legacy shell hardcodes
  `101`, and the operator passes `101`.
- `image-version` reads `VERSION` from the directory containing the
  `bt-admin` executable, which is `/app` in the image.
- Each operation keeps the frozen reference semantics, including:
  - the `-xdev` filesystem boundary;
  - symlink and hard-link refusal;
  - exact modes and ownership;
  - the HTTP no-redirect rule and accepted status classes;
  - the read-only SQLite `quick_check`.

`prepare_migration_source` is not in the ABI. It only ever runs on the
verified legacy v2.1.4 image and keeps its exact `/bin/sh` command.

### 3. Operator path selection

Selection lives inside `DockerCLI`. The installer-facing methods and their
signatures do not change.

- **Recording:** `inspect_image` and `inspect_container` record, per
  `DockerCLI` instance (one operator operation), the image ID and its parsed
  engine and ABI labels.
  - `inspect_image` records them under both the requested reference and the
    image ID.
  - `inspect_container` records the container's `Image` ID only when that ID
    has itself been inspected.
- **Image `run` operations:** use ABI version 1 only when the image reference
  maps to an inspected image ID with engine `python` or `rust` and ABI `1`.
  In that case the run targets the immutable image ID, not the tag.
- **Container `exec` operations:** use ABI version 1 under the same condition
  for the container's image.
- **Everything else:** gets the byte-identical legacy argv. On an image
  without Python, the legacy argv fails closed.
- **Fallback:** no failure ever falls back from one path to the other.

The v2 operator's image verification (compose, Unraid, hub and lifecycle
doctor) accepts only images whose engine is `python`, or legacy and
unlabeled. It rejects `rust` with an explicit unsupported-engine error
outside a recorded engine switch. [ADR-025](ADR-025-rehearsed-engine-switch.md)
admits a Rust image only as the journal's recorded runtime for that exact
image ID.

### 4. The v2 image patch

- The Dockerfile adds the two labels and copies the Python `bt-admin`
  script as an executable.
- `bt-admin` reuses no operator code and imports runtime modules only for
  the provider probes, exactly as the legacy scripts do.
- The image keeps the Python interpreter and every module the legacy argv
  needs. An operator at or before v2.5.3 therefore still works against the
  patched image.
- The HEALTHCHECK, entrypoint, role selection and `hub_runtime.py` are
  unchanged. They are image-internal and qualify at M5.

### 5. Rust implementation and qualification

- **Rust command:** the candidate crate gains a `bt-admin` binary for ABI
  version 1. M4.5 covers the filesystem operations and the `image-version`,
  `probe-http`, `probe-auth`, `probe-reader-auth` and `probe-sqlite`
  operations.
- **Deferred to M5:** `probe-providers` and `probe-hub-providers` need the
  candidate runtime configuration and hub. Until then the Rust image must
  not declare ABI `1`, and no Rust image is labeled in M4.5.
- **Deferral closed (M5):** M5 closed this deferral. `Dockerfile.rust`
  declares `io.book-translator.admin-abi="1"`, and the candidate's
  provider probes are covered in `production_contract.rs`. The historical
  deferral text above is retained for context.
- **Conformance corpus:**
  - Record the frozen reference's inline scripts and shell commands,
    extracted from `ddcaa33`, on synthetic trees and loopback HTTP
    authorities. Record:
    - exit status and stdout;
    - each resulting entry's type, mode, relative ownership and link count;
    - presence or absence of every path.
  - Replay the Python and Rust `bt-admin` against that corpus. Stdout and
    the resulting tree must match exactly. The exit status must match where
    the reference exits 0, 2 or 3, and must be non-zero where the reference
    fails incidentally: the shell's `test` exit 1, or an uncaught exception.
  - Observe positive ownership cases, not skip them. Use a user namespace
    or the CI root container with `setpriv` to act as UID 101.
- **Owner-approved compatibility adaptation (HTTP 103 Early Hints):** for
  the observed interim 103 followed by a final HTML 200, Rust `bt-admin`
  classifies the final response. The CWA reader probe returns 0 instead of
  the frozen Python probe's 3. Retain this behavior rather than emulate
  the Python HTTP stack's treatment of the interim response. Existing
  probe-specific status and content-type checks still apply to the final
  response; the interim response alone does not establish success. The
  dedicated `http_probes_classify_final_response_after_early_hints` contract
  records this adaptation separately from strict reference parity. Do not
  change the frozen Python observations or infer general informational-
  response or HTTPS parity from this decision. This approval is limited to
  this adaptation, not acceptance of the full ADR or release qualification.
- **Operator tests:**
  - Fake-Docker tests cover the unlabeled legacy path, the labeled Python
    image path (version 1 argv against the image ID), and refusal of a Rust
    engine.
  - The CI `docker-smoke` job exercises the version 1 path and the legacy
    argv against the actually built image.

## Goals, non-goals and anti-goals

- **Goals:**
  - one versioned, engine-neutral admin surface;
  - an image identity that names its engine;
  - unchanged behaviour for every existing image and operator combination.
- **Non-goals:**
  - building or labeling a Rust image;
  - Rust HEALTHCHECK, entrypoint or roles (M5);
  - cross-revision upgrade or rollback (M6a);
  - porting the operator (M6b);
  - any release, tag or default change.
- **Anti-goals:**
  - a network-reachable admin endpoint;
  - new or renamed state fields;
  - weaker sandbox flags, identities or ownership checks;
  - a silent fallback between paths;
  - selecting the path from a mutable tag;
  - changing installer-facing method signatures or the retained operator
    tests.

## Consequences

- A Python-free image can be operated once it implements ABI version 1 and
  declares its labels; the operator needs no further protocol change.
- Two implementations of each operation exist in the v2 tree:
  - the frozen legacy argv, kept for old images;
  - `bt-admin`.
  The conformance corpus keeps them equivalent except for the explicitly
  recorded compatibility adaptations.
- The ABI grows only by adding a version. Removing version 1 or the legacy
  argv needs a superseding decision and the M6a cross-revision rehearsal.
