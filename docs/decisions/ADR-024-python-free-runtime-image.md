# ADR-024: Python-free Rust runtime image and role parity

- Status: Proposed
- Date: 2026-12-08
- Implements: [ADR-022](ADR-022-incremental-rust-runtime.md) milestone M5
- Retains: [ADR-002](ADR-002-split-non-root-runtime-roles.md), [ADR-015](ADR-015-universal-reader-hub.md), [ADR-023](ADR-023-runtime-admin-image-abi.md)

## Context

The candidate implements the API (M1–M4) and the admin ABI (M4.5), but only
as isolated processes. The production image still needs Python in about ten
places:

- **Entrypoint:** the hub `exec`, the `BT_TRUSTED_PROXIES` check, `init_db`
  and `render_config.py`.
- **Gunicorn:** in the api, all and hub roles.
- **`hub_runtime.py`:** configuration, preflight, supervisor and both
  healthchecks.
- **The image `HEALTHCHECK`.**
- **The `bt-admin` provider probes.**

The candidate also carries isolation gates that the production image
contract contradicts:

- a separate engine variable, refused ports 8390/8080 and a loopback-only
  listener;
- `DB_PATH` and `BT_SESSION_KEY_PATH` refused;
- 0700-only roots, and a marker file in the data root.

Several Docker smokes also use the runtime image as a Python fixture host.
M5 owns 68 ledger rows:
- **`test_container_contract.py` (28):** the image, entrypoint, roles,
  nginx, compose files and smokes.
- **`test_hub_runtime.py` (28):** configuration, allocation, preflight,
  supervision and health.
- **`test_shell_contract.py` (12):** the dispatcher, which stays Bash and
  Python.

## Decision

### 1. A separate, test-only Rust image

- **Image:** `Dockerfile.rust` builds the candidate runtime image. It
  replaces the M1 `Dockerfile.candidate`.
- **Default stays v2:** `Dockerfile` remains the v2 image and the only one
  the installer, releases and the Community Applications profile build.
- **Labels:** the Rust image declares `io.book-translator.engine=rust` and
  `io.book-translator.admin-abi=1`, plus the OCI labels.
- **Operator gate unchanged:** the v2 operator keeps refusing `engine=rust`
  (ADR-023). Managed selection, and any use on existing v2 data, waits for
  the M6a cross-revision rehearsal.

### 2. Base and nginx (owner decision; recommended: Alpine)

| Option | Result |
|---|---|
| **Recommended: Alpine** | Use the same pinned `python:3.11-alpine` digest's Alpine release for the runtime stage, with no Python. Use an Alpine base pinned by digest and the same apk pins (`nginx=1.30.8-r2`, busybox, musl, CA bundle and the rest). nginx, its modules, `mime.types` and the CA bundle stay byte-identical to v2. |
| Debian bookworm | Changes the nginx version (1.22) and module set. |

- **Build:** a pinned `rust:1.96.1-alpine` stage builds for
  `x86_64-unknown-linux-musl` with the existing lockfile; rusqlite's
  bundled SQLite compiles against musl.
- **Requalification:** the new toolchain image and the musl target need
  cold-build requalification on the M1 cohort.

### 3. The shell entrypoint stays, without Python

- **What stays:** ADR-022 retains the shell launcher.
  `docker-entrypoint.sh` keeps every alias, normalization, UI-version,
  role, port, auth and data-root rule verbatim.
- **What gets a Rust command instead of Python:**

| Today | Rust replacement |
|---|---|
| `python3 -c ipaddress…` | `bth-candidate check-networks` |
| `python -c init_db` | `bth-candidate init-storage` |
| `render_config.py` | `bth-proxy-config`, same CLI |
| `exec python /app/hub_runtime.py` | `exec bth-hub` |
| `exec gunicorn …` | `exec bth-candidate serve …` |

- **One entrypoint file, two images:** the image provides the commands
  through a small engine table at a fixed path. The v2 image sets
  `ENGINE=python`, so one entrypoint file serves both images and the
  contract tests stay text-identical where possible.
- **`HEALTHCHECK`:** a shell-form healthcheck runs
  `bth-candidate healthcheck`, which keeps the per-role rule:
  - the proxy role probes `/bt-api/ping` through nginx;
  - other roles probe `/ping`;
  - hub reader listeners are probed concurrently;
  - a 4 s timeout, and exactly 200.

### 4. Production mode for the candidate inside the image

- **Selection:** a `BT_RUNTIME_ENGINE=rust` mode (distinct from
  `rust-candidate`) is reachable only from the image entrypoint.
- **What it accepts:**
  - the reference environment (`DB_PATH`, `BT_CACHE_DIR`,
    `BT_SESSION_KEY_PATH`, ports 8390/8080, `0.0.0.0` for the api role);
  - root modes 700, 750, 2700 and 2750;
  - the reference operator-group file modes.
