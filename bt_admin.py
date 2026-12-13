#!/usr/local/bin/python
"""Versioned local administrative command for the runtime image (ADR-023).

The image runs this as ``/app/bt-admin``. btctl invokes it without a shell
as ``bt-admin 1 <operation> <args...>`` through ``docker run`` or ``docker
exec``; it is never reachable over the network. Each operation keeps the
semantics of the frozen inline command it replaces. Exit codes: 0 success,
3 rejected, 2 probe target unreachable, 64 usage; any other non-zero status
is a failure. Only ``inspect-hub-keys`` writes to stdout.
"""

from __future__ import annotations

import json
import os
import stat
import sys
from pathlib import Path

ABI_VERSIONS = ("1",)
READERS = {"cwa", "kavita"}
KEY = "reader_session_key"
USAGE = 64
HERE = Path(__file__).resolve().parent


class Usage(Exception):
    """The invocation does not match ABI version 1."""


class Rejected(Exception):
    """The request names an unsafe or unexpected value (exit 3)."""


def _integer(value: str) -> int:
    if not value.isascii() or not value.isdigit():
        raise Usage
    return int(value)


def _readers(values: list[str]) -> list[str]:
    if not values or len(set(values)) != len(values) or any(
        value not in READERS for value in values
    ):
        raise Rejected
    return values


def prepare_data(root: str, uid: int, gid: int) -> int:
    """Give uid ownership of one bind tree, like the frozen ``find -xdev`` shell."""
    root_metadata = os.lstat(root)
    if not stat.S_ISDIR(root_metadata.st_mode):
        return 3
    directories, files, pending = [root], [], [root]
    while pending:
        current = pending.pop()
        with os.scandir(current) as entries:
            for entry in entries:
                metadata = entry.stat(follow_symlinks=False)
                if stat.S_ISDIR(metadata.st_mode):
                    directories.append(entry.path)
                    # -xdev: list a mount point but never descend into it.
                    if metadata.st_dev == root_metadata.st_dev:
                        pending.append(entry.path)
                elif stat.S_ISREG(metadata.st_mode):
                    files.append(entry.path)
                else:
                    return 3
    for path in directories + files:
        os.chown(path, uid, gid, follow_symlinks=False)
    for path in directories:
        os.chmod(path, 0o2750, follow_symlinks=False)
    for path in files:
        os.chmod(path, 0o640, follow_symlinks=False)
    metadata = os.lstat(root)
    if (metadata.st_uid, metadata.st_gid) != (uid, gid):
        return 3
    return 0 if stat.S_IMODE(metadata.st_mode) == 0o2750 else 3


def prepare_hub_data(root: str, uid: int, gid: int, readers: list[str]) -> int:
    allowed = set(readers)
    metadata = os.lstat(root)
    if not stat.S_ISDIR(metadata.st_mode) or stat.S_ISLNK(metadata.st_mode):
        return 3
    entries = list(os.scandir(root))
    if any(
        entry.name not in allowed or not entry.is_dir(follow_symlinks=False)
        for entry in entries
    ):
        return 3
    all_directories = [root]
    all_files = []
    for current, directories, files in os.walk(root, topdown=True, followlinks=False):
        current_metadata = os.lstat(current)
        if not stat.S_ISDIR(current_metadata.st_mode) or stat.S_ISLNK(current_metadata.st_mode):
            return 3
        for name in directories:
            child = os.path.join(current, name)
            child_metadata = os.lstat(child)
            if not stat.S_ISDIR(child_metadata.st_mode) or stat.S_ISLNK(child_metadata.st_mode):
                return 3
            all_directories.append(child)
        for name in files:
            child = os.path.join(current, name)
            child_metadata = os.lstat(child)
            if not stat.S_ISREG(child_metadata.st_mode) or child_metadata.st_nlink != 1:
                return 3
            all_files.append(child)
    for directory in all_directories:
        os.chown(directory, uid, gid, follow_symlinks=False)
        os.chmod(directory, 0o2750 if directory == root else 0o700, follow_symlinks=False)
    for child in all_files:
        os.chown(child, uid, gid, follow_symlinks=False)
        os.chmod(child, 0o600, follow_symlinks=False)
    return 0


