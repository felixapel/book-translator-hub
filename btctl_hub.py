"""Universal one-container deployment model and schema-3 ownership state."""

from __future__ import annotations

import hashlib
import json
import os
import copy
from contextlib import contextmanager
import fcntl
import re
import shutil
import stat
import tempfile
import uuid
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Mapping
from urllib.parse import urlsplit
from btctl_engine import (
    cross_major_refusal,
    fresh_v3_migration_source,
    journal_records_v2_origin,
    journal_records_v2_origin_for_install,
    recorded_state,
    switch_in_progress,
)

from btctl_compose import (
    _container_environment,
    _matches_compose_artifact,
    InstallCommitPending,
    InstallError,
    _publish_install,
    _reconcile_install,
    _committed_attempt,
    _bounded_error,
    _cleaned_attempt_matches,
    _container_networks,
    _has_exact_reader_version,
    _install_attempt_payload,
    _require_runtime_engine,
)
from btctl_core import (
    ConfigError,
    InstallAttemptStore,
    LABEL_INSTALL_ID_KEY,
    LABEL_MANAGED_BY_KEY,
    LABEL_MANAGED_BY_VALUE,
    LABEL_REVISION_KEY,
    LABEL_ROLE_KEY,
    LABEL_SOURCE_KEY,
    LABEL_TOPOLOGY_KEY,
    LABEL_VERSION_KEY,
    OperationLock,
    operation_lock_targets,
    ReleaseIdentity,
    is_lower_release_version,
    is_v3_fix_forward_path,
    stable_engine_for_version,
    StateStore,
    _absolute_dir,
    _write_deployment_state,
    _require_disjoint_directories,
    ensure_directory_durable,
    paths_overlap,
    read_private_text,
    redact_mapping,
    validate_state_directory_destination,
)
from btctl_lifecycle import (
    _make_tree_durable,
    _secure_copy_atomic,
    _sqlite_integrity,
    _tree_manifest,
    _retained_database_identity,
)
from hub_runtime import HubConfig, HubConfigError, _PROCESS_KEYS, docker_stop_seconds


HUB_STATE_SCHEMA_VERSION = 3
HUB_STATE_ALLOWED_FILES = frozenset(
    {
        "deployment.hub.compose.json",
        "hub.env",
        "install-attempt.json",
        "topology-migration.json",
    }
)
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_ACTIVE_STATES = {"installed", "adopted"}


def _effective_uid() -> int:
    """Return the host operator UID; isolated for deterministic policy tests."""
    return os.geteuid()


def is_hub_configuration(values: Mapping[str, str]) -> bool:
    return values.get("BT_TOPOLOGY") == "hub"


def _choice(values: Mapping[str, str], name: str, choices: set[str]) -> str:
    value = values.get(name, "")
    if value not in choices:
        raise ConfigError(f"{name} must be one of {sorted(choices)}")
    return value


def _clean_name(values: Mapping[str, str], name: str) -> str:
    value = values.get(name, "")
    if not isinstance(value, str) or not _NAME_RE.fullmatch(value):
        raise ConfigError(f"{name} must be one bounded Docker-safe name")
    return value


def _paths_overlap(first: Path, second: Path) -> bool:
    """Shared path-containment check; canonical logic lives in btctl_core."""
    return paths_overlap(first, second)


def _runtime_environment(values: Mapping[str, str], runtime: HubConfig) -> dict[str, str]:
    environment = {
        name: value
        for name, value in values.items()
        if isinstance(value, str)
        and (
            name in _PROCESS_KEYS
            or name.startswith("BT_CWA_LLM_")
            or name.startswith("BT_KAVITA_LLM_")
            or name in {"BT_CWA_LOCAL_URL", "BT_KAVITA_LOCAL_URL",
                        "BT_CWA_LOCAL_ALLOWED_IPV6", "BT_KAVITA_LOCAL_ALLOWED_IPV6"}
            or name.startswith("BT_CWA_MAX_")
            or name.startswith("BT_KAVITA_MAX_")
        )
    }
    # Retain only the canonical nonempty proxy setting. It grants no API trust
    # and omission preserves fingerprints of existing empty-default installs.
    edge_trusted_proxies = runtime.readers[0].proxy_environment.get(
        "BT_EDGE_TRUSTED_PROXIES"
    )
    if edge_trusted_proxies:
        environment["BT_EDGE_TRUSTED_PROXIES"] = edge_trusted_proxies
    reader_identity_header = runtime.readers[0].proxy_environment["BT_CWA_IDENTITY_HEADER"]
    if reader_identity_header != "Remote-User":
        environment["BT_CWA_IDENTITY_HEADER"] = reader_identity_header
    environment["BT_ROLE"] = "hub"
    environment["BT_MAX_CONCURRENT"] = values.get("BT_MAX_CONCURRENT", "2")
    environment["BT_MAX_UPSTREAM_INFLIGHT"] = values.get(
        "BT_MAX_UPSTREAM_INFLIGHT", "2"
    )
    for reader in ("cwa", "kavita"):
        environment[f"BT_ENABLE_{reader.upper()}"] = "false"
    for reader in runtime.readers:
        prefix = f"BT_{reader.name.upper()}_"
        environment[f"BT_ENABLE_{reader.name.upper()}"] = "true"
        environment.update(
            {
                prefix + "PUBLIC_ORIGIN": reader.public_origin,
                prefix + "READER_UPSTREAM": reader.upstream,
                prefix + "READER_VERSION": reader.version,
                prefix + "AUTH_PROFILE": reader.auth_profile,
                prefix + "READER_CONNECTOR_ID": reader.environment[
                    "BT_READER_CONNECTOR_ID"
                ],
                prefix + "PUBLISHED_PORT": str(reader.published_port),
            }
        )
    return environment


@dataclass(frozen=True, slots=True)
class HubInstallConfig:
    identity: ReleaseIdentity
    install_profile: str
    install_name: str
    state_dir: str
    data_dir: str
    backup_dir: str
    runtime: HubConfig
    reader_containers: dict[str, str]
    reader_networks: dict[str, str]
    reader_image_ids: dict[str, str]
    environment: dict[str, str] = field(repr=False)
    # Operator-side runtime engine (ADR-025); see InstallConfig.engine.
    engine: str = "python"

    @property
    def image(self) -> str:
        return (
            f"local/book-translator-hub:{self.identity.version}-{self.identity.sha[:12]}"
            f"{'-rust' if self.engine == 'rust' else ''}"
        )

    @classmethod
    def from_mapping(
        cls, values: Mapping[str, str], identity: ReleaseIdentity
    ) -> "HubInstallConfig":
        if values.get("BT_TOPOLOGY") != "hub":
            raise ConfigError("BT_TOPOLOGY must be hub")
        profile = _choice(
            values, "BT_INSTALL_PROFILE", {"compose-existing", "unraid"}
        )
        install_name = _clean_name(values, "BT_INSTALL_NAME")
        state_dir = _absolute_dir(values.get("BT_STATE_DIR", ""), "BT_STATE_DIR")
        data_dir = _absolute_dir(values.get("BT_DATA_DIR", ""), "BT_DATA_DIR")
        backup_dir = _absolute_dir(values.get("BT_BACKUP_DIR", ""), "BT_BACKUP_DIR")
        _require_disjoint_directories(
            {
                "BT_STATE_DIR": state_dir,
                "BT_DATA_DIR": data_dir,
                "BT_BACKUP_DIR": backup_dir,
            }
        )
        try:
            runtime = HubConfig.from_environment(values)
        except HubConfigError as exc:
            raise ConfigError(str(exc)) from exc
        containers: dict[str, str] = {}
        networks: dict[str, str] = {}
        image_ids: dict[str, str] = {}
        for reader in runtime.readers:
            prefix = f"BT_{reader.name.upper()}_"
            container = _clean_name(values, prefix + "READER_CONTAINER")
            network = _clean_name(values, prefix + "READER_NETWORK")
            if (urlsplit(reader.upstream).hostname or "").casefold() != container.casefold():
                raise ConfigError(
                    f"{prefix}READER_UPSTREAM host must match its declared reader container"
                )
            image_id = values.get(prefix + "READER_IMAGE_ID", "")
            if image_id and not re.fullmatch(r"sha256:[0-9a-f]{64}", image_id):
                raise ConfigError(f"{prefix}READER_IMAGE_ID must be an exact image ID")
            containers[reader.name] = container
            networks[reader.name] = network
            image_ids[reader.name] = image_id
        return cls(
            identity=identity,
            install_profile=profile,
            install_name=install_name,
            state_dir=state_dir,
            data_dir=data_dir,
            backup_dir=backup_dir,
            runtime=runtime,
            reader_containers=containers,
            reader_networks=networks,
            reader_image_ids=image_ids,
            environment=_runtime_environment(values, runtime),
            engine=stable_engine_for_version(identity.version),
        )


