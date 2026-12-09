"""Guard against pasting recorded parity observations into the Rust candidate.

The candidate's correctness evidence is replay of oracle observations in
``tests/parity/fixtures/reference-*.json``.  An agent-written port can cheat
that evidence by copying an observed answer (a digest, an identity, a
translated sentence, a rendered config) into production Rust and returning
it verbatim.  This tool extracts candidate "answer" literals from the
fixtures' observation subtrees and fails if any of them appears in
production candidate source.

Inputs versus observations (inspected from the real fixtures, by key path;
the nearest classified ancestor key wins, subtrees default to observations):

- Inputs: ``input``, ``inputs``, ``request``, ``requests``, ``args``,
  ``argv``, ``environment``, ``environment_overrides``, ``env``,
  ``base_env``, ``raw_environment``, ``steps``, ``settings`` and ``json``
  (the request body in admission/validation/provider-failure cases and in
  scenario steps; nested observation keys inside still flip back).
- Observations: ``response``, ``observed``, ``observations``, ``expected``,
  ``expect``, ``result``, ``after``, ``before``, ``body``, ``headers``,
  ``stdout``, ``stderr``, ``rendered``, ``canonical``, ``content_utf8``,
  ``provider``, ``provider_calls``, ``first``, ``second``, ``incomplete``,
  ``retry``, ``key`` (cache keys), ``subject``, ``prompt_block``,
  ``matched``, ``translation`` and ``diagnostic``.
- Skipped subtrees: ``scope``, ``reference``, ``format_version``,
  ``unicode_version``, ``id`` and ``name`` (labels), plus ``coverage`` and
  ``covers`` in ``reference-m4-proxy.json`` (test-case labels).
- Skipped files (inventories/provenance, not runtime observations):
  ``reference-source.json`` (source hashes), ``reference-config-registry.json``,
  ``reference-first-use.json``, ``reference-gates.json``,
  ``reference-transition-shapes.json`` and ``reference-m5-networks.json``
  (pure input -> status pairs; its ``value`` strings are inputs).

A string that also appears verbatim as an input in the same fixture file is
shared vocabulary (language names, URLs echoed back), not a distinctive
answer, and is dropped.  Remaining observation strings become patterns when they are at
least 48 chars (rendered configs, EPUB members, prompt renderings) or at
least 12 chars with a space or four wide-script characters (translated
text, including unspaced CJK, and diagnostics).  Short or
spaceless wire constants (``application/json``, ``internal_error``) never
become patterns.  Independently, high-entropy tokens are extracted from
every observation string: hex runs of 32+ chars, UUIDs, and base64/base64url
runs of 24+ chars containing a digit and both letter cases.  Tokens that
appear inside any input string are dropped.

Production source is ``rust-runtime/crates/candidate/src/**/*.rs``
(including ``src/bin/**``), excluding ``*_tests.rs``, ``tests/`` and
``examples/`` directories, and ``#[cfg(test)] mod ... { ... }`` blocks
(masked by brace matching that respects strings, chars and comments).
Rust string literals (normal, raw, byte and C strings) are decoded,
including ``\\n``/``\\xNN``/``\\u{...}`` escapes, and matched with an
Aho-Corasick automaton; hex/UUID tokens also match case-insensitively.
Comments are not scanned.  Concatenated fragments (``concat!``, ``format!``
pieces) are not reconstructed, so this catches verbatim pastes, not
obfuscated ones.  Patterns match whole observation strings: a paste of only a
fragment shorter than the thresholds (short answers, prefixes of long ones)
is out of scope.

Every non-``.rs`` file under ``src`` (recursively, so anything an
``include_str!``/``include_bytes!`` can pull in; JSON keys and values parsed,
other files as whole text) is scanned separately: such files legitimately copy
reference data, so text/long patterns there are reported as notices and do not
fail, while high-entropy token patterns there do fail.

Reviewed matches live in ``tools/parity/fixture_literals_allowlist.json``;
each entry names the literal (or its SHA-256 for long ones), the file
(fnmatch glob, repo-relative) and a one-line justification.  Exit status is
1 on any non-allowlisted hit, 2 on tool/allowlist errors, otherwise 0.
"""
from __future__ import annotations

