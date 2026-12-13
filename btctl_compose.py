"""Deterministic Compose model and safe installation orchestration."""

from __future__ import annotations

import copy
import hashlib
import json
import os
import tempfile
import uuid
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Protocol, TypeVar

from hub_runtime import docker_stop_seconds
from btctl_auth import render_authentik_edge
from btctl_engine import archive_stale_engine_journal, engine_policy_error
from btctl_core import (
    ConfigError,
    DeploymentPlan,
    DeploymentState,
    DockerProbeBase,
    InstallAttemptStore,
    InstallConfig,
    LABEL_INSTALL_ID_KEY,
    LABEL_MANAGED_BY_KEY,
    LABEL_MANAGED_BY_VALUE,
    LABEL_NAMESPACE,
    LABEL_READER_KEY,
    LABEL_REVISION_KEY,
    LABEL_ROLE_KEY,
    LABEL_SOURCE_KEY,
    LABEL_VERSION_KEY,
    LEGACY_LABEL_NAMESPACE,
    LEGACY_LABEL_INSTALL_ID_KEY,
    LEGACY_LABEL_MANAGED_BY_KEY,
    LEGACY_LABEL_REVISION_KEY,
    LEGACY_LABEL_ROLE_KEY,
    LEGACY_LABEL_SOURCE_KEY,
    LEGACY_LABEL_VERSION_KEY,
    OperationLock,
    StatePublicationUncertain,
    StateStore,
    _fsync_directory,
    ensure_directory_durable,
    is_lower_release_version,
    is_v3_fix_forward_path,
    read_private_text,
)


if TYPE_CHECKING:
    from btctl_hub import HubPlan, HubState, HubStateStore


_InstalledState = TypeVar("_InstalledState", DeploymentState, "HubState")


class InstallError(RuntimeError):
    """A live deployment precondition or postcondition was not satisfied."""


def _require_runtime_engine(config, labels: dict, image_id: object) -> None:
    """Python images only, unless the engine journal records this exact image.

    ADR-023 keeps the released operator Python-only; ADR-025 admits a Rust
    image solely as the recorded runtime of a journaled engine switch.
    """
    error = engine_policy_error(config, labels, image_id)
    if error is not None:
        raise InstallError(error)


class InstallCommitPending(InstallError):
    """State may own the running deployment. Never roll it back on this error."""


def _publish_install(
    store: StateStore | HubStateStore,
    state: _InstalledState,
    previous: _InstalledState | None,
    attempts: InstallAttemptStore,
    config,
) -> _InstalledState:
    """Only permit rollback if the pre-install state is provably unchanged."""
    try:
        if previous is not None:
            store.archive(previous)
        try:
            archive_stale_engine_journal(config, state.install_id)
        except ConfigError as exc:
            raise InstallError(str(exc)) from exc
        store.save(state)
    except BaseException as exc:
        # Even a pre-rename failure may roll back only while the original
        # destination is intact. An uncertain rename always preserves evidence.
        try:
            store.path.lstat()
        except FileNotFoundError:
            unchanged = previous is None
        except OSError:
            unchanged = False
        else:
            try:
                unchanged = previous is not None and store.load() == previous
            except Exception:
                unchanged = False
        if unchanged and not isinstance(exc, StatePublicationUncertain):
            raise
        raise InstallCommitPending(
            "install state publication is uncertain; runtime and credentials preserved. "
            "Run doctor and retry the same operation with the same configuration"
        ) from exc
    try:
        attempts.remove()
    except BaseException as exc:
        raise InstallCommitPending(
            "runtime state committed but install-attempt cleanup failed; "
            "run doctor before further lifecycle operations"
        ) from exc
    return state


def _completed_uninstall_for_reinstall(
    config: InstallConfig,
    plan: DeploymentPlan,
    *,
    allow_rolled_back: bool = False,
) -> DeploymentState | None:
    """Allow reuse only after this exact managed runtime was fully removed."""
    store = StateStore(Path(config.state_dir))
    if not store.path.exists():
        return None
    state = store.load()
    allowed_statuses = {"uninstalled"}
    if allow_rolled_back:
        allowed_statuses.add("rolled_back")
    if state.status not in allowed_statuses:
        raise InstallError("deployment state already exists; use doctor or upgrade")
    if state.install_profile != config.install_profile:
        raise InstallError("completed uninstall belongs to a different install profile")
    if is_v3_fix_forward_path(config.identity.version, state.version):
        try:
            lower = is_lower_release_version(config.identity.version, state.version)
        except ConfigError as exc:
            raise InstallError(
                "completed uninstall recorded version is invalid; refusing reinstall"
            ) from exc
        if lower:
            raise InstallError(
                f"checkout version {config.identity.version} is lower than the "
                f"completed uninstall version {state.version}; refusing reinstall"
            )
        history_dir = Path(config.state_dir) / "history"
        history_name = f"{state.install_id}-{state.status}.json"
        if (history_dir / history_name).exists() or (history_dir / history_name).is_symlink():
            try:
                archived = json.loads(
                    read_private_text(history_dir, history_name, label="state history")
                )
            except (ConfigError, json.JSONDecodeError) as exc:
                raise InstallError(
                    "completed uninstall does not match its archived state history"
                ) from exc
            if archived != state.to_dict():
                raise InstallError(
                    "completed uninstall does not match its archived state history"
                )
    identities = {
        "api": "name",
        "proxy": "name",
        "private_network": "name",
        "data": "path",
    }
    for resource_name, identity_key in identities.items():
        old = state.resources.get(resource_name)
        new = plan.resources.get(resource_name)
        if (
            not isinstance(old, dict)
            or not isinstance(new, dict)
            or old.get(identity_key) != new.get(identity_key)
        ):
            raise InstallError(
                "completed uninstall does not match this runtime and data identity"
            )
    for resource_name in ("api", "proxy", "private_network"):
        if state.resources[resource_name].get("removed") is not True:
            raise InstallError("completed uninstall has incomplete removal evidence")
    if config.install_profile == "unraid":
        for resource_name in ("api_template", "proxy_template"):
            old = state.resources.get(resource_name)
            new = plan.resources.get(resource_name)
            if (
                not isinstance(old, dict)
                or not isinstance(new, dict)
                or old.get("path") != new.get("path")
                or old.get("removed") is not True
            ):
                raise InstallError("completed uninstall has incomplete template evidence")
    return state


