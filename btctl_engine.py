"""Journal-backed runtime engine policy for the local operator (ADR-025).

The released operator manages only Python-engine images. A Rust-engine image
is accepted only while the install's engine-switch journal records that exact
image ID as the active runtime: the target of a switch in progress or
completed, or the prior image a rollback or failed switch returns to.

The journal lives in ``<BT_BACKUP_DIR>/engine-switch/<install name>/`` and
never in the state directory, whose v2.5.3 allowlist rejects unknown entries.
"""

from __future__ import annotations

import json
import os
import re
import stat
import tempfile
from dataclasses import replace
from pathlib import Path
from typing import Any

from btctl_core import ConfigError, _fsync_directory, ensure_directory_durable, read_private_text
from btctl_docker import runtime_image_contract


JOURNAL_SCHEMA = 1
ENGINES = ("python", "rust")
STATUSES = frozenset(
    {"switching", "switched", "switch-failed", "rolling-back", "rolled-back"}
)
# Statuses whose active runtime is the switch target; the others run (or are
# returning to) the recorded prior image.
TARGET_ACTIVE = frozenset({"switching", "switched"})
PRIOR_ACTIVE = frozenset({"switch-failed", "rolling-back", "rolled-back"})
_IMAGE_ID_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_SIDES = ("prior", "target")
_SIDE_FIELDS = frozenset(
    {"engine", "version", "revision", "image", "image_id", "state_sha256"}
)


class EngineJournalError(ConfigError):
    """The engine-switch journal is missing, unsafe or malformed."""


class EngineJournalStore:
    """Private, atomic persistence for one install's engine-switch journal."""

    def __init__(self, backup_dir: Path | str, install_name: str):
        self.root = Path(backup_dir) / "engine-switch"
        self.directory = self.root / install_name
        self.path = self.directory / "journal.json"

    @classmethod
    def for_config(cls, config) -> "EngineJournalStore":
        return cls(config.backup_dir, config.install_name)

    def attempt_directory(self, attempt: int) -> Path:
        return self.directory / f"attempt-{attempt}"

    def ensure_directories(self) -> None:
        backup = self.root.parent
        if backup.is_symlink():
            raise EngineJournalError("BT_BACKUP_DIR must not be a symbolic link")
        ensure_directory_durable(backup, enforce_existing_mode=False)
        for directory in (self.root, self.directory):
            if directory.is_symlink():
                raise EngineJournalError("engine journal directory must not be a symbolic link")
            ensure_directory_durable(directory)
            metadata = directory.lstat()
            if (
                not stat.S_ISDIR(metadata.st_mode)
                or metadata.st_uid != os.geteuid()
                or stat.S_IMODE(metadata.st_mode) & 0o077
            ):
                raise EngineJournalError(
                    "engine journal directories must be private and owned by the operator"
                )

    def exists(self) -> bool:
        return self.path.exists() or self.path.is_symlink()

    def save(self, payload: dict[str, object]) -> None:
        document = validate_journal({**payload, "schema_version": JOURNAL_SCHEMA})
        self.ensure_directories()
        if self.path.is_symlink():
            raise EngineJournalError("engine journal must not be a symbolic link")
        descriptor, temporary = tempfile.mkstemp(prefix=".journal.json.", dir=self.directory)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                json.dump(document, handle, sort_keys=True, indent=2)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(temporary, 0o600)
            os.replace(temporary, self.path)
            _fsync_directory(self.directory)
        except BaseException:
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass
            raise
        if self.load() != document:
            raise EngineJournalError("engine journal readback did not match")

    def load(self) -> dict[str, Any]:
        try:
            payload = json.loads(
                read_private_text(self.directory, self.path.name, label="engine journal")
            )
        except (ConfigError, json.JSONDecodeError) as exc:
            raise EngineJournalError("engine journal could not be read") from exc
        return validate_journal(payload)

    def load_optional(self) -> dict[str, Any] | None:
        if not self.exists():
            return None
        return self.load()


