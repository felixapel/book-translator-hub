"""Static contracts preventing required CI gates from degrading to skipped."""
import json
import os
import re
import shlex
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
GITHUB_CI = ROOT / ".github" / "workflows" / "ci.yml"
GITEA_CI = ROOT / ".gitea" / "workflows" / "ci.yml"
RELEASE = ROOT / ".gitea" / "workflows" / "release.yml"
PUBLISH_IMAGE = ROOT / ".github" / "workflows" / "publish-image.yml"
DOCKER_NAMES = ROOT / "scripts" / "ci-docker-names.sh"
HUB_LIFECYCLE_SMOKE = ROOT / "scripts" / "hub-btctl-lifecycle-smoke.sh"
FRONTEND_WORKFLOWS = (
    GITHUB_CI,
    GITEA_CI,
    ROOT / ".gitea" / "workflows" / "release.yml",
)
BACKEND_WORKFLOWS = (GITHUB_CI, GITEA_CI, RELEASE)
PY_COMPILE_COMMAND = (
    "git ls-files -z -- '*.py' | xargs -0 -r python3 -m py_compile"
)
BACKEND_DISCOVERY_COMMAND = (
    "python3 -m coverage run --branch --source=. "
    "--omit='.venv/*,tests/*,tools/*' -m unittest discover -v -s tests/python -t ."
)
COVERAGE_COMMAND = (
    "python3 -m coverage report --precision=1 --show-missing "
    "--fail-under=\"$BT_COVERAGE_FAIL_UNDER\""
)
# Conditional-execution keys, including quoted ("if": false) spellings a
# substring scan would miss. timeout-minutes stays legal in CI jobs, so it
# is only forbidden in the release workflow (see test_release_contract).
CONDITIONAL_KEY_RE = re.compile(
    r'^\s*["\']?(?:if|continue-on-error)["\']?\s*:', re.MULTILINE)


def _job_block(source: str, name: str) -> str:
    block = source.split(f'\n  {name}:\n', 1)[1]
    return re.split(r'(?m)^  [a-z][a-z-]*:\s*$', block, maxsplit=1)[0]


def _normalized_job_block(block: str) -> str:
    # The release workflow differs from CI only by its `needs` (the trusted
    # preflight), the absence of a job timeout, and surrounding prose
    # comments; drop those lines before comparing the executable gate lines.
    # Job ordering is asserted separately.
    lines = [
        line for line in block.splitlines()
        if line.strip()
        and not line.strip().startswith('#')
        and not re.match(r'\s*(?:needs: .+|timeout-minutes:\s*\d+)\s*$', line)
    ]
    return "\n".join(lines)


class CIContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.workflow = GITHUB_CI.read_text()

    def test_shared_local_and_forge_gates_are_fail_fast_and_ordered(self):
        required = {
            "backend": [
                PY_COMPILE_COMMAND, "git ls-files -z -- btctl '*.sh' | xargs -0 -r -n 1 bash -n",
                "python3 -m tests.python.test_translation", "python3 -m tests.python.test_hardening",
                "python3 tests/integration/gunicorn_maintenance.py", "python3 scripts/check_docs.py",
                "python3 scripts/check_quality.py", "python3 -m coverage erase",
                BACKEND_DISCOVERY_COMMAND, COVERAGE_COMMAND, "python3 scripts/check_coverage.py",
            ],
            "frontend": ["node -c static/translator.js", "node -c static/loader.js",
                         "npm run lint", "npm run typecheck", "npm test"],
        }
        dev = (ROOT / "scripts/dev.sh").read_text()
        self.assertIn("set -euo pipefail", dev)
        self.assertIn("--require-hashes --only-binary=:all:", dev)
        self.assertIn("npm ci", dev)
        self.assertIn("npm run test:e2e", dev)
        for job, commands in required.items():
            shared = f"scripts/ci-{job}.sh"
            lines = (ROOT / shared).read_text().splitlines()
            self.assertEqual([line for line in lines if line and not line.startswith("#")],
                             ["set -euo pipefail", *commands])
            self.assertIn(f"bash {shared}", dev)
            for workflow in BACKEND_WORKFLOWS:
                block = _job_block(workflow.read_text(), job)
                self.assertEqual(block.splitlines().count(f"      - run: bash {shared}"), 1)
                self.assertNotRegex(block, CONDITIONAL_KEY_RE)
                self.assertNotIn("continue-on-error", block)
                if job == "backend":
                    self.assertLess(block.index("requirements-quality.txt"), block.index(shared))
                    self.assertIn("BT_COVERAGE_BASE: ${{ github.event.pull_request.base.sha }}", block)
                else:
                    self.assertLess(block.index("npm audit --audit-level=high"), block.index(shared))
                    self.assertLess(block.index(shared), block.index("npm run test:e2e"))

    def test_no_unused_imports_grandfathered(self):
        baseline = json.loads((ROOT / "scripts/quality-baseline.json").read_text())
        self.assertFalse([key for key in baseline if key.endswith(":F401")])

    def test_quality_gates_cover_maintenance_and_release(self):
        for workflow in (GITHUB_CI, GITEA_CI, RELEASE):
            source = workflow.read_text()
            for step in ("bash scripts/ci-backend.sh", "bash scripts/ci-frontend.sh",
                         "requirements/requirements-quality.txt"):
                self.assertIn(step, source, f"{workflow.name} lacks {step}")
            self.assertNotIn("continue-on-error: true", source)
            self.assertRegex(source, r'BT_COVERAGE_FAIL_UNDER: "8[0-9](?:\.[0-9])?"')

    def test_suite_database_stays_outside_the_checkout(self):
        # Discovery must import tests.python as a package so its __init__
        # redirects DB_PATH; top-level discovery wrote translations.db here.
        import cache

        database = Path(cache.DB_PATH).resolve()
        self.assertFalse(database.is_relative_to(ROOT), database)

    def test_every_backend_job_enforces_the_coverage_floor(self):
        for workflow in BACKEND_WORKFLOWS:
            with self.subTest(workflow=workflow):
                block = _job_block(workflow.read_text(), "backend")
                self.assertIn('BT_COVERAGE_FAIL_UNDER: "80.5"', block)
                self.assertIn("bash scripts/ci-backend.sh", block)

    def test_node_install_and_audit_include_locked_dev_tree(self):
        for workflow in FRONTEND_WORKFLOWS:
            with self.subTest(workflow=workflow):
                source = workflow.read_text()
                self.assertRegex(source, r"(?m)^\s*- run: npm ci\s*$")
                self.assertNotRegex(source, r"(?m)^\s*- run: npm install\s*$")
                self.assertRegex(source, r"(?m)^\s*- run: npm audit --audit-level=high\s*$")
                self.assertNotIn("npm audit --omit=dev", source)

    def test_rust_lockfile_is_audited_by_a_pinned_auditor(self):
        for workflow in (GITHUB_CI, GITEA_CI):
            source = workflow.read_text()
            with self.subTest(workflow=workflow.name):
                job = source.split("\n  rust-audit:\n", 1)[1].split("\n  frontend:", 1)[0]
                self.assertRegex(
                    job, r"(?m)^\s*run: cargo install --locked cargo-audit --version 0\.23\.0\s*$")
                self.assertRegex(
                    job, r"(?m)^\s*working-directory: rust-runtime\n"
                    r"\s*run: cargo audit --deny yanked\s*$")
                self.assertIn(
                    "image: rust:1.96.1-bookworm@sha256:"
                    "a339861ae23e9abb272cea45dfafde21760d2ce6577a70f8a926153677902663", job)
                self.assertIn("persist-credentials: false", job)
                for weakening in ("continue-on-error", "--ignore"):
                    self.assertNotIn(weakening, job)
                self.assertNotRegex(job, CONDITIONAL_KEY_RE)
        # An audit config could ignore advisories outside the workflow.
        for config in (".cargo/audit.toml", "rust-runtime/.cargo/audit.toml",
                       "audit.toml", "rust-runtime/audit.toml"):
            self.assertFalse((ROOT / config).exists(), config)

    def test_frontend_browser_gate_is_required(self):
        for workflow in FRONTEND_WORKFLOWS:
            source = workflow.read_text()
            self.assertRegex(
                source,
                r"(?m)^\s*- run: npx playwright install --with-deps --only-shell chromium\s*$",
            )
            self.assertRegex(source, r"(?m)^\s*- run: npm run test:e2e\s*$")
            self.assertNotIn("PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD", source)

    def test_docker_gate_cannot_report_success_when_docker_is_missing(self):
        workflows = {
            GITHUB_CI: "ubuntu-latest",
            GITEA_CI: "bt-pr-docker-ephemeral",
        }
        for path, runner in workflows.items():
            workflow = path.read_text()
            self.assertNotIn("Detect Docker", workflow)
            self.assertNotIn("docker.outputs.available", workflow)
            self.assertNotIn("skipping docker-smoke", workflow)
            self.assertRegex(
                workflow,
                rf"(?m)^  docker-smoke:\n    needs: reference-parity\n    runs-on: {runner}$",
            )
            self.assertRegex(workflow, r"(?m)^\s*run: docker version\s*$")
            self.assertRegex(workflow, r"(?m)^\s*docker build ")

    def test_frozen_reference_and_rust_candidate_jobs_keep_required_gates(self):
        expected_blocks = {
            'reference-parity': (
                'python:3.11.15-slim-bookworm@sha256:d29f48a31a8b408ed19272ca1e7b10ebae13b240a27e862d3d4217c528e2e0c3',
                'fetch-depth: 0', 'persist-credentials: false',
                'PYTHON: /usr/local/bin/python3.11', 'run: sh scripts/ci-reference-parity.sh',
            ),
            'rust-candidate': (
                'rust:1.96.1-bookworm@sha256:a339861ae23e9abb272cea45dfafde21760d2ce6577a70f8a926153677902663',
                'fetch-depth: 0', 'persist-credentials: false',
                'cargo fmt --all -- --check', 'cargo clippy --locked --workspace --all-targets -- -D warnings',
                'cargo test --locked --workspace', 'cargo build --release --locked --workspace',
                'cargo build --locked --example m2_roundtrip',
                'run: sh scripts/ci-rust-candidate-smoke.sh',
                'run: sh scripts/ci-reference-parity.sh --m2-roundtrip rust-runtime/target/debug/examples/m2_roundtrip',
            ),
            'rust-audit': (
                'rust:1.96.1-bookworm@sha256:a339861ae23e9abb272cea45dfafde21760d2ce6577a70f8a926153677902663',
                'persist-credentials: false',
                'run: cargo install --locked cargo-audit --version 0.23.0',
                'run: cargo audit --deny yanked',
            ),
        }
        release_source = RELEASE.read_text()
        for name, tokens in expected_blocks.items():
            blocks = []
            for workflow in (GITHUB_CI, GITEA_CI):
                with self.subTest(workflow=workflow, job=name):
                    block = _job_block(workflow.read_text(), name)
                    positions = [block.index(token) for token in tokens]
                    self.assertEqual(positions, sorted(positions))
                    self.assertNotIn('continue-on-error', block)
                    self.assertNotRegex(block, CONDITIONAL_KEY_RE)
                    blocks.append(block)
            self.assertEqual(blocks[0], blocks[1])
            # The tag workflow must pin the same gates (digests, checkout
            # hardening, ordered commands); only `needs` (the trusted preflight,
            # plus reference-parity for the Rust jobs, pinned exactly in
            # test_release_contract) and the missing job timeout may differ.
            with self.subTest(workflow=RELEASE, job=name):
                block = _job_block(release_source, name)
                positions = [block.index(token) for token in tokens]
                self.assertEqual(positions, sorted(positions))
                self.assertRegex(block, r'(?m)^\s*needs: (?:preflight|\[preflight, reference-parity\])\s*$')
                self.assertNotIn('continue-on-error', block)
                self.assertNotRegex(block, CONDITIONAL_KEY_RE)
                self.assertEqual(
                    _normalized_job_block(block),
                    _normalized_job_block(blocks[0]),
                )

    def test_heavy_jobs_wait_for_reference_parity(self):
        # Rust builds and docker-smoke starve the shared Unraid host; the
        # timing-sensitive parity run must never share it with them, in CI
        # or at tag time.
        expected = {GITHUB_CI: 'reference-parity', GITEA_CI: 'reference-parity',
                    RELEASE: '[preflight, reference-parity]'}
        for workflow, needs in expected.items():
            source = workflow.read_text()
            for job in ('rust-candidate', 'rust-audit', 'docker-smoke'):
                with self.subTest(workflow=workflow, job=job):
                    self.assertRegex(_job_block(source, job),
                                     rf'(?m)^    needs: {re.escape(needs)}$')
            if workflow is RELEASE:
                continue
            # The equivalence check ignores `needs`, so pin that no other CI
            # job gained an ordering dependency.
            for job in ('backend', 'frontend', 'reference-parity', 'secret-scan'):
                with self.subTest(workflow=workflow, job=job):
                    self.assertNotRegex(_job_block(source, job), r'(?m)^    needs:')

    def test_candidate_smoke_stages_referenced_fixture_files(self):
        import ast

        script = (ROOT / 'scripts' / 'ci-rust-candidate-smoke.sh').read_text()
        installed_tools = set(re.findall(r'tools/parity/[a-z0-9_]+\.py', script))
        staged_fixtures = set(re.findall(r'tests/parity/fixtures/(reference-[a-z0-9-]+\.json)', script))
        self.assertIn('tools/parity/source.py', installed_tools)
        for tool in installed_tools:
            with self.subTest(tool=tool):
                referenced = set(re.findall(r'reference-[a-z0-9-]+\.json', (ROOT / tool).read_text()))
                self.assertLessEqual(referenced, staged_fixtures)
                # Detect future unstaged tools.parity imports, including
                # those inside functions reached only during a replay.
                for node in ast.walk(ast.parse((ROOT / tool).read_text())):
                    if isinstance(node, ast.ImportFrom) and node.module:
                        if node.module == 'tools.parity':
                            for alias in node.names:
                                self.assertIn(f'tools/parity/{alias.name}.py', installed_tools)
                        elif node.module.startswith('tools.parity.'):
                            path = node.module.replace('.', '/') + '.py'
                            self.assertIn(path, installed_tools)
                    elif isinstance(node, ast.Import):
                        for alias in node.names:
                            if alias.name.startswith('tools.parity.'):
                                self.assertIn(alias.name.replace('.', '/') + '.py', installed_tools)
        for name in staged_fixtures:
            self.assertTrue((ROOT / 'tests/parity/fixtures' / name).is_file())
        self.assertIn('hub_binary="$(dirname "$binary")/bth-hub"', script)
        self.assertIn('test -x "$hub_binary"', script)

    def test_reference_script_trusts_only_its_checkout_for_root_container_jobs(self):
        script = (ROOT / 'scripts' / 'ci-reference-parity.sh').read_text()
        trust = (
            'GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=safe.directory GIT_CONFIG_VALUE_0="$(pwd -P)"\n'
            'export GIT_CONFIG_COUNT GIT_CONFIG_KEY_0 GIT_CONFIG_VALUE_0\n'
        )
        self.assertIn(trust, script)
        self.assertLess(script.index(trust), script.index('git cat-file'))
        self.assertNotIn('git config --global', script)

    def test_reference_script_uses_only_tool_cache_pythons_that_start(self):
        script = (ROOT / 'scripts' / 'ci-reference-parity.sh').read_text()
        self.assertIn(
            'if [ -x "$candidate" ] && "$candidate" -c \'\' 2>/dev/null; then\n',
            script,
        )

    def test_reference_script_keeps_hub_and_network_projection_gates(self):
        script = (ROOT / 'scripts' / 'ci-reference-parity.sh').read_text()
        for module in ('m5_networks', 'm5_hub'):
            self.assertIn(f'"$python_bin" -B -m tools.parity.{module} --check', script)

    def test_reference_script_invokes_m45_protocol_and_admin_gates(self):
        script = (ROOT / 'scripts' / 'ci-reference-parity.sh').read_text()
        for invocation in (
            '-m unittest -v tests.parity.test_m45_protocol',
            '-m tools.parity.m45_admin --check',
            '-m tools.parity.m45_admin --candidate bt_admin.py',
        ):
            with self.subTest(invocation=invocation):
                self.assertIn(invocation, script)

    def test_both_ci_workflows_run_m6a_smoke_gates(self):
        gates = (
            './scripts/rust-image-inventory.sh',
            './scripts/rust-browser-smoke.sh "$SMOKE_IMAGE-rust" "$SMOKE_PREFIX-rs-browser"',
            './scripts/engine-switch-smoke.sh',
            './scripts/hub-engine-switch-smoke.sh',
            './scripts/ca-digest-rollback-smoke.sh',
        )
        for workflow in (GITHUB_CI, GITEA_CI):
            source = workflow.read_text()
            for gate in gates:
                with self.subTest(workflow=workflow, gate=gate):
                    self.assertIn(gate, source)

    def test_rust_image_build_inventory_and_role_smokes_stay_ordered(self):
        steps = (
            'docker build -f Dockerfile.rust --build-arg "BUILD_REVISION=$GITHUB_SHA" -t "$SMOKE_IMAGE-rust" .',
            './scripts/rust-image-inventory.sh "$SMOKE_IMAGE-rust"',
            'FIXTURE_IMAGE="$SMOKE_IMAGE" ./scripts/container-smoke.sh "$SMOKE_IMAGE-rust" "$SMOKE_PREFIX-rs"',
            'FIXTURE_IMAGE="$SMOKE_IMAGE" ./scripts/ca-container-smoke.sh "$SMOKE_IMAGE-rust" "$SMOKE_PREFIX-rs-ca"',
            'FIXTURE_IMAGE="$SMOKE_IMAGE" ./scripts/hub-container-smoke.sh "$SMOKE_IMAGE-rust" "$SMOKE_PREFIX-rs-hub"',
            'FIXTURE_IMAGE="$SMOKE_IMAGE" ./scripts/rust-browser-smoke.sh "$SMOKE_IMAGE-rust" "$SMOKE_PREFIX-rs-browser"',
            'FIXTURE_IMAGE="$SMOKE_IMAGE" ./scripts/admin-abi-smoke.sh "$SMOKE_IMAGE-rust" "$SMOKE_PREFIX-rs-abi"',
        )
        for workflow in (GITHUB_CI, GITEA_CI):
            job = workflow.read_text().split('\n  docker-smoke:\n', 1)[1]
            positions = [job.index(f'\n          {step}\n') for step in steps]
            self.assertEqual(positions, sorted(positions))

    def test_docker_smoke_runs_the_differential_gate_on_the_pinned_reference(self):
        step_name = (
            "Run the Python-vs-Rust differential check on the pinned "
            "reference interpreter"
        )
        header = f"      - name: {step_name}\n"
        blocks = []
        for workflow in (GITHUB_CI, GITEA_CI):
            with self.subTest(workflow=workflow.name):
                source = workflow.read_text()
                job = source.split("\n  docker-smoke:\n", 1)[1]
                self.assertEqual(job.count(header), 1)
                # Source-level gate: after the daemon check, before smokes.
                self.assertLess(
                    job.index("      - name: Verify Docker daemon\n"),
                    job.index(header),
                )
                self.assertLess(
                    job.index(header),
                    job.index("      - name: Build and verify disposable image\n"),
                )
                block = header + job.split(header, 1)[1].split("\n      - ", 1)[0]
                blocks.append(block)
                for token in (
                    "rust:1.96.1-bookworm@sha256:"
                    "a339861ae23e9abb272cea45dfafde21760d2ce6577a70f8a926153677902663",
                    "python:3.11.15-slim-bookworm@sha256:"
                    "d29f48a31a8b408ed19272ca1e7b10ebae13b240a27e862d3d4217c528e2e0c3",
                    "cargo build --locked --example differential",
                    # The frozen reference lock, hash-pinned (no root lock exists).
                    "--require-hashes --only-binary=:all: -r /work/requirements/requirements.txt",
                    "BT_DIFFERENTIAL_BINARY=",
                    "BT_REQUIRE_DIFFERENTIAL=1",
                    "--network none",
                    "-m unittest -v tests.parity.test_differential",
                    "-v \"$differential_tmp/workspace:/work:ro\"",
                    "trap 'rm -rf -- \"$differential_tmp\"' EXIT",
                ):
                    self.assertIn(token, block)
                # Both Python runs use the pinned image; the offline test
                # run is the only --network none invocation.
                self.assertEqual(
                    block.count("python:3.11.15-slim-bookworm@sha256:"), 2)
                self.assertEqual(block.count("--network none"), 1)
                self.assertNotIn("continue-on-error", block)
                self.assertNotRegex(block, CONDITIONAL_KEY_RE)
        # Both providers run the identical gate.
        self.assertEqual(blocks[0], blocks[1])

    def test_native_rust_browser_smoke_is_rust_only_and_pins_the_reader_session(self):
        # ADR-026 §2 minimum: Chromium over the Rust image's retained proxy,
        # reader-session POST /bt-api/session, HttpOnly __Host-bt-session
        # absent from document.cookie, fresh cookie after the proof clears.
        script = ROOT / "scripts" / "rust-browser-smoke.sh"
        driver = ROOT / "tests" / "integration" / "rust_browser_smoke.cjs"
        fixture = ROOT / "tests" / "integration" / "rust_browser_fixture.py"
        for path in (script, driver, fixture):
            self.assertTrue(path.is_file(), path)
        script_text = script.read_text()
        for token in (
            'io.book-translator.engine',
            "rust browser smoke requires the rust engine",
            "exit 64",
            "FIXTURE_IMAGE must name a Python fixture image for the rust engine",
            "rust_browser_smoke.cjs",
            "BT_AUTH_MODE=reader_session",
            "BT_BROWSER_AUTH_MODE=reader_session",
            "BT_TRUSTED_PROXY_HOST",
            "--cap-drop ALL",
            "--read-only",
            "no-new-privileges:true",
            '-p "127.0.0.1::8443"',
            "docker port",
            "for tool in python3 openssl curl docker node",
        ):
            self.assertIn(token, script_text)
        # curl output is captured before grepping: `curl | grep -q` under
        # pipefail can SIGPIPE-fail a healthy response.
        self.assertNotRegex(script_text, r"curl[^\n]*\|\s*grep")
        # The API/proxy roles must launch the Rust image's own entrypoint:
        # only the fixture and TLS-edge runs may override --entrypoint.
        # Parse each `docker run` argv as a whole so flag ordering (e.g.
        # `--entrypoint … --name …`) cannot evade the assertion.
        logical_lines = []
        pending = ""
        for raw_line in script_text.splitlines():
            if raw_line.rstrip().endswith("\\"):
                pending += raw_line.rstrip()[:-1] + " "
            else:
                logical_lines.append(pending + raw_line)
                pending = ""
        if pending:
            logical_lines.append(pending)
        runs = [
            shlex.split(line) for line in logical_lines
            if line.strip().startswith("docker run")
        ]
        self.assertTrue(runs)
        for container in ("API_CONTAINER", "PROXY_CONTAINER"):
            named = [
                argv for argv in runs
                if "--name" in argv
                and argv[argv.index("--name") + 1] == f"${container}"
            ]
            self.assertEqual(len(named), 1, container)
            self.assertNotIn("--entrypoint", named[0], container)
            self.assertFalse(
                any(arg.startswith("--entrypoint=") for arg in named[0]),
                container,
            )
        for argv in runs:
            self.assertIn("--name", argv)
            owner = argv[argv.index("--name") + 1]
            if owner not in ("$CWA_CONTAINER", "$EDGE_CONTAINER"):
                self.assertNotIn("--entrypoint", argv, owner)
                self.assertFalse(
                    any(arg.startswith("--entrypoint=") for arg in argv), owner)
        driver_text = driver.read_text()
        for token in (
            "__Host-bt-session",
            "httpOnly",
            "document.cookie",
            "clearCookies",
            "/bt-api/session",
            "ignoreHTTPSErrors",
            "without native proof",
            "forged native",
        ):
            self.assertIn(token, driver_text)
        # The browser driver must never launch the Python fixture entrypoint
        # the edge-trust driver uses; the Rust image runs its own entrypoint.
        self.assertNotIn("edge_trust_smoke.py", driver_text)
        self.assertNotIn("--entrypoint", driver_text)
        command = (
            'FIXTURE_IMAGE="$SMOKE_IMAGE" ./scripts/rust-browser-smoke.sh '
            '"$SMOKE_IMAGE-rust" "$SMOKE_PREFIX-rs-browser"'
        )
        for workflow in (GITHUB_CI, GITEA_CI, RELEASE):
            with self.subTest(workflow=workflow):
                self.assertIn(command, workflow.read_text())
        self.assertNotIn("edge-trust-smoke.sh \"$SMOKE_IMAGE-rust\"", GITHUB_CI.read_text())

    def test_docker_smoke_exercises_the_built_proxy_path(self):
        self.assertIn("./scripts/container-smoke.sh", self.workflow)
        self.assertIn("sh scripts/ci-docker-names.sh", self.workflow)
        self.assertNotIn("bt-smoke-${{ github.run_id }}", self.workflow)
        self.assertNotIn(
            "bt-audit:${{ github.run_id }}-${{ github.run_attempt }}",
            self.workflow,
        )
        self.assertIn('docker build -t "$SMOKE_IMAGE" .', self.workflow)
        self.assertIn('./scripts/container-smoke.sh "$SMOKE_IMAGE" "$SMOKE_PREFIX"', self.workflow)
        self.assertIn(
            './scripts/btctl-lifecycle-smoke.sh "$SMOKE_IMAGE" "$SMOKE_PREFIX"',
            self.workflow,
        )
        self.assertIn(
            './scripts/btctl-bootstrap-smoke.sh "$SMOKE_PREFIX"',
            self.workflow,
        )
        self.assertIn(
            './scripts/ca-container-smoke.sh "$SMOKE_IMAGE" "$SMOKE_PREFIX-ca"',
            self.workflow,
        )
        self.assertIn(
            './scripts/hub-container-smoke.sh "$SMOKE_IMAGE" "$SMOKE_PREFIX-hub"',
            self.workflow,
        )
        managed_hub_smoke = (
            './scripts/hub-btctl-lifecycle-smoke.sh '
            '"$SMOKE_IMAGE" "$SMOKE_PREFIX-hl"'
        )
        for workflow in (GITHUB_CI, GITEA_CI, RELEASE):
            with self.subTest(workflow=workflow):
                self.assertIn(managed_hub_smoke, workflow.read_text())
        self.assertNotIn("docker build -t bt-audit:ci", self.workflow)

    def test_engine_switch_rehearsals_run_between_the_rust_gates_and_cleanup(self):
        expected = [
            'FIXTURE_IMAGE="$SMOKE_IMAGE" ./scripts/admin-abi-smoke.sh "$SMOKE_IMAGE-rust" "$SMOKE_PREFIX-rs-abi"',
            './scripts/engine-switch-smoke.sh "$SMOKE_IMAGE" "$SMOKE_PREFIX-es"',
            './scripts/hub-engine-switch-smoke.sh "$SMOKE_IMAGE" "$SMOKE_PREFIX-hes"',
            './scripts/ca-digest-rollback-smoke.sh "$SMOKE_IMAGE" "$SMOKE_PREFIX-cad"',
        ]
        for workflow in (GITHUB_CI, GITEA_CI):
            with self.subTest(workflow=workflow):
                lines = [line.strip() for line in workflow.read_text().splitlines() if line.strip()]
                self.assertEqual(lines[-4:], expected)
                for command in expected:
                    self.assertEqual(lines.count(command), 1)

    def test_docker_names_are_isolated_across_repositories(self):
        def derive(repository, run_id="4242", run_attempt="1"):
            with tempfile.TemporaryDirectory() as temp_dir:
                env_file = Path(temp_dir) / "github-env"
                env = os.environ.copy()
                env.update({
                    "GITHUB_REPOSITORY": repository,
                    "GITHUB_RUN_ID": run_id,
                    "GITHUB_RUN_ATTEMPT": run_attempt,
                    "GITHUB_ENV": str(env_file),
                })
                subprocess.run(
                    ["sh", str(DOCKER_NAMES)],
                    cwd=ROOT,
                    env=env,
                    check=True,
                    capture_output=True,
                    text=True,
                )
                return dict(
                    line.split("=", 1)
                    for line in env_file.read_text().splitlines()
                )

        first = derive("felix/CWA-translate-plugin")
        second = derive("another-owner/another-repository")
        repeated = derive("felix/CWA-translate-plugin")
        next_run = derive("felix/CWA-translate-plugin", run_id="4243")
        next_attempt = derive("felix/CWA-translate-plugin", run_attempt="2")
        long_identifiers = derive(
            "felix/CWA-translate-plugin",
            run_id="9" * 200,
            run_attempt="8" * 200,
        )

        self.assertEqual(first, repeated)
        self.assertNotEqual(first["SMOKE_PREFIX"], second["SMOKE_PREFIX"])
        self.assertNotEqual(first["SMOKE_IMAGE"], second["SMOKE_IMAGE"])
        self.assertNotEqual(first["SMOKE_PREFIX"], next_run["SMOKE_PREFIX"])
        self.assertNotEqual(
            first["SMOKE_PREFIX"], next_attempt["SMOKE_PREFIX"])
        self.assertRegex(
            first["SMOKE_PREFIX"], r"^bt-ci-[0-9a-f]{20}$")
        self.assertRegex(
            first["SMOKE_IMAGE"], r"^bt-audit:[0-9a-f]{20}$")
        self.assertRegex(
            long_identifiers["SMOKE_PREFIX"], r"^bt-ci-[0-9a-f]{20}$")
        self.assertLessEqual(len(long_identifiers["SMOKE_PREFIX"]), 49)

    def test_all_ci_checkouts_are_read_only_and_credentials_do_not_persist(self):
        for workflow in (GITHUB_CI, GITEA_CI, RELEASE):
            source = workflow.read_text()
            self.assertIn("permissions:\n  contents: read", source)
            self.assertNotIn(": write", source)
            self.assertNotIn("weebdb-docker", source)
            for checkout in source.split("actions/checkout@")[1:]:
                self.assertIn("persist-credentials: false", checkout.split("\n      - ", 1)[0])
            # Detect both forge expression syntaxes without treating a
            # hyphenated script filename as a secret context.
            self.assertNotRegex(source, r"(?i)(?<![\w-])secrets\s*(?:\.|\[)")

    def test_topology_qualification_rejects_non_ci_and_remote_daemons(self):
        for ci, daemon in (("false", ""), ("true", "tcp://invalid:2375")):
            result = subprocess.run(
                ["sh", "scripts/ci-topology-qualification.sh", "test", "test"], cwd=ROOT,
                env={"CI": ci, "DOCKER_HOST": daemon, "BT_TOPOLOGY_SMOKE_DISPOSABLE": "1"},
                capture_output=True,
            )
            self.assertEqual(result.returncode, 64)
            self.assertIn(b"isolated CI host", result.stderr)

    def test_single_docker_gate_cleans_up_on_success_and_failure(self):
        gates = []
        for workflow in (GITHUB_CI, GITEA_CI, RELEASE):
            text = workflow.read_text().split("  docker-smoke:\n", 1)[1]
            gates.append(textwrap.dedent(text.split("      - name: Build and verify disposable image\n")[1].split("        run: |\n")[1]))
        self.assertEqual(gates[0], gates[1])
        self.assertEqual(gates[0].splitlines()[2:11], gates[2].splitlines()[2:11])
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            (root / "scripts").mkdir()

            def stub(path):
                path.write_text('#!/bin/sh\necho "$(basename "$0") $*" >> calls\n'
                                'if [ "$(basename "$0")" = "$FAIL" ]; then exit 29; fi\n')
                path.chmod(0o700)

            (root / "VERSION").write_text("2.5.3")
            stub(root / "docker")
            docker = root / "docker"
            docker.write_text(docker.read_text() + (
                'case "$*" in\n'
                '  *io.book-translator.engine*) echo rust;;\n'
                '  *image.version*) echo 2.5.3;;\n'
                '  *image.revision*) echo "$RELEASE_SHA";;\n'
                'esac\n'
            ))
            for gate, release in ((gates[0], False), (gates[2], True)):
                scripts = [word for word in gate.split() if word.startswith("./scripts/")]
                self.assertEqual(len(scripts), 18)
                self.assertIn('BT_TOPOLOGY_SMOKE_DISPOSABLE=1 ./scripts/ci-topology-qualification.sh "$SMOKE_IMAGE" "$SMOKE_PREFIX-top"', gate)
                for script in scripts:
                    stub(root / script)
                for failure in ("", "docker", *(Path(script).name for script in scripts)):
                    with self.subTest(failure=failure, release=release):
                        (root / "calls").write_text("")
                        status = subprocess.run(
                            ["sh", "-c", gate], cwd=work, env=dict(
                                os.environ, PATH=work + ":" + os.environ["PATH"],
                                SMOKE_IMAGE="bt-audit:test", SMOKE_PREFIX="test", FAIL=failure,
                                GITHUB_SHA="a" * 40, RELEASE_SHA="a" * 40, RELEASE_TAG="v2.5.3",
                            )
                        ).returncode
                        calls = (root / "calls").read_text().splitlines()
                        self.assertEqual(status, 29 if failure else 0)
                        self.assertEqual(calls[-1], "docker image rm bt-audit:test"
                                         + " bt-audit:test-rust")
                        if not failure:
                            self.assertEqual(len(calls), 24 if release else 21)
                        else:
                            self.assertEqual(calls[-2].split()[0], failure)

    def test_derived_ci_prefix_fits_the_managed_hub_smoke_contract(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            env_file = Path(temp_dir) / "github-env"
            env = os.environ.copy()
            env.update({
                "GITHUB_REPOSITORY": "felix/CWA-translate-plugin",
                "GITHUB_RUN_ID": "4242",
                "GITHUB_RUN_ATTEMPT": "1",
                "GITHUB_ENV": str(env_file),
            })
            subprocess.run(
                ["sh", str(DOCKER_NAMES)],
                cwd=ROOT,
                env=env,
                check=True,
                capture_output=True,
                text=True,
            )
            generated = dict(
                line.split("=", 1) for line in env_file.read_text().splitlines()
            )
            derived = generated["SMOKE_PREFIX"] + "-hl"
            env["BT_SMOKE_VALIDATE_PREFIX_ONLY"] = "1"
            validated = subprocess.run(
                [str(HUB_LIFECYCLE_SMOKE), generated["SMOKE_IMAGE"], derived],
                cwd=ROOT,
                env=env,
                check=False,
                capture_output=True,
                text=True,
            )

        self.assertEqual(validated.returncode, 0, validated.stderr)
        self.assertLessEqual(len(derived), 49)

    def test_package_lock_root_metadata_matches_package_manifest(self):
        package = json.loads((ROOT / "package.json").read_text())
        lock = json.loads((ROOT / "package-lock.json").read_text())
        root = lock["packages"][""]
        for key in ("name", "version", "license"):
            self.assertEqual(lock.get(key, root.get(key)), package[key])
            self.assertEqual(root[key], package[key])
        self.assertIs(package["private"], True)
        self.assertNotIn("main", package)
        self.assertEqual(
            package["scripts"]["test"],
            "node tests/frontend/test_frontend.js",
        )

    def test_required_steps_have_no_continue_on_error(self):
        for workflow in BACKEND_WORKFLOWS:
            with self.subTest(workflow=workflow):
                self.assertNotIn("continue-on-error", workflow.read_text())

    def test_ghcr_publication_is_manual_exact_and_fail_closed(self):
        workflow = PUBLISH_IMAGE.read_text(encoding="utf-8")
        self.assertIn("workflow_dispatch:", workflow)
        self.assertNotRegex(workflow, r"(?m)^\s+(?:push|pull_request):")
        for token in (
            "release_tag:",
            "release_sha:",
            "packages: write",
            "GITHUB_TOKEN",
            "scripts/release_preflight.py",
            "linux/amd64",
            "aquasec/trivy:0.69.3@sha256:7228e304ae0f610a1fad937baa463598cadac0c2ac4027cc68f3a8b997115689",
            "--severity HIGH,CRITICAL",
            "--sbom=true",
            "--provenance=mode=max",
            "ca-container-smoke.sh",
            "docker manifest inspect",
            "path: trusted",
            "path: candidate",
            "trusted/scripts/release_preflight.py",
            "--metadata-file",
            "trusted/scripts/oci_release.py",
            "attestation-manifest",
            "docker logout ghcr.io",
            "GHCR_DIGEST=",
        ):
            self.assertIn(token, workflow)
        self.assertIn('"$IMAGE:$VERSION"', workflow)
        self.assertNotIn('"$IMAGE:latest"', workflow)
        self.assertNotIn("RepoDigests", workflow)
        self.assertGreaterEqual(workflow.count("--severity HIGH,CRITICAL"), 2)
        self.assertGreaterEqual(workflow.count("hub-container-smoke.sh"), 2)
        self.assertIn('manifest_output="$(docker manifest inspect', workflow)
        self.assertRegex(workflow, r"(?m)^  validate:\n    runs-on: ubuntu-latest$")
        self.assertRegex(
            workflow,
            r"(?m)^  publish:\n    needs: validate\n    runs-on: ubuntu-latest$",
        )
        self.assertEqual(workflow.count("packages: write"), 1)
        self.assertGreaterEqual(workflow.count("persist-credentials: false"), 3)
        self.assertIn("ref: ${{ needs.validate.outputs.release_sha }}", workflow)
        self.assertLess(
            workflow.index("trusted/scripts/release_preflight.py"),
            workflow.index("packages: write"),
        )
        self.assertLess(
            workflow.index("Smoke the local candidate"),
            workflow.index("Log in only for the immutable push"),
        )
        self.assertLess(
            workflow.index("Remove registry credentials before verification"),
            workflow.index("Validate the published index and attestations anonymously"),
        )
        for explicit_absence in (
            "manifest unknown",
            "name unknown",
            "no such manifest",
        ):
            self.assertIn(explicit_absence, workflow)
        self.assertIn("could not prove the immutable version tag is absent", workflow)
        for forbidden in ("CR_PAT", "GHCR_PAT", "DOCKERHUB", "continue-on-error"):
            self.assertNotIn(forbidden, workflow)

    def test_github_and_gitea_ci_workflows_differ_only_in_docker_smoke_runner(self):
        # The only declared difference between the two providers is the
        # docker-smoke runner block: its adjacent runner comment plus the
        # runs-on value. Normalize exactly that block and require the
        # entire remaining files to be byte-identical, so any other drift
        # between .github and .gitea fails here instead of passing silently.
        github_block = (
            "  # Provider-specific Docker runner:\n"
            "  # GitHub-hosted ubuntu-latest includes an isolated Docker daemon. Keep public\n"
            "  # pull requests off homelab runners; Gitea binds this same gate separately.\n"
            "  docker-smoke:\n"
            "    needs: reference-parity\n"
            "    runs-on: ubuntu-latest\n"
        )
        gitea_block = (
            "  # Provider-specific Docker runner:\n"
            "  # A single-job VM owns its own Docker daemon and has no access to the host.\n"
            "  docker-smoke:\n"
            "    needs: reference-parity\n"
            "    runs-on: bt-pr-docker-ephemeral\n"
        )
        normalized = (
            "  # Provider-specific Docker runner:\n"
            "  docker-smoke:\n"
            "    needs: reference-parity\n"
            "    runs-on: <normalized-docker-smoke-runner>\n"
        )
        github = GITHUB_CI.read_text()
        gitea = GITEA_CI.read_text()
        self.assertEqual(github.count(github_block), 1)
        self.assertEqual(gitea.count(gitea_block), 1)
        self.assertEqual(
            github.replace(github_block, normalized),
            gitea.replace(gitea_block, normalized),
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
