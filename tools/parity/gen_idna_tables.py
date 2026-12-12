#!/usr/bin/env python3
"""Regenerate the IDNA/Unicode tables in transport.rs.

Run with the frozen reference interpreter (CPython 3.11.15, idna 3.18):

    /var/tmp/bth-ref-venv/bin/python tools/parity/gen_idna_tables.py --write
    /var/tmp/bth-ref-venv/bin/python tools/parity/gen_idna_tables.py --check

Sources, per table:
  * SP_* (stringprep B/C/D tables and the B.2 overrides over the Unicode 14
    casefold table): CPython 3.11 `stringprep`, whose data is Unicode 3.2
    (`unicodedata.ucd_3_2_0`). Executed here through stringprep's own
    predicates so the tables match by construction.
  * IDNA_* / JOINING_* / SCRIPT_* (RFC 5892 classes, joining types, scripts):
    `idna.idnadata` from idna 3.18.
  * NFKD32_EXPANSIONS: compatibility decompositions from
    `unicodedata.ucd_3_2_0` in CPython 3.11.15 (the normalizer the stdlib
    `idna` codec's nameprep uses). Empirically (verified against
    `ucd_3_2_0.normalize` on every scalar and on random mark-heavy
    strings), CPython's UCD normalize step decomposes with the 3.2
    mapping but performs canonical ordering and composition -- combining
    classes, blocking and composition pairs, exclusions included -- with
    the *current* Unicode 14 tables (`U14_CCC` / `U14_COMPOSE` below):
    e.g. U+1B05 U+1B35 composes under `ucd_3_2_0` NFC although the pair
    postdates 3.2, and U+1A60 (ccc 0 in 3.2, ccc 9 in 14) orders by 9.
    The Rust NFKC therefore expands with NFKD32_EXPANSIONS and then
    orders/composes with the U14 tables. U14_COMPOSE pairs are derived
    empirically: every adjacent pair in every full canonical
    decomposition (closed under composition merges) is probed through
    NFC, so the table is exactly the composition mapping, exclusions
    included. Hangul syllable composition is algorithmic in Rust and
    those pairs are filtered out here.
  * U14_* : Unicode 14.0.0 as exposed by `unicodedata` in CPython 3.11.15
    (the data the `idna` 3.18 package consults for bidirectional class,
    combining class, general category, name presence and NFC). COMPOSE14
    pairs are derived the same empirical way. U14_BIDI_UNASSIGNED is
    (PVALID | CONTEXTJ | CONTEXTO) intersected with bidirectional == '',
    the set `idna.check_bidi` rejects unconditionally; it equals the
    PVALID-only intersection (asserted below).
  * U14_NO_NAME_CCC0 is restricted to codepoints that can precede a joiner
    in a label that reaches the CONTEXTJ check (PVALID | CONTEXTJ |
    CONTEXTO): `idna._combining_class` raises when the combining class is
    0 and the character has no Unicode name.

--check extracts the generated region of transport.rs (between the BEGIN /
END GENERATED IDNA TABLES markers) and compares it byte for byte with a
fresh regeneration. --write splices a fresh regeneration into place.
Output is deterministic: every table is sorted and wrapped identically.
"""

import re
import stringprep
import sys
import unicodedata
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TRANSPORT = ROOT / "rust-runtime/crates/candidate/src/transport.rs"
UNICODE14 = ROOT / "rust-runtime/crates/candidate/src/unicode14.rs"
BEGIN = "// === BEGIN GENERATED IDNA TABLES (tools/parity/gen_idna_tables.py) ==="
END = "// === END GENERATED IDNA TABLES ==="

UCD32 = unicodedata.ucd_3_2_0
BIDI_CLASSES = ["L", "R", "AL", "AN", "EN", "ES", "CS", "ET", "ON", "BN", "NSM"]
HANGUL_FIRST, HANGUL_LAST = 0xAC00, 0xD7A3


def esc(s):
    out = []
    for ch in s:
        o = ord(ch)
        if ch == '"':
            out.append('\\"')
        elif ch == "\\":
            out.append("\\\\")
        elif 0x20 <= o < 0x7F:
            out.append(ch)
        else:
            out.append("\\u{%x}" % o)
    return "".join(out)


