"""Differential cases for the bt-admin image ABI (M4.5, ADR-023).

The reference is the frozen operator's own in-image commands: the extractor
imports ``btctl_docker`` from the archived revision and captures the exact
``docker run``/``docker exec`` argv of every ``DockerCLI`` image operation.
Each case materializes a synthetic tree (or a loopback HTTP authority or a
SQLite file), runs the captured command locally with the container identity
(``--user`` or the image's 101:102 default) and records the exit status,
stdout and the resulting tree (type, mode, owner, link count, size, symlink
target). Only the fixed container paths are rewritten to the case directory:
the ``/data`` bind and ``/app/VERSION``. Docker's sandbox flags (read-only
root, no network, dropped capabilities) are not emulated; the identities are.

``--candidate COMMAND`` replays every case through ``COMMAND 1 <operation>``
under the same identity and requires the same stdout and tree, the same exit
status where the reference exits 0, 2 or 3, and a non-zero status where the
reference fails incidentally (shell ``test`` or an uncaught exception).
``--interpreter PY`` runs a script candidate such as ``bt_admin.py``.

All modes need root (real, or a user namespace with mapped IDs 101/102) and a
reference interpreter executable by uid 101:

    unshare --map-auto --map-root-user python3.11 -m tools.parity.m45_admin --record > tests/parity/fixtures/reference-m45-admin.json
    unshare --map-auto --map-root-user python3.11 -m tools.parity.m45_admin --check
    unshare --map-auto --map-root-user python3.11 -m tools.parity.m45_admin --candidate bt_admin.py --interpreter python3.11
    unshare --map-auto --map-root-user python3.11 -m tools.parity.m45_admin --candidate rust-runtime/target/debug/bt-admin
"""
from __future__ import annotations

import argparse
import contextlib
import http.server
import json
import os
from pathlib import Path
import shutil
import socket
import sqlite3
import stat
import struct
import subprocess
import sys
import tempfile
import threading
from unittest import mock

from tools.parity.source import activate_reference, run_extractor

FIXTURE = Path(__file__).resolve().parents[2] / 'tests/parity/fixtures/reference-m45-admin.json'
IMAGE = 'bth-reference-image'
CONTAINER = 'bth-reference-container'
OPERATOR_GID = 4242
RUNTIME = (101, 102)
KEY = 'reader_session_key'
INCIDENTAL = 'incidental-failure'
HTTP_PROBES = ('probe-http', 'probe-auth', 'probe-reader-auth')


# ------------------------------------------------------------------ trees

def d(path, mode=0o755, owner=(0, 0)):
    return {'path': path, 'type': 'dir', 'mode': mode, 'owner': list(owner)}


def f(path, mode=0o644, owner=(0, 0), size=8):
    return {'path': path, 'type': 'file', 'mode': mode, 'owner': list(owner), 'size': size}


def link(path, target):
    return {'path': path, 'type': 'symlink', 'target': target}


def fifo(path, mode=0o644, owner=(0, 0)):
    return {'path': path, 'type': 'fifo', 'mode': mode, 'owner': list(owner)}


def hard(path, to):
    return {'path': path, 'type': 'hardlink', 'to': to}


def materialize(root: Path, entries):
    root.mkdir()
    for entry in entries:
        path = root / entry['path'] if entry['path'] else root
        kind = entry['type']
        if kind == 'dir' and entry['path']:
            path.mkdir()
        elif kind == 'file':
            path.write_bytes(b'k' * entry['size'])
        elif kind == 'symlink':
            path.symlink_to(entry['target'])
        elif kind == 'fifo':
            os.mkfifo(path)
        elif kind == 'hardlink':
            os.link(root / entry['to'], path)
    # Owners and modes last, deepest first, so restrictive modes never block setup.
    for entry in sorted(entries, key=lambda item: -item['path'].count('/') - bool(item['path'])):
        if 'owner' in entry:
            path = root / entry['path'] if entry['path'] else root
            os.lchown(path, *entry['owner'])
            os.chmod(path, entry['mode'])