def _open_directory(path: str, dir_fd: int | None = None) -> int:
    return os.open(
        path,
        os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0),
        dir_fd=dir_fd,
    )


def _private_key(metadata: os.stat_result, uid: int) -> bool:
    return (
        stat.S_ISREG(metadata.st_mode)
        and metadata.st_nlink == 1
        and metadata.st_uid == uid
        and stat.S_IMODE(metadata.st_mode) == 0o600
        and metadata.st_size == 32
    )


def remove_hub_keys(root: str, readers: list[str]) -> int:
    root_fd = _open_directory(root)
    reader_descriptors = []
    try:
        for reader in readers:
            reader_fd = _open_directory(reader, root_fd)
            try:
                metadata = os.stat(KEY, dir_fd=reader_fd, follow_symlinks=False)
            except FileNotFoundError:
                metadata = None
            if metadata is not None and not _private_key(metadata, os.geteuid()):
                os.close(reader_fd)
                return 3
            reader_descriptors.append((reader_fd, metadata is not None))
        for reader_fd, present in reader_descriptors:
            if present:
                os.unlink(KEY, dir_fd=reader_fd)
                os.fsync(reader_fd)
        os.fsync(root_fd)
    finally:
        for reader_fd, _present in reader_descriptors:
            os.close(reader_fd)
        os.close(root_fd)
    return 0


def inspect_hub_keys(root: str, expected_uid: int, readers: list[str]) -> int:
    root_fd = _open_directory(root)
    present = {}
    try:
        for reader in readers:
            try:
                reader_fd = _open_directory(reader, root_fd)
            except FileNotFoundError:
                present[reader] = False
                continue
            try:
                try:
                    metadata = os.stat(KEY, dir_fd=reader_fd, follow_symlinks=False)
                except FileNotFoundError:
                    present[reader] = False
                    continue
                if not _private_key(metadata, expected_uid):
                    return 3
                present[reader] = True
            finally:
                os.close(reader_fd)
    finally:
        os.close(root_fd)
    print(json.dumps(present, sort_keys=True, separators=(",", ":")))
    return 0


def verify_hub_data(root: str, readers: list[str]) -> int:
    expected = set(readers)
    root_metadata = os.lstat(root)
    if (
        not stat.S_ISDIR(root_metadata.st_mode)
        or stat.S_ISLNK(root_metadata.st_mode)
        or root_metadata.st_uid != 101
        or stat.S_IMODE(root_metadata.st_mode) != 0o2750
    ):
        return 3
    entries = list(os.scandir(root))
    if any(
        entry.name not in expected or not entry.is_dir(follow_symlinks=False)
        for entry in entries
    ):
        return 3
    if {entry.name for entry in entries} != expected:
        return 3
    for reader in readers:
        directory = os.path.join(root, reader)
        directory_metadata = os.lstat(directory)
        key_metadata = os.lstat(os.path.join(directory, KEY))
        if (
            not stat.S_ISDIR(directory_metadata.st_mode)
            or stat.S_ISLNK(directory_metadata.st_mode)
            or directory_metadata.st_uid != 101
            or stat.S_IMODE(directory_metadata.st_mode) != 0o700
            or not _private_key(key_metadata, 101)
        ):
            return 3
    return 0


def remove_credential(root: str, name: str) -> int:
    directory = _open_directory(root)
    try:
        metadata = os.stat(name, dir_fd=directory, follow_symlinks=False)
        if not _private_key(metadata, os.geteuid()):
            return 3
        os.unlink(name, dir_fd=directory)
        os.fsync(directory)
    finally:
        os.close(directory)
    return 0


def image_version(expected: str) -> int:
    value = (HERE / "VERSION").read_text(encoding="utf-8").strip()
    return 0 if value == expected else 3


