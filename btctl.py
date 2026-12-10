#!/usr/bin/env python3
"""Source-only lifecycle CLI for CWA Translate deployments."""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import re
import stat
import sys
from pathlib import Path

from btctl_auth import render_authentik_edge
from btctl_core import (
    ConfigError,
    DeploymentPlan,
    InstallConfig,
    parse_env_text,
    unraid_lock_directory,
    release_identity_from_checkout,
)
from btctl_compose import ComposeAdopter, ComposeInstaller, InstallError
from btctl_docker import DockerCLI, DockerCommandError
from btctl_engine import (
    MissingRecordedImageError,
    is_fresh_v3_install,
    resolve_engine,
    resolve_existing_engine,
    switch_in_progress,
)
from btctl_engine_switch import EngineSwitch
from btctl_hub import (
    HubDoctor,
    HubInstallConfig,
    HubInstaller,
    HubPlan,
    HubTopologyMigration,
    HubUninstaller,
    is_hub_configuration,
)
from btctl_lifecycle import (
    DeploymentDoctor,
    LegacyUpgrade,
    RuntimeUninstaller,
)
from btctl_paths import paths_overlap, validate_storage_path, validate_unraid_config_paths
from btctl_reconfigure import ProviderReconfigurer
from btctl_unraid import UnraidAdopter, UnraidInstaller