def _validate_data_destination(path: Path, *, allow_nonempty: bool) -> None:
    if path.is_symlink():
        raise InstallError("BT_DATA_DIR must not be a symbolic link")
    if not path.exists():
        return
    if not path.is_dir():
        raise InstallError("BT_DATA_DIR must be a directory")
    try:
        nonempty = next(path.iterdir(), None) is not None
    except OSError as exc:
        raise InstallError("BT_DATA_DIR could not be inspected safely") from exc
    if nonempty and not allow_nonempty:
        raise InstallError(
            "BT_DATA_DIR must be empty for a fresh install; existing data requires "
            "exact managed uninstall or migration evidence"
        )


def _install_attempt_payload(
    plan: DeploymentPlan | HubPlan,
    install_id: str,
    *,
    status: str = "prepared",
    cleanup_errors: list[str] | None = None,
) -> dict[str, object]:
    return {
        "install_id": install_id,
        "status": status,
        "version": plan.version,
        "revision": plan.revision,
        "image": plan.image,
        "config_fingerprint": plan.config_fingerprint,
        "install_profile": plan.install_profile,
        "resources": copy.deepcopy(plan.resources),
        "cleanup_errors": list(cleanup_errors or []),
    }


def _cleaned_attempt_matches(
    attempt: dict[str, object], plan: DeploymentPlan | HubPlan
) -> bool:
    """Authorize retained-data retry only from exact completed cleanup evidence."""
    return (
        attempt.get("status") == "cleaned"
        and attempt.get("version") == plan.version
        and attempt.get("revision") == plan.revision
        and attempt.get("image") == plan.image
        and attempt.get("config_fingerprint") == plan.config_fingerprint
        and attempt.get("install_profile") == plan.install_profile
        and attempt.get("resources") == plan.resources
        and attempt.get("cleanup_errors") == []
    )


def _committed_attempt(
    attempts: InstallAttemptStore,
    state: DeploymentState | HubState,
    plan: DeploymentPlan | HubPlan,
) -> dict[str, object] | None:
    """Require the exact journal identity before diagnosis or lifecycle cleanup."""
    try:
        attempts.path.lstat()
    except FileNotFoundError:
        return None
    try:
        attempt = attempts.load()
    except (ConfigError, OSError) as exc:
        raise InstallCommitPending("install attempt is unreadable, preserve it and run doctor") from exc
    if state.status in {"uninstalled", "rolled_back"} and _cleaned_attempt_matches(attempt, plan):
        return None
    expected = _install_attempt_payload(plan, state.install_id, status="starting")
    if any(attempt[key] != value for key, value in expected.items()) or any(
        getattr(state, key) != getattr(plan, key)
        for key in ("version", "revision", "image", "config_fingerprint", "install_profile")
    ):
        raise InstallCommitPending("install attempt does not match committed state, run doctor")
    return attempt


def _reconcile_install(
    store: StateStore | HubStateStore,
    attempts: InstallAttemptStore,
    plan: DeploymentPlan | HubPlan,
    verify_runtime: Callable[[], bool],
) -> DeploymentState | HubState | None:
    """Finish an interrupted commit under the operation lock, without rebuilding."""
    if not attempts.path.exists() or not store.path.exists():
        return None
    try:
        state = store.load()
        attempt = _committed_attempt(attempts, state, plan)
        if attempt is None:
            return None
        if state.status not in {"installed", "adopted"}:
            raise InstallCommitPending("pending install has no matching active state, run doctor")

        # Only the IDs and digests acquired during installation may extend
        # the planned inventory. Doctor verifies them against the live runtime.
        resources = copy.deepcopy(plan.resources)
        for role, fields in (
            ("api", ("id",)), ("proxy", ("id",)), ("private_network", ("id",)),
            ("hub", ("id", "image_id")), ("identity_edge_config", ("sha256",)),
            ("api_template", ("sha256",)), ("proxy_template", ("sha256",)),
        ):
            if role not in resources:
                continue
            actual = state.resources.get(role)
            for field in fields:
                value = actual.get(field) if isinstance(actual, dict) else None
                if not isinstance(value, str) or not value:
                    raise InstallCommitPending("published resource identity is incomplete, run doctor")
                resources[role][field] = value
        planned = type(state).new(install_id=state.install_id, plan=plan)
        if state != replace(planned, status=state.status, resources=resources):
            raise InstallCommitPending("published installation does not match this plan, run doctor")
        if not verify_runtime():
            raise InstallCommitPending("published deployment failed verification, run doctor")
        _fsync_directory(store.state_dir)
        if store.load() != state:
            raise InstallCommitPending("install evidence changed during recovery, run doctor")
        attempts.remove(expected=attempt)
        return state
    except (ConfigError, OSError) as exc:
        raise InstallCommitPending(
            "install evidence could not be reconciled; run doctor before retrying"
        ) from exc


def _resume_split_install(
    docker: ComposeDocker, config: InstallConfig, plan: DeploymentPlan
) -> DeploymentState | None:
    def verify() -> bool:
        # The lifecycle module itself imports both split installers.
        from btctl_lifecycle import DeploymentDoctor

        return DeploymentDoctor(docker).run(config, plan, _operation_locked=True).ok

    directory = Path(config.state_dir)
    return _reconcile_install(
        StateStore(directory), InstallAttemptStore(directory), plan, verify
    )


def _bounded_error(label: str, error: BaseException) -> str:
    detail = " ".join(str(error).split()) or error.__class__.__name__
    return f"{label}: {detail}"[:512]


def _managed_credential_present(path: Path) -> bool:
    """Check one exact credential path without following a final symlink."""
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise InstallError("reader session credential could not be inspected") from exc
    return True


