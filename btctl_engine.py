"""Journal-backed runtime engine policy for the local operator (ADR-025/026).

The released operator manages only Python-engine images. A Rust-engine image
is accepted only while the install's engine-switch journal records that exact
image ID as the active runtime: the target of a switch in progress or
completed, or the prior image a rollback or failed switch returns to. ADR-026
retires that journal-only refusal for a fresh install of the stable v3 line,
whose engine stable selection (``btctl_core.stable_engine_for_version``)
derives from the validated release identity. Existing installs are resolved
by ``resolve_existing_engine`` from the recorded image's engine label.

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

from btctl_core import (
    LABEL_REVISION_KEY,
    LEGACY_LABEL_REVISION_KEY,
    ConfigError,
    _SEMVER_RE,
    _fsync_directory,
    ensure_directory_durable,
    read_private_text,
)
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


class MissingRecordedImageError(ConfigError):
    """The recorded runtime image is missing or has no recorded identity."""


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


def recorded_state(config) -> dict[str, Any] | None:
    """The recorded state.json object, or None when no readable state exists."""
    state_dir = Path(config.state_dir)
    if not (state_dir / "state.json").exists():
        return None
    try:
        payload = json.loads(read_private_text(state_dir, "state.json", label="deployment state"))
    except (ConfigError, json.JSONDecodeError):
        return None
    return payload if isinstance(payload, dict) else None


def _recorded_major(version: object) -> int | None:
    if not isinstance(version, str) or not _SEMVER_RE.fullmatch(version):
        return None
    return int(version.split(".", 1)[0])


def _state_install_id(config) -> str | None:
    """The install ID in state.json, or None when no readable state exists."""
    payload = recorded_state(config)
    value = payload.get("install_id") if payload is not None else None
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


def journal_records_v2_origin(config) -> bool:
    """True when this install's own journal records a v2 prior runtime."""
    try:
        journal = journal_for_install(config)
    except ConfigError:
        return False
    if journal is None:
        return False
    prior = journal.get("prior")
    version = prior.get("version") if isinstance(prior, dict) else None
    return _recorded_major(version) == 2


def is_fresh_v3_install(config) -> bool:
    """True for a recorded major-3 install with no v2-origin journal.

    A journal left by an earlier install of the same name never counts:
    ``journal_for_install`` already requires the recorded install ID.
    """
    state = recorded_state(config)
    if state is None:
        return False
    return _recorded_major(state.get("version")) == 3 and not journal_records_v2_origin(config)


def cross_major_refusal(
    checkout_major: int, recorded_version: object, *, v2_origin: bool
) -> str | None:
    """Refusal text when a checkout manages another major's install, or None."""
    recorded_major = _recorded_major(recorded_version)
    if recorded_major is None:
        return (
            "recorded deployment state identity is invalid; "
            "refusing to manage this install"
        )
    if recorded_major == checkout_major or v2_origin:
        return None
    if checkout_major == 3 and recorded_major == 2:
        return (
            "a v3 operator refuses to manage a v2 install unless an "
            "ADR-025 conversion is journaled"
        )
    return (
        f"this operator (major {checkout_major}) refuses to manage a "
        f"v{recorded_major} install without a journaled ADR-025 conversion"
    )


def journal_records_v2_origin_for_install(backup_dir, install_id: str) -> bool:
    """True when any journal under ``backup_dir`` records this install's v2 origin.

    Used for installs whose own config (and therefore backup directory) is
    not the operator config at hand, such as topology-migration sources.
    Malformed or foreign journals never grant a v2 origin (fail closed).
    """
    root = Path(backup_dir) / "engine-switch"
    if root.is_symlink() or not root.is_dir():
        return False
    try:
        entries = sorted(root.iterdir(), key=lambda entry: entry.name)
    except OSError:
        return False
    for entry in entries:
        if entry.is_symlink() or not entry.is_dir():
            continue
        try:
            journal = EngineJournalStore(backup_dir, entry.name).load_optional()
        except ConfigError:
            continue
        if journal is None or journal["install_id"] != install_id:
            continue
        prior = journal.get("prior")
        version = prior.get("version") if isinstance(prior, dict) else None
        return _recorded_major(version) == 2
    return False


def engine_journal_may_record_install(backup_dir, install_id: str) -> bool:
    """True when any engine journal under ``backup_dir`` may record this install.

    A fresh v3 install has never been switched, so no journal records it.
    An unreadable journal could be that install's switch record and fails
    closed.
    """
    root = Path(backup_dir) / "engine-switch"
    if root.is_symlink():
        return True
    if not root.exists():
        return False
    try:
        entries = sorted(root.iterdir(), key=lambda entry: entry.name)
    except OSError:
        return True
    for entry in entries:
        if entry.is_symlink() or not entry.is_dir():
            return True
        store = EngineJournalStore(backup_dir, entry.name)
        if not store.exists():
            # An empty journal directory may be an interrupted first save.
            return True
        try:
            journal = store.load()
        except (ConfigError, OSError):
            return True
        if journal["install_id"] == install_id:
            return True
    return False


