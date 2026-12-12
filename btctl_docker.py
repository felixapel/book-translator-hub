"""Small, shell-free Docker CLI adapter used by btctl lifecycle code."""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
from pathlib import Path


_PREPARE_HUB_DATA_SCRIPT = r"""
import os
import stat
import sys

root, uid_raw, gid_raw, *readers = sys.argv[1:]
uid = int(uid_raw)
gid = int(gid_raw)
allowed = set(readers)

def reject():
    raise SystemExit(3)

if not allowed or len(allowed) != len(readers):
    reject()
metadata = os.lstat(root)
if not stat.S_ISDIR(metadata.st_mode) or stat.S_ISLNK(metadata.st_mode):
    reject()
entries = list(os.scandir(root))
if any(
    entry.name not in allowed or not entry.is_dir(follow_symlinks=False)
    for entry in entries
):
    reject()
all_directories = [root]
all_files = []
for current, directories, files in os.walk(root, topdown=True, followlinks=False):
    current_metadata = os.lstat(current)
    if not stat.S_ISDIR(current_metadata.st_mode) or stat.S_ISLNK(current_metadata.st_mode):
        reject()
    for name in directories:
        child = os.path.join(current, name)
        child_metadata = os.lstat(child)
        if not stat.S_ISDIR(child_metadata.st_mode) or stat.S_ISLNK(child_metadata.st_mode):
            reject()
        all_directories.append(child)
    for name in files:
        child = os.path.join(current, name)
        child_metadata = os.lstat(child)
        if not stat.S_ISREG(child_metadata.st_mode) or child_metadata.st_nlink != 1:
            reject()
        all_files.append(child)
for directory in all_directories:
    os.chown(directory, uid, gid, follow_symlinks=False)
    os.chmod(directory, 0o2750 if directory == root else 0o700, follow_symlinks=False)
for child in all_files:
    os.chown(child, uid, gid, follow_symlinks=False)
    os.chmod(child, 0o600, follow_symlinks=False)
"""


_REMOVE_HUB_KEYS_SCRIPT = r"""
import os
import stat
import sys

root, *readers = sys.argv[1:]
root_fd = os.open(
    root,
    os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0),
)
reader_descriptors = []
try:
    for reader in readers:
        reader_fd = os.open(
            reader,
            os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0),
            dir_fd=root_fd,
        )
        try:
            metadata = os.stat(
                "reader_session_key", dir_fd=reader_fd, follow_symlinks=False
            )
        except FileNotFoundError:
            metadata = None
        if metadata is not None and (
                not stat.S_ISREG(metadata.st_mode)
                or metadata.st_nlink != 1
                or metadata.st_uid != os.geteuid()
                or stat.S_IMODE(metadata.st_mode) != 0o600
                or metadata.st_size != 32
        ):
            os.close(reader_fd)
            raise SystemExit(3)
        reader_descriptors.append((reader_fd, metadata is not None))
    for reader_fd, present in reader_descriptors:
        if present:
            os.unlink("reader_session_key", dir_fd=reader_fd)
            os.fsync(reader_fd)
    os.fsync(root_fd)
finally:
    for reader_fd, _present in reader_descriptors:
        os.close(reader_fd)
    os.close(root_fd)
"""


_INSPECT_HUB_KEYS_SCRIPT = r"""
import json
import os
import stat
import sys

root, expected_uid_raw, *readers = sys.argv[1:]
expected_uid = int(expected_uid_raw)
if not readers or len(set(readers)) != len(readers) or any(
        reader not in {"cwa", "kavita"} for reader in readers
):
    raise SystemExit(3)
root_fd = os.open(
    root,
    os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0),
)
present = {}
try:
    for reader in readers:
        try:
            reader_fd = os.open(
                reader,
                os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0),
                dir_fd=root_fd,
            )
        except FileNotFoundError:
            present[reader] = False
            continue
        try:
            try:
                metadata = os.stat(
                    "reader_session_key",
                    dir_fd=reader_fd,
                    follow_symlinks=False,
                )
            except FileNotFoundError:
                present[reader] = False
                continue
            if (
                not stat.S_ISREG(metadata.st_mode)
                or metadata.st_nlink != 1
                or metadata.st_uid != expected_uid
                or stat.S_IMODE(metadata.st_mode) != 0o600
                or metadata.st_size != 32
            ):
                raise SystemExit(3)
            present[reader] = True
        finally:
            os.close(reader_fd)
finally:
    os.close(root_fd)
print(json.dumps(present, sort_keys=True, separators=(",", ":")))
"""