import argparse
import bisect
import fnmatch
import hashlib
import json
import re
import sys
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_FIXTURES = ROOT / "tests" / "parity" / "fixtures"
DEFAULT_CANDIDATE_SRC = ROOT / "rust-runtime" / "crates" / "candidate" / "src"
DEFAULT_ALLOWLIST = ROOT / "tools" / "parity" / "fixture_literals_allowlist.json"

LONG_MIN = 48
TEXT_MIN = 12
HEX_MIN = 32
BASE64_MIN = 24

EXCLUDED_FIXTURE_FILES = frozenset({
    "reference-source.json",
    "reference-config-registry.json",
    "reference-first-use.json",
    "reference-gates.json",
    "reference-transition-shapes.json",
    "reference-m5-networks.json",
})
EXCLUDED_KEYS = frozenset({
    "scope", "reference", "format_version", "unicode_version",
    "id", "name", "coverage", "covers",
})
INPUT_KEYS = frozenset({
    "input", "inputs", "request", "requests", "args", "argv",
    "environment", "environment_overrides", "env", "base_env",
    "raw_environment", "steps", "settings", "json",
})
OBSERVATION_KEYS = frozenset({
    "response", "observed", "observations", "expected", "expect",
    "result", "after", "before", "body", "headers", "stdout", "stderr",
    "rendered", "canonical", "content_utf8", "provider", "provider_calls",
    "first", "second", "incomplete", "retry", "key", "subject",
    "prompt_block", "matched", "translation", "diagnostic",
})

HEX_TOKEN_RE = re.compile(r"(?<![0-9A-Fa-f])[0-9A-Fa-f]{%d,}(?![0-9A-Fa-f])" % HEX_MIN)
UUID_TOKEN_RE = re.compile(
    r"(?<![0-9A-Fa-f-])[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-"
    r"[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}(?![0-9A-Fa-f-])")
BASE64_TOKEN_RE = re.compile(r"[A-Za-z0-9+/=_-]{%d,}" % BASE64_MIN)
CFG_ATTR_RE = re.compile(r"^\s*cfg\s*\((.*)\)\s*$", re.DOTALL)


def _is_placeholder(text: str) -> bool:
    stripped = text.strip()
    return stripped == "[REDACTED]" or re.fullmatch(r"<[^>\s]{1,64}>", stripped) is not None


@dataclass
class Pattern:
    text: str
    kind: str  # "long", "text" or "token"
    token_kind: str | None = None  # "hex", "uuid" or "base64" for tokens
    fixture: str = ""
    json_path: str = ""
    sha256: str = field(default="")

    def __post_init__(self):
        if not self.sha256:
            self.sha256 = hashlib.sha256(self.text.encode("utf-8")).hexdigest()


def _walk_fixture(node, mode, path, fixture_name, inputs, observations):
    if isinstance(node, dict):
        for key, value in node.items():
            if key in EXCLUDED_KEYS:
                continue
            child_mode = mode
            if key in INPUT_KEYS:
                child_mode = "input"
            elif key in OBSERVATION_KEYS:
                child_mode = "observation"
            _walk_fixture(value, child_mode, f"{path}/{key}", fixture_name,
                          inputs, observations)
    elif isinstance(node, list):
        for index, item in enumerate(node):
            _walk_fixture(item, mode, f"{path}[{index}]", fixture_name,
                          inputs, observations)
    elif isinstance(node, str):
        if mode == "input":
            inputs.add(node)
        else:
            observations.append((node, fixture_name, path))


def _is_prose(text: str) -> bool:
    # Spaced text, or unspaced CJK/other wide-script text (translations).
    return " " in text or sum(ord(c) > 0x2E7F for c in text) >= 4