def describe(root: Path, path: Path):
    metadata = os.lstat(path)
    item = {'path': '' if path == root else path.relative_to(root).as_posix(),
            'owner': [metadata.st_uid, metadata.st_gid]}
    if stat.S_ISLNK(metadata.st_mode):
        return {**item, 'type': 'symlink', 'target': os.readlink(path)}
    item['mode'] = format(stat.S_IMODE(metadata.st_mode), 'o')
    if stat.S_ISDIR(metadata.st_mode):
        return {**item, 'type': 'dir'}
    if stat.S_ISREG(metadata.st_mode):
        return {**item, 'type': 'file', 'size': metadata.st_size, 'nlink': metadata.st_nlink}
    return {**item, 'type': 'fifo' if stat.S_ISFIFO(metadata.st_mode) else 'other'}


def snapshot(root: Path):
    """Every entry under root (symlinks are listed, never followed)."""
    if not os.path.lexists(root):
        return None
    paths = [root]
    for current, directories, files in os.walk(root):
        paths += [Path(current, name) for name in (*directories, *files)]
    return sorted((describe(root, path) for path in paths), key=lambda item: item['path'])


# --------------------------------------------------------------- cases

def runtime_tree(*, root_mode=0o2750, reader_mode=0o700, key_mode=0o600, key_size=32,
                 key_owner=RUNTIME, readers=('cwa', 'kavita'), extra=()):
    entries = [d('', root_mode, RUNTIME)]
    for reader in readers:
        entries += [d(reader, reader_mode, RUNTIME),
                    f(f'{reader}/{KEY}', key_mode, key_owner, key_size),
                    f(f'{reader}/translations.db', 0o600, RUNTIME, 64)]
    return entries + list(extra)


