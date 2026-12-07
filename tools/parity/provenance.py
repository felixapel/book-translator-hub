"""Reference calibration provenance, without secrets or host deployment state."""
from __future__ import annotations

from importlib.metadata import version
import hashlib
import os
import platform
from pathlib import Path
import sqlite3
import subprocess
import unicodedata
from tools.parity.source import REVISION, ROOT


def describe():
    cpu_model = next((line.split(':', 1)[1].strip()
                      for line in Path('/proc/cpuinfo').read_text().splitlines()
                      if line.startswith('model name')), 'unknown')
    memory = next(line.split(':', 1)[1].strip()
                  for line in Path('/proc/meminfo').read_text().splitlines()
                  if line.startswith('MemTotal:'))
    harness_revision = None
    harness_dirty = None
    if (ROOT / '.git').exists():
        harness_revision = subprocess.check_output(['git', '-C', str(ROOT), 'rev-parse', 'HEAD'], text=True, timeout=10).strip()
        harness_dirty = bool(subprocess.check_output(['git', '-C', str(ROOT), 'status', '--porcelain'], timeout=10))
    fixtures = ROOT / 'tests/parity/fixtures'
    return {
        'reference_revision': REVISION, 'execution': 'local source, no runtime image',
        'harness_revision': harness_revision, 'harness_dirty': harness_dirty,
        'fixture_sha256': {path.name: hashlib.sha256(path.read_bytes()).hexdigest()
                           for path in sorted(fixtures.iterdir()) if path.is_file()},
        'kernel': platform.release(), 'architecture': platform.machine(),
        'logical_cpu_count': os.cpu_count(), 'cpu_model': cpu_model, 'memory_total': memory,
        'python': platform.python_version(), 'unicode': unicodedata.unidata_version,
        'sqlite': sqlite3.sqlite_version,
        'dependencies': {package: version(package) for package in ('flask', 'werkzeug', 'gunicorn', 'requests')},
    }