def validate_journal(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict) or payload.get("schema_version") != JOURNAL_SCHEMA:
        raise EngineJournalError("engine journal schema is unsupported")
    if payload.get("status") not in STATUSES:
        raise EngineJournalError("engine journal status is invalid")
    attempt = payload.get("attempt")
    if not isinstance(attempt, int) or isinstance(attempt, bool) or attempt < 1:
        raise EngineJournalError("engine journal attempt is invalid")
    for name in ("install_name", "install_id", "topology", "install_profile"):
        if not isinstance(payload.get(name), str) or not payload[name]:
            raise EngineJournalError(f"engine journal {name} is invalid")
    if not re.fullmatch(
        r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", payload["install_id"]
    ):
        raise EngineJournalError("engine journal install_id is invalid")
    for side in _SIDES:
        record = payload.get(side)
        if not isinstance(record, dict) or set(record) != _SIDE_FIELDS:
            raise EngineJournalError(f"engine journal {side} record is invalid")
        if record["engine"] not in ENGINES:
            raise EngineJournalError(f"engine journal {side} engine is invalid")
        image_id = record["image_id"]
        if image_id and not (isinstance(image_id, str) and _IMAGE_ID_RE.fullmatch(image_id)):
            raise EngineJournalError(f"engine journal {side} image ID is invalid")
    if not payload["prior"]["image_id"]:
        raise EngineJournalError("engine journal prior image ID is missing")
    if not isinstance(payload.get("phase"), str) or not isinstance(payload.get("error"), str):
        raise EngineJournalError("engine journal phase is invalid")
    artifacts = payload.get("artifacts")
    if not isinstance(artifacts, dict) or any(
        not isinstance(key, str)
        or not isinstance(record, dict)
        or set(record) != {"path", "sha256"}
        or not isinstance(record["path"], str)
        or not isinstance(record["sha256"], str)
        or not re.fullmatch(r"[0-9a-f]{64}", record["sha256"])
        for key, record in artifacts.items()
    ) or "state.json" not in artifacts:
        raise EngineJournalError("engine journal artifacts are invalid")
    snapshots = payload.get("snapshots")
    if not isinstance(snapshots, dict) or any(
        not isinstance(record, dict)
        or set(record) != {"path", "source", "copy", "tables"}
        or not isinstance(record["path"], str)
        or not isinstance(record["source"], list)
        or not isinstance(record["copy"], list)
        or not isinstance(record["tables"], dict)
        or any(not isinstance(item, list) or len(item) != 8
               for item in record["source"] + record["copy"])
        for record in snapshots.values()
    ):
        raise EngineJournalError("engine journal snapshots are invalid")
    return dict(payload)


def _state_install_id(config) -> str | None:
    """The install ID in state.json, or None when no readable state exists."""
    state_dir = Path(config.state_dir)
    if not (state_dir / "state.json").exists():
        return None
    try:
        payload = json.loads(read_private_text(state_dir, "state.json", label="deployment state"))
    except (ConfigError, json.JSONDecodeError):
        return None
    value = payload.get("install_id") if isinstance(payload, dict) else None
    return value if isinstance(value, str) else None


def journal_for_install(config) -> dict[str, Any] | None:
    """The journal only when it belongs to the install in state.json.

    A journal left by an earlier install of the same name (for example after
    uninstall and a fresh install) never applies to the new install.
    """
    journal = EngineJournalStore.for_config(config).load_optional()
    if journal is None or journal["install_id"] != _state_install_id(config):
        return None
    return journal


def switch_in_progress(config) -> bool:
    """True while a switch is recorded that a state change would invalidate."""
    journal = journal_for_install(config)
    return journal is not None and journal["status"] in {
        "switching", "switched", "rolling-back"
    }


def active_side(journal: dict[str, Any]) -> str:
    return "target" if journal["status"] in TARGET_ACTIVE else "prior"


def engine_policy_error(config, labels: dict | None, image_id: object) -> str | None:
    """Return why ``config`` may not run this image, or None when it may."""
    try:
        engine = runtime_image_contract(labels)[0]
    except ValueError:
        return "local image runtime contract labels are invalid"
    expected = getattr(config, "engine", "python")
    if engine != expected or engine not in ENGINES:
        return "local image runtime engine is not supported by this operator"
    if engine == "python":
        return None
    try:
        journal = journal_for_install(config)
    except ConfigError:
        return "the engine-switch journal could not be verified"
    if journal is not None:
        record = journal[active_side(journal)]
        if (
            record["engine"] == engine
            and isinstance(image_id, str)
            and record["image_id"] == image_id
        ):
            return None
    return "the Rust runtime engine requires a recorded engine switch to this exact image"


def resolve_engine(config: Any) -> Any:
    """Select the engine a journaled switch recorded for this checkout revision.

    Used by doctor and uninstall. Install and adopt never resolve: they always
    manage the Python engine. Reconfigure is refused during a switch.
    """
    journal = journal_for_install(config)
    if journal is None:
        return config
    record = journal[active_side(journal)]
    if journal["status"] in {"switched", "rolled-back", "switch-failed"} and (
        record["revision"] == config.identity.sha
    ):
        return replace(config, engine=record["engine"])
    return config
