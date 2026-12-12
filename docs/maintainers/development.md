# Development Guide

This guide details how to work on the `book-translator` codebase.

## Backend Development

The maintained v2 runtime uses Flask on Python 3.11 and Gunicorn 27.
Keep the hash-locked Python runtime patched throughout v2 maintenance and
reassess interpreter support before each release. The v2.5.3 parity harness
uses its own archived requirements, including Gunicorn 22.

Run the loopback WSGI rehearsal with the current runtime lock installed.

```bash
python3 tests/integration/gunicorn_maintenance.py
```

It checks HTTP framing, forwarded scheme, streaming, graceful termination
and replacement of a silent worker. The threaded server requires application
deadlines for individual requests even when worker heartbeats are healthy.

### Local Setup

Use a fresh checkout with Git, Bash, GNU findutils, Python 3.11,
`uv`, the Node version from `.node-version` and Chromium system libraries.
Run the same local gates as the backend and frontend jobs with one command.

```bash
bash scripts/dev.sh
```

`bash scripts/dev.sh bootstrap` creates `.venv`, installs the three
hash-locked Python dependency sets, runs `npm ci` and installs the pinned
Chromium headless shell. Existing Node dependencies in this checkout are
replaced by `npm ci`. Use `BTH_DEV_OFFLINE=1 bash scripts/dev.sh` with
populated uv, npm and Playwright caches. Offline mode skips browser downloads.
A missing cached browser fails the browser tests.

`bash scripts/dev.sh verify` reuses the installed tools. It runs syntax
checks, documentation, translation and hardening tests, the Gunicorn loopback
test, quality checks, branch coverage, frontend checks and Chromium tests.
For local changed-line coverage, set `BT_COVERAGE_BASE` to the exact base
commit SHA. The full-suite floor is 80.5% and changed executable lines need
80% coverage. CI also runs live dependency audits, secret scanning and
independent Rust and container jobs. The local command does not start Docker.

For individual backend commands activate the same environment.

```bash
source .venv/bin/activate
BT_AUTH_MODE=token BT_API_TOKEN=local-development-only python3 server.py
```

### Running Tests

The backend test suite is self-contained — it mocks the LLM and the database
file, so it needs no running server, no API key, and no network access:
```bash
.venv/bin/python3 -m tests.python.test_translation
.venv/bin/python3 -m tests.python.test_hardening
.venv/bin/python3 -m coverage erase
.venv/bin/python3 -m coverage run --branch --source=. \
  --omit='.venv/*,tests/*,tools/*' -m unittest discover -v -s tests/python -t .
.venv/bin/python3 -m coverage report --precision=1 --show-missing --fail-under=80.5
.venv/bin/python3 scripts/check_coverage.py
```

Always also check syntax/compile before committing:
```bash
git ls-files -z -- '*.py' | xargs -0 -r python3 -m py_compile
git ls-files -z -- btctl '*.sh' | xargs -0 -r -n 1 bash -n
```

The installer contract is self-contained and uses disposable Git repositories;
it never contacts Docker or a live CWA instance:

```bash
python3 -m unittest -v \
  tests.python.test_btctl tests.python.test_btctl_container \
  tests.python.test_btctl_compose tests.python.test_btctl_unraid \
  tests.python.test_btctl_auth tests.python.test_btctl_lifecycle \
  tests.python.test_btctl_hub tests.python.test_btctl_engine \
  tests.python.test_btctl_reconfigure \
  tests.python.test_docs_contract
```

Use `./btctl plan --env /absolute/path/install.env --json` to inspect a clean
checkout. `btctl.py` is the internal Python entry point; operator documentation
and integration tests must use the public `./btctl` dispatcher. Its stock-Unraid
fallback may build temporary helper images and warm Docker cache, but `plan`
must not change deployment files, state, CWA, or running containers.

The real-Docker regression for a host with no Python is:

```bash
./scripts/btctl-bootstrap-smoke.sh "btctl-bootstrap-$(git rev-parse --short=12 HEAD)"
```

It runs the public dispatcher in a clean checkout, removes Python and Git from
the simulated host image, verifies that `plan --json` reports the exact commit,
and exercises Unraid install, doctor, and uninstall through the same fallback.

The rate-limit probe and benchmark modules hit a **live** API
(`BENCHMARK_URL`, default `http://127.0.0.1:8390`). Start the server with the
token-mode command above before running them. The rate-limit probe requires a
fresh limiter window and valid authentication.
It sends same-language requests, so it exercises authentication and admission
without calling the configured translation provider. Its default 310 probes
cover the default limit of 300; raise `--requests` if your deployment uses a
higher `BT_RATE_LIMIT_PER_MINUTE`:

```bash
BT_API_TOKEN='<token>' python3 -m tools.probes.rate_limit \
  --url http://127.0.0.1:8390 --requests 130 --timeout 5
```

