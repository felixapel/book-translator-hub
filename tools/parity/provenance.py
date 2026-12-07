"""Reference calibration provenance, without secrets or host deployment state."""
from __future__ import annotations

from importlib.metadata import version
import os
import platform
from pathlib import Path
import sqlite3
import unicodedata
from tools.parity.source import REVISION


def describe():
    cpu_model = next((line.split(':', 1)[1].strip()
                      for line in Path('/proc/cpuinfo').read_text().splitlines()
                      if line.startswith('model name')), 'unknown')
    memory = next(line.split(':', 1)[1].strip()
                  for line in Path('/proc/meminfo').read_text().splitlines()
                  if line.startswith('MemTotal:'))
    return {
        'reference_revision': REVISION, 'execution': 'local source, no runtime image',
        'kernel': platform.release(), 'architecture': platform.machine(),
        'logical_cpu_count': os.cpu_count(), 'cpu_model': cpu_model, 'memory_total': memory,
        'python': platform.python_version(), 'unicode': unicodedata.unidata_version,
        'sqlite': sqlite3.sqlite_version,
        'dependencies': {package: version(package) for package in ('flask', 'werkzeug', 'gunicorn', 'requests')},
    }
