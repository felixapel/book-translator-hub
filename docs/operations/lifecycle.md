# Managed lifecycle and recovery

Use the same private environment file and the same operator account for every
operation. This guide covers the universal hub and the managed split topology;
sections that apply to only one topology say so explicitly. The Unraid profile
runs as root; `compose-existing` may use a trusted Docker-capable account with a
private primary group.

## Verify

Run the read-only verifier after install, host or Docker restart, upgrade and
rollback:

```bash
./btctl doctor --env /absolute/private/path/deployment.env
```

It checks source/image identity, private state, exact reader evidence, role labels,
health, authentication, networks, ports and generated artifacts. Treat any
failed or missing check as a failed deployment.

## Recover lost state

For a split deployment only, if `state.json` was lost, `adopt` can reconstruct
it from an exact healthy, already-labelled runtime:

```bash
./btctl adopt --env /absolute/private/path/cwa-translate.env
```

Adoption does not change Docker. It rejects unlabeled, partial, insecure or
ambiguous containers and routes a combined legacy container to the migration
workflow instead of relabeling it.

## Change providers

The universal hub treats all enabled readers as one restart and security
boundary. Keep the exact old environment, create a separate mode-`0600`
replacement, then run:

```bash
./btctl uninstall --env /absolute/private/path/old-hub.env --yes
./btctl plan --env /absolute/private/path/new-hub.env
./btctl install --env /absolute/private/path/new-hub.env --yes
./btctl doctor --env /absolute/private/path/new-hub.env
```

Translation databases and backups remain in place, while hub-owned reader
session keys are regenerated. Refresh or sign in again in open reader tabs. If
the replacement cannot pass `doctor`, use its environment to remove a committed
replacement, reinstall the retained old environment, and verify it before
resuming use.

For a split deployment, create a second mode-`0600` environment with the same
runtime/reader topology and only provider values changed. First run without
`--yes` to print a redacted plan, then confirm:

```bash
./btctl reconfigure --env /absolute/private/path/new-provider.env
./btctl reconfigure --env /absolute/private/path/new-provider.env --yes
./btctl doctor --env /absolute/private/path/new-provider.env
```

The transaction replaces only the API container or Compose service. Private
old/new snapshots are digest-bound to a secret-free journal. All configured
providers, reader authentication and SQLite are probed before new state is
published. A normal failure restores the old API automatically. If the process
or host stops mid-cutover, rerun the same confirmed command: it validates the
journal. If new state was already durably published and the matching runtime
is verified, it finalizes that committed transaction without replacing the API
again. Otherwise it restores the old role and performs a fresh transaction. Do not
edit or delete `reconfigure.json` or its private snapshots. If automatic
rollback itself fails, preserve those files and collect `doctor`/Docker inspect
evidence before changing runtime state.

## Upgrade from the combined v2.1.4 runtime

Migration supports one exact v2.1.4 container. Keep its live data separate from
the new `BT_DATA_DIR`, and set:

```dotenv
BT_LEGACY_CONTAINER=book-translator-v214-rollback
BT_LEGACY_DATA_DIR=/absolute/path/to/legacy-data
```

A source-built legacy container must use the `2.1.4` or `v2.1.4` image tag.
For compatibility with the historical Community Applications template, the
exact image reference
`ghcr.io/felixapel/cwa-ebook-translate-plugin:latest` is also recognized, but
only when a network-disabled, read-only probe of the container's immutable
image ID reports `/app/VERSION` as `2.1.4`. The verified image ID is recorded in
the migration journal. `btctl` does not pull or resolve the mutable tag during
this check, and every other `latest` reference fails closed.

Then run:

```bash
./btctl upgrade --env /absolute/private/path/cwa-translate.env --yes
./btctl doctor --env /absolute/private/path/cwa-translate.env
```

The upgrade stops the only writer, checkpoints the SQLite WAL, validates the
source, creates an external snapshot, copies into a new empty target, validates
the copy and keeps the exact legacy container/image restartable. The private
journal makes interrupted preparation, snapshot and cutover steps retryable.
Never point a fresh install at the live legacy directory or run both versions
against one database.

## Roll back a migration

If browser acceptance fails:

```bash
./btctl rollback --env /absolute/private/path/cwa-translate.env --yes
```

Rollback restores and health-checks the exact preserved legacy runtime. It uses
the journal's authoritative paths, not mutable environment values. Missing or
corrupt target data does not prevent legacy recovery, but the journal records
the target as unavailable and blocks automatic re-upgrade until repaired.