_VERIFY_HUB_DATA_SCRIPT = r"""
import os
import stat
import sys

root, *readers = sys.argv[1:]
expected = set(readers)
if not expected or len(expected) != len(readers) or any(
        reader not in {"cwa", "kavita"} for reader in readers
):
    raise SystemExit(3)
root_metadata = os.lstat(root)
if (
    not stat.S_ISDIR(root_metadata.st_mode)
    or stat.S_ISLNK(root_metadata.st_mode)
    or root_metadata.st_uid != 101
    or stat.S_IMODE(root_metadata.st_mode) != 0o2750
):
    raise SystemExit(3)
entries = list(os.scandir(root))
if any(
    entry.name not in expected or not entry.is_dir(follow_symlinks=False)
    for entry in entries
):
    raise SystemExit(3)
if {entry.name for entry in entries} != expected:
    raise SystemExit(3)
for reader in readers:
    directory = os.path.join(root, reader)
    directory_metadata = os.lstat(directory)
    key_metadata = os.lstat(os.path.join(directory, "reader_session_key"))
    if (
        not stat.S_ISDIR(directory_metadata.st_mode)
        or stat.S_ISLNK(directory_metadata.st_mode)
        or directory_metadata.st_uid != 101
        or stat.S_IMODE(directory_metadata.st_mode) != 0o700
        or not stat.S_ISREG(key_metadata.st_mode)
        or key_metadata.st_nlink != 1
        or key_metadata.st_uid != 101
        or stat.S_IMODE(key_metadata.st_mode) != 0o600
        or key_metadata.st_size != 32
    ):
        raise SystemExit(3)
"""


class DockerCommandError(RuntimeError):
    """Docker could not satisfy an operation; command output stays private."""


ADMIN_COMMAND = "/app/bt-admin"
ADMIN_ABI = "1"
ENGINE_LABEL = "io.book-translator.engine"
ADMIN_ABI_LABEL = "io.book-translator.admin-abi"
_ENGINES = {"python", "rust"}


def runtime_image_contract(labels: dict | None) -> tuple[str, tuple[str, ...]]:
    """Return an image's (engine, admin ABI versions) from its labels (ADR-023).

    Unlabeled images are legacy Python images without an admin ABI. One label
    without the other, an unknown engine or a malformed ABI list is rejected.
    """
    labels = labels or {}
    engine = labels.get(ENGINE_LABEL)
    versions = labels.get(ADMIN_ABI_LABEL)
    if engine is None and versions is None:
        return "python", ()
    if (
        engine not in _ENGINES
        or not isinstance(versions, str)
        or not re.fullmatch(r"[1-9][0-9]*( [1-9][0-9]*)*", versions)
    ):
        raise ValueError("runtime image contract labels are invalid")
    abis = tuple(versions.split(" "))
    if len(set(abis)) != len(abis):
        raise ValueError("runtime image contract labels are invalid")
    return engine, abis