@dataclass(frozen=True, slots=True)
class HubPlan:
    version: str
    revision: str
    image: str
    config_fingerprint: str
    install_profile: str
    state_dir: str
    data_dir: str
    backup_dir: str
    readers: dict[str, dict[str, object]]
    resources: dict[str, dict[str, object]]
    environment: dict[str, str]

    @classmethod
    def from_config(cls, config: HubInstallConfig) -> "HubPlan":
        readers = {
            reader.name: {
                "container": config.reader_containers[reader.name],
                "network": config.reader_networks[reader.name],
                "version": reader.version,
                "contract": reader.environment["BT_READER_CONTRACT_VERSION"],
                "published_port": reader.published_port,
            }
            for reader in config.runtime.readers
        }
        public = {
            "install_profile": config.install_profile,
            "install_name": config.install_name,
            "state_dir": config.state_dir,
            "data_dir": config.data_dir,
            "backup_dir": config.backup_dir,
            "readers": readers,
            "environment": redact_mapping(config.environment),
        }
        fingerprint = hashlib.sha256(
            json.dumps(public, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        ports = [reader.published_port for reader in config.runtime.readers]
        resources = {
            "hub": {
                "name": config.install_name,
                "ownership": "owned",
                "role": "hub",
                "published_ports": ports,
            },
            "data": {
                "path": config.data_dir,
                "ownership": "external",
                "retention": "always-preserve",
            },
        }
        for reader in config.runtime.readers:
            resources[f"reader_{reader.name}"] = {
                "name": config.reader_containers[reader.name],
                "network": config.reader_networks[reader.name],
                "ownership": "external",
            }
            resources[f"session_key_{reader.name}"] = {
                "path": str(Path(config.data_dir) / reader.name / "reader_session_key"),
                "ownership": "owned-credential",
                "retention": "remove-on-uninstall",
            }
        return cls(
            version=config.identity.version,
            revision=config.identity.sha,
            image=config.image,
            config_fingerprint=fingerprint,
            install_profile=config.install_profile,
            state_dir=config.state_dir,
            data_dir=config.data_dir,
            backup_dir=config.backup_dir,
            readers=readers,
            resources=resources,
            environment=redact_mapping(config.environment),
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "schema_version": HUB_STATE_SCHEMA_VERSION,
            "topology": "hub",
            "version": self.version,
            "revision": self.revision,
            "image": self.image,
            "config_fingerprint": self.config_fingerprint,
            "install_profile": self.install_profile,
            "state_dir": self.state_dir,
            "data_dir": self.data_dir,
            "backup_dir": self.backup_dir,
            "readers": self.readers,
            "resources": self.resources,
            "environment": self.environment,
        }


@dataclass(frozen=True, slots=True)
class HubState:
    schema_version: int
    topology: str
    install_id: str
    status: str
    version: str
    revision: str
    image: str
    config_fingerprint: str
    install_profile: str
    readers: dict[str, dict[str, object]]
    resources: dict[str, dict[str, object]]

    @classmethod
    def new(cls, *, install_id: str, plan: HubPlan) -> "HubState":
        normalized = str(uuid.UUID(install_id))
        if normalized != install_id:
            raise ConfigError("install_id must be a canonical UUID")
        return cls(
            schema_version=HUB_STATE_SCHEMA_VERSION,
            topology="hub",
            install_id=normalized,
            status="installed",
            version=plan.version,
            revision=plan.revision,
            image=plan.image,
            config_fingerprint=plan.config_fingerprint,
            install_profile=plan.install_profile,
            readers=plan.readers,
            resources=plan.resources,
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "schema_version": self.schema_version,
            "topology": self.topology,
            "install_id": self.install_id,
            "status": self.status,
            "version": self.version,
            "revision": self.revision,
            "image": self.image,
            "config_fingerprint": self.config_fingerprint,
            "install_profile": self.install_profile,
            "readers": self.readers,
            "resources": self.resources,
        }

    @classmethod
    def from_dict(cls, payload: object) -> "HubState":
        if not isinstance(payload, dict) or set(payload) != {
            "schema_version", "topology", "install_id", "status", "version",
            "revision", "image", "config_fingerprint", "install_profile",
            "readers", "resources",
        }:
            raise ConfigError("hub state fields do not match schema 3")
        state = cls(**payload)
        if state.schema_version != HUB_STATE_SCHEMA_VERSION or state.topology != "hub":
            raise ConfigError("unsupported hub state schema")
        try:
            if str(uuid.UUID(state.install_id)) != state.install_id:
                raise ValueError
        except (ValueError, AttributeError) as exc:
            raise ConfigError("hub state install_id is invalid") from exc
        if state.status not in _ACTIVE_STATES | {"uninstalling", "uninstalled", "rolled_back"}:
            raise ConfigError("hub state status is invalid")
        if not isinstance(state.readers, dict) or not state.readers:
            raise ConfigError("hub state readers are incomplete")
        if not isinstance(state.resources, dict):
            raise ConfigError("hub state resources are incomplete")
        return state


class HubStateStore:
    def __init__(self, state_dir: Path):
        self.state_dir = Path(state_dir)
        self.path = self.state_dir / "state.json"

    def save(self, state: HubState) -> None:
        validate_state_directory_destination(
            self.state_dir, self.path, allowed_files=HUB_STATE_ALLOWED_FILES
        )
        _write_deployment_state(self.path, state.to_dict(), lambda: self.load() == state)

    def load(self) -> HubState:
        try:
            source = read_private_text(
                self.state_dir, self.path.name, label="hub deployment state"
            )
            return HubState.from_dict(json.loads(source))
        except json.JSONDecodeError as exc:
            raise ConfigError("hub state is invalid JSON") from exc

    def archive(self, state: HubState) -> Path:
        if self.load() != state:
            raise ConfigError("hub state changed before it could be archived")
        if state.status not in {"uninstalled", "rolled_back"}:
            raise ConfigError("only completed hub state can be archived")
        history = self.state_dir / "history"
        ensure_directory_durable(history)
        target = history / f"{state.install_id}-{state.status}.json"
        payload = state.to_dict()
        if target.exists():
            try:
                existing = json.loads(
                    read_private_text(history, target.name, label="hub state history")
                )
            except json.JSONDecodeError as exc:
                raise ConfigError("hub state history is invalid") from exc
            if existing != payload:
                raise ConfigError("hub state history conflicts with prior evidence")
            return target
        _write_private_json(target, payload)
        return target


def _labels(config: HubInstallConfig, install_id: str) -> dict[str, str]:
    return {
        LABEL_MANAGED_BY_KEY: LABEL_MANAGED_BY_VALUE,
        LABEL_INSTALL_ID_KEY: install_id,
        LABEL_ROLE_KEY: "hub",
        LABEL_TOPOLOGY_KEY: "hub",
        LABEL_VERSION_KEY: config.identity.version,
        LABEL_REVISION_KEY: config.identity.sha,
    }


def render_hub_compose(
    config: HubInstallConfig, plan: HubPlan, install_id: str
) -> dict[str, object]:
    def literal(value: str) -> str:
        return value.replace("$", "$$")

    network_keys: dict[str, str] = {}
    for reader in config.runtime.readers:
        network = config.reader_networks[reader.name]
        network_keys.setdefault(network, f"reader_{reader.name}")
    networks = {
        key: {"name": network, "external": True}
        for network, key in network_keys.items()
    }
    service = {
        "stop_grace_period": f"{_hub_docker_stop_seconds(config)}s",
        "image": config.image,
        "pull_policy": "never",
        "container_name": config.install_name,
        "env_file": [{
            "path": literal(str(Path(config.state_dir) / "hub.env")),
            "required": True,
            "format": "raw",
        }],
        "labels": _labels(config, install_id),
        "volumes": [
            {"type": "bind", "source": literal(config.data_dir), "target": "/app/data"}
        ],
        "tmpfs": ["/tmp:rw,noexec,nosuid,size=134217728,uid=101,gid=102,mode=700"],
        "pids_limit": 384,
        "mem_limit": "2g",
        "cpus": 2.5,
        "extra_hosts": ["host.docker.internal:host-gateway"],
        "ports": [
            {
                "target": reader.proxy_port,
                "published": reader.published_port,
                "protocol": "tcp",
            }
            for reader in config.runtime.readers
        ],
        "networks": {
            network_keys[config.reader_networks[reader.name]]: {}
            for reader in config.runtime.readers
        },
        "user": "101:102",
        "privileged": False,
        "read_only": True,
        "cap_drop": ["ALL"],
        "security_opt": ["no-new-privileges:true"],
        "restart": "unless-stopped",
    }
    return {"name": config.install_name, "services": {"hub": service}, "networks": networks}


def _write_private_json(path: Path, payload: object) -> None:
    if path.is_symlink():
        raise InstallError("hub deployment artifact must not be a symbolic link")
    descriptor, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, sort_keys=True, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
        parent = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(parent)
        finally:
            os.close(parent)
    except BaseException:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise


def _write_private_environment(path: Path, values: Mapping[str, str]) -> None:
    if any("\n" in key or "\n" in value for key, value in values.items()):
        raise InstallError("hub environment contains an unsupported newline")
    if path.is_symlink():
        raise InstallError("hub environment must not be a symbolic link")
    descriptor, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            for key, value in sorted(values.items()):
                handle.write(f"{key}={value}\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise


@dataclass(frozen=True, slots=True)
class HubContainerSpec:
    stop_seconds: int
    name: str
    image: str
    env_file: Path
    labels: dict[str, str]
    primary_network: str
    data_dir: Path
    ports: tuple[tuple[int, int], ...]


@dataclass(frozen=True, slots=True)
class HubDoctorReport:
    ok: bool
    checks: list[dict[str, str]]

    def to_dict(self) -> dict[str, object]:
        return {"ok": self.ok, "checks": self.checks}


def _verify_completed_hub_state(config: HubInstallConfig, prior: HubState) -> None:
    if prior.status not in {"uninstalled", "rolled_back"}:
        raise InstallError("active hub deployment state already exists")
    if (
        prior.install_profile != config.install_profile
        or not isinstance(prior.resources.get("hub"), dict)
        or not isinstance(prior.resources.get("data"), dict)
        or prior.resources["hub"].get("name") != config.install_name
        or prior.resources["data"].get("path") != config.data_dir
    ):
        raise InstallError("completed hub state belongs to different resources")
    if is_v3_fix_forward_path(config.identity.version, prior.version):
        try:
            lower = is_lower_release_version(config.identity.version, prior.version)
        except ConfigError as exc:
            raise InstallError(
                "completed hub state recorded version is invalid; refusing reinstall"
            ) from exc
        if lower:
            raise InstallError(
                f"checkout version {config.identity.version} is lower than the "
                f"completed hub version {prior.version}; refusing reinstall"
            )
        history_dir = Path(config.state_dir) / "history"
        history_name = f"{prior.install_id}-{prior.status}.json"
        if (history_dir / history_name).exists() or (history_dir / history_name).is_symlink():
            try:
                archived = json.loads(
                    read_private_text(history_dir, history_name, label="hub state history")
                )
            except (ConfigError, json.JSONDecodeError) as exc:
                raise InstallError(
                    "completed hub state does not match its archived state history"
                ) from exc
            if archived != prior.to_dict():
                raise InstallError(
                    "completed hub state does not match its archived state history"
                )
    # Include readers the replacement configuration might no longer enable.
    if prior.resources["hub"].get("removed") is not True or not set(prior.readers) <= {"cwa", "kavita"}:
        raise InstallError("completed hub state has incomplete removal evidence")
    for reader in prior.readers:
        credential = prior.resources.get(f"session_key_{reader}")
        if (
            not isinstance(credential, dict)
            or credential.get("path") != str(Path(config.data_dir) / reader / "reader_session_key")
            or credential.get("ownership") != "owned-credential"
            or credential.get("retention") != "remove-on-uninstall"
            or credential.get("removed") is not True
        ):
            raise InstallError("completed hub state has incomplete removal evidence")


def _hub_docker_stop_seconds(config: HubInstallConfig) -> int:
    """Outer docker stop grace nesting above every reader's supervisor."""
    return max(
        docker_stop_seconds(reader.environment) for reader in config.runtime.readers
    )


class HubInstaller:
    """Install one owned hub while treating both stock readers as external."""

    def __init__(self, docker, *, health_timeout_seconds: int = 90):
        self.docker = docker
        self.health_timeout_seconds = health_timeout_seconds

    def _verify_readers(self, config: HubInstallConfig) -> None:
        for reader in config.runtime.readers:
            container = self.docker.inspect_container(
                config.reader_containers[reader.name]
            )
            if (
                container is None
                or container.get("State", {}).get("Status") != "running"
                or config.reader_networks[reader.name]
                not in _container_networks(container)
                or not _has_exact_reader_version(
                    container,
                    reader.version,
                    config.reader_image_ids[reader.name],
                )
            ):
                raise InstallError(
                    f"external {reader.name} reader identity does not match"
                )

    def _verify_hub(
        self,
        config: HubInstallConfig,
        install_id: str,
        *,
        require_healthy: bool,
        expected_image_id: str = "",
        expected_container_id: str | None = None,
    ) -> dict:
        container = self.docker.inspect_container(config.install_name)
        if container is None:
            raise InstallError("hub container is missing")
        container_id = container.get("Id")
        if not isinstance(container_id, str) or not container_id or (
            expected_container_id is not None and container_id != expected_container_id
        ):
            raise InstallError("hub container identity does not match")
        labels = container.get("Config", {}).get("Labels", {})
        if any(labels.get(key) != value for key, value in _labels(config, install_id).items()):
            raise InstallError("hub container ownership labels do not match")
        if expected_image_id and container.get("Image") != expected_image_id:
            raise InstallError("hub container image identity does not match")
        live_environment = {}
        for entry in container.get("Config", {}).get("Env", []):
            if isinstance(entry, str) and "=" in entry:
                key, value = entry.split("=", 1)
                live_environment[key] = value
        if any(
            live_environment.get(key) != value
            for key, value in config.environment.items()
        ):
            raise InstallError("hub container environment does not match")
        if require_healthy and (
            container.get("State", {}).get("Status") != "running"
            or container.get("State", {}).get("Health", {}).get("Status") != "healthy"
        ):
            raise InstallError("hub container is not healthy")
        if _container_networks(container) != set(config.reader_networks.values()):
            raise InstallError("hub reader networks do not match")
        host = container.get("HostConfig", {})
        security = host.get("SecurityOpt", [])
        if (
            container.get("Config", {}).get("User") != "101:102"
            or host.get("ReadonlyRootfs") is not True
            or host.get("Privileged") is not False
            or set(host.get("CapDrop", [])) != {"ALL"}
            or "no-new-privileges:true" not in security
            or host.get("PidsLimit") != 384
            or host.get("Memory") != 2 * 1024 * 1024 * 1024
            or host.get("NanoCpus") != 2_500_000_000
        ):
            raise InstallError("hub container sandbox does not match")
        tmpfs = host.get("Tmpfs")
        tmpfs_options: set[str] = set()
        if isinstance(tmpfs, dict) and set(tmpfs) == {"/tmp"}:
            value = tmpfs.get("/tmp")
            if isinstance(value, str):
                tmpfs_options = set(value.split(","))
        size_options = {
            item for item in tmpfs_options if item.startswith("size=")
        }
        if (
            tmpfs_options - size_options
            != {"rw", "noexec", "nosuid", "uid=101", "gid=102", "mode=700"}
            or size_options not in ({"size=128m"}, {"size=134217728"})
        ):
            raise InstallError("hub container sandbox does not match")
        expected_bindings = {
            f"{reader.proxy_port}/tcp": str(reader.published_port)
            for reader in config.runtime.readers
        }
        bindings = host.get("PortBindings", {})
        if set(bindings) != set(expected_bindings):
            raise InstallError("hub published ports do not match")
        for key, port in expected_bindings.items():
            entries = bindings.get(key)
            if (
                not isinstance(entries, list)
                or not entries
                or any(entry.get("HostPort") != port for entry in entries)
            ):
                raise InstallError("hub published ports do not match")
        mounts = container.get("Mounts", [])
        persistent = [
            mount for mount in mounts
            if isinstance(mount, dict) and mount.get("Type") in {"bind", "volume"}
        ]
        if (
            len(persistent) != 1
            or persistent[0].get("Type") != "bind"
            or persistent[0].get("Destination") != "/app/data"
            or persistent[0].get("RW") is not True
            or Path(str(persistent[0].get("Source", ""))).resolve()
            != Path(config.data_dir).resolve()
        ):
            raise InstallError("hub data bind does not match")
        return container

    def _verify_image(self, config: HubInstallConfig) -> str:
        image = self.docker.inspect_image(config.image)
        identifier = image.get("Id") if image else None
        labels = image.get("Config", {}).get("Labels", {}) if image else {}
        if (
            not isinstance(identifier, str)
            or not re.fullmatch(r"sha256:[0-9a-f]{64}", identifier)
            or labels.get(LABEL_VERSION_KEY) != config.identity.version
            or labels.get(LABEL_REVISION_KEY) != config.identity.sha
            or labels.get(LABEL_TOPOLOGY_KEY) != "hub"
        ):
            raise InstallError("built hub image identity does not match")
        _require_runtime_engine(config, labels, identifier)
        return identifier

    def _probe(self, config: HubInstallConfig) -> None:
        for reader in config.runtime.readers:
            self.docker.probe_http(
                config.install_name,
                f"http://127.0.0.1:{reader.proxy_port}/bt-api/ping",
            )
            self.docker.probe_http(
                config.install_name,
                f"{reader.upstream}/",
            )
            self.docker.probe_reader_auth(
                config.install_name,
                reader.name,
                reader.environment["BT_READER_AUTH_URL"],
            )
            self.docker.probe_sqlite(
                config.install_name,
                f"/app/data/{reader.name}/translations.db",
            )

    def _preflight(
        self, config: HubInstallConfig, *, allow_existing_data: bool
    ) -> HubState | None:
        self.docker.require_available()
        self._verify_readers(config)
        existing = self.docker.inspect_container(config.install_name)
        if existing is not None:
            raise InstallError("hub container name is already in use")
        store = HubStateStore(Path(config.state_dir))
        prior: HubState | None = None
        if store.path.exists():
            prior = store.load()
            _verify_completed_hub_state(config, prior)
        data = Path(config.data_dir)
        if data.is_symlink() or (data.exists() and not data.is_dir()):
            raise InstallError("BT_DATA_DIR must be one real directory")
        if (
            data.exists()
            and any(data.iterdir())
            and not allow_existing_data
            and prior is None
        ):
            raise InstallError("BT_DATA_DIR must be empty for a fresh hub install")
        return prior

    def _remove_new_session_keys(
        self,
        config: HubInstallConfig,
        preexisting: Mapping[str, bool],
    ) -> None:
        """Remove only credentials created by this uncommitted attempt."""
        readers = tuple(reader.name for reader in config.runtime.readers)
        current = self.docker.inspect_hub_data_credentials(
            config.image, Path(config.data_dir), readers
        )
        created = tuple(
            reader
            for reader in readers
            if current[reader] and not preexisting.get(reader, False)
        )
        if not created:
            return
        self.docker.remove_hub_data_credentials(
            config.image, Path(config.data_dir), created
        )
        remaining = self.docker.inspect_hub_data_credentials(
            config.image, Path(config.data_dir), created
        )
        if any(remaining.values()):
            raise InstallError(
                "reader session credential cleanup did not complete"
            )

    def _create_runtime(
        self,
        config: HubInstallConfig,
        install_id: str,
        compose_path: Path,
        environment_path: Path,
        *,
        image_id: str = "",
    ) -> None:
        """Start the hub from its written Compose document or Unraid spec."""
        if config.install_profile == "compose-existing":
            self.docker.compose_up(compose_path, config.install_name)
            return
        first = config.runtime.readers[0]
        self.docker.create_hub_container(
            HubContainerSpec(
                stop_seconds=_hub_docker_stop_seconds(config),
                name=config.install_name,
                image=image_id or config.image,
                env_file=environment_path,
                labels=_labels(config, install_id),
                primary_network=config.reader_networks[first.name],
                data_dir=Path(config.data_dir),
                ports=tuple(
                    (reader.published_port, reader.proxy_port)
                    for reader in config.runtime.readers
                ),
            )
        )
        for reader in config.runtime.readers[1:]:
            network = config.reader_networks[reader.name]
            if network != config.reader_networks[first.name]:
                self.docker.connect_network(network, config.install_name)
        self.docker.start_container(config.install_name)


    def _resume_install(self, config: HubInstallConfig, plan: HubPlan) -> HubState | None:
        directory = Path(config.state_dir)
        return _reconcile_install(
            HubStateStore(directory), InstallAttemptStore(directory), plan,
            lambda: HubDoctor(self.docker).run(config, plan, _operation_locked=True).ok,
        )

    def install(
        self,
        config: HubInstallConfig,
        plan: HubPlan,
        repository: Path,
        *,
        allow_existing_data: bool = False,
        _operation_locked: bool = False,
    ) -> HubState:
        if not _operation_locked:
            with OperationLock(Path(config.state_dir)):
                return self.install(
                    config,
                    plan,
                    repository,
                    allow_existing_data=allow_existing_data,
                    _operation_locked=True,
                )
        recovered = self._resume_install(config, plan)
        if recovered is not None:
            return recovered
        attempt_store = InstallAttemptStore(
            Path(config.state_dir),
            additional_allowed_files=frozenset(
                {
                    "deployment.hub.compose.json",
                    "hub.env",
                    "topology-migration.json",
                }
            ),
        )
        retry_evidence: dict[str, object] | None = None
        if attempt_store.path.exists():
            try:
                retry_evidence = attempt_store.load()
            except ConfigError as exc:
                raise InstallError(
                    "cleaned hub retry evidence could not be reloaded"
                ) from exc
            if not _cleaned_attempt_matches(retry_evidence, plan):
                raise InstallError(
                    "hub install attempt is not exact completed cleanup evidence"
                )
        prior_state = self._preflight(
            config,
            allow_existing_data=(
                allow_existing_data or retry_evidence is not None
            ),
        )
        install_id = str(uuid.uuid4())
        state_dir = Path(config.state_dir)
        ensure_directory_durable(state_dir)
        attempt = _install_attempt_payload(plan, install_id)
        try:
            attempt_store.save(attempt)
        except ConfigError as exc:
            raise InstallError("hub install attempt could not be committed") from exc
        image_id = ""
        data_dir = Path(config.data_dir)
        started = False
        session_keys_preexisting: dict[str, bool] = {}
        compose_path = state_dir / "deployment.hub.compose.json"
        environment_path = state_dir / "hub.env"
        try:
            attempt["status"] = "starting"
            attempt_store.save(attempt)
            image_labels = {
                LABEL_VERSION_KEY: config.identity.version,
                LABEL_REVISION_KEY: config.identity.sha,
                LABEL_SOURCE_KEY: "local-checkout",
                LABEL_TOPOLOGY_KEY: "hub",
            }
            if config.engine == "rust":
                self.docker.build_image(
                    Path(repository), config.image, image_labels,
                    dockerfile="Dockerfile.rust",
                )
            else:
                self.docker.build_image(Path(repository), config.image, image_labels)
            image_id = self._verify_image(config)
            ensure_directory_durable(data_dir, enforce_existing_mode=False)
            reader_names = tuple(
                reader.name for reader in config.runtime.readers
            )
            self.docker.prepare_hub_data_directory(
                config.image,
                data_dir,
                reader_names,
            )
            session_keys_preexisting = (
                self.docker.inspect_hub_data_credentials(
                    config.image, data_dir, reader_names
                )
            )
            if config.install_profile == "compose-existing":
                _write_private_environment(
                    environment_path,
                    config.environment,
                )
                _write_private_json(
                    compose_path, render_hub_compose(config, plan, install_id)
                )
                self.docker.compose_validate(compose_path, config.install_name)
                started = True
                self._create_runtime(config, install_id, compose_path, environment_path)
            else:
                _write_private_environment(environment_path, config.environment)
                started = True
                self._create_runtime(config, install_id, compose_path, environment_path)
            self.docker.wait_healthy(
                [config.install_name], self.health_timeout_seconds
            )
            self._probe(config)
            container = self._verify_hub(
                config,
                install_id,
                require_healthy=True,
                expected_image_id=image_id,
            )
            resources = copy.deepcopy(plan.resources)
            resources["hub"]["id"] = container["Id"]
            resources["hub"]["image_id"] = image_id
            state = replace(
                HubState.new(install_id=install_id, plan=plan),
                resources=resources,
            )
            return _publish_install(
                HubStateStore(state_dir), state, prior_state, attempt_store, config
            )
        except InstallCommitPending:
            raise
        except BaseException as exc:
            cleanup_errors: list[str] = []
            # A build or preparation failure cannot certify runtime cleanup.
            # Keep existing completed retry evidence exactly as the split
            # installers do, or remove the newly created pre-runtime attempt.
            if not started:
                try:
                    if retry_evidence is None:
                        attempt_store.remove()
                    else:
                        attempt_store.save(retry_evidence)
                except BaseException as cleanup_exc:
                    cleanup_errors.append(_bounded_error("journal", cleanup_exc))
                    attempt["status"] = "cleanup-failed"
                    attempt["cleanup_errors"] = cleanup_errors
                    try:
                        attempt_store.save(attempt)
                    except BaseException:
                        pass
                    raise InstallError(
                        f"{exc}; cleanup failed: {'; '.join(cleanup_errors)}"
                    ) from exc
                raise
            if started:
                try:
                    if config.install_profile == "compose-existing" and compose_path.exists():
                        self.docker.compose_down(
                            compose_path,
                            config.install_name,
                            _hub_docker_stop_seconds(config),
                        )
                    elif self.docker.inspect_container(config.install_name) is not None:
                        # Stop gracefully within the nested budget before
                        # the forced removal; never SIGKILL-first.
                        self.docker.stop_container(
                            config.install_name, _hub_docker_stop_seconds(config)
                        )
                        self.docker.remove_container(config.install_name)
                except BaseException as cleanup_exc:
                    cleanup_errors.append(_bounded_error("compose" if config.install_profile == "compose-existing" else "hub container", cleanup_exc))
            if started and not cleanup_errors:
                try:
                    self._remove_new_session_keys(
                        config, session_keys_preexisting
                    )
                except BaseException as cleanup_exc:
                    cleanup_errors.append(
                        _bounded_error("reader session credential", cleanup_exc)
                    )
            if cleanup_errors:
                attempt["status"] = "cleanup-failed"
                attempt["cleanup_errors"] = cleanup_errors
                try:
                    attempt_store.save(attempt)
                except BaseException as journal_exc:
                    cleanup_errors.append(_bounded_error("journal", journal_exc))
                raise InstallError(
                    f"{exc}; cleanup failed: {'; '.join(cleanup_errors)}"
                ) from exc
            attempt["status"] = "cleaned"
            attempt["cleanup_errors"] = []
            try:
                attempt_store.save(attempt)
            except BaseException as cleanup_exc:
                cleanup_errors.append(_bounded_error("journal", cleanup_exc))
                attempt["status"] = "cleanup-failed"
                attempt["cleanup_errors"] = cleanup_errors
                try:
                    attempt_store.save(attempt)
                except BaseException:
                    pass
                raise InstallError(
                    f"{exc}; cleanup failed: {'; '.join(cleanup_errors)}"
                ) from exc
            raise


def _recorded_hub_image_id(state: HubState) -> str:
    """The exact hub image ID recorded in state, or "" when none is recorded."""
    image_id = str(state.resources.get("hub", {}).get("image_id", ""))
    if image_id and not re.fullmatch(r"sha256:[0-9a-f]{64}", image_id):
        raise InstallError("hub state image identity is invalid")
    return image_id


class HubDoctor:
    def __init__(self, docker):
        self.docker = docker

    def run(
        self,
        config: HubInstallConfig,
        plan: HubPlan,
        *,
        deep: bool = False,
        _operation_locked: bool = False,
    ) -> HubDoctorReport:
        if not _operation_locked:
            with OperationLock(Path(config.state_dir), create=False):
                return self.run(
                    config,
                    plan,
                    deep=deep,
                    _operation_locked=True,
                )
        checks: list[dict[str, str]] = []

        def check(name: str, operation) -> bool:
            try:
                operation()
            except Exception as exc:
                checks.append({"name": name, "status": "failed", "detail": str(exc)})
                return False
            checks.append({"name": name, "status": "ok", "detail": "verified"})
            return True

        holder: dict[str, HubState] = {}

        def state_check() -> None:
            state = HubStateStore(Path(config.state_dir)).load()
            if state.status not in _ACTIVE_STATES:
                raise InstallError("hub deployment is not active")
            if any(
                getattr(state, key) != getattr(plan, key)
                for key in (
                    "version", "revision", "image", "config_fingerprint", "install_profile"
                )
            ):
                raise InstallError("hub state does not match this plan")
            holder["state"] = state

        if not check("state", state_check):
            return HubDoctorReport(False, checks)
        attempts = InstallAttemptStore(Path(config.state_dir))
        if attempts.path.exists() or attempts.path.is_symlink():
            check("install-attempt", lambda: _committed_attempt(attempts, holder["state"], plan))
        installer = HubInstaller(self.docker)
        check("docker", self.docker.require_available)
        check("external-readers", lambda: installer._verify_readers(config))
        def verify_runtime() -> None:
            recorded_image_id = _recorded_hub_image_id(holder["state"])
            # Inspect the recorded image before the container so a runtime
            # image that declares the admin ABI (the Python-free Rust image
            # after a recorded engine switch) is probed through bt-admin.
            self.docker.inspect_image(recorded_image_id or config.image)
            installer._verify_hub(
                config,
                holder["state"].install_id,
                require_healthy=True,
                expected_container_id=str(
                    holder["state"].resources.get("hub", {}).get("id", "")
                ),
                expected_image_id=recorded_image_id,
            )

        check("runtime", verify_runtime)
        check("runtime-dependencies", lambda: installer._probe(config))

        def verify_artifacts() -> None:
            state_dir = Path(config.state_dir)
            environment_path = state_dir / "hub.env"
            expected_environment = (
                config.environment
            )
            expected_text = "".join(
                f"{key}={value}\n"
                for key, value in sorted(expected_environment.items())
            )
            try:
                actual_environment = read_private_text(
                    state_dir, environment_path.name,
                    label="hub environment artifact",
                )
            except ConfigError as exc:
                raise InstallError(
                    "hub environment artifact is not trustworthy"
                ) from exc
            if actual_environment != expected_text:
                raise InstallError("hub environment artifact has drifted")
            if config.install_profile == "compose-existing":
                compose_path = state_dir / "deployment.hub.compose.json"
                try:
                    actual_compose = json.loads(read_private_text(
                        state_dir, compose_path.name,
                        label="hub Compose artifact",
                    ))
                except (ConfigError, json.JSONDecodeError) as exc:
                    raise InstallError(
                        "hub Compose artifact is not trustworthy"
                    ) from exc
                if not _matches_compose_artifact(
                    actual_compose, render_hub_compose(config, plan, holder["state"].install_id)
                ):
                    raise InstallError("hub Compose artifact has drifted")

        check("artifacts", verify_artifacts)

        check(
            "data-isolation",
            lambda: self.docker.verify_hub_data_directory(
                _recorded_hub_image_id(holder["state"]) or config.image,
                Path(config.data_dir),
                tuple(reader.name for reader in config.runtime.readers),
            ),
        )
        if deep and all(item["status"] == "ok" for item in checks):
            def verify_providers() -> None:
                try:
                    self.docker.probe_hub_providers(config.install_name)
                except Exception as exc:
                    raise InstallError("provider deep probe failed") from exc

            check("providers", verify_providers)
        return HubDoctorReport(all(item["status"] == "ok" for item in checks), checks)


def _hub_removal_evidence(data_dir: Path, readers: tuple[str, ...]) -> dict[str, dict]:
    """Host-visible metadata only; reader contents can be private to UID 101."""
    def directory(path: Path):
        try:
            metadata = path.lstat()
        except OSError as exc:
            raise InstallError(
                "hub reader session data directory is unavailable; restore the data volume and retry"
            ) from exc
        if not stat.S_ISDIR(metadata.st_mode):
            raise InstallError("hub reader session data path is not a directory")
        return metadata

    root = directory(data_dir)
    evidence = {}
    for reader in readers:
        reader_dir = data_dir / reader
        child = directory(reader_dir)
        evidence[reader] = {
            "removal_data_identity": [root.st_dev, root.st_ino, child.st_dev, child.st_ino,
                                      root.st_uid, child.st_uid],
            "removal_database_identity": _retained_database_identity(reader_dir, child),
        }
    return evidence


def _hub_removal_matches(credential: dict, evidence: dict) -> bool:
    saved = credential.get("removal_data_identity")
    current = evidence["removal_data_identity"]
    if saved == current:
        return True
    # Like split uninstall, allow changed mount device numbers only with
    # unchanged root/reader inodes and independent retained DB metadata.
    database = credential.get("removal_database_identity")
    return (
        isinstance(saved, list) and len(saved) == 6
        and saved[1] == current[1] and saved[3:] == current[3:]
        and database is not None and database == evidence["removal_database_identity"]
    )


class HubUninstaller:
    def __init__(self, docker):
        self.docker = docker

    def uninstall(
        self,
        config: HubInstallConfig,
        plan: HubPlan,
        *,
        _operation_locked: bool = False,
    ) -> HubState:
        if not _operation_locked:
            with OperationLock(Path(config.state_dir), create=False):
                return self.uninstall(config, plan, _operation_locked=True)
        store = HubStateStore(Path(config.state_dir))
        state = store.load()
        if state.status not in _ACTIVE_STATES | {"uninstalling", "uninstalled"}:
            raise InstallError("hub deployment is not active")
        if state.config_fingerprint != plan.config_fingerprint:
            raise InstallError("hub state does not match this plan")
        attempt_store = InstallAttemptStore(store.state_dir)
        committed_attempt = _committed_attempt(attempt_store, state, plan)
        if state.status == "uninstalled":
            if committed_attempt:
                try:
                    attempt_store.remove()
                except ConfigError as exc:
                    raise InstallError(
                        "hub uninstall completed but install-attempt reconciliation failed"
                    ) from exc
            return state
        expected_image_id = _recorded_hub_image_id(state)
        if self.docker.inspect_container(config.install_name) is not None:
            HubInstaller(self.docker)._verify_hub(
                config,
                state.install_id,
                require_healthy=False,
                expected_container_id=str(state.resources.get("hub", {}).get("id", "")),
                expected_image_id=expected_image_id,
            )
        current = state
        if state.status in _ACTIVE_STATES:
            current = replace(state, status="uninstalling")
            store.save(current)
        compose_path = Path(config.state_dir) / "deployment.hub.compose.json"
        if config.install_profile == "compose-existing" and compose_path.exists():
            self.docker.compose_down(
                compose_path, config.install_name, _hub_docker_stop_seconds(config)
            )
        elif self.docker.inspect_container(config.install_name) is not None:
            # Stop gracefully within the nested budget before the forced
            # removal; never SIGKILL-first.
            self.docker.stop_container(
                config.install_name, _hub_docker_stop_seconds(config)
            )
            self.docker.remove_container(config.install_name)
        if self.docker.inspect_container(config.install_name) is not None:
            raise InstallError("hub container removal did not complete")
        resources = copy.deepcopy(current.resources)
        resources["hub"]["removed"] = True
        readers = tuple(reader.name for reader in config.runtime.readers)
        pending_credentials = []
        for reader in readers:
            resource = resources.get(f"session_key_{reader}")
            expected = str(Path(config.data_dir) / reader / "reader_session_key")
            if (
                not isinstance(resource, dict)
                or resource.get("path") != expected
                or resource.get("ownership") != "owned-credential"
                or resource.get("retention") != "remove-on-uninstall"
            ):
                raise InstallError("hub session credential inventory does not match")
            if resource.get("removed") is not True:
                pending_credentials.append(reader)
        if pending_credentials:
            # Use the recorded image and learn whether it declares the admin
            # ABI (a Python-free runtime after an engine switch).
            image = expected_image_id or config.image
            self.docker.inspect_image(image)
            data_dir = Path(config.data_dir)
            pending = tuple(pending_credentials)
            evidence = _hub_removal_evidence(data_dir, pending)
            changed = tuple(reader for reader in pending if (
                "removal_data_identity" in resources[f"session_key_{reader}"]
                and not _hub_removal_matches(resources[f"session_key_{reader}"], evidence[reader])
            ))
            if changed:
                # A restored, still-present owned key can be reverified by
                # the existing image ABI. Absence on a different volume is
                # not sufficient evidence that unlink committed.
                present = self.docker.inspect_hub_data_credentials(image, data_dir, changed)
                if any(present.get(reader) is not True for reader in changed):
                    raise InstallError(
                        "hub reader session data directory identity changed; "
                        "restore the original volume or the owned key from backup and retry"
                    )
            for reader in pending:
                resource = resources[f"session_key_{reader}"]
                if "removal_data_identity" not in resource or reader in changed:
                    resource["removal_started"] = True
                    resource.update(evidence[reader])
            current = replace(current, resources=resources)
            store.save(current)
            if _hub_removal_evidence(data_dir, pending) != evidence:
                raise InstallError("hub reader session data directory identity changed; restore the data volume and retry")
            self.docker.remove_hub_data_credentials(
                image,
                data_dir,
                pending,
            )
            if _hub_removal_evidence(data_dir, pending) != evidence:
                raise InstallError("hub reader session data directory identity changed; restore the data volume and retry")
            for reader in pending:
                resource = resources[f"session_key_{reader}"]
                resource["removed"] = True
                resource.pop("removal_started", None)
                resource.pop("removal_data_identity", None)
                resource.pop("removal_database_identity", None)
        completed = replace(current, status="uninstalled", resources=resources)
        store.save(completed)
        if committed_attempt:
            try:
                attempt_store.remove()
            except ConfigError as exc:
                raise InstallError(
                    "hub uninstall completed but install-attempt reconciliation failed"
                ) from exc
        return completed


class _TopologyLocks:
    """Acquire every distinct lifecycle lock target in deterministic path order."""

    def __init__(self, profiles: Mapping[Path, str]):
        self.targets = operation_lock_targets(profiles)
        self.descriptors: list[int] = []

    def __enter__(self):
        try:
            for target in self.targets:
                target.mkdir(mode=0o700, parents=True, exist_ok=True)
                if target.is_symlink() or not target.is_dir():
                    raise ConfigError("topology lock target is unsafe")
                descriptor = os.open(
                    target,
                    os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0),
                )
                try:
                    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError as exc:
                    os.close(descriptor)
                    raise ConfigError(
                        "another btctl lifecycle operation is already in progress"
                    ) from exc
                self.descriptors.append(descriptor)
        except BaseException:
            self.__exit__(None, None, None)
            raise
        return self

    def __exit__(self, _type, _value, _traceback):
        for descriptor in reversed(self.descriptors):
            try:
                fcntl.flock(descriptor, fcntl.LOCK_UN)
            finally:
                os.close(descriptor)
        self.descriptors.clear()


class HubTopologyMigration:
    """Cut over exact active split states into one reversible schema-3 hub."""

    JOURNAL_SCHEMA = 1

    def __init__(self, docker, *, health_timeout_seconds: int = 90):
        self.docker = docker
        self.health_timeout_seconds = health_timeout_seconds

    def _refuse_cross_major(
        self, config: HubInstallConfig, source_paths: list[Path] = ()
    ) -> None:
        """Refuse managing another major's install before any mutation.

        A recorded hub state is checked against this checkout, as is every
        migration source state. A source counts as journaled only when a
        journal under the hub backup directory records its install ID with
        a v2 prior runtime; otherwise the guard fails closed.
        """
        checkout_major = config.identity.major_version
        recorded = recorded_state(config)
        if recorded is not None:
            refusal = cross_major_refusal(
                checkout_major,
                recorded.get("version"),
                v2_origin=journal_records_v2_origin(config),
            )
            if refusal:
                raise InstallError(refusal)
        for path in source_paths:
            state = StateStore(self._state_directory(Path(path))).load()
            refusal = cross_major_refusal(
                checkout_major,
                state.version,
                v2_origin=journal_records_v2_origin_for_install(
                    config.backup_dir, state.install_id
                ),
            )
            if refusal:
                raise InstallError(refusal)

    @staticmethod
    def _state_directory(path: Path) -> Path:
        candidate = Path(path)
        if candidate.name == "state.json":
            candidate = candidate.parent
        if not candidate.is_absolute() or candidate == Path("/") or ".." in candidate.parts:
            raise ConfigError("--from-state must be an absolute state directory or state.json")
        return candidate

    @contextmanager
    def _source_locks(self, config: HubInstallConfig, paths: list[Path]):
        def read_profiles():
            return {path: StateStore(path).load().install_profile for path in paths}

        source_profiles = read_profiles()
        hub = Path(config.state_dir)
        if hub in source_profiles:
            raise InstallError("migration source and hub state directories overlap")
        with _TopologyLocks({hub: config.install_profile, **source_profiles}):
            if read_profiles() != source_profiles:
                raise InstallError("migration source profiles changed during locking")
            yield

    def _sources(
        self, config: HubInstallConfig, source_paths: list[Path]
    ) -> dict[str, dict[str, object]]:
        expected = {reader.name for reader in config.runtime.readers}
        if len(source_paths) != len(expected):
            raise InstallError("migration requires one --from-state per enabled reader")
        sources: dict[str, dict[str, object]] = {}
        for raw in source_paths:
            state_dir = self._state_directory(raw)
            state = StateStore(state_dir).load()
            if state.status not in _ACTIVE_STATES:
                raise InstallError("migration source state is not active")
            if not isinstance(state.image, str) or not state.image:
                raise InstallError("migration source image identity is incomplete")
            if state.image.endswith("-rust") and not fresh_v3_migration_source(
                config, state.version, state.install_id
            ):
                raise InstallError("topology migration requires the original Python source; run rollback-engine first")
            reader = state.reader_type
            if reader not in expected or reader in sources:
                raise InstallError("migration source readers do not match the hub")
            resources = state.resources
            api = resources.get("api", {})
            proxy = resources.get("proxy", {})
            data = resources.get("data", {})
            if not all(
                isinstance(item, dict) for item in (api, proxy, data)
            ):
                raise InstallError("migration source inventory is incomplete")
            source = {
                "reader": reader,
                "state_dir": str(state_dir),
                "install_id": state.install_id,
                "api_name": api.get("name"),
                "api_id": api.get("id"),
                "proxy_name": proxy.get("name"),
                "proxy_id": proxy.get("id"),
                "data_dir": data.get("path"),
            }
            if any(not isinstance(source[name], str) or not source[name] for name in (
                "api_name", "api_id", "proxy_name", "proxy_id", "data_dir"
            )):
                raise InstallError("migration source identity is incomplete")
            sources[reader] = source
        if set(sources) != expected:
            raise InstallError("migration source readers do not match the hub")
        return sources

    def _verify_source_containers(
        self, sources: Mapping[str, dict[str, object]]
    ) -> dict[str, dict[str, str]]:
        statuses: dict[str, dict[str, str]] = {}
        for reader, source in sources.items():
            statuses[reader] = {}
            for role in ("api", "proxy"):
                name = str(source[f"{role}_name"])
                container = self.docker.inspect_container(name)
                if container is None or container.get("Id") != source[f"{role}_id"]:
                    raise InstallError("migration source container identity drifted")
                status = container.get("State", {}).get("Status")
                if status not in {"running", "exited", "created"}:
                    raise InstallError("migration source container is in an unsafe state")
                statuses[reader][role] = status
        return statuses

    @staticmethod
    def _validate_source_paths(
        config: HubInstallConfig, sources: Mapping[str, dict[str, object]]
    ) -> None:
        hub_paths = {
            "hub state": Path(config.state_dir),
            "hub data": Path(config.data_dir),
            "hub backup": Path(config.backup_dir),
        }
        source_paths: dict[str, Path] = {}
        for reader, source in sources.items():
            data_dir = Path(str(source.get("data_dir", "")))
            state_dir = Path(str(source.get("state_dir", "")))
            if (
                not data_dir.is_absolute()
                or data_dir == Path("/")
                or ".." in data_dir.parts
                or data_dir.is_symlink()
                or not data_dir.is_dir()
            ):
                raise InstallError("migration source data path is unsafe")
            database = data_dir / "translations.db"
            if database.is_symlink() or not database.is_file():
                raise InstallError("migration source translations.db is missing")
            if _paths_overlap(data_dir, state_dir):
                raise InstallError("migration source state and data paths overlap")
            for label, hub_path in hub_paths.items():
                if _paths_overlap(data_dir, hub_path) or _paths_overlap(
                    state_dir, hub_path
                ):
                    raise InstallError(f"migration source paths overlap {label}")
            source_paths[reader] = data_dir
        ordered = sorted(source_paths.items())
        for index, (reader, path) in enumerate(ordered):
            for other_reader, other_path in ordered[index + 1:]:
                if _paths_overlap(path, other_path):
                    raise InstallError(
                        f"migration source data paths overlap for {reader} and {other_reader}"
                    )

    @staticmethod
    def _validate_target_root(
        config: HubInstallConfig,
        journal: Mapping[str, object] | None,
    ) -> None:
        root = Path(config.data_dir)
        if root.is_symlink() or not root.is_dir():
            raise InstallError("hub migration data root is unsafe")
        entries = list(root.iterdir())
        if journal is None:
            if entries:
                raise InstallError("hub migration data root must be empty")
            return
        copied = journal.get("copied", {})
        if not isinstance(copied, dict):
            raise InstallError("topology migration copy evidence is invalid")
        readers = {reader.name for reader in config.runtime.readers}
        allowed = readers | {f".{reader}.migration.partial" for reader in readers}
        for entry in entries:
            if (
                entry.name not in allowed
                or entry.is_symlink()
                or not entry.is_dir()
            ):
                raise InstallError("hub migration data root has an unexpected entry")

    @staticmethod
    def _sync_directory(path: Path) -> None:
        descriptor = os.open(
            path,
            os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0),
        )
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)

    def _copy_reader_data(
        self,
        *,
        reader: str,
        source_data: Path,
        data_root: Path,
        evidence: object,
    ) -> dict[str, object]:
        target = data_root / reader
        work = data_root / f".{reader}.migration.partial"
        _sqlite_integrity(source_data, checkpoint=True)
        source_manifest, source_files = _tree_manifest(source_data)
        expected = {"manifest": source_manifest, "files": source_files}
        if evidence:
            if evidence != expected or work.exists() or work.is_symlink():
                raise InstallError("copied migration data has drifted")
            manifest, files = _tree_manifest(target)
            if {"manifest": manifest, "files": files} != expected:
                raise InstallError("copied migration data has drifted")
            return expected
        if target.exists() or target.is_symlink():
            if work.exists() or work.is_symlink():
                raise InstallError("migration copy has conflicting recovery trees")
            manifest, files = _tree_manifest(target)
            if {"manifest": manifest, "files": files} != expected:
                raise InstallError("unjournaled migration copy does not match its source")
            return expected
        if work.exists() or work.is_symlink():
            if work.is_symlink() or not work.is_dir():
                raise InstallError("migration partial copy is unsafe")
            manifest, files = _tree_manifest(work)
            if {"manifest": manifest, "files": files} == expected:
                _make_tree_durable(work)
                os.replace(work, target)
                self._sync_directory(data_root)
                return expected
            shutil.rmtree(work)
            self._sync_directory(data_root)
        _secure_copy_atomic(source_data, target, work)
        manifest, files = _tree_manifest(target)
        if {"manifest": manifest, "files": files} != expected:
            raise InstallError("published migration copy does not match its source")
        return expected

    def _restart_sources(self, journal: Mapping[str, object]) -> None:
        sources = journal.get("sources", {})
        initial = journal.get("initial_statuses", {})
        if not isinstance(sources, dict) or not isinstance(initial, dict):
            raise InstallError("topology migration journal is incomplete")
        names: list[str] = []
        for reader, source in sources.items():
            statuses = initial.get(reader, {})
            if not isinstance(source, dict) or not isinstance(statuses, dict):
                raise InstallError("topology migration journal source is invalid")
            for role in ("api", "proxy"):
                if statuses.get(role) == "running":
                    name = str(source[f"{role}_name"])
                    current = self.docker.inspect_container(name)
                    if current is None or current.get("Id") != source[f"{role}_id"]:
                        raise InstallError("cannot restore a drifted migration source")
                    if current.get("State", {}).get("Status") != "running":
                        self.docker.start_container(name)
                    names.append(name)
        if names:
            self.docker.wait_healthy(names, self.health_timeout_seconds)

    @staticmethod
    def _journal_path(config: HubInstallConfig) -> Path:
        return Path(config.state_dir) / "topology-migration.json"

    def _load_journal(self, config: HubInstallConfig) -> dict[str, object]:
        path = self._journal_path(config)
        try:
            payload = json.loads(
                read_private_text(
                    path.parent, path.name, label="topology migration journal"
                )
            )
        except (ConfigError, json.JSONDecodeError) as exc:
            raise InstallError("topology migration journal is unreadable") from exc
        if not isinstance(payload, dict) or payload.get("schema_version") != self.JOURNAL_SCHEMA:
            raise InstallError("topology migration journal schema is unsupported")
        return payload

    def _save_journal(
        self, config: HubInstallConfig, journal: Mapping[str, object]
    ) -> None:
        payload = dict(journal)
        payload["schema_version"] = self.JOURNAL_SCHEMA
        _write_private_json(self._journal_path(config), payload)

    def migrate(
        self,
        config: HubInstallConfig,
        plan: HubPlan,
        repository: Path,
        source_paths: list[Path],
    ) -> HubState:
        if _effective_uid() != 0:
            raise InstallError(
                "topology migration must run as root to preserve private source credentials"
            )
        normalized = [self._state_directory(path) for path in source_paths]
        self._refuse_cross_major(config, normalized)
        with self._source_locks(config, normalized):
            self._refuse_cross_major(config, normalized)
            if switch_in_progress(config):
                raise InstallError("topology migration is refused while an engine switch is recorded; run rollback-engine first")
            ensure_directory_durable(Path(config.state_dir))
            data_root = Path(config.data_dir)
            ensure_directory_durable(data_root, enforce_existing_mode=False)
            journal_path = self._journal_path(config)
            if journal_path.exists():
                journal = self._load_journal(config)
                if journal.get("status") not in {"prepared", "copying", "failed"}:
                    raise InstallError("topology migration is already finalized")
                sources = journal.get("sources")
                if not isinstance(sources, dict):
                    raise InstallError("topology migration journal is incomplete")
                current_sources = self._sources(config, normalized)
                if sources != current_sources:
                    raise InstallError("migration sources do not match the journal")
                self._validate_source_paths(config, sources)
                self._validate_target_root(config, journal)
            else:
                sources = self._sources(config, normalized)
                self._validate_source_paths(config, sources)
                self._validate_target_root(config, None)
                statuses = self._verify_source_containers(sources)
                journal = {
                    "status": "prepared",
                    "migration_id": str(uuid.uuid4()),
                    "hub_fingerprint": plan.config_fingerprint,
                    "sources": sources,
                    "initial_statuses": statuses,
                    "copied": {},
                }
                self._save_journal(config, journal)
            if journal.get("hub_fingerprint") != plan.config_fingerprint:
                raise InstallError("hub plan does not match the migration journal")
            hub_store = HubStateStore(Path(config.state_dir))
            if hub_store.path.exists():
                recovered = hub_store.load()
                if (
                    recovered.status in _ACTIVE_STATES
                    and recovered.config_fingerprint == plan.config_fingerprint
                ):
                    installer = HubInstaller(self.docker)
                    pending = installer._resume_install(config, plan)
                    if pending is None:
                        installer._verify_hub(
                            config,
                            recovered.install_id,
                            require_healthy=True,
                            expected_container_id=str(recovered.resources.get("hub", {}).get("id", "")),
                            expected_image_id=str(
                                recovered.resources.get("hub", {}).get("image_id", "")
                            ),
                        )
                    elif pending != recovered:
                        raise InstallError("hub state changed during migration recovery")
                    journal["status"] = "committed"
                    journal["hub_install_id"] = recovered.install_id
                    self._save_journal(config, journal)
                    return recovered
            copied = journal.get("copied", {})
            if not isinstance(copied, dict):
                raise InstallError("topology migration copy evidence is invalid")
            statuses = self._verify_source_containers(sources)
            journal["status"] = "copying"
            self._save_journal(config, journal)
            installed_state: HubState | None = None
            try:
                for reader, source in sources.items():
                    for role in ("proxy", "api"):
                        if statuses[reader][role] == "running":
                            name = str(source[f"{role}_name"])
                            container = self.docker.inspect_container(name)
                            if container is None or container.get("Id") != source[f"{role}_id"]:
                                raise InstallError("migration source container identity drifted")
                            seconds = docker_stop_seconds(_container_environment(container))
                            self.docker.stop_container(name, seconds)
                for reader, source in sources.items():
                    source_data = Path(str(source["data_dir"]))
                    evidence = copied.get(reader)
                    copied[reader] = self._copy_reader_data(
                        reader=reader,
                        source_data=source_data,
                        data_root=data_root,
                        evidence=evidence,
                    )
                    if not evidence:
                        journal["copied"] = copied
                        self._save_journal(config, journal)
                installed_state = HubInstaller(
                    self.docker,
                    health_timeout_seconds=self.health_timeout_seconds,
                ).install(
                    config,
                    plan,
                    repository,
                    allow_existing_data=True,
                    _operation_locked=True,
                )
            except InstallCommitPending:
                # A published hub may be serving writes. Preserve the copy
                # journal and never restart the split writers on this path.
                raise
            except BaseException as exc:
                cleanup_failed = False
                if installed_state is not None:
                    try:
                        HubUninstaller(self.docker).uninstall(
                            config, plan, _operation_locked=True
                        )
                    except BaseException:
                        journal["hub_cleanup"] = "failed"
                        cleanup_failed = True
                else:
                    try:
                        cleanup_failed = (
                            self.docker.inspect_container(config.install_name)
                            is not None
                        )
                    except BaseException:
                        cleanup_failed = True
                    if cleanup_failed:
                        journal["hub_cleanup"] = "failed"
                journal["status"] = "failed"
                journal["error"] = exc.__class__.__name__
                journal_write_failed = False
                try:
                    self._save_journal(config, journal)
                except BaseException:
                    journal_write_failed = True
                if cleanup_failed:
                    raise InstallError(
                        "hub commit failed and cleanup is incomplete; source runtimes remain stopped"
                    ) from exc
                self._restart_sources(journal)
                if journal_write_failed:
                    raise InstallError(
                        "hub migration failed and its recovery journal could not be updated"
                    ) from exc
                raise
            journal["status"] = "committed"
            journal["hub_install_id"] = installed_state.install_id
            try:
                self._save_journal(config, journal)
            except BaseException as exc:
                raise InstallError(
                    "hub is active but its migration journal commit is pending; rerun migrate-topology"
                ) from exc
            return installed_state

    def rollback(
        self, config: HubInstallConfig, plan: HubPlan
    ) -> HubState:
        self._refuse_cross_major(config)
        preview = self._load_journal(config)
        preview_sources = preview.get("sources", {})
        if not isinstance(preview_sources, dict):
            raise InstallError("topology migration journal is incomplete")
        source_state_dirs = [
            Path(str(source.get("state_dir", "")))
            for source in preview_sources.values()
            if isinstance(source, dict)
        ]
        with self._source_locks(config, [self._state_directory(path) for path in source_state_dirs]):
            if switch_in_progress(config):
                raise InstallError("topology rollback is refused while an engine switch is recorded; run rollback-engine first")
            journal = self._load_journal(config)
            if journal.get("migration_id") != preview.get("migration_id"):
                raise InstallError("topology migration journal changed during rollback")
            if journal.get("sources") != preview_sources:
                raise InstallError("topology migration sources changed during rollback")
            status = journal.get("status")
            if status not in {"committed", "rolled_back"}:
                raise InstallError("only a committed topology migration can roll back")
            store = HubStateStore(Path(config.state_dir))
            state = store.load()
            if (journal.get("hub_install_id") != state.install_id
                    or journal.get("hub_fingerprint") != plan.config_fingerprint
                    or state.config_fingerprint != plan.config_fingerprint):
                raise InstallError("topology migration journal does not match the hub deployment")
            if status == "rolled_back" and state.status != "rolled_back":
                raise InstallError("rolled-back topology journal does not match final hub state")
            if status == "committed":
                self._verify_source_containers(preview_sources)
            if state.status != "rolled_back":
                state = HubUninstaller(self.docker).uninstall(config, plan, _operation_locked=True)
            _verify_completed_hub_state(config, state)
            if self.docker.inspect_container(config.install_name) is not None:
                raise InstallError("hub container removal did not complete")
            if status == "rolled_back":
                return state
            self._restart_sources(journal)
            rolled_back = replace(state, status="rolled_back")
            if state.status != "rolled_back":
                store.save(rolled_back)
            journal["status"] = "rolled_back"
            self._save_journal(config, journal)
            return rolled_back
