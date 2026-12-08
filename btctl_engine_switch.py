"""Journaled cross-revision runtime engine switch and rollback (ADR-025).

``switch-engine`` moves one active split or hub install to this checkout's
revision with the chosen engine; ``rollback-engine`` returns it to the exact
image and state recorded before that switch. Both keep the install ID, the data
directory and its keys, and recreate only the runtime containers (and the split
private network). Each transition quiesces the runtime, records an ownership
manifest, takes a private snapshot and checks every cache database before any
runtime object is replaced. The state directory keeps only v2 entries.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from btctl_compose import (
    ComposeInstaller,
    InstallError,
    _compose_api_environment,
    _compose_environment_text,
    _compose_proxy_environment,
    _probe_runtime_dependencies,
    _verify_identity_edge_artifact,
    _verify_private_network,
    _write_private_json as _write_compose_json,
    _write_private_text,
    render_compose,
)
from btctl_core import (
    DeploymentPlan,
    DeploymentState,
    InstallConfig,
    OperationLock,
    ReleaseIdentity,
    StateStore,
    _fsync_directory,
)
from btctl_docker import runtime_image_contract
from btctl_engine import EngineJournalStore, TARGET_ACTIVE
from btctl_hub import (
    HubInstallConfig,
    HubInstaller,
    HubPlan,
    HubState,
    HubStateStore,
    _write_private_environment,
    _write_private_json as _write_hub_json,
    render_hub_compose,
)
from btctl_lifecycle import _make_tree_durable
from btctl_unraid import (
    UnraidInstaller,
    _environment_text,
    _write_private,
    render_templates,
)


KNOWN_TABLES = frozenset({"translations_v2", "glossary_v1", "feedback_v1"})
# Both engines create the /cache/cleanup credential and its lock on first use,
# so they may appear after a switch; once present they keep their bytes.
_LAZY_ENTRIES = frozenset({"cleanup_token", "cleanup_token.lock"})
_SIDECARS = ("-wal", "-shm", "-journal")
_PATH_RE = re.compile(r"^\.(/[A-Za-z0-9._-]+)*$")
_SPLIT_ARTIFACTS = (
    "state.json",
    "deployment.compose.json",
    "api.env",
    "proxy.env",
    "api.template.xml",
    "proxy.template.xml",
)
_HUB_ARTIFACTS = ("state.json", "deployment.hub.compose.json", "hub.env")


@dataclass(frozen=True, slots=True)
class Entry:
    kind: str
    mode: str
    uid: str
    gid: str
    nlink: int
    size: int
    sha256: str
    path: str

    def to_list(self) -> list[object]:
        return [self.kind, self.mode, self.uid, self.gid, self.nlink,
                self.size, self.sha256, self.path]


def parse_manifest(text: str) -> dict[str, Entry]:
    """Parse the data helper's manifest; anything unexpected is refused."""
    entries: dict[str, Entry] = {}
    for line in text.splitlines():
        fields = line.split(" ")
        if len(fields) != 8:
            raise InstallError("data manifest line is malformed")
        kind, mode, uid, gid, nlink, size, digest, path = fields
        if (
            kind not in {"d", "f"}
            or not re.fullmatch(r"[0-7]{1,4}", mode)
            or not uid.isdigit()
            or not gid.isdigit()
            or not nlink.isdigit()
            or not size.isdigit()
            or not _PATH_RE.fullmatch(path)
            or path in entries
            or (kind == "f" and not re.fullmatch(r"[0-9a-f]{64}", digest))
            or (kind == "d" and digest != "-")
        ):
            raise InstallError("data manifest entry is malformed")
        entries[path] = Entry(kind, mode.lstrip("0") or "0", uid, gid,
                              int(nlink), int(size), digest, path)
    if "." not in entries or entries["."].kind != "d":
        raise InstallError("data manifest has no root directory")
    return entries


def _entries(records: list[list[Any]]) -> dict[str, Entry]:
    return {
        str(item[7]): Entry(str(item[0]), str(item[1]), str(item[2]), str(item[3]),
                            int(item[4]), int(item[5]), str(item[6]), str(item[7]))
        for item in records
    }


def _is_database(path: str) -> bool:
    return path.endswith(".db")


def _is_sidecar(path: str) -> bool:
    return any(path.endswith(".db" + suffix) for suffix in _SIDECARS)


