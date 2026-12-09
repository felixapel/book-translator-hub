"""The Rust image entrypoint is the v2 entrypoint with Python calls replaced.

ADR-024 keeps the reference shell launcher. ``docker-entrypoint.rust.sh`` must
equal ``docker-entrypoint.sh`` after exactly the substitutions below, so every
alias, normalization, role, port, auth and data-root rule stays verbatim and
the v2 file (and its contract tests) stays byte-identical.
"""

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

SUBSTITUTIONS = (
    # The production engine selector, exported before any Rust command runs.
    ("set -eu\numask 027\n", "set -eu\numask 027\nexport BT_RUNTIME_ENGINE=rust\n"),
    ("    exec python /app/hub_runtime.py\n", "    exec /app/bth-hub\n"),
    (
        "    if ! python3 -c 'import ipaddress,sys; [ipaddress.ip_network(c, strict=False) "
        "for c in sys.argv[1].split(\",\") if c.strip()] or True' \"$list_value\" "
        ">/dev/null 2>&1; then\n",
        "    if ! /app/bth-candidate check-networks \"$list_value\" >/dev/null 2>&1; then\n",
    ),
    (
        "    if ! python -c 'from cache import init_db; init_db()' >/dev/null 2>&1; then\n",
        "    if ! /app/bth-candidate init-storage >/dev/null 2>&1; then\n",
    ),
    ("    python /app/proxy/render_config.py \\\n", "    /app/bth-proxy-config \\\n"),
    (
        "    gunicorn --bind \"127.0.0.1:${PORT}\" --workers 1 --threads 8 \\\n"
        "        --worker-tmp-dir /dev/shm \\\n"
        "        --timeout \"$worker_timeout\" server:app\n",
        "    /app/bth-candidate serve --timeout \"$worker_timeout\"\n",
    ),
    (
        "        exec gunicorn --bind \"0.0.0.0:${PORT}\" --workers 1 --threads 8 \\\n"
        "            --worker-tmp-dir /dev/shm \\\n"
        "            --timeout \"$worker_timeout\" server:app\n",
        "        exec /app/bth-candidate serve --timeout \"$worker_timeout\"\n",
    ),
    (
        "        echo \"[entrypoint] gunicorn exited; stopping combined container\" >&2\n",
        "        echo \"[entrypoint] API exited; stopping combined container\" >&2\n",
    ),
)


def render(source: str) -> str:
    for old, new in SUBSTITUTIONS:
        if source.count(old) != 1:
            raise AssertionError(f"substitution source must occur exactly once: {old!r}")
        source = source.replace(old, new)
    return source


class RustEntrypointTests(unittest.TestCase):
    def test_rust_entrypoint_is_the_v2_entrypoint_with_python_replaced(self):
        v2 = (ROOT / "docker-entrypoint.sh").read_text(encoding="utf-8")
        rust = (ROOT / "docker-entrypoint.rust.sh").read_text(encoding="utf-8")
        self.assertEqual(rust, render(v2))

    def test_rust_entrypoint_executes_no_python(self):
        rust = (ROOT / "docker-entrypoint.rust.sh").read_text(encoding="utf-8")
        code = "\n".join(
            line for line in rust.splitlines() if not line.lstrip().startswith("#")
        )
        for forbidden in ("python", "gunicorn", ".py", "server:app"):
            self.assertNotIn(forbidden, code)
        self.assertEqual(
            sorted(set(re.findall(r"/app/(bth-[a-z-]+)", code))),
            ["bth-candidate", "bth-hub", "bth-proxy-config"],
        )

    def test_rust_image_packages_only_the_compiled_runtime(self):
        dockerfile = (ROOT / "Dockerfile.rust").read_text(encoding="utf-8")
        self.assertIn("COPY docker-entrypoint.rust.sh ./docker-entrypoint.sh", dockerfile)
        self.assertIn('io.book-translator.engine="rust"', dockerfile)
        self.assertIn('io.book-translator.admin-abi="1"', dockerfile)
        self.assertNotRegex(dockerfile, r"(?m)^(COPY|ADD)\b.*\.py\b")
        self.assertNotIn("pip ", dockerfile)
        runtime_stage = dockerfile.split("\nFROM alpine:", 1)[1]
        instructions = "\n".join(
            line for line in runtime_stage.splitlines() if not line.lstrip().startswith("#")
        )
        self.assertNotIn("python", instructions.lower())
        # The v2 nginx and base-package pins carry over unchanged.
        v2 = (ROOT / "Dockerfile").read_text(encoding="utf-8")
        for pin in re.findall(r"(?m)^    ((?:nginx|musl|busybox|libssl3|libcrypto3|zlib|pcre2)[a-z-]*=\S+)", v2):
            self.assertIn(pin, dockerfile)
        # The same Alpine release as the v2 Python base.
        self.assertIn("FROM alpine:3.24.1@sha256:", dockerfile)
        self.assertIn("USER appuser", dockerfile)
        self.assertIn('ENTRYPOINT ["/app/docker-entrypoint.sh"]', dockerfile)

    def test_rust_image_build_pins_the_preinstalled_toolchain(self):
        toolchain = (ROOT / "rust-runtime" / "rust-toolchain.toml").read_text(encoding="utf-8")
        channel_match = re.search(r'(?m)^channel\s*=\s*"([^"]+)"', toolchain)
        self.assertIsNotNone(channel_match)
        expected = f"ENV RUSTUP_TOOLCHAIN={channel_match.group(1)}-x86_64-unknown-linux-musl"
        dockerfile = (ROOT / "Dockerfile.rust").read_text(encoding="utf-8")
        self.assertEqual(dockerfile.count("ENV RUSTUP_TOOLCHAIN="), 1)
        self.assertIn(expected, dockerfile)
        self.assertLess(dockerfile.index(expected), dockerfile.index("cargo fetch"))


if __name__ == "__main__":
    unittest.main()
