# Configuration reference

Managed operators should copy the template for their topology outside the
checkout and edit only that copy. The recommended universal topology uses
[`.env.hub.example`](../../.env.hub.example); the advanced split topology uses
[`.env.example`](../../.env.example). `btctl` validates the file, derives
internal role settings and redacts secrets from its output. Never commit the
edited file.

Set `BT_TOPOLOGY=hub`, `BT_ENABLE_CWA` and/or `BT_ENABLE_KAVITA`, then provide
each enabled reader's `BT_<READER>_PUBLIC_ORIGIN`, `READER_UPSTREAM`,
`READER_CONTAINER`, `READER_NETWORK`, `READER_VERSION`, `AUTH_PROFILE`,
`READER_CONNECTOR_ID` and `PUBLISHED_PORT`. Hub authentication is exactly
`reader-session`; Authentik-forwarded identity remains split-only.

Hub public origins are exact HTTPS origins. The managed same-origin proxy does
not need a CORS exception. If a low-level cross-origin client is deliberately
configured, list every allowed origin exactly in `BT_ALLOWED_ORIGINS`; private
addresses, subnets and wildcards are never granted automatically. Cookie-backed
unsafe browser writes require the exact `BT_PUBLIC_ORIGIN` request origin.

Shared `LLM_*`, `BT_LOCAL_URL` and `BT_LOCAL_ALLOWED_IPV6` values apply to every enabled reader. A
present `BT_CWA_LLM_*`/`BT_CWA_LOCAL_URL` or
`BT_KAVITA_LLM_*`/`BT_KAVITA_LOCAL_URL` replaces the corresponding shared
value for only that reader. Present empty secrets deliberately clear inherited
secrets. `BT_MAX_CONCURRENT` and `BT_MAX_UPSTREAM_INFLIGHT` are total hub
budgets; either omit reader allocations for an automatic fair split or define
all enabled-reader allocations without exceeding the total.

## Managed installation inputs