## Uninstall and reinstall

Remove only resources owned by the recorded install:

```bash
./btctl uninstall --env /absolute/private/path/cwa-translate.env --yes
```

The retryable operation preserves the stock reader, external networks, local
image, translation database, backups and final state evidence. It removes the
installation-owned `reader_session_key`, so outstanding opaque browser sessions
cannot survive an uninstall. The sibling `tenant_key` stays with the
translation database, so cache and glossary tenants survive reinstall and
upgrade with every profile, even though split and Unraid installs regenerate
their connector id. To start over deliberately, stop the translator and
delete `tenant_key` and `reader_session_key` together with the database (a
missing tenant key is seeded from a surviving session key), or delete an empty `tenant_key`
left by a crash during its first creation. Reinstalling the same identity and data path after
a completed uninstall is supported; a successful reinstall creates a fresh key
and moves the prior final record into `BT_STATE_DIR/history/`. Active, partial
or mismatched state is never overwritten.

An interrupted credential removal records the data directory identity before
unlinking the key. If the key remains present after restoration or a reboot,
its ownership is reverified and uninstall can resume. If the key is absent
and only the mount device number changed, uninstall can reconcile it when the
directory inode and the retained database inode, size, modification time and
ownership metadata all match the recorded evidence. No database content or
keys are read for this check. If that evidence is missing or differs, restore
the original volume or the actual owned credential from a retained backup and
retry with the same env. If neither is available, preserve state and the data
volume, collect read-only doctor evidence and seek maintenance support; do not
create a placeholder key or edit state. Legacy in-progress journals without a
directory identity can reconcile an absent key only when the recorded data
directory exists.
Verify that the original volume is mounted before resuming such an older
journal. A migration rollback cannot waive missing data once credential
removal has begun.

For a hub, the same recovery evidence includes the shared data root and each
reader directory. Both must exist before retrying the batch removal. A key
still present can be reverified by the existing image helper, even if the
host operator cannot access the private reader directory. For absent keys,
device-only changes require retained database metadata corroboration; a
non-root operator may not be able to obtain that metadata and must then
restore the original volume or owned key. Successful completion removes the
transient evidence and retains the existing schema-3 final state format.

New split CWA and Kavita installations have independent schema-3 state and
connector UUIDs. The universal hub records one schema-3 topology while retaining
separate reader data, keys and cookies below its owned root. Never reuse one
split install's state/data paths for the other. Schema-1 CWA and former
inline-Compose schema-2 state remain readable for lifecycle compatibility, but
cannot be relabeled or provider-reconfigured in place.
Changing reader type is a separate install/uninstall operation, not an in-place
upgrade.
During an opt-in engine switch, complete `rollback-engine` before legacy
upgrade/rollback or topology migration/rollback. Split sources converted
with `switch-engine` must return to their original Python runtime before a
topology migration; the ordinary topology workflow does not perform an
engine ownership handoff. Fresh v3 Rust split installs migrate directly into
a v3 hub. `rollback-engine` refuses a switched runtime whose containers are
stopped. Every managed runtime restarts unless stopped, so a stopped target
was stopped on purpose, for example by a topology migration. Start it and
retry only if its data was not migrated into a hub.

