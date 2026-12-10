# Release runbook

Gitea is the source, branch, tag and release authority. GitHub is a public
mirror and publishes the matching GHCR image used by Community Applications.
Release tags are protected, annotated and immutable. Never recreate or move a
published `v*` tag.

## Persistent prerequisites

- Gitea `main` rejects direct and force pushes and requires backend, frontend
  and Docker smoke contexts.
- `v*` tags are protected and restricted to the release operator.
- Gitea automatically deletes merged branches.
- The trusted Docker runner is online; Actions are not manually rerun to hide a
  failing or unavailable gate.
- GitHub `main` and release tags mirror exact Gitea objects.
- The GHCR package is public before anonymous digest verification.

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
The separate [proposed release and maintenance policy](../decisions/ADR-026-rust-release-and-maintenance-policy.md)
specifies the required cutover and tag-gate changes; it is not in force.

The current tag-triggered release workflow intentionally repeats the Python
release gates only. The candidate-only differential, Rust image, engine
switch and CA digest-rollback jobs live in exact-commit `main` CI and remain
required evidence before a candidate can be promoted; merely passing the
tag's Python gates does not qualify Rust. The frozen v2.5.3 rehearsal
baseline is retained until a separate reviewed baseline decision.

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
the stock Unraid host. The installer and releases never build this image, and
this check changes no tag, default or managed install. Run it on a scratch
data directory only. Never point it at an existing installation.

1. **Build from the exact commit:**
   - Export the commit with `git archive <commit>` into an empty directory.
   - Run `docker build -f Dockerfile.rust --build-arg BUILD_REVISION=<commit> -t bt-rust-acceptance:<short-commit> .`
     with a cold builder cache.
   - Record the wall time (limit 1,800 s) and the image ID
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
Cold build wall time:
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
   glossary entry.
2. **Switch** from a clean checkout of the exact candidate commit:
   `btctl switch-engine --env <env> --engine rust --accept-candidate-engine --yes`.
   `btctl doctor` must pass. The reader session must survive, and the earlier
   translation must come from the cache.
3. **Use it:** translate another chapter under Rust.
4. **Roll back** with `btctl rollback-engine --env <env> --yes`. The v2.5.3
   checkout's `btctl doctor` must pass, and both translations must come from
   the cache.
5. **Switch again**, then roll back again.
6. **Clean up** with the v2.5.3 `btctl uninstall`. Remove the
   `<BT_BACKUP_DIR>/engine-switch/` directory and the scratch directories
   only after recording the result.

Record the result in the M6a pull request, without secrets or book content:

```text
Candidate commit and Rust image ID:
v2.5.3 image ID:
Unraid version, topology (split/hub) and profile:
switch / doctor / session kept / cache kept:
rollback / v2.5.3 doctor / Rust-written cache kept:
forward again / second rollback:
Secrets/book content included: no
```

## Reader connector promotion sequence

Keep audit hardening and a new reader compatibility claim independently
releasable. Ship audit corrections in the next patch release after
its normal gates. Introduce any new reader connector as a release candidate only
after unit, Chromium, container and lifecycle gates pass on the exact candidate. Promote
to stable only after the physical reader checklist above is recorded on that exact code;
otherwise issue a new release candidate and retain candidate status.
Do not add Kavita to Community Applications as part of this sequence.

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

Do not publish a project image from Gitea. Dispatch the reviewed GitHub image
workflow only after GitHub contains the exact mirrored tag. Verify the emitted
GHCR digest anonymously and confirm image labels report the same version and
revision.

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