def build_cases():
    cases = []

    def fs(name, operation, tree, steps, sentinel=False):
        cases.append({'name': name, 'operation': operation, 'tree': tree, 'steps': steps,
                      **({'sentinel': True} if sentinel else {})})

    readers = ['cwa', 'kavita']
    # prepare_data_directory: root, -xdev find/chown/chmod shell.
    mixed = [d('', 0o755), d('a', 0o700, (5, 6)), f('a/x', 0o4755, (7, 8)), d('a/b'),
             f('a/b/y', 0o600), f('z', 0o666, RUNTIME)]
    fs('prepare-data-empty', 'prepare-data', [d('', 0o700)], [{}])
    fs('prepare-data-mixed-tree', 'prepare-data', mixed, [{}, {}])
    fs('prepare-data-hardlink-accepted', 'prepare-data', [d(''), f('x'), hard('y', 'x')], [{}])
    fs('prepare-data-symlink-rejected', 'prepare-data', mixed + [link('a/l', 'x')], [{}])
    fs('prepare-data-dangling-symlink-rejected', 'prepare-data', [d(''), link('l', 'missing')], [{}])
    fs('prepare-data-fifo-rejected', 'prepare-data', [d(''), f('x'), fifo('p')], [{}])
    fs('prepare-data-link-outside-bind', 'prepare-data', [d(''), f('x'), link('out', '../sentinel')],
       [{}], sentinel=True)
    # prepare_hub_data_directory: root, inline Python.
    prepared = runtime_tree()
    loose = runtime_tree(root_mode=0o777, reader_mode=0o755, key_mode=0o644, key_owner=(0, 0))
    fs('prepare-hub-data-normalizes-tree', 'prepare-hub-data', loose, [{'readers': readers}])
    fs('prepare-hub-data-already-prepared', 'prepare-hub-data', prepared, [{'readers': readers}])
    fs('prepare-hub-data-empty-root', 'prepare-hub-data', [d('')], [{'readers': readers}])
    fs('prepare-hub-data-subset-of-readers', 'prepare-hub-data', runtime_tree(readers=('cwa',)),
       [{'readers': readers}])
    fs('prepare-hub-data-unknown-reader-dir', 'prepare-hub-data', loose + [d('other')],
       [{'readers': readers}])
    fs('prepare-hub-data-root-file', 'prepare-hub-data', loose + [f('stray')], [{'readers': readers}])
    fs('prepare-hub-data-reader-symlink', 'prepare-hub-data',
       [d(''), d('kavita'), link('cwa', 'kavita')], [{'readers': readers}])
    fs('prepare-hub-data-nested-symlink', 'prepare-hub-data', loose + [link('cwa/l', KEY)],
       [{'readers': readers}])
    fs('prepare-hub-data-nested-dir-symlink', 'prepare-hub-data',
       loose + [d('cwa/sub'), link('cwa/dl', 'sub')], [{'readers': readers}])
    fs('prepare-hub-data-link-outside-bind', 'prepare-hub-data',
       loose + [link('cwa/out', '../../sentinel')], [{'readers': readers}], sentinel=True)
    fs('prepare-hub-data-hardlink-rejected', 'prepare-hub-data',
       loose + [hard('cwa/copy', 'cwa/translations.db')], [{'readers': readers}])
    fs('prepare-hub-data-fifo-rejected', 'prepare-hub-data', loose + [fifo('kavita/p')],
       [{'readers': readers}])
    # remove_hub_data_credentials: 101:102, read-only rootfs, inline Python.
    fs('remove-hub-keys-removes-and-is-idempotent', 'remove-hub-keys', prepared,
       [{'readers': readers}, {'readers': readers}])
    fs('remove-hub-keys-one-reader', 'remove-hub-keys', prepared, [{'readers': ['kavita']}])
    fs('remove-hub-keys-one-missing', 'remove-hub-keys',
       [e for e in prepared if e['path'] != f'cwa/{KEY}'], [{'readers': readers}])
    for label, tree in (('wrong-size', runtime_tree(key_size=31)),
                        ('wrong-mode', runtime_tree(key_mode=0o640)),
                        ('wrong-owner', runtime_tree(key_owner=(0, 0))),
                        ('hardlinked', [e for e in prepared if e['path'] != f'kavita/{KEY}']
                         + [hard(f'kavita/{KEY}', f'cwa/{KEY}')]),
                        ('symlinked', [e for e in prepared if e['path'] != f'kavita/{KEY}']
                         + [link(f'kavita/{KEY}', f'../cwa/{KEY}')])):
        fs(f'remove-hub-keys-{label}-rejected', 'remove-hub-keys', tree, [{'readers': readers}])
    outside_key = [e for e in prepared if e['path'] != f'kavita/{KEY}'] + [
        link(f'kavita/{KEY}', '../../sentinel')]
    fs('remove-hub-keys-key-links-outside-bind', 'remove-hub-keys', outside_key,
       [{'readers': readers}], sentinel=True)
    fs('inspect-hub-keys-key-links-outside-bind', 'inspect-hub-keys', outside_key,
       [{'readers': readers}], sentinel=True)
    fs('verify-hub-data-key-links-outside-bind', 'verify-hub-data', outside_key,
       [{'readers': readers}], sentinel=True)
    fs('remove-hub-keys-missing-reader-dir', 'remove-hub-keys', runtime_tree(readers=('cwa',)),
       [{'readers': readers}])
    fs('remove-hub-keys-reader-dir-symlink', 'remove-hub-keys',
       runtime_tree(readers=('cwa',)) + [link('kavita', 'cwa')], [{'readers': readers}])
    # inspect_hub_data_credentials: 101:102, read-only bind.
    fs('inspect-hub-keys-present', 'inspect-hub-keys', prepared, [{'readers': readers}])
    fs('inspect-hub-keys-partial', 'inspect-hub-keys',
       [e for e in prepared if e['path'] != f'kavita/{KEY}'], [{'readers': readers}])
    fs('inspect-hub-keys-missing-reader-dir', 'inspect-hub-keys', runtime_tree(readers=('kavita',)),
       [{'readers': readers}])
    fs('inspect-hub-keys-wrong-mode', 'inspect-hub-keys', runtime_tree(key_mode=0o400),
       [{'readers': readers}])
    fs('inspect-hub-keys-wrong-owner', 'inspect-hub-keys', runtime_tree(key_owner=(0, 0)),
       [{'readers': ['cwa']}])
    # verify_hub_data_directory: 101:102, read-only bind.
    fs('verify-hub-data-prepared', 'verify-hub-data', prepared, [{'readers': readers}])
    fs('verify-hub-data-single-reader', 'verify-hub-data', runtime_tree(readers=('cwa',)),
       [{'readers': ['cwa']}])
    for label, tree, step_readers in (
            ('extra-reader-dir', prepared, ['cwa']),
            ('missing-reader-dir', runtime_tree(readers=('cwa',)), readers),
            ('root-mode', runtime_tree(root_mode=0o750), readers),
            ('reader-mode', runtime_tree(reader_mode=0o750), readers),
            ('key-mode', runtime_tree(key_mode=0o640), readers),
            ('key-size', runtime_tree(key_size=33), readers),
            ('key-owner', runtime_tree(key_owner=(0, 0)), readers),
            ('stray-file', prepared + [f('stray', 0o600, RUNTIME)], readers),
            ('missing-key', [e for e in prepared if e['path'] != f'cwa/{KEY}'], readers),
            ('root-owner', [{**prepared[0], 'owner': [0, 0]}] + prepared[1:], readers)):
        fs(f'verify-hub-data-{label}', 'verify-hub-data', tree, [{'readers': step_readers}])
    # remove_data_credential: 101:102, read-only rootfs.
    single = [d('', 0o2750, RUNTIME), f(KEY, 0o600, RUNTIME, 32), f('translations.db', 0o600, RUNTIME)]
    fs('remove-credential-removes', 'remove-credential', single, [{}, {}])
    for label, tree in (('wrong-mode', [single[0], f(KEY, 0o640, RUNTIME, 32), single[2]]),
                        ('wrong-size', [single[0], f(KEY, 0o600, RUNTIME, 16), single[2]]),
                        ('wrong-owner', [single[0], f(KEY, 0o600, (0, 0), 32), single[2]]),
                        ('symlink', [single[0], single[2], link(KEY, 'translations.db')]),
                        ('directory', [single[0], d(KEY, 0o700, RUNTIME)]),
                        ('links-outside-bind', [single[0], single[2], link(KEY, '../sentinel')])):
        fs(f'remove-credential-{label}-rejected', 'remove-credential', tree, [{}],
           sentinel=label == 'links-outside-bind')
    # probe_image_version: the image's default user, no network.
    for label, content, expected in (('match', '2.5.3\n', '2.5.3'), ('padded', ' 2.5.3 \n\n', '2.5.3'),
                                     ('mismatch', '2.5.3\n', '2.5.4'), ('prefix', '2.5.3\n', '2.5'),
                                     ('missing', None, '2.5.3')):
        cases.append({'name': f'image-version-{label}', 'operation': 'image-version',
                      'version': content, 'steps': [{'expected': expected}]})
    # Container probes: the image's default user.
    for route in ('200-html', '200-chunked-html',
                  '200-html-upper', '200-json', '200-none', '200-malformed', '204',
                  '301', '302', '304', '307', '399', '401', '403', '404', '418', '499',
                  '500', '503', 'short-200', 'reset-200', 'refused'):
        for operation in ('probe-http', 'probe-auth'):
            cases.append({'name': f'{operation}-{route}', 'operation': operation, 'route': route,
                          'steps': [{}]})
        for reader in ('cwa', 'kavita'):
            cases.append({'name': f'probe-reader-auth-{reader}-{route}', 'operation': 'probe-reader-auth',
                          'route': route, 'steps': [{'reader': reader}]})
    # Page-level corruption is left out: whether quick_check raises (exit 2)
    # or returns a diagnostic row (exit 3) depends on the SQLite build.
    for kind in ('valid', 'empty', 'constraint', 'text', 'missing', 'unreadable'):
        cases.append({'name': f'probe-sqlite-{kind}', 'operation': 'probe-sqlite', 'database': kind,
                      'steps': [{}]})
    return cases