def _http_status(url: str, *, read_body: bool = False) -> tuple[int, str]:
    import urllib.error
    import urllib.request

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):
            return None

    opener = urllib.request.build_opener(NoRedirect)
    try:
        response = opener.open(url, timeout=5)
        code = response.status
        kind = response.headers.get_content_type()
        if read_body:
            response.read(4097)
        response.close()
    except urllib.error.HTTPError as exc:
        code = exc.code
        kind = exc.headers.get_content_type()
    return code, kind


def probe_http(url: str) -> int:
    try:
        code, _kind = _http_status(url)
    except Exception:
        return 2
    return 0 if 100 <= code < 500 else 3


def probe_auth(url: str) -> int:
    try:
        code, _kind = _http_status(url)
    except Exception:
        return 2
    return 0 if code in (401, 403) or 300 <= code < 400 else 3


def probe_reader_auth(reader: str, url: str) -> int:
    try:
        code, kind = _http_status(url, read_body=True)
    except Exception:
        return 2
    ok = code in (401, 403) or 300 <= code < 400
    ok = ok or (reader == "cwa" and code == 200 and kind == "text/html")
    return 0 if ok else 3


def probe_sqlite(database_path: str) -> int:
    import sqlite3

    try:
        database = sqlite3.connect(
            "file:" + database_path + "?mode=ro", uri=True, timeout=5
        )
        database.execute("PRAGMA query_only=ON")
        row = database.execute("PRAGMA quick_check").fetchone()
        database.close()
    except Exception:
        return 2
    return 0 if row == ("ok",) else 3


def probe_providers() -> int:
    from translator import check_backend_health, create_work_budget

    health = check_backend_health(create_work_budget())
    ok = bool(health) and all(item.get("status") == "ok" for item in health.values())
    return 0 if ok else 3


def probe_hub_providers() -> int:
    script = str(HERE / "hub_runtime.py")
    os.execv(sys.executable, [sys.executable, script, "--healthcheck-providers"])


def run(arguments: list[str]) -> int:
    if len(arguments) < 2 or arguments[0] not in ABI_VERSIONS:
        raise Usage
    operation, rest = arguments[1], arguments[2:]
    if operation == "prepare-data" and len(rest) == 3:
        return prepare_data(rest[0], _integer(rest[1]), _integer(rest[2]))
    if operation == "prepare-hub-data" and len(rest) >= 4:
        return prepare_hub_data(
            rest[0], _integer(rest[1]), _integer(rest[2]), _readers(rest[3:])
        )
    if operation == "remove-hub-keys" and len(rest) >= 2:
        return remove_hub_keys(rest[0], _readers(rest[1:]))
    if operation == "inspect-hub-keys" and len(rest) >= 3:
        return inspect_hub_keys(rest[0], _integer(rest[1]), _readers(rest[2:]))
    if operation == "verify-hub-data" and len(rest) >= 2:
        return verify_hub_data(rest[0], _readers(rest[1:]))
    if operation == "remove-credential" and len(rest) == 2 and rest[1] == KEY:
        return remove_credential(rest[0], rest[1])
    if operation == "image-version" and len(rest) == 1:
        return image_version(rest[0])
    if operation == "probe-http" and len(rest) == 1:
        return probe_http(rest[0])
    if operation == "probe-auth" and len(rest) == 1:
        return probe_auth(rest[0])
    if operation == "probe-reader-auth" and len(rest) == 2 and rest[0] in READERS:
        return probe_reader_auth(rest[0], rest[1])
    if operation == "probe-sqlite" and len(rest) == 1:
        return probe_sqlite(rest[0])
    if operation == "probe-providers" and not rest:
        return probe_providers()
    if operation == "probe-hub-providers" and not rest:
        return probe_hub_providers()
    raise Usage


def main(argv: list[str] | None = None) -> int:
    try:
        return run(sys.argv[1:] if argv is None else argv)
    except Usage:
        print("bt-admin: unsupported invocation", file=sys.stderr)
        return USAGE
    except Rejected:
        return 3
    except Exception as exc:  # never echo paths, values or tracebacks
        print(f"bt-admin: operation failed ({type(exc).__name__})", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