def ownership_problems(before: dict[str, Entry], after: dict[str, Entry]) -> list[str]:
    """Differences other than database contents and SQLite sidecars."""
    problems: list[str] = []
    for path in sorted(set(before) | set(after)):
        if _is_sidecar(path):
            continue
        old, new = before.get(path), after.get(path)
        if old is None:
            if path.rsplit("/", 1)[-1] not in _LAZY_ENTRIES:
                problems.append(f"unknown data entry {path}")
            continue
        if new is None:
            problems.append(f"data entry {path} is missing")
            continue
        if (old.kind, old.mode, old.uid, old.gid) != (new.kind, new.mode, new.uid, new.gid):
            problems.append(f"data entry {path} ownership or mode changed")
        if new.kind == "f" and new.nlink != 1:
            problems.append(f"data entry {path} has extra hard links")
        if new.kind == "f" and not _is_database(path) and old.sha256 != new.sha256:
            problems.append(f"key file {path} changed")
    return problems


def host_manifest(root: Path) -> dict[str, Entry]:
    """The operator-side manifest of a private snapshot copy."""
    entries: dict[str, Entry] = {}

    def add(path: Path, relative: str) -> None:
        metadata = path.lstat()
        if stat.S_ISDIR(metadata.st_mode):
            kind, digest = "d", "-"
        elif stat.S_ISREG(metadata.st_mode):
            kind = "f"
            hasher = hashlib.sha256()
            with path.open("rb") as handle:
                while chunk := handle.read(1024 * 1024):
                    hasher.update(chunk)
            digest = hasher.hexdigest()
        else:
            raise InstallError("snapshot copy must contain only directories and files")
        entries[relative] = Entry(kind, format(stat.S_IMODE(metadata.st_mode), "o"),
                                  str(metadata.st_uid), str(metadata.st_gid),
                                  metadata.st_nlink, metadata.st_size if kind == "f" else 0,
                                  digest, relative)

    add(root, ".")
    for path in sorted(root.rglob("*")):
        add(path, "./" + path.relative_to(root).as_posix())
    return entries


def _same_content(source: dict[str, Entry], copy_: dict[str, Entry]) -> bool:
    return set(source) == set(copy_) and all(
        source[path].kind == copy_[path].kind
        and source[path].sha256 == copy_[path].sha256
        and (source[path].kind == "d" or source[path].size == copy_[path].size)
        for path in source
    )


def check_database(path: Path, allowed_tables: frozenset[str] | None) -> list[str]:
    """Checkpoint and verify one private copy; return its table names."""
    try:
        connection = sqlite3.connect(path, timeout=10)
        try:
            result = connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            if not result or result[0] != 0 or result[1] != result[2]:
                raise InstallError("SQLite WAL checkpoint did not complete")
            if connection.execute("PRAGMA integrity_check").fetchone() != ("ok",):
                raise InstallError("SQLite integrity check failed")
            if connection.execute("PRAGMA user_version").fetchone() != (2,):
                raise InstallError("cache database is not schema version 2")
            tables = sorted(
                row[0]
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table' "
                    "AND name NOT LIKE 'sqlite_%'"
                )
            )
        finally:
            connection.close()
    except sqlite3.Error as exc:
        raise InstallError("SQLite integrity check failed") from exc
    if allowed_tables is not None and not set(tables) <= allowed_tables:
        raise InstallError("cache database contains unknown tables")
    return tables


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _read_private_bytes(path: Path) -> bytes:
    metadata = path.lstat()
    if (
        not stat.S_ISREG(metadata.st_mode)
        or metadata.st_nlink != 1
        or metadata.st_uid != os.geteuid()
        or stat.S_IMODE(metadata.st_mode) != 0o600
    ):
        raise InstallError(f"managed artifact {path.name} is not one private owned file")
    return path.read_bytes()


def _write_private_bytes(path: Path, data: bytes) -> None:
    if path.is_symlink():
        raise InstallError("managed artifact must not be a symbolic link")
    temporary = path.with_name(f".{path.name}.engine-restore")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        _fsync_directory(path.parent)
    except BaseException:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise


class _Runtime:
    """Topology-specific runtime handling; see _SplitRuntime and _HubRuntime."""

    topology = ""
    artifacts: tuple[str, ...] = ()

    def __init__(self, docker, health_timeout_seconds: int):
        self.docker = docker
        self.health_timeout_seconds = health_timeout_seconds

    def plan(self, config) -> Any:
        raise NotImplementedError