# ------------------------------------------------------------ authorities

ROUTES = {
    '200-html': (200, 'text/html; charset=utf-8'), '200-html-upper': (200, 'TEXT/HTML'),
    '200-json': (200, 'application/json'), '200-none': (200, None), '200-malformed': (200, 'texthtml'),
    '204': (204, 'text/html'), '301': (301, 'text/html'), '302': (302, 'text/html'),
    '304': (304, 'text/html'), '307': (307, 'text/html'), '399': (399, 'text/html'),
    '401': (401, 'text/html'), '403': (403, 'text/html'), '404': (404, 'text/html'),
    '418': (418, 'text/html'), '499': (499, 'text/html'), '500': (500, 'text/html'),
    '503': (503, 'text/html'),
}


class Authority(http.server.BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def do_GET(self):  # noqa: N802 - stdlib hook
        route = self.path.strip('/')
        if route == '200-chunked-html':
            self.close_connection = True
            self.send_response(200)
            self.send_header('Content-Type', 'text/html')
            self.send_header('Transfer-Encoding', 'chunked')
            self.send_header('Connection', 'close')
            self.end_headers()
            chunk = b'<p>authority</p>' * 200
            framed = f'{len(chunk):x}\r\n'.encode('ascii') + chunk + b'\r\n'
            # Header-only probes may close without reading the body.
            with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                self.wfile.write(framed * 3 + b'0\r\n\r\n')
                self.wfile.flush()
            return
        if route == '103-then-200-html':
            self.send_response_only(103)
            self.send_header('Link', '</style.css>; rel=preload; as=style')
            self.end_headers()
            route = '200-html'
        if route in ('short-200', 'reset-200'):
            # A declared 10000-byte body cut after 100 bytes, by a clean close
            # or by a reset (SO_LINGER 0) that the client sees after the data.
            self.close_connection = True
            self.send_response(200)
            self.send_header('Content-Type', 'text/html')
            self.send_header('Content-Length', '10000')
            self.end_headers()
            self.wfile.write(b'x' * 100)
            self.wfile.flush()
            if route == 'reset-200':
                self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack('ii', 1, 0))
                self.connection.close()
            return
        code, kind = ROUTES[route]
        body = b'' if code in (204, 304) else b'<p>authority</p>' * 600
        self.send_response(code)
        if kind is not None:
            self.send_header('Content-Type', kind)
        if 300 <= code < 400:
            self.send_header('Location', '/200-html')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Connection', 'close')
        self.end_headers()
        with contextlib.suppress(BrokenPipeError, ConnectionResetError):
            self.wfile.write(body)

    def log_message(self, format, *args):  # noqa: A002 - stdlib signature
        pass


