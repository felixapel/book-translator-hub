#!/usr/bin/env python3
"""Assertion and API helpers for managed lifecycle rehearsals.

The three Docker smokes (``engine-switch-smoke.sh``, ``hub-engine-switch-smoke.sh``
and ``ca-digest-rollback-smoke.sh``) shell out to this file for everything that
is easier to state in Python than in shell: journal and state comparisons,
state-directory allowlist checks, data-root inventories and the small
authenticated API client that writes and re-reads cache, glossary and feedback
entries. It uses only the standard library and synthetic credentials.

Every command exits 0 on success and prints one ``engine-smoke: ...`` line to
stderr and exits 1 on a failed assertion.
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import os
import re
import stat
import sys
import urllib.error
import urllib.request
from collections.abc import Sequence

BOOK_ID = "engine-switch-book"
CHAPTER_ID = "chapter-1"
DEFAULT_USER_AGENT = "Engine-Switch-Smoke-Browser/1.0"
# The synthetic bearer token the Kavita auth fixture accepts.
KAVITA_FIXTURE_TOKEN = "container-smoke-kavita-access"  # gitleaks:allow
CWA_FIXTURE_USER = "3"
TAG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
_SIDECAR_RE = re.compile(r"\.db-(?:wal|shm|journal)$")
_COOKIE_VALUE_RE = re.compile(r"^[A-Za-z0-9_.%=+~-]{16,4096}$")

# btctl_core.py / btctl_hub.py at v2.5.3: the state directory entries a v2.5.3
# operator accepts. Anything else (including dot-file temporaries) is rejected.
_V253_SPLIT_ENTRIES = frozenset({
    "api.env",
    "api.template.xml",
    "authentik-edge.caddy",
    "authentik-edge.nginx.conf",
    "authentik-edge.traefik.yml",
    "deployment.compose.json",
    "install-attempt.json",
    "migration-v214.json",
    "proxy.env",
    "proxy.template.xml",
    "state.json",
    "history",
})
# The hub adds its own artifacts through additional_allowed_files.
_V253_STATE_ENTRIES = {
    "split": _V253_SPLIT_ENTRIES,
    "hub": _V253_SPLIT_ENTRIES
    | {"deployment.hub.compose.json", "hub.env", "topology-migration.json"},
}
_REQUIRED_STATE_ENTRIES = {
    "split": ("state.json", "deployment.compose.json", "api.env", "proxy.env"),
    "hub": ("state.json", "deployment.hub.compose.json", "hub.env"),
}
# Runtime object IDs are the only state fields a rollback legitimately changes.
_ROLLBACK_IDS = {
    "split": (("api", "id"), ("proxy", "id"), ("private_network", "id")),
    "hub": (("hub", "id"),),
}


class SmokeFailure(Exception):
    """One failed smoke assertion."""


def require(condition: object, message: str) -> None:
    if not condition:
        raise SmokeFailure(message)


# -- journal and state -------------------------------------------------------


def load_json(path: str) -> dict:
    with open(path, encoding="utf-8") as handle:
        payload = json.load(handle)
    require(isinstance(payload, dict), f"{path} is not a JSON object")
    return payload


def journal_check(path: str, status: str, attempt: int | None = None) -> dict:
    journal = load_json(path)
    require(
        journal.get("status") == status,
        f"journal status is {journal.get('status')!r}, expected {status!r}"
        f" (error: {journal.get('error')!r})",
    )
    if attempt is not None:
        require(
            journal.get("attempt") == attempt,
            f"journal attempt is {journal.get('attempt')!r}, expected {attempt}",
        )
    return journal


def topology_journal_check(journal: dict, hub: dict, status: str, *, prior: dict | None = None) -> None:
    """Validate recorded dual-reader rehearsal evidence, not live container state."""
    states = {"committed": "installed", "rolled_back": "rolled_back"}
    require(status in states, "unknown topology rehearsal status")
    require(type(journal.get("schema_version")) is int and journal["schema_version"] == 1
            and journal.get("status") == status,
            "topology journal schema or status does not match")
    require(type(hub.get("schema_version")) is int and hub["schema_version"] == 3
            and hub.get("topology") == "hub" and hub.get("status") == states[status],
            "topology hub state schema or status does not match")
    for journal_field, state_field in (("hub_install_id", "install_id"),
                                       ("hub_fingerprint", "config_fingerprint")):
        value = journal.get(journal_field)
        require(isinstance(value, str) and bool(value) and value == hub.get(state_field),
                f"topology {journal_field} does not match the hub state")
    require(isinstance(journal.get("migration_id"), str) and bool(journal["migration_id"]),
            "topology migration identity is missing")
    readers = {"cwa", "kavita"}
    for field in ("sources", "initial_statuses", "copied"):
        entries = journal.get(field)
        require(isinstance(entries, dict) and set(entries) == readers,
                f"topology {field} must cover both readers")
    ids = []
    for reader in sorted(readers):
        source = journal["sources"][reader]
        require(isinstance(source, dict) and source.get("reader") == reader,
                f"topology {reader} source record is invalid")
        for role in ("api", "proxy"):
            identifier = source.get(f"{role}_id")
            require(isinstance(identifier, str) and bool(identifier),
                    f"topology {reader} {role} identity is missing")
            ids.append(identifier)
        initial = journal["initial_statuses"][reader]
        require(isinstance(initial, dict) and set(initial) == {"api", "proxy"}
                and all(value in ("running", "exited", "created") for value in initial.values()),
                f"topology {reader} initial statuses are invalid")
        copied = journal["copied"][reader]
        require(isinstance(copied, dict) and isinstance(copied.get("manifest"), str)
                and re.fullmatch(r"[0-9a-f]{64}", copied["manifest"])
                and type(copied.get("files")) is int and copied["files"] > 0,
                f"topology {reader} copy evidence is incomplete")
    require(len(set(ids)) == len(ids), "topology source container identities are not distinct")
    if status == "rolled_back":
        require(prior is not None and prior.get("status") == "committed",
                "topology rollback needs the committed journal baseline")
        require(journal == dict(prior, status="rolled_back"),
                "topology rollback changed the committed migration evidence")
    else:
        require(prior is None, "committed topology evidence does not take a rollback baseline")


def dotted(payload: dict, path: str) -> object:
    value: object = payload
    for part in path.split("."):
        require(isinstance(value, dict) and part in value, f"missing field {path}")
        value = value[part]  # type: ignore[index]
    return value


def state_dir_check(directory: str, topology: str) -> None:
    require(topology in _REQUIRED_STATE_ENTRIES, f"unknown topology {topology!r}")
    names = sorted(os.listdir(directory))
    for name in names:
        require(name in _V253_STATE_ENTRIES[topology], f"state directory has unexpected entry {name!r}")
        info = os.lstat(os.path.join(directory, name))
        if name == "history":
            require(
                stat.S_ISDIR(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o700,
                "state history is not a private directory",
            )
            continue
        require(
            stat.S_ISREG(info.st_mode)
            and info.st_nlink == 1
            and stat.S_IMODE(info.st_mode) == 0o600,
            f"state entry {name!r} is not one private regular file",
        )
    for name in _REQUIRED_STATE_ENTRIES[topology]:
        require(name in names, f"state directory is missing {name!r}")


def _without_runtime_ids(payload: dict, topology: str) -> dict:
    require(topology in _ROLLBACK_IDS, f"unknown topology {topology!r}")
    stripped = copy.deepcopy(payload)
    resources = stripped.get("resources")
    require(isinstance(resources, dict), "state has no resources")
    for name, key in _ROLLBACK_IDS[topology]:
        record = resources.get(name)
        require(
            isinstance(record, dict) and isinstance(record.get(key), str) and record[key],
            f"state resources.{name}.{key} is missing",
        )
        del record[key]
    return stripped


def state_equals_prior(state_path: str, prior_path: str, topology: str) -> None:
    """Equal JSON documents apart from the recreated runtime object IDs."""
    current = _without_runtime_ids(load_json(state_path), topology)
    prior = _without_runtime_ids(load_json(prior_path), topology)
    require(
        current == prior,
        "state.json differs from the journal's recorded prior state: "
        + ", ".join(sorted(
            key for key in set(current) | set(prior) if current.get(key) != prior.get(key)
        )),
    )


def doctor_ok(report: dict) -> None:
    require(report.get("ok") is True, f"doctor did not report ok: {report}")
    checks = report.get("checks")
    require(isinstance(checks, list) and checks, "doctor reported no checks")
    require(
        all(isinstance(item, dict) and item.get("status") == "ok" for item in checks),
        f"doctor has a failing check: {report}",
    )


def doctor_deep_ok(report: dict) -> None:
    """A deep doctor report: every check ok, including the provider probe."""
    doctor_ok(report)
    require(
        any(
            isinstance(item, dict)
            and item.get("name") == "providers"
            and item.get("status") == "ok"
            for item in report["checks"]
        ),
        f"doctor deep report has no ok providers check: {report}",
    )


# -- data root inventory -----------------------------------------------------


def inventory(root: str) -> dict[str, dict]:
    """Walk one data root without following links; database bytes are not hashed."""
    result: dict[str, dict] = {}

    def walk(path: str, relative: str) -> None:
        info = os.lstat(path)
        if stat.S_ISDIR(info.st_mode):
            kind = "d"
        elif stat.S_ISREG(info.st_mode):
            kind = "f"
        else:
            kind = "other"
        entry: dict = {
            "type": kind,
            "mode": format(stat.S_IMODE(info.st_mode), "o"),
            "uid": info.st_uid,
            "gid": info.st_gid,
            "nlink": info.st_nlink,
            "sha256": None,
        }
        if kind == "f" and not relative.endswith((".db", ".db-wal", ".db-shm", ".db-journal")):
            digest = hashlib.sha256()
            with open(path, "rb") as handle:
                for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                    digest.update(chunk)
            entry["sha256"] = digest.hexdigest()
        result[relative] = entry
        if kind == "d":
            for name in sorted(os.listdir(path)):
                walk(os.path.join(path, name), relative + "/" + name)

    walk(root, ".")
    return result


def _comparable(snapshot: dict[str, dict]) -> dict[str, dict]:
    return {path: entry for path, entry in snapshot.items() if not _SIDECAR_RE.search(path)}


def inventory_compare(before: dict[str, dict], after: dict[str, dict]) -> None:
    """Same entries, owners, modes and key-file bytes; database contents may differ."""
    first, second = _comparable(before), _comparable(after)
    require(
        set(first) == set(second),
        "data root entries changed: "
        f"added {sorted(set(second) - set(first))}, removed {sorted(set(first) - set(second))}",
    )
    for path in sorted(first):
        old, new = first[path], second[path]
        require(old["type"] != "other" and new["type"] != "other", f"{path} is not a file or directory")
        for field in ("type", "mode", "uid", "gid"):
            require(old[field] == new[field], f"{path} {field} changed: {old[field]} -> {new[field]}")
        require(old["sha256"] == new["sha256"], f"{path} bytes changed")


def inventory_require_files(snapshot: dict[str, dict], paths: list[str]) -> None:
    for path in paths:
        entry = snapshot.get(path)
        require(entry is not None and entry["type"] == "f", f"data root has no file {path}")
        if not path.endswith(".db"):
            require(entry["sha256"], f"{path} was not hashed")


def inventory_after_uninstall(
    before: dict[str, dict], after: dict[str, dict], removed_paths: list[str],
) -> None:
    """The ``after`` snapshot is ``before`` minus exactly the removed files.

    Uninstall removes only owned credentials (the reader session keys) and
    retains every other entry, so the retained inventory must compare equal
    under the usual rules: same entries, owners, modes and non-database
    bytes, with database contents and sidecars allowed to differ.
    """
    before_files, after_files = _comparable(before), _comparable(after)
    for path in removed_paths:
        entry = before_files.get(path)
        require(entry is not None and entry["type"] == "f", f"baseline has no file {path} to remove")
        require(path not in after_files, f"{path} is still present after uninstall")
    retained = {path: entry for path, entry in before.items() if path not in removed_paths}
    inventory_compare(retained, after)


# -- authenticated API client ------------------------------------------------


class Client:
    def __init__(self, base: str, origin: str, user_agent: str, cookie_file: str,
                 prefix: str = "/bt-api") -> None:
        self.base = base.rstrip("/")
        self.origin = origin
        self.user_agent = user_agent
        self.cookie_file = cookie_file
        self.prefix = prefix
        # Never inherit proxy settings from the CI host: every URL is loopback.
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def _cookie(self) -> str:
        with open(self.cookie_file, encoding="utf-8") as handle:
            return handle.read().strip()

    def call(self, method: str, url: str, *, body: dict | None = None,
             headers: dict[str, str] | None = None, expect: int = 200):
        merged = {"User-Agent": self.user_agent, "Accept": "application/json"}
        merged.update(headers or {})
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            merged["Content-Type"] = "application/json"
        request = urllib.request.Request(url, data=data, method=method, headers=merged)
        try:
            response = self.opener.open(request, timeout=60)
        except urllib.error.HTTPError as error:
            response = error
        with response:
            status = response.status if hasattr(response, "status") else response.code
            payload = response.read()
            received = response.headers
        require(
            status == expect,
            f"{method} {url} returned HTTP {status}, expected {expect}: {payload[:200]!r}",
        )
        return received, payload

    def login(self, mode: str, token: str = KAVITA_FIXTURE_TOKEN,
              session_cookie: str = "bt-cwa-session") -> None:
        if mode == "bearer":
            headers, _ = self.call(
                "POST", f"{self.base}{self.prefix}/session",
                headers={"Authorization": f"Bearer {token}", "Origin": self.origin},
            )
        elif mode in ("cwa", "cwa-reader-session"):
            # A numeric CWA user id gives the stable `cwa-user:` tenant keyed
            # by the persisted cwa_tenant_key. The fixture default
            # ("fixture-user") is not an id, so the tenant would follow the
            # session cookie, which the fixture re-signs every second.
            headers, _ = self.call("GET", f"{self.base}/fixture/login?user={CWA_FIXTURE_USER}")
            if mode == "cwa-reader-session":
                upstream = self._login_cookie(headers, "session")
                headers, _ = self.call(
                    "POST", f"{self.base}{self.prefix}/session",
                    headers={"Cookie": upstream, "Origin": self.origin},
                )
        else:
            raise SmokeFailure(f"unknown login mode {mode!r}")
        expected = None
        if mode == "cwa-reader-session":
            # The hub namespaces the cookie per reader; a split install keeps bt-session.
            expected = ("__Host-" if self.origin.startswith("https://") else "") + session_cookie
        pair = self._login_cookie(headers, expected)
        with open(self.cookie_file, "w", encoding="utf-8") as handle:
            handle.write(pair + "\n")
        os.chmod(self.cookie_file, 0o600)

    @staticmethod
    def _login_cookie(headers, expected_name=None):
        pairs = [value.split(";", 1)[0].strip()
                 for value in (headers.get_all("Set-Cookie") or [])]
        if expected_name is not None:
            pairs = [pair for pair in pairs if pair.partition("=")[0] == expected_name]
        require(pairs, "login returned no session cookie")
        pair = pairs[0]
        name, _, value = pair.partition("=")
        require(name and _COOKIE_VALUE_RE.fullmatch(value), "login returned an unusable session cookie")
        return pair

    def api(self, method: str, path: str, body: dict | None = None):
        headers = {"Cookie": self._cookie()}
        if method != "GET":
            headers["Origin"] = self.origin
        _, payload = self.call(
            method, f"{self.base}{self.prefix}{path}", body=body, headers=headers,
        )
        return json.loads(payload)

    def paragraphs(self, tag: str) -> list[str]:
        return [f"{tag} first paragraph", f"{tag} second paragraph"]

    def translate(self, tag: str) -> dict:
        policy = self.api("GET", "/provider-policy")
        return self.api("POST", "/translate/batch", {
            "paragraphs": self.paragraphs(tag),
            "source_lang": "English",
            "target_lang": "Spanish",
            "book_id": BOOK_ID,
            "chapter_id": CHAPTER_ID,
            "provider_policy": policy,
        })

    def write(self, tag: str) -> None:
        """Write one cache, glossary and feedback entry labelled ``tag``."""
        require(TAG_RE.fullmatch(tag), f"invalid data tag {tag!r}")
        result = self.translate(tag)
        require(
            result.get("cached") == [False, False],
            f"{tag}: first translation was not a fresh provider call: {result.get('cached')}",
        )
        self._require_translations(tag, result)
        self.api("POST", "/glossary", {
            "source": f"term-{tag}", "target": f"target-{tag}",
            "book_id": BOOK_ID, "chapter_id": CHAPTER_ID,
        })
        self.api("POST", "/feedback", {
            "para_key": f"para-{tag}", "rating": "up",
            "book_id": BOOK_ID, "chapter_id": CHAPTER_ID,
        })

    def _require_translations(self, tag: str, result: dict) -> None:
        translations = result.get("translations")
        require(
            isinstance(translations, list) and len(translations) == 2
            and all(
                isinstance(text, str) and "translated:" + source in text
                for text, source in zip(translations, self.paragraphs(tag))
            ),
            f"{tag}: unexpected translations {translations!r}",
        )

    def verify(self, tags: list[str], cold: Sequence[str] = ()) -> None:
        """Every ``tag`` still reads back: cached translation, glossary, feedback.

        ``cold`` tags were cached only under the other side of the v2.5.3/v3
        cache contract (plain namespace vs. model-bound identity): their first
        read must miss, never serve the other contract's row, and the second
        must hit the entry that miss wrote.
        """
        for tag in tags:
            require(TAG_RE.fullmatch(tag), f"invalid data tag {tag!r}")
        require(set(cold) <= set(tags), f"cold tags {list(cold)} are not all verified")
        glossary = self.api("GET", f"/glossary?book_id={BOOK_ID}&chapter_id={CHAPTER_ID}")
        entries = {entry["source"]: entry["target"] for entry in glossary["entries"]}
        require(
            entries == {f"term-{tag}": f"target-{tag}" for tag in tags},
            f"glossary entries are {entries!r} for tags {tags}",
        )
        summary = self.api("GET", f"/feedback/summary?book_id={BOOK_ID}&chapter_id={CHAPTER_ID}")["summary"]
        require(
            summary["up"] == len(tags) and summary["down"] == 0 and summary["total"] == len(tags),
            f"feedback summary is {summary!r} for tags {tags}",
        )
        for tag in tags:
            if tag in cold:
                result = self.translate(tag)
                require(
                    result.get("cached") == [False, False],
                    f"{tag}: crossed the cache contract but was served cached: {result.get('cached')}",
                )
                self._require_translations(tag, result)
            result = self.translate(tag)
            require(
                result.get("cached") == [True, True],
                f"{tag}: cached translation was lost: {result.get('cached')}",
            )
            self._require_translations(tag, result)

    def verify_absent(self, absent_tags: list[str], present_tags: list[str]) -> None:
        """Present tags read back; absent tags are gone from cache, glossary and feedback.

        Absent cache checks run last: a miss is a fresh provider call, which
        repopulates that cache entry while proving it was gone.
        """
        for tag in absent_tags + present_tags:
            require(TAG_RE.fullmatch(tag), f"invalid data tag {tag!r}")
        require(
            not set(absent_tags) & set(present_tags),
            "a tag cannot be both present and absent",
        )
        glossary = self.api("GET", f"/glossary?book_id={BOOK_ID}&chapter_id={CHAPTER_ID}")
        entries = {entry["source"]: entry["target"] for entry in glossary["entries"]}
        require(
            entries == {f"term-{tag}": f"target-{tag}" for tag in present_tags},
            f"glossary entries are {entries!r} for present tags {present_tags}",
        )
        summary = self.api("GET", f"/feedback/summary?book_id={BOOK_ID}&chapter_id={CHAPTER_ID}")["summary"]
        require(
            summary["up"] == len(present_tags) and summary["down"] == 0
            and summary["total"] == len(present_tags),
            f"feedback summary is {summary!r} for present tags {present_tags}",
        )
        for tag in present_tags:
            result = self.translate(tag)
            require(
                result.get("cached") == [True, True],
                f"{tag}: cached translation was lost: {result.get('cached')}",
            )
            self._require_translations(tag, result)
        for tag in absent_tags:
            result = self.translate(tag)
            require(
                result.get("cached") == [False, False],
                f"{tag}: cache entry survived the snapshot restore: {result.get('cached')}",
            )
            self._require_translations(tag, result)


# -- command line ------------------------------------------------------------


def _client(args: argparse.Namespace) -> Client:
    return Client(args.base, args.origin, args.user_agent, args.cookie_file, args.prefix)


def _print(value: object) -> None:
    print(value if isinstance(value, str) else json.dumps(value, sort_keys=True))


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)

    def client_command(name: str):
        command = commands.add_parser(name)
        command.add_argument("--base", required=True)
        command.add_argument("--origin", required=True)
        command.add_argument("--cookie-file", required=True)
        command.add_argument("--user-agent", default=DEFAULT_USER_AGENT)
        command.add_argument("--prefix", default="/bt-api")
        return command

    login = client_command("login")
    login.add_argument("--mode", choices=("bearer", "cwa", "cwa-reader-session"), required=True)
    login.add_argument("--session-cookie", default="bt-cwa-session")
    write = client_command("write")
    write.add_argument("tag")
    verify = client_command("verify")
    verify.add_argument("tags", nargs="+")
    verify.add_argument("--cold", action="append", default=[],
                        help="tag first read across the v2.5.3/v3 cache contract")

    journal = commands.add_parser("journal-check")
    journal.add_argument("path")
    journal.add_argument("--status", required=True)
    journal.add_argument("--attempt", type=int)
    topology = commands.add_parser("topology-journal-check")
    topology.add_argument("journal")
    topology.add_argument("state")
    topology.add_argument("--status", choices=("committed", "rolled_back"), required=True)
    topology.add_argument("--prior", help="committed journal baseline for rollback")
    get = commands.add_parser("json-get")
    get.add_argument("path")
    get.add_argument("field")
    state_dir = commands.add_parser("state-dir")
    state_dir.add_argument("directory")
    state_dir.add_argument("--topology", choices=("split", "hub"), required=True)
    prior = commands.add_parser("state-equals-prior")
    prior.add_argument("state")
    prior.add_argument("prior")
    prior.add_argument("--topology", choices=("split", "hub"), required=True)
    commands.add_parser("doctor-ok")
    commands.add_parser("doctor-deep-ok")
    inv = commands.add_parser("inventory")
    inv.add_argument("root")
    compare = commands.add_parser("inventory-compare")
    compare.add_argument("before")
    compare.add_argument("after")
    required = commands.add_parser("inventory-require")
    required.add_argument("snapshot")
    required.add_argument("paths", nargs="+")
    absent = client_command("verify-absent")
    absent.add_argument("tags", nargs="+", help="tags that must be gone")
    absent.add_argument("--present", nargs="*", default=[],
                        help="tags that must still be present")
    uninstalled = commands.add_parser("inventory-after-uninstall")
    uninstalled.add_argument("before")
    uninstalled.add_argument("after")
    uninstalled.add_argument("removed", nargs="+")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.command == "login":
            _client(args).login(args.mode, session_cookie=args.session_cookie)
        elif args.command == "write":
            _client(args).write(args.tag)
        elif args.command == "verify":
            _client(args).verify(args.tags, args.cold)
        elif args.command == "journal-check":
            journal = journal_check(args.path, args.status, args.attempt)
            _print(journal["attempt"])
        elif args.command == "topology-journal-check":
            topology_journal_check(load_json(args.journal), load_json(args.state), args.status,
                                   prior=load_json(args.prior) if args.prior else None)
        elif args.command == "json-get":
            _print(dotted(load_json(args.path), args.field))  # type: ignore[arg-type]
        elif args.command == "state-dir":
            state_dir_check(args.directory, args.topology)
        elif args.command == "state-equals-prior":
            state_equals_prior(args.state, args.prior, args.topology)
        elif args.command == "doctor-ok":
            doctor_ok(json.load(sys.stdin))
        elif args.command == "doctor-deep-ok":
            doctor_deep_ok(json.load(sys.stdin))
        elif args.command == "inventory":
            _print(inventory(args.root))
        elif args.command == "inventory-compare":
            inventory_compare(load_json(args.before), load_json(args.after))
        elif args.command == "inventory-require":
            inventory_require_files(load_json(args.snapshot), args.paths)
        elif args.command == "verify-absent":
            _client(args).verify_absent(args.tags, args.present)
        elif args.command == "inventory-after-uninstall":
            inventory_after_uninstall(
                load_json(args.before), load_json(args.after), args.removed,
            )
    except SmokeFailure as failure:
        print(f"engine-smoke: {failure}", file=sys.stderr)
        return 1
    except (OSError, ValueError, KeyError, TypeError) as error:
        print(f"engine-smoke: {type(error).__name__}: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
