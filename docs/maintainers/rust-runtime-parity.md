# Rust runtime parity contract

This guide defines the evidence model for the approved incremental migration,
not a change to supported deployment behavior. See
[ADR-022](../decisions/ADR-022-incremental-rust-runtime.md). The Python v2.5.3
reference is commit `ddcaa33fe59b3e2785658202a48a308776c4b0d0`; candidate
execution must not change the reference implementation.

The candidate is implemented and qualified offline through M6a on the
integration branch; Python remains the supported deployment default and
stable Rust promotion stays gated by [ADR-026](../decisions/ADR-026-rust-release-and-maintenance-policy.md)
(M7 below). Milestone sections describe the limitations that applied at
that milestone. Where a later milestone removed a limitation, the later
section states the current behavior; read the milestone name as history,
not as a claim about the current candidate.

## Evidence lanes

- **Pure golden vector:** exact deterministic input and expected output
  derived from the pinned Python reference, with raw byte encodings separate
  from parsed JSON. Candidate consumes the same fixture.
- **Portable integration:** external fixture/service scenario compared to
  an independently started candidate. Reuse only the assertions whose
  entire observable behavior is preserved, not partial match counts.
- **Python reference only:** retain Python-specific tests (including the
  supported v3.0 operator); changes to the relevant interface require
  candidate-specific checks before claiming compatibility.
- **Replacement required:** extract the existing behavioral assertion into
  a portable or offline equivalent. A category is an assignment, not proof.

The [case ledger](../../tests/parity/fixtures/reference-test-ledger.csv)
identifies each unittest method and each executed translation/hardening
script check by name, planned owner milestone and evidence or replacement.
Subtests and assertion expansions within a unittest method must still be
preserved. The ledger assigns a reference fixture source to every case and links supplemental observations where available. Replacement-required still means that the candidate assertion must be extracted and qualified; an existing Python fixture is not equivalent Rust evidence. It does not certify the future Rust
candidate. Frontend assertions and all Chromium cases remain a separate
unchanged browser lane; the [browser and external gate ledger](../../tests/parity/fixtures/reference-gates.json)
records discovered browser case identities and each existing container,
operator and release script gate with its candidate milestone. Rerun with
the actual candidate and stock readers in addition to existing mocked API
browser tests.

The evidence column may cite candidate Rust tests and supplemental
post-reference regressions without changing the frozen case identities or
first-use assignments. Later additions are recorded in the relevant evidence
lanes below, not added as cases in the pinned 978-row inventory. A partial
mapping retains the remaining assertion rather than graduating the category.

The `first_required` column is checked against the explicit
[shared-contract entry list](../../tests/parity/fixtures/reference-first-use.json)
and each case's qualification milestone. The reference inventory runs static
discovery and both synthetic script checks from the pinned archive, rejects
failed script checks, and checks the complete case identities. This is not
an assertion that the listed replacements are already extracted.

### Reproduce the reference corpus

Use a Linux development host, Python 3.11 and the project's hashed dependency lock. The source runner checks the pinned installed dependency versions and Unicode database; calibration output records actual Python patch, SQLite and host provenance. The launcher uses POSIX descriptor passing; the benchmark reads Linux
`/proc`. These commands
start only disposable localhost processes with temporary private directories,
an empty deployment environment and a synthetic provider; no Docker, no
real reader, no external LLM, no production data. The benchmark is a small
calibration under the default limits, not a capacity test.

```bash
python3.11 -m unittest discover -s tests/parity -t .
python3.11 -m tools.parity.reference --check tests/parity/fixtures/reference-http.json
python3.11 -m tools.parity.inventory --run-scripts
python3.11 -m tools.parity.benchmark --repeats 3 --requests 40
python3.11 -m tools.parity.cohorts --repeats 3 --requests 16 --delay 0.05
npx playwright test --list --reporter=json > /tmp/bth-browser-list.json
python3.11 -m tools.parity.gates /tmp/bth-browser-list.json
```

The Gitea and GitHub `reference-parity` CI jobs fetch full Git history and
run `scripts/ci-reference-parity.sh`, installing the frozen revision's
hashed runtime lock into a disposable environment. The interpreter must be
Python 3.11 with Unicode 14.0.0; an incompatible runner fails rather than
skipping the suite. The fixtures record the production interpreter, Python
3.11.15, and the jobs pin it with a digest-pinned `python:3.11.15-slim-bookworm`
container. Other 3.11 patch releases differ, for example Debian's 3.11.2
renders IPv4-mapped addresses in hex, so record and check fixtures only on
3.11.15. For a local environment with the exact lock already
installed, use `PYTHON=/path/to/python3.11 sh scripts/ci-reference-parity.sh --installed`.

The [source manifest](../../tests/parity/fixtures/reference-source.json) pins the
reference source artifacts by SHA-256 to the stated immutable revision. The harness extracts the exact commit with git archive into a temporary root, verifies all pinned source artifacts, and imports the reference from that root. A source-only checkout without Git must match the manifest. Future v2 patches do not silently change the frozen reference. A reviewed re-baseline requires a new pinned revision/manifest and explicit fixture diffs.

The HTTP corpus launches Gunicorn with one worker/eight threads, on a
reserved loopback socket, and terminates it when done. It compares status,
selected contract headers, strict SSE LF/LF framing/event ordering, parsed
JSON, provider call shapes/count and SQLite integrity/row counts. Normalize
only UUID request IDs after checking header/body agreement, validated opaque
policy generation, a validated generated EPUB identifier, nonnegative physical
database size and backend-health timing, and nonnegative
elapsed timing on designated variable-timing cases; preserve required zero
elapsed time where contractually significant. Allow header method ordering
is semantically unordered; the complete method set is compared. Compare
version to the selected engine identity rather than deleting it from the
contract. Candidate launch, client disconnect/backpressure and long-session/physical
evidence remain separate gates. The bounded concurrent slow-provider
calibration and incomplete-completion/retry fixtures now cover additional
reference behavior, not Rust parity.

The [HTTP corpus](../../tests/parity/fixtures/reference-http.json) and
[vector corpus](../../tests/parity/fixtures/reference-vectors.json) are
synthetic, language-neutral reference observations. Keep generation scripts
under `tools/parity`; review variations rather than re-recording fixtures
to conceal regressions. Never record a production token, session, user
library, provider response or environment. The fixture state objects exercise
parser shape only, not actual deployment ownership or recovery.

### Randomized differential checks

Recorded vectors replay fixed inputs. The seeded differential driver in
[tools/parity/differential.py](../../tools/parity/differential.py) instead
generates structure-aware inputs from a fixed seed, runs the same inputs
through the frozen Python reference functions (imported in-process from
the verified archive tree) and through the Rust candidate's pure functions
(via the `differential` example binary, JSON lines on stdin/stdout), and
reports every mismatch with a character-deletion minimal input that
preserves both outcomes exactly. Reference modules are evicted from
`sys.modules` unconditionally before import and every reference
callable's identity against its freshly imported module is asserted
(the compiled `COOKIE_NAME_RE` pattern is a `re.Pattern` with no
`__module__` naming its frozen module, so it is covered by attribute
identity), so a doctored `__file__` cannot shadow the archive. It
covers only pure functions:
`reader_session._cwa_cookie_user` / `_signed_cookie_payload` /
`_authority_identity` against `cookies::cwa_cookie_user` /
`signed_cookie_payload` and `persistence::authority_identity`, plus
`config::python_float` / `python_int` against the builtin
`float(text)` / `int(text, 10)` operations named in their docstrings (a
raised `ValueError` corresponds to Rust `None`), the cookie header
parsers: `cookies::simple_cookie` against `SimpleCookie().load(raw)`
(insertion-ordered `(name, coded_value)` pairs, `CookieError` as
rejection), `cookies::reader_cookie_header` against
`reader_session._parse_cookie_header`, `cwa_selected_cookies`
(`cookies::selected_simple_cookies` with the default configured
`session,remember_token` names, rendered as the `("; ".join,
"\0".join)` pair from `auth._selected_cookies`, invoked unbound),
`reader_selected_cookies` (`cookies::ordered_cookie_header` over the
reader parser for the `session`/`remember_token` CWA list and the
`.AspNetCore.Cookies` Kavita base from `reader_session._credentials`),
and `cookies::cookie_name_ok` against
`proxy.header_contract.COOKIE_NAME_RE`, plus the URL, origin
and proxy-trust validators (`auth._validate_http_url`,
`reader_session._validate_auth_url` / `_clean_origin`,
`server._validate_cors_origin` / `_configured_cors_origins` /
`_configured_public_origin`, the `translator` provider endpoints,
`proxy.render_config` base URL and header name, `proxy.edge_trust`,
`proxy.header_contract`, `hub_runtime._origin`) against the candidate's
`AuthSettings` / `BrokerSettings` / `Config` parsing, `config::cors_origin`,
`provider_from_config`, `proxy_config` and `hub` validators, comparing
accept/reject, the exact error message and the normalized value.
`translator` custom-endpoint DNS is stubbed to one synthetic public
address (no network) and `server` trusted-proxy validation is the exact
`ipaddress.ip_network(item, strict=False)` call its import applies.
`cors_origin` / `trusted_proxies` rejections compare accept/reject only:
Rust reports the bare setting name where Python raises a sentence (the
candidate's M1 convention). Outcomes are compared canonically (floats by
exact bits, JSON payloads by a tagged encoding).

```bash
# Python 3.11.15 from the reference lock; builds the example if needed.
python3.11 -m tools.parity.differential --seed 20261209 --n 4000
python3.11 -m unittest tests.parity.test_differential
```

The CLI defaults to seed `20261209` and 300 inputs per function.
[The differential tests](../../tests/parity/test_differential.py) retain
the original 400 inputs per function and require zero differences on
the larger 4,000-input corpus too. The latter covers 96,000 cases across
24 functions. It previously found two custom endpoint literals for which
the engines rejected the setting at different stages. Both now reject
them during parsing. The generators
bias toward acceptance (exactly-valid origin, URL and selected-cookie
shapes a substantial fraction of the time, plus a single-defect share
that starts from an exactly-valid shape and mutates one aspect: path,
port, mask/prefix, host character, scheme, IPv6 zone, query/fragment
marker, cookie separator, ...), so at this seed every function is
Python-accepted on at least 30% of cases (`hub_origin` 1,226/4,000;
`cors_origin` 2,045/4,000; headers carrying both `session` and
`remember_token` in 2,278 `cwa_selected_cookies` cases). Cookie
payloads include raw duplicate-key JSON for the looked-up keys
(`_user_id`/`user`, with differing values/types and `\uXXXX`-escaped
spellings), and empty/whitespace-only selected-cookie headers still
occur (36 at the pinned seed/N), so one-clause regressions (first-wins
duplicate keys, a clamped proxy prefix, a dropped endpoint path check,
U+001C number trimming, always-reject CORS, a wrong cookie separator)
fail the pinned gate; each was mutation-verified at seed `20261209`,
N=400.
The number classes were fixed in `config::python_float`/`python_int`: bare
`float()`/`int()` strip every `str.strip()` whitespace character except
U+001C..U+001F, and `python_int` now returns the exact canonical decimal
text (4300-digit limit included) instead of saturating at i128. Callers on
the `envconfig` path keep the `str.strip()`-first order (`env_int`/`env_float`
strip before parsing), so separators still trim there; a huge positive
saturates into the fixed-width field after passing the Python minimum
check. The cookie payload classes are fixed too: the candidate parses
cookie payloads with Python `json.loads` acceptance rules instead of
serde_json, and the example encodes them with the Python-accepted spellings
(`NaN`, `Infinity`, exact big ints, surrogate escapes) that serde_json's
`Value` cannot represent, so the comparison covers them faithfully.