@contextlib.contextmanager
def authority():
    server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Authority)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.server_address[1]
    finally:
        server.shutdown()
        server.server_close()


def closed_port():
    with contextlib.closing(__import__('socket').socket()) as probe:
        probe.bind(('127.0.0.1', 0))
        return probe.getsockname()[1]


def make_database(path: Path, kind: str):
    if kind == 'valid':
        with contextlib.closing(sqlite3.connect(path)) as database:
            database.execute('CREATE TABLE t (v TEXT)')
            database.executemany('INSERT INTO t VALUES (?)', [(str(i),) for i in range(50)])
            database.commit()
    elif kind == 'empty':
        path.write_bytes(b'')
    elif kind == 'constraint':
        # Opens cleanly, but quick_check reports a NOT NULL violation.
        with contextlib.closing(sqlite3.connect(path)) as database:
            database.execute('CREATE TABLE t (v TEXT)')
            database.execute('INSERT INTO t VALUES (NULL)')
            database.execute('PRAGMA writable_schema=ON')
            database.execute(
                "UPDATE sqlite_master SET sql='CREATE TABLE t (v TEXT NOT NULL)' WHERE name='t'")
            database.commit()
    elif kind == 'text':
        path.write_text('not a database\n' * 100, encoding='utf-8')
    elif kind == 'unreadable':
        make_database(path, 'valid')
        os.chown(path, 0, 0)
        path.chmod(0o600)
        return
    if path.exists():
        os.chown(path, *RUNTIME)
        path.chmod(0o600)


# --------------------------------------------------------------- execution

def as_identity(identity, argv):
    if identity == '0:0':
        return argv
    uid, gid = identity.split(':')
    return ['setpriv', f'--reuid={uid}', f'--regid={gid}', '--clear-groups', *argv]


def execute(identity, argv, cwd):
    completed = subprocess.run(as_identity(identity, argv), cwd=cwd, capture_output=True,
                               timeout=30, check=False, env={'PATH': os.defpath, 'LANG': 'C.UTF-8'})
    return (completed.returncode, completed.stdout.decode('utf-8', 'surrogateescape'),
            'diagnostic' if completed.stderr else 'empty')


def world_executable(path: str) -> str:
    """The resolved interpreter, which uid 101 must be able to execute."""
    resolved = Path(os.path.realpath(path))
    for parent in [*reversed(resolved.parents), resolved]:
        if not os.stat(parent).st_mode & stat.S_IXOTH:
            raise SystemExit(f'{resolved} is not executable by other users; '
                             'use a world-executable copy of the interpreter')
    return str(resolved)