class Ranges:
    """Collect a predicate over codepoints into disjoint sorted ranges."""

    def __init__(self):
        self.out = []
        self.start = None
        self.prev = None

    def feed(self, cp, ok):
        if ok:
            if self.start is None:
                self.start = self.prev = cp
            elif cp == self.prev + 1:
                self.prev = cp
            else:
                self.out.append((self.start, self.prev))
                self.start = self.prev = cp
        elif self.start is not None:
            self.out.append((self.start, self.prev))
            self.start = None

    def finish(self):
        if self.start is not None:
            self.out.append((self.start, self.prev))
            self.start = None
        return self.out


def emit_ranges(lines, name, ranges):
    lines.append("#[rustfmt::skip]")
    lines.append(f"static {name}: &[(u32, u32)] = &[")
    line = "    "
    for lo, hi in ranges:
        tok = f"(0x{lo:X},0x{hi:X}),"
        if len(line) + len(tok) + 1 > 98:
            lines.append(line.rstrip())
            line = "    "
        line += tok + " "
    if line.strip():
        lines.append(line.rstrip())
    lines.append("];")


def emit_map_str(lines, name, items):
    """items: sorted [(cp, str)]"""
    lines.append("#[rustfmt::skip]")
    lines.append(f"static {name}: &[(u32, &str)] = &[")
    line = "    "
    for cp, val in items:
        tok = f'(0x{cp:X},"{esc(val)}"),'
        if len(line) + len(tok) + 1 > 98:
            lines.append(line.rstrip())
            line = "    "
        line += tok + " "
    if line.strip():
        lines.append(line.rstrip())
    lines.append("];")


def emit_map_u8(lines, name, items):
    """items: sorted [(cp, int)]"""
    lines.append("#[rustfmt::skip]")
    lines.append(f"static {name}: &[(u32, u8)] = &[")
    line = "    "
    for cp, val in items:
        tok = f"(0x{cp:X},{val}),"
        if len(line) + len(tok) + 1 > 98:
            lines.append(line.rstrip())
            line = "    "
        line += tok + " "
    if line.strip():
        lines.append(line.rstrip())
    lines.append("];")


def emit_compose(lines, name, pairs):
    """pairs: sorted [((a, b), c)]"""
    lines.append("#[rustfmt::skip]")
    lines.append(f"static {name}: &[(u32, u32, u32)] = &[")
    line = "    "
    for (a, b), c in pairs:
        tok = f"(0x{a:X},0x{b:X},0x{c:X}),"
        if len(line) + len(tok) + 1 > 98:
            lines.append(line.rstrip())
            line = "    "
        line += tok + " "
    if line.strip():
        lines.append(line.rstrip())
    lines.append("];")


def decode_intranges(vals):
    return [(n >> 32, (n & 0xFFFFFFFF) - 1) for n in vals]


def in_ranges_sorted(cp, ranges):
    import bisect

    i = bisect.bisect_right(ranges, (cp, 0x110000)) - 1
    return i >= 0 and ranges[i][0] <= cp <= ranges[i][1]


def compose_pairs(nfc, expansions):
    """Empirically derive (a, b) -> c composition pairs.

    `expansions` maps cp -> full canonical decomposition string (NFD).
    Candidates are adjacent pairs in those expansions, closed under
    composition: if a sequence contains (a, b) and (a, b) composes to c,
    the merged sequence (with c in place of the pair) contributes its own
    adjacent pairs as candidates too. This reaches chained pairs such as
    (alpha, 0313) -> 1F00, (1F00, 0300) -> 1F02, (1F02, 0345) -> 1F82,
    whose later links never appear adjacently in any full decomposition.
    Each candidate is probed through the version's own NFC normalizer;
    Hangul results are algorithmic in Rust and filtered out of the table
    (their merges still contribute candidates, which correctly probe to
    no pair).
    """
    pairs = {}
    probe_cache = {}
    seen_seqs = set()
    work = [tuple(ord(c) for c in s) for s in expansions.values()]
    while work:
        seq = work.pop()
        if seq in seen_seqs or len(seq) < 2:
            continue
        seen_seqs.add(seq)
        for i in range(len(seq) - 1):
            a, b = seq[i], seq[i + 1]
            if (a, b) not in probe_cache:
                r = nfc(chr(a) + chr(b))
                c = ord(r) if len(r) == 1 and ord(r) != a else None
                probe_cache[(a, b)] = c
                if c is not None and not (HANGUL_FIRST <= c <= HANGUL_LAST):
                    pairs[(a, b)] = c
            c = probe_cache[(a, b)]
            if c is not None:
                work.append(seq[:i] + (c,) + seq[i + 2:])
    # Self-check: every probed pair must round-trip, and recomposing any
    # expansion's first two codepoints that form a listed pair is implied
    # by the probe. The Rust sweep against CPython is the exhaustive proof.
    return sorted(pairs.items())