class DockerCLI:
    _MIN_RAW_ENV_COMPOSE = (2, 30, 0)

    def __init__(self) -> None:
        # Exact image IDs (and the references and containers inspected to
        # them) that declare admin ABI 1. Only these use bt-admin; anything
        # else keeps the frozen legacy argv, which fails closed on an image
        # without Python. One instance serves one operator operation.
        self._admin_images: dict[str, str] = {}
        self._admin_containers: set[str] = set()

    def _run(
        self,
        arguments: list[str],
        *,
        check: bool = True,
        timeout: int = 120,
    ) -> subprocess.CompletedProcess[str]:
        try:
            result = subprocess.run(
                ["docker", *arguments],
                check=False,
                capture_output=True,
                text=True,
                timeout=timeout,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise DockerCommandError("Docker command could not be executed") from exc
        if check and result.returncode != 0:
            # Compose validation can echo environment values. Do not copy its
            # stdout/stderr into exceptions or logs; operators can rerun the
            # exact documented command locally when deeper diagnostics matter.
            operation = arguments[0] if arguments else "operation"
            raise DockerCommandError(f"Docker {operation} failed")
        return result

    def require_available(self) -> None:
        self._run(["version", "--format", "{{.Server.Version}}"], timeout=20)

    def _inspect(self, kind: str, name: str) -> dict | None:
        if kind == "network":
            arguments = ["network", "inspect", name]
        elif kind == "image":
            arguments = ["image", "inspect", name]
        else:
            arguments = ["container", "inspect", name]
        result = self._run(arguments, check=False, timeout=20)
        if result.returncode != 0:
            # A missing object is normal lifecycle state. Every other failure
            # (daemon outage, permissions, context/TLS failure) is unknown
            # state and must never be flattened into "absent".
            detail = result.stderr.strip().casefold()
            object_name = name.casefold()
            missing_suffixes = {
                "container": (f"no such container: {object_name}",),
                "image": (f"no such image: {object_name}",),
                "network": (
                    f"network {object_name} not found",
                    f"no such network: {object_name}",
                ),
            }[kind]
            if any(
                line.strip().endswith(missing_suffixes)
                for line in detail.splitlines()
            ):
                self._forget(kind, name)
                return None
            raise DockerCommandError(f"Docker {kind} inspect failed")
        try:
            payload = json.loads(result.stdout)
        except json.JSONDecodeError as exc:
            raise DockerCommandError("Docker inspect returned invalid JSON") from exc
        if not isinstance(payload, list) or len(payload) != 1 or not isinstance(payload[0], dict):
            raise DockerCommandError("Docker inspect returned an unexpected shape")
        self._remember(kind, name, payload[0])
        return payload[0]

    def _remember(self, kind: str, name: str, payload: dict) -> None:
        identifier = payload.get("Id")
        if kind == "image":
            self._admin_images.pop(name, None)
            try:
                _engine, abis = runtime_image_contract(
                    (payload.get("Config") or {}).get("Labels")
                )
            except ValueError:
                abis = ()
            if isinstance(identifier, str) and ADMIN_ABI in abis:
                self._admin_images[name] = identifier
                self._admin_images[identifier] = identifier
            elif isinstance(identifier, str):
                self._admin_images.pop(identifier, None)
        elif kind == "container":
            self._admin_containers.discard(name)
            image = payload.get("Image")
            if isinstance(image, str) and self._admin_images.get(image) == image:
                self._admin_containers.add(name)

    def _forget(self, kind: str, name: str) -> None:
        """A missing or rebuilt object must be inspected again before reuse."""
        if kind == "image":
            self._admin_images.pop(name, None)
        elif kind == "container":
            self._admin_containers.discard(name)

    def _admin_image(self, image: str) -> str | None:
        """The inspected immutable image ID when it declares admin ABI 1."""
        return self._admin_images.get(image)

    def _exec(self, container: str, legacy: list[str], operation: list[str]) -> list[str]:
        if container in self._admin_containers:
            return ["exec", container, ADMIN_COMMAND, ADMIN_ABI, *operation]
        return ["exec", container, *legacy]

    def inspect_container(self, name: str) -> dict | None:
        return self._inspect("container", name)

    def inspect_network(self, name: str) -> dict | None:
        return self._inspect("network", name)

    def inspect_image(self, name: str) -> dict | None:
        return self._inspect("image", name)

    def build_image(
        self,
        repository: Path,
        image: str,
        labels: dict[str, str],
        *,
        dockerfile: str = "Dockerfile",
    ) -> None:
        self._forget("image", image)
        revision_labels = tuple(
            labels[key]
            for key in (
                "io.book-translator.revision",
                "io.cwa-translate.revision",
            )
            if key in labels
        )
        if (
            not revision_labels
            or any(
                not re.fullmatch(r"[0-9a-f]{40}", value)
                for value in revision_labels
            )
            or len(set(revision_labels)) != 1
        ):
            raise DockerCommandError("image build requires one exact source revision")
        revision = revision_labels[0]
        git_environment = os.environ.copy()
        git_environment["GIT_NO_REPLACE_OBJECTS"] = "1"
        git_environment["GIT_OPTIONAL_LOCKS"] = "0"
        try:
            archive = subprocess.run(
                [
                    "git",
                    "-c",
                    "core.fsmonitor=false",
                    "-c",
                    "core.untrackedCache=false",
                    "-C",
                    str(repository),
                    "archive",
                    "--format=tar",
                    revision,
                ],
                check=False,
                capture_output=True,
                timeout=120,
                env=git_environment,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise DockerCommandError("Git archive could not be executed") from exc
        if archive.returncode != 0:
            raise DockerCommandError("Git archive failed")
        if dockerfile not in {"Dockerfile", "Dockerfile.rust"}:
            raise DockerCommandError("image build Dockerfile is not supported")
        arguments = ["build", "--pull=false"]
        if dockerfile != "Dockerfile":
            arguments.extend(["--file", dockerfile])
        for key, value in sorted(labels.items()):
            arguments.extend(["--label", f"{key}={value}"])
        arguments.extend(["--tag", image, "-"])
        try:
            result = subprocess.run(
                ["docker", *arguments],
                input=archive.stdout,
                check=False,
                capture_output=True,
                timeout=1800,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise DockerCommandError("Docker build could not be executed") from exc
        if result.returncode != 0:
            raise DockerCommandError("Docker build failed")

    def prepare_data_directory(self, image: str, path: Path) -> None:
        """Give uid 101 ownership while retaining private operator read access."""
        operator_gid = os.getgid()
        admin_image = self._admin_image(image)
        if admin_image is not None:
            self._run(
                [
                    "run", "--rm", "--user", "0:0", "--entrypoint", ADMIN_COMMAND,
                    "--mount", f"type=bind,src={path},dst=/data", admin_image,
                    ADMIN_ABI, "prepare-data", "/data", "101", str(operator_gid),
                ],
                timeout=60,
            )
            return
        self._run(
            [
                "run",
                "--rm",
                "--user",
                "0:0",
                "--entrypoint",
                "/bin/sh",
                "--mount",
                f"type=bind,src={path},dst=/data",
                image,
                "-ec",
                "test -z \"$(find /data -xdev ! -type d ! -type f -print)\"; "
                f"find /data -xdev -type d -exec chown 101:{operator_gid} {{}} \\;; "
                f"find /data -xdev -type f -exec chown 101:{operator_gid} {{}} \\;; "
                "find /data -xdev -type d -exec chmod 2750 {} \\;; "
                "find /data -xdev -type f -exec chmod 0640 {} \\;; "
                f"test \"$(stat -c %u:%g /data)\" = 101:{operator_gid}; "
                "test \"$(stat -c %a /data)\" = 2750",
            ],
            timeout=60,
        )

    def prepare_hub_data_directory(
        self, image: str, path: Path, readers: tuple[str, ...]
    ) -> None:
        """Normalize only the exact per-reader hub trees and private files."""
        if not readers or len(set(readers)) != len(readers) or any(
            reader not in {"cwa", "kavita"} for reader in readers
        ):
            raise DockerCommandError("hub data preparation readers are invalid")
        admin_image = self._admin_image(image)
        if admin_image is not None:
            self._run(
                [
                    "run", "--rm", "--network", "none", "--user", "0:0",
                    "--entrypoint", ADMIN_COMMAND,
                    "--mount", f"type=bind,src={path},dst=/data", admin_image,
                    ADMIN_ABI, "prepare-hub-data", "/data", "101", str(os.getgid()),
                    *readers,
                ],
                timeout=60,
            )
            return
        self._run(
            [
                "run",
                "--rm",
                "--network",
                "none",
                "--user",
                "0:0",
                "--entrypoint",
                "python",
                "--mount",
                f"type=bind,src={path},dst=/data",
                image,
                "-c",
                _PREPARE_HUB_DATA_SCRIPT,
                "/data",
                "101",
                str(os.getgid()),
                *readers,
            ],
            timeout=60,
        )

    def remove_hub_data_credentials(
        self, image: str, path: Path, readers: tuple[str, ...]
    ) -> None:
        """Remove exact private hub session keys, accepting an idempotent retry."""
        if not readers or len(set(readers)) != len(readers) or any(
            reader not in {"cwa", "kavita"} for reader in readers
        ):
            raise DockerCommandError("hub credential readers are invalid")
        admin_image = self._admin_image(image)
        if admin_image is not None:
            self._run(
                [
                    "run", "--rm", "--network", "none", "--user", "101:102",
                    "--read-only", "--cap-drop", "ALL", "--security-opt",
                    "no-new-privileges:true", "--entrypoint", ADMIN_COMMAND,
                    "--mount", f"type=bind,src={path},dst=/data", admin_image,
                    ADMIN_ABI, "remove-hub-keys", "/data", *readers,
                ],
                timeout=60,
            )
            return
        self._run(
            [
                "run",
                "--rm",
                "--network",
                "none",
                "--user",
                "101:102",
                "--read-only",
                "--cap-drop",
                "ALL",
                "--security-opt",
                "no-new-privileges:true",
                "--entrypoint",
                "python",
                "--mount",
                f"type=bind,src={path},dst=/data",
                image,
                "-c",
                _REMOVE_HUB_KEYS_SCRIPT,
                "/data",
                *readers,
            ],
            timeout=60,
        )

    def inspect_hub_data_credentials(
        self, image: str, path: Path, readers: tuple[str, ...]
    ) -> dict[str, bool]:
        """Return exact key presence without host traversal of private trees."""
        if not readers or len(set(readers)) != len(readers) or any(
            reader not in {"cwa", "kavita"} for reader in readers
        ):
            raise DockerCommandError("hub credential readers are invalid")
        admin_image = self._admin_image(image)
        if admin_image is not None:
            arguments = [
                "run", "--rm", "--network", "none", "--user", "101:102",
                "--read-only", "--cap-drop", "ALL", "--security-opt",
                "no-new-privileges:true", "--entrypoint", ADMIN_COMMAND, "--mount",
                f"type=bind,src={path},dst=/data,readonly", admin_image,
                ADMIN_ABI, "inspect-hub-keys", "/data", "101", *readers,
            ]
        else:
            arguments = [
                "run", "--rm", "--network", "none", "--user", "101:102",
                "--read-only", "--cap-drop", "ALL", "--security-opt",
                "no-new-privileges:true", "--entrypoint", "python", "--mount",
                f"type=bind,src={path},dst=/data,readonly", image, "-c",
                _INSPECT_HUB_KEYS_SCRIPT, "/data", "101", *readers,
            ]
        result = self._run(arguments, timeout=60)
        try:
            payload = json.loads(result.stdout)
        except json.JSONDecodeError as exc:
            raise DockerCommandError(
                "hub credential inspection returned invalid JSON"
            ) from exc
        if (
            not isinstance(payload, dict)
            or set(payload) != set(readers)
            or any(type(payload[reader]) is not bool for reader in readers)
        ):
            raise DockerCommandError(
                "hub credential inspection returned an unexpected shape"
            )
        return {reader: payload[reader] for reader in readers}

    def verify_hub_data_directory(
        self, image: str, path: Path, readers: tuple[str, ...]
    ) -> None:
        """Verify private hub ownership and keys without reading their values."""
        if not readers or len(set(readers)) != len(readers) or any(
            reader not in {"cwa", "kavita"} for reader in readers
        ):
            raise DockerCommandError("hub data verification readers are invalid")
        admin_image = self._admin_image(image)
        if admin_image is not None:
            arguments = [
                "run", "--rm", "--network", "none", "--user", "101:102",
                "--read-only", "--cap-drop", "ALL", "--security-opt",
                "no-new-privileges:true", "--entrypoint", ADMIN_COMMAND, "--mount",
                f"type=bind,src={path},dst=/data,readonly", admin_image,
                ADMIN_ABI, "verify-hub-data", "/data", *readers,
            ]
        else:
            arguments = [
                "run", "--rm", "--network", "none", "--user", "101:102",
                "--read-only", "--cap-drop", "ALL", "--security-opt",
                "no-new-privileges:true", "--entrypoint", "python", "--mount",
                f"type=bind,src={path},dst=/data,readonly", image, "-c",
                _VERIFY_HUB_DATA_SCRIPT, "/data", *readers,
            ]
        self._run(arguments, timeout=60)

    def remove_data_credential(self, image: str, path: Path, filename: str) -> None:
        """Remove one exact API-owned credential from a retained data bind."""
        if filename != "reader_session_key":
            raise DockerCommandError("unsupported managed credential name")
        admin_image = self._admin_image(image)
        if admin_image is not None:
            self._run(
                [
                    "run", "--rm", "--network", "none", "--user", "101:102",
                    "--read-only", "--cap-drop", "ALL", "--security-opt",
                    "no-new-privileges:true", "--entrypoint", ADMIN_COMMAND,
                    "--mount", f"type=bind,src={path},dst=/data", admin_image,
                    ADMIN_ABI, "remove-credential", "/data", filename,
                ],
                timeout=30,
            )
            return
        script = (
            "import os,stat,sys;"
            "d=os.open('/data',os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW);"
            "s=os.stat(sys.argv[1],dir_fd=d,follow_symlinks=False);"
            "ok=stat.S_ISREG(s.st_mode) and s.st_nlink==1 and s.st_uid==os.geteuid() "
            "and stat.S_IMODE(s.st_mode)==0o600 and s.st_size==32;"
            "ok or sys.exit(3);"
            "os.unlink(sys.argv[1],dir_fd=d);os.fsync(d);os.close(d)"
        )
        self._run(
            [
                "run",
                "--rm",
                "--network",
                "none",
                "--user",
                "101:102",
                "--read-only",
                "--cap-drop",
                "ALL",
                "--security-opt",
                "no-new-privileges:true",
                "--entrypoint",
                "python",
                "--mount",
                f"type=bind,src={path},dst=/data",
                image,
                "-c",
                script,
                filename,
            ],
            timeout=30,
        )

    def prepare_migration_source(self, image: str, path: Path) -> None:
        """Grant the invoking operator private checkpoint access to stopped v2.1.4 data."""
        operator_gid = os.getgid()
        self._run(
            [
                "run",
                "--rm",
                "--user",
                "0:0",
                "--entrypoint",
                "/bin/sh",
                "--mount",
                f"type=bind,src={path},dst=/data",
                image,
                "-ec",
                "test -z \"$(find /data -xdev ! -type d ! -type f -print)\"; "
                f"find /data -xdev -type d -exec chgrp {operator_gid} {{}} \\;; "
                f"find /data -xdev -type f -exec chgrp {operator_gid} {{}} \\;; "
                "find /data -xdev -type d -exec chmod 2770 {} \\;; "
                "find /data -xdev -type f -exec chmod 0660 {} \\;; "
                f"test \"$(stat -c %g /data)\" = {operator_gid}; "
                "test \"$(stat -c %a /data)\" = 2770",
            ],
            timeout=60,
        )

    # Engine-switch data protection (ADR-025). These run busybox /bin/sh from an
    # exact local image ID of either engine (both ship the pinned busybox), on a
    # quiesced data directory, without network access. They are operator
    # helpers like prepare_migration_source, not part of the admin ABI.
    _MANIFEST_SCRIPT = (
        "cd /data; "
        "test -z \"$(find . -xdev ! -type d ! -type f -print)\"; "
        "stat -c 'd %a %u %g %h 0 - %n' .; "
        "find . -xdev -mindepth 1 -type d -exec stat -c 'd %a %u %g %h 0 - %n' {} +; "
        "find . -xdev -type f SIDECARS -exec sh -ec 'for f do "
        "set -- $(stat -c \"%a %u %g %h %s\" \"$f\") $(sha256sum \"$f\"); "
        "echo \"f $1 $2 $3 $4 $5 $6 $f\"; done' sh {} +"
    )
    _DATA_HELPER = (
        "run", "--rm", "--network", "none", "--user", "0:0",
        "--security-opt", "no-new-privileges:true", "--cap-drop", "ALL",
        "--cap-add", "CHOWN", "--cap-add", "DAC_OVERRIDE", "--cap-add", "FOWNER",
        # Keeps setgid on restored directories whose group root is not in.
        "--cap-add", "FSETID",
        "--entrypoint", "/bin/sh",
    )

    def data_manifest(self, image_id: str, path: Path) -> str:
        """Every entry's type, mode, owner, links, size and SHA-256 (read-only)."""
        result = self._run(
            [
                *self._DATA_HELPER,
                "--mount", f"type=bind,src={path},dst=/data,readonly",
                image_id, "-ec",
                # The target may be running: transient SQLite sidecars are
                # skipped so one vanishing mid-listing cannot fail the check.
                self._MANIFEST_SCRIPT.replace(
                    "SIDECARS",
                    "! -name '*.db-wal' ! -name '*.db-shm' ! -name '*.db-journal'",
                ),
            ],
            timeout=600,
        )
        return result.stdout

    def snapshot_data(self, image_id: str, path: Path, destination: Path) -> str:
        """Record the manifest, then copy the quiesced tree to a private work copy.

        The copy is owned by the invoking operator with modes 0700/0600, so the
        operator can verify and check it without reading the live data.
        """
        parent, name = destination.parent, destination.name
        if not re.fullmatch(r"[a-z0-9-]+\.partial", name):
            raise DockerCommandError("snapshot work name is invalid")
        owner = f"{os.geteuid()}:{os.getegid()}"
        result = self._run(
            [
                *self._DATA_HELPER,
                "--mount", f"type=bind,src={path},dst=/data,readonly",
                "--mount", f"type=bind,src={parent},dst=/snapshot",
                image_id, "-ec",
                self._MANIFEST_SCRIPT.replace(" SIDECARS", "") + "; "
                f"test ! -e /snapshot/{name}; "
                f"cp -a /data /snapshot/{name}; "
                f"chown -R {owner} /snapshot/{name}; "
                f"find /snapshot/{name} -type d -exec chmod 0700 {{}} +; "
                f"find /snapshot/{name} -type f -exec chmod 0600 {{}} +",
            ],
            timeout=1800,
        )
        return result.stdout

    def restore_data(
        self,
        image_id: str,
        path: Path,
        snapshot: Path,
        ownership: list[tuple[str, str, str, str]],
    ) -> None:
        """Replace the data tree with a verified snapshot and recorded ownership.

        ``ownership`` lists (mode, uid, gid, relative path) for every snapshot
        entry, root first, as recorded before the switch.
        """
        arguments: list[str] = []
        for mode, uid, gid, relative in ownership:
            if (
                not re.fullmatch(r"[0-7]{3,4}", mode)
                or not uid.isdigit()
                or not gid.isdigit()
                or not re.fullmatch(r"\.(/(?!\.\.?(?:/|$))[A-Za-z0-9._-]+)*", relative)
            ):
                raise DockerCommandError("snapshot ownership record is invalid")
            arguments.extend([mode, uid, gid, relative])
        self._run(
            [
                *self._DATA_HELPER,
                "--mount", f"type=bind,src={path},dst=/data",
                "--mount", f"type=bind,src={snapshot},dst=/snapshot,readonly",
                image_id, "-ec",
                "cd /data; "
                "find . -xdev -mindepth 1 -maxdepth 1 -exec rm -rf {} +; "
                "cp -a /snapshot/. /data/; "
                "while [ $# -gt 0 ]; do "
                "chown \"$2:$3\" \"$4\"; chmod \"$1\" \"$4\"; shift 4; done",
                "sh", *arguments,
            ],
            timeout=1800,
        )

    def probe_http(self, container: str, url: str) -> None:
        """Prove one exact runtime container can reach a non-5xx endpoint."""
        script = (
            "import sys,urllib.error,urllib.request;"
            "NoRedirect=type('NoRedirect',(urllib.request.HTTPRedirectHandler,),"
            "{'redirect_request':lambda self,*args,**kwargs:None});"
            "opener=urllib.request.build_opener(NoRedirect);code=0;"
            "\ntry:\n r=opener.open(sys.argv[1],timeout=5);code=r.status;r.close()"
            "\nexcept urllib.error.HTTPError as exc:\n code=exc.code"
            "\nexcept Exception:\n sys.exit(2)"
            "\nsys.exit(0 if 100 <= code < 500 else 3)"
        )
        self._run(
            self._exec(container, ["python", "-c", script, url], ["probe-http", url]),
            timeout=15,
        )

    def probe_auth(self, container: str, url: str) -> None:
        """Prove an auth authority fails closed without credentials."""
        script = (
            "import sys,urllib.error,urllib.request;"
            "NoRedirect=type('NoRedirect',(urllib.request.HTTPRedirectHandler,),"
            "{'redirect_request':lambda self,*args,**kwargs:None});"
            "opener=urllib.request.build_opener(NoRedirect);code=0;"
            "\ntry:\n r=opener.open(sys.argv[1],timeout=5);code=r.status;r.close()"
            "\nexcept urllib.error.HTTPError as exc:\n code=exc.code"
            "\nexcept Exception:\n sys.exit(2)"
            "\nsys.exit(0 if code in (401,403) or 300 <= code < 400 else 3)"
        )
        self._run(
            self._exec(container, ["python", "-c", script, url], ["probe-auth", url]),
            timeout=15,
        )

    def probe_reader_auth(self, container: str, reader: str, url: str) -> None:
        """Prove the exact native-reader authority is reachable but unauthenticated."""
        if reader not in {"cwa", "kavita"}:
            raise DockerCommandError("reader auth probe type is invalid")
        script = (
            "import sys,urllib.error,urllib.request;"
            "NoRedirect=type('NoRedirect',(urllib.request.HTTPRedirectHandler,),"
            "{'redirect_request':lambda self,*args,**kwargs:None});"
            "opener=urllib.request.build_opener(NoRedirect);code=0;kind='';"
            "\ntry:\n r=opener.open(sys.argv[2],timeout=5);code=r.status;"
            "kind=r.headers.get_content_type();r.read(4097);r.close()"
            "\nexcept urllib.error.HTTPError as exc:\n code=exc.code;"
            "kind=exc.headers.get_content_type()"
            "\nexcept Exception:\n sys.exit(2)"
            "\nreader=sys.argv[1];"
            "ok=(code in (401,403) or 300 <= code < 400);"
            "ok=ok or (reader=='cwa' and code==200 and kind=='text/html');"
            "sys.exit(0 if ok else 3)"
        )
        self._run(
            self._exec(
                container,
                ["python", "-c", script, reader, url],
                ["probe-reader-auth", reader, url],
            ),
            timeout=15,
        )

    def probe_image_version(self, image_id: str, expected_version: str) -> None:
        """Read VERSION from one immutable, network-isolated image ID."""
        script = (
            "from pathlib import Path;import sys;"
            "value=Path('/app/VERSION').read_text(encoding='utf-8').strip();"
            "sys.exit(0 if value == sys.argv[1] else 3)"
        )
        admin_image = self._admin_image(image_id)
        if admin_image is not None:
            self._run(
                [
                    "run", "--rm", "--network", "none", "--read-only", "--cap-drop",
                    "ALL", "--security-opt", "no-new-privileges:true",
                    "--entrypoint", ADMIN_COMMAND, admin_image,
                    ADMIN_ABI, "image-version", expected_version,
                ],
                timeout=30,
            )
            return
        self._run(
            [
                "run",
                "--rm",
                "--network",
                "none",
                "--read-only",
                "--cap-drop",
                "ALL",
                "--security-opt",
                "no-new-privileges:true",
                "--entrypoint",
                "python",
                image_id,
                "-c",
                script,
                expected_version,
            ],
            timeout=30,
        )

    def probe_sqlite(self, container: str, database_path: str) -> None:
        """Open and quick-check the cache as the unprivileged runtime user."""
        script = (
            "import sqlite3,sys;"
            "\ntry:\n"
            " db=sqlite3.connect('file:'+sys.argv[1]+'?mode=ro',uri=True,timeout=5);"
            " db.execute('PRAGMA query_only=ON');"
            " row=db.execute('PRAGMA quick_check').fetchone();db.close()"
            "\nexcept Exception:\n sys.exit(2)"
            "\nsys.exit(0 if row == ('ok',) else 3)"
        )
        self._run(
            self._exec(
                container,
                ["python", "-c", script, database_path],
                ["probe-sqlite", database_path],
            ),
            timeout=30,
        )

    def probe_providers(self, container: str) -> None:
        """Require every configured translation backend to pass its deep probe."""
        script = (
            "import sys;"
            "from translator import check_backend_health,create_work_budget;"
            "health=check_backend_health(create_work_budget());"
            "ok=bool(health) and all(item.get('status')=='ok' "
            "for item in health.values());"
            "sys.exit(0 if ok else 3)"
        )
        self._run(
            self._exec(container, ["python", "-c", script], ["probe-providers"]),
            timeout=120,
        )

    def probe_hub_providers(self, container: str) -> None:
        """Probe each reader-specific provider inside one universal hub."""
        self._run(
            self._exec(
                container,
                ["python", "/app/hub_runtime.py", "--healthcheck-providers"],
                ["probe-hub-providers"],
            ),
            timeout=240,
        )

    def compose_validate(self, document: Path, project: str) -> None:
        version = self._run(
            ["compose", "version", "--short"], timeout=20
        ).stdout.strip()
        match = re.match(r"^v?(\d+)\.(\d+)\.(\d+)", version)
        if (
            match is None
            or tuple(int(part) for part in match.groups())
            < self._MIN_RAW_ENV_COMPOSE
        ):
            raise DockerCommandError(
                "Docker Compose 2.30.0 or newer is required for raw private env files"
            )
        self._run(
            ["compose", "--project-name", project, "--file", str(document), "config", "--quiet"],
            timeout=60,
        )

    def compose_up(self, document: Path, project: str) -> None:
        self._run(
            [
                "compose",
                "--project-name",
                project,
                "--file",
                str(document),
                "up",
                "--detach",
                "--no-build",
                "--pull",
                "never",
            ],
            timeout=300,
        )

    def compose_recreate_service(
        self, document: Path, project: str, service: str
    ) -> None:
        if service != "api":
            raise DockerCommandError("provider reconfigure may replace only api")
        self._run(
            [
                "compose",
                "--project-name",
                project,
                "--file",
                str(document),
                "up",
                "--detach",
                "--no-deps",
                "--force-recreate",
                "--pull",
                "never",
                service,
            ],
            timeout=300,
        )

    def compose_down(
        self, document: Path, project: str, timeout_seconds: int = 20
    ) -> None:
        self._run(
            [
                "compose",
                "--project-name",
                project,
                "--file",
                str(document),
                "down",
                "--timeout",
                str(timeout_seconds),
            ],
            timeout=max(120, timeout_seconds + 30),
        )

    def wait_healthy(self, names: list[str], timeout_seconds: int) -> None:
        deadline = time.monotonic() + timeout_seconds
        while time.monotonic() < deadline:
            all_healthy = True
            for name in names:
                container = self.inspect_container(name)
                if container is None:
                    raise DockerCommandError(f"container {name} disappeared during startup")
                state = container.get("State", {})
                if state.get("Status") in {"dead", "exited", "removing"}:
                    raise DockerCommandError(f"container {name} stopped during startup")
                if state.get("Health", {}).get("Status") != "healthy":
                    all_healthy = False
            if all_healthy:
                return
            time.sleep(1)
        raise DockerCommandError("containers did not become healthy before the deadline")

    def create_network(
        self, name: str, labels: dict[str, str], *, internal: bool
    ) -> None:
        arguments = ["network", "create", "--driver", "bridge"]
        if internal:
            arguments.append("--internal")
        for key, value in sorted(labels.items()):
            arguments.extend(["--label", f"{key}={value}"])
        arguments.append(name)
        self._run(arguments, timeout=60)

    def create_container(self, spec) -> None:
        arguments = [
            "create",
            "--name",
            spec.name,
            "--stop-timeout",
            str(spec.stop_seconds),
            "--network",
            spec.primary_network,
            "--env-file",
            str(spec.env_file),
            "--user",
            "101:102",
            "--read-only",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges:true",
            "--restart",
            "unless-stopped",
        ]
        if spec.role == "proxy":
            arguments.extend(["--stop-signal", "SIGQUIT"])
        if spec.network_alias:
            arguments.extend(["--network-alias", spec.network_alias])
        if spec.role == "api":
            arguments.extend(
                [
                    "--tmpfs",
                    "/tmp:rw,noexec,nosuid,size=64m,uid=101,gid=102,mode=700",
                    "--pids-limit",
                    "256",
                    "--memory",
                    "1g",
                    "--cpus",
                    "2",
                    "--add-host",
                    "host.docker.internal:host-gateway",
                    "--mount",
                    f"type=bind,src={spec.data_dir},dst=/app/data",
                ]
            )
        else:
            arguments.extend(
                [
                    "--tmpfs",
                    "/tmp:rw,noexec,nosuid,size=64m,uid=101,gid=102,mode=700",
                    "--pids-limit",
                    "64",
                    "--memory",
                    "128m",
                    "--cpus",
                    "0.5",
                ]
            )
        if spec.publish_port is not None:
            arguments.extend(["--publish", f"{spec.publish_port}:8080/tcp"])
        for key, value in sorted(spec.labels.items()):
            arguments.extend(["--label", f"{key}={value}"])
        arguments.append(spec.image)
        self._run(arguments, timeout=120)

    def create_hub_container(self, spec) -> None:
        """Create the schema-3 universal container without a shell."""
        arguments = [
            "create",
            "--name",
            spec.name,
            "--stop-timeout",
            str(spec.stop_seconds),
            "--network",
            spec.primary_network,
            "--env-file",
            str(spec.env_file),
            "--user",
            "101:102",
            "--read-only",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges:true",
            "--restart",
            "unless-stopped",
            "--tmpfs",
            "/tmp:rw,noexec,nosuid,size=128m,uid=101,gid=102,mode=700",
            "--pids-limit",
            "384",
            "--memory",
            "2g",
            "--cpus",
            "2.5",
            "--add-host",
            "host.docker.internal:host-gateway",
            "--mount",
            f"type=bind,src={spec.data_dir},dst=/app/data",
        ]
        for published, target in spec.ports:
            arguments.extend(["--publish", f"{published}:{target}/tcp"])
        for key, value in sorted(spec.labels.items()):
            arguments.extend(["--label", f"{key}={value}"])
        arguments.append(spec.image)
        self._run(arguments, timeout=120)

    def connect_network(self, network: str, container: str) -> None:
        self._run(["network", "connect", network, container], timeout=60)

    def start_container(self, name: str) -> None:
        self._run(["start", name], timeout=60)

    def stop_container(self, name: str, timeout_seconds: int = 30) -> None:
        self._run(
            ["stop", "--time", str(timeout_seconds), name],
            timeout=timeout_seconds + 30,
        )

    def remove_container(self, name: str) -> None:
        self._run(["rm", "--force", name], timeout=60)

    def remove_network(self, name: str) -> None:
        self._run(["network", "rm", name], timeout=60)