| Variable | Purpose |
|---|---|
| `BT_TOPOLOGY` | Set to `hub` for the universal topology. |
| `BT_INSTALL_PROFILE` | `unraid` or `compose-existing`. The stock reader always remains external. |
| `BT_INSTALL_NAME` | Stable prefix for owned translator resources. Choose once. |
| `BT_INGRESS_MODE` | `published` exposes only the proxy; `docker-edge` publishes neither role. |
| `BT_EDGE_TRUSTED_PROXIES` | Optional exact immediate edge IPs, comma separated; empty trusts no edge. Applied only at nginx, independently of network membership and API/identity trust. |
| `BT_PROXY_PORT` | Host port for the proxy in `published` mode. |
| `BT_EDGE_NETWORK` | Existing edge network required by `docker-edge`. |
| `BT_AUTH_PROFILE` | `cwa-session` for CWA, `reader-session` for Kavita, or CWA-only `authentik-forwarded`. |
| `BT_PUBLIC_ORIGIN` | Exact browser-facing origin, including scheme and optional port. |
| `BT_READER_TYPE` | `cwa` or `kavita`; defaults to `cwa` for schema-1 configuration compatibility. |
| `BT_READER_UPSTREAM` | Exact stock reader origin: CWA port `8083` or Kavita port `5000`. |
| `BT_READER_CONTAINER` | Exact running stock reader container name. |
| `BT_READER_NETWORK` | One existing Docker network joined by the reader. |
| `BT_READER_VERSION` | Exact reader version observed by the install. Use only an exact documented Kavita contract; the hub sample defaults to `0.9.0.2`. |
| `BT_READER_IMAGE_ID` | Optional exact `sha256:<64 lowercase hex>` runtime image ID. Required when the reader container uses a mutable tag and has no exact application-version label. |
| `BT_CWA_IDENTITY_HEADER` | Exact reverse-proxy identity header configured in CWA; the managed proxy strips client copies. |
| `BT_STATE_DIR` | Private lifecycle state outside the checkout. |
| `BT_DATA_DIR` | Private translation data outside the checkout. |
| `BT_BACKUP_DIR` | Backup root outside appdata/data. |
| `BT_UNRAID_TEMPLATE_DIR` | DockerMan user-template directory for the Unraid profile. |
| `LLM_PROVIDER` | `local`, a fixed named adapter, or `openai-compatible`. Both managed examples default to local; select a named remote adapter explicitly in the private environment. |
| `LLM_MODEL` | Provider model identifier. |
| `BT_LOCAL_URL` | Shared absolute `/v1/chat/completions` endpoint for either local role. Every address must be loopback, RFC 1918, IPv6 ULA or the exact approved IPv6 address below. Each attempt resolves and pins all destinations. Empty, mixed unapproved or failed answers block the request, including cloud fallback. |
| `BT_LOCAL_ALLOWED_IPV6` | Optional exact global IPv6 LAN address you operate. No CIDR, port or zone ID. For a hub, prefer a reader-specific grant such as `BT_KAVITA_LOCAL_ALLOWED_IPV6`. A grant authorizes sending book text to that address. Verify its routing and ownership before use. |
| `LLM_API_KEY` | Primary named-provider credential; empty for `local` and `openai-compatible`, which uses its dedicated key variable. |
| `LLM_CUSTOM_ENDPOINT` | Primary `openai-compatible` public HTTPS URL with exact `/v1/chat/completions` path. |
| `LLM_CUSTOM_API_KEY` | Dedicated primary custom-endpoint credential. |
| `LLM_FALLBACK_PROVIDER` | Optional distinct fallback provider. |
| `LLM_FALLBACK_MODEL` | Required with a fallback provider. |
| `LLM_FALLBACK_API_KEY` | Fallback named-provider credential. |
| `LLM_FALLBACK_CUSTOM_ENDPOINT` | Dedicated fallback custom endpoint. |
| `LLM_FALLBACK_CUSTOM_API_KEY` | Dedicated fallback custom credential. |
| `BT_IDENTITY_PROXY_IP` | Exact `/32` or `/128` trusted identity peer for Authentik mode. |
| `BT_AUTHENTIK_VERSION` | Exact accepted Authentik version for the advanced profile. |
| `BT_AUTHENTIK_OUTPOST_URL` | Private outpost URL for generated edge configuration. |
| `BT_REVERSE_PROXY` | Supported edge type for `auth-snippet`. |
| `BT_LEGACY_CONTAINER` | Exact combined legacy container used only by `upgrade`. |
| `BT_LEGACY_DATA_DIR` | Its exact bind-mounted data directory. |

For CWA only, `CWA_UPSTREAM`, `BT_CWA_CONTAINER`, `BT_CWA_NETWORK` and
`BT_CWA_VERSION` are accepted as legacy aliases. Do not set both forms to
different values. Kavita forbids every CWA alias and requires an empty
`BT_CWA_IDENTITY_HEADER`. See the [Kavita guide](../install/kavita.md) for a
complete isolated environment.

For HTTPS reader and API upstreams, nginx verifies the certificate chain and
the hostname in the upstream URL. If your upstream uses a private CA, include
that CA alongside the public roots in the proxy container's
`/etc/ssl/certs/ca-certificates.crt`. A certificate or hostname mismatch
returns HTTP 502.

OpenAI-compatible endpoints must return `finish_reason: "stop"` for both
synchronous and streaming responses. A streaming `[DONE]` sentinel alone
does not prove a complete translation.
Anthropic-compatible endpoints must return `stop_reason` set to `end_turn` or
`stop_sequence`. Interrupted or truncated completions produce an error and
leave the translation cache available for a fresh attempt.

Reader uploads stream to the upstream with a 30-second idle-between-reads
timeout.

## Translation runtime settings

These variables are the supported operator-facing part of the low-level image
interface. Managed installs derive authentication, role, network and browser
settings; override tuning values only with measured evidence. Variables not
listed here are internal implementation details, not additional supported
configuration.

