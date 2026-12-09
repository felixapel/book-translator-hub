# ADR-024: Python-free Rust runtime image and role parity

- Status: Proposed
- Owner direction: on 2026-12-08 the owner chose every recommended option below and asked for implementation.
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

- **Image:** `Dockerfile.rust` builds the candidate runtime image. The M1
  `Dockerfile.candidate` stays unchanged as the M1 qualification artifact.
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
| **Chosen: Alpine** | `alpine:3.24.1`, pinned by digest: the release the pinned `python:3.11-alpine` digest is built on (`alpine-minirootfs-3.24.1`), with no Python. The v2 apk pins for nginx, busybox, musl, OpenSSL, pcre2 and zlib carry over, so nginx, its modules and `mime.types` are the same packages as v2. |
| Debian bookworm | Changes the nginx version (1.22) and module set. |

- **Build:** a pinned `rust:1.96.1-alpine3.24` stage builds for
  `x86_64-unknown-linux-musl` with the existing lockfile; rusqlite's
  bundled SQLite compiles against musl.
- **Known package differences from v2:**
  - The CA bundle and tzdata come from pinned apk packages
    (`ca-certificates=20261020-r0`, `tzdata=2026f-r0`). In v2 they are
    whatever the Python base layer froze (`20260611-r0`, `2026b-r0`), and
    those versions are no longer in the Alpine repository.
  - The Python base's other libraries (`krb5-libs`, `libgomp`, `libuuid`,
    `libxml2`, which v2 pins only to patch them) are not installed.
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

- **Two entrypoint files, one mechanical difference:**
  - `docker-entrypoint.sh` stays byte-identical, so the v2 image and its
    contract tests, which split the file on exact text, do not change.
  - `docker-entrypoint.rust.sh` is the v2 file after exactly the
    substitutions in the table above, plus `export BT_RUNTIME_ENGINE=rust`
    and the combined role's exit message. `tests/python/test_rust_entrypoint.py`
    derives it from the v2 file and fails on any other difference.
  - `serve --timeout "$worker_timeout"` keeps the entrypoint's whole-second
    watchdog rule for the api and all roles.
- **`HEALTHCHECK`:** a shell-form healthcheck runs
  `bth-candidate healthcheck`, which keeps the per-role rule:
  - the proxy role probes `/bt-api/ping` through nginx;
  - other roles probe `/ping`;
  - hub reader listeners are probed concurrently;
  - a 4 s timeout, and exactly 200.

### 4. Production mode for the candidate inside the image

- **Selection:** a `BT_RUNTIME_ENGINE=rust` mode, distinct from
  `rust-candidate`. The Rust entrypoint exports it, and `bth-hub` sets it for
  each reader.
- **What it accepts:**
  - the reference environment (`DB_PATH`, `BT_CACHE_DIR`,
    `BT_SESSION_KEY_PATH`, ports 8390/8080, `0.0.0.0` for the api role);
  - root modes 700, 750, 2700 and 2750;
  - the reference operator-group file modes.
- **No marker file and no root lock:** ADR-022 allows no new durable root
  entries. The reference takes no data-directory lock either: one container
  owns its directory.
- **One data directory:** `DB_PATH` must be an absolute path to
  `translations.db`, and `BT_CACHE_DIR` (default `/app/data`) and, in
  `reader_session` mode, `BT_SESSION_KEY_PATH` (default
  `/app/data/reader_session_key`) must name the same directory. The image and
  `bth-hub` always configure this layout; the reference would resolve split
  spellings separately, and the candidate refuses them.
- **Flag spellings:** the reference reads `BT_CACHE_OPERATOR_GROUP_ACCESS`
  with `.lower()` in `cache.py` and with `.strip().lower()` in the key
  loaders. A value on which the two readings disagree is refused.
- **Stricter, retained:** the candidate's numeric safety envelope, and
  refusing data roots that are not 0700 (or 2750 with operator-group
  access) when hardening is off. The reference only warns about those roots.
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
- **Root:** `bth-hub` refuses to run as uid 0 (exit 78), like every
  candidate process and in line with ADR-002. `hub_runtime.py` has no such
  check.
- **`init-storage`:** reads only the cache settings, as `init_db()` does.
  Every other configuration error is reported by name when `serve` starts.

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
reproduced exactly through `serve --timeout`: "150.25" gives 120, as in the
reference shell. The hub keeps `_worker_timeout`: "150.25" gives 181.

### 6. Admin ABI completion

- **`bt-admin probe-providers`:** runs the reader's deep provider check
  inside the API container.
- **`bt-admin probe-hub-providers`:** calls `bth-hub --healthcheck-providers`,
  with per-reader isolated environments, concurrent probes and a 120 s cap.
- **Labelling:** with both in place, the Rust image declares ABI `1`.
- **Evidence:** contract tests run both probes against loopback providers.
  The reference corpus does not gain provider cases, because the reference
  probe imports the whole translator module and needs a provider
  environment that the corpus sandbox does not model.

### 7. Smokes and evidence

- **Fixture host:** smoke fixtures move off the runtime image. The
  docker-smoke job builds both images and uses the v2 image only as the
  fixture host (CWA, Kavita, provider and identity-edge stubs,
  `proxy_transport_smoke.py`, `edge_trust_smoke.py`).
- **Role smokes against the Rust image:** new candidate steps run the
  container, hub, Community Applications and admin-ABI smokes, with the
  Python-internal checks replaced. The exact-edge `edge-trust-smoke.sh` and
  the in-container `proxy_transport_smoke.py` drive the v2 API and renderer
  from inside one Python process, so they stay v2-only (the edge script
  refuses another engine). The Rust image keeps the same nginx package, M4
  covers its rendered configuration, and `container-smoke.sh` still runs the
  forwarded-identity edge against the Rust API:
  - hub fail-fast finds the reader supervisor by its listener argument,
    without Python;
  - SQLite and key checks use `bt-admin`.
- **Lifecycle smokes stay on v2:** the operator refuses the Rust engine
  outside a recorded engine switch
  ([ADR-025](ADR-025-rehearsed-engine-switch.md)), whose own smokes cover it.
- **Inventory gate:** `scripts/rust-image-inventory.sh` requires that the
  Rust image has no `python*`, `site-packages`, `*.py`, `*.pyc` or
  `gunicorn` paths. It also checks `/app` (paths, modes and owners) against
  an allowlist, and checks the labels and the nginx version.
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