EX_USAGE = 64
_REVISION_RE = re.compile(r"^[0-9a-f]{40}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="btctl",
        description="Plan and manage a source-only CWA Translate installation.",
    )
    parser.add_argument(
        "--repository",
        type=Path,
        default=Path(__file__).resolve().parent,
        help="clean CWA Translate Git checkout (default: this checkout)",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    plan = commands.add_parser("plan", help="validate and print a mutation-free plan")
    plan.add_argument("--env", required=True, type=Path, help="strict KEY=value file")
    plan.add_argument("--json", action="store_true", help="emit machine-readable JSON")
    install = commands.add_parser("install", help="build and install the validated plan")
    install.add_argument("--env", required=True, type=Path, help="strict KEY=value file")
    install.add_argument(
        "--yes",
        action="store_true",
        help="acknowledge the displayed source and resource identities",
    )
    install.add_argument("--json", action="store_true", help="emit machine-readable JSON")
    adopt = commands.add_parser("adopt", help="recover state for an existing labeled split runtime")
    adopt.add_argument("--env", required=True, type=Path, help="strict KEY=value file")
    adopt.add_argument("--json", action="store_true", help="emit machine-readable JSON")
    auth_snippet = commands.add_parser(
        "auth-snippet",
        help="print the reviewed Authentik edge fragment without mutating state",
    )
    auth_snippet.add_argument(
        "--env", required=True, type=Path, help="strict KEY=value file"
    )
    doctor = commands.add_parser(
        "doctor", help="read-only verification of state, ownership, auth, and runtime"
    )
    doctor.add_argument("--env", required=True, type=Path, help="strict KEY=value file")
    doctor.add_argument(
        "--deep",
        action="store_true",
        help="after structural checks, make one bounded probe of each provider",
    )
    doctor.add_argument("--json", action="store_true", help="emit machine-readable JSON")
    uninstall = commands.add_parser(
        "uninstall", help="remove only owned runtime while preserving data and backups"
    )
    uninstall.add_argument("--env", required=True, type=Path, help="strict KEY=value file")
    uninstall.add_argument("--yes", action="store_true", help="confirm runtime removal")
    uninstall.add_argument("--json", action="store_true", help="emit machine-readable JSON")
    upgrade = commands.add_parser(
        "upgrade", help="offline migration from one exact stopped v2.1.4 runtime"
    )
    upgrade.add_argument("--env", required=True, type=Path, help="strict KEY=value file")
    upgrade.add_argument("--yes", action="store_true", help="confirm the migration cutover")
    upgrade.add_argument("--json", action="store_true", help="emit machine-readable JSON")
    rollback = commands.add_parser(
        "rollback", help="remove v2.2 roles and restart the journaled v2.1.4 runtime"
    )
    rollback.add_argument("--env", required=True, type=Path, help="strict KEY=value file")
    rollback.add_argument("--yes", action="store_true", help="confirm rollback")
    rollback.add_argument("--json", action="store_true", help="emit machine-readable JSON")
    reconfigure = commands.add_parser(
        "reconfigure",
        help="transactionally replace only the API role's provider configuration",
    )
    reconfigure.add_argument(
        "--env", required=True, type=Path, help="strict replacement KEY=value file"
    )
    reconfigure.add_argument(
        "--yes", action="store_true", help="confirm the redacted provider cutover"
    )
    reconfigure.add_argument(
        "--json", action="store_true", help="emit machine-readable JSON"
    )
    migrate_topology = commands.add_parser(
        "migrate-topology",
        help="stop exact split deployments and cut over to one universal hub",
    )
    migrate_topology.add_argument(
        "--env", required=True, type=Path, help="strict hub KEY=value file"
    )
    migrate_topology.add_argument(
        "--from-state",
        required=True,
        action="append",
        type=Path,
        help="source split state directory or state.json; repeat per enabled reader",
    )
    migrate_topology.add_argument("--yes", action="store_true")
    migrate_topology.add_argument("--json", action="store_true")
    rollback_topology = commands.add_parser(
        "rollback-topology",
        help="remove the migrated hub and restore the exact split runtimes",
    )
    rollback_topology.add_argument(
        "--env", required=True, type=Path, help="strict hub KEY=value file"
    )
    rollback_topology.add_argument("--yes", action="store_true")
    rollback_topology.add_argument("--json", action="store_true")
    switch_engine = commands.add_parser(
        "switch-engine",
        help="journaled move of one install to this checkout with the chosen runtime engine",
    )
    switch_engine.add_argument("--env", required=True, type=Path, help="strict KEY=value file")
    switch_engine.add_argument("--engine", required=True, choices=("python", "rust"))
    switch_engine.add_argument(
        "--accept-candidate-engine",
        action="store_true",
        help="acknowledge that the Rust engine is an unreleased candidate (ADR-025)",
    )
    switch_engine.add_argument("--yes", action="store_true", help="confirm the switch")
    switch_engine.add_argument("--json", action="store_true")
    rollback_engine = commands.add_parser(
        "rollback-engine",
        help="return to the exact image and state recorded before the last engine switch",
    )
    rollback_engine.add_argument("--env", required=True, type=Path, help="strict KEY=value file")
    rollback_engine.add_argument(
        "--restore-snapshot",
        action="store_true",
        help="discard data written since the switch and restore the pre-switch snapshot",
    )
    rollback_engine.add_argument("--yes", action="store_true", help="confirm the rollback")
    rollback_engine.add_argument("--json", action="store_true")
    return parser


def _load_values(env_file: Path) -> dict[str, str]:
    descriptor: int | None = None
    try:
        if env_file.is_symlink():
            raise ConfigError("environment file must not be a symbolic link")
        flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0)
        flags |= getattr(os, "O_NOFOLLOW", 0)
        descriptor = os.open(env_file, flags)
        metadata = os.fstat(descriptor)
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
            raise ConfigError("environment file must be one regular private file")
        if metadata.st_mode & 0o077:
            raise ConfigError(
                "environment file must use private mode 0600 or stricter"
            )
        if metadata.st_size > 1024 * 1024:
            raise ConfigError("environment file exceeds the 1 MiB safety limit")
        expected_digest = os.environ.get("BTCTL_EXPECTED_ENV_SHA256", "")
        if expected_digest:
            if not _SHA256_RE.fullmatch(expected_digest):
                raise ConfigError("expected environment snapshot digest is invalid")
            if metadata.st_uid != 0 or stat.S_IMODE(metadata.st_mode) != 0o600:
                raise ConfigError(
                    "container environment snapshot must be root-owned mode 0600"
                )
        with os.fdopen(descriptor, "rb") as handle:
            descriptor = None
            source_bytes = handle.read((1024 * 1024) + 1)
        if len(source_bytes) > 1024 * 1024:
            raise ConfigError("environment file exceeds the 1 MiB safety limit")
        if expected_digest and not hmac.compare_digest(
            hashlib.sha256(source_bytes).hexdigest(), expected_digest
        ):
            raise ConfigError("environment snapshot changed after planning")
        source = source_bytes.decode("utf-8")
    except ConfigError:
        raise
    except (OSError, UnicodeError) as exc:
        raise ConfigError("configuration file could not be read") from exc
    finally:
        if descriptor is not None:
            os.close(descriptor)
    return parse_env_text(source)