| Variable | Default | Boundary |
|---|---:|---|
| `BT_ROLE` | `auto` | `hub` for the universal topology; `api` or `proxy` for managed split installs; `all` only for the certified, digest-pinned Community Applications profile. |
| `API_PORT`, `BT_API_PORT` | `8390` | Aliases for `PORT`. Translation REST + SSE streaming endpoint port. |
| `PROXY_PORT` | `8080` | Alias for `BT_PROXY_PORT`. Injected reader proxy port. |
| `CWA_URL` | `""` | Direct URL / IP of your Calibre-Web container (e.g. `http://192.168.1.10:8083`). |
| `KAVITA_URL` | `""` | Direct URL / IP of your Kavita container (e.g. `http://192.168.1.10:5000`). |
| `PORT` | `8390` | API listen port inside the container. |
| `BT_PROXY_PORT` | `8080` | Proxy listen port inside the container. |
| `BT_CWA_MAX_BODY_SIZE` | `2g` | Finite nginx upload limit for CWA traffic. |
| `BT_MAX_CONCURRENT` | `2` | Group workers inside one batch request. |
| `BT_BATCH_SIZE` | `5` | Maximum paragraphs per browser request after the first visible paragraph and per grouped provider call. Managed browser values are restricted to `1..50`. |
| `BT_BATCH_SOURCE_TOKEN_BUDGET` | `0` | Approximate source-token ceiling per provider group. `0` preserves count-only grouping; a paragraph over the ceiling is allowed only as a singleton. |
| `BT_CLIENT_PREFETCH_GAP_MS` | `0` | Delay between starts of opt-in background prefetch requests, restricted to `0..10000`. Visible translation is never paced by this setting. |
| `BT_MAX_BATCH_PARAGRAPHS` | `50` | Maximum paragraphs accepted in one batch request. Managed installs require `BT_BATCH_SIZE` not to exceed this API limit. |
| `BT_MAX_PARAGRAPH_CHARS` | `8000` | Maximum characters accepted in one paragraph; input is rejected, never truncated. |
| `BT_CACHE_SCOPE_MAX_CHARS` | `512` | Maximum length of each book/chapter scope input before hashing. |
| `BT_MAX_CONTENT_LENGTH` | `2097152` | WSGI request-body ceiling in bytes. |
| `BT_MAX_TOKENS` | `4096` | Single-paragraph output ceiling. |
| `BT_BATCH_MAX_TOKENS` | `8192` | Grouped output ceiling. |
| `BT_OUTPUT_TOKEN_FACTOR` | `2.0` | Proportional output cap. |
| `BT_OUTPUT_TOKEN_FLOOR` | `256` | Minimum requested output tokens. |
| `BT_CONTEXT_WINDOW` | `0` | Surrounding paragraphs included as non-translated context. |
| `BT_TIMEOUT` | `60` | Per-provider-call timeout in seconds. |
| `BT_MAX_UPSTREAM_INFLIGHT` | `2` | Process-wide provider concurrency cap. DNS resolution for built-in providers additionally has eight bounded resolver slots; saturation fails fast with a retryable provider error. |
| `BT_UPSTREAM_QUEUE_TIMEOUT` | `15` | Wait for a provider slot before `503`. |
| `BT_GLOSSARY_MAX_TERMS_IN_PROMPT` | `50` | Maximum glossary terms included per provider prompt. Matching is case-insensitive against the source segments and their supplied context, before applying this limit. |
| `BT_GLOSSARY_MAX_ENTRIES` | `200` | Maximum glossary terms per reader and book. |
| `BT_GLOSSARY_MAX_TENANT_ENTRIES` | `5000` | Maximum glossary terms per reader across all books. Book ids are client metadata, so this bounds total glossary storage. |
| `BT_GLOSSARY_MAX_TERM_CHARS` | `200` | Maximum characters in one glossary source or target term. |
| `BT_FEEDBACK_MAX_ENTRIES` | `5000` | Maximum paragraph ratings per reader and book. |
| `BT_FEEDBACK_MAX_TENANT_ENTRIES` | `50000` | Maximum paragraph ratings per reader across all books. |
| `BT_FEEDBACK_MAX_KEY_CHARS` | `128` | Maximum length of the opaque paragraph key sent with a rating. |
| `BT_MAX_EXPORT_PARAGRAPHS` | `500` | Maximum paragraphs allowed per EPUB export request. |
| `BT_MAX_EXPORT_TITLE_CHARS` | `200` | Maximum character length for EPUB export titles. |
| `BT_MAX_EXPORT_TOTAL_CHARS` | `1048576` | Cumulative character budget for EPUB export. |
| `BT_MAX_UPSTREAM_RESPONSE_BYTES` | `1048576` | Maximum decompressed provider response. |
| `BT_REQUEST_MAX_ATTEMPTS` | `20` | Total provider calls, including bounded malformed-envelope recovery. |
| `BT_REQUEST_MAX_INPUT_BYTES` | `5000000` | Cumulative prompt bytes per API request. |
| `BT_REQUEST_MAX_OUTPUT_TOKENS` | `163840` | Cumulative reserved output tokens per API request. |
| `BT_REQUEST_DEADLINE_SECONDS` | `90` | Absolute request deadline. |
| `BT_SINGLEFLIGHT_MAX_ENTRIES` | `1024` | Active deduplicated operation cap for single-text calls made without a request budget. HTTP translation requests each own a work budget and do not coalesce. |