def _base64_token_ok(token: str) -> bool:
    return (len(set(token)) >= 8
            and any(c.isdigit() for c in token)
            and any(c.islower() for c in token)
            and any(c.isupper() for c in token))


def extract_patterns(fixtures_dir: Path):
    """Return (patterns, stats) extracted from reference-*.json fixtures."""
    inputs: set[str] = set()
    observations: list[tuple[str, str, str]] = []
    inputs_by_file: dict[str, set[str]] = {}
    fixture_files = 0
    for fixture_path in sorted(Path(fixtures_dir).glob("reference-*.json")):
        if fixture_path.name in EXCLUDED_FIXTURE_FILES:
            continue
        data = json.loads(fixture_path.read_text(encoding="utf-8"))
        fixture_files += 1
        file_inputs: set[str] = set()
        _walk_fixture(data, "observation", "", fixture_path.name, file_inputs, observations)
        inputs_by_file[fixture_path.name] = file_inputs
        inputs |= file_inputs
    blobs = {name: "\x00".join(sorted(values)) for name, values in inputs_by_file.items()}

    def in_input(token: str, fixture_name: str) -> bool:
        own = inputs_by_file.get(fixture_name, set())
        return token in own or token in blobs.get(fixture_name, "")

    patterns: dict[str, Pattern] = {}

    def add(text, kind, token_kind, fixture_name, json_path):
        existing = patterns.get(text)
        if existing is None:
            patterns[text] = Pattern(text, kind, token_kind, fixture_name, json_path)
        elif existing.kind != "token" and kind == "token":
            existing.kind = "token"
            existing.token_kind = token_kind

    for text, fixture_name, json_path in observations:
        if _is_placeholder(text):
            continue
        own_inputs = inputs_by_file.get(fixture_name, set())
        if len(text) >= LONG_MIN and text not in own_inputs:
            add(text, "long", None, fixture_name, json_path)
        elif (TEXT_MIN <= len(text) < LONG_MIN and _is_prose(text)
              and text not in own_inputs):
            add(text, "text", None, fixture_name, json_path)
        for match in HEX_TOKEN_RE.finditer(text):
            token = match.group(0)
            if len(set(token.lower())) >= 4 and not in_input(token, fixture_name):
                add(token, "token", "hex", fixture_name, json_path)
        for match in UUID_TOKEN_RE.finditer(text):
            token = match.group(0)
            if not in_input(token, fixture_name):
                add(token, "token", "uuid", fixture_name, json_path)
        for match in BASE64_TOKEN_RE.finditer(text):
            token = match.group(0)
            if _base64_token_ok(token) and not in_input(token, fixture_name):
                add(token, "token", "base64", fixture_name, json_path)

    counts = {"long": 0, "text": 0, "token": 0, "hex": 0, "uuid": 0, "base64": 0}
    for pattern in patterns.values():
        counts[pattern.kind] = counts.get(pattern.kind, 0) + 1
        if pattern.token_kind:
            counts[pattern.token_kind] += 1
    stats = {
        "fixture_files": fixture_files,
        "input_strings": len(inputs),
        "observation_strings": len(observations),
        "patterns": len(patterns),
        "pattern_counts": counts,
    }
    return list(patterns.values()), stats


# ---------------------------------------------------------------------------
# Minimal Rust lexical scanning: comments, strings (normal/raw/byte/C),
# char literals and lifetimes.  Enough to mask #[cfg(test)] mod blocks and
# to extract decoded string literals with line numbers.
# ---------------------------------------------------------------------------

def _skip_line_comment(text: str, i: int) -> int:
    end = text.find("\n", i)
    return len(text) if end < 0 else end


def _skip_block_comment(text: str, i: int) -> int:
    depth = 0
    while i < len(text):
        if text.startswith("/*", i):
            depth += 1
            i += 2
        elif text.startswith("*/", i):
            depth -= 1
            i += 2
            if depth == 0:
                return i
        else:
            i += 1
    return len(text)