def _remove_new_session_key(
    docker: "ComposeDocker",
    config: InstallConfig,
    *,
    preexisting: bool,
) -> None:
    """Remove only a key created by this uncommitted install attempt."""
    if not config.uses_reader_session or preexisting:
        return
    data_dir = Path(config.data_dir)
    key_path = data_dir / "reader_session_key"
    if not _managed_credential_present(key_path):
        return
    docker.remove_data_credential(config.image, data_dir, key_path.name)
    if _managed_credential_present(key_path):
        raise InstallError("reader session credential cleanup did not complete")


def _probe_runtime_dependencies(
    docker: "ComposeDocker",
    config: InstallConfig,
    plan: DeploymentPlan,
) -> None:
    api = str(plan.resources["api"]["name"])
    proxy = str(plan.resources["proxy"]["name"])
    docker.probe_http(proxy, f"{config.reader_upstream}/")
    if config.reader_type == "kavita":
        docker.probe_reader_auth(api, "kavita", f"{config.reader_upstream}/api/Account")
    elif config.uses_reader_session:
        # CWA answers an unauthenticated session with its HTML login page (200).
        docker.probe_reader_auth(api, "cwa", f"{config.reader_upstream}/ajax/emailstat")
    else:
        docker.probe_auth(
            api,
            f"{config.authentik_outpost_url}"
            f"/outpost.goauthentik.io/auth/{config.reverse_proxy}",
        )
    docker.probe_sqlite(api, "/app/data/translations.db")


class ComposeDocker(DockerProbeBase, Protocol):
    def build_image(
        self, repository: Path, image: str, labels: dict[str, str],
        *, dockerfile: str = "Dockerfile",
    ) -> None: ...
    def prepare_data_directory(self, image: str, path: Path) -> None: ...
    def remove_data_credential(self, image: str, path: Path, filename: str) -> None: ...
    def compose_validate(self, document: Path, project: str) -> None: ...
    def compose_up(self, document: Path, project: str) -> None: ...
    def compose_down(self, document: Path, project: str, timeout_seconds: int = 20) -> None: ...


def _labels(config: InstallConfig, role: str, install_id: str) -> dict[str, str]:
    labels = {
        LABEL_MANAGED_BY_KEY: LABEL_MANAGED_BY_VALUE,
        LABEL_INSTALL_ID_KEY: install_id,
        LABEL_ROLE_KEY: role,
        LABEL_VERSION_KEY: config.identity.version,
        LABEL_REVISION_KEY: config.identity.sha,
        LABEL_READER_KEY: config.reader_type,
        LEGACY_LABEL_MANAGED_BY_KEY: LABEL_MANAGED_BY_VALUE,
        LEGACY_LABEL_INSTALL_ID_KEY: install_id,
        LEGACY_LABEL_ROLE_KEY: role,
        LEGACY_LABEL_VERSION_KEY: config.identity.version,
        LEGACY_LABEL_REVISION_KEY: config.identity.sha,
    }
    if config.reader_type != "cwa":
        labels = {
            key: value
            for key, value in labels.items()
            if not key.startswith(f"{LEGACY_LABEL_NAMESPACE}.")
        }
    return labels


def _verify_private_network(
    config: InstallConfig,
    install_id: str,
    network: dict | None,
    *,
    expected_id: str | None = None,
    allow_legacy_labels: bool = False,
) -> str:
    labels = network.get("Labels", {}) if network else {}
    identifier = network.get("Id") if network else None
    expected_labels = _labels(config, "private-network", install_id)
    labels_match = all(
        labels.get(key) == value for key, value in expected_labels.items()
    )
    if allow_legacy_labels and config.reader_type == "cwa":
        labels_match = all(
            labels.get(key) == value
            for key, value in expected_labels.items()
            if key.startswith(f"{LEGACY_LABEL_NAMESPACE}.")
        )
    if (
        not isinstance(identifier, str)
        or not identifier
        or (expected_id is not None and identifier != expected_id)
        or network.get("Internal") is not True
        or not labels_match
    ):
        raise InstallError("private network ownership or isolation does not match")
    return identifier


def _service_security() -> dict[str, object]:
    return {
        "user": "101:102",
        "privileged": False,
        "read_only": True,
        "cap_drop": ["ALL"],
        "security_opt": ["no-new-privileges:true"],
        "restart": "unless-stopped",
    }


def _compose_literal(value: str) -> str:
    """Preserve one validated value across Compose interpolation."""
    return value.replace("$", "$$")


def _compose_environment_text(values: dict[str, str]) -> str:
    """Render a raw private Compose env-file without altering validated values."""
    if any("\n" in key or "\n" in value for key, value in values.items()):
        raise InstallError("Compose environment contains an unsupported newline")
    return "".join(
        f"{key}={value}\n" for key, value in sorted(values.items())
    )


def _compose_api_environment(config: InstallConfig, install_id: str) -> dict[str, str]:
    return {
        **config.api_environment(),
        "BT_ROLE": "api",
        **(
            {"BT_READER_CONNECTOR_ID": install_id}
            if config.uses_reader_session
            else {}
        ),
    }


def _compose_proxy_environment(config: InstallConfig) -> dict[str, str]:
    return {
        **config.proxy_environment(),
        "BT_ROLE": "proxy",
        "BT_API_UPSTREAM": "http://translator-api:8390",
    }


def _matches_compose_artifact(actual: object, expected: dict) -> bool:
    """Accept an exact current document or the complete pre-grace format."""
    if actual == expected:
        return True
    previous = copy.deepcopy(expected)
    for service in previous["services"].values():
        if "stop_grace_period" not in service:
            return False
        del service["stop_grace_period"]
        service.pop("stop_signal", None)
    return actual == previous


def _split_stop_seconds(config: InstallConfig) -> int:
    return docker_stop_seconds(config.api_environment())