For a managed native-reader proxy, first exchange valid native proof through
the exact `POST /bt-api/session` route. Pass the issued plugin cookie and the
same User-Agent through environment variables rather than the command line, and
run the probe from the same client address that performed the exchange. The
cookie expires in at most five minutes:

```bash
BT_RATE_LIMIT_TEST_COOKIE='__Host-bt-session=<opaque-value>' \
BT_RATE_LIMIT_TEST_USER_AGENT='Mozilla/5.0 ... exact browser value' \
  python3 -m tools.probes.rate_limit \
  --url https://books.example.test/bt-api
```

It exits nonzero on connection/authentication errors, unexpected statuses, or
if it does not observe both an admitted request and a `429` response. The probe
ignores inherited `HTTP_PROXY`/`HTTPS_PROXY` settings, refuses redirects and URL
credentials, streams no response body, and closes each response immediately so
the plugin cookie stays bound to the explicitly selected origin.

The two benchmark scripts enforce the same boundary and also fail on redirects,
non-2xx responses, or invalid JSON. Use one authentication mechanism only:

```bash
BT_API_TOKEN='<token>' python3 -m tools.benchmarks.benchmark \
  --url http://127.0.0.1:8390
BT_BENCHMARK_COOKIE='__Host-bt-session=<opaque-value>' \
BT_BENCHMARK_USER_AGENT='Mozilla/5.0 ... exact browser value' \
  python3 -m tools.benchmarks.benchmark_realistic \
  --url https://books.example.test/bt-api
```

Do not paste credentials into a URL or publish benchmark output containing
private endpoint names. A mismatched User-Agent, address or origin intentionally
fails closed; perform a new native-proof exchange rather than weakening the
binding.

## Frontend Development