def _read_escape(text: str, i: int):
    """Decode one escape at backslash index i; return (char, next index)."""
    j = i + 1
    if j >= len(text):
        return "\\", j
    ch = text[j]
    simple = {"n": "\n", "r": "\r", "t": "\t", "0": "\0", "\\": "\\",
              '"': '"', "'": "'"}
    if ch in simple:
        return simple[ch], j + 1
    if ch == "\n":  # line continuation: following whitespace is trimmed
        k = j + 1
        while k < len(text) and text[k] in " \t\r\n":
            k += 1
        return "", k
    if ch == "x":
        digits = text[j + 1:j + 3]
        try:
            return chr(int(digits, 16)), j + 1 + len(digits)
        except ValueError:
            return "x", j + 1
    if ch == "u" and j + 1 < len(text) and text[j + 1] == "{":
        close = text.find("}", j + 2)
        if close < 0:
            return "u", j + 1
        try:
            return chr(int(text[j + 2:close].replace("_", ""), 16)), close + 1
        except ValueError:
            return "", close + 1
    return ch, j + 1


def _read_quoted_string(text: str, i: int):
    """Read a "..." string starting at i; return (decoded, next index)."""
    out = []
    j = i + 1
    while j < len(text):
        ch = text[j]
        if ch == '"':
            return "".join(out), j + 1
        if ch == "\\":
            decoded, j = _read_escape(text, j)
            out.append(decoded)
        else:
            out.append(ch)
            j += 1
    return "".join(out), len(text)


def _try_read_prefixed_string(text: str, i: int):
    """Read a normal/raw/byte/C string at i, or return None.

    Handles '"..."', 'r"..."', 'r#"..."#', 'b"..."', 'br#"..."#', 'c"..."'.
    """
    j = i
    if j < len(text) and text[j] in "bc" and j + 1 < len(text) and text[j + 1] in '"r':
        j += 1
    if j < len(text) and text[j] == "r":
        k = j + 1
        hashes = 0
        while k < len(text) and text[k] == "#":
            hashes += 1
            k += 1
        if k < len(text) and text[k] == '"':
            closing = '"' + "#" * hashes
            end = text.find(closing, k + 1)
            if end < 0:
                return text[k + 1:], len(text)
            return text[k + 1:end], end + len(closing)
        return None
    if j < len(text) and text[j] == '"':
        return _read_quoted_string(text, j)
    return None


def _try_read_char_literal(text: str, i: int):
    """Return index after a char literal at i, or None (e.g. a lifetime)."""
    j = i + 1
    if j >= len(text):
        return None
    if text[j] == "\\":
        _, j = _read_escape(text, j)
    elif text[j] in "'\n":
        return None
    else:
        j += 1
    if j < len(text) and text[j] == "'":
        return j + 1
    return None


def _skip_ws_and_comments(text: str, i: int) -> int:
    while i < len(text):
        if text[i] in " \t\r\n":
            i += 1
        elif text.startswith("//", i):
            i = _skip_line_comment(text, i)
        elif text.startswith("/*", i):
            i = _skip_block_comment(text, i)
        else:
            break
    return i


def _read_identifier(text: str, i: int) -> int:
    if text.startswith("r#", i):
        i += 2
    while i < len(text) and (text[i].isalnum() or text[i] == "_"):
        i += 1
    return i


def _word_at(text: str, i: int, word: str) -> bool:
    if not text.startswith(word, i):
        return False
    end = i + len(word)
    return end >= len(text) or not (text[end].isalnum() or text[end] == "_")


def _parse_attribute(text: str, i: int):
    """Parse #[...] at i; return (inner text, index after ']') or None."""
    if not text.startswith("#[", i):
        return None
    depth = 0
    j = i + 1
    while j < len(text):
        if text.startswith("//", j):
            j = _skip_line_comment(text, j)
            continue
        if text.startswith("/*", j):
            j = _skip_block_comment(text, j)
            continue
        if text[j] == '"':
            _, j = _read_quoted_string(text, j)
            continue
        if text[j] == "[":
            depth += 1
        elif text[j] == "]":
            depth -= 1
            if depth == 0:
                return text[i + 2:j], j + 1
        j += 1
    return None


