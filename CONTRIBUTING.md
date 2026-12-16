# Contributing to Book Translator Hub

Thanks for helping improve the project. Keep changes narrow, explain the user
problem, and include a regression test for behavior changes.

## How changes land

GitHub is the public mirror; releases are cut from the maintainer's private
source repository and its protected `main`. Open an issue or a
[discussion](https://github.com/felixapel/book-translator-hub/discussions)
before a larger change so the approach can be agreed first. Pull requests on
GitHub are welcome: an accepted change is applied to the source repository
with your authorship kept, and then appears on GitHub when the mirror is
synced. The pull request may therefore be closed rather than merged.

## Development setup

1. Fork and clone the repository, then create a short-lived branch.
2. Install Python 3.11, uv, the Node version from `.node-version` and the
   Chromium system dependencies listed in the [development guide](docs/maintainers/development.md).
   Changes under `rust-runtime/` also need rustup; it installs the toolchain
   pinned in `rust-runtime/rust-toolchain.toml`.
3. Run `bash scripts/dev.sh` to bootstrap the checkout and verify it.
   Use `source .venv/bin/activate` before running individual Python tests.

Tests use fakes and do not need an LLM key. Keep real credentials in a private
environment file outside the checkout; never commit `.env`, cookies, book text,
provider keys, or generated deployment state.

## Required checks

Run focused tests while developing, then `bash scripts/dev.sh verify`
before opening a pull request. The shared scripts enforce the same ordered
backend and frontend gates in both forges. To run individual checks use
`python3 -m unittest discover -v -s tests/python -t .`, `npm test` or
`npm run test:e2e`. Refresh locked Node dependencies with `npm ci`.

The online dependency gates also require the following commands.

```bash
python3 -m pip_audit -r requirements/requirements.txt --strict --disable-pip --no-deps
npm audit --audit-level=high
```

Fresh installs run the Rust runtime, and the Python engine is its reference.
Changes that affect API, storage or reader behavior must keep both engines in
parity; run the Rust workspace checks and the parity commands in the
[Rust runtime parity contract](docs/maintainers/rust-runtime-parity.md#local-rust-candidate-workflow),
starting with:

```bash
(cd rust-runtime && cargo fmt --all -- --check)
(cd rust-runtime && cargo clippy --locked --workspace --all-targets -- -D warnings)
(cd rust-runtime && cargo test --locked --workspace)
```

Container or installer changes must also run the applicable smoke commands in
the [release runbook](docs/maintainers/release.md). Live benchmark scripts
require explicit authentication; see the
[development guide](docs/maintainers/development.md).

Dependency updates must change the relevant `requirements/requirements*.in`
file, regenerate
the committed hash lock with `scripts/compile-requirements.sh`, and include the
reviewed diff. Do not hand-edit generated requirement locks.

## Pull requests

- Explain the problem, approach, risk, and verification evidence.
- State the exact tag or commit used for runtime reproductions.
- Add or update tests before changing behavior.
- Keep frontend changes compatible with light, dark, sepia, and black reader
  themes and exercise the real Chromium suite.
- Do not include raw `/metrics`, logs, cookies, paths, book text, or provider
  responses without redacting private data.

For bugs, use the issue template and begin with `./btctl doctor --json` on
managed installs. Questions belong in Discussions; see
[getting help](.github/SUPPORT.md). Security reports belong in the private
channel described in `SECURITY.md`, never a public issue.

