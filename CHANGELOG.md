# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [3.0.1] - 2026-12-15

v3.0.1 replaces 3.0.0, whose tag gate could not pass. The Rust runtime is unchanged.

### Fixed

- The Python reference image builds again. Alpine replaced `krb5-libs` 1.22.3-r0 with the 1.22.4-r0 security update, so the exact pin no longer resolved.
- Reference parity runs on GitHub's root job containers. The parity script trusts only its own checkout for Git, through its environment, and writes no global Git configuration.

## [3.0.0] - 2026-12-14

v3 makes the Python-free Rust runtime the engine for fresh managed installs. Existing v2 installs keep running Python until they convert explicitly with the journaled `switch-engine`, or move by uninstall and reinstall from a v3 checkout. The v2.5 line remains the maintenance line under [ADR-026](docs/decisions/ADR-026-rust-release-and-maintenance-policy.md).

### Added

- Rust runtime (ADR-022 to ADR-025): a Python-free runtime image (`Dockerfile.rust`) with the translation API, storage, EPUB export, reader authentication and sessions, the proxy configuration renderer and the `bth-hub` supervisor. Reference parity is checked against the frozen v2.5.3 Python release, plus a paired Python-vs-Rust differential and cross-engine storage round trips.
- Versioned `bt-admin` image ABI, so the operator runs doctor, provider probes and reader-key removal inside either engine's image.
- `btctl switch-engine` and `rollback-engine`: journaled, snapshot-backed conversion of a v2 install to Rust and back, with recovery from a failed switch. Converting from v2 still requires `--accept-candidate-engine`.
- Stable engine selection by release identity (ADR-026 step 4): a fresh install from a v3 checkout builds and runs the Rust image. An existing install resolves its engine from its journal and recorded image, never from the environment.
- `migrate-topology` accepts fresh v3 Rust split installs as sources for a v3 hub. Sources converted with `switch-engine` still return to Python with `rollback-engine` first, and `rollback-engine` refuses a stopped switched runtime so a migrated source cannot come back next to the hub. A v3 checkout refuses `adopt` and the legacy v2.1.4 `upgrade`; use a v2.5 checkout for those, then convert.
- Release safeguards (ADR-026 steps 2–3): a fail-closed tag-family preflight, the v2.5 maintenance policy file (shipped `inactive`), and v3 tag gates that require the Rust parity, candidate, audit, image-inventory, role, browser and engine-switch qualification.
- Reader: choose a missing source language from the toolbar; partial EPUB export lists chapter counts and asks for confirmation; distinct glossary error and retry states with drafts kept per book; readable themes, zoomed controls and keyboard focus in both readers.

### Changed

- Translation cache entries are bound to the exact producing provider and model. Entries cached by v2.5.3 stay on disk but are not served by v3, so the first request for previously cached text after upgrading (or after switching back to v2.5.3) needs a new provider call.
- Local provider destinations are pinned to their validated addresses. A transition to a cloud provider requires renewed consent.
- Feedback identifiers are stored as scoped digests in both engines. Existing records migrate transactionally.
- Shared statistics and metrics require operator proof. Unknown routes are redacted from logs.
- Engine switches and installs build and verify the exact image before stopping the running runtime, then activate that image by ID.
- Gunicorn 27 for the Python maintenance runtime. Graceful shutdown uses nested budgets with a bounded forced fallback.
- The reader shares one visibility pass across each completed batch instead of rescanning the chapter.

### Security

- Mirror publication is bound to a signed Gitea identity and protected refs and re-verified after environment approval. Only the exact validated OCI image and its attestations are promoted.
- CI scans the full history for secrets, excludes generated credentials and SQLite state from images and the repository, and runs Docker smokes on disposable runners with cleanup on every gate.

### Fixed

- Restored clean Python and Rust runtime image builds by pinning Alpine nginx to `1.30.9-r0` after the previous package was withdrawn.
- Updated the runtime image's SQLite library to `3.54.1-r0` to address three high-severity findings in the inherited Alpine package.
- Hub uninstall: retain per-reader data-volume identity evidence during interrupted session-key removal and refuse ambiguous retries when retained data is unavailable or changed.
- Engine rollback: refuse ordinary retention if a table recorded in the pre-switch snapshot has disappeared; the explicit snapshot restore remains available.
- Lifecycle: restore schema-1 CWA doctor compatibility with the frozen inline-Compose browser-auth configuration.
- Hub topology rollback: resume interrupted finalization without repeating completed removal, and reject journals belonging to a different installation.
- `btctl_auth.py`: Traefik and Caddy Authentik edge fragments now strip client-supplied `Forwarded` headers; existing deployments must refresh rendered edge artifacts before `btctl doctor`.
- Installer: interrupted installation commits are reconciled from state, journal and live deployment instead of rolled back. `reconfigure` no longer writes unset optional provider keys, which left `btctl doctor` reporting drift. Split CWA installs accept CWA's unauthenticated login page in the runtime auth probe.
- Cache: cached results are still delivered while hit accounting recovers from write failures. Future SQLite schema versions are refused before any WAL or migration change.
- Rust and Python runtimes bound streaming delivery and provider reads by absolute request deadlines.
- API: locality and rating types are validated against shared HTTP vectors, so malformed input returns a client error in both engines.

## [2.5.3] - 2026-12-06

### Fixed