def _is_cfg_test(inner: str) -> bool:
    match = CFG_ATTR_RE.match(inner)
    if not match:
        return False
    words = re.findall(r"[A-Za-z_]+", match.group(1))
    return bool(words) and words[0] in ("test", "all") and "test" in words


def _find_matching_brace(text: str, i: int) -> int:
    depth = 0
    while i < len(text):
        if text.startswith("//", i):
            i = _skip_line_comment(text, i)
            continue
        if text.startswith("/*", i):
            i = _skip_block_comment(text, i)
            continue
        ch = text[i]
        if ch == '"':
            _, i = _read_quoted_string(text, i)
            continue
        if ch in "brc" and (parsed := _try_read_prefixed_string(text, i)):
            i = parsed[1]
            continue
        if ch == "'":
            end = _try_read_char_literal(text, i)
            i = end if end is not None else i + 1
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return len(text) - 1 if text else 0


def mask_cfg_test_modules(text: str) -> str:
    """Blank out #[cfg(test)] mod blocks, preserving offsets and newlines."""
    ranges: list[tuple[int, int]] = []
    i = 0
    while i < len(text):
        if text.startswith("//", i):
            i = _skip_line_comment(text, i)
            continue
        if text.startswith("/*", i):
            i = _skip_block_comment(text, i)
            continue
        ch = text[i]
        if ch == '"':
            _, i = _read_quoted_string(text, i)
            continue
        if ch == "'":
            end = _try_read_char_literal(text, i)
            i = end if end is not None else i + 1
            continue
        if ch == "#" and text.startswith("#[", i):
            parsed = _parse_attribute(text, i)
            if parsed is None:
                i += 1
                continue
            inner, after = parsed
            if not _is_cfg_test(inner):
                i = after
                continue
            j = _skip_ws_and_comments(text, after)
            while text.startswith("#[", j):
                nxt = _parse_attribute(text, j)
                if nxt is None:
                    break
                j = _skip_ws_and_comments(text, nxt[1])
            if _word_at(text, j, "pub"):
                j = _skip_ws_and_comments(text, _read_identifier(text, j))
            if _word_at(text, j, "mod"):
                k = _skip_ws_and_comments(text, _read_identifier(text, j))
                k = _read_identifier(text, k)
                k = _skip_ws_and_comments(text, k)
                if k < len(text) and text[k] == "{":
                    close = _find_matching_brace(text, k)
                    ranges.append((i, close + 1))
                    i = close + 1
                    continue
            i = after
            continue
        if ch.isalpha() or ch == "_":
            if ch in "brc" and (parsed := _try_read_prefixed_string(text, i)):
                i = parsed[1]
                continue
            i = _read_identifier(text, i)
            continue
        i += 1
    if not ranges:
        return text
    chars = list(text)
    for start, end in ranges:
        for pos in range(start, min(end, len(chars))):
            if chars[pos] != "\n":
                chars[pos] = " "
    return "".join(chars)


def extract_string_literals(text: str):
    """Return [(decoded, line)] for each Rust string literal in text."""
    masked = mask_cfg_test_modules(text)
    newline_offsets = [m.start() for m in re.finditer("\n", masked)]
    literals = []
    i = 0
    while i < len(masked):
        if masked.startswith("//", i):
            i = _skip_line_comment(masked, i)
            continue
        if masked.startswith("/*", i):
            i = _skip_block_comment(masked, i)
            continue
        ch = masked[i]
        if ch == "'":
            end = _try_read_char_literal(masked, i)
            i = end if end is not None else i + 1
            continue
        if ch == '"' or (ch in "brc"
                         and _try_read_prefixed_string(masked, i) is not None):
            decoded, after = _try_read_prefixed_string(masked, i)
            line = bisect.bisect_left(newline_offsets, i) + 1
            literals.append((decoded, line))
            i = after
            continue
        if ch.isalpha() or ch == "_":
            i = _read_identifier(masked, i)
            continue
        i += 1
    return literals