def run_case(case, command_for, port):
    """Run one case; ``command_for(operation, step, environment)`` returns (identity, argv)."""
    observations = []
    with tempfile.TemporaryDirectory(prefix='bth-m45-admin-') as directory:
        base = Path(directory)
        base.chmod(0o755)
        data = base / 'data'
        environment = {'base': base, 'data': data}
        operation = case['operation']
        sentinel = base / 'sentinel'
        if case.get('sentinel'):
            # Outside the /data bind: symlinks in the tree point here, and no
            # operation may change it.
            # It looks like a valid session key, so following a link to it
            # would pass every key check.
            sentinel.write_bytes(b'k' * 32)
            os.chown(sentinel, *RUNTIME)
            sentinel.chmod(0o600)
        if 'tree' in case:
            materialize(data, case['tree'])
        if operation == 'image-version':
            app = base / 'app'
            app.mkdir(mode=0o755)
            if case['version'] is not None:
                (app / 'VERSION').write_text(case['version'], encoding='utf-8')
                (app / 'VERSION').chmod(0o644)
            environment['app'] = app
        if operation == 'probe-sqlite':
            database = base / 'translations.db'
            if case['database'] != 'missing':
                make_database(database, case['database'])
            environment['database'] = database
        if 'route' in case:
            if case['route'] == 'refused':
                environment['url'] = f'http://127.0.0.1:{closed_port()}/'
            else:
                environment['url'] = f'http://127.0.0.1:{port}/{case["route"]}'
        for step in case['steps']:
            identity, argv = command_for(operation, step, environment)
            code, stdout, stderr = execute(identity, argv, base)
            observation = {'exit': code, 'stdout': stdout,
                           'tree': snapshot(data) if 'tree' in case else None}
            if operation in HTTP_PROBES:
                observation['stderr'] = stderr
            if case.get('sentinel'):
                observation['sentinel'] = describe(base, sentinel)
            observations.append(observation)
    return observations


# ------------------------------------------------------------- reference

def capture(method, *args, stdout=''):
    """The exact argv a frozen DockerCLI method sends to Docker."""
    with mock.patch('subprocess.run', return_value=mock.Mock(
            returncode=0, stdout=stdout, stderr='')) as run, \
            mock.patch('os.getgid', return_value=OPERATOR_GID):
        method(*args)
    return run.call_args.args[0][1:]


def reference_argv(docker, operation, step, environment):
    data = Path('/data')
    readers = tuple(step.get('readers', ()))
    calls = {
        'prepare-data': lambda: capture(docker.prepare_data_directory, IMAGE, data),
        'prepare-hub-data': lambda: capture(docker.prepare_hub_data_directory, IMAGE, data, readers),
        'remove-hub-keys': lambda: capture(docker.remove_hub_data_credentials, IMAGE, data, readers),
        'inspect-hub-keys': lambda: capture(
            docker.inspect_hub_data_credentials, IMAGE, data, readers,
            stdout=json.dumps({reader: False for reader in readers})),
        'verify-hub-data': lambda: capture(docker.verify_hub_data_directory, IMAGE, data, readers),
        'remove-credential': lambda: capture(docker.remove_data_credential, IMAGE, data, KEY),
        'image-version': lambda: capture(docker.probe_image_version, IMAGE, step.get('expected')),
        'probe-http': lambda: capture(docker.probe_http, CONTAINER, environment['url']),
        'probe-auth': lambda: capture(docker.probe_auth, CONTAINER, environment['url']),
        'probe-reader-auth': lambda: capture(docker.probe_reader_auth, CONTAINER, step.get('reader'),
                                             environment['url']),
        'probe-sqlite': lambda: capture(docker.probe_sqlite, CONTAINER, str(environment['database'])),
    }
    return calls[operation]()


def localize(argv, python, environment):
    """Turn captured Docker argv into a local command with the same identity."""
    if argv[0] == 'exec':
        assert argv[1] == CONTAINER and argv[2] == 'python', argv
        return '101:102', [python, '-I', *argv[3:]]
    assert argv[0] == 'run', argv
    image = argv.index(IMAGE)
    options, command = argv[1:image], argv[image + 1:]
    identity = options[options.index('--user') + 1] if '--user' in options else '101:102'
    entrypoint = options[options.index('--entrypoint') + 1]
    rewrite = {'/data': str(environment['data'])}
    if 'app' in environment:
        rewrite['/app/VERSION'] = str(environment['app'] / 'VERSION')

    def local(text):
        for old, new in rewrite.items():
            text = text.replace(old, new)
        return text
    program = {'python': [python, '-I'], '/bin/sh': ['/bin/sh']}[entrypoint]
    return identity, [*program, *(local(item) for item in command)]