def parse_casefold():
    src = UNICODE14.read_text(encoding="utf-8")
    seg = src[src.index("pub const CASEFOLD"):src.index("pub const LOWERCASE")]
    table = {}
    for num, val in re.findall(r'\(\s*(0x[0-9A-Fa-f]+|\d+)\s*,\s*"((?:[^"\\]|\\.)*)"\s*\)', seg):
        def unesc(m):
            inner = m.group(1)
            if inner.startswith("u{"):
                return chr(int(inner[2:-1], 16))
            return {"n": "\n", "t": "\t", "r": "\r", "\\": "\\", '"': '"', "'": "'", "0": "\0"}[inner]

        table[int(num, 0)] = re.sub(r"\\(u\{[0-9a-fA-F]+\}|.)", unesc, val)
    return table


def generate():
    import idna.idnadata as idnadata

    casefold_table = parse_casefold()
    py_cf = {}
    for cp in range(0x110000):
        if 0xD800 <= cp <= 0xDFFF:
            continue
        c = chr(cp)
        f = c.casefold()
        if f != c:
            py_cf[cp] = f
    assert casefold_table == py_cf, "unicode14.rs CASEFOLD != Python 3.11 casefold"

    prohib_tabs = [
        stringprep.in_table_c12, stringprep.in_table_c22, stringprep.in_table_c3,
        stringprep.in_table_c4, stringprep.in_table_c5, stringprep.in_table_c6,
        stringprep.in_table_c7, stringprep.in_table_c8, stringprep.in_table_c9,
    ]
    sp_b1, sp_prohib, sp_d1, sp_d2 = Ranges(), Ranges(), Ranges(), Ranges()
    u14_mark = Ranges()
    u14_bidi_empty = Ranges()
    bidi_ranges = {cls: Ranges() for cls in BIDI_CLASSES}
    b2_overrides = []
    nfkd32 = []
    u14_nfd_exp = {}
    u14_nfd, u14_ccc = [], []

    for cp in range(0x110000):
        if 0xD800 <= cp <= 0xDFFF:
            for r in (sp_b1, sp_prohib, sp_d1, sp_d2, u14_mark, u14_bidi_empty):
                r.feed(cp, False)
            for r in bidi_ranges.values():
                r.feed(cp, False)
            continue
        c = chr(cp)
        b1 = stringprep.in_table_b1(c)
        sp_b1.feed(cp, b1)
        sp_prohib.feed(cp, any(t(c) for t in prohib_tabs))
        sp_d1.feed(cp, stringprep.in_table_d1(c))
        sp_d2.feed(cp, stringprep.in_table_d2(c))
        if not b1:
            b2 = stringprep.map_table_b2(c)
            if b2 != casefold_table.get(cp, c):
                b2_overrides.append((cp, b2))
        exp = UCD32.normalize("NFKD", c)
        if exp != c:
            nfkd32.append((cp, exp))
        exp14 = unicodedata.normalize("NFD", c)
        if exp14 != c:
            u14_nfd.append((cp, exp14))
            u14_nfd_exp[cp] = exp14
        cc14 = unicodedata.combining(c)
        if cc14:
            u14_ccc.append((cp, cc14))
        u14_mark.feed(cp, unicodedata.category(c)[0] == "M")
        bidi = unicodedata.bidirectional(c)
        u14_bidi_empty.feed(cp, bidi == "")
        for cls, r in bidi_ranges.items():
            r.feed(cp, bidi == cls)

    pvalid = decode_intranges(idnadata.codepoint_classes["PVALID"])
    contextj = decode_intranges(idnadata.codepoint_classes["CONTEXTJ"])
    contexto = decode_intranges(idnadata.codepoint_classes["CONTEXTO"])
    relevant = sorted(pvalid + contextj + contexto)
    # Merge overlaps so membership tests and the name probe see a clean set.
    merged = []
    for lo, hi in relevant:
        if merged and lo <= merged[-1][1] + 1:
            merged[-1] = (merged[-1][0], max(merged[-1][1], hi))
        else:
            merged.append((lo, hi))

    empty_ranges = u14_bidi_empty.finish()
    unassigned = Ranges()
    pvalid_only = Ranges()
    for cp in range(0x110000):
        if 0xD800 <= cp <= 0xDFFF:
            unassigned.feed(cp, False)
            pvalid_only.feed(cp, False)
            continue
        empty = in_ranges_sorted(cp, empty_ranges)
        unassigned.feed(cp, empty and in_ranges_sorted(cp, merged))
        pvalid_only.feed(cp, empty and in_ranges_sorted(cp, pvalid))
    unassigned_ranges = unassigned.finish()
    assert unassigned_ranges == pvalid_only.finish(), "CONTEXTJ/O add bidi-unassigned cps"

    no_name_ccc0 = Ranges()
    for cp in range(0x110000):
        if 0xD800 <= cp <= 0xDFFF or not in_ranges_sorted(cp, merged):
            no_name_ccc0.feed(cp, False)
            continue
        c = chr(cp)
        ok = False
        if unicodedata.combining(c) == 0:
            try:
                unicodedata.name(c)
            except ValueError:
                ok = True
        no_name_ccc0.feed(cp, ok)

    compose14 = compose_pairs(lambda s: unicodedata.normalize("NFC", s), u14_nfd_exp)

    lines = []
    emit_ranges(lines, "SP_B1", sp_b1.finish())
    emit_ranges(lines, "SP_PROHIBITED", sp_prohib.finish())
    emit_ranges(lines, "SP_D1", sp_d1.finish())
    emit_ranges(lines, "SP_D2", sp_d2.finish())
    emit_map_str(lines, "SP_B2_OVERRIDES", b2_overrides)
    emit_ranges(lines, "IDNA_PVALID", pvalid)
    emit_ranges(lines, "IDNA_CONTEXTJ", contextj)
    emit_ranges(lines, "IDNA_CONTEXTO", contexto)
    for jt in ["L", "R", "D", "T"]:
        emit_ranges(lines, f"JOINING_{jt}", decode_intranges(idnadata.joining_types[jt]))
    for sc in ["Greek", "Hebrew", "Hiragana", "Katakana", "Han"]:
        emit_ranges(lines, f"SCRIPT_{sc.upper()}", decode_intranges(idnadata.scripts[sc]))
    emit_map_str(lines, "NFKD32_EXPANSIONS", nfkd32)
    emit_map_str(lines, "U14_NFD_EXPANSIONS", u14_nfd)
    emit_map_u8(lines, "U14_CCC", u14_ccc)
    emit_compose(lines, "U14_COMPOSE", compose14)
    emit_ranges(lines, "U14_MARK", u14_mark.finish())
    emit_ranges(lines, "U14_BIDI_UNASSIGNED", unassigned_ranges)
    for cls in BIDI_CLASSES:
        emit_ranges(lines, f"U14_BIDI_{cls}", bidi_ranges[cls].finish())
    emit_ranges(lines, "U14_NO_NAME_CCC0", no_name_ccc0.finish())
    return "\n".join(lines) + "\n"