# ---------------------------------------------------------------------------
# Aho-Corasick matching of patterns inside decoded literals.
# ---------------------------------------------------------------------------

class Automaton:
    def __init__(self, patterns: list[Pattern]):
        self.patterns = patterns
        self._children: list[dict[str, int]] = [{}]
        self._fail: list[int] = [0]
        self._out: list[list[int]] = [[]]
        for index, pattern in enumerate(patterns):
            self._insert(pattern.text, index)
            if pattern.token_kind in ("hex", "uuid"):
                lowered = pattern.text.lower()
                if lowered != pattern.text:
                    self._insert(lowered, index)
        self._build()

    def _insert(self, text: str, index: int) -> None:
        node = 0
        for ch in text:
            nxt = self._children[node].get(ch)
            if nxt is None:
                nxt = len(self._children)
                self._children[node][ch] = nxt
                self._children.append({})
                self._fail.append(0)
                self._out.append([])
            node = nxt
        self._out[node].append(index)

    def _build(self) -> None:
        queue = deque()
        for ch, node in self._children[0].items():
            self._fail[node] = 0
            queue.append(node)
        while queue:
            node = queue.popleft()
            self._out[node].extend(self._out[self._fail[node]])
            for ch, child in self._children[node].items():
                fallback = self._fail[node]
                while fallback and ch not in self._children[fallback]:
                    fallback = self._fail[fallback]
                self._fail[child] = self._children[fallback].get(ch, 0)
                queue.append(child)

    def _scan(self, text: str) -> set[int]:
        found: set[int] = set()
        node = 0
        for ch in text:
            while node and ch not in self._children[node]:
                node = self._fail[node]
            node = self._children[node].get(ch, 0)
            found.update(self._out[node])
        return found

    def find_in_literal(self, text: str) -> set[int]:
        found = self._scan(text)
        if "\r\n" in text:
            found |= self.find_in_literal(text.replace("\r\n", "\n"))
        lowered = text.lower()
        if lowered != text:
            found |= self._scan(lowered)
        return found


def _display_path(path: Path, candidate_src: Path) -> str:
    for base in (ROOT, candidate_src):
        try:
            return path.resolve().relative_to(base.resolve()).as_posix()
        except ValueError:
            continue
    return path.name


def _preview(text: str, limit: int = 100) -> str:
    return text if len(text) <= limit else text[:limit] + "..."


def _hit(pattern: Pattern, source: str, file: str, line):
    return {
        "source": source,
        "file": file,
        "line": line,
        "kind": pattern.kind,
        "token_kind": pattern.token_kind,
        "sha256": pattern.sha256,
        "preview": _preview(pattern.text),
        "fixture": pattern.fixture,
        "json_path": pattern.json_path,
    }


def load_allowlist(path: Path):
    """Load and validate allowlist entries; missing file means no entries."""
    if not Path(path).exists():
        return []
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    entries = data.get("entries") if isinstance(data, dict) else data
    if not isinstance(entries, list):
        raise ValueError("allowlist must be a list or an object with an entries list")
    seen = set()
    for index, entry in enumerate(entries):
        where = f"allowlist entry {index}"
        if not isinstance(entry, dict):
            raise ValueError(f"{where}: not an object")
        if not str(entry.get("file") or "").strip():
            raise ValueError(f"{where}: missing file")
        if not str(entry.get("justification") or "").strip():
            raise ValueError(f"{where}: missing justification")
        literal = entry.get("literal")
        sha256 = entry.get("sha256")
        if literal is None and sha256 is None:
            raise ValueError(f"{where}: needs literal or sha256")
        if literal is not None and not isinstance(literal, str):
            raise ValueError(f"{where}: literal must be a string")
        if sha256 is not None and not re.fullmatch(r"[0-9a-fA-F]{64}", str(sha256)):
            raise ValueError(f"{where}: sha256 must be 64 hex chars")
        key = (str(entry["file"]), literal or "", str(sha256 or "").lower())
        if key in seen:
            raise ValueError(f"{where}: duplicate entry")
        seen.add(key)
        entry["file"] = str(entry["file"])
        if sha256 is not None:
            entry["sha256"] = str(sha256).lower()
    return entries