class _SplitRuntime(_Runtime):
    topology = "split"
    artifacts = _SPLIT_ARTIFACTS

    def plan(self, config: InstallConfig) -> DeploymentPlan:
        return DeploymentPlan.from_config(config)

    def store(self, config) -> StateStore:
        return StateStore(Path(config.state_dir))

    def load_state(self, config) -> DeploymentState:
        return self.store(config).load()

    def state_from_payload(self, payload: dict) -> DeploymentState:
        return DeploymentState.from_dict(payload)

    def save_state(self, config, state: DeploymentState) -> None:
        self.store(config).save(state)

    def artifact_paths(self, config, plan) -> dict[str, Path]:
        paths = {name: Path(config.state_dir) / name for name in self.artifacts}
        if config.install_profile == "unraid":
            for role in ("api", "proxy"):
                paths[f"unraid-{role}.xml"] = Path(str(plan.resources[f"{role}_template"]["path"]))
        return paths

    def roles(self, plan) -> list[tuple[str, str]]:
        return [(role, str(plan.resources[role]["name"])) for role in ("proxy", "api")]

    def running_image_id(self, config, plan, state) -> str:
        images = set()
        for role, name in self.roles(plan):
            container = self.docker.inspect_container(name)
            if container is None or container.get("Id") != state.resources[role].get("id"):
                raise InstallError(f"{role} runtime does not match deployment state")
            images.add(container.get("Image"))
        if len(images) != 1:
            raise InstallError("runtime roles do not share one image")
        return str(images.pop())

    def verify_owned(self, config, plan, install_id: str, revisions: set[str]) -> None:
        for role, name in self.roles(plan):
            container = self.docker.inspect_container(name)
            if container is None:
                continue
            labels = container.get("Config", {}).get("Labels", {}) or {}
            if (
                labels.get("io.book-translator.managed-by") != "btctl"
                or labels.get("io.book-translator.install-id") != install_id
                or labels.get("io.book-translator.role") != role
                or labels.get("io.book-translator.revision") not in revisions
            ):
                raise InstallError(f"{role} container ownership evidence has drifted")
        name = str(plan.resources["private_network"]["name"])
        network = self.docker.inspect_network(name)
        if network is not None:
            labels = network.get("Labels") or {}
            if (
                labels.get("io.book-translator.managed-by") != "btctl"
                or labels.get("io.book-translator.install-id") != install_id
            ):
                raise InstallError("private network ownership evidence has drifted")

    def stop(self, plan) -> None:
        for _role, name in self.roles(plan):
            container = self.docker.inspect_container(name)
            if container is not None and container.get("State", {}).get("Status") == "running":
                self.docker.stop_container(name)

    def restart_stopped(self, plan) -> None:
        for _role, name in reversed(self.roles(plan)):
            self.docker.start_container(name)
            self.docker.wait_healthy([name], self.health_timeout_seconds)

    def remove(self, config, plan, install_id: str, revisions: set[str]) -> None:
        self.verify_owned(config, plan, install_id, revisions)
        for _role, name in self.roles(plan):
            if self.docker.inspect_container(name) is not None:
                self.docker.remove_container(name)
                if self.docker.inspect_container(name) is not None:
                    raise InstallError(f"container {name} removal did not complete")
        name = str(plan.resources["private_network"]["name"])
        if self.docker.inspect_network(name) is not None:
            self.docker.remove_network(name)
            if self.docker.inspect_network(name) is not None:
                raise InstallError("private network removal did not complete")

    def write_target_artifacts(self, config, plan, install_id: str) -> None:
        state_dir = Path(config.state_dir)
        if config.install_profile == "compose-existing":
            _write_private_text(state_dir / "api.env", _compose_environment_text(
                _compose_api_environment(config, install_id)))
            _write_private_text(state_dir / "proxy.env", _compose_environment_text(
                _compose_proxy_environment(config)))
            _write_compose_json(state_dir / "deployment.compose.json",
                                render_compose(config, plan, install_id))
            self.docker.compose_validate(state_dir / "deployment.compose.json",
                                         config.install_name)
            return
        _write_private(state_dir / "api.env", _environment_text({
            **config.api_environment(),
            "BT_ROLE": "api",
            **({"BT_READER_CONNECTOR_ID": install_id} if config.uses_reader_session else {}),
        }))
        _write_private(state_dir / "proxy.env", _environment_text({
            **config.proxy_environment(),
            "BT_ROLE": "proxy",
            "BT_API_UPSTREAM": "http://translator-api:8390",
        }))
        for role, source in render_templates(config, plan).items():
            _write_private(state_dir / f"{role}.template.xml", source)

    def create(self, config, plan, install_id: str) -> None:
        state_dir = Path(config.state_dir)
        if config.install_profile == "compose-existing":
            self.docker.compose_up(state_dir / "deployment.compose.json", config.install_name)
            names = [name for _role, name in reversed(self.roles(plan))]
            self.docker.wait_healthy(names, self.health_timeout_seconds)
            return
        UnraidInstaller(self.docker, health_timeout_seconds=self.health_timeout_seconds)._create_runtime(
            config, plan, install_id, state_dir / "api.env", state_dir / "proxy.env", []
        )

    def verify_target(self, config, plan, install_id: str, image_id: str) -> dict:
        _probe_runtime_dependencies(self.docker, config, plan)
        verifier = ComposeInstaller(self.docker)
        resources = copy.deepcopy(plan.resources)
        for role in ("api", "proxy"):
            container_id, _ = verifier._verify_container(config, plan, install_id, role, image_id)
            resources[role]["id"] = container_id
        network = self.docker.inspect_network(str(plan.resources["private_network"]["name"]))
        resources["private_network"]["id"] = _verify_private_network(config, install_id, network)
        _verify_identity_edge_artifact(config, plan, resources)
        if config.install_profile == "unraid":
            for role, source in render_templates(config, plan).items():
                target = Path(str(plan.resources[f"{role}_template"]["path"]))
                _write_private(target, source, private_parent=False)
                resources[f"{role}_template"]["sha256"] = _sha256(source.encode("utf-8"))
        return resources

    def runtime_ids(self, plan, install_id: str, image_id: str) -> dict[str, str]:
        ids: dict[str, str] = {}
        for role, name in self.roles(plan):
            container = self.docker.inspect_container(name)
            if (
                container is None
                or container.get("Image") != image_id
                or container.get("State", {}).get("Health", {}).get("Status") != "healthy"
                or (container.get("Config", {}).get("Labels") or {}).get(
                    "io.book-translator.install-id") != install_id
            ):
                raise InstallError(f"restored {role} runtime is not the recorded healthy image")
            ids[role] = str(container["Id"])
        network = self.docker.inspect_network(str(plan.resources["private_network"]["name"]))
        if network is None or not isinstance(network.get("Id"), str):
            raise InstallError("restored private network is missing")
        ids["private_network"] = network["Id"]
        return ids

    def new_state(self, plan, install_id: str, resources: dict) -> DeploymentState:
        return replace(DeploymentState.new(install_id=install_id, plan=plan), resources=resources)

    def verify_image(self, config, image_id: str) -> None:
        ComposeInstaller(self.docker)._verify_image(config, self.docker.inspect_image(image_id))