def main(argv):
    if len(argv) != 2 or argv[1] not in ("--write", "--check"):
        print(__doc__.splitlines()[0], file=sys.stderr)
        print("usage: gen_idna_tables.py (--write | --check)", file=sys.stderr)
        return 2
    body = generate()
    text = TRANSPORT.read_text(encoding="utf-8")
    b = text.index(BEGIN) + len(BEGIN)
    e = text.index(END)
    # Region content sits on its own lines between the markers.
    prefix = text[:b] + "\n"
    suffix = text[e:]
    current = text[b + 1:e]
    if argv[1] == "--check":
        if current == body:
            print("generated IDNA tables reproduce transport.rs exactly")
            return 0
        print("generated IDNA tables differ from transport.rs; run with --write", file=sys.stderr)
        # First differing line, for a compact diagnostic.
        cur_lines, new_lines = current.splitlines(), body.splitlines()
        for i, (x, y) in enumerate(zip(cur_lines, new_lines)):
            if x != y:
                print(f"first difference at region line {i + 1}:\n  current: {x}\n  fresh:   {y}", file=sys.stderr)
                break
        else:
            print(f"line counts differ: current {len(cur_lines)}, fresh {len(new_lines)}", file=sys.stderr)
        return 1
    TRANSPORT.write_text(prefix + body + suffix, encoding="utf-8")
    print("wrote generated IDNA tables to transport.rs")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
