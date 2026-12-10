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


def git_metadata(root=ROOT):
    """Optional Git provenance, with no ambient repository overrides."""
    if not (root / '.git').exists():
        return None, None
    env = {'PATH': os.defpath, 'LANG': 'C.UTF-8', 'GIT_NO_REPLACE_OBJECTS': '1',
           'GIT_OPTIONAL_LOCKS': '0'}
    try:
        revision = subprocess.check_output(['git', '-C', str(root), 'rev-parse', 'HEAD'],
                                           text=True, timeout=10, env=env).strip()
        dirty = bool(subprocess.check_output(['git', '-C', str(root), 'status', '--porcelain'],
                                             text=True, timeout=10, env=env))
        return revision, dirty
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
        return None, None


def describe():
    cpu_model = next((line.split(':', 1)[1].strip()
                      for line in Path('/proc/cpuinfo').read_text().splitlines()
                      if line.startswith('model name')), 'unknown')
    memory = next(line.split(':', 1)[1].strip()
                  for line in Path('/proc/meminfo').read_text().splitlines()
                  if line.startswith('MemTotal:'))
    harness_revision, harness_dirty = git_metadata()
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
