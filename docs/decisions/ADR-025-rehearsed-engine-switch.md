# ADR-025: Rehearsed cross-revision engine switch and rollback

- Status: Accepted
- Date: 2026-12-10
- Implements: [ADR-022](ADR-022-incremental-rust-runtime.md) milestone M6a
- Retains: [ADR-008](ADR-008-source-only-releases.md), [ADR-012](ADR-012-community-applications-image.md), [ADR-023](ADR-023-runtime-admin-image-abi.md), [ADR-024](ADR-024-python-free-runtime-image.md)

## Context

ADR-022 requires a separately reviewed workflow that proves **v2 → Rust → v2 →
Rust** with retained data, immutable ownership evidence and consistent private
snapshots, plus a separate rehearsal of digest-pinned Community Applications
rollback. The existing commands do not provide this:

- **Image selection:** `DockerCLI.build_image` always builds the root
  `Dockerfile`. `_require_python_engine` refuses `engine=rust` in compose and
  hub install, adopt, doctor and reconfigure.
- **Identity:** split `state.json` (schema 3) has a fixed key set and records
  the mutable image tag, not the image ID. Hub state records
  `resources.hub.image_id`.
- **Image tags:** the two engines built from one revision would get the same
  tag, `local/{reader}-translate:{version}-{sha12}`, and VERSION does not
  change for untagged candidates.
- **Revision changes:** a same-topology revision change is uninstall from the
  old checkout plus install from the new one, with no snapshot.
- **Existing rollbacks:** `upgrade`/`rollback` (v2.1.4 combined to split) and
  `migrate-topology`/`rollback-topology` (split to hub) are fixed, one-time
  conversions. They are not a release switch.
- **Community Applications:** rollback means removing the template update and
  fixing forward. Nothing rehearses moving a container's volume between two
  digests.
- **Data compatibility:** both engines use the same schema (`user_version` 2,
  `translations_v2`, `glossary_v1`, `feedback_v1`) and the same key files.
  CI already runs a cross-engine storage and EPUB round-trip at library level
  (M2).

A rollback must leave an install the released v2 operator (v2.5.3) can manage
again. That operator:

- requires the exact `state.json` key set (`DeploymentState.from_dict`,
  `set(payload) != expected`);