def _release_identity(repository: Path):
    """Bind a containerized operator to its archived checkout revision."""
    identity = release_identity_from_checkout(repository)
    expected = os.environ.get("BTCTL_EXPECTED_REVISION", "")
    if not expected:
        return identity
    operator = os.environ.get("BTCTL_OPERATOR_REVISION", "")
    if not _REVISION_RE.fullmatch(expected):
        raise ConfigError("expected checkout revision is invalid")
    if operator != expected:
        raise ConfigError("operator image revision does not match the expected revision")
    if identity.sha != expected:
        raise ConfigError("checkout revision changed after the operator image was built")
    return identity


def _load_plan(repository: Path, env_file: Path) -> DeploymentPlan:
    identity = _release_identity(repository)
    values = _load_values(env_file)
    if is_hub_configuration(values):
        return HubPlan.from_config(HubInstallConfig.from_mapping(values, identity))
    legacy_upgrade_plan = bool(
        values.get("BT_LEGACY_CONTAINER") and values.get("BT_LEGACY_DATA_DIR")
    )
    config = InstallConfig.from_mapping(
        values, identity, allow_legacy_cwa=legacy_upgrade_plan
    )
    if not os.environ.get("BTCTL_EXPECTED_REVISION"):
        validate_unraid_config_paths(config, values, repository)
    return DeploymentPlan.from_config(config)


def _load_config(
    repository: Path,
    env_file: Path,
    *,
    allow_legacy_cwa: bool = False,
    validate_legacy_data: bool = True,
    journaled_engine: bool = False,
) -> tuple[InstallConfig, DeploymentPlan, dict[str, str]]:
    values = _load_values(env_file)
    identity = _release_identity(repository)
    if is_hub_configuration(values):
        config = HubInstallConfig.from_mapping(values, identity)
        if journaled_engine:
            config = resolve_engine(config)
        if config.install_profile == "unraid" and not os.environ.get(
            "BTCTL_EXPECTED_REVISION"
        ):
            for label, value in (
                ("BT_STATE_DIR", config.state_dir),
                ("BT_DATA_DIR", config.data_dir),
                ("BT_BACKUP_DIR", config.backup_dir),
            ):
                managed = validate_storage_path(Path(value), label)
                if paths_overlap(repository.resolve(), managed.resolve()):
                    raise ConfigError(f"{label} must not overlap the Git checkout")
        return config, HubPlan.from_config(config), values
    config = InstallConfig.from_mapping(
        values, identity, allow_legacy_cwa=allow_legacy_cwa
    )
    if not os.environ.get("BTCTL_EXPECTED_REVISION"):
        path_values = values
        if not validate_legacy_data:
            path_values = {**values, "BT_LEGACY_DATA_DIR": ""}
        validate_unraid_config_paths(config, path_values, repository)
    if journaled_engine:
        config = resolve_engine(config)
    return config, DeploymentPlan.from_config(config), values


def _print_payload(payload: dict[str, object], *, compact: bool) -> None:
    print(
        json.dumps(
            payload,
            sort_keys=True,
            separators=(",", ":") if compact else None,
            indent=None if compact else 2,
        )
    )


def _plan_for(config):
    if isinstance(config, HubInstallConfig):
        return HubPlan.from_config(config)
    return DeploymentPlan.from_config(config)


def _resolve_existing(config, docker):
    """Resolve an existing install's engine from its recorded image labels."""
    resolved = resolve_existing_engine(config, docker)
    return resolved, _plan_for(resolved)