def render_compose(
    config: InstallConfig,
    plan: DeploymentPlan,
    install_id: str,
    *,
    _inline_environment: bool = False,
) -> dict[str, object]:
    """Return a JSON-compatible model that never claims reader ownership."""
    api_environment = _compose_api_environment(config, install_id)
    proxy_environment = _compose_proxy_environment(config)
    state_dir = Path(config.state_dir)
    api_networks: dict[str, object] = {"private": {"aliases": ["translator-api"]}}
    if config.uses_reader_session:
        api_networks["reader"] = {}
    else:
        api_networks["edge"] = {}
    proxy_networks: dict[str, object] = {
        "private": {"aliases": ["translator-proxy"]},
        "reader": {},
    }
    if config.edge_network:
        proxy_networks["edge"] = {}

    api = {
        "image": config.image,
        "pull_policy": "never",
        "container_name": plan.resources["api"]["name"],
        **(
            {
                "environment": {
                    key: _compose_literal(value)
                    for key, value in api_environment.items()
                }
            }
            if _inline_environment
            else {
                "env_file": [{
                    "path": _compose_literal(str(state_dir / "api.env")),
                    "required": True,
                    "format": "raw",
                }]
            }
        ),
        "labels": _labels(config, "api", install_id),
        "volumes": [
            {
                "type": "bind",
                "source": _compose_literal(config.data_dir),
                "target": "/app/data",
            }
        ],
        "tmpfs": ["/tmp:rw,noexec,nosuid,size=67108864,uid=101,gid=102,mode=700"],
        "pids_limit": 256,
        "mem_limit": "1g",
        "cpus": 2.0,
        "extra_hosts": ["host.docker.internal:host-gateway"],
        "networks": api_networks,
        **_service_security(),
    }
    proxy = {
        "image": config.image,
        "pull_policy": "never",
        "container_name": plan.resources["proxy"]["name"],
        **(
            {
                "environment": {
                    key: _compose_literal(value)
                    for key, value in proxy_environment.items()
                }
            }
            if _inline_environment
            else {
                "env_file": [{
                    "path": _compose_literal(str(state_dir / "proxy.env")),
                    "required": True,
                    "format": "raw",
                }]
            }
        ),
        "labels": _labels(config, "proxy", install_id),
        "tmpfs": ["/tmp:rw,noexec,nosuid,size=67108864,uid=101,gid=102,mode=700"],
        "pids_limit": 64,
        "mem_limit": "128m",
        "cpus": 0.5,
        "depends_on": {"api": {"condition": "service_healthy"}},
        "networks": proxy_networks,
        **_service_security(),
    }
    if config.proxy_port is not None:
        proxy["ports"] = [
            {"target": 8080, "published": config.proxy_port, "protocol": "tcp"}
        ]

    if not _inline_environment:
        api["stop_grace_period"] = proxy["stop_grace_period"] = f"{_split_stop_seconds(config)}s"
        proxy["stop_signal"] = "SIGQUIT"
    networks: dict[str, object] = {
        "private": {
            "name": plan.resources["private_network"]["name"],
            "internal": True,
            "labels": _labels(config, "private-network", install_id),
        },
        "reader": {"name": config.reader_network, "external": True},
    }
    if config.edge_network:
        networks["edge"] = {"name": config.edge_network, "external": True}
    return {
        "name": config.install_name,
        "services": {"api": api, "proxy": proxy},
        "networks": networks,
    }


def render_schema1_compose(
    config: InstallConfig, plan: DeploymentPlan, install_id: str
) -> dict[str, object]:
    """Reconstruct the frozen schema-1 CWA artifact for doctor only."""
    if config.reader_type != "cwa":
        raise InstallError("schema-1 artifacts can only describe CWA")
    document = render_compose(
        config, plan, install_id, _inline_environment=True
    )
    networks = document["networks"]
    assert isinstance(networks, dict)
    networks["cwa"] = networks.pop("reader")
    services = document["services"]
    assert isinstance(services, dict)
    for service in services.values():
        assert isinstance(service, dict)
        service_networks = service["networks"]
        assert isinstance(service_networks, dict)
        if "reader" in service_networks:
            service_networks["cwa"] = service_networks.pop("reader")
        labels = service["labels"]
        assert isinstance(labels, dict)
        for key in list(labels):
            if key.startswith(f"{LABEL_NAMESPACE}."):
                labels.pop(key)
    private = networks["private"]
    assert isinstance(private, dict)
    private_labels = private["labels"]
    assert isinstance(private_labels, dict)
    for key in list(private_labels):
        if key.startswith(f"{LABEL_NAMESPACE}."):
            private_labels.pop(key)
    proxy = services["proxy"]
    assert isinstance(proxy, dict)
    proxy_environment = proxy["environment"]
    assert isinstance(proxy_environment, dict)
    for name in (
        "BT_READER_TYPE",
        "BT_READER_UPSTREAM",
        "BT_READER_VERSION",
        "BT_READER_CONTRACT_VERSION",
    ):
        proxy_environment.pop(name, None)
    proxy_environment["BT_BROWSER_AUTH_MODE"] = "cwa_session"
    api = services["api"]
    assert isinstance(api, dict)
    api_environment = api["environment"]
    assert isinstance(api_environment, dict)
    for name in (
        "BT_READER_CONNECTOR_ID",
        "BT_READER_TYPE",
        "BT_READER_AUTH_URL",
        "BT_READER_VERSION",
        "BT_READER_CONTRACT_VERSION",
        "BT_PUBLIC_ORIGIN",
        "BT_SESSION_KEY_PATH",
    ):
        api_environment.pop(name, None)
    api_environment["BT_AUTH_MODE"] = "cwa_session"
    api_environment["BT_CWA_AUTH_URL"] = (
        f"{config.reader_upstream}/ajax/emailstat"
    )
    return document


def render_schema2_compose(
    config: InstallConfig, plan: DeploymentPlan, install_id: str
) -> dict[str, object]:
    """Reconstruct the frozen inline-environment schema-2 Compose artifact."""
    return render_compose(
        config, plan, install_id, _inline_environment=True
    )


