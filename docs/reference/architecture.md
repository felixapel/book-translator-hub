# Architecture Overview

This document details the architecture of Book Translator Hub.

## Architecture decisions

The indexed [architecture decision records](../decisions/README.md) preserve
the security, release, cache and deployment rationale, including superseded
decisions.

## Overview

Book Translator Hub operates as a decoupled overlay in front of a stock
reader. Reader connectors isolate upstream-specific routes, DOM and
authentication from the translation/cache/provider core. There are four
deployment profiles:

1. **Universal hub (`btctl`, recommended).** One non-root container runs a
   distinct API process per enabled reader plus one namespaced nginx
   listener per reader. APIs bind only to loopback and use separate databases,
   session keys, connector IDs and cookies. `BT_ENABLE_CWA` and
   `BT_ENABLE_KAVITA` enable either or both without changing the image. Any
   child exit stops the complete container. This simplifies deployment at the
   cost of one shared compromise and restart boundary. See
   [ADR-015](../decisions/ADR-015-universal-reader-hub.md).
2. **External reverse-proxy integration (not managed or certified).** An
   operator-controlled proxy may front the stock reader and inject the loader,
   but direct routing to an API role is outside the managed topology. It must
   preserve the exact HTTPS, same-origin, session, header-stripping and browser
   acceptance boundary before it can be promoted. See
   [ADR-019](../decisions/ADR-019-managed-proxy-boundaries.md).
3. **Managed split profile (`btctl`, advanced isolation).** Two isolated non-root
   containers run the same release image with `BT_ROLE=proxy` and
   `BT_ROLE=api`. nginx sits in front of a **stock** CWA or pinned Kavita
   instance (`BT_READER_UPSTREAM`). HTML responses get a
   single `<script src="/bt-static/loader.js">` tag injected before `</head>`;
   `loader.js` self-guards to one certified reader route and loads the overlay.
   CWA uses its `/read/` EPUB route and iframe/EPUB.js adapter. Kavita
   `0.9.0.2`, `0.9.1.4` and `0.9.2.0` have separate exact contracts for the
   `/library/:libraryId/series/:seriesId/book/:chapterId` route and top-level
   `.book-content` adapter; see the [compatibility matrix](compatibility.md).
   The `0.9.1.4` native account/broker fixture is isolated-container coverage;
   `0.9.1.4` OIDC login is separately browser-accepted. The API is
   reachable same-origin under `/bt-api/`, so CORS never applies. Because only
   one tag is injected instead of maintaining a reader fork, upstream template
   updates become explicit compatibility events. See `proxy/nginx.conf.template`
   and `docker-entrypoint.sh`.

   In managed native-reader mode, raw reader proof is forwarded only to exact
   `POST /bt-api/session`. `reader_session.py` forwards only selected CWA
   cookies and ignores ambient cookies, or accepts a Kavita
   native access bearer, or exact Kavita OIDC cookie chunks and validates the
   pinned account endpoint. CWA cookies that name a user are probed one at a
   time, so the tenant follows the CWA user id rather than the rotating cookie
   value (see [ADR-020](../decisions/ADR-020-stable-cwa-reader-identity.md)).
   It persists none of that proof. The response is a
   random, HttpOnly, SameSite-strict plugin cookie valid for at most five
   minutes and bound to connector, origin, proxy-observed address and
   User-Agent. Ordinary API locations remove Authorization and reduce cookies
   to that plugin cookie. `BT_PUBLIC_ORIGIN` fixes the forwarded host/scheme;
   inbound forwarding headers are discarded, the observed peer becomes the
   only forwarded client hop, and reader uploads have an operator-configurable
   finite body cap.
4. **Community Applications combined profile (listing-gated).** One non-root
   container runs `BT_ROLE=all`, exposes only its proxy port and serves API port
   `8390` on loopback only. This is production-supported only when the searchable
   listing pins a certified immutable image digest and the host matches the
   [documented CWA-only boundary](../install/community-applications.md).
   Kavita uses the universal hub or split `btctl` profile.

`overlay/read.html` remains a legacy development fixture for investigating CWA
template compatibility. Mounting it into CWA and publishing the API
cross-origin is not a supported production installation method.