The synthetic reader matrix covers the page-turn and three-mode scenarios tracked
in [Gitea #13](http://192.168.0.122:3010/felix/book-translator-hub/issues/13).
Run `npm run test:e2e -- reader-matrix.spec.js` for both CWA and Kavita.
The fixture uses two CSS scroll snap points. Chromium's PageDown and
PageUp keys move the viewport in original, bilingual and translated mode.
After each turn and mode change, the suite checks both paragraphs for
the expected text, translation and feedback node counts, including the
offscreen page. A second mode cycle checks cache reuse without another
provider request. The suite also exercises one session renewal, offline
chapter replacement with storage denied, and canceling or confirming a
partial export. The storage test revokes access
after authentication. Kavita still needs a working identity exchange.

The [layout tests](../../tests/e2e/visibility.spec.js) count full scans on
stable 250- and 1,000-paragraph fixtures. Timings are diagnostic only.
The [accessibility tests](../../tests/e2e/accessibility.spec.js) measure rendered
text contrast, focus, reduced motion and CSS zoom. These fixtures simulate host
events. Stock reader navigation, browser-native zoom and assistive technology
remain part of manual release qualification.

The production frontend consists of `static/loader.js`,
`static/translator.js`, and `static/translator.css`. `overlay/read.html` is a
legacy CWA development fixture, not a production integration. CI reads the
exact supported LTS release from `.node-version`; use the same version locally.

### Syntax Validation & Tests

```bash
node -c static/translator.js   # syntax check
npm ci                         # exact package-lock.json dependency tree
npm test                       # runs tests/frontend/test_frontend.js
npx playwright install --with-deps --only-shell chromium
npm run test:e2e               # real Chromium: loader, DOM, network, a11y, consent
```

The browser suite starts localhost-only CWA and Kavita reader fixtures,
intercepts only their translation/session boundaries, and fails on browser
console errors, warnings, page exceptions, or failed requests. It covers the
CWA iframe and exact Kavita EPUB route/`.book-content` adapter, including SPA
teardown on unsupported routes. To reuse a compatible local Chromium instead
of Playwright's managed headless shell, set
`PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH=/absolute/path/to/chromium`.

The required Docker gate also runs `./scripts/edge-trust-smoke.sh <image>`.
It uses the shipped nginx and real API instances with disposable CWA/Kavita
account fixtures and an offline provider. Raw socket cases preserve duplicate
XFF fields and bind trusted/untrusted loopback peers. A separate Chromium flow
uses a controlled immediate edge and real native exchange/translation routes
for strong-session, navigation and fresh-session evidence. Install the same
locked npm dependencies and Chromium before running it. Its test-only reader
DOM is separate from physical stock-reader acceptance.
The disposable Gitea Docker VM must have Chromium OS libraries provisioned;
without noninteractive sudo, its job downloads only the locked headless browser.
The required browser launch fails if those libraries are missing. Containerized
frontend jobs retain dependency installation; Docker jobs also install those
dependencies when running as root or with existing noninteractive sudo.

## Docker runner eligibility

GitHub CI uses GitHub-hosted Linux. On Gitea, bind ordinary jobs to sandboxed
`ubuntu-latest` workers without a Docker socket. Register `bt-pr-docker-ephemeral`
for CI and `bt-tag-docker-ephemeral` for preflight-approved tags. Each worker
gets one fresh VM and its own daemon, with no shared writable caches, host
mounts, management credentials, cloud metadata or access to private services.
Allow only the required forge, registry and dependency endpoints. Remove the VM
and its disks outside the job after success, failure, cancellation or timeout.

Labels do not authorize a workflow. Before enabling PRs, remove repository
eligibility for every shared or privileged runner at all registration scopes.
Enforce read-only repository tokens and no secrets at the forge even when a
workflow requests more. Protect release-only workers from PR selection or
keep them equally isolated. Test a disposable PR with an ineligible label,
verify it never starts, then verify the approved label completes all smoke
checks and a failed job leaves no reusable worker. Keep the Docker context
required on protected branches. An unavailable worker must block the gate.

## Updating Dependency Locks

`requirements/requirements.in` records runtime intent.
`requirements/requirements.txt` is the reviewed production lock; every direct
and transitive dependency is version-pinned and hashed. The auditor, quality tools and
lock compiler have independent locks in the same directory so CI does not resolve
mutable tooling at runtime.

Use the approved compiler to regenerate all four locks.

```bash
python3.11 -m venv /tmp/cwa-lock-tools
/tmp/cwa-lock-tools/bin/python -m pip install \
  --require-hashes --only-binary=:all: \
  -r requirements/requirements-compile.txt
LOCK_PYTHON=/tmp/cwa-lock-tools/bin/python \
  ./scripts/compile-requirements.sh
git diff -- requirements/
```

Review every version and hash change, run the complete test/container gate, and
commit the `.in` file and its generated lock together. To run dependency audits
locally, install `requirements/requirements-audit.txt` with the same two pip
safety flags and then run `./scripts/audit-deps.sh`.

### Manual Testing

The automated Chromium gate covers loader isolation, both reader adapters,
translation rendering, cloud-fallback consent, authentication replay and the
control accessibility tree. Real CWA/EPUB.js and Kavita/Angular compatibility
still require the pinned applications.

After any change to `getTranslatableElements`, paragraph detection, or
rendering, manually verify in a browser: open an EPUB in CWA, cycle
Original → Bilingual → Translated, change chapters/pages, and check Light /
Dark / Sepia themes (translation styling is injected into the reader
`<iframe>` — see `ensureIframeStyles` in `translator.js`).

For Kavita, use an exact supported stock version through the managed HTTPS
origin. `0.9.0.2` and `0.9.1.4` are separate contracts: split smoke retains
`0.9.0.2` by default, while hub smoke exercises `0.9.1.4` native-account
coverage. The latter requires a positive `id` and matching `kavitaVersion` in
the isolated fixture; it is not live browser or OIDC verification. Open the
exact `/library/.../series/.../book/...` EPUB route, exercise translation and
chapter navigation, then navigate to manga, PDF and library pages and confirm
the toolbar and observers are removed. Test native login and, for OIDC, perform
the version-specific browser check before treating it as supported. Do not use
private book text in evidence.


## Secret scanning

Run `sh scripts/scan-secrets.sh` in a full Linux amd64 checkout. Both forges
fetch complete history for this gate. The script checks the scanner digest,
requires a synthetic positive control and scans additions on all local refs,
including first-parent merge diffs. Inline skip comments are ignored.
Gitleaks counts commits with added text. Compare its total with the distinct
commits with positive additions in
`git log --all --full-history --diff-merges=first-parent --root --numstat`.
Empty commits, deletions and binary-only changes have no text additions.

Keep results redacted. Review the introducing diff privately. Only an exact
commit, path, detector and line fingerprint of a verified false positive may
be added to `.gitleaksignore`. Require independent review for changes to
the scanner, exceptions and workflow. Treat any genuine credential as exposed
and arrange revocation and replacement with its owner before remediation.

### Feedback key compatibility

Both engines store a scoped SHA-256 digest of each normalized feedback key.
Database startup converts legacy keys under the migration transaction. A
rollback writer can recreate a printable key and temporarily duplicate a vote.
The next upgraded startup merges it by latest update time, preserving the
earliest creation time. Migration does not scrub old backups, free pages or
WAL files. Follow the normal retention policy for those artifacts.

### Static checks and regression thresholds

With the locked Python tools on PATH and Node dependencies installed, run
`python3 scripts/check_quality.py`, `npm run lint` and `npm run typecheck`.
Ruff checks Python errors, closure captures, broad exceptions and subprocess
results. ShellCheck gates warnings and errors. The reviewed legacy baseline
keys each finding by file, rule, source line and message. Remove entries when
fixing old debt and review baseline changes independently. The JavaScript
gate covers both reader scripts and test harnesses. Strict Pyright checks
numeric configuration and feedback validation.

Branch-aware coverage must reach 80.5% overall and meet the floors in
`scripts/check_coverage.py`. Pull requests additionally require 80% of
new executable Python lines. To reproduce the PR gate, supply the full
base commit in `BT_COVERAGE_BASE` and keep both Git histories available.
