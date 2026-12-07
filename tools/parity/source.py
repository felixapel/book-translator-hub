"""Check frozen reference bytes even on an additive migration branch."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MANIFEST = ROOT / 'tests/parity/fixtures/reference-source.json'
REVISION = 'ddcaa33fe59b3e2785658202a48a308776c4b0d0'


def verify_reference(root=ROOT):
    manifest = json.loads(MANIFEST.read_text())
    if manifest['revision'] != REVISION:
        raise RuntimeError('unexpected baseline revision in parity source manifest')
    differences = []
    for relative, digest in manifest['sha256'].items():
        path = root / relative
        if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != digest:
            differences.append(relative)
    if differences:
        raise RuntimeError('frozen reference source differs: ' + ', '.join(differences))