- on install and archive, rejects any state-directory entry outside a fixed
  allowlist (`btctl_core.py` at `v2.5.3`, lines 1660-1700: `state.json`,
  `install-attempt.json`, `migration-v214.json`, the env and template files,
  `history/`, plus the hub's `topology-migration.json`);
- matches doctor and uninstall against its own version, revision and image
  tag.

## Decision

### 1. One reversible command pair with a journal (owner decision; recommended)

- **Commands:**
  - `btctl switch-engine --engine rust|python` moves one install to the
    current checkout's revision with the chosen engine.
  - `btctl rollback-engine` returns to the exact image and state recorded
    before the last switch.
  - Repeating `switch-engine` after a rollback is the "forward again" step.
- **Default unchanged:** `install`, `adopt`, `doctor` and `reconfigure` keep
  refusing `engine=rust` unless the install's engine journal (section 2)
  records a completed switch to that exact image ID. Releases, defaults, the Community Applications
  profile and VERSION are unchanged.
- **Acknowledgement:** `--engine rust` also requires
  `--accept-candidate-engine` until a release policy accepts the Rust engine.
- **Alternative:** extend `upgrade`/`rollback`. Rejected: those commands
  have a fixed v2.1.4 source, and ADR-022 does not presume them to be a
  release switch.

### 2. State stays v2-compatible; the engine record lives in a journal

- **Journal location:** `<BT_BACKUP_DIR>/engine-switch/<install name>/journal.json`
  (schema 1, private 0600 inside 0700 directories), next to the snapshots.
  The install name is known before any state is read; the journal records
  and checks the install ID.
  It is deliberately **not** in the state directory, because the v2.5.3
  allowlist would reject an unknown entry there and break that operator's
  uninstall after a rollback. The state directory stays byte-for-byte
  v2-shaped.
- **Journal contents:** it records:
  - status;
  - attempt;
  - the prior `state.json` bytes and SHA-256;
  - the prior and target image IDs, engines, revisions and tags;
  - the snapshot path and manifests;
  - the ownership evidence.
- **`state.json` keeps its exact schema-3 key set.** After a switch it holds
  the target version, revision and tag. After a rollback it holds the
  recorded prior state, so the released v2 operator matches its own install
  again. The only difference is the IDs of the recreated runtime objects
  (`resources.{api,proxy,private_network}.id`, or `resources.hub.id`): the
  v2.5.3 doctor compares them with the live containers, and every engine
  change recreates the containers.
- **Tags:** Rust images are tagged `…-{sha12}-rust`, so the two engines never
  share a tag. The image ID in the journal stays the identity of record
  (ADR-023).
- **Image retention:** the operator never removes the prior image. Rollback
  requires the recorded prior image ID to exist locally and refuses to
  rebuild it (ADR-022 fallback: a historical cold rebuild may not remain
  possible).

### 3. Data protection on every transition

Each switch and rollback runs the same sequence:

1. **Quiesce:** stop the runtime containers.
2. **Manifest:** record SHA-256, size, mode, uid, gid and link count for
   every entry under the data root. This is the ownership evidence.
3. **Snapshot:** make a private copy into `BT_BACKUP_DIR`, verify it against
   the manifest, then fsync and publish it by rename, as the legacy migration
   already does.
4. **Check:** run `wal_checkpoint(TRUNCATE)`, `integrity_check`,
   `user_version` and the table list on every cache database in the private
   copy. The live data is never opened by the operator.
5. **Start the target:** build or verify the target image, remove the old
   runtime objects, then recreate the containers on the same data.
6. **Verify:** check the image identity (label, engine, admin ABI) and health.
7. **Recheck:** confirm ownership and modes are unchanged. Only the database
   contents may differ.

Any failure before step 5 leaves the old containers able to restart. A
failure after it restarts the prior image on the same data and records
`switch-failed`.

- **Helper container:** the compose operator cannot read the 0600 key
  files, so steps 2 and 3 run a short-lived container from an exact local
  image ID, as root, with no network and only the chown, DAC-override,
  fowner and fsetid capabilities, and the data mounted read-only. It uses the image's
  busybox `/bin/sh`, which both engines ship pinned, like the existing
  `prepare_migration_source`. It is an operator helper, not part of the
  admin ABI.

### 4. Rollback keeps data written after the switch (owner decision; recommended)

| Option | Result |
|---|---|
| **Recommended: retain** | Rollback keeps the current data after the integrity, schema and ownership checks. Translations, glossary and feedback written under Rust survive the return to v2, which is what "retained data" in ADR-022 asks for. The snapshot stays available through `rollback-engine --restore-snapshot`. |
| Restore | Rollback always restores the pre-switch snapshot, discarding everything written since. It is simpler, but loses user data on every rollback. |

- **Retention requires:**
  - `user_version` 2;
  - only the known tables (current runtime tables plus the names recorded in
    the verified pre-switch snapshot), with every recorded table still present;
  - every key file present with its pre-switch mode and owner;
  - no unknown entries in the data root. The Rust engine writes the v2 set
    only (ADR-024: no marker, no new durable entries).
- **Otherwise:** the operator refuses retention and offers the snapshot
  restore.

Historical tables already present before the switch are retained as opaque
data rather than classified as new Rust schema additions. Neither engine
switch nor rollback merges, renames or drops them. Integrity checks and the
recorded table inventory are not a row-by-row comparison; the pre-switch
snapshot remains the recovery boundary for lost or changed historical data.

### 5. Topologies (owner decision; recommended: both)

- **Split and hub both** use the same command pair. The hub already records
  its image ID, and its per-reader data layout is the same one `bth-hub`
  configures.
- **The `all` role** (Community Applications combined profile) is covered by
  section 7 rather than by the operator, which does not manage it.

### 6. Rehearsal evidence

- **`scripts/engine-switch-smoke.sh` (split) and its hub variant** run in the
  docker-smoke job. The order is:
  1. Install v2 from a clean clone checked out at the released `v2.5.3` tag,
     with the operator of that revision (it reads its revision from Git).
  2. Translate through the reader fixtures, then add glossary and feedback
     entries.
  3. `switch-engine --engine rust` from the candidate checkout. Assert the
     data was retained, the durable tenant survives (same keys, normal
     session renewal if required), the files
     are unchanged, and the journal reads `switched`.
  4. Write more data under Rust.
  5. `rollback-engine`. Assert v2 reads the Rust-written entries, `state.json`
     equals the recorded prior state except recreated runtime IDs, the state directory holds only v2.5.3
     allowlisted entries, and the **v2.5.3 operator's `doctor` passes**.
  6. `switch-engine --engine rust` again: forward after rollback.
  7. Run a failure-injection pass: a health failure during the switch
     restarts the prior image with identical data.
- **Unit tests:** cover every journal state, refusal and restore path, in the
  style of the existing `test_btctl_lifecycle.py` migration tests.
- **Ledger:** the 242 `M4.5/M6a/M6b` operator rows stay
  `retained-python-reference`. M6a adds the cross-revision lifecycle evidence
  that their shared note calls for. The four operator gate rows in the pinned
  `reference-gates.json` stay unchanged; the parity guide and the evidence
  pack map them to the new smokes.

### 7. Community Applications digest rollback (separate rehearsal)

- **Now:** `scripts/ca-digest-rollback-smoke.sh` runs the combined profile
  on one volume through v2 → Rust → v2 → Rust. "v2" is the released v2.5.3
  image, built from `git archive v2.5.3`. Each image is addressed by its
  immutable local image ID, the way a template pins a digest. The smoke
  asserts that cache, glossary, keys and modes survive each image change.
  v3 binds cache entries to the producing model, so a cached paragraph is
  read cold exactly once after crossing the v2.5.3/v3 boundary in either
  direction and from the cache after that; the other version's rows stay
  on disk. The switch rehearsals above assert the same.
- **Later:** the same rehearsal against a published digest waits for the
  release policy (ADR-022), because untagged candidates have no publication
  path. Until then, a Community Applications rollback stays "restore the
  previous template digest". This smoke is the evidence that doing so keeps
  the volume usable.

### 8. Scope limits of the first implementation

- **Host Python only:** like `migrate-topology`, the commands need host
  Python 3.11+ and Git. The containerized stock-Unraid fallback refuses them.
- **Installed state only:** an `adopted` install must be reinstalled first.
- **Configuration unchanged:** the environment file must give the same
  configuration fingerprint as the running install; only the revision and
  engine change.
- **One switch at a time:** a new switch needs the last one rolled back or
  failed. A newer Rust revision is reached through rollback, then a new
  switch.

## Goals, non-goals and anti-goals

- **Goals:** a reversible, journaled engine switch for split and hub
  installs, with retained data, snapshots and ownership evidence; rollback
  that the released v2 operator recognizes; a Community Applications
  image-change rehearsal.
- **Non-goals:**
  - changing defaults, releases, tags, VERSION or the Community Applications
    template;
  - publishing a Rust image;
  - a compiled operator (M6b);
  - the physical acceptance of any of this, which stays owner-run.
- **Anti-goals:**
  - new `state.json` keys;
  - deleting or rebuilding the rollback image;
  - copying a live database;
  - any silent fallback between engines.

## Consequences

- **Operator surface:** the operator gains an engine concept, two commands,
  a journal and an `-f` build option. `_require_python_engine` becomes a
  journal-backed policy, so ADR-023's and ADR-024's "refuses engine=rust"
  wording changes to "refuses it outside a recorded switch".
- **Review:** the operator change touches migration and Docker privilege, so
  it needs its own defensive review (AGENTS.md).
- **CI cost:** docker-smoke grows by roughly two v2 builds and one Rust
  build.
- **Physical acceptance:** a switch and rollback on the stock host becomes
  part of the owner's runbook before any release policy considers the Rust
  engine.