The certified Community Applications profile is CWA-only. Kavita uses the
universal hub or separate managed `api` and `proxy` roles.

A malformed grouped response receives one fresh-envelope retry. If it remains
malformed, paragraphs are recovered sequentially inside the same finite request
budget. Successful paragraph recovery is not written under the grouped cache
contract. Ordinary paragraph failures are returned per paragraph; exhausted
work budgets fail the request before starting more provider work.

`BT_BATCH_SIZE` is a maximum, not a promise. The reader requests the first
visible paragraph alone, then uses the configured maximum. The API greedily
forms stable groups in document order and stops at either the count limit or
`BT_BATCH_SOURCE_TOKEN_BUDGET`. Its deterministic estimate accounts for denser
CJK scripts. A single long paragraph is never truncated merely to satisfy the
group budget. Setting the source budget to `0` is the immediate compatibility
rollback.

Successful batch responses add aligned `error_codes` and
`retry_after_seconds` arrays. A terminal provider `429` becomes the sanitized
per-segment code `provider_rate_limited`; the reader does not replay it
automatically because provider admission may already have occurred. HTTP `429`
responses are automatically retried only when the API explicitly returns
`retry_safe: true` with an `api_admission` or `auth_admission` scope.

Both the recommended universal hub and advanced split `btctl` topology validate
these relationships during `plan`, propagate the API controls only to the API
process and expose only batch size/prefetch pacing to the browser proxy. The
standalone Compose example accepts the same environment names.

## Authentication and network settings