- Docker & supply chain (#87, #88, #100): re-pinned withdrawn Alpine packages to their final release versions: runtime `libcrypto3`/`libssl3` `3.5.10-r0`, `libxml2` `2.13.9-r5` and `nginx` `1.30.8-r2`. The nginx revision was refreshed after the physical Unraid source build confirmed that Alpine had withdrawn `1.30.8-r1`. Updated inherited BusyBox, Kerberos, musl and zlib packages to address high-severity image-scan findings, and reserved the existing `101:102` runtime account before package installation to prevent system account allocation conflicts. Updated the operator image's `git`/`git-init-template`, `libexpat`, `zstd-libs` and `docker-cli` pins and the embedded stock-Unraid bootstrap in lockstep. Regenerated the `cachecontrol` audit lock with the pinned compiler so CI can install the hash-locked backend dependencies.
- Proxy & runtime reliability (#91, #92, #93, #94): proxied reader assets are compressed behind an edge proxy (`gzip_proxied any`, `Vary: Accept-Encoding`, `text/javascript`/`application/wasm`/`image/svg+xml` added to `gzip_types`) and the `sub_filter`-injected loader tag gained `defer`, matching the documented loader contract (#91). `BT_LOCAL_URL` and the auto-derived reader auth URLs normalize path-suffixed and slash-terminated spellings instead of corrupting them, Gunicorn's worker timeout derives from `BT_REQUEST_DEADLINE_SECONDS`, and combined-mode shutdown distinguishes deliberate drain from the child-death watchdog so a dead reader connection cannot hold the container in a no-restart limbo (#92). The SSE stream's client-drain phase is bounded by a total deadline so eight slow clients cannot pin every worker thread and starve `/ping` and `/health` (#93). Buffered cache hits flush at graceful worker exit via an atexit hook instead of being discarded, and glossary terms render as one JSON data object per line — never raw instructions — closing a per-tenant prompt-injection channel; storage also rejects Unicode line-boundary codepoints in glossary terms (#94).
- Frontend, docs & configuration (#95, #96): the interface reached full locale parity — the 15 missing `es`/`fr`/`de`/`pt` strings, the source picker's "Auto (detect)", its optgroup label and the EPUB export title fallback are localized in all five interface languages, with a locale key-set parity contract and four dead keys removed (#95). `BT_CLIENT_PREFETCH_GAP_MS` is documented once with its real default (`0`, not `1000`), and `.env.example`'s alias variables are annotated with exactly who reads them (`docker-entrypoint.sh` container-side and hub-role fallbacks; `btctl` reads only the canonical names) (#96).
- Reader privacy and export (#101–#103): scoped remote fallback consent to the active book session, fixed translated EPUB export to use current chapter paragraphs in reading order, and refreshed browser translation caches for the affected book after glossary changes.
- Reader navigation and accessibility (#102–#103): preserved original reader references and their navigation handlers during translation and paragraph rediscovery; ensured session refresh does not cancel same-reader user actions.
- CWA startup: tolerate epub.js location reads before its rendition manager is ready, preserving hook registration and the browser lifecycle listeners on initial load and reload.
- Installer lifecycle (#102–#103): fixed retry-safe Compose and Unraid reconfiguration, uninstall recovery and mixed-profile migration locking. The stock-Unraid bootstrap also supports `reconfigure`.

### Changed

- CI & hardening (#86, #97, #98): the run-scoped smoke image is removed after `docker-smoke` (#86); the documentation contract runs as an explicit, fail-fast gate before the coverage run in all three backend workflows, with the published-digest edge-trust smoke deliberately not duplicated post-push (the release workflow already runs it against the exact tag, per ADR-012) (#97); and the high-risk failure paths of `auth.py`, `reader_session.py` and `proxy/render_config.py` are pinned by behavior tests — auth/session/config validation matrices, fail-closed ordering, eviction and TTL invariants, hostile binding rejection, value-privacy exit codes — raising branch coverage to 99.6% / 98.1% / 98.1% respectively (#98).
- The v3 server cache contract separates translation context and glossary revisions; the first request for previously cached text after upgrade may need a new provider call.
- OpenAI-compatible translations now require an explicit `finish_reason: "stop"` (including streaming); Anthropic requires `end_turn` or `stop_sequence`.
- Bounded DNS resolution for built-in providers and preserved address failover within the request deadline.
- Reader uploads now have a 30-second idle-between-reads timeout.
- The first reader activation after upgrading resets browser caches containing old unversioned glossary revision markers; the durable server cache is retained, although its new contract may require fresh translations.
- HTTPS upstream certificate and hostname verification is enabled. Manual Compose installations using private CA certificates must configure their CA bundle before upgrading.

## [2.5.2] - 2026-10-26

### Changed

- Documentation: Kavita `0.9.1.4` with stock OIDC login and the managed hub on Unraid 7.3.4 are recorded as browser-accepted. The README no longer claims a multi-architecture image (it is `linux/amd64` only) or a bug-bounty programme. Malformed configuration-table rows were fixed and their examples use a generic LAN address. The pull request template moved to `.github/pull_request_template.md`, so GitHub and Gitea apply it by default. The unused `docs/assets/demo.gif` from the project's former name was removed.
- The README leads with a real screenshot of the stock CWA reader in bilingual mode (a public-domain book translated by a local model) instead of a concept illustration, and adds a features list, an at-a-glance table and install prerequisites.

### Fixed

- The settings menu's position controls showed hard-coded Spanish whatever the interface language ("↕ Mover a Top", "Libre (arrastrada)"). They are now translated in all five interface languages.

## [2.5.1] - 2026-10-25

### Fixed

- Bumped the Alpine packages that Alpine withdrew after the 2.5.0 candidate, so the images build again from a clean cache: `nginx` `1.30.6-r0` in the runtime image, and `brotli-libs` `1.2.1-r0`, `c-ares` `1.34.9-r0`, `libcurl` `8.23.0-r0` (also in the embedded `btctl` bootstrap Dockerfile), `docker-cli` `29.9.2-r0` and `docker-cli-buildx` `0.38.1-r0` in `Dockerfile.btctl`. The `v2.5.0` tag exists, but its runtime image could not be built, so no 2.5.0 image was published; 2.5.1 ships the 2.5.0 changes below.

## [2.5.0] - 2026-10-25

### Added

- Optional `BT_EDGE_TRUSTED_PROXIES` trusts at most 32 exact operator-controlled immediate edge IPs at nginx, so browsers behind that edge have separate pre-auth admission keys. Empty configuration keeps socket-peer forwarding and existing managed fingerprints. Reader/API/session routes share one address and exact User-Agent; identity assertions are consistently stripped. Enabling, changing or clearing trust requires a new reader login and translator session. Split, hub and standalone Compose inputs are supported, with actual-nginx and native Chromium contract tests; external proxy and physical stock-reader acceptance remain release gates.

### Changed

- Removed the overlay's unused streaming client code. The bundled overlay translates through `/translate/batch`; `/translate/stream` remains an API endpoint. The README, architecture and Community Applications guides now describe that behavior, and the Community Applications guide no longer contradicts its own boundary: the profile proxies CWA only and does not publish API port `8390`.
- Documented that behind an operator reverse proxy with empty edge trust all readers share one pre-auth admission budget (`BT_AUTH_RATE_LIMIT_PER_MINUTE`, `BT_AUTH_MAX_INFLIGHT_PER_CLIENT`), in ADR-006, troubleshooting and the configuration reference. The configuration reference now also lists `BT_SESSION_COOKIE_NAME`, `BT_API_PORT` and the glossary/feedback limits, and states that HTTP translation requests do not use singleflight coalescing. The README and architecture guide no longer claim that the server can enable browser persistence of translated text.
- `/stats` no longer prunes. It ran cache expiry and the full cap scan as a write transaction on every uncached call, which any authenticated reader could repeat through a rate-limit-exempt route. Retention still runs on the write watermark, and `/stats` counts only unexpired rows, matching cache reads.
- `/translate` and `/translate/stream` load the book glossary once per request instead of twice, and a cache lookup probes the single-text contract once when it equals the one-paragraph batch contract.
- Startup logs a warning when `BT_LOCAL_URL` resolves only to public addresses, because the reader labels that provider local and uses it as a fallback without remote-fallback consent.

### Security

- Updated `certifi` to 2026.10.23 (PYSEC-2026-4320) and the development-only `undici` to 8.12.3 (GHSA-4qv8-2p9j-2685, GHSA-f72v-6w45-q472, GHSA-xjj6-f33q-929c). Both advisories appeared after the 2.5.0 candidate and failed the dependency audits.

### Fixed

- Unraid exclusive shares no longer break `btctl`. With **Permit exclusive shares** enabled, Unraid turns `/mnt/user/<share>` into the link `../<pool>/<share>`, and every lifecycle command rejected paths below it: the dispatcher refused the environment file ("must use one canonical path without symbolic components") and the mount planner refused `BT_STATE_DIR` ("Unraid share must be one real directory"). `btctl` now follows only that exact link. It validates the pool directory, compares overlaps on pool paths and binds the pool path to the configured `/mnt/user` path, so the operator, state and Docker binds keep the configured paths. Every other symbolic link is still refused. The stock-Unraid mount plan protocol is now version 3.
- `BT_EDGE_TRUSTED_PROXIES` accepts IPv4 peers only and rejects unspecified and multicast addresses. The reader listener is IPv4-only, so IPv6 peers and these addresses matched no immediate peer and left trust silently off. A retained managed configuration or environment that contains one of them now stops `btctl` and the hub with a configuration error; remove the entry. The proxy now warns at startup when a trusted peer is the container's own default gateway: Docker relays host and other-network connections to a published port from that address, so trusting it let them choose their client address. The configuration reference and ADR-021 describe how to trust only the edge.
- Bumped the pinned Alpine packages in `Dockerfile.btctl` after Alpine withdrew the old builds: `libexpat` `2.9.0-r0` (also in the embedded `btctl` bootstrap Dockerfile), `docker-cli` `29.8.2-r1` and `docker-cli-buildx` `0.34.1-r2`. `libexpat` `2.8.5-r0` was no longer served, which broke the `docker-smoke` bootstrap step on every branch.
- Managed hub configuration retains a custom CWA login header across restarts and includes it in the deployment fingerprint. All proxy routes strip that assertion; shared validation rejects names that collide with managed context or credentials, including `User-Agent`.
- A one-paragraph translation group is cached under a contract that includes the book glossary. The first visible paragraph is such a group, so adding or changing a glossary term previously kept serving its cached pre-glossary translation, and translations made with a glossary were stored under the no-glossary key. Entries already stored that way remain reachable only if the book's glossary is emptied again.
- `/translate/stream` with an Anthropic-protocol provider (Anthropic, MiniMax) no longer waits for a second upstream slot while holding the first. With `BT_MAX_UPSTREAM_INFLIGHT=1` every such request failed with `work_budget_exhausted`, and two concurrent requests blocked each other until the queue timeout.
- A provider stream that fails after sending part of a translation now ends with `provider_stream_interrupted` instead of appending a complete fallback translation to the partial text and caching the result. Failures before the first delta still use an eligible fallback, and HTTP failures follow the same retry, fallback and `provider_rate_limited` policy as non-streamed calls.
- Glossary terms and paragraph ratings are capped per reader across all books (`BT_GLOSSARY_MAX_TENANT_ENTRIES`, default `5000`; `BT_FEEDBACK_MAX_TENANT_ENTRIES`, default `50000`). The existing caps were per book, and book ids are client metadata, so one reader could grow both tables without bound. Each cap check and write now runs in one transaction.
- CI, the release gate and the maintainer guides discover the Python suite as the `tests.python` package (`-s tests/python -t .`). Top-level discovery skipped the package's `DB_PATH` redirect, so the 2.4.2 fix did not apply to the main suite run: it still wrote `translations.db` into the checkout, and a reused file made database-backed tests depend on earlier runs.
- The combined `BT_ROLE=all` container (Community Applications profile) serves the API on `127.0.0.1` only. It listened on all interfaces, so another container on the same Docker network could call the API directly instead of through the proxy.
- Removed the overlay's IndexedDB copy of opt-in persisted translations (`BookTranslatorDB`). It grew without eviction, was loaded whole on every page, and "Clear all cache" did not reach it. The overlay now deletes that database on load; opt-in persistence keeps the bounded per-language `localStorage` cache, and the server cache is unchanged.
- A leading `<think>…</think>` block from a reasoning model served without a reasoning parser is no longer cached or shown as the translation, in single, batch and streamed responses. Streams hold that block back, within the response byte cap, instead of emitting it, and a block that never closes is rejected as an invalid provider response. Cached translations that start with such a block read as misses and are replaced by the next translation. Output is left unchanged when the source paragraph itself contains `<think>`.
- Opt-in browser persistence starts a fresh cache generation and removes the prior generation, so reasoning saved before the provider fix cannot bypass sanitized backend results by being displayed or exported from browser storage. Fresh translations preserve literal `<think>` source text.
- EPUB export drops characters that XML 1.0 cannot represent (for example a form feed carried over from the source book), which previously produced a chapter readers could not open. Every selectable target language now has its own `dc:language` tag instead of 82 of them falling back to `en`, and the chapter declares the same language in `lang`/`xml:lang`.
- Streamed translations are stripped and must be non-empty before they are cached, so they match non-streamed provider output. Streamed responses are closed when the stream ends, a single SSE line is bounded by `BT_MAX_UPSTREAM_RESPONSE_BYTES`, and `openai-compatible` streams connect only to the per-attempt vetted public addresses.

## [2.4.2] - 2026-10-06

### Changed

- The Community Applications profile and the managed hub are browser-accepted with CWA 4.0.8.

### Security

- Updated Werkzeug to 3.1.9 (CVE-2026-102598) and the development-only `source-map-js` to 1.2.2 (GHSA-68fv-2mgg-jv7q, event-loop denial of service). The v2.4.1 runtime image ships Werkzeug 3.1.8.

### Fixed

- Numeric `BT_*` settings now fail startup with the variable's name when they are malformed, and the previously unchecked limits (`BT_TIMEOUT`, `BT_MAX_CONCURRENT`, token ceilings, paragraph, scope, content-length, glossary and feedback caps) reject zero or negative values instead of failing later at request time.
- The Python test suite no longer writes `translations.db` into the checkout.

## [2.4.1] - 2026-10-04

### Changed

- Corrected the public installation, provider-default, compatibility and
  performance documentation to match the managed local-provider template and
  bounded runtime contracts.
- Moved external reverse-proxy guidance to a superseding decision record; it
  is not a managed or certified deployment topology.
- Historical performance and offline-cache statements describe the work at the
  time of those releases; they are not latency, availability or browser-storage
  guarantees for a new deployment.
- Every CWA and Kavita reader entry and page reload starts with translation
  OFF, even when an older mode is stored; book text is sent only after manual
  activation. OFF skips paragraph scans and content observation.
- Reader asset URLs are versioned from `VERSION` plus the packaged overlay
  files, so the one-year immutable cache cannot keep stale JavaScript or CSS
  between builds that share a version. Missing packaged assets fail startup.

### Fixed

- The reader proxy now re-resolves a named reader upstream through the container's DNS servers from `/etc/resolv.conf` (Docker's `127.0.0.11` on user-defined networks) instead of once at nginx startup, so recreating CWA or Kavita (new container IP) no longer leaves the hub returning 502 until it is restarted. IP literals and names that exist only in `/etc/hosts` (such as `host.docker.internal` from `extra_hosts`) keep a static `proxy_pass`, because nginx's runtime resolver cannot see them.
- Bumped the pinned Alpine `libexpat` in `Dockerfile.btctl` and the embedded `btctl` bootstrap Dockerfile to `2.8.5-r0`; Alpine no longer serves `2.8.4-r0`, which broke the `docker-smoke` bootstrap step.
- Restored image builds after Alpine 3.24 withdrew more pinned packages: the runtime image now pins `libcrypto3`/`libssl3` `3.5.9-r0` and `pcre2` `10.49-r0`; the operator image and embedded bootstrap pin `pcre2` `10.49-r0`, `nghttp2-libs` `1.70.0-r0` and `docker-cli` `29.8.2-r0`.
- Managed CWA readers keep one cache and glossary tenant per CWA user. CWA re-signs its session cookie on every response, so the previous cookie-hash tenant changed on every session exchange: server cache hits lasted at most five minutes and per-book glossaries disappeared. Cookies that name a user are now probed one at a time and the tenant follows the proven user id ([ADR-020](docs/decisions/ADR-020-stable-cwa-reader-identity.md)).
- The `cwa_session` authentication mode (Community Applications profile and reference Compose) keeps one cache and glossary tenant per CWA user. Its tenant was a hash of the CWA cookies, which CWA re-signs on every response, so it changed on almost every request. It now uses the same single-cookie user identity as managed readers, keyed by a private `cwa_tenant_key` beside `DB_PATH` and scoped to `BT_CWA_AUTH_URL`.
- Cache and glossary tenants of managed installs now survive `btctl` reinstall and upgrade. Subjects were keyed by `reader_session_key`, which uninstall deletes to revoke browser sessions, so every hub upgrade orphaned all existing tenants. They now use a private `tenant_key` kept with the translation data; an install restarted in place seeds it from its current session key. Upgrading from a 2.4.0 runtime via uninstall/install still starts new tenants once. Split and Unraid installs keep their tenants too: the subject is scoped to the reader's authority URL instead of the connector id, which they regenerate per install.
- Enforced exact Origin, CSRF and CORS boundaries for managed reader-session
  exchange, and covered the exact Origin path in the Community Applications
  smoke gate.
- Prevented stale translation state across reader navigation, iframe
  replacement and saved-preference changes.
- Fixed `setTargetLanguage` scope in frontend script (`static/translator.js`)
  preventing runtime ReferenceError on dynamic target language switching.
- Completed IndexedDB cache write path (`persistToIndexedDB`) to persist cached
  book chapters asynchronously across reader sessions.
- Propagated HTTP stream errors immediately via `raise_for_status()` on
  `/translate/stream` to prevent stalled SSE requests.
- Hardened RFC 6265 cookie header tokenization in `reader_session.py` against
  malformed, quoted, or trailing semicolons in upstream authentication headers.
- Hardened cross-platform filesystem locking, permissions, and directory flushing
  in `btctl_core.py` and test contracts for Windows environments.
- Kept the exact Kavita `0.9.1.4` native-account fixture contract explicit;
  it does not establish public-browser or OIDC acceptance.
- Kept hub smoke response headers in a runner-owned temporary file and accepted
  equivalent Docker tmpfs-size representations during managed hub validation.
- Pinned patched OpenSSL and libuuid runtime packages.
- CWA no longer translates earlier clipped columns, waits for a page turn
  after delayed content, or jumps backward when translation reflows the
  chapter; admission and rendering are limited to visible source nodes.
- Calibre tables of contents (`div.calibre1 > ul > li > a`) are translated
  link by link while keeping their destinations.

### Security

- Upgraded `urllib3` to `2.8.0` (PYSEC-2026-4175, PYSEC-2026-4176, PYSEC-2026-4177) and the jsdom test dependency `undici` to `8.11.2`, so the `pip-audit` and `npm audit` gates pass again.
- Removed the unreferenced legacy `deploy/unraid/my-book-translator-hub.xml` example. It published API port `8390` with `BT_AUTH_MODE=disabled` and `BT_ALLOW_INSECURE_AUTH=true` by default, the exact topology the runtime boundary forbids. Managed installs use `btctl`; Community Applications uses the separate digest-pinned listing.
- CWA reader-session exchange now ignores ambient browser cookies and forwards
  only selected CWA authentication cookies to its validation probe.

## [2.4.0] - 2026-09-05

### Added
- Real-time Server-Sent Events (SSE) token streaming via new endpoint
  `/translate/stream` for progressive first-paragraph rendering; observed
  latency depends on the provider, model, network and cache state.
- Optional asynchronous browser persistence (`BookTranslatorDB` /
  `translations_v1`) when enabled by the server-owned reader configuration and
  available browser storage.
- Progressive live text rendering with visual streaming cursor (`bt-streaming-live`) in both bilingual and replacement reading modes.
- Automatic source language detection parsed dynamically from book metadata and HTML `lang` attributes, with manual fallback override in Settings.
- Interactive target language selector with directional arrow (`→`) embedded directly on the floating toolbar, bi-directionally synchronized with the Settings dialog.
- Literary context window (`BT_CONTEXT_WINDOW`): surrounding paragraphs are provided as non-translated context to improve narrative coherence, dialogue tone, and pronoun disambiguation.
- Integrated EPUB translation export endpoint (`/export/epub`) and persistent translation glossary management endpoints (`/glossary`).

### Removed
- Complete surgical removal of legacy Text-to-Speech (TTS) subsystems: removed `/tts/status` and `/tts/synthesize` API routes, Speaches backend integration, audio playback buttons (▶, ⏸, ■), and all `BT_TTS_*` environment variables to focus the runtime on translation.

### Security
- Hardened pre-authentication rate limiting (`BT_AUTH_RATE_LIMIT_PER_MINUTE=300`) and client concurrency bounding (`BT_AUTH_MAX_INFLIGHT_PER_CLIENT=2`) to prevent connection starvation and brute-force abuse on session exchange endpoints.

### Performance
- Token streaming for paragraph 1 and concurrent visible-work micro-batches
  prioritize progressive rendering; they do not guarantee perceived latency.
- Network connection reuse and keep-alive streaming adapters for upstream LLM provider calls.

## [2.3.2] - 2026-09-04

### Added
- Instant Viewport Rush: first 1, 2, and 3 uncached visible paragraphs on every page are dispatched concurrently in parallel micro-requests directly to `/translate`.
- Progressive per-paragraph rendering: each of the first 3 paragraphs appears in the DOM the moment its individual inference completes (~1.9s - 2.2s total for all 3 paragraphs).
- Reader navigation keyboard shortcuts (`ArrowRight`, `ArrowLeft`, `PageDown`, `PageUp`, `Space`) with fast 80ms settle detection.
- Cross-endpoint bidirectional cache interoperability: single-paragraph translations saved by `/translate` are immediately recognized as cache hits by `/translate/batch`, and vice versa.

### Fixed
- Unblocked page-turn detector during background prefetching: background prefetch no longer freezes page turn recognition, allowing instant cancellation of background work to prioritize the reader's new visible page immediately.

## [2.3.1] - 2026-09-04

### Added
- Bounded directional lookahead prefetch schedules upcoming pages ahead of the
  reader when enabled; it does not guarantee page-turn latency.
- Directional paragraph queue sorting: visible viewport first, forward paragraphs next, backward paragraphs last.
- Instant Time-To-First-Paragraph (TTFT) initial micro-chunking.

### Performance
- SQLite WAL PRAGMAs: 256MB mmap, 64MB RAM page cache, and in-memory temp
  tables to reduce cache contention; storage and workload determine latency.

### Fixed

- Reject impossible batch/attempt configurations at startup: require
  `ceil(BT_MAX_BATCH_PARAGRAPHS / BT_BATCH_SIZE) <= BT_REQUEST_MAX_ATTEMPTS`
  so a max-size request can execute in the attempt budget.
- Bound batch dispatch to a `max_concurrent` replenishment window instead of
  submitting every group upfront, cutting parked-thread pressure on the
  upstream semaphore under concurrent API requests.
- Run cache retention (expiry + cap scan) on a write watermark instead of on
  every `put_many`, reducing SQLite WAL writer serialization on fresh batches.
- Harden `.env.hub.example` to token auth and a budget-consistent batch size.
- Make the reader prefetch toggle honest (enable rediscovers, disable drops
  queued background work), discard stale in-flight batch responses on
  page/language/mode change, add a compact narrow-viewport bar layout, and
  safeguard reader element extraction.

## [2.3.0] - 2026-09-03

### Added

- Added draggable floating translator interface with pointer and touch events,
  viewport boundary clamping, quick-position controls, and persistent geometry
  stored in `localStorage` under `bt_pos` ([ADR-018](docs/decisions/ADR-018-decoupled-reverse-proxy-and-draggable-controls.md)).
- Added architectural support and guidance for master reverse proxy (SWAG)
  decoupling using HTTP `sub_filter` injection, allowing stock readers (CWA, Kavita)
  to stay online independently while the hub runs in pure API mode (`BT_ROLE=api`).
- Configured Gunicorn worker heartbeat tmpdir to `/dev/shm` across standalone API
  and supervised hub runtimes to eliminate spurious heartbeat timeouts during heavy inference.
- Pinned updated Alpine 3.24 dependencies in base container images and exporter
  bootstrap: `pcre2=10.48-r0`, `libcurl=8.22.0-r0`, and `libexpat=2.8.4-r0`.

### Changed

- Added managed cloud-oriented batching: a configurable browser/group maximum,
  an optional CJK-aware source-token budget, and background-only prefetch
  pacing reduce provider request pressure without delaying the first visible
  paragraph. Compatibility defaults retain count-only grouping.
- Added sanitized provider rate-limit metadata, explicit pre-provider replay
  safety for HTTP `429`, and fixed-cardinality provider/batch metrics. Ambiguous
  or provider-originated failures remain terminal until an explicit retry.
- Documented the universal one-container hub as the default CWA/Kavita install,
  with explicit reader switches, topology-specific provider cutover and rollback,
  and split deployment retained as an advanced isolation option.
- Made Gemini a complete server-side backend in quick-start examples using the
  stable `gemini-3.5-flash-lite` model; local vLLM and fallback providers are now
  described as optional instead of implied deployment requirements.
- Expanded lifecycle, troubleshooting, compatibility and security guidance for
  hub operation, Gemini API errors, private key handling, regenerated browser
  sessions and per-reader isolation.
- Moved generated Compose credentials into mode-`0600` raw environment files,
  introduced split state schema 3, retained read-only doctor/uninstall support
  for former inline-environment schema 2, and required Docker Compose 2.30 or
  newer for new Compose installations.
- Reduced reader latency with a one-paragraph first visible request followed by
  bounded five-paragraph batches, removed the unconditional client delay,
  reused fixed-provider HTTP connections per worker, and committed each cache
  batch in one SQLite transaction.
- Added keyboard retry and settings-dialog focus management, bounded custom DNS
  resolver capacity, full discovered backend coverage, universal hub smoke and
  opt-in deep provider diagnosis.

### Fixed

- Normalized fresh universal-hub data directories before inspecting private
  reader credentials, so caller-owned mode-`0700` paths work for non-root
  Compose and root Unraid while retained UID-101 keys remain distinguishable
  from credentials created by a failed install attempt.
- Ran read-only hub credential and data verification as the owning runtime UID,
  allowing reinstall and non-root Compose operation to traverse retained
  mode-`0700` reader directories without adding Docker capabilities.
- Journaled universal-hub installs before persistent mutation, preserved exact
  cleaned retry evidence, removed only session keys created by a failed attempt,
  and surfaced cleanup failures instead of leaving an ambiguous partial runtime.
- Corrected the immutable release sequence so the identical annotated tag is
  verified on the GitHub mirror before authoritative Gitea publication begins.
- Added fixed-cardinality translation latency buckets so cloud batch tuning can
  observe tail movement without book, reader or request labels.
- Propagated adaptive batching through both hub and split managed installs,
  rejected browser/API batch-limit mismatches before startup, made provider
  `429` terminal before retry/fallback, and kept safe browser retry bounds and
  visible-work priority stable across reader DOM rediscovery.
- Updated Gemini/OpenAI-compatible request contracts for current Gemini models,
  including omission of deprecated sampling fields and invalid prefilled model
  turns.

## [2.3.0-rc.1] - Unreleased candidate

### Security

- Added a reader-neutral, five-minute maximum session broker. Raw CWA cookies,
  Kavita access tokens and exact Kavita OIDC cookie chunks are accepted only by
  the same-origin exchange route, validated against the pinned reader account
  endpoint, never persisted, and replaced with an opaque HttpOnly cookie bound
  to the connector, public origin, observed address and User-Agent.
- Ordinary translation routes now strip bearer credentials and, in managed
  reader-session mode, every reader cookie. Provider HTTP clients ignore
  inherited proxy variables, expired cache rows are deleted on lookup, DOM
  restoration uses pristine clones, and uninstall removes the connector secret
  without removing translations.
- Lifecycle mutation now binds execution to immutable plan inputs and journals
  recoverable install attempts before the first owned runtime mutation.
- The managed v2.1.4 migration path now recognizes the exact historical
  Community Applications `ghcr.io/felixapel/cwa-ebook-translate-plugin:latest`
  reference only after the container's immutable image ID is probed in a
  network-disabled sandbox and reports version 2.1.4. Other mutable `latest`
  references remain rejected.

### Changed

- Managed reader preflight can now bind a mutable container tag to an explicit
  immutable Docker image ID; the install and doctor fail closed if that exact
  runtime image changes.
- Generalized schema-2 lifecycle state, generated resources and browser
  contracts from CWA-specific fields to explicit stock-reader connectors while
  retaining schema-1 CWA compatibility.
- Updated the pinned Alpine runtime closure to the exact packages still
  available for the immutable base image, including nginx `1.30.4-r1`.
- Replaced the accumulated, overlapping documentation set with one indexed
  guide hierarchy for installation, operations, reference material,
  maintainers, and durable architecture decisions.
- Moved automated tests under `tests/`, live probes and benchmarks under
  `tools/`, and Python dependency inputs and hash locks under `requirements/`.
- Narrowed the Docker build context to runtime inputs and removed obsolete
  systemd and legacy Unraid template artifacts from the supported tree.
- Added repository guidance and documentation contracts so CI, contributor
  commands, release checks, and public docs stay aligned with the canonical
  layout.
- Pinned the lock compiler's build frontend to a reviewed non-yanked release
  instead of retaining a withdrawn transitive candidate.

### Added

- Added a stock Kavita v0.9.0.2 EPUB connector for the exact
  `/library/:libraryId/series/:seriesId/book/:chapterId` route and
  `.book-content` DOM, including SPA teardown, route-derived cache scopes and
  one bounded session refresh/replay after `401`.
- Added unit, real-Chromium and real-container coverage for separate CWA/Kavita
  connectors, Kavita native authentication, unsupported manga/PDF isolation,
  credential stripping and reader-neutral lifecycle artifacts.

## [2.2.2] - 2026-07-17

### Security

- Runtime image uninstalls `setuptools`, `wheel`, and `pip` after the hashed
  requirement install so Trivy HIGH findings in setuptools-vendored
  `jaraco.context` / `wheel` (CVE-2026-23949, CVE-2026-24049) cannot block GHCR
  publication of an otherwise clean artifact.

## [2.2.1] - 2026-07-17

### Security

- Added a fail-closed, manual GHCR publication workflow for the exact annotated
  release tag and commit. It uses only GitHub's built-in workflow token,
  refuses an existing immutable version tag, scans the candidate for high and
  critical vulnerabilities, publishes BuildKit SBOM/provenance attestations,
  and repeats runtime smoke tests against the pulled digest.
- Certified one narrow Community Applications combined profile with native CWA
  strong-session validation, a non-root read-only sandbox, all capabilities
  dropped, private appdata, and no host publication of internal API port 8390.
- Live benchmark clients now support token or CWA-cookie authentication, require
  the exact login-time User-Agent for strong CWA sessions, ignore inherited
  proxies, refuse redirects and URL credentials, close responses, and fail on
  non-2xx or invalid JSON instead of silently measuring a login or error page.

### Added

- Added the `linux/amd64` Community Applications install guide, deterministic
  combined-container smoke test, ADR-012, compatibility boundary, physical
  acceptance checklist, and versioned Unraid forum/Reddit/CA launch packet.
- Added OCI source, documentation, license, version, and revision labels to the
  runtime image.

### Changed

- Replaced placeholder checkout commands and absolute performance/install
  claims with the exact v2.2.1 coordinates, explicit prerequisites, and bounded
  compatibility language.
- Made release-candidate availability explicit across the README, compatibility
  matrix, Community Applications guide, troubleshooting, and launch drafts so
  no unpublished tag, image, cached XML, or quarantined listing is presented as
  installable.
- Documented the public/anonymous GHCR prerequisite, independent immutable
  tag-to-digest check, and quarantine-to-reviewed-template promotion sequence.
- Completed the security/contact, contribution, conduct, issue, release, and
  production-readiness documentation for a sole-maintainer public launch.
- Retired the personal `deploy_unraid.sh` and `verify_unraid.sh` paths. The
  supported source-built lifecycle is `btctl`; the simpler path is the
  separately certified Community Applications profile.

## [2.2.0] - 2026-07-15

### Security

- Authentication now fails closed before cache/provider work. The recommended
  proxy topology validates the existing HttpOnly CWA session with bounded,
  coalesced probes; trusted forwarded identity and shared-token compatibility
  are explicit alternatives, while anonymous mode is development-only.
- Browser loaders no longer recover API credentials from `localStorage`.
  Credentialed CORS accepts exact origins only, identity headers are honored
  only from allowlisted proxy CIDRs, and rejected auth attempts have a separate
  rate limit.
- CWA-session probes now require the exact authenticated endpoint and a bounded
  JSON task-list response, including an absolute streaming deadline. Native
  CWA-session requests carry only selected CWA cookies. Authentik-forwarded
  requests carry the browser cookie only to the identity-aware edge, which
  removes it before the API. Legacy token compatibility omits CWA cookies.
- Remote/cloud fallback is now fail-closed per request. The reader starts each
  book tab opted out, shows an explicit data-export warning, never persists the
  choice, and includes consent in cache and singleflight policy boundaries.
- Both request limiters cap active client buckets and reject unseen identities
  under saturated cardinality instead of allowing source-IP churn to grow
  process memory without bound.
- Translation endpoints now reject non-object JSON and invalid Unicode before
  provider dispatch. Batched provider responses use unpredictable segment IDs
  and a strict, bounded response envelope so prompt output cannot be mistaken
  for another paragraph.
- Every request has atomic limits for provider attempts, input bytes, output
  tokens, and wall time; a process-wide upstream gate prevents concurrent
  requests from bypassing those budgets. Streaming provider responses are cut
  off before oversized JSON is materialized.
- Cleanup credentials are created atomically across workers with mode `0600`;
  persistence failures disable the privileged endpoint instead of falling back
  to a logged or process-local secret.
- Provider failures, framework errors, and deep health results return stable
  sanitized envelopes. The provider-touching health probe requires an API token;
  liveness and readiness remain shallow and never spend provider capacity.
- Python dependencies, audit/compiler tooling, npm artifacts, the Python base
  image, direct/transitive Alpine packages, Node.js, and third-party Actions are
  pinned to reviewed versions, hashes, digests, or commits.
- The published image now declares its stable non-root user; API and nginx run
  as independent roles with read-only root filesystems, zero capabilities, and
  no root ownership-repair supervisor in the recommended Compose topology.
- Cache schema v2 never reuses unscoped v1 rows, stores no source paragraph,
  hashes tenant/book/chapter identifiers, and enforces private files plus
  mandatory TTL/cap. Browser persistence is opt-in and legacy unscoped browser
  entries are purged on upgrade.
- Cache schema v2 now writes to a side-by-side `translations_v2` table while
  leaving the v1 `translations` table readable and writable by v2.1.4, making
  an in-place code rollback functional after the upgrade.
- Proxy startup now validates exact upstream URLs and a required public origin.
  nginx forwards only that fixed host/scheme, replaces spoofable forwarding
  chains with its observed peer, emits relative self-generated redirects, and
  enforces a finite configurable CWA upload cap. It also strips CWA's configured
  reverse-proxy login header instead of accepting a browser-supplied identity.
- Managed authentication exposes only `cwa-session` and the isolated
  `authentik-forwarded` profile. Anonymous mode, shared browser tokens, broad
  identity CIDRs, Authentik roles, and a published API are not managed
  fallbacks.
- Forwarded identity requires one exact `/32` or `/128` peer, a patched
  Authentik version and exact outpost origin. Browser cookies reach the
  identity-aware edge but are removed before the API; the injection proxy
  strips spoofed Authentik and CWA login headers.
- Authentication admission is bounded per observed client before any CWA or
  identity-authority work; successful request quotas are isolated by opaque
  authenticated subject behind the exact managed proxy alias.
- v2.1.4 migration now requires a completed SQLite WAL checkpoint while the
  exact legacy writer is controlled, verifies integrity, snapshots outside
  appdata, copies into a distinct target, journals every cutover identity, and
  restarts the legacy runtime on pre-cutover failure.
- Lifecycle evidence and backup-directory creation are durable across newly
  created parent paths. Recovery adopts an exact healthy v2.2 cutover before
  moving any target, rejects partial live resources, and revalidates the exact
  legacy container and image after stopping the writer.

### Added

- A production-readiness record maps every 2026-07-12 audit finding to its
  repository control, reproducible acceptance gate, historical exception, or
  operator-owned Gitea/release prerequisite.
- A required real-Chromium E2E gate verifies reader-route loader isolation,
  DOM rendering, API payloads, explicit cloud consent, console/network health,
  screenshots, and the accessibility tree in both CI and release workflows.
- Request work-budget and global upstream-cap contracts with concurrency,
  cancellation, deadline, fallback, and response-size regression tests.
- Gitea-authoritative source-release preflight, exact annotated GitHub
  mirror-tag verification, and a fail-closed release runbook.
- Reproducible Python lock generation on Python 3.11 plus committed runtime,
  auditor, and compiler hash locks.
- A shared container smoke harness that proves role isolation, proxy routing,
  immutable root filesystems, exact runtime identity, and clean shutdown.
- Atomic group-cache and prompt-fingerprint contracts covering provider/model,
  tenant, book, chapter, context, language, protocol, migration, and retention.
- Bounded singleflight coalescing for identical active translation operations,
  with tenant/context isolation and pressure counters in `/metrics`.
- Fixed-cardinality HTTP, authentication, rate-limit, work-budget, provider,
  envelope-recovery, and partial-batch failure counters without content-derived
  metric labels.
- `btctl` provides a single source-only lifecycle for Unraid and existing
  Compose deployments: mutation-free `plan`, verified split-role `install`,
  narrow `adopt`, read-only `doctor`, ownership-bound `uninstall`, offline
  v2.1.4 `upgrade`, exact `rollback`, and reviewed `auth-snippet` generation.
- Managed Nginx, Traefik, and Caddy Authentik edge fragments authenticate the
  dedicated API route, overwrite the subject, strip cookies and alternate
  identity, and route directly to an unpublished API.
- The reader exposes independent persisted source- and target-language choices;
  real-Chromium tests exercise both changes and the forwarded-cookie edge
  contract.
- Compatibility, Authentik, Unraid, Compose, troubleshooting, acceptance, and
  self-review documentation describe one fail-closed install path suitable for
  a non-expert single maintainer.

### Changed

- Releases are now verified source tags and Gitea-generated source archives.
  Registry publication, Cosign key custody, SBOM/provenance automation, and the
  privileged multi-architecture release builder were removed. Compose and
  Unraid installs build the exact checked-out source locally without release
  credentials.

- Reader controls now expose a named toolbar, live status, honest progress,
  keyboard-operable settings actions, synchronized popover/switch state, and
  a visible non-fatal wait message while the API is rate limiting requests.
- CI and release gates now run every backend contract suite, the complete locked
  npm tree audit, and a required proxy/API/non-root container smoke test. Their
  semantics remain equivalent by contract, while Gitea uses its trusted Docker
  runner and public GitHub pull requests use an isolated GitHub-hosted runner.
- The live rate-limit probe is import-safe, authenticated, timeout-bounded, and
  fails closed while using same-language requests that never call a provider.
  It ignores inherited HTTP proxies, refuses redirects/URL credentials, and
  closes streamed responses without reading their bodies. Output-token scaling
  also rejects non-finite or non-positive startup values.
- `/ping`, `/health`, and `/ready` are cheap local probes; `/health/deep` is the
  explicit authenticated provider diagnostic.
- Deployment helpers use strict shell mode, safe remote argument serialization,
  fail-closed health/hash checks, and the same non-root sandbox as CI.
- The proxy renderer is a standard-library validator with atomic private output;
  gettext/envsubst and their Alpine dependency surface were removed.
- The split Compose proxy reaches the API through a managed, network-scoped DNS
  alias; no fixed Docker subnet is trusted or required.
- The browser retries only bounded `429` admission rejections. Malformed
  provider-envelope recovery happens server-side inside the original request
  budget. Browser timeouts, network failures, and invalid HTTP responses still
  require an explicit user retry so they cannot duplicate provider work still
  running server-side.
- Managed installs build an immutable local
  `local/cwa-translate:<version>-<sha12>` image from a clean checkout, create
  independent non-root API/proxy roles, leave CWA and data external, avoid a
  fixed Docker subnet, and publish only the injection proxy in normal mode.
- Local OpenAI-compatible providers need no project credential or browser
  secret. Private generated environment/deployment files contain server-side
  provider keys only when the selected provider actually requires one.
- A completed managed uninstall can be installed again using the same
  runtime/data identity. The prior final state is archived atomically before a
  new successful state replaces it; active, partial, mismatched, or
  rolled-back evidence remains non-overwritable.
- Normal and release CI compile the lifecycle/auth modules and run their
  regression suites plus executable documentation contracts.

### Fixed

- An occasional malformed batch envelope from a local model no longer drops the
  whole browser request with an unretried `502`. The server retries the affected
  group once with fresh opaque IDs, then recovers it sequentially per paragraph
  within the existing request-wide work budget. Ordinary individual failures
  become sanitized markers for only those paragraphs and leave healthy sibling
  groups intact. Recovery output is not written under the grouped cache
  contract; work-budget exhaustion remains fatal and stops new provider I/O.
- Native CWA sessions with `config_session=1` no longer fail every validation
  probe. The managed proxy preserves the browser `User-Agent` and overwrites
  both upstream paths with the same observed peer; the API replays that exact
  strong-session context to CWA. Validation cache and singleflight decisions
  include the context without changing the per-session tenant, and untrusted,
  chained, malformed, or bypassed forwarding data fails closed before a probe.
- `./btctl` now works on stock Unraid without host Python or NerdTools. A
  root-only dispatcher bootstraps a socket-free exporter from its embedded
  pinned trust root, rejects Git replacement refs and remote Docker contexts,
  builds an exact temporary operator, and grants that operator only guarded
  command-specific paths and Docker access. Rollback obtains its legacy path
  from the journal, and a private `/run` lock serializes native and fallback
  lifecycle calls without exposing appdata; the production image remains
  non-root and contains no administration tooling.
- API and combined containers initialize and integrity-check the translation
  cache before accepting traffic, so first-start lifecycle verification no
  longer races lazy SQLite creation.
- A stopped, preserved v2.2 rollback target can be verified through deliberate
  group-read-only Compose access. Immutable SQLite inspection is used only
  after proving that no WAL, SHM, or rollback-journal sidecar exists; any
  unresolved recovery sidecar blocks automatic re-upgrade instead of being
  ignored.
- Compose installation prepares bind-mounted data ownership with the built
  image, removing a manual numeric-uid prerequisite that commonly caused
  first-start failures, retains private access for a non-root operator group on
  later lifecycle commands, and cleans up partial resources when Compose itself
  exits unsuccessfully.
- Interrupted migrations preserve durable evidence and restore the exact
  originally-running legacy service on retry failures. Rollback now restores
  v2.1.4 even when the preserved v2.2 target is unavailable, then blocks unsafe
  automatic re-upgrade until that target is repaired.
- Docker inspection distinguishes confirmed absence from daemon, permission,
  and transport failures so retryable uninstall cannot record false success.
- State and migration evidence is read only from current-user-owned `0700`
  directories and single-link `0600` regular files without following symlinks.
- Documentation no longer instructs users to clone a nonexistent v2.2.0 tag,
  use the retired manual Compose path, or diagnose the managed topology through
  a directly published API port.
- The generated Nginx Authentik route now uses the configured public origin,
  connects `401` to the standard sign-in handler, and returns the outpost's
  refreshed session cookie to the browser while still stripping cookies before
  the translation API.

## [2.1.4] - 2026-07-08

Security follow-up to the deep re-audit (rate-limit hardening for proxy/
reverse-proxy deployments).

### Security
- **Rate-limit bypass via forged `X-Forwarded-For`**: the limiter keyed on the
  FIRST XFF hop, which is client-controlled (standard proxies *append* the
  address they saw — they don't overwrite). In the trusted-proxy
  configurations meant to be production-safe, any client could rotate forged
  first hops and get unlimited fresh rate-limit buckets. The key is now the
  LAST hop — the one entry appended by the trusted proxy that a client cannot
  forge.
- **Proxy mode now defaults `BT_TRUSTED_PROXIES=127.0.0.1/32`**: all API
  traffic arrives via the in-container nginx, so the API previously saw every
  reader as `127.0.0.1` — one shared rate-limit bucket for the whole
  household, where a single aggressive client starved everyone. The
  in-container proxy is trustworthy by construction; per-client limiting now
  works out of the box (override by setting `BT_TRUSTED_PROXIES` explicitly).

### Fixed
- CORS private-LAN matcher now also accepts `127.x.x.x` (beyond `127.0.0.1`)
  and IPv6 `[::1]` origins.

## [2.1.3] - 2026-07-07

Deep-audit follow-up: content fidelity and retry robustness.

### Fixed
- **"Translated" mode permanently stripped the paragraph's markup** (italics,
  bold, links) when toggling back to Original/Bilingual, because restoration
  used plain text. The original inner HTML is now preserved (WeakMap) and
  restored intact; the plain text in `dataset.originalText` stays the hash
  source so cache keys are unchanged.
- **Failed translation batches were silently dropped** while the status bar
  claimed "Retrying…". Transport errors, timeouts and backend error markers
  now re-queue the affected paragraphs for a bounded retry (3 attempts per
  item; drops count toward the honest chapter counter, retries stay pending).
- The client's 90s safety-net timeout was indistinguishable from a deliberate
  abort (mode/language/page change): a genuinely hung request was treated as
  stale work and lost. Timeouts now retry; deliberate aborts just discard.
- **Connection errors never retried**: a single timeout/refused connection
  burned the provider on the first attempt. Transient no-response failures now
  retry once with a short pause before deferring to the fallback provider.
- CJK source text (Chinese/Japanese/Korean) was under-budgeted ~3x by the
  proportional output-token cap (flat 3.5 chars/token estimate) and could
  truncate those translations; token estimation is now script-aware
  (~1.5 chars/token for CJK ranges).
- CORS preflight (`OPTIONS`) requests no longer consume rate-limit budget —
  previously every cross-origin request cost 2x, and a 429 on a preflight
  surfaced as a cryptic CORS error instead of a rate limit the frontend can
  honor.
- A malformed backend response with more translations than requested could
  crash the frontend pump (defensive length guard added).
- `deploy_unraid.sh` recreated the API container without the
  `net.unraid.docker.managed=dockerman` label or autostart entry — the exact
  omission that once caused the container to vanish as an "orphan" (see
  `docs/DEPLOY_UNRAID.md`). The script now matches the doc.

### Changed
- **Alt+T** now also works while the reader iframe has focus (the shortcut is
  attached inside each chapter document).

### Tests
- New checks: CJK token budgeting, OPTIONS rate-limit exemption, and frontend
  regression guards for markup preservation, bounded batch retry, and
  timeout-vs-abort distinction.

## [2.1.2] - 2026-07-02

Reader-formatting and language-picker fixes from real-world reading reports.

### Fixed
- **Whole chapter translated as one giant block**: hierarchy de-duplication
  kept the ANCESTOR when both a chapter wrapper (e.g.
  `<section class="chapter">`, matched via `[class*="chapter"]`) and its
  paragraphs were selected. Dedup now keeps the smallest units and drops
  ancestors; `section`/`article`/`aside` wrappers with block children are
  excluded outright. Regression-tested with the wrapper shape
  Calibre-converted epubs actually ship.
- Oversized elements (>7500 chars — always mis-detected containers) are
  skipped client-side so they can never 413 an entire batch.
- **Language dropdown rendered blank rows until hovered/scrolled** (Chromium
  paint glitch): options inherited the pill's translucent background —
  explicit opaque colors on `option`/`optgroup` fix it.
- Language list is now visibly alphabetical: A-Z group labels lead with the
  English name ("Albanian — Shqip"), so sorting is obvious and native
  type-to-jump works on latin keyboards; top-10 group keeps endonym-first
  ("Español — Spanish").

## [2.1.1] - 2026-07-02

Release-hygiene and UX-truth patch (external deep-audit follow-up).

### Fixed
- **Proxy loader cache-busting**: `loader.js` hardcoded `?v=2.0.0` for the
  CSS/JS assets it loads, so browsers could keep stale UI files across
  releases. The loader now inherits the version from its own injected `?v=`
  query param — version-free by construction.
- **Honest chapter progress in the control bar**: the counter only measured
  the background-prefetch queue, showing "Chapter 0/91" while the visible
  page was actively translating. Progress is now derived live from
  paragraphs processed + in flight + queued (visible AND prefetch), shown in
  both the page and chapter states; rate-limited batches are re-queued
  without being counted.
- `/cache/cleanup` auto-generated token is **no longer logged** — logs show
  only the persisted path (`docker exec <c> cat /app/data/cleanup_token`).
- Batch `source_lang == target_lang` short-circuit now returns the full
  response contract (`backends[]`/`cached[]`).
- SQLite schema default `'MiniMax-M3'` replaced with `'unknown'` (matches the
  release-notes claim; writes always pass an explicit model).
- Release notes renamed `RELEASE_NOTES_2.0.0.md` -> `RELEASE_NOTES_2.1.0.md`
  (the content describes the 2.1.0 hardening sprint).

### Added
- `BT_MAX_UPSTREAM_INFLIGHT` — process-wide cap on in-flight LLM calls
  (default 0 = unlimited). Bounds total GPU/API pressure independently of the
  per-request `BT_MAX_CONCURRENT` (worst case was 8 threads x 2 = 16 calls).
- `BT_HEALTH_DETAILS=false` hides backend names/latency from unauthenticated
  `/health` when a token is configured (`/ping` stays the bare liveness probe).
- nginx: 3 MB body cap on `/bt-api/` (CWA uploads keep unlimited).

### Changed
- Token comparisons use `hmac.compare_digest` (constant-time).
- Entrypoint ownership repair is now conditional and non-recursive (only when
  appuser lacks write access; no `-R` over host appdata).
- `docker-compose.yml` no longer publishes the direct API port 8390 by
  default in proxy mode (same-origin `/bt-api` is the supported path).
- CI `npm audit` covers dev dependencies (jsdom is the only dependency and
  `--omit=dev` audited nothing).

## [2.1.0] - 2026-07-02

Production-hardening release: security audit fixes (Hermes sprint) plus
review fixes on top.

### Fixed
- **Container crashed with a root-owned bind-mounted data dir** (every real
  deployment): the non-root gunicorn could not open the SQLite DB. The
  entrypoint now chowns `/app/data` before dropping privileges.
- **Fallback cache poisoning residue**: translations produced by the fallback
  provider were cached under the primary model's key. Writes now use the
  model that actually served the text; lookups probe primary then fallback
  keys, so outage-era work is never re-paid.
- Cleanup-token auto-generation now persists the token when the token file
  exists but is empty.
- `/stats` reported `db_size_mb: 0.0` under WAL (now sums `-wal`/`-shm`).
- `source_lang == target_lang` no longer spends an LLM call (echo passthrough).
- Cache keys are scoped by model, so switching `LLM_MODEL`/provider never
  serves stale translations from the previous backend. Existing cache entries
  (model-less keys) cold-miss once and re-warm naturally.

### Added
- Non-root API: gunicorn runs as `appuser` via gosu (nginx keeps root for the
  listen port); `LLM_API_KEY` is no longer baked as an image ENV.
- `BT_TRUSTED_PROXIES` CIDR allowlist for X-Forwarded-For (spoof-safe
  replacement for the dev-only `BT_TRUST_PROXY=true`).
- `BT_MAX_CONTENT_LENGTH` (default 2 MB) WSGI-level request cap with a JSON
  413 handler; sized for 50-paragraph CJK batches.
- `/cache/cleanup` always requires auth; when `BT_API_TOKEN` is unset a token
  is auto-generated, persisted (0600) and logged once.
- `/translate/batch` returns per-paragraph `backends[]` and `cached[]`
  attribution; `/stats` exempt from rate limiting (still behind auth).
- CI: pip-audit + npm audit dependency gates, Docker build smoke test,
  `scripts/audit-deps.sh`; `test_hardening.py` suite.
- Private LAN IPs replaced with placeholders across public docs/scripts.

## [2.0.0] - 2026-07-02

### Added
- **100+ target languages** (was 34), mirroring Gemma 4's pre-training
  coverage. The picker shows the 10 most-spoken languages first, then all
  other languages A–Z with native names (endonyms); native select type-to-jump
  works as search. Browser-language default mapping expanded to ~45 locales.
  Frontend and backend language sets are test-enforced to stay identical.
  README documents Gemma 4 as the default/base model and the honest quality
  tiers (35 first-class languages vs the wider pre-trained set).
- **Proxy-injection mode** — the recommended install. Set `CWA_UPSTREAM` and the
  container proxies CWA on `BT_PROXY_PORT` (default `8080`), injecting a single
  `<script>` tag into reader pages. Stock CWA image, no template mounts, no CORS
  (same-origin `/bt-api`), survives CWA updates. New files: `static/loader.js`,
  `proxy/nginx.conf.template`, `docker-entrypoint.sh`.
- Request-size caps: `BT_MAX_BATCH_PARAGRAPHS` (default 50) and
  `BT_MAX_PARAGRAPH_CHARS` (default 8000); oversized requests are rejected with
  `413` instead of triggering unbounded LLM work.
- Configurable CORS: `BT_ALLOWED_ORIGINS` (comma-separated exact origins) and
  `BT_ALLOW_PRIVATE_LAN` (default `true`: localhost/RFC1918 origins allowed).
- `BT_TRUST_PROXY` — opt-in rate limiting by the first `X-Forwarded-For` hop
  behind a trusted reverse proxy.
- `BT_CACHE_MAX_ENTRIES` — optional cap on the SQLite cache with oldest-first
  eviction.
- `VERSION` file as the single version source; version reported in `/health`.
- GHCR release workflow (`.github/workflows/release.yml`): multi-arch
  (amd64/arm64) image published on `v*` tags (GitHub only).
- 20 new self-contained test assertions (context prompt format, caps, cleanup
  validation, cache normalization, hit counting, provider attribution, CORS).

### Fixed
- **Context-aware translation** (`BT_CONTEXT_WINDOW`) was broken: the batch
  prompt embedded Python list reprs (`['para one', ...]`) between segment
  markers. Context is now one plain-text `[CONTEXT]` block placed before the
  first `@@SEG@@` marker.
- Cache keys are now whitespace-normalized, so the single and batch endpoints
  share entries — the same paragraph is never translated (and paid for) twice.
- `hit_count` / `/stats` `total_hits` now reflect real cache hits (previously
  the count was reset to 1 on every write and never incremented).
- `/cache/cleanup` validates `days` (integer 1–3650); a negative value
  previously deleted the entire cache.
- Batch results now report the provider that actually served each paragraph
  (the fallback when the primary failed), not the configured primary.
- `Retry-After` and `X-Request-ID` are exposed to cross-origin JS via
  `Access-Control-Expose-Headers`.
- Proxy mode passes through the upstream `X-Forwarded-Proto` (map with
  `$scheme` fallback), so HTTPS sessions behind SWAG/Traefik/NPM keep secure
  cookies working. Verified against a real SWAG + Cloudflare deployment.

### Changed
- `docker-compose.yml` ships proxy-injection mode by default and pins CWA to
  `v4.0.6` (tested version) instead of `latest`.
- The container entrypoint supervises gunicorn (+ nginx in proxy mode) and
  exits if either dies, so the restart policy recovers a half-dead container.
- Versioning unified to SemVer `2.0.0` across `VERSION`, `package.json`, the
  UI (`BT_UI_VERSION`), and cache-bust query strings.

### Removed
- **Breaking:** legacy API-key loading from `auth.json`, `.env` parsing, and
  the `MINIMAX_API_KEY` fallback. Set `LLM_API_KEY` (and
  `LLM_FALLBACK_API_KEY`) instead.
- **Breaking:** hardcoded CORS whitelist entries (a personal domain and the
  `192.168.0.x` subnet). Use `BT_ALLOWED_ORIGINS` / `BT_ALLOW_PRIVATE_LAN`.

### Documentation
- README restructured around the proxy-injection install; bind-mount documented
  as the advanced/development path with its drift caveat.
- `docs/DEPLOY_UNRAID.md`: documented running the API as a proper
  **Unraid-managed** container (the `net.unraid.docker.managed=dockerman` label +
  `/var/lib/docker/unraid-autostart` entry + the Docker template), so it's treated
  as a first-class container and starts with the array — instead of a bare
  `docker run` that Unraid can treat as an orphan and remove. Fixed the
  "Update the Backend API" steps: `docker restart` does **not** load a rebuilt
  image, so the container must be recreated (the `/app/data` bind mount keeps the
  SQLite cache). Reframed the doc's intro as a worked example (substitute your own
  host/paths) rather than one specific machine.
- `my-book-translator-api.xml` (Unraid template) now exposes the full env surface
  (`BT_CONTEXT_WINDOW`, `BT_MAX_TOKENS`, `BT_BATCH_MAX_TOKENS`) so every tunable is
  editable from the Unraid UI.

## [1.4.0] - 2026-07-01
UI version marker: `2026-07-01-compact-bar-v1`.

### Changed
- **More compact control bar + tighter status copy.** With the flicker fixed
  (1.3.3), the status zone's stability no longer needed a wide fixed reservation:
  shrank `#bt-status` from a fixed `230px` to `140px` (the status strings are now
  short enough that this fits every locale without truncating, verified by
  measuring against the actual font). The bar is ~90px narrower while translating.
- Shortened and tightened the status strings across all locales: e.g.
  "Translating current page…" → "Translating…", "Preparing next paragraphs… N/M"
  → "Chapter N/M" (which is also more precise — it shows exact progress), "⚠ Error
  — click to retry" → "⚠ Retry", "Rate limited — waiting Ns…" → "Waiting Ns…".
  Status text is slightly lighter (weight 500) for a cleaner look.

## [1.3.3] - 2026-06-30
UI version marker: `2026-06-30-bar-flicker-fix-v1`.

### Fixed
- **Control bar rapidly blinking/flickering while a translation is actively in
  progress.** Root cause: the position-based page-turn detector polls every
  350ms for "did the first visible paragraph change" as a proxy for page
  navigation. Inserting a bilingual translation block under a paragraph
  increases that paragraph's rendered height, which reflows the layout and can
  shift which paragraph counts as "first visible" — with no real page turn
  involved. That false positive forced a full `newGeneration()` reset (hides
  the status pill) immediately followed by a fresh `translateCurrentPage()`
  (shows it again) — and because the plugin's own rendering kept shifting the
  layout throughout an active translation pass, this repeated on essentially
  every poll tick for as long as work was in progress, i.e. exactly the
  "blinking fast while a job is running" behavior reported (two rounds of
  animation/width tuning in 1.3.1/1.3.2 did not touch this — it was a genuine
  logic bug, not a CSS/timing issue). Fixed by gating the position-based poll
  on being genuinely idle (`!isTranslating && !isPrefetching`); real
  navigation while work is in flight is still caught immediately via the
  epub.js `relocated`/`rendered` hooks, which don't depend on visual position
  at all. Added a second line of defense: even while idle, a new position must
  be observed on two consecutive polls (~700ms apart) before being accepted,
  guarding against any other transient layout blip.
- Added a regression guard in `test_frontend.js` that locks the fix's source
  pattern in place (a full behavioral reproduction needs a real layout engine
  — jsdom does not compute live reflow from DOM changes).

## [1.3.2] - 2026-06-30
UI version marker: `2026-06-30-status-bar-width-fix-v1`.

### Fixed
- **Control bar visibly expanding/contracting in width.** `#bt-status` (the
  spinner+text zone) was sized with `max-width: 230px` — a *cap*, not a fixed
  size — so it shrink-wrapped to whatever status string was currently showing.
  Cycling between "Translating current page…", "Preparing next paragraphs… N/M",
  and "✓ Ready" (different lengths) made the whole pill resize every time the
  text changed, on top of the 1.3.1 progress-fill fix (a separate issue inside
  the same bar). Changed to a fixed `width: 230px` — the box now reserves
  constant space regardless of which status is showing; `#bt-status-text` still
  ellipsis-truncates anything that doesn't fit, identical to before.

## [1.3.1] - 2026-06-30
UI version marker: `2026-06-30-progress-bar-fix-v1`.

### Fixed
- **Jittery "Translating current page…" progress indicator.** The indeterminate
  state animated a fixed-width (35%) fill block sliding edge-to-edge inside the
  pill via `margin-left`, clipped by the pill's rounded `overflow: hidden` corners.
  Because the visible portion of that block shrank/grew as it slid past the
  corners, and the 1.1s loop snapped hard back to the start each cycle, it read as
  fast, distracting "wide/narrow" jitter — exactly what was reported. Replaced with
  a calm full-width opacity breathe (1.8s, no position or width change at all), so
  there's nothing to clip or snap. Applies to every state that reuses the
  indeterminate look (translating, retrying after a transient error).

### Changed (production-readiness audit — security, env vars, install, CI, docs)
- **Security:** scrubbed a committed Gitea PAT from `package.json`'s
  `repository.url` (was a live credential in git history); `.gitignore` now
  excludes `.env` / `auth.json` / `*.b64`.
- **Env vars made to actually work:** `PORT` was declared (Dockerfile `ENV`, docs)
  but never read anywhere — gunicorn and the dev `app.run()` fallback both
  hardcoded `8390`. Wired it through both (verified end-to-end on an isolated test
  container: remapped port, healthcheck followed it, graceful shutdown ~1s).
  Removed `prefetchPages` — declared in `read.html`'s `window.BOOK_TRANSLATOR` but
  never read by `translator.js`. Documented 7 previously-undocumented-but-working
  vars: `BT_MAX_TOKENS`, `BT_BATCH_MAX_TOKENS`, `BT_RATE_LIMIT_PER_MINUTE`,
  `BT_RATE_LIMIT_RETRY_AFTER`, `DB_PATH`, `PORT`, `MINIMAX_API_KEY`.
- **Install path fixed:** README + `install_unraid.sh` pointed at a nonexistent
  `raw.githubusercontent.com/username/...` URL (`curl | bash` to a 404).
  Re-pointed installation around "clone the repo, then run locally";
  `install_unraid.sh` now copies its own bundled overlay files instead of trying
  to download them. `my-book-translator-api.xml` pointed `Repository` at
  `ghcr.io/username/book-translator-api:latest` — never published, contradicting
  every other deploy path in the repo (which all build `local/book-translator-api`
  locally). Fixed, and de-duplicated: `install_unraid.sh` had a second, drifted
  copy of this XML embedded inline (how the `ghcr.io` bug happened in the first
  place) — it now copies the one canonical file.
- **Portability:** `benchmark.py` / `benchmark_realistic.py` / `test_endpoints.py`
  / `test_ratelimit.py` hardcoded a specific homelab LAN IP; switched to a
  `BENCHMARK_URL` env var (default `127.0.0.1:8390`). `test_endpoints.py` also
  called a `/prefetch` route that no longer exists (404) — replaced with `/ping`.
  `deploy_unraid.sh` / `verify_unraid.sh` labeled as personal example scripts,
  host/user now overridable via env vars instead of hardcoded.
- **Docs/metadata:** removed fabricated benchmark numbers from the README,
  replaced with instructions to run the included benchmark scripts against your
  own deployment. `package.json` license `ISC` → `MIT` (matches `LICENSE`),
  version synced, author/copyright name filled in. Added
  `docs/DEVELOPMENT.md` test-matrix instructions and
  `.github/workflows/ci.yml` running the existing self-contained suites on
  push/PR (Gitea Actions is enabled on this repo).

Verified: `py_compile` on every changed `.py`, `node -c`, full backend suite
(18/18) and the jsdom frontend suite still pass, every shell script passes
`bash -n`, the XML template parses, and a real isolated Docker build/run/stop
on the homelab (separate tag/port/container, fully cleaned up) confirmed
`PORT` + `/ping` + graceful shutdown work end-to-end.

## [1.3.0] - 2026-06-30
UI version marker: `2026-06-30-speed-profile-v1`.

### Changed
- **Proportional output-token cap.** `max_tokens` per LLM request is now scaled to
  the input size (`input_tokens × BT_OUTPUT_TOKEN_FACTOR + BT_OUTPUT_TOKEN_FLOOR`,
  clamped to the existing ceilings) instead of always sending 4096/8192. This stops
  a rambling/stuck local model from generating thousands of tokens for a short
  paragraph — the main driver of the 8–20s cold latencies and 120s vLLM read
  timeouts — without truncating legitimate translations (factor 2.0 is generous).
- New env vars `BT_OUTPUT_TOKEN_FACTOR` (default `2.0`) and `BT_OUTPUT_TOKEN_FLOOR`
  (default `256`). Backend-only change; tests cover the cap (proportional, clamped,
  floored, monotonic).

### Fixed
- **False "unhealthy" container.** The Docker healthcheck hit `/health`, which runs a
  real LLM generation probe; while vLLM is busy that probe queues and exceeds the 4s
  healthcheck timeout, so the container was flagged unhealthy even though it was
  serving translations. Added a lightweight `/ping` endpoint (no LLM) and pointed the
  healthcheck at it; `/health` stays as the deep probe for humans.

### Deployed (Unraid, 2026-06-30)
- Verified-stable runtime env: `BT_BATCH_SIZE=3`, `BT_BATCH_MAX_TOKENS=1200`,
  `BT_MAX_TOKENS=640`, `BT_TIMEOUT=60`, `BT_MAX_CONCURRENT=1`, `BT_CONTEXT_WINDOW=1`.
  These keep each vLLM call short enough to finish within the timeout under ~8-way
  contention, preventing the "all slots stuck generating to max_tokens" runaway that
  was making cold translations time out. `deploy_unraid.sh` updated to these values
  and to the correct repo path (`/mnt/user/appdata/book-translator-api`).
  Result: cold single-paragraph ~0.3s, 5-paragraph batch ~2.5s server-side.

## [1.2.1] - 2026-06-30
UI version marker: `2026-06-30-rate-limit-backoff-v1` (backend/frontend rate limit improvements).

### Added
- **Frontend translation queue**: All translation requests now go through a single scheduler to enforce `BT_CLIENT_MAX_INFLIGHT` (default 1) and pause background prefetching during active page translation.
- **Graceful Rate Limiting**: Frontend now parses `Retry-After` JSON and headers. If the backend hits the 429 rate limit, the frontend pauses its queue without showing a fatal error, updates the UI status to "Rate limited — waiting Ns...", and resumes seamlessly.
- **Backend JSON 429 response**: The rate limiter now returns `{"error": "rate_limited", "retry_after": N}` along with `Retry-After` HTTP headers.
- **Rate Limit Environment Variables**: `BT_RATE_LIMIT_PER_MINUTE` (default 120) and `BT_RATE_LIMIT_RETRY_AFTER` (default 10) configurable limits.

## [1.2.0] - 2026-06-30
UI version marker: `2026-06-30-ui-polish-v1`.

### Fixed
- **Settings gear opened no visible menu.** The popover was a child of the control
  bar, which uses `overflow: hidden` to clip the progress bar — so the menu (drawn
  above the bar) was clipped away. The menu is now a body-level fixed popover.
- **Bilingual translation looked "glued" to the original and had no colour.** Parent-page
  CSS does not cascade into the EPUB.js iframe, so the `.bt-translation` class was unstyled
  inside the reader. The plugin now injects its translation stylesheet directly into the
  iframe document (with light/dark/sepia theme detection), restoring clear spacing, a blue
  tint, a left border, and a subtle background — all theme-safe via CSS variables.
- **Headings/subtitles** ("Chapter Two", section titles, centered epigraphs/quotes) are now
  reliably translated and rendered with a dedicated `.bt-heading-translation` style (centered
  when the original is centered) instead of being glued to the original.

### Changed
- `getTranslatableElements(doc)` is the canonical selector: adds `blockquote` and
  `epigraph`/`quote`/`verse` classes, excludes plugin UI (`#bt-bar`/`#bt-menu`/`#bt-toast`,
  `.bt-translation`, `.bt-loading`), preserves standalone TOC links and their `href`.
- Settings menu now shows: header + UI version, current mode and target language, a
  persisted background-prefetch toggle, a "retry current page" action, cache-clear actions,
  and live debug info (queue length, generation, last trigger reason). Closes on outside
  click and Escape.
- Bilingual rendering is idempotent: it restores inline-replaced text before inserting,
  updates the existing translation child instead of duplicating, and survives 10+ mode
  cycles / page turns / chapter changes without stacking blocks.

## [1.1.1] - 2026-06-30
### Fixed
- **Deployment sync (Unraid):** CWA container was serving the old bundled `translator.js` instead
  of the overlay files because the container lacked file-level bind mounts. Container recreated
  with the correct mounts from the Unraid XML template. Overlay and container now serve identical
  files (verified by SHA-256 hash match).
- **Version marker bumped to `2026-06-30-opus-deploy-sync-v1`** — a brief toast is shown on load
  so users can confirm the correct JS version is running without opening DevTools.
- **Cache-busting query strings** added to `read.html` asset URLs
  (`?v=2026-06-30-opus-deploy-sync-v1`) so browser caches are bypassed after upgrades.

### Documentation
- Rewrote `docs/DEPLOY_UNRAID.md` to document the real architecture: file bind mounts via the
  Unraid XML template, the `/mnt/user/appdata/calibre-web-automated/overlay/` deploy target, and
  why `docker restart` alone is insufficient if template mounts change.
- Rewrote `docs/TROUBLESHOOTING.md` with verified steps for every known issue.

## [1.1.0] - 2026-06-30
### Added
- **Context-Aware Translation (`BT_CONTEXT_WINDOW`, default 0):** option to send previous/next paragraphs to the LLM to improve literary quality and pronoun accuracy.
- **Unraid deployment & verification automation:** created `deploy_unraid.sh` and `verify_unraid.sh` for safe script and backend upgrades with automatic backups.
- **Build/Version indicator:** Version `2026-06-30-chapter-auto-v1` logged to console and displayed in the settings menu.

### Fixed
- **Chapter-Change Auto-Translation:** Resolved bug where navigating from chapter 1 to chapter 2 sometimes didn't auto-translate. Built a unified `scheduleTranslate` debouncing strategy and iframe document identity tracking.
- **UI status messages:** Unified and improved status text (`✓ Ready`, `Preparing next text…`) adapting cleanly to dark/sepia themes.

## Legacy notes retained from the initial 1.x development log
### Added
- Multi-provider support directly from environment variables.
- Integration for OpenRouter and DeepSeek via standard `requests`.
- `LLM_PROVIDER`, `LLM_MODEL`, and `LLM_API_KEY` environment variables.
- Optional fallback provider (`LLM_FALLBACK_PROVIDER` / `_MODEL` / `_API_KEY`).
- Tunables `BT_TIMEOUT` and `BT_MAX_CONCURRENT` (default 2) for slow local models.
- **Batched-prompt translation (`BT_BATCH_SIZE`, default 5):** several paragraphs
  are translated in a single LLM call — dramatically faster on slow local models —
  with a transparent per-paragraph fallback if the segmented reply can't be parsed.
- **Optional API auth (`BT_API_TOKEN` + `X-BT-Token`)** for setups exposed beyond the LAN.
- Docker `HEALTHCHECK` hitting `/health`.
- Self-contained backend test (`test_translation.py`) using a mocked LLM — no live server.
- Standardized GitHub/Gitea templates and community health files.
- **Reworked control bar (bottom-center):** live status with spinner, a chapter
  progress bar + `done/total` counter, a `✓ Done` state, and a clickable
  `⚠ Error — retry` state.
- **Settings menu (⚙):** toggle whole-chapter pre-translation, clear this
  language's cache, clear all cache, and a cached-entry count.
- **Persistent client cache** in `localStorage` per language (survives page
  turns and reloads); switching language restores that language's work.
- `Alt+T` keyboard shortcut to cycle translation mode.

### Changed
- Refactored `translator.py` architecture to use `requests` over `urllib`.
- Swapped background `_translate_paragraphs` processing to use concurrent `ThreadPoolExecutor` fetching.
- Upgraded default Gunicorn execution strategy to `1 worker / 8 threads` to prevent memory drift across application states.
- **Visible-first translation:** the on-screen page is translated one paragraph
  at a time and painted progressively; the rest of the chapter fills in afterward
  as a low-priority, preemptible background pass that pauses for the visible page.
- Page/chapter turns now preempt stale prefetch and auto-translate the new page.
- Control-bar styling moved into `translator.css` (class-driven); translation
  text now inherits the reader's light/dark/sepia theme instead of a hardcoded colour.

### Fixed
- Translation errors/empties are no longer shown as stuck text nor cached
  client-side, so transient local-LLM failures retry instead of sticking.
- Client paragraph hashing upgraded from 32-bit to a 53-bit hash (cyrb53) to
  avoid collisions showing the wrong cached translation in long books.
- `getParagraphs()` ancestor de-dup is now O(n) via a Set (was O(n²) — janky on
  big chapters); `getVisibleParagraphs()` reuses that same canonical set.
- Cache DB collisions (Database is Locked) resolved by enabling `PRAGMA busy_timeout=5000` and minimizing read locking.
- Resolved memory leakage in Rate Limiter dictionary by implementing an hourly background cleaner.
- Mitigated negative JS hash generation limits by enforcing strict unsigned zero-shifted bits.
- `docker-compose` injected the JS/CSS from `./static` (was a non-existent `./overlay` path);
  added `host.docker.internal` + `BT_LOCAL_URL` so `provider=local` reaches the host LLM.

## [1.0.0] - 2026-06-25
### Added
- Initial bilingual translation overlay release.
- SQLite SHA-256 fallback cache system.
- Light/Dark mode integration with CWA internal iframe rendering.
- `translator.js` client logic for dynamic DOM injection.