A fresh v3 Rust install moves forward only by the uninstall-plus-reinstall
sequence above: `uninstall` from the recording checkout (data and backups
are retained), then `install` from the newer exact v3 checkout on the same
state and data paths. On the v3 fix-forward path only (checkout major 3
or archived completed-state major 3), `install` refuses, before any
container, state or data change, a checkout version lower than the
archived completed state's version, a completed state that does not
exactly equal its `history/<install-id>-<status>.json` archive entry
when present (full state equality, in addition to the resource and
data-path identity checks), or a data path that differs from the
archived completed state. A major-2 reinstall skips the lower-version
and history-equality preflight checks and keeps its previous behavior.
There is no v3 update command, and `upgrade` remains the v2.1.4-only
migration. On a fresh v3 install (recorded major 3 with no
v2-origin ADR-025 journal) both `switch-engine` and `rollback-engine`
refuse. If a v2-origin journaled install is uninstalled and reinstalled
from a v3 checkout, it becomes a fresh v3 install: at reinstall commit,
just before the new state is saved, the installer moves the old journal
directory to `<BT_BACKUP_DIR>/engine-switch/<install name>.<old install
id>/` beside the new install's journal path (kept, never deleted, and a
pre-existing archive there aborts the install before the new state is
saved). Stale-journal detection in `switch-engine`/`rollback-engine`
is read-only from then on: a journal whose install ID is not the
recorded install's never counts as a v2 origin, both pair commands
refuse, and every such refusal leaves the state, the archived journal
and any primary journal byte-for-byte unchanged, because the
pre-switch snapshot predates the reinstall and rolling back would lose
newer data. Before that uninstall-plus-reinstall, the journaled pair
keeps working exactly as recorded in ADR-025. A missing recorded
runtime image never changes uninstall's owned-runtime removal,
is reported by `doctor` as a failed `image` check, and refuses
`reconfigure` before mutation; see [engine selection](../install/btctl.md#runtime-engine-selection).

Cached translations survive every switch and rollback, but v2.5.3 keys
them by provider namespace and v3 by namespace and model. The first read
of a cached paragraph after crossing that boundary, in either direction,
is a fresh provider call; the other version's rows stay on disk and are
served again after switching back.

A v3 checkout converts an unjournaled v2 install only through
`switch-engine --engine rust --accept-candidate-engine`. Without
`--accept-candidate-engine` the CLI refuses, writes no journal and
changes no state; with it, the switch journals the exact v2 prior
(version, engine, revision and image ID), so `rollback-engine` returns
to that prior runtime and a further flagged `switch-engine` works
again. Until that journal exists, a v3 checkout refuses to manage the
v2 install in the other lifecycle paths, before any mutation:
`migrate-topology` checks the recorded hub state and every source
state (a source journal counts only when a journal under the hub
backup directory records that source install ID with a v2 prior),
`rollback-topology` checks the recorded hub state, legacy
`upgrade`/`rollback` check the recorded target state — a fresh
`upgrade` from a v3 checkout also refuses the exact v2.1.4 legacy
source, with no migration journal written — and `reconfigure` refuses
through both the recorded-image reader and its own recorded-state
check. `adopt` has no recorded install to check; it stays Python-only,
so a Rust-selected v3 config refuses before any Docker or state work.
A Docker daemon outage during engine resolution is a reported failed
check for `doctor` (its JSON report is still emitted); `uninstall`
and `reconfigure` keep their previous deployment-failure behavior for
that error and mutate nothing before it.

## Failure behavior

- Invalid source identity stops before an operator receives the Docker socket.
- Invalid configuration, reader evidence, names, paths or network preconditions
  stops before runtime creation.
- A failed startup removes only newly created translator containers and their
  private network and newly created session key; the reader, external networks,
  translation database, configuration and backups stay. A successful cleanup
  leaves exact `cleaned` retry evidence, so rerunning the unchanged install is
  supported even though the data directory is now nonempty. Any plan mismatch
  or cleanup error remains fail-closed.
- The universal hub applies the same journal before image/data/runtime mutation.
  It removes only per-reader session keys first created by that failed attempt;
  existing keys and both translation databases remain. A cleanup failure leaves
  private `cleanup-failed` evidence and reports every bounded cleanup error
  instead of permitting an ambiguous retry. Compose operators do not need host
  access to UID-101 reader trees: key presence, ownership and cleanup are checked
  by exact network-disabled Docker helpers.
- After live checks pass, the installer publishes `state.json` before retiring
  `install-attempt.json`. If publication is uncertain, it preserves the runtime,
  credentials, templates and journal. Keep the original data volumes mounted
  and run `./btctl doctor --env /absolute/private/path/cwa-translate.env --json`.
  Doctor checks any pending attempt without modifying it.
- When doctor succeeds, repeat the original install, upgrade or topology
  migration from the same revision with the same configuration. Recovery
  verifies the plan, install ID, resource identities, generated files and
  running services. It syncs the state directory and checks the evidence
  again before removing the matching `starting` journal. It does not rebuild
  or rotate credentials. A deliberate uninstall also checks the attempt
  against the committed deployment before removing owned resources.
- If state is missing, doctor fails or the evidence differs, preserve the
  journals, data and runtime for diagnosis. Do not edit or remove the
  journals, regenerate credentials or restart a previous writer manually.
- Do not recover by exposing the API, setting disabled auth, editing generated
  state or applying generated Unraid templates manually.

For initial configuration and profile-specific prerequisites, see the
[managed install guide](../install/btctl.md). For symptoms and evidence
collection, see [troubleshooting](troubleshooting.md).