def _docker_for(config: InstallConfig) -> DockerCLI:
    if config.install_profile == "unraid":
        if os.geteuid() != 0:
            raise ConfigError("managed Unraid lifecycle commands must run as root")
        socket_path = Path("/var/run/docker.sock")
        try:
            metadata = socket_path.lstat()
        except OSError as exc:
            raise ConfigError(
                "the local Docker socket /var/run/docker.sock is unavailable"
            ) from exc
        if not stat.S_ISSOCK(metadata.st_mode):
            raise ConfigError(
                "the local Docker socket /var/run/docker.sock is unavailable"
            )
        for name in ("DOCKER_CONTEXT", "DOCKER_TLS_VERIFY", "DOCKER_CERT_PATH"):
            os.environ.pop(name, None)
        os.environ["DOCKER_HOST"] = "unix:///var/run/docker.sock"
        os.environ["BTCTL_LOCK_DIRECTORY"] = str(unraid_lock_directory())
    else:
        os.environ.pop("BTCTL_LOCK_DIRECTORY", None)
    return DockerCLI()


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    try:
        args = parser.parse_args(argv)
        if args.command == "plan":
            payload = _load_plan(args.repository, args.env).to_dict()
            if args.json:
                print(json.dumps(payload, sort_keys=True, separators=(",", ":")))
            else:
                print(json.dumps(payload, sort_keys=True, indent=2))
            return 0
        if args.command == "install":
            config, plan, _ = _load_config(args.repository, args.env)
            if not args.yes:
                print(json.dumps(plan.to_dict(), sort_keys=True, indent=2))
                raise ConfigError("install requires --yes after reviewing the plan")
            docker = _docker_for(config)
            if isinstance(config, HubInstallConfig):
                state = HubInstaller(docker).install(config, plan, args.repository)
            elif config.install_profile == "compose-existing":
                state = ComposeInstaller(docker).install(config, plan, args.repository)
            else:
                state = UnraidInstaller(docker).install(config, plan, args.repository)
            payload = state.to_dict()
            _print_payload(payload, compact=args.json)
            return 0
        if args.command == "adopt":
            config, plan, _ = _load_config(args.repository, args.env)
            if isinstance(config, HubInstallConfig):
                raise ConfigError("hub adoption is not supported; use install or migrate-topology")
            docker = _docker_for(config)
            if config.install_profile == "compose-existing":
                state = ComposeAdopter(docker).adopt(config, plan)
            else:
                state = UnraidAdopter(docker).adopt(config, plan)
            _print_payload(state.to_dict(), compact=args.json)
            return 0
        if args.command == "auth-snippet":
            config, plan, _ = _load_config(args.repository, args.env)
            if isinstance(config, HubInstallConfig):
                raise ConfigError("the hub topology does not support Authentik forwarded auth")
            print(render_authentik_edge(config, plan).content, end="")
            return 0
        if args.command == "doctor":
            config, plan, _ = _load_config(
                args.repository, args.env, allow_legacy_cwa=True, journaled_engine=True
            )
            docker = _docker_for(config)
            try:
                config, plan = _resolve_existing(config, docker)
            except (ConfigError, DockerCommandError):
                # Doctor reports evidence problems as failed checks rather
                # than aborting: the journal-resolved config below makes
                # the image/configuration checks fail on the same evidence.
                # A Docker outage surfaces from inspect_image as
                # DockerCommandError and is reported the same way, exactly
                # as the base doctor reported it. Uninstall and
                # reconfigure keep their base behavior for that error.
                pass
            if isinstance(config, HubInstallConfig):
                report = HubDoctor(docker).run(config, plan, deep=args.deep)
            else:
                report = DeploymentDoctor(docker).run(
                    config, plan, deep=args.deep
                )
            _print_payload(report.to_dict(), compact=args.json)
            return 0 if report.ok else 1
        if args.command == "uninstall":
            config, plan, _ = _load_config(
                args.repository, args.env, allow_legacy_cwa=True, journaled_engine=True
            )
            if not args.yes:
                print(json.dumps(plan.to_dict(), sort_keys=True, indent=2))
                raise ConfigError("uninstall requires --yes after reviewing ownership")
            docker = _docker_for(config)
            try:
                config, plan = _resolve_existing(config, docker)
            except MissingRecordedImageError:
                # Uninstall keeps its pre-reader behavior when the recorded
                # image is gone: the journal-resolved config above drives
                # the same owned-runtime removal as before (ADR-026 #4).
                pass
            if isinstance(config, HubInstallConfig):
                state = HubUninstaller(docker).uninstall(config, plan)
            else:
                state = RuntimeUninstaller(docker).uninstall(config, plan)
            _print_payload(state.to_dict(), compact=args.json)
            return 0
        if args.command == "upgrade":
            config, plan, values = _load_config(
                args.repository, args.env, allow_legacy_cwa=True
            )
            if isinstance(config, HubInstallConfig):
                raise ConfigError("hub topology uses migrate-topology, not upgrade")
            if not args.yes:
                print(json.dumps(plan.to_dict(), sort_keys=True, indent=2))
                raise ConfigError("upgrade requires --yes after reviewing the plan")
            state = LegacyUpgrade(_docker_for(config)).upgrade(
                config,
                plan,
                args.repository,
                values,
            )
            _print_payload(state.to_dict(), compact=args.json)
            return 0
        if args.command == "rollback":
            config, plan, _ = _load_config(
                args.repository,
                args.env,
                allow_legacy_cwa=True,
                validate_legacy_data=False,
            )
            if isinstance(config, HubInstallConfig):
                raise ConfigError("hub topology uses rollback-topology")
            if not args.yes:
                raise ConfigError("rollback requires --yes")
            state = LegacyUpgrade(_docker_for(config)).rollback(config, plan)
            _print_payload(state.to_dict(), compact=args.json)
            return 0
        if args.command == "reconfigure":
            config, plan, _ = _load_config(args.repository, args.env)
            if switch_in_progress(config):
                raise ConfigError(
                    "reconfigure is refused while an engine switch is recorded; "
                    "run rollback-engine first"
                )
            if isinstance(config, HubInstallConfig):
                raise ConfigError("hub provider changes require a reviewed reinstall in this release")
            docker = _docker_for(config)
            config, plan = _resolve_existing(config, docker)
            reconfigurer = ProviderReconfigurer(docker)
            if not args.yes:
                preview = reconfigurer.preview(config, plan)
                _print_payload(preview, compact=args.json)
                raise ConfigError(
                    "reconfigure requires --yes after reviewing the redacted plan"
                )
            state = reconfigurer.reconfigure(config, plan)
            _print_payload(state.to_dict(), compact=args.json)
            return 0
        if args.command == "migrate-topology":
            config, plan, _ = _load_config(args.repository, args.env)
            if not isinstance(config, HubInstallConfig):
                raise ConfigError("migrate-topology requires BT_TOPOLOGY=hub")
            if not args.yes:
                _print_payload(plan.to_dict(), compact=args.json)
                raise ConfigError(
                    "migrate-topology requires --yes after reviewing all source states"
                )
            state = HubTopologyMigration(_docker_for(config)).migrate(
                config,
                plan,
                args.repository,
                args.from_state,
            )
            _print_payload(state.to_dict(), compact=args.json)
            return 0
        if args.command == "rollback-topology":
            config, plan, _ = _load_config(args.repository, args.env)
            if not isinstance(config, HubInstallConfig):
                raise ConfigError("rollback-topology requires BT_TOPOLOGY=hub")
            if not args.yes:
                raise ConfigError("rollback-topology requires --yes")
            state = HubTopologyMigration(_docker_for(config)).rollback(config, plan)
            _print_payload(state.to_dict(), compact=args.json)
            return 0
        if args.command == "switch-engine":
            config, plan, _ = _load_config(args.repository, args.env)
            if is_fresh_v3_install(config):
                raise ConfigError(
                    "engine switches refuse a fresh v3 install without a "
                    "journaled v2 origin; move to a later v3 patch by "
                    "uninstall plus reinstall on retained data"
                )
            if args.engine == "python" and config.identity.major_version == 3:
                raise ConfigError(
                    "the stable v3 line selects the Rust engine; refusing a "
                    "Python engine switch target from this checkout"
                )
            if args.engine == "rust" and not args.accept_candidate_engine:
                raise ConfigError(
                    "the Rust engine is an unreleased candidate; "
                    "add --accept-candidate-engine to switch to it"
                )
            if not args.yes:
                _print_payload(plan.to_dict(), compact=args.json)
                raise ConfigError("switch-engine requires --yes after reviewing the plan")
            state = EngineSwitch(_docker_for(config)).switch(
                config, args.repository, engine=args.engine
            )
            _print_payload(state.to_dict(), compact=args.json)
            return 0
        if args.command == "rollback-engine":
            config, plan, _ = _load_config(args.repository, args.env)
            if is_fresh_v3_install(config):
                raise ConfigError(
                    "rollback-engine refuses a fresh v3 install without a "
                    "journaled v2 origin; move to a later v3 patch by "
                    "uninstall plus reinstall on retained data"
                )
            if not args.yes:
                raise ConfigError("rollback-engine requires --yes")
            state = EngineSwitch(_docker_for(config)).rollback(
                config, restore_snapshot=args.restore_snapshot
            )
            _print_payload(state.to_dict(), compact=args.json)
            return 0
        raise ConfigError("unsupported command")
    except ConfigError as exc:
        print(f"btctl: configuration error: {exc}", file=sys.stderr)
        return EX_USAGE
    except (InstallError, DockerCommandError, OSError) as exc:
        print(f"btctl: deployment failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