| Variable | Default | Boundary |
|---|---:|---|
| `BT_AUTH_MODE` | `token` | `reader_session`, legacy low-level `cwa_session`, `forwarded`, `token` or development-only `disabled`. Managed native-reader installs derive `reader_session`. |
| `BT_ALLOW_INSECURE_AUTH` | `false` | Second acknowledgement required for `disabled`; never use in production. |
| `BT_API_TOKEN` | empty | Required by token mode; shared tenant and compatibility use only. When set, it is also the operator credential for `/health/deep`, `/cache/cleanup` and — in browser cookie modes — the shared `/stats` and `/metrics` telemetry; otherwise a persisted operator token beside the database is used. |
| `BT_CWA_AUTH_URL` | empty | Exact CWA `/ajax/emailstat` URL for session validation. It must reach CWA directly, never through a proxy that injects reverse-proxy login headers. |
| `BT_CWA_AUTH_COOKIE_NAMES` | `session,remember_token` | Only cookies permitted to leave the API for the CWA probe. |
| `BT_CWA_AUTH_TIMEOUT_SECONDS` | `2` | Probe timeout. |
| `BT_CWA_AUTH_CACHE_TTL_SECONDS` | `15` | Short positive and negative validation-cache TTL. |
| `BT_CWA_AUTH_CACHE_MAX_ENTRIES` | `10000` | Validation-cache cap. |
| `BT_CWA_AUTH_MAX_INFLIGHT` | `8` | Distinct concurrent CWA probe cap. |
| `BT_CWA_AUTH_MAX_RESPONSE_BYTES` | `262144` | Maximum decompressed CWA probe response. |
| `BT_READER_TYPE` | empty | Managed `reader_session` reader contract: `cwa` or `kavita`. |
| `BT_READER_AUTH_URL` | empty | Exact managed account probe: CWA `/ajax/emailstat` or Kavita `/api/Account`. |
| `BT_READER_VERSION` | empty | Exact version included in the fail-closed browser and API contract. |
| `BT_READER_CONTRACT_VERSION` | empty | Derived connector contract; never operator-invented. |
| `BT_READER_CONNECTOR_ID` | empty | Installation UUID of one connector. Cache tenants do not depend on it (ADR-020). |
| `BT_READER_AUTH_TIMEOUT_SECONDS` | `2` | Timeout for the native reader account probe. |
| `BT_READER_AUTH_MAX_RESPONSE_BYTES` | `262144` | Maximum decompressed reader account response. |
| `BT_SESSION_KEY_PATH` | `/app/data/reader_session_key` | Private owned 256-bit connector key created by lifecycle code. |
| `BT_SESSION_TTL_SECONDS` | `300` | Opaque session lifetime; values above five minutes are rejected. |
| `BT_SESSION_MAX_ENTRIES` | `10000` | In-memory opaque session cap. |
| `BT_SESSION_COOKIE_NAME` | `__Host-bt-session` (HTTPS) or `bt-session` (loopback HTTP) | Plugin session cookie. It must use the `__Host-` prefix exactly when the public origin is HTTPS; the hub sets `__Host-bt-<reader>-session` per reader. |
| `BT_IDENTITY_TRUSTED_PROXIES` | empty | Exact trusted peers for forwarded identity. |
| `BT_AUTH_RATE_LIMIT_PER_MINUTE` | `300` | Pre-authentication attempts per observed client. Empty edge trust shares the edge's address among its browsers. |
| `BT_AUTH_MAX_INFLIGHT_PER_CLIENT` | `2` | Concurrent pre-authentication requests per observed client, shared like the rate limit above. |
| `BT_RATE_LIMIT_PER_MINUTE` | `300` | Successful API requests per authenticated subject. |
| `BT_RATE_LIMIT_RETRY_AFTER` | `10` | `Retry-After` value returned on `429`. |
| `BT_RATE_LIMIT_MAX_CLIENTS` | `10000` | Active limiter-bucket cap. |
| `BT_TRUSTED_PROXIES` | empty | Reviewed peers allowed to provide observed client context. |
| `BT_TRUSTED_PROXY_HOST` | empty | Managed single proxy authority for strong CWA sessions. |
| `BT_TRUST_PROXY` | `false` | Unsafe legacy rate-limit compatibility; not an auth authority. |
| `BT_ALLOWED_ORIGINS` | empty | Comma-separated exact HTTP(S) origins for deliberate low-level cross-origin deployments. No wildcard, private-subnet or automatic LAN grant exists. |
| `BT_PUBLIC_ORIGIN` | empty | Required exact HTTP(S) origin for cookie-authenticated unsafe browser writes; managed readers derive it from their per-reader public origin. |
| `BT_ALLOW_PRIVATE_LAN` | unsupported | It does not grant browser origins; configure each exact allowed origin explicitly. |

The managed proxy replaces inbound forwarding chains with one observed address.
By default that is the immediate socket peer. To distinguish browsers behind one
operator-controlled edge, set `BT_EDGE_TRUSTED_PROXIES` to its exact immediate
IPv4 peers, for example `192.0.2.8,198.51.100.8`. Bare addresses and `/32` host
networks are accepted; subnets, hostnames, zones and wildcards are rejected. The
list is limited to 32 distinct peers and 4096 characters. Spaces between
comma-separated elements are accepted; whole-value padding and empty elements
are rejected. Validation canonicalizes and deduplicates peers. The reader
listener accepts IPv4 only, so IPv6 peers are rejected, as are unspecified and
multicast addresses: no immediate peer connects from them. An edge reaching the
proxy over IPv6 needs an IPv6 listener first.

Trust only an address that nothing but the edge connects from. When the edge
runs on the host and reaches a published reader port, it arrives from the
Docker network gateway, and so do connections Docker relays from the host and
from containers on other networks. Each of them could then choose its client
address. Either attach the edge to the reader's Docker network and trust the
edge container's address, or publish the reader port on `127.0.0.1` only
before trusting the gateway. The proxy logs a warning at startup when a
trusted peer is its own default gateway.