def extract():
    activate_reference()
    import btctl_docker

    python = world_executable(sys._base_executable)
    docker = btctl_docker.DockerCLI()
    cases = build_cases()
    if len({case['name'] for case in cases}) != len(cases):
        raise RuntimeError('duplicate admin case names')
    os.umask(0o022)

    def command_for(operation, step, environment):
        return localize(reference_argv(docker, operation, step, environment), python, environment)

    with authority() as port:
        for case in cases:
            case['expect'] = run_case(case, command_for, port)
    return {'scope': 'frozen operator in-image commands; synthetic local trees and loopback '
                     'authorities only', 'cases': cases}


# ------------------------------------------------------------- candidate

def candidate_argv(operation, step, environment):
    readers = step.get('readers', [])
    data = str(environment['data'])
    return {
        'prepare-data': ('0:0', [operation, data, '101', str(OPERATOR_GID)]),
        'prepare-hub-data': ('0:0', [operation, data, '101', str(OPERATOR_GID), *readers]),
        'remove-hub-keys': ('101:102', [operation, data, *readers]),
        'inspect-hub-keys': ('101:102', [operation, data, '101', *readers]),
        'verify-hub-data': ('101:102', [operation, data, *readers]),
        'remove-credential': ('101:102', [operation, data, KEY]),
        'image-version': ('101:102', [operation, step.get('expected')]),
        'probe-http': ('101:102', [operation, environment.get('url')]),
        'probe-auth': ('101:102', [operation, environment.get('url')]),
        'probe-reader-auth': ('101:102', [operation, step.get('reader'), environment.get('url')]),
        'probe-sqlite': ('101:102', [operation, str(environment.get('database'))]),
    }[operation]


def conforms(expected, observed):
    if any(observed.get(key) != expected.get(key) for key in ('stdout', 'tree', 'sentinel')):
        return False
    if expected['exit'] in (0, 2, 3):
        return (observed['exit'] == expected['exit'] and
                ('stderr' not in expected or expected['stderr'] == observed.get('stderr')))
    return observed['exit'] != 0


def replay(command, interpreter):
    fixture = json.loads(FIXTURE.read_text(encoding='utf-8'))
    os.umask(0o022)
    failures = []

    def command_for(operation, step, environment):
        # bt-admin reads VERSION beside itself: install it where the case expects /app.
        folder = environment.get('app') or environment['base'] / 'bin'
        folder.mkdir(mode=0o755, exist_ok=True)
        installed = folder / 'bt-admin'
        if not installed.exists():
            shutil.copyfile(command, installed)
            installed.chmod(0o755)
        identity, arguments = candidate_argv(operation, step, environment)
        program = [interpreter, '-I', str(installed)] if interpreter else [str(installed)]
        return identity, [*program, '1', *arguments]

    with authority() as port:
        for case in fixture['cases']:
            observed = run_case(case, command_for, port)
            if len(observed) != len(case['expect']) or not all(
                    conforms(expected, actual)
                    for expected, actual in zip(case['expect'], observed)):
                failures.append(case['name'])
    if failures:
        sys.exit(f'{len(failures)} of {len(fixture["cases"])} admin cases differ: ' + ', '.join(failures[:20]))
    print(f'{len(fixture["cases"])} admin cases conform to the frozen reference')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--record', action='store_true')
    mode.add_argument('--check', action='store_true')
    mode.add_argument('--candidate', metavar='COMMAND')
    mode.add_argument('--extract', action='store_true', help=argparse.SUPPRESS)
    parser.add_argument('--interpreter', metavar='PY')
    args = parser.parse_args()
    if os.geteuid() != 0:
        sys.exit('m45_admin needs root or a user namespace (unshare --map-auto --map-root-user)')
    if args.extract:
        print(json.dumps(extract(), ensure_ascii=False, sort_keys=True))
        return
    if args.candidate:
        interpreter = world_executable(args.interpreter if os.sep in args.interpreter
                                       else shutil.which(args.interpreter)) if args.interpreter else None
        replay(Path(args.candidate).resolve(), interpreter)
        return
    observed = run_extractor('tools.parity.m45_admin', prefix='bth-m45-admin-extract-')
    if args.record:
        print(json.dumps(observed, ensure_ascii=False, indent=1, sort_keys=True))
        return
    if json.loads(FIXTURE.read_text(encoding='utf-8')) != observed:
        sys.exit('reference M4.5 admin observations differ from the frozen fixture')
    print(f'reference M4.5 admin observations match the frozen fixture ({len(observed["cases"])} cases)')


if __name__ == '__main__':
    main()