CI runs the pinned unittest in the `docker-smoke` job of both workflows,
before the image smokes: neither source job can run it (`reference-parity`
has no cargo, and `rust-candidate`'s Debian Python is 3.11.2, not 3.11.15),
so the job builds the example in the digest-pinned `rust:1.96.1-bookworm`
image and runs `tests.parity.test_differential` in the digest-pinned
`python:3.11.15-slim-bookworm` image with `BT_REQUIRE_DIFFERENTIAL=1` and
`BT_DIFFERENTIAL_BINARY` pointing at the built example, so a missing
binary fails instead of skipping. The test run itself uses `--network
none` on a read-only checkout with the frozen revision materialised on
the host and a venv installed from the frozen lock, so it needs neither
git nor network inside the container. Both images are Debian bookworm,
so the glibc example binary runs in the slim Python image.

| Function | Divergence | Minimal input | Python | Rust | N |
|---|---|---|---|---|---|
| `authority_identity` | Rust rejected a validator-accepted spelling (fixed) | `http://u@host/p` | `http://host:80/p` | `http://host:80/p` | 0 |
| `authority_identity` | Rust accepted malformed bracketed host (fixed) | `http://[1::2::3]/p` | raises | reject | 0 |
| `authority_identity` | Rust accepted NFKC-dangerous netloc (fixed) | `http://℀ost.example/p` | raises | reject | 0 |
| `custom_endpoint` | Non-public IP literal at parse time (fixed) | `https://127.0.0.1:443/v1/chat/completions` | `must resolve only to public addresses` | reject | 0 |

Notes on the classes:

- The number classes are fixed. Bare `float()`/`int()` strip the
  `str.strip()` whitespace set (U+0009..U+000D, U+0020, U+0085, U+00A0,
  U+1680, U+2000..U+200A, U+2028, U+2029, U+202F, U+205F, U+3000) without
  the ASCII separators U+001C..U+001F, and `config::python_float` /
  `python_int` now trim exactly that set. The `envconfig` callers
  (`env_int`/`env_float`) strip with `str.strip()` first in the reference,
  so they keep trimming separators; their huge positives saturate after
  the minimum check (a negative huge still fails by name, as in Python),
  and `python_int` returns exact decimal text so bare callers
  (`parse_positive_int`, `_positive_float`) saturate only when reducing
  to `usize` or comparing a declared length.
- `authority_identity` is fixed. `persistence::authority_identity` is
  now a pure `urlsplit` view over `provider::urlsplit`, like the
  reference: a missing hostname renders empty, an absent or zero port
  takes the scheme default, the host is bracketed again only when it
  contains a `:`, and query, fragment and userinfo never reach the
  output. The earlier stricter helper rejected spellings both
  validators accept (embedded tab/CR/LF, empty `?`/`#` markers, leading
  C0 controls, a space-bearing reader host), so those configurations
  passed startup and failed at login (`BrokerError::Unavailable`;
  `AuthError::Rejected`) instead of producing the reference identity.
  `persistence::tests::authority_identity_composes_with_auth_validation`
  pins every validator-accepted URL in the recorded tables to its
  frozen-reference identity. `provider::urlsplit` now folds hostname
  case only before the first `%`, as CPython 3.11.15 does, so an
  uppercase IPv6 zone keeps its case. At seed `20261209`, N=4000,
  `authority_identity` reports zero mismatches (previously 1,603):
  both-accept spellings (host lowercasing incl. `İ` and final sigma,
  IPv6 zone case, IPv4-mapped spelling, leading-zero/zero/empty ports)
  and both-reject malformed bracketed and NFKC-dangerous hosts (the two
  fixed rows above, still covered by
  `authority_identity_rejects_what_urlsplit_raises`) all match.
- Validation classes are fixed and no longer diverge (zero mismatches
  at N=4000 for `cwa_auth_url`, `reader_auth_url`,
  `public_origin_reader`, `public_origin_server`, `cors_origin`,
  `cors_origins`, `trusted_proxies`, `local_url`,
  `edge_trusted_proxies`, `identity_header`, `identity_header_proxy`,
  `reader_upstream_base` and `hub_origin`): the candidate's `urlsplit`
  view now applies Python 3.11.15 preprocessing (leading C0-control or
  space strip, tab/CR/LF removal anywhere) and the `_checknetloc` NFKC
  rule instead of rejecting tab/CR/LF; bracketed hosts accept vFuture
  names via `check_bracketed_host` in `authority_endpoint` and
  `clean_origin`; `auth::python_ip` accepts (and drops) an IPv6 scope
  id like `ipaddress` (and rejects one containing `/`), so scoped
  trusted-proxy networks and zoned loopback origins match;
  `config::cors_origin` uses the `urlsplit`
  view instead of WHATWG `Url::parse`, so out-of-range dotted quads
  (`999.1.1.1`) and empty query/fragment markers (`https://a.test?`)
  match the reference.
- Both parsers reject custom endpoint IP literals that fail the frozen
  Python public-address check, including scoped IPv6 literals. Startup
  and per-attempt vetting remain in place for hostnames and literals.
- Non-ASCII (IDNA) and zoned hosts sit outside this pure-function
  comparison (custom-endpoint DNS is stubbed here and transport is not
  exercised); the transport follows the reference stack step by step.
  Configuration validation still uses the `urlsplit` view (the vetting
  identity, including per-attempt custom-endpoint DNS vetting and
  pinning), but `Endpoint` also carries the original configured URL and
  the transport derives the wire authority from it exactly as the
  reference does: `requests` `prepare_url` (leading-whitespace strip,
  the non-HTTP early return, first `parse_url`, the IDNA and
  `*`/`.`-label rules, netloc reconstruction with a zero port dropped,
  `requote_uri`), `prepare_headers` (each value checked with
  `requests`' validity rule — empty, or first character not Unicode
  whitespace and no CR/LF anywhere — raising definitive
  `InvalidHeader` between the URL and cookie stages),
  `prepare_cookies` (a stdlib `urlparse` of the
  prepared URL), `Session.send` adapter selection on the prepared
  URL, `_urllib3_request_context` (the stdlib hostname/port of the
  prepared URL) and pool host normalisation of that unbracketed
  hostname. DNS lookups encode the host with CPython's
  stdlib `idna` codec (IDNA2003 nameprep, as `socket.getaddrinfo`
  does), while the DNS node, TLS SNI and `Host` header use the derived
  pool host (urllib3 IDNA2008 strict per label), so `faß.example`
  resolves as `fass.example` but goes on the wire as
  `xn--fa-hia.example`. Spellings `urlsplit` accepts but the wire
  stack rejects — a tab/CR/LF in the host, a bracketed vFuture name
  (`[v1.fe80]`), a non-ASCII label the strict encoder rejects after
  lowering (the Kelvin-sign case), a `*`- or `.`-led host — fail
  definitively as `InvalidURL` before DNS; a leading C0 control (or
  tab/CR/LF in the scheme) skips `requests` preparation and fails
  adapter selection as `InvalidSchema` — definitive, with no
  fallback, as in the reference; a prepared bracketed host the
  stdlib check rejects (embedded-IPv4 range, second-`%` zone) fails
  `prepare_cookies` as a plain `ValueError` (definitive, but
  fallback-eligible); a port the stdlib read rejects on the prepared
  URL is wrapped as `InvalidURL` by the adapter's pool-key
  construction (definitive, no fallback). Accepted header values are
  latin-1 encoded at the `putheader` stage — after the pool stages,
  before DNS or connect — while any wider character fails as a
  fallback-eligible `UnicodeEncodeError` before a socket opens. One
  documented divergence sits at the same stage: header values holding
  bytes hyper cannot represent (C0 controls other than tab, and DEL)
  are refused before connecting as a definitive, non-retryable error
  with no fallback, where the reference sends those bytes verbatim;
  no raw second HTTP client is kept for bytes real API keys never
  contain. A custom
  endpoint with a non-ASCII host is vetted but then fails the
  pinned-host check on both sides ("custom endpoint host differs from
  pinned resolution"), because the reference compares the punycode
  pool host with the raw `urlsplit` hostname. The pool host is the
  normalised stdlib hostname of the prepared URL, so a custom
  `%eth0`-zoned literal (vetted by `is_global` without DNS, as
  `ipaddress` does) requotes to a `%25eth0` pool host that differs
  from the pinned `%eth0` and never connects, while the `%25eth0`
  spelling matches its pin; a bare-`%` zone that survives
  preparation (`[fe80::1%25a]`) fails pool normalisation as
  `InvalidURL`. Zoned hosts follow urllib3's IPv6 and zone-id
  rules: the `Host` header drops the zone as `http.client` does, a
  pinned scoped literal keeps its scope into the connect, and an
  unpinned scoped literal drops it (`item[4][0]` in `deadline_http`),
  so the connect fails as a connection error. An unresolvable
  custom-endpoint hostname reports Python's distinct
  `upstream DNS failed` (or the timeout/capacity variant) instead of
  the non-public-address message; Python raises it as an import-time
  traceback (exit 1) where the candidate exits 78 with the same
  message, as for every other startup configuration failure. The
  encoder tables are generated from the reference interpreter by
  `tools/parity/gen_idna_tables.py` (stringprep and NFKC decompositions
  from Unicode 3.2, `idna` 3.18 data and Unicode 14 properties from
  CPython 3.11.15). A production-composition sweep (every scalar in
  wire and IDNA2003 positions, context forms and 300,000 random hosts;
  Rust fed the original URL, oracle `prepare_url` + `parse_url` + pool
  normalisation) found 657 reachable wire-host mismatches before this
  derivation and none after, on 4,665,353 cases with no IDNA2003
  difference in either state; the only after-state accepts beyond the
  oracle are 545 hosts `urlsplit` already rejects at configuration
  time, which never reach the transport. A stage-order sweep
  (127,638 cases: leading C0/whitespace, tab/CR/LF at every
  position, every BMP scalar in host and zone positions,
  scoped-literal forms, ports; oracle the full live `requests`
  pipeline with the reference deadline adapter over stubbed
  loopback DNS) found 402 error-class or wire mismatches before
  this staging and none after. A header-stage sweep (842 cases:
  every byte 0x00-0xFF in leading, middle and trailing value
  positions, selected non-Latin-1 characters, and stage-failing URL
  combinations; same live oracle) found no error-class or wire
  mismatches apart from the C0/DEL cases above (85 cases, each
  refused pre-connect as a definitive error where the reference
  sends the bytes verbatim or fails later at DNS). The Rust regeneration test
  fails when `BT_REQUIRE_DIFFERENTIAL=1` is set without a reference
  interpreter, but no CI job currently runs it under that flag: the
  `rust-candidate` job lacks the pinned interpreter and the
  differential step runs only the Python unittest, so covering it
  needs a CI change (run the built test binary's table test in the
  pinned-interpreter container with `BT_IDNA_REF_PYTHON` pointing at
  its venv, or run `gen_idna_tables.py --check` there directly).
  One residue remains: rustls cannot send an IP-literal SNI, so a
  scoped HTTPS host goes without SNI where OpenSSL sends
  `fe80::1%eth0` verbatim.
- Cookie payload classes are fixed and no longer diverge: the
  candidate parser accepts exactly what Python `json.loads` accepts
  on the bounded payload (the first run had 318
  `signed_cookie_payload` mismatches for `NaN`/`Infinity` literals,
  `1e400` overflow to `inf`, lone-surrogate escapes, and ints above
  u64, plus 57 `cwa_cookie_user` mismatches where such a payload hid
  a valid user id). The parser also matches Python on duplicate keys
  (last value wins; the generators emit duplicated `_user_id`/`user`
  keys with differing values/types and `\uXXXX`-escaped spellings, the
  only shape that separates last-wins from a first-wins lookup),
  nesting rejection at the recursion boundary
  (990 containers, the differential harness's stack depth; Python's
  own boundary is stack-dependent), the 4300-digit int conversion
  limit, space/tab/LF/CR-only whitespace, and trailing-data
  rejection. BOM-prefixed payloads agree (both reject), as do
  malformed base64 padding, truncated/corrupt zlib streams, and
  non-numeric or out-of-range user ids. At seed `20261209`, N=4000,
  `signed_cookie_payload` and `cwa_cookie_user` each report zero
  mismatches.
- Cookie header classes report zero mismatches at seed `20261209`,
  N=4000 per function (and at a second seed, `424242`, during
  qualification): `simple_cookie`, `reader_cookie_header`,
  `cwa_selected_cookies`, `reader_selected_cookies` and
  `cookie_name_ok` each report zero. The generators cover quoted
  values with backslash and octal escapes (including unterminated
  quotes and trailing junk), `;` and `,` separators, spaces, tabs and
  Unicode whitespace around `=` and `;`, empty values, illegal
  characters in names and values, reserved attribute names in case
  variants (`path`, `expires`, `max-age`, `secure`, ...), `$`-prefixed
  names (`$Version`, `$Path`, ...), duplicate names, the `expires`
  date shape, headers and names at the 8192/16384/128 bounds, and
  non-ASCII (latin-1 and beyond) characters. Three helpers were made
  `pub` for the harness and are now the production paths:
  `cookies::selected_simple_cookies` (used by
  `auth::selected_cookies`), `cookies::selected_cookie_pair` (the
  `("; ", "\0")` rendering shared by `auth` session verification and
  the harness example) and `cookies::ordered_cookie_header`
  (used by `reader_session` credential ordering); their extraction
  changed no behaviour. Scope limits: `reader_selected_cookies`
  covers the CWA ordered list and the Kavita base name only — the
  prior-plugin-cookie pop (a no-op for the selected names under the
  default plugin cookie name) and the Kavita chunk-set validation in
  `_credentials` stay outside this pure selection, and the proxy has
  no separate Rust header parser (its session-cookie name validation
  shares the `cookie_name_ok` predicate; the nginx extraction map
  remains template-qualified in the proxy contract).

Anti-pasting guard: `python3 -m tools.parity.fixture_literals` fails when
production candidate Rust (or a data file under its `src`) contains a recorded
fixture observation (digest, identity, translated text, rendered config or EPUB
member) outside the reviewed allowlist in
`tools/parity/fixture_literals_allowlist.json`. The parity suite runs it on the
real tree. Add a legitimate wire or spec constant to the allowlist with a
justification; never work around the guard. It catches verbatim pastes only.

## API registry

The registry starts from `server.py` and `static/translator.js`; the
existing tests are normative evidence until their assertions have been
extracted. Every row includes its owner and planned qualification lane.

| Surface | Wire/auth/side-effect contract | Reference and qualification |
|---|---|---|
| POST, DELETE /session | Reader-session exchange and renewal/revocation; exact origin, short-lived cookie and scope; no durable proof | M4: `test_reader_session.py`, `test_auth.py`, synthetic CWA/Kavita authorities and existing real proxy gates |
| GET /ping | 200 JSON status, no provider I/O | M1: HTTP corpus + error privacy |
| GET /health, /ready | 200 JSON status/service/version/request ID, no provider I/O | M1: HTTP corpus, startup test |
| GET /health/deep | Authenticated operator, bounded backend status/latency/error envelope; no secret diagnostics | M3/M4: HTTP deep-health corpus, `test_error_privacy.py`, auth and provider budget fixtures |
| GET /provider-policy | Authenticated policy locality/opaque generation, no-store | M3/M4: HTTP policy corpus, `test_api_schema.py`, provider config fixtures |
| GET /stats, /metrics | Authenticated cache stats snapshot/process-local content-free metrics; in browser cookie modes additionally operator proof (`BT_API_TOKEN` or the persisted operator credential) after request authentication, because stats aggregate every tenant; no new Prometheus route | M3/M4: HTTP stats and initial metrics corpus, `test_observability.py`, hardening script |
| POST /translate | JSON text/languages/scope/consent, translated/cached/elapsed/backend/request ID where applicable, empty/self-pair bypass, eligible scoped cache writes | M3: HTTP corpus, translation and hardening scripts, provider budgets, glossary and context fixtures |
| POST /translate/batch | JSON paragraph array and per-index translation/cache/backend/error/retry arrays, counts, timing; preserve partial recovery and group identity | M3: cold/warm/self-pair HTTP corpus, grouped protocol and provider budget fixtures |
| POST /translate/stream | JSON validation before stream, SSE delta/done/error frames, no-cache and no buffering, terminal state/cache eligibility | M3: cold/warm/self-pair SSE HTTP corpus; `test_stream_endpoint.py`, `test_stream_provider.py` for failures, deadlines and recovery |
| GET /export/limits | Authenticated, uncached effective paragraph count, per-paragraph and total characters, title characters and JSON byte limit | `test_epub_export.py` and `http_m4_tests.rs` check matching configured values and HEAD behavior |
| POST /export/epub | JSON paragraphs/title/languages/scope; EPUB ZIP filename/member/order/mimetype, no provider writes; bounded data | M2: HTTP and vector corpora (normalized or fixed identifier), `test_epub_export.py`, compare archive content rather than random ZIP bytes |
| GET, POST, DELETE /glossary | Scoped CRUD with normalized terms, case-fold identity, ordered list, delete missing 404 | M2: HTTP corpus + `test_glossary.py`, SQLite schema and prompt fixtures |
| POST /feedback, GET /feedback/summary | Scoped opaque paragraph identifier/rating upsert, aggregate counts/score | M2: HTTP corpus + `test_feedback.py`, SQLite fixture |
| POST /cache/cleanup | Authenticated operator, integer 1–3650 days, deleted count; private credential handling | M2/M4: HTTP corpus synthetic private database only, `test_cleanup_token.py`, hardening script |
| OPTIONS, framework errors, headers | CORS exact origin, observed admission, JSON errors and stable response/request ID framing, retry information | M1/M4: preflight + unauthorized corpus, auth/CORS/error-privacy/hardening cases |
| /bt-api, /bt-config.json, /bt-static | Proxy owns routing, browser config and versioned static assets | M4/M5: `test_proxy_config.py`, unchanged Chromium, container and stock reader gates |

Retain public status/error semantics including 400 validation, 401
authentication, 403 origin rejection, 404/405 framework errors, 409 stale
policy, 413 limits, 429 admission and retry hints, 503 bounded/unavailable
work, plus provider-specific and stream-terminal cases from existing tests.
Do not infer a generic error mapping when the reference distinguishes them.
Review the negative schemas and precedence inventory before M1. Extract
remaining assertions before implementing the affected candidate surface,
under the milestone assignments below; partial fixtures are not authority
to tighten behavior.

### Request validation and admission precedence inventory

The frozen `server.py` request hooks and route handlers determine the
public response contract. Preserve the distinction between origin policy,
authentication/admission, request admission, and handler validation; the
reference fixtures are not exhaustive. Qualify these shared boundaries at
M1 entry for the token-mode shell and at first use for subsequent modes.
The source order is origin validation, authentication admission,
authentication outcome, API admission, then handler parsing and validation.
The auth rate and in-flight checks remain distinct; public health and other
documented route exemptions retain their exact reference semantics.

| Boundary | Reference evidence and remaining assertion |
|---|---|
| Origin policy and authentication | `reference-admission.json` and auth/CORS ledger cases; preserve rejected origin and missing-proof response contracts and their ordering |
| Authentication admission and authentication result | `reference-admission.json`; distinguish auth rate/in-flight admission responses from authentication failures and unavailable authority |
| Authentication and API admission | Auth rate and authenticated subject-budget ledger cases; preserve the separate scopes and route-specific exemptions |
| Admission and request validation | `reference-validation.json` and hardening ledger; preserve body-limit, malformed input, and field error ordering, including the terminal response when more than one condition applies |
| Validation and policy/translation work | `reference-validation.json`, provider-policy vectors and API schema ledger; preserve schema validation, stale-policy and work-budget distinctions at first use |
| Framework and handler errors | HTTP/validation corpora and error-privacy ledger; preserve the JSON status, request-ID and header contract without leaking diagnostic details |

The M1 shell owns shared parsing and middleware behavior even for routes
whose actual translation, storage or reader-authority implementations occur
later. M1 must not claim complete route-specific or M4 authority parity.

The [validation corpus](../../tests/parity/fixtures/reference-validation.json)
pins ordinary invalid input/size/stale-policy responses from the actual
reference with zero provider calls. The [incomplete stream corpus](../../tests/parity/fixtures/reference-stream-failure.json)
pins the SSE error terminal and an uncached successful retry with row counts.
The [admission corpus](../../tests/parity/fixtures/reference-admission.json)
uses documented lowered numeric settings in disposable processes to pin 429
API/auth admission and 503 queue-timeout results, plus reader-session origin rejection and missing-proof behavior (no live authority). The
[provider failure corpus](../../tests/parity/fixtures/reference-provider-failures.json)
uses ordinary local synthetic failed completions and status responses; the
[offline policy corpus](../../tests/parity/fixtures/reference-provider-policy.json)
records consent-filtered eligibility, Retry-After and streaming error
classification. These are not a client-disconnect, real upstream timeout,
or broad authentication matrix; continue to use the referenced defensive offline/unit/container
cases in their assigned milestones. Do not treat the validation corpus as exhaustive across authentication modes.
For the existing public wire contract, compare the exact present JSON
fields, status and machine error codes; legacy human validation messages
are pinned by default unless an intentional wording-only change is approved.
Python exception class names in offline startup diagnostics are reference
evidence, not a Rust type contract. Do not substitute generic framework
errors for the existing wire shape.

## Runtime and config registry

Reference parsers: `envconfig.py`, `translator.py`, `server.py`,
`auth.py`, `reader_session.py`, `cache.py`, `glossary.py`, `feedback.py`,
`proxy/render_config.py`, `hub_runtime.py`, `btctl_core.py`, and managed
example environments. Inventory all defaults, aliases, accepted and rejected
values, normalized config, and inter-setting constraints in M0. Freeze
remaining parser cases before implementing the affected candidate settings.
The
[fresh-process configuration corpus](../../tests/parity/fixtures/reference-configuration.json)
captures defaults and startup errors for literal numeric readers, local
endpoint aliases/precedence, exact CORS parsing, limits and inter-setting
constraints. The [managed profile corpus](../../tests/parity/fixtures/reference-profiles.json)
captures split CWA aliases, both exact Kavita versions, managed host types,
forwarded profile planning, hub single/dual cases, allocation rules, per-reader
provider/local URL overrides, and browser/process descriptions. The [literal configuration registry](../../tests/parity/fixtures/reference-config-registry.json)
records explicit source references, parser case links and remaining
qualification milestones, including first-required gates and default,
acceptance, rejection, alias, normalization and constraint coverage status.
Case participation is not proof that a setting independently controls the
observed outcome. Operator-only `BTCTL_*` settings remain in the operator
config/recovery qualification lane. This is not proof that every setting
has an exercised positive and negative case; dynamic reader-prefix settings
and shell startup paths retain their source/fixture lanes. Parser-family
distinctions (whitespace, Unicode decimal/integer input) and raw KEY=value
vectors remain separate. Pure plans and rendered process descriptions do
not prove that a physical reader/container works. Keep operator-owned parsers
and gate both implementations.

| Area | Baseline contract to retain | Gate |
|---|---|---|
| Body/admission | 2 MiB body, 8000 characters/paragraph, max 50 batch paragraphs, 512 scope characters; per-client auth 300/min, auth inflight 2, API 300/min by default. Health exemption is specific to route/admission layer. | M1/M3/M4 startup/config and wire fixtures |
| Export | 500 paragraphs, title 200 chars, total 1 Mi characters default | M2 export fixture |
| Translation | batch size 5, 2 concurrent, 60s timeout, 2 upstream inflight, 15s queue wait, 20 attempts, 90s request deadline, 150s stream total, 1 MiB upstream response default | M3 fixed-clock/bounded work and isolated end-to-end fixture |
| Providers | Local OpenAI-compatible with per-attempt LAN vetting (every resolved address must be approved, otherwise the request — including cloud fallback — is blocked); existing named remote OpenAI/Anthropic protocols and custom HTTPS policy, with non-public endpoint IP literals rejected at configuration time in both parsers; exact completion, fallback consent and cache namespace | M3 local HTTP only where reachable; other paths offline Python-derived request/completion vectors (recorded adapter corpus), no production override |
| Storage | TTL 90 days, cap 100000, buffered hit threshold 100 by default; private per-reader database and keys | M2 compatibility and round-trip |
| Runtime | Gunicorn one worker/eight threads per API, worker timeout floor 120s (derived from request deadline where allowed); Nginx and role health/supervision | M5 + M1 resource envelope decision |

## Persistent contracts

- `translations_v2`, schema version 2, cache key `cwa-translate-cache/v2`,
  translation contract `cwa-translate-contract/v3`. Preserve v1 and draft
  handling, strict schema/PK checks, TTL and cap semantics and buffered
  hit flushing. `glossary_v1` and `feedback_v1` retain existing metadata.
  Both engines refuse a database whose `user_version` is newer than the
  supported schema before WAL setup or any migration touches it
  (`cache.py` `_check_schema_version`, `storage.rs`
  `check_schema_version`; `tests/python/test_cache_v2.py` and
  `storage_contract.rs`). Feedback paragraph keys are stored only as
  scoped SHA-256 digests over tenant, book and client key
  (`feedback_storage_key` in both engines, with legacy keys migrated to
  digests at open), never as raw client-supplied text.
- Cache key uses SHA-256 compact UTF-8 JSON, no ASCII escaping, all scope
  dimensions and trimmed languages/text. Translation contract uses sorted
  compact UTF-8 JSON; formatted prompt glossary uses a distinct default
  spacing profile. Operator fingerprint uses sorted compact ASCII JSON.
  Pin input ordering where unsorted. Compare persisted UTC ISO text,
  including omitted fractional part at zero microseconds.
- Python 3.11 Unicode 14.0.0 defines whitespace, full case fold, character
  counts and ordering; do not silently substitute another Unicode release.
  The NFC observation in the text vectors is informational, not a mandate
  to introduce normalization where the Python reference does not apply it.
  The vector corpus covers non-ASCII and non-BMP examples, case expansion,
  combining characters, full whitespace code point set, JSON encodings,
  prompt/contract hashes, cache keys and actual fixed-clock persisted text.
  Additional complete input and rejection corpus remains required.
- Durable subjects: token, forwarded, identified CWA, and reader-session
  identity families; separate CWA session fallback and development-anonymous
  identity. Preserve exact authority normalization and private retained
  tenant/CWA keys vs renewable session key and cleanup credential. The
  initial vectors cover authority canonicalization and opaque token/forwarded
  derivation, reader-session subject derivation and synthetic legacy CWA
  durable subjects. The [identity configuration and key corpus](../../tests/parity/fixtures/reference-identities.json)
  covers offline reader/legacy defaults, validation and temporary session-key
  renewal while retaining tenant identity, key length and private modes. The [data artifact corpus](../../tests/parity/fixtures/reference-data-modes.json) records disposable private root and generated cache/key/cleanup artifact names, modes and link counts; no key/DB bytes are recorded.
  The [M2 foundation corpus](../../tests/parity/fixtures/reference-m2-foundation.json)
  extends pure subject compatibility with an already-validated synthetic
  opaque CWA fallback and development anonymous namespace, exhaustive Unicode
  14 scalar case-fold and whitespace mappings, each cache-key dimension,
  timestamp offsets, metadata text boundaries, retained CWA key and existing
  directory/key-mode observations. It is not a live authentication result.
  Actual re-login and authority probe ordering remain M4; cross-engine data
  round-trip, backup and restore are M2 acceptance requirements, not implied
  by the reference-only entry corpus. Never use raw real proof in a fixture.
- The [M2 storage corpus](../../tests/parity/fixtures/reference-m2-storage.json)
  captures exact column/primary-key/index signatures and deterministic rows
  for ordinary cache hits, metadata upserts, retained legacy/draft layouts,
  rejected incompatible layouts and an SQLite-supported backup. Compare
  schema signatures and row content rather than incidental SQL formatting or
  raw SQLite page bytes. Reference-only backup success is not Rust restore parity.
  The post-reference ADR-009 coexistence clarification is covered separately by
  Python `test_cache_v2.py::test_two_valid_legacy_tables_are_preserved_without_merging_or_serving_rows`
  and Rust `storage_contract.rs::two_valid_legacy_tables_remain_distinct_and_are_never_served_by_v2`.
  Both preserve the two distinct v1 tables and serve only v2 rows; these are
  mirrored ordinary regressions, not a new frozen storage vector.
- The [M2 export corpus](../../tests/parity/fixtures/reference-m2-export.json)
  fixes parsed EPUB member order, compression, exact member content with a
  controlled identifier, language mapping and count/character boundaries.
  Compare the random wire identifier consistently across package and navigation.
- The local candidate requires both `BT_RUNTIME_ENGINE=rust-candidate` and
  `BT_CANDIDATE_STORAGE=isolated-m2`, with an explicitly selected, owned
  canonical 0700 scratch root. Only an empty root or one bearing its private
  candidate marker and recognized SQLite artifacts is accepted; one
  supervisor holds an exclusive root lock. Never point it at a v2 data
  directory. The default M1 candidate remains storage-free. The M2
  repository uses one dedicated SQLite worker per reader with eight total
  active/queued jobs, WAL, a five-second busy timeout and bounded drain,
  flush and checkpoint on orderly shutdown. New numeric safety caps are
  candidate-only and require qualification before production profile support.
  Only token-mode metadata, cleanup and EPUB routes are enabled; actual
  translation and provider integration remain M3 and external authority,
  separate cleanup credentials and actual re-login remain M4.
- Local synthetic cross-engine verification (from the repository root):
  build `cargo build --locked --manifest-path rust-runtime/Cargo.toml --example m2_roundtrip`
  and run `sh scripts/ci-reference-parity.sh --m2-roundtrip rust-runtime/target/debug/examples/m2_roundtrip`.
  With an already installed exact reference lock, add `--installed` before
  `--m2-roundtrip`. The example only opens a fresh marked fixture, retaining
  durable tenant keys, renewing session material after restore, and comparing
  logical database content and integrity when Python reopens both copies.
  For an independent EPUB library read, optionally run
  `python -m tools.parity.m2_roundtrip --binary rust-runtime/target/debug/examples/m2_roundtrip --reader-python /path/to/reader-venv/bin/python`
  using the pinned reference interpreter and a separate test-only EbookLib
  environment. This checks spine, language, title and paragraph order;
  it does not constitute stock-reader UI or container qualification.
- Store fixtures in isolated directories; use SQLite-supported backup or
  quiesced snapshot with WAL correctness. No raw copy of a live database;
  no concurrent writers. Test glossary/feedback ownership and visibility
  before/after upgrade plus restore and expiry.

## Operator and image registry

M4.5 and M6a retain the Python operator's observable behavior; M6b later
ports the operator. Current authoritative code and fixture families:

| Protocol | Frozen structure/operation | Evidence |
|---|---|---|
| Split state | Schemas 1/2/3; exact field sets, schema 1 defaults CWA contract; states installed/adopted/uninstalling/uninstalled/rolled_back | `btctl_core.DeploymentState`, `test_btctl.py`; parser vectors |
| Hub state | Schema 3, topology, readers and resources; exact top-level set | `btctl_hub.HubState`, `test_btctl_hub.py`; parser vector |
| Install attempt | Schema 1, identity, fingerprint, resources, cleanup errors; prepared/starting/cleaned/cleanup-failed | `InstallAttemptStore`, installer tests; parser vector |
| Historical migration | `migration-v214.json`, schema 1; current loader checks object/schema, not exact field set | `btctl_lifecycle.py`, `test_btctl_lifecycle.py`; synthetic loader and serializer vectors; observed fake-Docker shapes; actual recovery tests remain required |
| Topology migration | `topology-migration.json`, schema 1; current loader checks object/schema | `btctl_hub.py`, hub tests; synthetic loader and serializer vectors; observed fake-Docker shapes; actual recovery tests remain required |
| Provider reconfigure | `reconfigure.json`, schema 1 exact root fields plus optional restored_api_id; explicit recovery states | `btctl_reconfigure.py`, reconfigure tests; synthetic loader and serializer vectors; observed fake-Docker shapes; actual recovery tests remain required |
| Mount plan | Protocol v3, filesystem identity, exact snapshot digest, command access and revalidation | ADR-011 context, current `btctl_container.py` and dispatcher/shell tests; synthetic wire serialization |
| Plan/env | Deterministic redacted plan and fingerprint, raw KEY=value artifacts, private modes and operation lock | `btctl_core.py`, `btctl_reconfigure.py`, operator tests; profile matrix vectors |

The [lifecycle record corpus](../../tests/parity/fixtures/reference-lifecycle.json)
records state/attempt/journal readbacks, exact UTF-8 serialized records,
private file/directory modes, byte digests and a synthetic mount-plan v3 wire sample. The [transition-shape corpus](../../tests/parity/fixtures/reference-transition-shapes.json) separately records fields/nullability and non-secret status enums actually written by successful saves in frozen fake-Docker lifecycle tests. It
does not authorize executing a mount plan, prove a valid owned deployment,
simulate a host crash, or certify recovery. Actual lifecycle and recovery
tests remain mandatory; legacy/topology loaders check schema and object,
rather than performing all reconciliation checks at load time.

Inventory the engine-neutral local image ABI from `btctl_docker.DockerCLI`:
`prepare_data_directory`, `prepare_hub_data_directory`,
`remove_hub_data_credentials`, `inspect_hub_data_credentials`,
`verify_hub_data_directory`, `remove_data_credential`,
`prepare_migration_source` (verified legacy image),
`probe_http`, `probe_auth`, `probe_reader_auth`, `probe_image_version`,
`probe_sqlite`, `probe_providers`, and `probe_hub_providers`.
Include `build_image` (immutable revision/labels, archive and build timeout),
`create_container` and `create_hub_container` (exact engine-specific specs)
in M4.5 qualification.
Also preserve image HEALTHCHECK and role selection (api, proxy, all, hub,
auto), version artifact /app/VERSION, runtime helper paths, uid 101:102,
shell/entrypoint overrides and required system utilities for the verified
legacy image. Their call sites in split/hub/lifecycle/reconfigure and the container smoke
scripts must be qualified by target-image version, input/output, exit,
execution identity, resource flags, fixed paths and timeout. No public
network admin endpoint; no replacement that weakens ownership checks.
Test the previous and current image/operator combinations before removing
Python from the runtime. Do not remove operator-owned Python modules.

## Support, milestone gates and unresolved decisions

The [compatibility guide](../reference/compatibility.md) is authoritative:
managed hub and split (Unraid and compose-existing), CWA 4.x exact version
boundaries and legacy 3.1.4 migration, pinned Kavita 0.9.0.2 and 0.9.1.4
distinctions, native/forwarded/OIDC profiles as documented, and certified
digest-pinned combined CA. ARM64 and other hosts are not newly certified.
Preserve legacy state readers and exact current v2.1.4 migration boundaries,
unless a prerequisite upgrade/deprecation policy is explicitly approved.

| Gate | Required before proceeding |
|---|---|
| M0 | Reference harness and core positive/negative, state/journal/config/identity corpora; complete surface/case inventory with fixture sources, verification methods and milestone ownership; baseline cohorts and reference reachability; independent review and approval of ADR and decisions |
| M1 | Locked candidate shell, validation parity, admission/supervision decision, cold build feasibility and distribution fallback |
| M2 | Durable identity, byte encoding and storage/export round-trip including backup/restore |
| M3 | All current provider/translation/stream behaviors and bounded failure; distinguish external vs offline evidence |
| M4 | Full auth/session/proxy matrix; no weakened trust; independent defensive review |
| M4.5 | Reviewed local image ABI, engine-qualified identity and compatible v2 operator/image patch |
| M5 | Python-free runtime inventory and exact roles/smoke/stock host acceptance |
| M6a | Rehearsed cross-revision upgrade/rollback and separate CA digest rollback |
| M7 | All candidate gates, independent reviews and release/maintenance policy before immutable stable promotion |
| M6b | Separately qualified compiled operator |

Release qualification at the current integration tip additionally runs the
shared static-analysis gate (`scripts/check_quality.py`: zero new Ruff or
ShellCheck diagnostics against the reviewed baseline, plus the coverage
gate in `scripts/check_coverage.py`), the mandatory isolated
split-to-hub topology migration and rollback rehearsal
(`scripts/ci-topology-qualification.sh`) for changes touching those
contracts, and the Gunicorn maintenance streaming/shutdown integration
test (`tests/integration/gunicorn_maintenance.py`). Offline and mocked
evidence still does not substitute for the external gates below.

**Pending external evidence (not claimed by this guide):** cold-cache
Docker and OCI builds on a disposable host (the harnesses
`scripts/rust-cold-build-qualify.sh` and `scripts/rust-offline-rebuild.sh`
exist; their per-run output belongs in the pull request or issue, not
here), stock CWA/Kavita acceptance through a real proxy and browser on
Unraid or an equivalent host, live remote providers and public endpoints
including TLS trust behavior, and physical-host timing. Loopback corpora,
container smokes with synthetic providers, and fake-Docker lifecycle
tests prove none of these.

The [accepted M0 decision matrix](../decisions/ADR-022-incremental-rust-runtime.md#m0-decision-matrix)
states the approved supervision/admission, legacy scope, cold-build cohort
and fallback, v2 maintenance and untagged candidate policy.
The candidate toolchain and dependency policy must still be measured in M1.
Do not equate source-only fixture or calibration evidence with container,
physical-host, or actual image parity.

### Staged extraction and residual acceptance gates

The owner approved milestone-owned extraction of the remaining reference
cases rather than requiring every portable fixture in M0. This is a change
in sequencing, not a waiver of behavioral assertions or a declaration of
M0 acceptance. The case ledger, external gate ledger and configuration
registry remain the assignment sources. Existing Python fixture references
are not portable candidate evidence. Do not mark a replacement as covered
until an equivalent observable assertion exists.

- Extract positive/negative input, configuration, error precedence and
  admission cases before implementing the corresponding candidate behavior,
  with the M1 shell cases required at M1 entry. Review shared contracts at
  the first milestone using them, even when a ledger entry names multiple
  milestones or a later qualification lane.
- Complete the persisted subject/authority/key and text/encoding vector
  registry before M2; qualify actual cross-engine round-trip, re-login,
  file hardening, backup and restore in M2 and the associated auth gates.
- Extract the remaining provider/consent and translation cases (including
  grouped recovery, timeouts and disconnects) before their M3 slices;
  complete the defensive auth/session/origin/proxy cases before their M4
  slices. Keep all original assertions and the existing evidence lanes.
- Qualify the exact local image ABI and operator/state/recovery contracts
  at M4.5/M6a; finish shell startup, role and stock-reader/container gates
  at M5. Later qualification never permits an earlier shared interface to
  change without its reference contract.

#### M1 entry checklist

Before candidate shell implementation, extract the shared cases assigned to
M1 in the entry list and config registry. This includes ordinary token-mode
startup/configuration, generic parsing and size bounds, CORS/OPTIONS and
framework errors, request IDs, admission and health/ping/ready contracts.
Qualify shared scope/consent/schema parsing at M1, including the existing
boundary and malformed-input assertions; complete route-specific checks at
their first use. Defer genuine authority-dependent behavior to M4. Record the outstanding
reference admission/saturation, queue and health observations, watchdog,
worker restart and graceful flush behavior. Inventory the frozen Gunicorn
request parsing and drain defaults as part of the shell qualification.
Add an exact-reference CI parity lane by M1 entry (fetch the pinned revision
for `git archive`); existing local evidence is not a CI result. The measured
cold-build qualification and locked candidate dependency set are M1 exit
criteria, not source-only evidence that the spike has already succeeded.

The [M1 shell corpus](../../tests/parity/fixtures/reference-m1-shell.json)
pins the entrypoint's isolated pure port parser and Gunicorn defaults, plus
an ordinary graceful restart of a disposable reference worker with cache
hit flush and reuse, the transport's normal input limits, and worker
replacement under a deliberately shortened local fixture watchdog. It does
not execute the full image entrypoint or qualify physical host timing.
The controlled occupancy observation holds eight ordinary fixture provider
requests until a public health probe is sent, using an explicitly configured
eight-call limit; it is separate from the default-limit calibration and
does not change the production admission policy.
The [offline M1 logic corpus](../../tests/parity/fixtures/reference-m1-logic.json)
records ordinary auth reservation/release, bounded client capacity, response
metrics and sanitized internal-framework error envelopes with a synthetic
test-client fault. These are offline observations, not live authority or
wire fault-injection qualification. The expanded configuration and wire
validation corpora exercise ordinary startup bounds, exact character and
byte limits, token-mode credential rejection, and health/admission behavior.
The candidate compares metadata/OPTIONS admission after the API budget is
used, and `/stats` auth admission after the auth budget is used. Metadata
handlers themselves remain unimplemented, so their permitted candidate
response is explicit 501, not reference metadata parity. The token-mode
reservation contract is exercised offline; a delayed live authority and
its in-flight rejection require the M4 authority qualification.
The parity suite also runs the original M1 unit assertions from the frozen
archive; this preserves their evidence but does not make them portable.
The case ledger's 54 M1 first-use rows identify the actual shared shell
assertions (or why the underlying behavior is inactive in this candidate)
and the remaining qualification for each original assertion. The first-use
assignments remain unchanged; a later-gate note is not an equivalent
assertion for an unimplemented provider, authority, storage or role.
Keep scope distinctions: reader authority, physical root permissions and
actual container roles require their own approved qualification. No claim
of equivalent Rust assertions, full watchdog qualification or remote CI
success follows from local fixture execution.

No physical runtime/image or Rust-engine verification is implied by the
source corpora. The owner accepted the M0 source-only baseline and policy
matrix after independent review and reconciliation. This acceptance does
not satisfy M1 entry gates or qualify the candidate.

### Local Rust candidate workflow

The isolated workspace in [`rust-runtime/`](../../rust-runtime/Cargo.toml)
pins Rust 1.96.1 and its direct dependencies and commits `Cargo.lock`. Its
configuration and HTTP tests consume the frozen Python JSON corpora. The
local source-build lane is independent of the existing v2 build/release
paths. From the checkout root:

```bash
(cd rust-runtime && cargo fmt --all -- --check)
(cd rust-runtime && cargo clippy --locked --workspace --all-targets -- -D warnings)
(cd rust-runtime && cargo test --locked --workspace)
(cd rust-runtime && cargo build --release --locked --workspace)
python3 -m tools.parity.candidate_smoke --binary rust-runtime/target/release/bth-candidate
sh scripts/ci-rust-candidate-smoke.sh
```

The smoke runs only as a non-root user, with disposable scratch roots,
synthetic credentials and separate loopback sockets. It verifies public
health, token-mode denial, per-reader worker restart and orderly shutdown.
It compares six frozen CLI configuration cases on the release executable:
accepted projections without binding, and named startup rejections without
persistent writes or credential diagnostics. A direct router test compares
the existing typed internal-error boundary with the frozen public 500
envelope; it does not inject a runtime panic or reproduce a wire fault.
Separate readers also exercise independently configured exact origins and
API rate budgets; permitted work still returns the explicit M1 501 response.
The optional lifecycle checks exercise owned worker abnormal exit, bind
failure, rapid restart exhaustion, parent loss and the actual minimum
120-second heartbeat watchdog (no shortened candidate runtime override).
The CI wrapper executes the complete lifecycle lane, dropping root to
UID/GID 101:102 when necessary, and fails if the required tools are absent.
For manual local experimentation, use the candidate binary with an explicit
`serve` command, `BT_RUNTIME_ENGINE=rust-candidate`, `BT_CANDIDATE_PORT`
(an unused non-production unprivileged port), `BT_CANDIDATE_DATA_ROOT`
(a private, empty, canonical scratch directory with mode 0700), and a
synthetic `BT_API_TOKEN`. The candidate refuses root, non-token authorities,
proxy trust and production storage/provider settings. `validate-config`
checks the opt-in launch settings without listening or exposing the token.
Do not point it at a deployed root or use real credentials.

The shell's version is deliberately `rust-candidate-0.1.0`, not a v2 release
identifier. At the M1 milestone this storage-free shell answered valid
translation/provider/storage requests with explicit 501 responses
(`candidate_not_implemented`); that is a historical M1 limitation, not the
current candidate default. A healthy/ready candidate means only that its
local shell is serving. The 501 default now applies only without the M2
storage, M3 translation and M4 auth opt-ins or the M5 production engine,
which serve those routes as described in their sections below.
The M1 parser covers shared token-mode settings, not the whole
v2 provider/authority environment. Candidate-only safety bounds and body
read timeout are not accepted v2 policy changes. The frozen ordinary
transport line/header bounds and sequential keepalive observation are checked
on the real listener; the two frozen invalid-text Unicode diagnostics are
matched without accepting invalid strings. Raw HTTP framing/parser differences,
remaining precedence cases, proxy/authority
parity, metrics/translation/storage behavior, and physical watchdog timing
qualification remain gated. The local supervisor owns a single worker,
reader-local restart, heartbeat and bounded drain; actual code panic/cache
flush and container role behavior are separate qualification gates.

The separate [candidate Dockerfile](../../Dockerfile.candidate) pins builder
and runtime images and requires an immutable source revision build argument.
It is not a managed operator target and does not publish an image. The
candidate CI lane pins the Rust builder and checks the source workspace;
local execution does not prove the remote runner works. Test-only archive
builds, crate/OS input retention, aggregate resource-capped cold builds and
stock-host measurements require separate qualification and authorization.
Retain the digest-pinned linux/amd64 builder and runtime OCI inputs and the
versioned, checksummed Cargo vendor bundle outside the v2 build archive.
For an offline compiler reconstruction, verify the OCI index, selected
manifest and all layer/config digests; use an isolated, network-disabled
environment with the compiler and Cargo binaries from that retained builder
and an empty Cargo home plus the vendor source configuration. The Rustup
lint-component bootstrap and complete installer/image rebuild remain separate
from that compiler reconstruction.
Use an exact-SHA source archive with the explicit candidate Dockerfile and
an isolated BuildKit cache; export an OCI artifact rather than loading or
publishing an application image. Measure the archive and build time, actual
cgroup CPU/RAM limits and peak use, Docker storage (including Unraid's
vDisk), and artifact identity. Never use the shared production builder
cache as proof of a cold source build or remove unrelated resources.

### Retaining cold-build inputs

[`scripts/rust-offline-rebuild.sh`](../../scripts/rust-offline-rebuild.sh)
covers the Linux amd64 Rust, Python and btctl operator targets. Use an
approved disposable host with Git, Python 3.11, GNU tar, Docker and Buildx.
The capture host needs the package registries. Its initial package resolution
can still fail if a pin has already disappeared. Prepare a new bundle while
the pins are available, before approving each exact release revision.

1. Check out the exact reviewed commit. Set `BTH_RETAINED_DIR` to an unused
   absolute directory outside the checkout. Set `BTH_BUILDKIT_IMAGE` to the
   approved BuildKit repository and full `@sha256` digest. Run
   `bash scripts/rust-offline-rebuild.sh prepare` on the capture host.
   This pulls BuildKit, exports its saved image, saves all three base layouts,
   fetches each recursive Alpine package group including the dispatcher
   fixture, downloads locked binary wheels in the pinned Python image,
   and vendors the locked crates. Only this mode runs the online reference
   builds. Failed or partial captures require a new directory.
2. Require a successful comparison and independent review of the capture
   log, source revision, image references, `inventory.json` and reference
   hashes. Retain the complete directory in approved immutable storage.
   Record the successful run's `sha256sums_sha256` and BuildKit pin
   separately in the release evidence. A hash copied from an untrusted
   bundle cannot establish provenance. Keep previous bundles for every
   supported rollback revision.
3. On an independent host, mount the approved bundle read-only. Set the
   same image pin, the local bundle directory and
   `BTH_RETAINED_SHA256SUMS_SHA256` from the external record.
   Run `bash scripts/rust-offline-rebuild.sh verify`. Verification uses
   no daemon. It binds the file set, sizes, digests, lockfiles, recipes,
   platform and base layouts to this commit. Any contract change requires
   a fresh capture. Bundles from the old Rust-only format are incompatible.
4. Only after verification, provision the saved `buildkit.tar` in the
   isolated daemon and check its ID against `buildkit.id`. Disconnect
   the host from external networks, including the daemon's registry access.
   Run `bash scripts/rust-offline-rebuild.sh rebuild-offline`.
   Every build gets a fresh network-disabled builder and uncached build
   steps. Compare the two offline outputs against each other and the
   retained online reference. Keep the emitted evidence directory separate
   from the input store. Attach results to the release review.

The [comparison targets](../../scripts/retained_inputs.py) include all four
Rust executables and selected Python, JavaScript, Git, Docker and nginx files.
Matching these files does not establish whole-image reproducibility.
Image inventory, security scans and runtime smoke tests remain separate gates.
Synthetic tests in [test_retained_inputs.py](../../tests/python/test_retained_inputs.py)
exercise the orchestration without using Docker.

### M3 provider and translation candidate

M3 additionally requires `BT_CANDIDATE_TRANSLATION=isolated-m3` on top of
the isolated M2 storage opt-in. Only then does the candidate accept the v2
`LLM_*` provider variables, the local-URL aliases and the translator `BT_*`
settings, and serve `/translate`, `/translate/batch`, `/translate/stream`,
`/provider-policy`, `/health/deep`, `/stats` and `/metrics`; otherwise those
routes keep the M1 501 response. The runtime accepts every reference
provider, including remote API keys and public custom HTTPS endpoints, using
rustls with the bundled webpki root set.

- The [M3 scenario corpus](../../tests/parity/fixtures/reference-m3-scenarios.json)
  drives both engines against one scripted loopback provider with synthetic
  keys. It compares normalized responses, SSE frames, byte-exact provider
  request bodies (opaque segment IDs numbered), cache rows and metric deltas
  across retry/fallback, rate limiting, consent, streaming failure, grouped
  envelopes and recovery, budgets, admission and deep health. The immediate
  EOF-after-content scenario checks the in-band interruption, no persisted
  row, and successful uncached retry. A content-bearing stop chunk must
  persist the whole translation and serve it on the next request without
  contacting the provider. The group glossary case includes a term found
  only in a neighboring paragraph; cleanup uses a synthetically aged row
  to verify immediate statistics refresh and retention of the fresh row.
  Every metric is
  exact except the wall-clock latency histogram: its total must match, and a
  request may land in a slower bucket than recorded (runner load) but never a
  faster one, and never past 5 s unless recorded there. Re-observe the
  reference with `python -m tools.parity.m3_scenarios --check` (included in
  `scripts/ci-reference-parity.sh`) and replay the candidate with
  `python3 -m tools.parity.m3_scenarios --candidate rust-runtime/target/release/bth-candidate`
  (CI runs the replay through `scripts/ci-rust-candidate-smoke.sh`, which
  drops root because the candidate refuses to serve as root).
  The candidate uses [model-bound cache keys](../../tests/parity/fixtures/model-bound-m3-keys.json)
  from the corrected Python maintenance implementation at `c689fdf`. The
  original reference and its checks stay unchanged. Each synthetic old key maps
  to a new key and the actual producing model. Five fallback rows change
  attribution. Provider identity includes the model digest. All other columns,
  public responses, provider calls and metrics retain the comparisons above.
  Old ambiguous rows stay on disk and miss until replaced or aged out.
  To reproduce this delta, run
  `python3.11 -m tools.parity.m3_scenarios --record-model-keys /path/to/trusted-python-checkout`
  with the pinned Python dependencies and compare stdout to the key fixture.
- The candidate also checks metadata request media type before the body
  limit (except cleanup, which reads the raw body first), invalidates the
  statistics snapshot after successful glossary mutations, and preserves
  the corresponding GET representation length on HEAD responses. Strict
  JSON parsing remains intentional: non-finite values and unpaired
  surrogate escapes are not accepted merely because an unchecked Python
  field might have been ignored. Invalid locality policy types return 400
  rather than copying the reference's internal error on malformed input.
- `rust-runtime/crates/candidate/tests/provider_contract.rs` checks the 20
  offline adapter vectors and the frozen consent, Retry-After and HTTP status
  classification policy.
- Adaptations that still need qualification: no post-quantum key exchange
  (ring provider); webpki roots versus certifi CA-set equivalence; no
  `Accept-Encoding` and a candidate User-Agent; provider requests still
  use a fresh socket each — the [connection reuse qualification](#provider-connection-reuse-qualification)
  measured a reused-socket advantage too small and too synthetic to
  justify pooling, so fresh sockets stay;
  non-finite or out-of-range provider JSON numbers and URLs containing tab,
  CR or LF are rejected rather than accepted or stripped; the global-address
  table follows Python 3.11.15; singleflight metrics are constant zero
  because public routes always carry a work budget; on a fatal batch error
  in-flight group tasks are detached, and a client disconnect aborts the
  provider read sooner; IP-literal provider hosts connect without taking one
  of the eight provider resolver slots (the reference still passes them
  through bounded `getaddrinfo`, so they differ only under resolver
  saturation); scoped IPv6 literals are the exception and go through
  bounded resolution as in the reference.
- One absolute deadline bounds each request end to end: SSE delivery,
  provider reads and storage operations share the validated request and
  stream deadlines, so a stalled consumer, a disconnect, or deadline
  expiry releases handler and provider capacity deterministically
  (`m3_http_behavior_tests.rs`, `tests/integration/gunicorn_maintenance.py`
  for the Python engine's Gunicorn 27 streaming and shutdown behavior).
- Logging now mirrors the reference shapes. `diag::log_request` emits one
  `req=<id> method=<m> path=<p> status=<n> elapsed=<ms>ms` line per request
  and `diag::log_provider_call` emits
  `provider=<p> status=<n> error_type=<t>` for failed provider attempts
  (budget exceeded, TLS failure, HTTP status, invalid response) in
  `translate.rs`, alongside the two reference startup provider warnings
  and sanitized worker/child exit lines. Sanitization is stricter than
  the Python originals: query strings never reach a log line, control
  characters and CR/LF are neutralized so a crafted value cannot forge a
  log line, and fields are truncated (path 128 characters, tokens 64).
  Residues: the provider retry-attempt counter is omitted because the
  contracted signature carries no attempt parameters, and lines go to
  stderr without the reference timestamp/level prefix.
- Fault handling splits expected errors from faults. Ordinary handler
  and translation failures return the sanitized public envelopes
  (`internal_error`, `translation_failed`) exactly as the reference does.
  Both build profiles still use `panic = "abort"`, so an unexpected panic
  ends the worker and the supervisor restarts it instead of producing a
  sanitized 500 for that request; panic-freedom of the serving paths is
  the remaining qualification item, with operator log format differences
  above.
- All provider evidence is offline and synthetic. Live remote providers,
  public custom endpoints and TLS trust behavior are external gates and are
  not implied by the loopback corpus.

### M4 authentication, session and proxy-trust candidate

M4 requires `BT_CANDIDATE_AUTH=isolated-m4` on top of the isolated M2
storage opt-in. Only then does the candidate accept the reference
`BT_AUTH_MODE` values (`token`, `cwa_session`, `reader_session` for CWA and
Kavita, `forwarded`, `disabled`), the `BT_CWA_*`, `BT_READER_*`,
`BT_SESSION_*` and forwarded-identity settings, `BT_PUBLIC_ORIGIN`, and the
proxy-trust settings (`BT_TRUST_PROXY`, `BT_TRUSTED_PROXIES`,
`BT_TRUSTED_PROXY_HOST`, `BT_IDENTITY_TRUSTED_PROXIES`). It also serves the
reader-session `/session` exchange. Without the opt-in, only token mode is
accepted, with the M1 messages, and proxy trust stays rejected; the token
header is read as Gunicorn presents it (repeated fields joined) and the
shared authority settings are validated as the reference does. `DB_PATH`,
`BT_CACHE_DIR`, `BT_DATA_DIR`, `BT_STATE_DIR` and `BT_SESSION_KEY_PATH`
stay rejected. The CWA tenant key, the reader-session keys and the persisted
cleanup/operator credential live in the private candidate data root.

The request hook order follows the reference:

1. exact-`Origin` CSRF check for unsafe methods in browser modes;
2. authentication admission keyed by the trusted client address;
3. the CWA binding and authentication;
4. the authenticated rate key;
5. API admission;
6. credentialed CORS only in the two cookie modes.

`/cache/cleanup` and `/health/deep` use `BT_API_TOKEN`, or else one persisted
token created under an exclusive file lock. In browser cookie modes the
same operator credential also gates the shared `/stats` and `/metrics`
telemetry (`_require_operator` in `server.py`, `operator_credential` in
`http.rs`; `tests/python/test_observability.py`), so one tenant cannot
read aggregate activity belonging to others. Browser-mode translation
requests without a provider-policy binding are stale (409).

- The [M4 vector corpus](../../tests/parity/fixtures/reference-m4-vectors.json)
  records the frozen Python 3.11 `SimpleCookie` selection, the reader-session
  cookie parser and the unverified CWA cookie payload decoder over
  generated synthetic inputs. `rust-runtime/crates/candidate/tests/auth_contract.rs`
  replays it; `python -m tools.parity.m4_vectors --check` re-observes the
  reference.
- The [M4 scenario corpus](../../tests/parity/fixtures/reference-m4-scenarios.json)
  drives both engines against one scripted loopback authority with seeded
  synthetic keys and source-bound loopback clients. It compares statuses,
  bodies, selected headers, Set-Cookie shape, every authority probe's Host
  and forwarded headers (each field value, in arrival order for sequential
  steps), cache tenant hashes and admission outcomes. Coverage:
  - token and disabled modes;
  - forwarded identity, with exact peers and custom headers;
  - CWA stable tenants, probe selection, authority failures, cache and proxy
    binding;
  - the reader-session CWA lifecycle and Kavita credentials;
  - trusted-network, legacy and host-alias proxy trust;
  - authentication in-flight admission.

  The authority listens on fixed port 47391 because subjects include the
  authority URL. Re-observe the reference with
  `python -m tools.parity.m4_scenarios --check`, and replay the candidate with
  `python3 -m tools.parity.m4_scenarios --candidate rust-runtime/target/release/bth-candidate`.
  Both run in the CI scripts.
- Documented adaptations:
  - reader-session keys are created only after the configuration validates;
  - authority URLs containing tab, CR or LF, non-ASCII or whitespace hosts,
    or bracketed non-IPv6 hosts are rejected;
  - non-finite numbers, numbers beyond the f64 range, excessive nesting and
    lone surrogates in authority or cookie JSON are rejected;
  - IPv6 zone IDs in `BT_TRUSTED_PROXIES` and `BT_IDENTITY_TRUSTED_PROXIES`,
    and scope-ID and IPvFuture bracketed hosts in `BT_PUBLIC_ORIGIN` and the
    reader or CWA authority URL, are rejected at startup; a leading tab or
    trailing newline on the reader authority URL gets a different startup
    message;
  - a failed directory fsync after writing a new key fails startup closed
    instead of being ignored;
  - authority probes send no `Accept-Encoding` and no keep-alive, and an
    authority body with any content coding other than identity is
    unavailable instead of being decoded;
  - hyper drops `Content-Length` when `Transfer-Encoding` is present, so a
    chunked authority response is bounded by the size limit and deadline
    but its contradictory declared length is not checked, and inbound
    framing (including for `/session`) remains the gated M1 parser
    difference;
  - IP-literal authorities skip the resolver slots;
  - candidate-root key and credential files are owner-only (0600); the
    reference's operator-group mode is not supported.
- Physical proxy, browser, reader-plugin and Unraid acceptance stay external
  gates. The loopback corpora prove neither a deployed proxy topology nor a
  real CWA or Kavita authority.

### M4 proxy renderer candidate

`bth_candidate::proxy_config` and the `bth-proxy-config` binary are a
byte-exact port of `proxy/render_config.py` with `edge_trust.py` and
`header_contract.py`. The binary has the reference CLI contract (usage exit
64, `[proxy-config] ERROR:` exit 78, generic write-failure detail, warnings on
stderr) and is independent of the candidate runtime: it does not parse
`CandidateConfig`, does not refuse root and reads the process environment as
Python's `os.environ` does (UTF-8 with `surrogateescape`). The library never
reads the environment; it takes an environment map and the paths of
`/etc/resolv.conf`, `/etc/hosts` and `/proc/net/route`.

- [`reference-m4-proxy.json`](../../tests/parity/fixtures/reference-m4-proxy.json)
  holds synthetic cases observed from the frozen reference `main()`
  (environment, optional system files, template variant, pre-existing
  outputs): exit status, exact stderr and every output file with its bytes and
  mode. `python -m tools.parity.m4_proxy --check` re-observes the reference
  (included in `scripts/ci-reference-parity.sh`) and also requires every test
  in `tests/python/test_proxy_config.py` to be named by a case.
  The reference binds the resolver and hosts paths as keyword defaults, so the
  harness patches `_reader_upstream_routing.__kwdefaults__` as well as the
  module constants.
- `rust-runtime/crates/candidate/tests/proxy_contract.rs` replays every case
  through the library entry point with the fixture system files in a
  temporary directory, and the cases flagged `binary` through
  `CARGO_BIN_EXE_bth-proxy-config`, plus CLI, environment-decoding and
  Python-semantics tests.
- `python3 -m tools.parity.m4_proxy --candidate rust-runtime/target/release/bth-proxy-config`
  (run by `scripts/ci-rust-candidate-smoke.sh`) replays only the `binary`
  cases: those whose reference result is identical with the case's own system
  files, with none and with a probe set, so they cannot depend on the host's
  files. The binary has no override for the fixed system paths; cases that
  render a hostname upstream or exercise the default-gateway warning run only
  in the library test. A case where the reference itself crashes (a template
  that is not UTF-8, or an integer string over Python's 4300-digit limit)
  compares the exit status 1 only.
- Local replay assumes the host's default gateway is not 172.25.0.1.
- Like the reference, an IPv6 upstream scope ID is rendered verbatim, so it
  can carry nginx metacharacters (an operator-supplied value; whitespace is
  still refused). Physical proxy acceptance must not rely on scope IDs.

### M4.5 admin image ABI

[ADR-023](../decisions/ADR-023-runtime-admin-image-abi.md) defines the
contract: `/app/bt-admin 1 <operation>`, the `io.book-translator.engine` and
`io.book-translator.admin-abi` image labels, and `DockerCLI` path selection.
The v2 image ships `bt_admin.py` as `/app/bt-admin`. The candidate's
`bt-admin` binary implements the filesystem operations, `image-version` and
the HTTP and SQLite probes. The provider probes waited for the M5 runtime
and hub; M5 closed that gap, so `Dockerfile.rust` now carries
`io.book-translator.admin-abi="1"` and `production_contract.rs` covers both
probes.

- [`reference-m45-admin.json`](../../tests/parity/fixtures/reference-m45-admin.json)
  holds synthetic cases observed from the frozen operator's in-image commands.
  - **Capture:** the extractor captures each frozen `DockerCLI` method's exact
    argv with `subprocess.run` patched.
  - **Execution:** it runs the argv locally under the container identity:
    `--user`, or the image's default 101:102.
  - **Recorded per case:** exit status, stdout and the resulting tree (type,
    mode, owner, link count, size, symlink target).
  - **Rewritten paths:** only the fixed container paths are rewritten to the
    case directory: the `/data` bind and `/app/VERSION`.
  - **Not emulated:** Docker's sandbox flags (read-only root, no network,
    dropped capabilities); the identities are reproduced.
  - **Reference run:** `python -m tools.parity.m45_admin --check` re-observes
    the reference, and `--candidate bt_admin.py --interpreter PY` replays the
    v2 implementation. Both run in `scripts/ci-reference-parity.sh`.
  - **Candidate run:** `--candidate rust-runtime/target/release/bt-admin`
    replays the candidate in `scripts/ci-rust-candidate-smoke.sh`.
- Replay requires:
  - the same stdout and tree;
  - the same exit status where the reference exits 0, 2 or 3;
  - the same stderr class (empty or diagnostic) for HTTP probes with those
    exact exit statuses, not the content of diagnostics;
  - a non-zero status where the reference fails incidentally (shell `test`
    exit 1 or an uncaught exception).
- **Privilege:** every mode switches between root and 101:102, so it needs
  root or `unshare --map-auto --map-root-user`. The scripts add the namespace
  automatically when not run as root.
- **Interpreter access:** uid 101 must be able to execute the reference
  interpreter. Locally, a uv-managed interpreter under a private home
  directory needs a world-readable copy, for example under `/tmp`.
- **Also in the corpus:**
  - symlinks that point outside the bind at a sentinel. The sentinel looks
    like a valid key, and its state is recorded;
  - HTTP bodies cut short by a clean close and by a reset, and complete
    HTTP/1.1 chunked HTML responses.
- **Not covered by the corpus:**
  - **`-xdev` boundary:** the mount-point boundary needs a mount namespace.
    The Rust contract test covers it on a tmpfs when one can be mounted.
  - **stderr:** classification is limited to HTTP probes; diagnostic text
    and incidental filesystem failures are not compared.
  - **Real versus effective UID:** `setpriv` sets them together, so the
    corpus cannot tell them apart.
  - **Protocol variants:** no HTTPS or general informational-response
    parity. A separate candidate contract covers 103 Early Hints followed
    by a normal HTML 200. The frozen Python HTTP stack exposes 103 to the
    CWA reader probe (exit 3), whereas Rust uses the final 200 (exit 0).
    The owner approved retaining the Rust final-response behavior as a
    deliberate compatibility adaptation in
    [ADR-023](../decisions/ADR-023-runtime-admin-image-abi.md#5-rust-implementation-and-qualification).
    This exception is tested by
    `http_probes_classify_final_response_after_early_hints` and is not counted
    as strict parity or general informational-response/HTTPS qualification.
  - **Provider probes:** the two provider-probe operations.
  - **Docker's own sandbox:** `scripts/admin-abi-smoke.sh` covers it in the
    `docker-smoke` job.
    - It runs both the frozen argv and ABI 1 against the built image.
    - It crosses their results: one path prepares a split or hub tree and
      the other verifies it or removes its keys, then the reverse.
    - It probes a running API container.
- **Stricter than the reference:**
  - `prepare-data` fails on a chown or chmod error, where the reference
    `find -exec` ignored it;
  - the reference shell checks only the root's final mode and ownership.
- **Adaptations in the Rust `bt-admin`:**
  - **Proxy variables:** the HTTP probes ignore ambient proxy variables,
    which Python's `urllib` honours. Managed runtime containers set none.
  - **CA roots:** the probes trust the webpki roots rather than the system
    store.
  - **URL schemes:** they accept only `http://` and `https://`.
  - **Damaged SQLite databases:** a database with a damaged B-tree page may
    exit 2 or 3 depending on the SQLite build. Python links the image's
    system library; the candidate uses rusqlite's bundled build. Both fail
    closed, so the corpus leaves page-level corruption out.

### M5 Python-free runtime image

[ADR-024](../decisions/ADR-024-python-free-runtime-image.md) defines a
test-only `Dockerfile.rust` image. Its labels are `engine=rust` and
`admin-abi=1`. The v2 operator refuses it outside a recorded engine switch
(M6a below), and no installer, release or Community Applications job builds
it.

- **Production engine:** `BT_RUNTIME_ENGINE=rust` accepts the reference
  environment, ports and single data directory. It keeps every M2-M4 rule
  and writes no marker. The isolated `rust-candidate` mode keeps every gate.
  `rust-runtime/crates/candidate/tests/production_contract.rs` covers:
  - the layout, flag and port rules;
  - `init-storage` file modes;
  - a served API on the reference layout;
  - `check-networks`, `healthcheck`, both provider probes and
    `serve --timeout`.
- **Entrypoint:** `docker-entrypoint.rust.sh` is derived mechanically from
  the v2 entrypoint by `tests/python/test_rust_entrypoint.py`.
- **Network lists:**
  - [`reference-m5-networks.json`](../../tests/parity/fixtures/reference-m5-networks.json)
    records the frozen entrypoint's `python3 -c` network-list check over
    synthetic values (`python -m tools.parity.m5_networks --check`).
  - `check-networks` must give the same exit status for every value.
  - The reference accepts IPv6 scope IDs, and so does `check-networks`. The
    candidate's trust parser then refuses such a list at startup, which is
    stricter than the reference.
- **Image inventory:** in the `docker-smoke` job,
  `scripts/rust-image-inventory.sh` requires the image to hold no Python
  artifacts and only an allowlisted `/app` tree. The role, Community
  Applications, hub and bt-admin smokes then run against the Rust image,
  with the v2 image hosting their Python fixtures. `edge-trust-smoke.sh` and
  `proxy_transport_smoke.py` stay v2-only: they run the v2 API and renderer
  inside one Python process. The nginx package is the same, and the M4 proxy
  corpus covers the rendered configuration.
- **Adaptations:**
  - **Data layout:** split `DB_PATH`, `BT_CACHE_DIR` or
    `BT_SESSION_KEY_PATH` spellings are refused.
  - **Data roots:** roots that are not private are refused unless
    `BT_CACHE_HARDEN_EXISTING_DIR` is true, which is the image default.
  - **Cache flags:** cache-flag spellings that the reference reads two ways
    are refused.
  - **Safety envelope:** the candidate's numeric safety envelope stays.
  - **Healthchecks:** they do not follow redirects.
  - **Provider probe:** it vets custom endpoints before probing.
  - **Packages:** the image carries newer pinned CA-bundle and tzdata
    packages than the v2 Python base layer.
- **Supervision:**
  - The default 90-second request deadline gives 180 seconds for HTTP
    drain, 30 seconds for SQLite shutdown and 10 seconds for worker exit.
    A forced kill has a further 10 seconds for reaping. The hub and
    combined supervisors allow 240 seconds and managed Docker stops
    allow 270 seconds. Both engines derive the watchdog from the ceiling
    of the request deadline plus 30 seconds, with a 120-second floor.
    The sample Compose files use a fixed 300 seconds. Increase the sample
    stop periods when raising the deadline beyond 120 seconds.
  - During shutdown a slow client can lose its final event after the
    stream deadline. An accepted database operation still finishes in
    the storage worker. The production contract test sends SIGTERM
    mid-stream and checks SQLite integrity and the cache after restart.
  - A stalled worker gets SIGKILL.
  - After three rapid worker failures, the supervisor stops with exit 78
    instead of respawning.
  - Both choices are owner decisions in ADR-024.

### M6a rehearsed engine switch

[ADR-025](../decisions/ADR-025-rehearsed-engine-switch.md) adds
`btctl switch-engine --engine rust|python` and `btctl rollback-engine`.
`--engine rust` also needs `--accept-candidate-engine`. Install and adopt
stay Python-only. Doctor, uninstall and reconfigure follow the engine the
journal records for the checkout's revision.

- **Journal:** `<BT_BACKUP_DIR>/engine-switch/<install name>/journal.json`
  records the prior and target images (by ID), the prior state and
  artifacts, and each snapshot's manifests. The state directory keeps only
  entries the v2.5.3 operator allows.
- Build and verify the target while the prior runtime serves readers; a
  failed build or verification leaves the original runtime running and
  changes nothing. Recheck both image tags, ownership, state and
  artifacts before stopping.
  Take a private snapshot, check its databases, activate the prepared
  image by ID and verify health and ownership. If activation fails after
  removal, recreate the recorded prior runtime by image ID from its saved
  artifacts. Both activation documents stay private to that attempt.
- **Rollback:** keeps data written after the switch when the data root has
  no unknown entries, the key files keep their bytes, modes and owners, and
  every database passes integrity, `user_version` 2 and the table check.
  Otherwise it stops before changing anything and offers
  `--restore-snapshot`. It never rebuilds the prior image.
- **Tests:** `tests/python/test_btctl_engine.py` covers split compose, split
  Unraid and hub transactions, failure restarts, retention refusals, the
  snapshot restore for both topologies, retry after a prior-runtime health
  failure, the journal-backed policy and the CLI gates.
  The split and hub retention tests preserve both legacy v1 table names and
  their distinct rows; the hub regression checks the journal's recorded
  tables and the schema and content in each reader before and after rollback.
  These operator tests, `test_engine_smoke_tools.py` and later hub lifecycle
  additions are post-reference evidence under ADR-025, deliberately absent
  from the frozen case ledger. They do not substitute for a real-container
  or released-v1 rollback rehearsal.
- Hub uninstall retry coverage models an interruption during per-reader key
  removal and another before the final state write, then checks both
  readers' retained database rows and tenant keys after a successful retry.
- **Smokes:** in the `docker-smoke` job:
  - `scripts/engine-switch-smoke.sh` (split) and
    `scripts/hub-engine-switch-smoke.sh` (hub) install `v2.5.3` with that
    revision's operator, switch to Rust, roll back, check the v2.5.3 doctor,
    switch forward again and inject a health failure. Both rehearsals also
    require the candidate's deep doctor to report a successful provider
    check while running Rust. The hub rehearsal
    writes and verifies synthetic translation, glossary and feedback data
    independently through each reader's normal session flow and confirms
    snapshot restoration discards the post-switch writes in both readers;
  - `scripts/ca-digest-rollback-smoke.sh` moves one Community Applications
    volume through v2 → Rust → v2 → Rust by image ID.
- **Gate rows:** the pinned operator gates (`btctl-lifecycle-smoke.sh`,
  `btctl-bootstrap-smoke.sh`, `hub-btctl-lifecycle-smoke.sh`, and the
  Community Applications digest-rollback note on `ca-container-smoke.sh`)
  stay retained on the v2 operator. The smokes above add the cross-revision
  evidence. The ordinary hub lifecycle smoke uses an isolated synthetic
  provider and writes, reauthenticates and verifies cache, glossary and
  feedback independently for both readers before uninstall and after
  reinstall; the successful retry and snapshot-restoring paths are also
  covered by mocked lifecycle tests. The bootstrap gate stays M6b for the `switch-engine` command
  only, because the containerized fallback refuses `switch-engine`; fresh-install and lifecycle
  bootstrap coverage is an M7 gate.

### Python vs Rust local measurements

[`tools/parity/compare_engines.py`](../../tools/parity/compare_engines.py)
measures the frozen Python reference and the Rust candidate side by side,
Docker-free, on loopback only. Both engines launch exactly as the M3 parity
scenarios launch them (reference: Gunicorn, one worker and eight threads,
from the archived `ddcaa33` tree; candidate: `bth-candidate serve` with the
isolated-m2/isolated-m3 opt-ins) against the same scripted echo provider with
a fixed 20 ms per-call delay. `BT_MAX_CONCURRENT` and
`BT_MAX_UPSTREAM_INFLIGHT` are raised to 32 on both sides (default 2) so the
upstream gate does not mask engine behaviour; everything else stays at its
default. Each repeat is a fresh engine process: cold start to ready, idle and
sampled-peak RSS from `/proc` (master plus children), and `p50`/`p95`/`p99`
latency plus wall-clock throughput for `POST /translate/batch` (4 paragraphs)
at concurrency 1, 8 and 32, for cache misses (unique paragraphs, verified by
provider call count) and hits (the same paragraphs again, verified by zero
provider calls). Cells are the median across repeats with the min-max spread.

The current measurement tool alternates engine order between paired repeats
to reduce time-of-run bias. Each cohort defaults to at least 32 requests
(rounded up to a multiple of concurrency), rather than one request per
concurrent worker. Every response must contain the expected synthetic
translations. The default workload is 192 requests per engine launch,
within the existing 250-request measurement budget. With 32 observations
the nearest-rank p99 is still the maximum, not a robust tail estimate.
Use `--samples` to choose the minimum cohort size within the budget.
The report hashes the local parity harness, frozen reference manifest and
requirements, records the binary SHA-256, and refuses to report if the
harness or binary changes during the run. Both engines now measure startup
to the first successful HTTP `/ping` with the same 5 ms polling interval.
The report samples summed process RSS at readiness, after each cohort,
and every 25 ms during cohorts, records the number of active samples per
cohort, and warns if fast cohorts have none. The rendered report includes
the observation count for each cohort and the number of repeats.
This is still a sampled maximum of the engine PID and direct children,
not a continuous peak; shared pages may be counted more than once.
Python dependency file sizes exclude generated bytecode and are reported
separately from the Rust executable, not as equivalent installation or
container sizes.

Measured 2026-12-09 on a local laptop: AMD Ryzen 7 8845HS (16 logical CPUs),
28,518,748 KiB RAM, kernel 7.3.6-15-omarchy, harness commit
`56ef621cf6d74922d81c962ba017041ecf423656` plus the uncommitted comparison
tool itself, reference revision
`ddcaa33fe59b3e2785658202a48a308776c4b0d0`, Python 3.11.15. The historical
measurements below used one-wave cohorts (one, eight and 32 observations)
and ran all Python repeats before all Rust repeats. Python startup used
HTTP polling at 50 ms while Rust used its readiness control message, so
those historical startup numbers have unequal timing granularity. The table
is retained only as historical context; use a fresh report from the improved
methodology for qualification.

```bash
(cd rust-runtime && cargo build --release --locked --workspace)
TMPDIR=/var/tmp/bth-m5-tmp /var/tmp/bth-ref-venv/bin/python -m tools.parity.compare_engines \
  --binary rust-runtime/target/release/bth-candidate \
  --repeats 3 --levels 1,8,32 --delay 0.02 --paragraphs 4 --samples 32 \
  --output /var/tmp/bth-m5-tmp/compare-engines.json
```

The command above runs the improved methodology; the historical command
omitted `--samples` under the previous implementation.

| Metric | Python reference | Rust candidate |
|---|---|---|
| Cold start to ready, ms median (min-max) | 149.274 (148.216-151.861) | 8.594 (8.523-9.445) |
| Idle RSS, KiB median (min-max) | 67552 (67404-67636) | 13900 (13800-14056) |
| Peak sampled RSS, KiB median (min-max) | 72396 (72008-72416) | 16420 (16380-16628) |
| On-disk runtime size | site-packages deps 8860.5 KiB (not an image size) | binary 7410.1 KiB |
| /translate/batch cache miss p50_ms @ concurrency 1 | 41.716 (32.034-64.352) | 21.826 (21.66-22.022) |
| /translate/batch cache miss p95_ms @ concurrency 1 | 41.716 (32.034-64.352) | 21.826 (21.66-22.022) |
| /translate/batch cache miss p99_ms @ concurrency 1 | 41.716 (32.034-64.352) | 21.826 (21.66-22.022) |
| /translate/batch cache miss requests/s @ concurrency 1 | 23.84 (15.46-31) | 45.39 (44.87-45.81) |
| /translate/batch cache hit p50_ms @ concurrency 1 | 1.371 (1.153-1.517) | 0.605 (0.553-0.691) |
| /translate/batch cache hit p95_ms @ concurrency 1 | 1.371 (1.153-1.517) | 0.605 (0.553-0.691) |
| /translate/batch cache hit p99_ms @ concurrency 1 | 1.371 (1.153-1.517) | 0.605 (0.553-0.691) |
| /translate/batch cache hit requests/s @ concurrency 1 | 661.54 (590.03-761.36) | 1336.95 (1136.92-1453.48) |
| /translate/batch cache miss p50_ms @ concurrency 8 | 31.093 (30.72-33.784) | 22.374 (21.923-22.43) |
| /translate/batch cache miss p95_ms @ concurrency 8 | 35.012 (33.752-35.915) | 22.711 (22.708-22.963) |
| /translate/batch cache miss p99_ms @ concurrency 8 | 35.012 (33.752-35.915) | 22.711 (22.708-22.963) |
| /translate/batch cache miss requests/s @ concurrency 8 | 221.6 (213.8-226.25) | 338.69 (333.89-338.91) |
| /translate/batch cache hit p50_ms @ concurrency 8 | 4.728 (4.557-4.841) | 1.087 (0.965-1.238) |
| /translate/batch cache hit p95_ms @ concurrency 8 | 5.374 (5.305-5.492) | 1.387 (1.362-1.56) |
| /translate/batch cache hit p99_ms @ concurrency 8 | 5.374 (5.305-5.492) | 1.387 (1.362-1.56) |
| /translate/batch cache hit requests/s @ concurrency 8 | 1272.53 (1185.58-1301.31) | 3848.5 (2735.03-4106.87) |
| /translate/batch cache miss p50_ms @ concurrency 32 | 70.616 (64.704-71.9) | 43.005 (42.103-43.585) |
| /translate/batch cache miss p95_ms @ concurrency 32 | 110.938 (105.643-114.351) | 82.247 (81.901-82.836) |
| /translate/batch cache miss p99_ms @ concurrency 32 | 113.328 (111.266-116.214) | 82.468 (81.939-82.868) |
| /translate/batch cache miss requests/s @ concurrency 32 | 271.52 (262.94-276.03) | 360.29 (359.57-363.94) |
| /translate/batch cache hit p50_ms @ concurrency 32 | 12.204 (11.696-13.542) | 1.934 (1.814-2.018) |
| /translate/batch cache hit p95_ms @ concurrency 32 | 17.461 (16.592-19.187) | 2.932 (2.729-3.573) |
| /translate/batch cache hit p99_ms @ concurrency 32 | 19.936 (19.165-21.837) | 3.078 (2.749-3.632) |
| /translate/batch cache hit requests/s @ concurrency 32 | 1387.25 (1287.77-1429.08) | 5005.18 (4463.21-5021.26) |

Caveats, honestly:

- Laptop host process, no container or cgroup limits, loopback networking
  only. The reference is the parity-harness Gunicorn shape (1 worker /
  8 threads), not the Flask development server; no nginx or proxy is involved
  on either side.
- Cache-miss latency has a 20 ms provider-delay floor on both sides; the
  measured difference above that floor is engine overhead. At concurrency 1
  the Python miss spread is wide (32-64 ms across repeats).
- RSS in the historical measurements was sampled idle and after each
  cohort (master plus worker), not a continuous peak. The current tool also
  samples during cohorts; it cannot guarantee capturing short spikes.
- On-disk size is not an image-size comparison: the Rust figure is the whole
  release binary (`bth-candidate`, 7,587,944 bytes); the Python figure is
  only the installed pinned runtime requirements in the measurement venv's
  site-packages (8,860.5 KiB), excluding the interpreter, standard library
  and application code. On this evidence the size advantage is small and the
  two figures are not apples-to-apples.
- In this setup the candidate was faster or equal in every cohort measured:
  cold start ~17x faster, idle/peak RSS ~4-5x lower, and cache-hit p50 at
  concurrency 32 ~6x lower. No cohort showed the candidate slower.

No production deployment, build default, release tag or VERSION change is authorized by
this guide. Acceptance evidence and review outcomes belong in the
authoritative Gitea PR/issue, not in durable product documentation.

### Provider connection reuse qualification

Run the following inside `rust-runtime`. The harness uses synthetic two-byte
HTTP bodies and a pinned loopback address. Each trial alternates a complete
candidate POST on a fresh socket with a Hyper POST on one dedicated,
preconnected socket. Both paths consume and check the response body. There
are 10 warmups and 200 measured calls per path. Timing never gates a test.

```sh
cargo test --locked --release --lib compare_fresh_and_reused_loopback_transport -- --nocapture
cargo test --locked --lib consecutive_calls_revalidate_authority_and_destination
```

Three local optimized runs on 2026-12-12 measured the following in microseconds.

| Trial | Fresh median | Fresh p95 | Reused median | Reused p95 |
| --- | ---: | ---: | ---: | ---: |
| 1 | 79.6 | 114.2 | 15.7 | 21.1 |
| 2 | 76.6 | 95.9 | 15.5 | 20.7 |
| 3 | 75.2 | 82.2 | 14.9 | 16.8 |

Keep a fresh socket per provider request. This synthetic comparison omits
TLS, DNS, model time, connection contention and idle eviction. The reused
client also omits production destination and deadline checks. The measured
gap of about 60 microseconds cannot establish a production benefit. The
separate regression covers an authority change with the same destination
and a changed pin at the same authority. Any future pool must additionally
validate DNS and policy on checkout, scope sockets by authority and vetted
destination, bound idle and total connections, rebind deadlines per request
and discard incomplete or cancelled responses.