The edge must put the browser address it observed last in the final outgoing
`X-Forwarded-For` field, preferably emitting one normalized field. Only a
configured immediate peer may supply that value; untrusted requests keep their
socket identity. Missing or unparseable final addresses fall back to the edge
peer. Nginx accepts some irregular whitespace and trailing commas, so this is
not validation of the entire forwarding chain. Reader, exact session exchange
and ordinary API routes receive the same single address and exact User-Agent;
standardized `Forwarded` and forwarded identity assertions are stripped.
Custom `BT_CWA_IDENTITY_HEADER` values are retained for hub proxy restarts and
cannot collide with managed context/credential headers such as `User-Agent`,
`Cookie` or `X-Forwarded-For`.

The setting reaches only proxies in split and standalone Compose installs, and
the reader listeners in a hub. It grants no API or identity authority and is
independent of `BT_EDGE_NETWORK`. Empty managed settings preserve old retained
environments and fingerprints; nonempty canonical peers appear in plans and
change the fingerprint. Enabling, changing or clearing it requires a fresh
reader login and translator-session exchange. Treat this as a route change;
`btctl reconfigure` changes providers only. Additional proxy/CDN hops and
external edge certification require separate acceptance. See
[ADR-021](../decisions/ADR-021-exact-edge-client-ip-trust.md) and the
[release gates](../maintainers/release.md).

Raw reader proof can reach only the exact session-exchange route. The broker
accepts selected CWA cookies, a Kavita access bearer, or exact Kavita OIDC
cookie chunks, validates the stock account endpoint and discards the proof.
Ordinary requests receive only the opaque plugin cookie; the bearer and all
other reader cookies are stripped. After authentication, quotas and cache scope
use an opaque server-owned subject, not a request-supplied address or header.

## Cache and fallback settings

| Variable | Default | Boundary |
|---|---:|---|
| `DB_PATH` | `translations.db` | SQLite path; production images use `/app/data/translations.db`. In `cwa_session` mode a private `cwa_tenant_key` beside it keeps cache tenants stable; back it up, and delete it together with the database or when CWA's user database is recreated. An empty file left by a crash during first creation may be deleted. |
| `BT_CACHE_TTL_DAYS` | `90` | Mandatory expiry. |
| `BT_CACHE_MAX_ENTRIES` | `100000` | Mandatory row cap. |
| `BT_CACHE_HIT_FLUSH_THRESHOLD` | `100` | Batched hit-counter flush threshold. |
| `BT_CACHE_HARDEN_EXISTING_DIR` | `false` | Production image enables private existing-directory checks. |
| `LLM_FALLBACK_PROVIDER` | empty | Optional secondary provider. |
| `LLM_FALLBACK_MODEL` | empty | Secondary model. |
| `LLM_FALLBACK_API_KEY` | empty | Secondary credential. |
| `LLM_CUSTOM_ENDPOINT` | empty | Primary custom public HTTPS chat-completions endpoint. |
| `LLM_CUSTOM_API_KEY` | empty | Credential used only by the primary custom endpoint. |
| `LLM_FALLBACK_CUSTOM_ENDPOINT` | empty | Fallback custom public HTTPS chat-completions endpoint. |
| `LLM_FALLBACK_CUSTOM_API_KEY` | empty | Credential used only by the fallback custom endpoint. |

Remote fallback is fail-closed: each `POST /translate` or
`POST /translate/batch` request must set the JSON boolean
`allow_cloud_fallback: true` before book text can leave a local primary path.
The authenticated `GET /provider-policy` response exposes only `local`/`remote`
locality plus an opaque per-process generation. Every official-reader
translation echoes that policy; stale generations receive `409` before cache or
provider work, then the reader refetches policy without replaying book text.
The reader stores fallback consent only in memory for the current book session.
It resets on reload, book changes and reader re-entry, including SPA navigation.
A remote primary shows an active-cloud warning. When a running reader detects
a switch from a local primary to a remote primary, it pauses translation until
the reader explicitly approves the switch. Remote fallback still requires
separate consent. Provider names, models, URLs and keys never
enter that response.