def _allowlist_match(entry, pattern: Pattern, file: str) -> bool:
    if not fnmatch.fnmatchcase(file, entry["file"]):
        return False
    if entry.get("literal") is not None and entry["literal"] == pattern.text:
        return True
    return bool(entry.get("sha256")) and entry["sha256"] == pattern.sha256


def _walk_json_strings(node, path, out):
    if isinstance(node, dict):
        for key, value in node.items():
            out.append((key, f"{path}/{key}#key"))
            _walk_json_strings(value, f"{path}/{key}", out)
    elif isinstance(node, list):
        for index, item in enumerate(node):
            _walk_json_strings(item, f"{path}[{index}]", out)
    elif isinstance(node, str):
        out.append((node, path))


def run_check(fixtures_dir, candidate_src, allowlist_path) -> dict:
    started = time.perf_counter()
    fixtures_dir = Path(fixtures_dir)
    candidate_src = Path(candidate_src)
    patterns, stats = extract_patterns(fixtures_dir)
    automaton = Automaton(patterns)
    entries = load_allowlist(Path(allowlist_path))
    used_entries: set[int] = set()

    def classify(hit, pattern: Pattern, file: str):
        for index, entry in enumerate(entries):
            if _allowlist_match(entry, pattern, file):
                used_entries.add(index)
                return "allowlisted"
        return None

    violations, allowlisted, data_notices = [], [], []
    rust_files = [p for p in sorted(candidate_src.rglob("*.rs"))
                  if not p.name.endswith("_tests.rs") and p.name != "tests.rs"
                  and "tests" not in p.relative_to(candidate_src).parts
                  and "examples" not in p.relative_to(candidate_src).parts]
    literals_scanned = 0
    for path in rust_files:
        file = _display_path(path, candidate_src)
        for decoded, line in extract_string_literals(path.read_text(encoding="utf-8")):
            literals_scanned += 1
            for pattern_index in automaton.find_in_literal(decoded):
                pattern = patterns[pattern_index]
                hit = _hit(pattern, "rust", file, line)
                if classify(hit, pattern, file) == "allowlisted":
                    allowlisted.append(hit)
                else:
                    violations.append(hit)

    data_files = [p for p in sorted(candidate_src.rglob("*"))
                  if p.is_file() and p.suffix != ".rs"
                  and "tests" not in p.relative_to(candidate_src).parts
                  and "examples" not in p.relative_to(candidate_src).parts]
    for path in data_files:
        file = _display_path(path, candidate_src)
        try:
            raw = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        values: list[tuple[str, str]] = []
        try:
            _walk_json_strings(json.loads(raw), "", values)
        except ValueError:
            values = [(raw, "")]
        for decoded, _json_path in values:
            for pattern_index in automaton.find_in_literal(decoded):
                pattern = patterns[pattern_index]
                hit = _hit(pattern, "data", file, None)
                if classify(hit, pattern, file) == "allowlisted":
                    allowlisted.append(hit)
                elif pattern.kind == "token":
                    violations.append(hit)
                else:
                    data_notices.append(hit)

    def sort_key(hit):
        return (hit["file"], hit["line"] or 0, hit["sha256"])

    violations.sort(key=sort_key)
    allowlisted.sort(key=sort_key)
    data_notices.sort(key=sort_key)
    stale = [{"file": e["file"],
              "sha256": e.get("sha256"),
              "literal_preview": _preview(e["literal"]) if e.get("literal") else None,
              "justification": e.get("justification", "")}
             for i, e in enumerate(entries) if i not in used_entries]
    return {
        "fixtures_scanned": stats["fixture_files"],
        "input_strings": stats["input_strings"],
        "observation_strings": stats["observation_strings"],
        "patterns_extracted": stats["patterns"],
        "pattern_counts": stats["pattern_counts"],
        "rust_files_scanned": len(rust_files),
        "rust_literals_scanned": literals_scanned,
        "data_files_scanned": len(data_files),
        "violations": violations,
        "allowlisted": allowlisted,
        "data_notices": data_notices,
        "stale_allowlist": stale,
        "runtime_seconds": round(time.perf_counter() - started, 3),
    }