The hub preserves the logical proxy/API boundary in separate processes and
reader namespaces. The split profile places those processes in separate
containers when stronger containment or Authentik direct API routing is needed.

```
Browser ──► proxy role (:8080) ──► stock reader (CWA :8083 / Kavita :5000)
                │
                ├── /bt-api/session ──► native proof validation
                └── /bt-api/* ──► API role (:8390) ──► LLM provider
                                         │
                                         └── SQLite volume (/app/data)
```

## Runtime engines

Two runtime images are built from the same exact source and serve the same
roles (`api`, `proxy`, `all`, `hub`), ports, browser contract and versioned
`bt-admin` image ABI. Both front the reader with the same nginx proxy:

- **Rust** (`Dockerfile.rust`) is Python-free. A Rust binary serves the API and
  `bth-hub` supervises the hub. Fresh managed installs from a major-3 checkout
  build and run it.
- **Python** (`Dockerfile`) runs the API under Gunicorn and the hub under
  `hub_runtime.py`. It serves the v2.5 maintenance line, installs that
  originated on v2 until they convert, `adopt`, and the Community Applications
  image until a separate Rust publication is approved.

`btctl` selects the engine of a fresh install from the checkout's release
identity and the engine of an existing install from its records, never from
the environment; see [runtime engine selection](../install/btctl.md#runtime-engine-selection).
v2-origin installs convert with the journaled `switch-engine` and
`rollback-engine` pair. Reference parity, a Python-vs-Rust differential and
cross-engine storage round trips keep the engines behaviorally equivalent; see
ADR-022 to ADR-026 and the
[Rust runtime parity contract](../maintainers/rust-runtime-parity.md).

## Deployment control plane

`btctl` validates a strict environment file and derives an immutable local
image identity from the reader type, `VERSION`, and the clean checkout SHA.
CWA and Kavita use distinct local image repositories so concurrent connector
instances cannot move each other's immutable tag. The deterministic `plan`
declares every resource and its ownership before Docker is touched. Lifecycle
state is private, atomic, schema-versioned, and contains no secrets. This
separates source, configuration, mutable translation data, and backups so an
update of one cannot silently replace another.

Both runtime roles also join the external reader network, so their Docker
container names are intentionally not used for the authenticated internal hop.
The proxy targets `translator-api` and the API trusts `translator-proxy`; those
aliases exist only on the owned private network.

The Compose adapter writes a private JSON-form Compose document (JSON is a
Compose-compatible YAML subset), validates it with the local Compose plugin,
and starts only the two translator services. Live image IDs, installation
labels, networks, health, and port bindings must match before state is
committed. Recovery adoption is read-only with respect to Docker and requires
the same pre-existing evidence. Migration recovery performs that adoption
before it can preserve or rename a target tree, so a crash after runtime start
cannot detach an active API container from its bind source.

## Component Breakdown

### Frontend (`loader.js` and `translator.js`)

- **Bootstrap and session exchange**: `loader.js` validates the server-owned
  browser contract and exact current route before exchanging native reader
  proof or loading overlay assets. It observes SPA history changes and remains
  inert on Kavita manga/PDF and unrelated pages.
- **Reader adapters**: CWA uses iframe document checking and `epub.js`
  rendition hooks (`relocated`, `rendered`). Kavita discovers only the current
  `.book-content`, derives book/chapter cache scope from numeric route segments,
  observes Angular DOM replacement and tears down on navigation.
- **Floating Controls & Language UX**: Draggable floating translator interface with boundary
  clamping and persistent geometry (`localStorage.bt_pos`). Automatic source language detection
  parsed from book metadata and DOM/HTML attributes, with a per-book manual override in Settings. Interactive
  target language dropdown with directional arrow (`→`) rendered directly on the floating bar,
  bi-directionally synchronized with the Settings dialog.
- **Translation Management**: Prioritizes paragraphs intersecting the reader's
  clipped viewport, sends bounded batches, and renders completed paragraph
  translations. It schedules bounded forward lookahead only when enabled.
  Provider, model, network and cache state determine observed latency. Only
  explicit pre-provider admission `429`s are replayed automatically.
- **Reading stability**: CWA projects individual text fragments into the outer
  clipped viewport, preserves a visible source paragraph during DOM updates,
  and distinguishes its own scroll correction from user navigation. Duplicate
  rendition events do not reset active work. Source mutations invalidate
  discovery, and responses apply only to connected, unchanged source nodes.
  Provider-policy bootstrap has a bounded deadline and fails closed before
  any book text can be submitted.
- **Client Cache**: Uses in-memory state and `localStorage` language, style, and
  toolbar-position preferences. Translation mode resets to OFF on every book
  entry and page reload, including when older mode preferences remain in
  browser storage.
  The managed browser contract does not enable browser persistence of
  translated text. Keys include release, languages, book, chapter, stable DOM
  position and glossary revision so repeated text in different literary
  contexts cannot collide. Successful glossary edits invalidate the affected
  book's browser translations using opaque revision markers shared by tabs;
  the markers contain no book or glossary text and are retained across tabs
  to reject stale writes, even for memory-only readers. Clear all cache removes
  the markers and invalidates other open tabs. Clear intent blocks stale cache
  writes until completion; readers can reconcile an interrupted clear and
  refresh once without treating removed markers as new glossary edits. On
  reader activation or glossary edit, markers older than 90 days (including
  old unversioned markers) or a
  full marker inventory trigger a browser-cache reset so stale revision-zero
  entries never become eligible again. EPUB export selects cached
  translations from the current chapter in document order. When the reader
  requests an export, the overlay checks the authenticated API's current
  limits before offering to translate missing paragraphs. It groups whole
  paragraphs by count, Unicode character count and serialized UTF-8 request
  size. Each part of a multipart export requires a separate download action.
  A paragraph that cannot fit alone stops the export without truncating text.
  Upgrade the API before the overlay in split installations. If limit
  discovery fails, reading still works and the reader can retry export.

### Backend (`book-translator-api`)

The file names below are the Python reference implementation. The Rust
runtime in `rust-runtime/` implements the same contracts, checked by
reference parity.

- **Authentication & Admission (`auth.py`, `reader_session.py`)**: Fails closed in token,
  managed reader-session, legacy CWA-session, or trusted-forwarded mode before
  cache/provider work. Enforces strict client pre-auth rate limits (`BT_AUTH_RATE_LIMIT_PER_MINUTE`)
  and inflight bounds (`BT_AUTH_MAX_INFLIGHT_PER_CLIENT`). Native reader proof is isolated to exchange; opaque
  sessions are in-memory, bounded and short-lived. Subjects become connector-
  scoped hashes and never expose upstream user ids to cache or metrics.
- **Flask Server (`server.py`)**: Exposes translation endpoints `/translate`,
  `/translate/batch` and SSE streaming `/translate/stream`, per-book
  `/glossary` and `/feedback` endpoints, `GET /export/limits`,
  `POST /export/epub`, and metrics and health
  probes. The bundled overlay uses `/translate/batch`; `/translate/stream` and
  `/translate` serve API clients. Only shallow
  liveness/readiness routes bypass authentication. Observability uses a fixed
  schema for HTTP classes and bounded auth, admission, provider, deadline, and
  partial-batch outcomes; it never creates labels from request or book data.
- **SQLite Cache (`cache.py`)**: Schema v2 keys include tenant, book, chapter,
  provider, model, prompt/protocol fingerprint, group context, languages, and
  source hash. Source paragraphs and raw tenant/book/chapter identifiers are not
  stored. TTL/cap are mandatory and group hits are atomic, so cached paragraphs
  cannot alter the context seen by a later provider call.
- **LLM Client (`translator.py`)**: Multi-provider wrapper that supports batch
  translation prompts with dynamic context windows (`BT_CONTEXT_WINDOW`).
  Stable document-order grouping is bounded by paragraph count and an optional
  deterministic source-token budget; fixed provider-attempt and `429` counters
  allow operators to evaluate request reduction without content-derived labels.
  Named cloud adapters own fixed HTTPS endpoints and server-side credentials;
  `local` and public `openai-compatible` endpoints are explicit alternatives,
  not mandatory fallback layers. The hub may inherit one provider policy for
  both readers or apply isolated per-reader overrides.
  Remote fallback providers require explicit consent on each request; requests
  with different consent policies never share cache lookup or in-flight work.