class _HubRuntime(_Runtime):
    topology = "hub"
    artifacts = _HUB_ARTIFACTS

    def plan(self, config: HubInstallConfig) -> HubPlan:
        return HubPlan.from_config(config)

    def store(self, config) -> HubStateStore:
        return HubStateStore(Path(config.state_dir))

    def load_state(self, config) -> HubState:
        return self.store(config).load()

    def state_from_payload(self, payload: dict) -> HubState:
        return HubState.from_dict(payload)

    def save_state(self, config, state: HubState) -> None:
        self.store(config).save(state)

    def artifact_paths(self, config, plan) -> dict[str, Path]:
        return {name: Path(config.state_dir) / name for name in self.artifacts}

    def running_image_id(self, config, plan, state) -> str:
        container = self.docker.inspect_container(config.install_name)
        hub = state.resources.get("hub", {})
        if (
            container is None
            or container.get("Id") != hub.get("id")
            or container.get("Image") != hub.get("image_id")
        ):
            raise InstallError("hub runtime does not match deployment state")
        return str(container["Image"])

    def verify_owned(self, config, plan, install_id: str, revisions: set[str]) -> None:
        container = self.docker.inspect_container(config.install_name)
        if container is None:
            return
        labels = container.get("Config", {}).get("Labels", {}) or {}
        if (
            labels.get("io.book-translator.managed-by") != "btctl"
            or labels.get("io.book-translator.install-id") != install_id
            or labels.get("io.book-translator.role") != "hub"
            or labels.get("io.book-translator.revision") not in revisions
        ):
            raise InstallError("hub container ownership evidence has drifted")

    def stop(self, plan) -> None:
        name = str(plan.resources["hub"]["name"])
        container = self.docker.inspect_container(name)
        if container is not None and container.get("State", {}).get("Status") == "running":
            self.docker.stop_container(name)

    def restart_stopped(self, plan) -> None:
        name = str(plan.resources["hub"]["name"])
        self.docker.start_container(name)
        self.docker.wait_healthy([name], self.health_timeout_seconds)

    def remove(self, config, plan, install_id: str, revisions: set[str]) -> None:
        self.verify_owned(config, plan, install_id, revisions)
        if self.docker.inspect_container(config.install_name) is not None:
            self.docker.remove_container(config.install_name)
            if self.docker.inspect_container(config.install_name) is not None:
                raise InstallError("hub container removal did not complete")

    def write_target_artifacts(self, config, plan, install_id: str) -> None:
        state_dir = Path(config.state_dir)
        _write_private_environment(state_dir / "hub.env", config.environment)
        if config.install_profile == "compose-existing":
            path = state_dir / "deployment.hub.compose.json"
            _write_hub_json(path, render_hub_compose(config, plan, install_id))
            self.docker.compose_validate(path, config.install_name)

    def create(self, config, plan, install_id: str) -> None:
        state_dir = Path(config.state_dir)
        HubInstaller(self.docker)._create_runtime(
            config, install_id, state_dir / "deployment.hub.compose.json", state_dir / "hub.env"
        )
        self.docker.wait_healthy([config.install_name], self.health_timeout_seconds)

    def verify_target(self, config, plan, install_id: str, image_id: str) -> dict:
        installer = HubInstaller(self.docker)
        installer._probe(config)
        container = installer._verify_hub(
            config, install_id, require_healthy=True, expected_image_id=image_id
        )
        resources = copy.deepcopy(plan.resources)
        resources["hub"]["id"] = container.get("Id", "")
        resources["hub"]["image_id"] = image_id
        return resources

    def runtime_ids(self, plan, install_id: str, image_id: str) -> dict[str, str]:
        name = str(plan.resources["hub"]["name"])
        container = self.docker.inspect_container(name)
        if (
            container is None
            or container.get("Image") != image_id
            or container.get("State", {}).get("Health", {}).get("Status") != "healthy"
            or (container.get("Config", {}).get("Labels") or {}).get(
                "io.book-translator.install-id") != install_id
        ):
            raise InstallError("restored hub runtime is not the recorded healthy image")
        return {"hub": str(container["Id"])}

    def new_state(self, plan, install_id: str, resources: dict) -> HubState:
        return replace(HubState.new(install_id=install_id, plan=plan), resources=resources)

    def verify_image(self, config, image_id: str) -> None:
        image = self.docker.inspect_image(config.image)
        if image is None or image.get("Id") != image_id:
            raise InstallError("hub image tag does not name the recorded image")
        HubInstaller(self.docker)._verify_image(config)