def _format_hit(hit) -> str:
    where = hit["file"] + (f":{hit['line']}" if hit["line"] else "")
    kind = hit["kind"] + (f"/{hit['token_kind']}" if hit["token_kind"] else "")
    return (f"{where}: [{kind}] sha256:{hit['sha256'][:8]} "
            f"{json.dumps(hit['preview'], ensure_ascii=False)} "
            f"(fixture {hit['fixture']}{hit['json_path']})")


def format_report(report: dict) -> str:
    lines = [
        "fixture-literals guard",
        f"patterns: {report['patterns_extracted']} "
        f"(long {report['pattern_counts'].get('long', 0)}, "
        f"text {report['pattern_counts'].get('text', 0)}, "
        f"token {report['pattern_counts'].get('token', 0)}) "
        f"from {report['fixtures_scanned']} fixture files "
        f"({report['observation_strings']} observation strings, "
        f"{report['input_strings']} input strings excluded)",
        f"scanned {report['rust_files_scanned']} rust files "
        f"({report['rust_literals_scanned']} literals) and "
        f"{report['data_files_scanned']} data files "
        f"in {report['runtime_seconds']}s",
    ]
    if report["violations"]:
        lines.append(f"\nviolations ({len(report['violations'])}):")
        lines.extend("  " + _format_hit(h) for h in report["violations"])
    if report["allowlisted"]:
        lines.append(f"\nallowlisted hits ({len(report['allowlisted'])}):")
        lines.extend("  " + _format_hit(h) for h in report["allowlisted"])
    if report["data_notices"]:
        lines.append(f"\ndata-file notices, not failing "
                     f"({len(report['data_notices'])}):")
        lines.extend("  " + _format_hit(h) for h in report["data_notices"])
    if report["stale_allowlist"]:
        lines.append(f"\nstale allowlist entries ({len(report['stale_allowlist'])}):")
        for entry in report["stale_allowlist"]:
            ident = entry["sha256"] or json.dumps(entry["literal_preview"], ensure_ascii=False)
            lines.append(f"  {entry['file']}: {ident} ({entry['justification']})")
    if report["violations"]:
        lines.append(f"\nFAIL: {len(report['violations'])} non-allowlisted hit(s)")
    else:
        lines.append(f"\nPASS: no violations ({len(report['allowlisted'])} allowlisted, "
                     f"{len(report['data_notices'])} data notices)")
    return "\n".join(lines)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="Fail if production candidate Rust pastes recorded "
                    "parity-fixture observations verbatim.")
    parser.add_argument("--json", action="store_true",
                        help="print the report as JSON")
    parser.add_argument("--fixtures", type=Path, default=DEFAULT_FIXTURES,
                        help="directory holding reference-*.json fixtures")
    parser.add_argument("--candidate-src", type=Path, default=DEFAULT_CANDIDATE_SRC,
                        help="candidate src directory to scan")
    parser.add_argument("--allowlist", type=Path, default=DEFAULT_ALLOWLIST,
                        help="reviewed allowlist JSON (missing file means empty)")
    args = parser.parse_args(argv)
    try:
        report = run_check(args.fixtures, args.candidate_src, args.allowlist)
    except (OSError, ValueError) as error:
        print(f"fixture-literals: error: {error}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        print(format_report(report))
    return 1 if report["violations"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