Named-provider endpoints are fixed in code. `openai-compatible` is always
remote, requires its dedicated key, rejects credentials/query/fragment in the
URL, rejects non-public destinations at runtime, disables redirects and scopes
cache identity to a digest of the endpoint. Runtime DNS is bounded by the work
budget and the transport connects to the vetted address while retaining TLS
hostname verification, closing DNS-rebinding races. Use `local` for LAN services.

The named adapters are `openai`, `anthropic`, `gemini`, `groq`, `together`,
`minimax`, `deepseek` and `openrouter`. The hub sample uses a local provider and
no key. For Gemini, use a Google AI Studio/project API key and leave
`BT_LOCAL_URL` empty. Restrict the key to the Gemini API and keep it only in the
private server-side environment. Consumer ChatGPT, Codex, Gemini or Antigravity
subscriptions and browser sessions are not supported API auth.

Automatic retry and fallback are limited to connection/DNS timeouts and HTTP
`408`, `429`, `500`, `502`, `503` and `504`. Configuration failures, TLS
certificate failures and terminal `4xx` responses such as `400`, `401`, `403`,
`404`, `409` and `422` do not fail over. A malformed bounded provider response
may use an allowed fallback but is not retried blindly on the same provider.

Cache schema v2 stores translations plus scoped one-way hashes, not source
paragraphs, reader credentials or raw user/book identifiers. The legacy v1
table stays side by side for rollback but is never read by v2. Feedback
paragraph keys follow the same rule: only a scoped digest over tenant,
book and client key is stored, so a raw paragraph identifier never persists
as the storage key.

`BT_CACHE_DIR` and `BT_CACHE_OPERATOR_GROUP_ACCESS` are lifecycle-internal
filesystem controls. Managed operators set `BT_DATA_DIR`; `btctl` and the image
derive those internal values and their ownership policy.


### Rust candidate engine (qualification only)

These variables select the isolated Rust candidate for parity testing.
They are not managed-install inputs: `btctl` installs and switches
engines itself, and the candidate refuses root, production data roots
and real credentials. Set `BT_RUNTIME_ENGINE=rust-candidate` with a
synthetic `BT_API_TOKEN`, an unused unprivileged `BT_CANDIDATE_PORT` and a
private empty `BT_CANDIDATE_DATA_ROOT` (mode `0700`), then opt in
cumulatively with `BT_CANDIDATE_STORAGE=isolated-m2`,
`BT_CANDIDATE_TRANSLATION=isolated-m3` and `BT_CANDIDATE_AUTH=isolated-m4`.
Without the matching opt-in the affected routes answer `501`. The
production `BT_RUNTIME_ENGINE=rust` layout is reached only through `btctl`:
a fresh install from a major-3 checkout or a recorded `switch-engine` (see
[runtime engine selection](../install/btctl.md#runtime-engine-selection), the
[Rust runtime parity contract](../maintainers/rust-runtime-parity.md) and
ADR-024/ADR-025 in the [decision index](../decisions/README.md)).

Both engines log to stderr: one sanitized line per request and, on
provider failure, one line carrying only provider, status and error type
— never book text, credentials, query strings or response bodies. There
is no supported log-level variable.

### Streaming and caching

| Variable | Default | Purpose |
|---|---|---|
| `BT_CLIENT_PREFETCH_GAP_MS` | `0` | Delay between starts of opt-in background prefetch requests (`0..10000`); `0` means no pacing. Visible translation is never paced by this setting. |
| `BT_MAX_UPSTREAM_INFLIGHT` | `2` | Process-wide provider concurrency cap (can be raised to 4–8 for high-throughput GPU inference). |
| `BT_CACHE_TTL_DAYS` | `90` | Automatic expiration window for SQLite translation cache entries. |
| `BT_CACHE_MAX_ENTRIES` | `100000` | Hard cap on total cached segments before oldest entries are pruned. |

The server enables SQLite Write-Ahead Logging (`WAL`) mode with a `256MB`
memory-mapped I/O window (`mmap_size = 268435456`) and `64MB` page cache
(`cache_size = -64000`). These settings reduce contention but do not establish
a latency guarantee; measure the target storage and workload before tuning.