def _image_labels(config) -> dict[str, str]:
    labels = {
        "io.book-translator.version": config.identity.version,
        "io.book-translator.revision": config.identity.sha,
        "io.book-translator.source": "local-checkout",
    }
    if isinstance(config, HubInstallConfig):
        labels["io.book-translator.topology"] = "hub"
    elif config.reader_type == "cwa":
        labels.update({
            "io.cwa-translate.version": config.identity.version,
            "io.cwa-translate.revision": config.identity.sha,
            "io.cwa-translate.source": "local-checkout",
        })
    return labels


class EngineSwitch:
    """Switch one install between runtime engines and revisions, reversibly."""

    def __init__(self, docker, *, health_timeout_seconds: int = 90):
        self.docker = docker
        self.health_timeout_seconds = health_timeout_seconds

    def _runtime(self, config) -> Any:
        cls = _HubRuntime if isinstance(config, HubInstallConfig) else _SplitRuntime
        return cls(self.docker, self.health_timeout_seconds)

    # -- data protection -------------------------------------------------

    def _snapshot(self, image_id: str, data_dir: Path, attempt_dir: Path, name: str,
                  allowed_tables: dict[str, list[str]] | None, *,
                  check_databases: bool = True) -> dict[str, Any]:
        work = attempt_dir / f"{name}.partial"
        final = attempt_dir / name
        if work.exists() or work.is_symlink() or final.exists() or final.is_symlink():
            raise InstallError("engine snapshot destination already exists")
        source = parse_manifest(self.docker.snapshot_data(image_id, data_dir, work))
        if not _same_content(source, host_manifest(work)):
            raise InstallError("engine snapshot copy does not match its source")
        tables: dict[str, list[str]] = {}
        for path in sorted(p for p in source if check_databases and _is_database(p)):
            permitted = None
            if allowed_tables is not None:
                permitted = KNOWN_TABLES | frozenset(allowed_tables.get(path, []))
            tables[path] = check_database(work / path, permitted)
        if allowed_tables is not None and set(tables) != set(allowed_tables):
            raise InstallError("cache databases differ from the recorded switch")
        checked = host_manifest(work)
        _make_tree_durable(work)
        os.replace(work, final)
        _fsync_directory(attempt_dir)
        return {
            "path": str(final),
            "source": [entry.to_list() for entry in source.values()],
            "copy": [entry.to_list() for entry in checked.values()],
            "tables": tables,
        }

    def _record_artifacts(self, paths: dict[str, Path], attempt_dir: Path) -> dict[str, object]:
        directory = attempt_dir / "prior-artifacts"
        directory.mkdir(mode=0o700)
        recorded: dict[str, object] = {}
        for key, path in paths.items():
            if not path.exists() and not path.is_symlink():
                continue
            data = _read_private_bytes(path)
            _write_private_bytes(directory / key, data)
            recorded[key] = {"path": str(path), "sha256": _sha256(data)}
        _fsync_directory(directory)
        return recorded

    def _restore_artifacts(self, journal: dict, attempt_dir: Path) -> None:
        directory = attempt_dir / "prior-artifacts"
        for key, record in sorted(journal["artifacts"].items()):
            if key == "state.json":
                continue
            data = _read_private_bytes(directory / key)
            if _sha256(data) != record["sha256"]:
                raise InstallError(f"recorded prior artifact {key} changed")
            _write_private_bytes(Path(record["path"]), data)

    def _prior_payload(self, journal: dict, attempt_dir: Path) -> dict:
        data = _read_private_bytes(attempt_dir / "prior-artifacts" / "state.json")
        if _sha256(data) != journal["prior"]["state_sha256"]:
            raise InstallError("recorded prior state changed")
        return json.loads(data)

    def _restart_prior(self, runtime: _Runtime, journal: dict, attempt_dir: Path,
                       prior_config, prior_plan) -> Any:
        """Recreate the recorded prior runtime from its recorded artifacts."""
        install_id = str(journal["install_id"])
        self._restore_artifacts(journal, attempt_dir)
        runtime.create(prior_config, prior_plan, install_id)
        ids = runtime.runtime_ids(prior_plan, install_id, journal["prior"]["image_id"])
        payload = self._prior_payload(journal, attempt_dir)
        for name, identifier in ids.items():
            payload["resources"][name]["id"] = identifier
        state = runtime.state_from_payload(payload)
        runtime.save_state(prior_config, state)
        return state

    # -- commands --------------------------------------------------------

    def switch(self, config, repository: Path, *, engine: str):
        with OperationLock(Path(config.state_dir)):
            return self._switch(config, Path(repository), engine)

    def _switch(self, config, repository: Path, engine: str):
        runtime = self._runtime(config)
        self.docker.require_available()
        store = EngineJournalStore.for_config(config)
        previous = store.load_optional()
        if previous is not None and previous["status"] not in {"rolled-back", "switch-failed"}:
            raise InstallError(
                "an engine switch is active or interrupted; run rollback-engine first"
            )
        if (Path(config.state_dir) / "install-attempt.json").exists():
            raise InstallError("an unfinished install attempt exists; inspect it first")
        state = runtime.load_state(config)
        if state.status != "installed":
            raise InstallError("engine switches require an installed deployment")
        state_bytes = _read_private_bytes(Path(config.state_dir) / "state.json")
        prior_identity = ReleaseIdentity(version=state.version, sha=state.revision)
        prior_image_id = runtime.running_image_id(config, runtime.plan(config), state)
        prior_image = self.docker.inspect_image(prior_image_id)
        if prior_image is None:
            raise InstallError("the running image is not available locally")
        try:
            prior_engine = runtime_image_contract(
                (prior_image.get("Config") or {}).get("Labels"))[0]
        except ValueError as exc:
            raise InstallError("running image runtime contract labels are invalid") from exc
        prior_config = replace(config, identity=prior_identity, engine=prior_engine)
        prior_plan = runtime.plan(prior_config)
        if prior_config.image != state.image:
            raise InstallError("deployment state image tag does not match its engine")
        tagged = self.docker.inspect_image(state.image)
        if tagged is None or tagged.get("Id") != prior_image_id:
            raise InstallError("the prior image tag does not name the running image")
        target_config = replace(config, engine=engine)
        target_plan = runtime.plan(target_config)
        if target_config.image == state.image:
            raise InstallError("the deployment already runs this revision and engine")
        if (
            state.config_fingerprint != target_plan.config_fingerprint
            or state.install_profile != target_plan.install_profile
        ):
            raise InstallError(
                "engine switches keep the configuration; use the same environment file"
            )
        runtime.verify_owned(config, prior_plan, state.install_id, {state.revision})
        attempt = int(previous["attempt"]) + 1 if previous else 1
        store.ensure_directories()
        attempt_dir = store.attempt_directory(attempt)
        if attempt_dir.exists() or attempt_dir.is_symlink():
            raise InstallError("engine switch attempt directory already exists")
        attempt_dir.mkdir(mode=0o700)
        _fsync_directory(attempt_dir.parent)
        journal: dict[str, Any] = {
            "install_name": config.install_name,
            "install_id": state.install_id,
            "topology": runtime.topology,
            "install_profile": config.install_profile,
            "attempt": attempt,
            "status": "switching",
            "phase": "prepared",
            "prior": {
                "engine": prior_engine, "version": state.version,
                "revision": state.revision, "image": state.image,
                "image_id": prior_image_id, "state_sha256": _sha256(state_bytes),
            },
            "target": {
                "engine": engine, "version": target_config.identity.version,
                "revision": target_config.identity.sha, "image": target_config.image,
                "image_id": "", "state_sha256": "",
            },
            "artifacts": self._record_artifacts(
                runtime.artifact_paths(config, prior_plan), attempt_dir),
            "snapshots": {},
            "error": "",
        }
        store.save(journal)

        def advance(phase: str) -> None:
            journal["phase"] = phase
            store.save(journal)

        data_dir = Path(config.data_dir)
        try:
            runtime.stop(prior_plan)
            advance("stopped")
            switch_snapshot = self._snapshot(
                prior_image_id, data_dir, attempt_dir, "switch-data", None)
            journal["snapshots"]["switch"] = switch_snapshot
            advance("snapshotted")
            self.docker.build_image(
                repository, target_config.image, _image_labels(target_config),
                dockerfile="Dockerfile.rust" if engine == "rust" else "Dockerfile",
            )
            built = self.docker.inspect_image(target_config.image)
            if built is None or not isinstance(built.get("Id"), str):
                raise InstallError("the target image build produced no inspectable image")
            journal["target"]["image_id"] = built["Id"]
            store.save(journal)
            runtime.verify_image(target_config, built["Id"])
            if self.docker.inspect_image(prior_image_id) is None:
                raise InstallError("the prior image disappeared during the switch")
            advance("prior-removing")
            runtime.remove(config, prior_plan, state.install_id, {state.revision})
            advance("prior-removed")
            runtime.write_target_artifacts(target_config, target_plan, state.install_id)
            runtime.create(target_config, target_plan, state.install_id)
            resources = runtime.verify_target(
                target_config, target_plan, state.install_id, built["Id"])
            after = parse_manifest(self.docker.data_manifest(built["Id"], data_dir))
            problems = ownership_problems(_entries(switch_snapshot["source"]), after)
            if problems:
                raise InstallError("data ownership changed: " + "; ".join(problems[:4]))
            new_state = runtime.new_state(target_plan, state.install_id, resources)
            runtime.save_state(target_config, new_state)
            journal["target"]["state_sha256"] = _sha256(
                _read_private_bytes(Path(config.state_dir) / "state.json"))
            journal["status"] = "switched"
            advance("completed")
            return new_state
        except BaseException as exc:
            journal["error"] = str(exc)[:512] or type(exc).__name__
            try:
                if journal["phase"] in {"prepared", "stopped", "snapshotted"}:
                    runtime.restart_stopped(prior_plan)
                else:
                    runtime.remove(config, prior_plan, state.install_id,
                                   {state.revision, target_config.identity.sha})
                    self._restart_prior(runtime, journal, attempt_dir, prior_config, prior_plan)
            except BaseException as restore_exc:
                journal["error"] += f"; prior restart failed: {str(restore_exc)[:256]}"
                store.save(journal)
                raise InstallError(
                    f"{exc}; the prior runtime could not be restarted; "
                    "run rollback-engine to restore it"
                ) from exc
            journal["status"] = "switch-failed"
            store.save(journal)
            raise

    def rollback(self, config, *, restore_snapshot: bool = False):
        with OperationLock(Path(config.state_dir)):
            return self._rollback(config, restore_snapshot)

    def _rollback(self, config, restore_snapshot: bool):
        runtime = self._runtime(config)
        self.docker.require_available()
        store = EngineJournalStore.for_config(config)
        journal = store.load()
        status = journal["status"]
        if status not in TARGET_ACTIVE | {"rolling-back"}:
            raise InstallError("no switched engine runtime is recorded for rollback")
        if journal["install_name"] != config.install_name or journal["topology"] != runtime.topology:
            raise InstallError("the engine journal belongs to another install")
        attempt_dir = store.attempt_directory(int(journal["attempt"]))
        prior, target = journal["prior"], journal["target"]
        install_id = str(journal["install_id"])
        prior_config = replace(
            config, identity=ReleaseIdentity(version=prior["version"], sha=prior["revision"]),
            engine=prior["engine"])
        target_config = replace(
            config, identity=ReleaseIdentity(version=target["version"], sha=target["revision"]),
            engine=target["engine"])
        prior_plan, target_plan = runtime.plan(prior_config), runtime.plan(target_config)
        if prior_config.image != prior["image"] or target_config.image != target["image"]:
            raise InstallError("the engine journal image tags do not match this configuration")
        prior_image = self.docker.inspect_image(prior["image"])
        if prior_image is None or prior_image.get("Id") != prior["image_id"]:
            raise InstallError(
                "the recorded prior image is no longer tagged locally; it is never rebuilt"
            )
        self._prior_payload(journal, attempt_dir)
        state = runtime.load_state(config)
        if state.install_id != install_id:
            raise InstallError("deployment state belongs to another install")
        if status == "switched":
            if _sha256(_read_private_bytes(Path(config.state_dir) / "state.json")) != target["state_sha256"]:
                raise InstallError("deployment state changed after the engine switch")
            if runtime.running_image_id(config, target_plan, state) != target["image_id"]:
                raise InstallError("the running image is not the recorded switch target")
        revisions = {prior["revision"], target["revision"]}
        runtime.verify_owned(config, prior_plan, install_id, revisions)
        if status == "switching" and journal.get("phase") in {"prepared", "stopped", "snapshotted"}:
            # The prior runtime was only stopped: restart it unchanged.
            runtime.restart_stopped(prior_plan)
            runtime.running_image_id(config, prior_plan, state)
            journal["status"] = "switch-failed"
            journal["error"] = "interrupted before the prior runtime was replaced"
            store.save(journal)
            return state
        switch_snapshot = journal["snapshots"].get("switch")
        if not isinstance(switch_snapshot, dict):
            raise InstallError("the engine journal has no switch snapshot")
        if restore_snapshot and not Path(str(switch_snapshot["path"])).is_dir():
            raise InstallError("the switch snapshot is missing")
        helper = prior["image_id"]
        if target["image_id"] and self.docker.inspect_image(target["image_id"]) is not None:
            helper = target["image_id"]
        journal["status"] = "rolling-back"
        journal["restore_snapshot"] = restore_snapshot
        store.save(journal)
        try:
            return self._rollback_data_and_runtime(
                runtime, config, journal, store, attempt_dir, status,
                prior_config, prior_plan, target_plan, helper, restore_snapshot,
            )
        except BaseException as exc:
            journal["error"] = str(exc)[:512] or type(exc).__name__
            store.save(journal)
            raise

    def _rollback_data_and_runtime(self, runtime, config, journal, store, attempt_dir,
                                   status, prior_config, prior_plan, target_plan,
                                   helper, restore_snapshot):
        prior, target = journal["prior"], journal["target"]
        install_id = str(journal["install_id"])
        revisions = {prior["revision"], target["revision"]}
        switch_snapshot = journal["snapshots"]["switch"]
        data_dir = Path(config.data_dir)
        runtime.stop(target_plan)
        count = sum(1 for key in journal["snapshots"] if key.startswith("rollback"))
        key = "rollback" if count == 0 else f"rollback-{count + 1}"
        before = _entries(switch_snapshot["source"])
        refusal = ""
        try:
            current = self._snapshot(
                helper, data_dir, attempt_dir, key + "-data",
                None if restore_snapshot else switch_snapshot["tables"],
                check_databases=not restore_snapshot,
            )
        except InstallError as exc:
            if restore_snapshot:
                raise
            refusal = str(exc)
        else:
            journal["snapshots"][key] = current
            store.save(journal)
            if not restore_snapshot:
                refusal = "; ".join(ownership_problems(before, _entries(current["source"]))[:4])
        if refusal:
            # Retention is refused before any runtime object changes.
            if status == "switched":
                runtime.restart_stopped(target_plan)
                journal["status"] = "switched"
            journal["error"] = refusal[:512]
            store.save(journal)
            raise InstallError(
                f"data written after the switch cannot be retained ({refusal}); "
                "rerun rollback-engine with --restore-snapshot"
            )
        if restore_snapshot:
            snapshot = _entries(switch_snapshot["copy"])
            ownership = [
                (before[path].mode, before[path].uid, before[path].gid, path)
                for path in sorted(snapshot, key=lambda item: (item.count("/"), item))
            ]
            self.docker.restore_data(helper, data_dir, Path(str(switch_snapshot["path"])), ownership)
            restored = parse_manifest(self.docker.data_manifest(helper, data_dir))
            if not _same_content(snapshot, restored) or ownership_problems(before, restored):
                raise InstallError("the restored data does not match the switch snapshot")
        runtime.remove(config, prior_plan, install_id, revisions)
        state = self._restart_prior(runtime, journal, attempt_dir, prior_config, prior_plan)
        after = parse_manifest(self.docker.data_manifest(prior["image_id"], data_dir))
        problems = ownership_problems(before, after)
        if problems:
            raise InstallError("data ownership changed: " + "; ".join(problems[:4]))
        journal["status"] = "rolled-back"
        journal["error"] = ""
        store.save(journal)
        shutil.copyfile(store.path, attempt_dir / "journal.json")
        os.chmod(attempt_dir / "journal.json", 0o600)
        return state


__all__ = ["EngineSwitch", "ownership_problems", "parse_manifest"]