def _write_private_json(path: Path, payload: object) -> None:
    directory = path.parent
    if directory.is_symlink() or path.is_symlink():
        raise InstallError("deployment artifact path must not be a symbolic link")
    try:
        ensure_directory_durable(directory)
    except ConfigError as exc:
        raise InstallError("deployment artifact directory is unsafe") from exc
    descriptor, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=directory)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, sort_keys=True, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary_name, 0o600)
        os.replace(temporary_name, path)
        _fsync_directory(directory)
    except BaseException:
        try:
            os.unlink(temporary_name)
        except FileNotFoundError:
            pass
        raise


def _write_private_text(path: Path, content: str) -> None:
    directory = path.parent
    if directory.is_symlink() or path.is_symlink():
        raise InstallError("deployment artifact path must not be a symbolic link")
    try:
        ensure_directory_durable(directory)
    except ConfigError as exc:
        raise InstallError("deployment artifact directory is unsafe") from exc
    descriptor, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=directory)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary_name, 0o600)
        os.replace(temporary_name, path)
        _fsync_directory(directory)
    except BaseException:
        try:
            os.unlink(temporary_name)
        except FileNotFoundError:
            pass
        raise


def _verify_identity_edge_artifact(
    config: InstallConfig,
    plan: DeploymentPlan,
    resources: dict[str, dict[str, object]],
) -> None:
    if config.auth_profile != "authentik-forwarded":
        return
    artifact = render_authentik_edge(config, plan)
    path = Path(str(plan.resources["identity_edge_config"]["path"]))
    if (
        path.is_symlink()
        or not path.is_file()
        or path.read_text(encoding="utf-8") != artifact.content
    ):
        raise InstallError("identity-edge configuration does not match the plan")
    resources["identity_edge_config"]["sha256"] = hashlib.sha256(
        artifact.content.encode("utf-8")
    ).hexdigest()


def _container_networks(container: dict) -> set[str]:
    networks = container.get("NetworkSettings", {}).get("Networks", {})
    return set(networks) if isinstance(networks, dict) else set()


def _container_environment(container: dict) -> dict[str, str]:
    environment = container.get("Config", {}).get("Env", [])
    if not isinstance(environment, list):
        return {}
    parsed: dict[str, str] = {}
    for item in environment:
        if isinstance(item, str) and "=" in item:
            name, value = item.split("=", 1)
            parsed[name] = value
    return parsed


def _verify_runtime_sandbox(container: dict, role: str) -> None:
    """Require the complete managed sandbox, not just ownership labels."""
    config = container.get("Config", {})
    host = container.get("HostConfig", {})
    limits = {
        "api": (256, 1024 * 1024 * 1024, 2_000_000_000),
        "proxy": (64, 128 * 1024 * 1024, 500_000_000),
    }
    pids, memory, nano_cpus = limits[role]
    cap_drop = host.get("CapDrop")
    cap_add = host.get("CapAdd")
    security_opt = host.get("SecurityOpt")
    restart = host.get("RestartPolicy")
    tmpfs = host.get("Tmpfs")
    expected_tmpfs = {
        "rw",
        "noexec",
        "nosuid",
        "uid=101",
        "gid=102",
        "mode=700",
    }
    tmpfs_options: set[str] = set()
    if isinstance(tmpfs, dict) and set(tmpfs) == {"/tmp"}:
        value = tmpfs.get("/tmp")
        if isinstance(value, str):
            tmpfs_options = set(value.split(","))
    size_options = {item for item in tmpfs_options if item.startswith("size=")}
    sandbox_matches = (
        config.get("User") == "101:102"
        and host.get("ReadonlyRootfs") is True
        and host.get("Privileged") is False
        and isinstance(cap_drop, list)
        and {str(item).upper() for item in cap_drop} == {"ALL"}
        and cap_add in (None, [])
        and isinstance(security_opt, list)
        and set(security_opt) == {"no-new-privileges:true"}
        and tmpfs_options - size_options == expected_tmpfs
        and size_options in ({"size=64m"}, {"size=67108864"})
        and host.get("PidsLimit") == pids
        and host.get("Memory") == memory
        and host.get("NanoCpus") == nano_cpus
        and isinstance(restart, dict)
        and restart.get("Name") == "unless-stopped"
        and restart.get("MaximumRetryCount", 0) == 0
    )
    if not sandbox_matches:
        raise InstallError(f"{role} container runtime sandbox does not match")


def _verify_port_bindings(
    bindings: object, role: str, expected_port: int | None
) -> None:
    if not bindings:
        if role == "proxy" and expected_port is not None:
            raise InstallError("proxy host-port binding does not match the plan")
        return
    if not isinstance(bindings, dict):
        raise InstallError(f"{role} host-port binding does not match the plan")
    if role == "api" or expected_port is None or set(bindings) != {"8080/tcp"}:
        raise InstallError(f"{role} host-port binding does not match the plan")
    entries = bindings["8080/tcp"]
    if (
        not isinstance(entries, list)
        or not 1 <= len(entries) <= 2
        or any(
            not isinstance(entry, dict)
            or entry.get("HostPort") != str(expected_port)
            or entry.get("HostIp", "") not in {"", "0.0.0.0", "::"}
            for entry in entries
        )
    ):
        raise InstallError("proxy host-port binding does not match the plan")


def _verify_data_bind(container: dict, role: str, data_dir: str) -> None:
    mounts = container.get("Mounts")
    if not isinstance(mounts, list):
        raise InstallError(f"{role} container data bind evidence is missing")
    persistent = [
        mount
        for mount in mounts
        if isinstance(mount, dict) and mount.get("Type") in {"bind", "volume"}
    ]
    if role == "proxy":
        if persistent:
            raise InstallError("proxy container has an unexpected persistent data bind")
        return
    if len(persistent) != 1:
        raise InstallError("API container data bind does not match the plan")
    mount = persistent[0]
    source = mount.get("Source")
    if (
        mount.get("Type") != "bind"
        or mount.get("Destination") != "/app/data"
        or mount.get("RW") is not True
        or not isinstance(source, str)
        or Path(source).resolve() != Path(data_dir).resolve()
    ):
        raise InstallError("API container data bind does not match the plan")


