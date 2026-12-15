"""Check frozen reference bytes even on an additive migration branch."""
from __future__ import annotations

from contextlib import contextmanager
from importlib.metadata import version
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unicodedata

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


def verify_runtime(root):
    if sys.version_info[:2] != (3, 11) or unicodedata.unidata_version != '14.0.0':
        raise RuntimeError('reference requires Python 3.11 and Unicode 14.0.0')
    pins = re.findall(r'^([A-Za-z0-9_.-]+)==([^\s]+)',
                      (root / 'requirements/requirements.txt').read_text(), re.M)
    mismatched = [name for name, pin in pins if version(name) != pin]
    if mismatched:
        raise RuntimeError('reference dependency versions differ: ' + ', '.join(mismatched))


def extract_reference_archive(archive, root):
    """Extract only ordinary Git tree entries into the private empty root.

    Debian's earlier Python 3.11 patches lack tarfile's data filter. Do
    not fall back to unfiltered extractall; this pinned tree needs neither
    links nor special files, and ownership/privileged bits are not inputs.
    """
    for member in archive:
        relative = PurePosixPath(member.name)
        if (relative.is_absolute() or not relative.parts or '..' in relative.parts
                or relative.as_posix() != member.name.rstrip('/')):
            raise RuntimeError('unexpected path in frozen reference archive')
        destination = root / relative
        if member.isdir():
            destination.mkdir(parents=True, exist_ok=True)
        elif member.type in (tarfile.REGTYPE, tarfile.AREGTYPE):
            destination.parent.mkdir(parents=True, exist_ok=True)
            with archive.extractfile(member) as contents, destination.open('xb') as output:
                shutil.copyfileobj(contents, output)
            destination.chmod(0o755 if member.mode & 0o111 else 0o644)
        else:
            raise RuntimeError('unsupported entry in frozen reference archive')


def git_environment(root):
    """Scrubbed Git environment that trusts only ``root``.

    Root job containers (GitHub) run on a checkout owned by the runner user,
    which Git otherwise refuses as dubious ownership.
    """
    return {'PATH': os.defpath, 'LANG': 'C.UTF-8',
            'GIT_NO_REPLACE_OBJECTS': '1', 'GIT_OPTIONAL_LOCKS': '0',
            'GIT_CONFIG_COUNT': '1', 'GIT_CONFIG_KEY_0': 'safe.directory',
            'GIT_CONFIG_VALUE_0': str(root)}


@contextmanager
def reference_source():
    """Use an exact archived revision, independently of future v2 patches."""
    if not (ROOT / '.git').exists():
        # A source archive without Git is acceptable only if every pinned
        # artifact matches the immutable reference.
        verify_reference(ROOT)
        verify_runtime(ROOT)
        yield ROOT
        return
    payload = subprocess.check_output(
        ['git', '-C', str(ROOT), 'archive', '--format=tar', REVISION],
        env=git_environment(ROOT), timeout=120,
    )
    with tempfile.TemporaryDirectory(prefix='bth-frozen-reference-') as directory:
        root = Path(directory)
        with tarfile.open(fileobj=io.BytesIO(payload), mode='r:') as archive:
            extract_reference_archive(archive, root)
        verify_reference(root)
        verify_runtime(root)
        yield root


def activate_reference():
    """Private child entrypoint: import only verified reference modules."""
    raw = os.environ.get('BTH_PARITY_REFERENCE_ROOT')
    if not raw:
        raise RuntimeError('extraction requires an explicit frozen reference root')
    root = Path(raw)
    verify_reference(root)
    sys.path.insert(0, str(root))
    return root


def extraction_environment(directory, reference):
    return {
        'PATH': os.defpath, 'HOME': str(directory), 'LANG': 'C.UTF-8',
        'PYTHONPATH': str(ROOT), 'PYTHONDONTWRITEBYTECODE': '1',
        'BTH_PARITY_REFERENCE_ROOT': str(reference),
    }


def run_extractor(module, *, prefix='bth-extract-', overrides=None, timeout=120):
    """Keep harness code current but import runtime code from the archive.

    ``timeout`` only guards against a hung extractor; it is not a parity
    assertion.
    """
    with reference_source() as reference, tempfile.TemporaryDirectory(prefix=prefix) as directory:
        env = extraction_environment(directory, reference)
        if overrides:
            env.update(overrides(Path(directory)))
        return json.loads(subprocess.check_output(
            [sys.executable, '-m', module, '--extract'],
            cwd=directory, env=env, timeout=timeout,
        ))