def fresh_v3_migration_source(config, state) -> bool:
    """True for a topology-migration source installed fresh from a v3 checkout.

    The checkout and the recorded source are both major 3, the recorded
    image is the Rust tag built for the recorded version and revision, and
    no engine journal under the hub backup directory may record the source:
    an ADR-025 conversion must still return to Python with rollback-engine.
    """
    expected_image = (
        f"local/{state.reader_type}-translate:{state.version}-{state.revision[:12]}-rust"
    )
    return (
        config.identity.major_version == 3
        and _recorded_major(state.version) == 3
        and state.image == expected_image
        and not engine_journal_may_record_install(config.backup_dir, state.install_id)
    )


def archive_stale_engine_journal(config, current_install_id: str) -> Path | None:
    """Move another install's journal aside at reinstall commit time.

    Installers call this just before saving the new state, once the new
    install ID is minted: any primary journal recording a different install
    ID belonged to the previous install of the same name and is kept beside
    the new install's journal, never deleted. Returns the archive path, or
    None when no stale journal exists. Detection in the switch/rollback
    pair is read-only; physical archiving happens only here.
    """
    store = EngineJournalStore.for_config(config)
    journal = store.load_optional()
    if journal is None or journal["install_id"] == current_install_id:
        return None
    archive = store.root / f"{config.install_name}.{journal['install_id']}"
    if archive.exists() or archive.is_symlink():
        raise EngineJournalError(
            "an archived engine journal already exists for that install"
        )
    os.replace(store.directory, archive)
    _fsync_directory(store.root)
    return archive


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
    # ADR-026: the stable v3 line selects Rust by validated release
    # identity, so a major-3 operator needs no journal for its own Rust
    # runtime. Major-2 operators keep the journal-only admission below.
    if _recorded_major(getattr(getattr(config, "identity", None), "version", None)) == 3:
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


def resolve_existing_engine(config: Any, docker) -> Any:
    """Resolve one existing install's engine from its recorded image labels.

    Doctor, uninstall and reconfigure use this reader (ADR-026): split
    state records the image tag and hub state ``resources.hub.image_id``;
    the inspected image's ``io.book-translator.engine`` label decides the
    engine and its revision label must match the recorded revision. A
    journaled ADR-025 conversion must agree with the label. Any missing,
    malformed or disagreeing evidence fails closed with ``ConfigError``.
    When no readable state exists the config is returned unchanged so the
    caller's own state checks report the problem.
    """
    state = recorded_state(config)
    if state is None:
        return config
    recorded_version = state.get("version")
    recorded_revision = state.get("revision")
    recorded_major = _recorded_major(recorded_version)
    if (
        recorded_major is None
        or not isinstance(recorded_revision, str)
        or not recorded_revision
    ):
        raise ConfigError(
            "recorded deployment state identity is invalid; refusing to manage this install"
        )
    try:
        checkout_major = config.identity.major_version
    except ConfigError as exc:
        raise ConfigError(
            "validated release identity is invalid; refusing to manage this install"
        ) from exc
    v2_origin = journal_records_v2_origin(config)
    if recorded_major != checkout_major and not v2_origin:
        raise ConfigError(
            f"this operator (major {checkout_major}) refuses to manage a "
            f"v{recorded_major} install without a journaled ADR-025 conversion; "
            "use the recording checkout or switch-engine from a supported checkout"
        )
    resources = state.get("resources") if isinstance(state.get("resources"), dict) else {}
    hub = resources.get("hub") if isinstance(resources.get("hub"), dict) else {}
    reference = str(hub.get("image_id") or "") or str(state.get("image") or "")
    if not reference:
        raise MissingRecordedImageError(
            "recorded runtime image identity is missing; refusing to manage this install"
        )
    image = docker.inspect_image(reference)
    if image is None:
        raise MissingRecordedImageError(
            "recorded runtime image is unavailable; refusing to manage this install"
        )
    labels = (image.get("Config") or {}).get("Labels") or {}
    if not isinstance(labels, dict):
        raise ConfigError(
            "recorded runtime image labels are invalid; refusing to manage this install"
        )
    try:
        engine, _abis = runtime_image_contract(labels)
    except ValueError as exc:
        raise ConfigError(
            "recorded runtime image engine labels are invalid; refusing to manage this install"
        ) from exc
    revisions = [
        labels[key]
        for key in (LABEL_REVISION_KEY, LEGACY_LABEL_REVISION_KEY)
        if key in labels
    ]
    if not revisions or any(value != recorded_revision for value in revisions):
        raise ConfigError(
            "recorded runtime image revision label does not match deployment state; "
            "refusing to manage this install"
        )
    try:
        journal = journal_for_install(config)
    except ConfigError as exc:
        raise ConfigError(
            "the engine-switch journal could not be verified; refusing to manage this install"
        ) from exc
    if journal is not None:
        record = journal[active_side(journal)]
        if record.get("engine") != engine:
            raise ConfigError(
                "recorded runtime image engine disagrees with the engine-switch journal; "
                "refusing to manage this install"
            )
        recorded_image_id = record.get("image_id")
        if recorded_image_id and image.get("Id") != recorded_image_id:
            raise ConfigError(
                "recorded runtime image ID disagrees with the engine-switch journal; "
                "refusing to manage this install"
            )
    if not v2_origin:
        expected = {2: "python", 3: "rust"}.get(recorded_major)
        if expected is None or engine != expected:
            raise ConfigError(
                "recorded runtime image engine does not match its recorded release major; "
                "refusing to manage this install"
            )
    return replace(config, engine=engine)