- **No marker file:** it writes no marker file. ADR-022 allows no new
  durable root entries, so exclusive access relies on the existing advisory
  lock.
- **Isolated mode unchanged:** the isolated `rust-candidate` mode keeps all
  its gates for the parity harnesses.
- **No weakening of any auth, admission or validation rule.**

### 5. Supervision (owner decision on two divergences)

| Role | Process tree | Behaviour |
|---|---|---|
| api | PID 1 is the `bth-candidate` supervisor | Unchanged from the M1 master/worker supervisor. |
| all | the shell loop supervises `bth-candidate` and nginx as today | Same 5 s liveness check, signal mapping and exit 1. |
| hub | `bth-hub`, a Rust port of `hub_runtime.py` | Owns one `bth-candidate` supervisor per reader plus nginx. Same 1 s monitor, TERM to the APIs, QUIT to nginx, a sequential 10 s wait then kill and reap, and `returncode or 1`. |

- **Hub preflight:** `bth-hub` runs, per reader, the same configuration,
  allocation, environment projection, render and `init-storage` preflight,
  then `nginx -t`. It also implements `--healthcheck` and
  `--healthcheck-providers`.

Two divergences need a reviewed decision:
1. **Watchdog kill.** The candidate SIGKILLs a stalled worker, where
   Gunicorn sends SIGABRT, allowing an atexit flush. *Recommended:* keep
   SIGKILL. A stalled worker is uncertain state (ADR-022: no
   catch-and-continue), and the cache tolerates an unflushed hit counter.
2. **Restart limits and exit codes.** The candidate stops after three rapid
   worker failures, and a boot failure exits 78; Gunicorn respawns
   indefinitely and exits 3 or 4. *Recommended:* keep the candidate's
   bound. A crash-looping reader then becomes a visible container failure
   instead of an endless loop, and the operator already treats any non-zero
   exit as failure.

The entrypoint's whole-second timeout rule for the api and all roles is
reproduced exactly: "150.25" gives 120, as in the reference shell.

### 6. Admin ABI completion

- **`bt-admin probe-providers`:** runs the reader's deep provider check
  inside the API container.
- **`bt-admin probe-hub-providers`:** calls `bth-hub --healthcheck-providers`,
  with per-reader isolated environments, concurrent probes and a 120 s cap.
- **Labelling:** with both in place, the Rust image may declare ABI `1`.
  `reference-m45-admin.json` gains provider cases against a loopback
  provider.

### 7. Smokes and evidence

- **Fixture host:** smoke fixtures move off the runtime image. The
  docker-smoke job builds both images and uses the v2 image only as the
  fixture host (CWA, Kavita, provider and identity-edge stubs,
  `proxy_transport_smoke.py`, `edge_trust_smoke.py`).
- **Role smokes against the Rust image:** new candidate steps run the
  container, hub, CA, edge-trust and admin-ABI smokes, with the
  Python-internal checks replaced:
  - hub fail-fast finds the reader supervisor by its listener argument,
    without Python;
  - SQLite and key checks use `bt-admin`.
- **Lifecycle smokes stay on v2:** the operator still refuses the Rust
  engine.
- **Inventory gate:** the Rust image must contain no `python*`, no
  `site-packages` and no `.py` files. CI asserts the image file list
  against an allowlist.
- **Ledger:** each of the 68 rows maps to a candidate test, a smoke
  assertion, a documented adaptation, or "retained: operator/dispatcher".

### 8. Stock-host acceptance (physical, owner-run)

- **Runbook:** acceptance follows a runbook, `docs/maintainers/release.md`,
  in a new candidate section. The owner runs it on the stock Unraid host
  and records the exact commit and image digest.
- **What it covers:**
  - a cold build of `Dockerfile.rust` from `git archive`, within the
    1,800 s and 120 s limits;
  - `docker run` of each role with production-shaped configuration on a
    fresh data root;
  - a real EPUB translation through the public route.
- **Not touched by the agent:** no host mutation, no protected tags.

## Goals, non-goals and anti-goals

- **Goals:**
  - a Python-free runtime image with all five roles;
  - a complete admin ABI;
  - role, signal and health parity;
  - CI smokes on the real image;
  - an explicit inventory proof.
- **Non-goals:**
  - operator selection of the Rust image;
  - cross-revision upgrade or rollback on existing data (M6a);
  - any default, release, tag or Community Applications change;
  - a compiled operator (M6b).
- **Anti-goals:**
  - weakened auth or sandbox;
  - new durable root entries;
  - a silent difference in a role's process tree or stop signals;
  - fixtures executed with runtime-image Python.

## Consequences

- One entrypoint file and two engine tables keep the shell contract tests
  shared. The v2 image keeps using Gunicorn and Python unchanged.
- Production mode widens what the candidate accepts, so it needs its own
  defensive review.
- The new toolchain image needs cold-build requalification before any
  promotion.
- Stock-host acceptance is evidence only the owner can produce.