def _has_exact_reader_version(
    container: dict, version: str, expected_image_id: str = ""
) -> bool:
    if expected_image_id:
        return container.get("Image") == expected_image_id
    image = container.get("Config", {}).get("Image", "")
    without_digest = image.split("@", 1)[0] if isinstance(image, str) else ""
    last_component = without_digest.rsplit("/", 1)[-1]
    tag = last_component.rsplit(":", 1)[1] if ":" in last_component else ""
    if tag in {version, f"v{version}"}:
        return True
    labels = container.get("Config", {}).get("Labels", {}) or {}
    return any(
        labels.get(name) in {version, f"v{version}"}
        for name in (
            "org.opencontainers.image.version",
            "org.label-schema.version",
            "version",
        )
    )


# Kept for schema-1 lifecycle imports and downstream operator tooling.
_has_exact_cwa_version = _has_exact_reader_version


class ComposeInstaller:
    def __init__(self, docker: ComposeDocker, *, health_timeout_seconds: int = 90):
        self.docker = docker
        self.health_timeout_seconds = health_timeout_seconds

    def _preflight(
        self,
        config: InstallConfig,
        plan: DeploymentPlan,
        *,
        allow_existing_data: bool = False,
        allow_rolled_back_state: bool = False,
    ) -> DeploymentState | None:
        if config.install_profile != "compose-existing":
            raise InstallError("Compose installer requires compose-existing profile")
        self.docker.require_available()
        previous_state = _completed_uninstall_for_reinstall(
            config,
            plan,
            allow_rolled_back=allow_rolled_back_state,
        )
        reader = self.docker.inspect_container(config.reader_container)
        if reader is None:
            raise InstallError("configured reader container does not exist")
        if reader.get("State", {}).get("Status") != "running":
            raise InstallError("configured reader container is not running")
        if not _has_exact_reader_version(
            reader, config.reader_version, config.reader_image_id
        ):
            raise InstallError(
                "configured reader version has no exact tag or image-label evidence"
            )
        if config.reader_network not in _container_networks(reader):
            raise InstallError(
                "configured reader container is not on BT_READER_NETWORK"
            )
        if self.docker.inspect_network(config.reader_network) is None:
            raise InstallError("BT_READER_NETWORK does not exist")
        if config.edge_network and self.docker.inspect_network(config.edge_network) is None:
            raise InstallError("BT_EDGE_NETWORK does not exist")
        for role in ("api", "proxy"):
            name = str(plan.resources[role]["name"])
            if self.docker.inspect_container(name) is not None:
                raise InstallError(f"container {name} already exists")
        private_name = str(plan.resources["private_network"]["name"])
        if self.docker.inspect_network(private_name) is not None:
            raise InstallError(f"network {private_name} already exists")
        cleaned_retry = False
        state_store = StateStore(Path(config.state_dir))
        try:
            state_store._validate_destination()
            attempt_store = InstallAttemptStore(Path(config.state_dir))
            if attempt_store.path.exists():
                attempt = attempt_store.load()
                if not _cleaned_attempt_matches(attempt, plan):
                    raise InstallError(
                        "unfinished install attempt exists; inspect recovery evidence"
                    )
                cleaned_retry = True
        except ConfigError as exc:
            raise InstallError(f"state directory is unsafe: {exc}") from exc
        _validate_data_destination(
            Path(config.data_dir),
            allow_nonempty=(
                allow_existing_data or previous_state is not None or cleaned_retry
            ),
        )
        return previous_state

    def _verify_image(
        self,
        config: InstallConfig,
        image: dict | None,
        *,
        allow_legacy_labels: bool = False,
    ) -> str:
        if image is None or not isinstance(image.get("Id"), str):
            raise InstallError("local image build did not produce an inspectable image")
        labels = image.get("Config", {}).get("Labels", {}) or {}
        expected = {
            LABEL_VERSION_KEY: config.identity.version,
            LABEL_REVISION_KEY: config.identity.sha,
        }
        if allow_legacy_labels and config.reader_type == "cwa":
            expected = {
                LEGACY_LABEL_VERSION_KEY: config.identity.version,
                LEGACY_LABEL_REVISION_KEY: config.identity.sha,
            }
        if any(labels.get(key) != value for key, value in expected.items()):
            raise InstallError("local image identity labels do not match the checkout")
        _require_runtime_engine(config, labels, image["Id"])
        return image["Id"]

    def _verify_container(
        self,
        config: InstallConfig,
        plan: DeploymentPlan,
        install_id: str,
        role: str,
        image_id: str,
        *,
        allow_legacy_labels: bool = False,
    ) -> tuple[str, dict]:
        name = str(plan.resources[role]["name"])
        container = self.docker.inspect_container(name)
        if container is None or not isinstance(container.get("Id"), str):
            raise InstallError(f"{role} container is missing after startup")
        if container.get("Image") != image_id:
            raise InstallError(f"{role} container image ID does not match the local build")
        labels = container.get("Config", {}).get("Labels", {}) or {}
        expected_labels = _labels(config, role, install_id)
        if allow_legacy_labels and config.reader_type == "cwa":
            expected_labels = {
                key: value
                for key, value in expected_labels.items()
                if key.startswith(f"{LEGACY_LABEL_NAMESPACE}.")
            }
        if any(labels.get(key) != value for key, value in expected_labels.items()):
            raise InstallError(f"{role} container ownership labels do not match")
        expected_environment = (
            {
                **config.api_environment(),
                "BT_ROLE": "api",
                **(
                    {"BT_READER_CONNECTOR_ID": install_id}
                    if config.uses_reader_session
                    else {}
                ),
            }
            if role == "api"
            else {
                **config.proxy_environment(),
                "BT_ROLE": "proxy",
                "BT_API_UPSTREAM": "http://translator-api:8390",
            }
        )
        if allow_legacy_labels and role == "proxy":
            expected_environment.pop("BT_READER_TYPE", None)
            expected_environment.pop("BT_READER_UPSTREAM", None)
            expected_environment.pop("BT_READER_VERSION", None)
            expected_environment.pop("BT_READER_CONTRACT_VERSION", None)
            expected_environment["BT_BROWSER_AUTH_MODE"] = "cwa_session"
        if allow_legacy_labels and role == "api":
            for name in (
                "BT_READER_CONNECTOR_ID",
                "BT_READER_TYPE",
                "BT_READER_AUTH_URL",
                "BT_READER_VERSION",
                "BT_READER_CONTRACT_VERSION",
                "BT_PUBLIC_ORIGIN",
                "BT_SESSION_KEY_PATH",
            ):
                expected_environment.pop(name, None)
            expected_environment["BT_AUTH_MODE"] = "cwa_session"
            expected_environment["BT_CWA_AUTH_URL"] = (
                f"{config.reader_upstream}/ajax/emailstat"
            )
        live_environment = _container_environment(container)
        if any(
            live_environment.get(key) != value
            for key, value in expected_environment.items()
        ) or "BT_ALLOW_INSECURE_AUTH" in live_environment:
            raise InstallError(f"{role} container runtime environment does not match")
        _verify_runtime_sandbox(container, role)
        _verify_port_bindings(
            container.get("HostConfig", {}).get("PortBindings"),
            role,
            config.proxy_port if role == "proxy" else None,
        )
        _verify_data_bind(container, role, config.data_dir)
        private_name = str(plan.resources["private_network"]["name"])
        expected_networks = {private_name}
        if role == "api":
            expected_networks.add(
                config.reader_network if config.uses_reader_session else config.edge_network
            )
        else:
            expected_networks.add(config.reader_network)
            if config.edge_network:
                expected_networks.add(config.edge_network)
        if _container_networks(container) != expected_networks:
            raise InstallError(f"{role} container networks do not match the plan")
        live_networks = container.get("NetworkSettings", {}).get("Networks", {})
        private = live_networks.get(private_name, {}) if isinstance(live_networks, dict) else {}
        aliases = private.get("Aliases", []) if isinstance(private, dict) else []
        expected_alias = "translator-api" if role == "api" else "translator-proxy"
        if not isinstance(aliases, list) or expected_alias not in aliases:
            raise InstallError(f"{role} private-network alias does not match the plan")
        return container["Id"], container

    def install(
        self,
        config: InstallConfig,
        plan: DeploymentPlan,
        repository: Path,
        *,
        _operation_locked: bool = False,
        _allow_existing_data: bool = False,
        _allow_rolled_back_state: bool = False,
    ) -> DeploymentState:
        if not _operation_locked:
            with OperationLock(Path(config.state_dir)):
                return self.install(
                    config,
                    plan,
                    repository,
                    _operation_locked=True,
                    _allow_existing_data=_allow_existing_data,
                    _allow_rolled_back_state=_allow_rolled_back_state,
                )
        recovered = _resume_split_install(self.docker, config, plan)
        if recovered is not None:
            return recovered
        previous_state = self._preflight(
            config,
            plan,
            allow_existing_data=_allow_existing_data,
            allow_rolled_back_state=_allow_rolled_back_state,
        )
        install_id = str(uuid.uuid4())
        attempt_store = InstallAttemptStore(Path(config.state_dir))
        retry_evidence: dict[str, object] | None = None
        if attempt_store.path.exists():
            try:
                retry_evidence = attempt_store.load()
            except ConfigError as exc:
                raise InstallError(
                    "cleaned retry evidence could not be reloaded"
                ) from exc
        attempt = _install_attempt_payload(plan, install_id)
        try:
            attempt_store.save(attempt)
        except ConfigError as exc:
            raise InstallError("install attempt could not be committed") from exc
        document_path = Path(config.state_dir) / "deployment.compose.json"
        api_environment_path = Path(config.state_dir) / "api.env"
        proxy_environment_path = Path(config.state_dir) / "proxy.env"
        start_attempted = False
        session_key_preexisting = False
        try:
            image_labels = {
                LABEL_VERSION_KEY: config.identity.version,
                LABEL_REVISION_KEY: config.identity.sha,
                LABEL_SOURCE_KEY: "local-checkout",
                LEGACY_LABEL_VERSION_KEY: config.identity.version,
                LEGACY_LABEL_REVISION_KEY: config.identity.sha,
                LEGACY_LABEL_SOURCE_KEY: "local-checkout",
            }
            if config.reader_type != "cwa":
                image_labels = {
                    key: value
                    for key, value in image_labels.items()
                    if not key.startswith(f"{LEGACY_LABEL_NAMESPACE}.")
                }
            if config.engine == "rust":
                self.docker.build_image(
                    Path(repository), config.image, image_labels,
                    dockerfile="Dockerfile.rust",
                )
            else:
                self.docker.build_image(Path(repository), config.image, image_labels)
            image_id = self._verify_image(
                config, self.docker.inspect_image(config.image)
            )

            data_dir = Path(config.data_dir)
            try:
                ensure_directory_durable(data_dir, enforce_existing_mode=False)
            except ConfigError as exc:
                raise InstallError("BT_DATA_DIR could not be created durably") from exc
            self.docker.prepare_data_directory(config.image, data_dir)
            if config.uses_reader_session:
                session_key_preexisting = _managed_credential_present(
                    data_dir / "reader_session_key"
                )
            try:
                _fsync_directory(data_dir)
                _fsync_directory(data_dir.parent)
            except ConfigError as exc:
                raise InstallError(
                    "BT_DATA_DIR metadata could not be made durable"
                ) from exc

            _write_private_text(
                api_environment_path,
                _compose_environment_text(
                    _compose_api_environment(config, install_id)
                ),
            )
            _write_private_text(
                proxy_environment_path,
                _compose_environment_text(_compose_proxy_environment(config)),
            )
            _write_private_json(
                document_path, render_compose(config, plan, install_id)
            )
            if config.auth_profile == "authentik-forwarded":
                artifact = render_authentik_edge(config, plan)
                artifact_path = Path(
                    str(plan.resources["identity_edge_config"]["path"])
                )
                if artifact_path.name != artifact.filename:
                    raise InstallError(
                        "identity-edge artifact name does not match the plan"
                    )
                _write_private_text(artifact_path, artifact.content)
            self.docker.compose_validate(document_path, config.install_name)
            # `compose up` may create only a subset of the declared resources
            # before returning non-zero. Arm scoped cleanup before invoking it.
            attempt["status"] = "starting"
            attempt_store.save(attempt)
            start_attempted = True
            self.docker.compose_up(document_path, config.install_name)
            names = [str(plan.resources[role]["name"]) for role in ("api", "proxy")]
            self.docker.wait_healthy(names, self.health_timeout_seconds)
            _probe_runtime_dependencies(self.docker, config, plan)
            resources = copy.deepcopy(plan.resources)
            for role in ("api", "proxy"):
                container_id, _ = self._verify_container(
                    config, plan, install_id, role, image_id
                )
                resources[role]["id"] = container_id
            private = self.docker.inspect_network(
                str(plan.resources["private_network"]["name"])
            )
            resources["private_network"]["id"] = _verify_private_network(
                config, install_id, private
            )
            _verify_identity_edge_artifact(config, plan, resources)
            state = replace(
                DeploymentState.new(install_id=install_id, plan=plan),
                resources=resources,
            )
            return _publish_install(
                StateStore(Path(config.state_dir)), state, previous_state, attempt_store, config
            )
        except InstallCommitPending:
            raise
        except BaseException as exc:
            cleanup_errors: list[str] = []
            if not start_attempted:
                try:
                    if retry_evidence is None:
                        attempt_store.remove()
                    else:
                        attempt_store.save(retry_evidence)
                except BaseException as cleanup_exc:
                    cleanup_errors.append(_bounded_error("journal", cleanup_exc))
                if cleanup_errors:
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
            if start_attempted:
                try:
                    self.docker.compose_down(document_path, config.install_name, _split_stop_seconds(config))
                except BaseException as cleanup_exc:
                    cleanup_errors.append(_bounded_error("compose", cleanup_exc))
            if start_attempted and not cleanup_errors:
                try:
                    _remove_new_session_key(
                        self.docker,
                        config,
                        preexisting=session_key_preexisting,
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


class ComposeAdopter:
    """Recover state for an already-labeled split runtime without changing Docker."""

    def __init__(self, docker: ComposeDocker):
        self.docker = docker

    def adopt(
        self,
        config: InstallConfig,
        plan: DeploymentPlan,
        *,
        _operation_locked: bool = False,
    ) -> DeploymentState:
        if not _operation_locked:
            with OperationLock(Path(config.state_dir)):
                return self.adopt(config, plan, _operation_locked=True)
        if config.engine != "python":
            raise InstallError(
                "adoption supports only the Python runtime engine; "
                "a Rust install is managed by install, doctor, and uninstall"
            )
        if config.install_profile != "compose-existing":
            raise InstallError("Compose adoption requires compose-existing profile")
        self.docker.require_available()
        store = StateStore(Path(config.state_dir))
        if store.path.exists():
            raise InstallError("deployment state already exists; use doctor")
        reader = self.docker.inspect_container(config.reader_container)
        if reader is None or reader.get("State", {}).get("Status") != "running":
            raise InstallError("configured reader container is missing or stopped")
        if not _has_exact_reader_version(
            reader, config.reader_version, config.reader_image_id
        ):
            raise InstallError(
                "configured reader version has no exact tag or image-label evidence"
            )
        if config.reader_network not in _container_networks(reader):
            raise InstallError(
                "configured reader container is not on BT_READER_NETWORK"
            )
        if self.docker.inspect_network(config.reader_network) is None:
            raise InstallError("BT_READER_NETWORK does not exist")
        if config.edge_network and self.docker.inspect_network(config.edge_network) is None:
            raise InstallError("BT_EDGE_NETWORK does not exist")

        containers = {
            role: self.docker.inspect_container(str(plan.resources[role]["name"]))
            for role in ("api", "proxy")
        }
        if all(container is None for container in containers.values()):
            legacy = self.docker.inspect_container(config.install_name)
            legacy_image = (
                legacy.get("Config", {}).get("Image", "") if legacy else ""
            )
            if legacy and "2.1.4" in legacy_image:
                raise InstallError("combined v2.1.4 runtime requires the upgrade command")
            raise InstallError("the expected split runtime does not exist")
        for role, container in containers.items():
            labels = container.get("Config", {}).get("Labels", {}) if container else {}
            if (
                not container
                or labels.get(LABEL_MANAGED_BY_KEY) != LABEL_MANAGED_BY_VALUE
                or labels.get(LABEL_ROLE_KEY) != role
                or labels.get(LABEL_VERSION_KEY) != config.identity.version
                or labels.get(LABEL_REVISION_KEY) != config.identity.sha
                or not labels.get(LABEL_INSTALL_ID_KEY)
            ):
                raise InstallError(f"{role} ownership labels are missing or incompatible")
        install_id = containers["api"]["Config"]["Labels"][
            LABEL_INSTALL_ID_KEY
        ]
        if (
            containers["proxy"]["Config"]["Labels"].get(
                LABEL_INSTALL_ID_KEY
            )
            != install_id
        ):
            raise InstallError("split runtime install-id labels do not match")
        for role, container in containers.items():
            if container.get("State", {}).get("Health", {}).get("Status") != "healthy":
                raise InstallError(f"{role} container is not healthy")

        verifier = ComposeInstaller(self.docker)
        image_id = verifier._verify_image(
            config, self.docker.inspect_image(config.image)
        )
        resources = copy.deepcopy(plan.resources)
        for role in ("api", "proxy"):
            container_id, _ = verifier._verify_container(
                config, plan, install_id, role, image_id
            )
            resources[role]["id"] = container_id

        private = self.docker.inspect_network(
            str(plan.resources["private_network"]["name"])
        )
        resources["private_network"]["id"] = _verify_private_network(
            config, install_id, private
        )
        _verify_identity_edge_artifact(config, plan, resources)
        state = replace(
            DeploymentState.new(install_id=install_id, plan=plan),
            status="adopted",
            resources=resources,
        )
        store.save(state)
        return state
