/**
 * book-translator — Calibre-Web-Automated Translation Overlay
 */

(function () {
    'use strict';
    // Private modules keep the classic injection contract across both reader
    // hosts. Each factory accepts its dependencies without reading outer state.
    function createReaderAdapter(window, {readerType: READER_TYPE, strict: STRICT_READER_ROUTE, bookId}) {
        function kavitaRouteParts() {
            const match = window.location.pathname.match(
                /^\/library\/([1-9][0-9]*)\/series\/([1-9][0-9]*)\/book\/([1-9][0-9]*)\/?$/
            );
            return match ? { libraryId: match[1], seriesId: match[2], chapterId: match[3] } : null;
        }

        function isSupportedReaderRoute() {
            if (!STRICT_READER_ROUTE) return true;
            if (READER_TYPE === 'kavita') return kavitaRouteParts() !== null;
            return /^\/read\/[^/?#]+(?:\/[^?#]*)?\/?$/.test(window.location.pathname);
        }
        function preferenceBookId() {
            if (READER_TYPE === 'kavita') {
                const route = kavitaRouteParts();
                return route ? `${route.libraryId}:${route.seriesId}:${route.chapterId}` : 'unscoped';
            }
            return currentBookId();
        }
        function bookScopeId() {
            try { return preferenceBookId(); } catch (e) { return 'unscoped'; }
        }
        function getReaderIframe() {
            const document = window.document;
            if (READER_TYPE === 'kavita') return null;
            // A detached/closed document can still have queued MutationObserver
            // callbacks (notably during SPA teardown and test-window disposal).
            if (typeof document === 'undefined' || !document
                    || typeof document.querySelector !== 'function') return null;
            return document.querySelector('#viewer iframe, .epub-container iframe, iframe');
        }

        function getReaderDoc() {
            const document = window.document;
            if (READER_TYPE === 'kavita') {
                return document.querySelector('.book-content') ? document : null;
            }
            const iframe = getReaderIframe();
            if (iframe) {
                try {
                    const iframeDoc = iframe.contentDocument || iframe.contentWindow.document;
                    return iframeDoc && iframeDoc !== document && iframeDoc.body ? iframeDoc : null;
                } catch (e) { return null; }
            }
            return null;
        }

        function getReaderRoot() {
            const document = window.document;
            if (READER_TYPE === 'kavita') {
                return (typeof document !== 'undefined' && document) ? document.querySelector('.book-content') : null;
            }
            // The CWA page itself is a reader shell. Returning it here turns any
            // host-page paragraph into book text while an iframe is absent or
            // inaccessible, so wait for a readable EPUB document instead.
            return getReaderDoc();
        }
        function boundedScopeValue(value, fallback) {
            if (value === undefined || value === null) return fallback;
            const normalized = String(value).trim();
            return normalized ? normalized.slice(0, 512) : fallback;
        }

        function currentBookId() {
            if (READER_TYPE === 'kavita') {
                const route = kavitaRouteParts();
                return route ? `${route.libraryId}:${route.seriesId}` : 'unscoped';
            }
            const match = window.location.pathname.match(/\/read\/([^/?#]+)/);
            // The active CWA route owns the book identity; a legacy configuration
            // hint is usable only when the document has no reader route.
            if (!match) return boundedScopeValue(bookId, 'unscoped');
            try {
                return boundedScopeValue(decodeURIComponent(match[1]), 'unscoped');
            } catch (e) {
                return boundedScopeValue(match[1], 'unscoped');
            }
        }

        function currentChapterId() {
            if (READER_TYPE === 'kavita') {
                const route = kavitaRouteParts();
                return route ? route.chapterId : 'unscoped';
            }
            try {
                const rendition = window.reader && window.reader.rendition;
                const location = rendition && rendition.currentLocation && rendition.currentLocation();
                const start = location && location.start;
                if (start) {
                    // Prefer the stable chapter resource. Exact provider context is
                    // fingerprinted server-side, while CFI changes on every page
                    // turn and would fragment otherwise reusable cache entries.
                    const identity = start.href || start.cfi || start.index;
                    if (identity !== undefined && identity !== null) {
                        return boundedScopeValue(identity, 'unscoped');
                    }
                }
            } catch (e) { /* reader is not ready yet */ }

            try {
                const iframe = getReaderIframe();
                if (iframe) {
                    const doc = iframe.contentDocument;
                    const identity = (doc && doc.documentURI) || iframe.getAttribute('src');
                    if (identity) return boundedScopeValue(identity, 'unscoped');
                }
            } catch (e) { /* cross-origin iframe */ }
            return 'unscoped';
        }

        function translationScope() {
            return { book_id: currentBookId(), chapter_id: currentChapterId() };
        }
        return {isSupportedReaderRoute, getReaderIframe, getReaderDoc, getReaderRoot,
            currentBookId, currentChapterId, translationScope, bookScopeId};
    }

    function createCacheIdentity({readerType: READER_TYPE, version: BT_UI_VERSION,
        languages, glossaryRevision, translationScope}) {
        function hashText(str) {
            // cyrb-style two-lane 64-bit string. Keep both unsigned 32-bit lanes
            // instead of coercing them into JavaScript's 53-bit Number range.
            let h1 = 0xdeadbeef, h2 = 0x41c6ce57;
            for (let i = 0; i < str.length; i++) {
                const ch = str.charCodeAt(i);
                h1 = Math.imul(h1 ^ ch, 2654435761);
                h2 = Math.imul(h2 ^ ch, 1597334677);
            }
            h1 = Math.imul(h1 ^ (h1 >>> 16), 2246822507) ^ Math.imul(h2 ^ (h2 >>> 13), 3266489909);
            h2 = Math.imul(h2 ^ (h2 >>> 16), 2246822507) ^ Math.imul(h1 ^ (h1 >>> 13), 3266489909);
            return (h2 >>> 0).toString(36).padStart(7, '0')
                + (h1 >>> 0).toString(36).padStart(7, '0');
        }
        function cacheBookPrefix(bookId) {
            return hashText(JSON.stringify([READER_TYPE, bookId])) + ':';
        }
        function elementContextIds(elements) {
            const ordinals = new WeakMap();
            const paths = new WeakMap();
            const isPositionPlugin = (node) => node.classList && (
                node.classList.contains('bt-translation')
                || node.classList.contains('bt-loading')
                || node.classList.contains('bt-feedback')
                || node.classList.contains('bt-original-links'));
            const siblingOrdinal = (node) => {
                const parent = node && node.parentElement;
                if (!parent) return -1;
                let indexes = ordinals.get(parent);
                if (!indexes) {
                    indexes = new Map();
                    let index = 0;
                    Array.from(parent.children).forEach((sibling) => {
                        if (isPositionPlugin(sibling)) return;
                        indexes.set(sibling, index++);
                    });
                    ordinals.set(parent, indexes);
                }
                return indexes.has(node) ? indexes.get(node) : -1;
            };
            const pathFor = (node) => {
                if (!node || !node.ownerDocument) return 'unscoped-element';
                if (paths.has(node)) return paths.get(node);
                const parent = node.parentElement;
                if (!parent) return 'unscoped-element';
                const own = `${node.tagName.toLowerCase()}:${Math.max(0, siblingOrdinal(node))}`;
                const path = parent === node.ownerDocument.body
                    ? own : `${pathFor(parent)}/${own}`;
                paths.set(node, path);
                return path;
            };
            const result = new WeakMap();
            elements.forEach((element) => result.set(element, pathFor(element)));
            return result;
        }

        function cacheKeyForText(text, elementContext = 'unscoped-element', scope = translationScope()) {
            const { source: SOURCE_LANG, target: TARGET_LANG } = languages();
            const prefix = cacheBookPrefix(scope.book_id);
            // Preserve the existing opaque paragraph identity for feedback, while
            // the cache namespace changes when a glossary edit invalidates it.
            return prefix + glossaryRevision(prefix) + ':' + hashText(JSON.stringify([
                'reader-ui-cache/v4', READER_TYPE, BT_UI_VERSION, SOURCE_LANG, TARGET_LANG,
                scope.book_id, scope.chapter_id, elementContext, text
            ]));
        }
        return {hashText, cacheBookPrefix, elementContextIds, cacheKeyForText};
    }

    function createRequestCoordinator({generation, routeGeneration, bookScopeId,
        readerBookIsCurrent, refreshSession}) {
        const active = new Set();
        let prefetchWaitWake = null;
        function start() {
            const controller = new AbortController();
            active.add(controller);
            return controller;
        }
        function release(controller) {
            active.delete(controller);
        }
        function wakePrefetch() {
            if (prefetchWaitWake) prefetchWaitWake();
        }
        function cancel() {
            wakePrefetch();
            for (const controller of active) controller.abort();
            active.clear();
        }
        function waitForPrefetchGap(milliseconds) {
            return new Promise(resolve => {
                let settled = false;
                let timer = null;
                const finish = () => {
                    if (settled) return;
                    settled = true;
                    if (timer !== null) clearTimeout(timer);
                    if (prefetchWaitWake === finish) prefetchWaitWake = null;
                    resolve();
                };
                prefetchWaitWake = finish;
                timer = setTimeout(finish, milliseconds);
            });
        }
        async function fetchWithSessionRefresh(send, { isCurrent = () => true, beforeRetry = null, userAction = false } = {}) {
            const requestGeneration = generation();
            const requestScope = bookScopeId();
            const scopeGeneration = routeGeneration();
            const stillCurrent = () => (userAction || generation() === requestGeneration)
                && routeGeneration() === scopeGeneration
                && readerBookIsCurrent(requestScope) && isCurrent();
            let response = await send();
            if (response.status !== 401) return response;
            const refresh = refreshSession();
            if (typeof refresh !== 'function') return response;
            if (!stillCurrent()) return null;
            try {
                await refresh();
            } catch (e) {
                return null;
            }
            if (!stillCurrent()) return null;
            if (beforeRetry && !await beforeRetry()) return null;
            if (!stillCurrent()) return null;
            return send();
        }
        return {start, release, cancel, wakePrefetch, waitForPrefetchGap, fetchWithSessionRefresh};
    }

    function createReaderUiState() {
        const modes = ['off', 'bilingual', 'translated'];
        let mode = 'off';
        function selectMode(next) {
            if (!modes.includes(next)) throw new RangeError('Invalid reader mode');
            mode = next;
        }
        function status({sourceKnown, offline, review, limited, failed, translating, prefetching, done}) {
            if (mode === 'off') return 'idle';
            if (!sourceKnown) return 'source-unknown';
            if (offline) return 'offline';
            if (review) return 'policy-changed';
            if (limited) return 'ratelimit';
            if (failed) return 'error';
            if (translating) return 'page';
            if (prefetching) return 'chapter';
            return done ? 'done' : 'idle';
        }
        return {
            get mode() { return mode; },
            nextMode: () => modes[(modes.indexOf(mode) + 1) % modes.length],
            selectMode, status
        };
    }
    // End private reader modules

    const memoryStorage = new Map();
    const memoryOnlyStorageKeys = new Set();
    function storageGet(key) {
        try {
            const value = window.localStorage.getItem(key);
            return memoryOnlyStorageKeys.has(key) ? memoryStorage.get(key) : value;
        } catch (e) {
            return memoryStorage.has(key) ? memoryStorage.get(key) : null;
        }
    }
    function storageSet(key, value) {
        try {
            window.localStorage.setItem(key, value);
            memoryStorage.delete(key);
            memoryOnlyStorageKeys.delete(key);
            return true;
        } catch (e) {
            memoryStorage.set(key, String(value));
            memoryOnlyStorageKeys.add(key);
            return false;
        }
    }
    function storageRemove(key) {
        memoryStorage.delete(key);
        memoryOnlyStorageKeys.delete(key);
        try { window.localStorage.removeItem(key); return true; }
        catch (e) { return false; }
    }
    function storageKeys() {
        let keys = [];
        try { keys = Object.keys(window.localStorage); }
        catch (e) { /* memory fallback below */ }
        return Array.from(new Set(keys.concat(Array.from(memoryOnlyStorageKeys))));
    }
    // ── Version & Telemetry ──────────────────────────────────────────
    const BT_UI_VERSION = '3.0.1';
    console.log(`[BookTranslator] loaded version ${BT_UI_VERSION}`);
    const cfg = (typeof window !== 'undefined' && window.BOOK_TRANSLATOR) || {};
    function boundedInteger(value, minimum, maximum, fallback) {
        return Number.isInteger(value) && value >= minimum && value <= maximum
            ? value : fallback;
    }
    const configuredReaderType = cfg.readerType || '';
    const READER_TYPE = configuredReaderType === 'kavita' ? 'kavita' : 'cwa';
    const STRICT_READER_ROUTE = configuredReaderType === 'cwa'
        || configuredReaderType === 'kavita';
    const validKavitaContract = READER_TYPE === 'kavita'
        && cfg.authMode === 'reader_session'
        && ((cfg.readerVersion === '0.9.0.2'
                && cfg.readerContractVersion === 'kavita-0.9.0.2-epub-v1')
            || (cfg.readerVersion === '0.9.1.4'
                && cfg.readerContractVersion === 'kavita-0.9.1.4-epub-v1')
            || (cfg.readerVersion === '0.9.2.0'
                && cfg.readerContractVersion === 'kavita-0.9.2.0-epub-v1'));
    if (configuredReaderType && configuredReaderType !== 'cwa'
            && configuredReaderType !== 'kavita') {
        console.error('[BookTranslator] disabled: unsupported reader type');
        return;
    }
    if (READER_TYPE === 'kavita' && !validKavitaContract) {
        console.error('[BookTranslator] disabled: unsupported Kavita reader contract');
        return;
    }
    const configuredAuthMode = cfg.authMode || (cfg.apiToken ? 'token' : 'cwa_session');
    const AUTH_MODE = ['cwa_session', 'reader_session', 'token', 'forwarded'].includes(configuredAuthMode)
        ? configuredAuthMode
        : 'cwa_session';
    const configuredCredentials = ['omit', 'same-origin', 'include'].includes(cfg.credentials)
        ? cfg.credentials
        : null;
    const TRANSLATOR_URL = (cfg.apiUrl && cfg.apiUrl.length)
        ? cfg.apiUrl
        : (window.location.protocol === 'https:' ? null : `http://${window.location.hostname}:8390`);
    const {isSupportedReaderRoute, getReaderIframe, getReaderDoc, getReaderRoot,
        currentBookId, currentChapterId, translationScope, bookScopeId} = createReaderAdapter(window, {
        readerType: READER_TYPE, strict: STRICT_READER_ROUTE, bookId: cfg.bookId
    });
    const {hashText, cacheBookPrefix, elementContextIds, cacheKeyForText} = createCacheIdentity({
        readerType: READER_TYPE, version: BT_UI_VERSION, glossaryRevision, translationScope,
        languages: () => ({source: SOURCE_LANG, target: TARGET_LANG})
    });
    const requests = createRequestCoordinator({
        generation: () => generation, routeGeneration: () => readerScopeGeneration,
        bookScopeId, readerBookIsCurrent,
        refreshSession: () => AUTH_MODE === 'reader_session' && window.__BT_REFRESH_SESSION
    });
    const {fetchWithSessionRefresh, waitForPrefetchGap} = requests;

    // ── Per-book preferences (additive) ──────────────────────────────
    // Languages are remembered per book. Translation mode is deliberately
    // session-only: a new reader entry must not inherit another account's
    // enabled mode from origin-wide browser storage. The last target
    // language is the default for new books; a source language is not,
    // because a manual pick in one book would switch off detection in all
    // others. Drop the origin-wide source pick older versions stored.
    const legacyPreferenceDefaults = { bt_lang: storageGet('bt_lang') };
    storageRemove('bt_source_lang');

    function bookPrefGet(name) {
        const scoped = storageGet('bt_book_' + bookScopeId() + '_' + name);
        if (scoped !== null && scoped !== undefined) return scoped;
        return legacyPreferenceDefaults[name] || null;
    }
    function bookPrefRemember(name, value) {
        storageSet('bt_book_' + bookScopeId() + '_' + name, value);
    }

    // ── Overlay style preset (additive plumbing) ─────────────────────
    // One of default/contrast/large. Stored globally, applied as a data
    // attribute the stylesheet themes off; unknown values reset to default.
    const STYLE_PRESETS = ['default', 'contrast', 'large'];
    let stylePreset = 'default';
    const storedPreset = storageGet('bt_style_preset');
    if (STYLE_PRESETS.indexOf(storedPreset) !== -1) stylePreset = storedPreset;
    function setStylePreset(preset) {
        if (STYLE_PRESETS.indexOf(preset) === -1) preset = 'default';
        stylePreset = preset;
        storageSet('bt_style_preset', preset);
        try { document.documentElement.dataset.btPreset = preset; } catch (e) {}
        const presetBar = document.getElementById('bt-bar');
        if (presetBar) presetBar.dataset.preset = preset;
        applyReaderTheme(getReaderDoc());
        updateMenuPosition();
    }

    let SOURCE_LANG_SETTING = bookPrefGet('bt_source_lang') || (cfg.sourceLang && cfg.sourceLang !== 'English' ? cfg.sourceLang : 'Auto');
    let detectedSourceLang = null;
    let SOURCE_LANG = null;

    // Map browser language codes to the full language name the backend expects
    // (used only to pick a sensible default target on first run).
    const langMap = {
        'es': 'Spanish', 'en': 'English', 'fr': 'French', 'de': 'German',
        'pt': 'Portuguese', 'it': 'Italian', 'ru': 'Russian', 'zh': 'Chinese',
        'ja': 'Japanese', 'hi': 'Hindi', 'ar': 'Arabic', 'bn': 'Bengali',
        'ur': 'Urdu', 'ko': 'Korean', 'tr': 'Turkish', 'pl': 'Polish',
        'nl': 'Dutch', 'uk': 'Ukrainian', 'vi': 'Vietnamese', 'th': 'Thai',
        'id': 'Indonesian', 'fa': 'Persian', 'he': 'Hebrew', 'el': 'Greek',
        'cs': 'Czech', 'sv': 'Swedish', 'da': 'Danish', 'fi': 'Finnish',
        'no': 'Norwegian', 'nb': 'Norwegian', 'hu': 'Hungarian',
        'ro': 'Romanian', 'ms': 'Malay', 'ta': 'Tamil', 'te': 'Telugu',
        'mr': 'Marathi', 'gu': 'Gujarati', 'pa': 'Punjabi', 'sw': 'Swahili',
        'tl': 'Tagalog', 'ca': 'Catalan', 'bg': 'Bulgarian', 'sk': 'Slovak',
        'sr': 'Serbian', 'hr': 'Croatian', 'sl': 'Slovenian', 'lt': 'Lithuanian',
        'lv': 'Latvian', 'et': 'Estonian'
    };

    const browserCode = (navigator.language || 'es').split('-')[0];
    const defaultLang = langMap[browserCode] || 'Spanish';
    let TARGET_LANG = bookPrefGet('bt_lang') || cfg.targetLang || defaultLang;

    const BT_CLIENT_RATE_LIMIT_BACKOFF_MS = 10000;
    const BT_CLIENT_MAX_RATE_LIMIT_RESPONSES = 3;
    const BT_CLIENT_MAX_RETRY_AFTER_SECONDS = 60;

    const ui = createReaderUiState();
    let activePreferenceScope = bookScopeId();
    let isTranslating = false;
    let isPrefetching = false;
    let visibleQueue = [];
    let prefetchQueue = [];
    // An explicit chapter request outlives viewport-based queue rebuilds.
    let exportWork = null;
    let cancelExportDialog = null;
    let isPumpRunning = false;
    // Offline-first: while true the pump issues no network work. Queues and
    // persisted translations stay intact, so already-translated content
    // keeps rendering and pending work resumes on 'online'.
    // NOTE: deliberately no Service Worker. This overlay is injected into
    // stock reader pages — a SW registered here would claim scope over the
    // host reader origin and intercept reader traffic. Offline resilience
    // therefore means gating our own pump, not owning the network layer.
    let isOffline = typeof navigator !== 'undefined' && navigator.onLine === false;
    let offlineEpoch = 0;
    let rateLimitUntil = 0;
    let nextPrefetchAt = 0;
    let firstVisibleBatchCompleted = false;
    let lastPageMarker = null;
    let pendingPageMarker = null; // two consecutive observations confirm a page turn

    let readerRouteActive = false;
    let readerScopeGeneration = 0;

    // UI / status state
    let prefetchEnabled = storageGet('bt_prefetch') === '1'; // background prefetch defaults OFF until explicitly opted in ('1')
    // Privacy decision scoped to this reader tab/book. Never restore it from
    // browser storage: every new book session starts with remote fallback off.
    let cloudFallbackBook = null;
    function readerBookIsCurrent(scope = activePreferenceScope) {
        return readerRouteActive && activePreferenceScope === scope && bookScopeId() === scope;
    }
    function cloudFallbackConsent(scope = activePreferenceScope) {
        return cloudFallbackBook === scope && readerBookIsCurrent(scope);
    }
    // Fetched from the authenticated API. Until this is known, translation is
    // fail-closed so book text cannot leave the browser without an honest UI.
    let providerPolicyState = null;
    // Keep the last verified locality through failed refreshes. A session
    // refresh must never turn a local request into a remote one implicitly.
    let lastPrimaryLocality = null;
    let remoteApprovalRequired = false;
    let providerPolicyPromise = null;
    // Honest chapter progress: `chapterDone` counts paragraphs actually
    // processed this session (visible AND prefetch), `inflightCount` the ones
    // currently at the API. The displayed total is computed live as
    // done + inflight + still-queued, so it stays truthful when queues are
    // re-filtered (cached/stale items dropped) or re-triggered on page turns.
    let chapterDone = 0;
    let inflightCount = 0;
    let errorCount = 0;       // consecutive failed requests (drives the error state)
    const failedParagraphs = new Set(); // terminal until an explicit user retry
    // Queue objects are rebuilt whenever the reader DOM is rediscovered. Keep
    // admission retry counts outside those transient objects so DOM mutations
    // cannot reset the bound within one generation.
    const rateLimitResponses = new Map(); // paragraph hash -> response count
    let doneHideTimer = null;
    let lastTriggerReason = 'init'; // why translateCurrentPage last ran (shown in the debug menu)

    // ── Browser translation cache ──────────────────────────────────────
    // Persistence is privacy-sensitive on a shared browser: another CWA user
    // could otherwise inherit translated book text after logout. Keep the
    // cache in memory by default; operators may explicitly opt in with
    // BOOK_TRANSLATOR.persistCache=true. Backend SQLite remains the durable,
    // server-side cache (and is tenant-isolated when identity auth is enabled).
    const PERSIST_CACHE = cfg.persistCache === true;
    const CACHE_PREFIX = 'bt_cache_v6_';
    const LEGACY_CACHE_PREFIXES = ['bt_cache_v2_', 'bt_cache_v3_', 'bt_cache_v4_', 'bt_cache_v5_'];
    const GLOSSARY_REVISION_PREFIX = 'bt_glossary_revision_';
    const CACHE_CLEAR_EPOCH = 'bt_cache_clear_epoch';
    let cacheClearEpoch = storageGet(CACHE_CLEAR_EPOCH) || '0';
    let pendingCacheClearTimer = null;
    const pendingCacheClear = epoch => /^pending:\d+:[a-z0-9]+$/.test(epoch);
    const glossaryRevisions = new Map();
    const GLOSSARY_MARKER_TTL_MS = 90 * 24 * 60 * 60 * 1000;
    const CACHE_MAX_ENTRIES = 5000;      // safety cap to stay under the localStorage quota

    // v2 omitted source context; v3 may hold unsanitized reasoning; v4 lacks
    // a book namespace, and v5 predates provider completion checks.
    try {
        storageKeys().filter(k =>
            LEGACY_CACHE_PREFIXES.some(prefix => k.startsWith(prefix)))
            .forEach(k => storageRemove(k));
    } catch (e) { /* storage may be unavailable */ }
    // The former IndexedDB layer copied every translation without eviction,
    // and clearing the cache never reached it. Delete what it stored.
    try {
        if (window.indexedDB) window.indexedDB.deleteDatabase('BookTranslatorDB');
    } catch (e) { /* storage may be unavailable */ }

    function loadCacheForLang(lang) {
        if (!PERSIST_CACHE || pendingCacheClear(storageGet(CACHE_CLEAR_EPOCH) || '0')) return {};
        try {
            return parseStoredCache(storageGet(CACHE_PREFIX + lang));
        } catch (e) { /* ignore corrupt/missing cache */ }
        return {};
    }

    function parseStoredCache(raw) {
        try {
            const cache = JSON.parse(raw);
            if (cache && typeof cache === 'object' && !Array.isArray(cache)) return cache;
        } catch (e) { /* ignore corrupt cache */ }
        return {};
    }

    let persistTimer = null;
    function schedulePersist() {
        if (!PERSIST_CACHE) return;
        if (persistTimer) return;
        persistTimer = setTimeout(persistCacheNow, 1500);
    }
    function persistCacheNow() {
        if (persistTimer) { clearTimeout(persistTimer); persistTimer = null; }
        if (!PERSIST_CACHE) return;
        // Another tab may have cleared both cache entries and revision
        // markers before its storage event arrives here.
        if (pendingCacheClear(cacheClearEpoch)
                || (storageGet(CACHE_CLEAR_EPOCH) || '0') !== cacheClearEpoch) return;
        const snapshot = cacheForPersistence();
        const keys = Object.keys(snapshot).slice(-CACHE_MAX_ENTRIES);
        const saveKeys = (selected) => {
            if ((storageGet(CACHE_CLEAR_EPOCH) || '0') !== cacheClearEpoch) return false;
            const values = Object.fromEntries(selected.map(key => [key, snapshot[key]]));
            return storageSet(CACHE_PREFIX + TARGET_LANG, JSON.stringify(values));
        };
        // A quota failure can still permit a smaller durable cache.
        if (!saveKeys(keys)) saveKeys(keys.slice(Math.floor(keys.length / 2)));
    }

    let translatedParagraphs = loadCacheForLang(TARGET_LANG); // hash -> text

    function glossaryRevision(prefix) {
        if (!glossaryRevisions.has(prefix)) {
            let revision = '0';
            revision = storageGet(GLOSSARY_REVISION_PREFIX + prefix) || revision;
            glossaryRevisions.set(prefix, revision);
        }
        return glossaryRevisions.get(prefix);
    }

    function pruneBookCache(cache, prefix, revision) {
        const current = prefix + revision + ':';
        let changed = false;
        for (const key of Object.keys(cache)) {
            if (key.startsWith(prefix) && !key.startsWith(current)) {
                delete cache[key];
                changed = true;
            }
        }
        return changed;
    }

    function cacheForPersistence() {
        // A delayed storage event must not let this tab persist superseded
        // translations. Read each stored marker once per persistence pass.
        const revisions = new Map();
        const snapshot = {};
        for (const key of Object.keys(translatedParagraphs)) {
            const prefix = key.slice(0, key.indexOf(':') + 1);
            if (!prefix) continue;
            if (!revisions.has(prefix)) {
                revisions.set(prefix, storageGet(GLOSSARY_REVISION_PREFIX + prefix) || '0');
            }
            if (key.startsWith(prefix + revisions.get(prefix) + ':')) snapshot[key] = translatedParagraphs[key];
        }
        return snapshot;
    }

    function syncGlossaryRevision(prefix) {
        let revision;
        revision = storageGet(GLOSSARY_REVISION_PREFIX + prefix) || '0';
        if (glossaryRevisions.get(prefix) === revision) return false;
        glossaryRevisions.set(prefix, revision);
        pruneBookCache(translatedParagraphs, prefix, revision);
        return true;
    }

    function refreshReaderAfterCacheReset({ reloadGlossary = false } = {}) {
        if (!readerRouteActive) return;
        // A browser-cache reset does not delete server glossary entries.
        // Keep the visible terms while checking for missed cross-tab edits.
        if (reloadGlossary) {
            glossaryLoadedBook = null;
            glossaryLoading = null;
        }
        withCwaReaderAnchor(() => removeAllTranslations());
        scheduleTranslate('cache_cleared', { immediate: true });
        buildMenu();
        if (reloadGlossary && document.getElementById('bt-menu')?.classList.contains('bt-open')) {
            loadGlossary();
        }
    }

    function resetBrowserCacheState({ refresh = false, reloadGlossary = false } = {}) {
        if (persistTimer !== null) {
            clearTimeout(persistTimer);
            persistTimer = null;
        }
        newGeneration();
        translatedParagraphs = {};
        glossaryRevisions.clear();
        failedParagraphs.clear();
        rateLimitResponses.clear();
        errorCount = 0;
        if (refresh) refreshReaderAfterCacheReset({ reloadGlossary });
    }

    function finishPendingCacheClear(pending) {
        if (storageGet(CACHE_CLEAR_EPOCH) !== pending) return;
        for (const key of storageKeys().filter(k =>
            k.startsWith(CACHE_PREFIX) || k.startsWith(GLOSSARY_REVISION_PREFIX))) {
            if (storageGet(CACHE_CLEAR_EPOCH) !== pending) return;
            storageRemove(key);
        }
        const completed = pending.split(':')[2];
        // The completion event is emitted only after marker deletion, so
        // another tab does not restart translation under a retiring revision.
        if (storageGet(CACHE_CLEAR_EPOCH) === pending) storageSet(CACHE_CLEAR_EPOCH, completed);
    }

    function recoverPendingCacheClear(pending) {
        if (pendingCacheClearTimer !== null) return;
        const started = Number(pending.split(':')[1]);
        pendingCacheClearTimer = setTimeout(() => {
            pendingCacheClearTimer = null;
            // A crashed tab may have left an incomplete clear. Completing
            // its idempotent removal is safer than reviving old entries.
            finishPendingCacheClear(pending);
            syncCacheClearEpoch();
        }, Math.min(5000, Math.max(0, 5000 - (Date.now() - started))));
    }

    function syncCacheClearEpoch() {
        const epoch = storageGet(CACHE_CLEAR_EPOCH) || '0';
        if (epoch === cacheClearEpoch) {
            if (pendingCacheClear(epoch)) recoverPendingCacheClear(epoch);
            return false;
        }
        if (pendingCacheClearTimer !== null) {
            clearTimeout(pendingCacheClearTimer);
            pendingCacheClearTimer = null;
        }
        cacheClearEpoch = epoch;
        if (pendingCacheClear(epoch)) {
            resetBrowserCacheState();
            recoverPendingCacheClear(epoch);
        } else {
            resetBrowserCacheState({ refresh: true, reloadGlossary: true });
        }
        return true;
    }

    function clearBrowserCache({ refresh = false } = {}) {
        // Publish intent before discarding data (block stale writes), then
        // publish completion after cleanup (one refresh per observing tab).
        if (pendingCacheClearTimer !== null) {
            clearTimeout(pendingCacheClearTimer);
            pendingCacheClearTimer = null;
        }
        const now = Date.now();
        const pending = `pending:${now}:${hashText(`${now}:${Math.random()}`)}`;
        storageSet(CACHE_CLEAR_EPOCH, pending);
        finishPendingCacheClear(pending);
        cacheClearEpoch = storageGet(CACHE_CLEAR_EPOCH) || '0';
        if (pendingCacheClear(cacheClearEpoch)) recoverPendingCacheClear(cacheClearEpoch);
        resetBrowserCacheState({ refresh: refresh && !pendingCacheClear(cacheClearEpoch) });
    }

    function pruneExpiredGlossaryMarkers() {
        if (pendingCacheClear(storageGet(CACHE_CLEAR_EPOCH) || '0')) return false;
        const markers = storageKeys().filter(k => k.startsWith(GLOSSARY_REVISION_PREFIX));
        const cutoff = Date.now() - GLOSSARY_MARKER_TTL_MS;
        if (markers.length >= CACHE_MAX_ENTRIES || markers.some(key => {
            const timestamp = Number((storageGet(key) || '').split('.')[0]);
            return !Number.isFinite(timestamp) || timestamp <= cutoff;
        })) {
            // Reset the cache as well as the revisions: simply dropping a
            // marker could make a pre-edit revision-zero entry usable again.
            clearBrowserCache();
            return true;
        }
        return false;
    }

    function invalidateBookCache(bookId) {
        const cacheReset = pruneExpiredGlossaryMarkers();
        const prefix = cacheBookPrefix(bookId);
        const now = Date.now();
        const revision = `${now}.${hashText(`${now}:${Math.random()}`)}`;
        glossaryRevisions.set(prefix, revision);
        pruneBookCache(translatedParagraphs, prefix, revision);
        // Revision markers contain no book text and are shared even when
        // caching is memory-only. Publish independently of cache pruning.
        let markerStored = storageSet(GLOSSARY_REVISION_PREFIX + prefix, revision);
        try {
            for (const key of storageKeys().filter(key => key.startsWith(CACHE_PREFIX))) {
                const cache = parseStoredCache(storageGet(key));
                if (pruneBookCache(cache, prefix, revision)) {
                    storageSet(key, JSON.stringify(cache));
                }
            }
        } catch (e) { /* in-memory invalidation still applies */ }
        if (!markerStored) markerStored = storageSet(GLOSSARY_REVISION_PREFIX + prefix, revision);
        return cacheReset;
    }

    // ── In-flight request control (responsive buttons + language switches) ──
    // `generation` is bumped whenever the user changes mode/language so that
    // stale in-flight responses are ignored. It is deliberately not part of a
    // translation cache key: page rediscovery is a transport lifecycle event,
    // not a semantic prompt change. The coordinator aborts pending
    // fetches immediately instead of blocking the UI until they finish.
    let generation = 0;
    let paragraphTextCache = new WeakMap();

    function newGeneration() {
        generation++;
        lastPageMarker = null;
        pendingPageMarker = null;
        pendingAnchorRelocation = null;
        invalidateParagraphsCache();
        rateLimitResponses.clear();
        requests.cancel();
        paragraphTextCache = new WeakMap();
        visibleQueue = [];
        prefetchQueue = [];
        cancelExportDialog?.();
        releaseExportWork();
        chapterDone = 0;
        inflightCount = 0;
        isTranslating = false;
        isPrefetching = false;
        firstVisibleBatchCompleted = false;
        refreshStatus();
        return generation;
    }

    function chapterProgress() {
        // done / total for the current chapter session. Total is live:
        // processed + in flight + still queued — never a stale snapshot.
        const total = chapterDone + inflightCount + visibleQueue.length + prefetchQueue.length;
        return { done: chapterDone, total: total };
    }

    function isBadTranslation(tr) {
        // Treat backend error markers and empty results as "not translated" so
        // they are neither rendered nor cached client-side. Automatic retries
        // are unsafe after an ambiguous timeout; the user can retry explicitly.
        return !tr || typeof tr !== 'string'
            || tr.startsWith('[TRANSLATION ERROR')
            || tr.startsWith('[ERROR');
    }

    function renderMode(elements, visible) {
        withCwaReaderAnchor(() => {
            if (ui.mode === 'bilingual') showTranslationsBilingual(elements);
            else if (ui.mode === 'translated') showTranslationsInline('translated', elements);
        }, visible);
    }

    // ── i18n ───────────────────────────────────────────────────────────
    const strings = {
        en: {
            off: 'Original', bilingual: 'Bilingual', translated: 'Translated',
            translatingPage: 'Translating…', translatingChapter: 'Chapter', done: '✓ Ready', error: '⚠ Retry',
            rateLimited: 'Waiting {n}s…',
            cycleHint: 'Click to cycle: Original → Bilingual → Translated', langHint: 'Target language', sourceLangHint: 'Source language', topLanguages: 'Most spoken', allLanguages: 'All languages (A–Z)', settings: 'Settings',
            prefetchWhole: 'Smooth reading (lookahead prefetch)', clearLang: 'Clear this language\'s cache', clearAll: 'Clear all cache',
            cached: 'Cached', cleared: 'Cache cleared',
            bookTranslator: 'Book Translator', modeLabel: 'Mode', sourceLabel: 'Source', targetLabel: 'Target',
            retryPage: 'Retry current page', debug: 'Debug',
            cloudFallback: 'Allow cloud fallback',
            cloudPrivacy: 'Sends book text to the configured remote provider. This choice is not saved and applies only to the current book session in this tab.',
            remoteReview: 'Cloud provider changed. Review in Settings.',
            approveRemote: 'Allow sending book text to the new cloud provider',
            cloudActive: 'Cloud translation is active: book text is sent to the configured remote primary provider.',
            cloudSecondary: 'Allow secondary remote fallback',
            cloudSecondaryPrivacy: 'The primary provider is already remote. This additionally permits the configured remote fallback for the current book session.',
            barPos: 'Position', posTop: 'Top', posBottom: 'Bottom', posReset: 'Reset to bottom', posMoveTop: 'Move to top', posMoveBottom: 'Move to bottom', posCustom: 'Free (dragged)', posDragHint: 'Touch or drag the bar anywhere to move it.',
            dbgQueue: 'Queue', dbgGen: 'Generation', dbgTrigger: 'Last trigger',
            stylePreset: 'Text style', presetDefault: 'Default', presetContrast: 'High contrast', presetLarge: 'Large text',
            glossary: 'Glossary', glossaryAdd: 'Add', glossarySource: 'Term', glossaryTarget: 'Translation',
            glossaryEmpty: 'No glossary terms for this book yet.',
            glossaryLoading: "Loading glossary…",
            glossaryLoadError: "Could not load the glossary.",
            glossaryRetry: "Retry",
            glossarySaveError: "Could not save. Try adding the term again.",
            glossaryDeleteError: "Could not remove. Try removing the term again.",
            glossaryRequired: "Enter both the term and its translation.",
            glossarySaving: "Updating glossary…",
            glossaryHint: 'Exact terms always translated the same way in this book.',
            glossaryDelete: 'Remove term',
            exportEpub: 'Export translated EPUB',
            exportEmpty: 'Nothing translated yet — nothing to export.',
            exportFailed: 'EPUB export failed.',
            exportDone: 'EPUB downloaded.',
            exportPartialTitle: 'Partial chapter export',
            exportPartialBody: '{done} of {total} paragraphs are translated. {missing} missing paragraphs will be left out of the EPUB.',
            exportOversizedNote: 'Oversized paragraphs that cannot be translated: {n}',
            exportFailedNote: 'Previously failed paragraphs that will be retried: {n}',
            exportDownloadPartial: 'Download partial EPUB',
            exportTranslateMissing: 'Translate missing paragraphs',
            exportTranslateParts: 'Translate missing paragraphs for a multi-part export',
            exportPart: 'Download part {i} of {n}',
            exportPartBody: 'Each part is a separate EPUB. Download the parts in order.',
            exportLimitsUnavailable: 'Could not verify export limits. Try again.',
            exportOverLimit: 'The chapter cannot fit within the export limits. No EPUB was requested.',
            exportCancel: 'Cancel',
            exportDoneComplete: 'Complete EPUB downloaded. ({done} of {total} paragraphs)',
            exportDonePartial: 'Partial EPUB downloaded. ({done} of {total} paragraphs; {missing} missing)',
            exportStale: 'Chapter changed — export cancelled. Export again to see current counts.',
            exportCancelled: 'Export cancelled.',
            exportTitleFallback: 'Translated chapter', originalLinks: 'Original references', originalLink: 'Original link',
            fbUp: 'Good translation',
            fbDown: 'Bad translation',
            offline: 'Offline — resumes on reconnect',
            sourceUnknown: 'Select a source language',
            autoDetect: 'Auto (detect)', autoGroup: 'Auto',
        },
        es: {
            off: 'Original', bilingual: 'Bilingüe', translated: 'Traducido',
            translatingPage: 'Traduciendo…', translatingChapter: 'Capítulo', done: '✓ Listo', error: '⚠ Reintentar',
            rateLimited: 'Esperando {n}s…',
            cycleHint: 'Clic para cambiar: Original → Bilingüe → Traducido', langHint: 'Idioma destino', sourceLangHint: 'Idioma fuente', topLanguages: 'Más hablados', allLanguages: 'Todos los idiomas (A–Z)', settings: 'Ajustes',
            prefetchWhole: 'Lectura fluida (precarga anticipada)', clearLang: 'Borrar caché de este idioma', clearAll: 'Borrar toda la caché',
            cached: 'En caché', cleared: 'Caché borrada',
            bookTranslator: 'Book Translator', modeLabel: 'Modo', sourceLabel: 'Fuente', targetLabel: 'Destino',
            retryPage: 'Reintentar página actual', debug: 'Depuración',
            cloudFallback: 'Permitir fallback cloud',
            cloudPrivacy: 'Envía texto del libro al proveedor remoto configurado. Esta elección no se guarda y solo se aplica a la sesión de lectura actual del libro en esta pestaña.',
            remoteReview: 'El proveedor ha cambiado. Revisa los ajustes.',
            approveRemote: 'Permitir enviar el texto al nuevo proveedor en la nube',
            cloudActive: 'La traducción cloud está activa: el texto se envía al proveedor primario remoto configurado.',
            cloudSecondary: 'Permitir fallback remoto secundario',
            cloudSecondaryPrivacy: 'El proveedor primario ya es remoto. Esto también permite el fallback remoto configurado durante la sesión de lectura actual del libro.',
            barPos: 'Posición', posTop: 'Arriba', posBottom: 'Abajo', posReset: 'Restablecer abajo', posMoveTop: 'Mover arriba', posMoveBottom: 'Mover abajo', posCustom: 'Libre (arrastrada)', posDragHint: 'Arrastra la barra para moverla libremente.',
            dbgQueue: 'Cola', dbgGen: 'Generación', dbgTrigger: 'Último disparo',
            stylePreset: 'Estilo de texto', presetDefault: 'Predeterminado', presetContrast: 'Alto contraste', presetLarge: 'Texto grande',
            glossary: 'Glosario', glossaryAdd: 'Añadir', glossarySource: 'Término', glossaryTarget: 'Traducción',
            glossaryEmpty: 'Aún no hay términos del glosario para este libro.',
            glossaryLoading: "Cargando glosario…",
            glossaryLoadError: "No se pudo cargar el glosario.",
            glossaryRetry: "Reintentar",
            glossarySaveError: "No se pudo guardar. Vuelve a añadir el término.",
            glossaryDeleteError: "No se pudo eliminar. Inténtalo de nuevo.",
            glossaryRequired: "Introduce el término y su traducción.",
            glossarySaving: "Actualizando el glosario…",
            glossaryHint: 'Los términos exactos se traducen siempre igual en este libro.',
            glossaryDelete: 'Eliminar término',
            exportEpub: 'Exportar EPUB traducido',
            exportEmpty: 'Nada traducido todavía — nada que exportar.',
            exportFailed: 'La exportación del EPUB falló.',
            exportDone: 'EPUB descargado.',
            exportPartialTitle: 'Exportación parcial del capítulo',
            exportPartialBody: '{done} de {total} párrafos están traducidos. {missing} párrafos sin traducir quedarán fuera del EPUB.',
            exportOversizedNote: 'Párrafos demasiado grandes que no se pueden traducir: {n}',
            exportFailedNote: 'Párrafos que fallaron antes y se reintentarán: {n}',
            exportDownloadPartial: 'Descargar EPUB parcial',
            exportTranslateMissing: 'Traducir párrafos faltantes',
            exportTranslateParts: 'Traducir los párrafos faltantes para exportar en varias partes',
            exportPart: 'Descargar parte {i} de {n}',
            exportPartBody: 'Cada parte es un EPUB independiente. Descarga las partes en orden.',
            exportLimitsUnavailable: 'No se pudieron comprobar los límites de exportación. Vuelve a intentarlo.',
            exportOverLimit: 'El capítulo supera los límites de exportación. No se solicitó ningún EPUB.',
            exportCancel: 'Cancelar',
            exportDoneComplete: 'EPUB completo descargado. ({done} de {total} párrafos)',
            exportDonePartial: 'EPUB parcial descargado. ({done} de {total} párrafos; {missing} sin traducir)',
            exportStale: 'El capítulo cambió — exportación cancelada. Exporta de nuevo para ver los conteos actuales.',
            exportCancelled: 'Exportación cancelada.',
            exportTitleFallback: 'Capítulo traducido', originalLinks: 'Referencias originales', originalLink: 'Enlace original',
            fbUp: 'Buena traducción',
            fbDown: 'Mala traducción',
            offline: 'Sin conexión — se reanuda al reconectar',
            sourceUnknown: 'Selecciona el idioma de origen',
            autoDetect: 'Auto (detectar)', autoGroup: 'Automático',
        },
        fr: {
            off: 'Original', bilingual: 'Bilingue', translated: 'Traduit',
            translatingPage: 'Traduction…', translatingChapter: 'Chapitre', done: '✓ Terminé', error: '⚠ Réessayer',
            rateLimited: 'Attente {n}s…',
            cycleHint: 'Cliquez pour changer : Original → Bilingue → Traduit', langHint: 'Langue cible', sourceLangHint: 'Langue source', topLanguages: 'Les plus parlées', allLanguages: 'Toutes les langues (A–Z)', settings: 'Réglages',
            prefetchWhole: 'Pré-traduire tout le chapitre', clearLang: 'Vider le cache de cette langue', clearAll: 'Vider tout le cache',
            cached: 'En cache', cleared: 'Cache vidé',
            bookTranslator: 'Traducteur de livres', modeLabel: 'Mode', sourceLabel: 'Source', targetLabel: 'Cible',
            retryPage: 'Réessayer la page actuelle', debug: 'Débogage',
            cloudFallback: 'Autoriser le fallback cloud',
            cloudPrivacy: 'Envoie le texte du livre au fournisseur distant configuré. Ce choix n’est pas enregistré et s’applique uniquement à la session de lecture actuelle de ce livre dans cet onglet.',
            remoteReview: 'Fournisseur modifié. Consultez les paramètres.',
            approveRemote: 'Autoriser l’envoi du texte au nouveau fournisseur cloud',
            cloudActive: 'Traduction cloud active : le texte du livre est envoyé au fournisseur distant principal configuré.',
            cloudSecondary: 'Autoriser le fallback distant secondaire',
            cloudSecondaryPrivacy: 'Le fournisseur principal est déjà distant. Cela autorise aussi le fallback distant configuré pour la session de lecture actuelle de ce livre.',
            barPos: 'Position', posTop: 'Haut', posBottom: 'Bas', posReset: 'Réinitialiser en bas', posMoveTop: 'Déplacer en haut', posMoveBottom: 'Déplacer en bas', posCustom: 'Libre (déplacée)', posDragHint: 'Touchez ou faites glisser la barre pour la déplacer.',
            dbgQueue: 'File', dbgGen: 'Génération', dbgTrigger: 'Dernier déclenchement',
            stylePreset: 'Style de texte', presetDefault: 'Par défaut', presetContrast: 'Contraste élevé', presetLarge: 'Grand texte',
            glossary: 'Glossaire', glossaryAdd: 'Ajouter', glossarySource: 'Terme', glossaryTarget: 'Traduction',
            glossaryEmpty: 'Aucun terme de glossaire pour ce livre pour le moment.',
            glossaryLoading: "Chargement du glossaire…",
            glossaryLoadError: "Impossible de charger le glossaire.",
            glossaryRetry: "Réessayer",
            glossarySaveError: "Échec de l’enregistrement. Ajoutez à nouveau le terme.",
            glossaryDeleteError: "Échec de la suppression. Réessayez.",
            glossaryRequired: "Saisissez le terme et sa traduction.",
            glossarySaving: "Mise à jour du glossaire…",
            glossaryHint: 'Les termes exacts sont toujours traduits de la même façon dans ce livre.',
            glossaryDelete: 'Supprimer le terme',
            exportEpub: 'Exporter l’EPUB traduit',
            exportEmpty: 'Rien de traduit pour le moment — rien à exporter.',
            exportFailed: 'L’export EPUB a échoué.',
            exportDone: 'EPUB téléchargé.',
            exportPartialTitle: 'Exportation partielle du chapitre',
            exportPartialBody: '{done} paragraphes sur {total} sont traduits. {missing} paragraphes manquants seront exclus de l’EPUB.',
            exportOversizedNote: 'Paragraphes trop longs non traduisibles : {n}',
            exportFailedNote: 'Paragraphes en échec précédemment, réessayés : {n}',
            exportDownloadPartial: 'Télécharger l’EPUB partiel',
            exportTranslateMissing: 'Traduire les paragraphes manquants',
            exportTranslateParts: 'Traduire les paragraphes manquants pour un export en plusieurs parties',
            exportPart: 'Télécharger la partie {i} sur {n}',
            exportPartBody: 'Chaque partie est un EPUB distinct. Téléchargez les parties dans l’ordre.',
            exportLimitsUnavailable: 'Impossible de vérifier les limites d’export. Réessayez.',
            exportOverLimit: 'Le chapitre dépasse les limites d’export. Aucun EPUB demandé.',
            exportCancel: 'Annuler',
            exportDoneComplete: 'EPUB complet téléchargé. ({done} sur {total} paragraphes)',
            exportDonePartial: 'EPUB partiel téléchargé. ({done} sur {total} paragraphes ; {missing} manquants)',
            exportStale: 'Le chapitre a changé — export annulé. Exportez à nouveau pour voir les totaux actuels.',
            exportCancelled: 'Export annulé.',
            exportTitleFallback: 'Chapitre traduit', originalLinks: 'Références originales', originalLink: 'Lien original',
            fbUp: 'Bonne traduction',
            fbDown: 'Mauvaise traduction',
            offline: 'Hors ligne — reprise à la reconnexion',
            sourceUnknown: 'Sélectionnez la langue source',
            autoDetect: 'Auto (détecter)', autoGroup: 'Automatique',
        },
        de: {
            off: 'Original', bilingual: 'Zweisprachig', translated: 'Übersetzt',
            translatingPage: 'Übersetzen…', translatingChapter: 'Kapitel', done: '✓ Fertig', error: '⚠ Erneut',
            rateLimited: 'Warten {n}s…',
            cycleHint: 'Klicken zum Wechseln: Original → Zweisprachig → Übersetzt', langHint: 'Zielsprache', sourceLangHint: 'Ausgangssprache', topLanguages: 'Meistgesprochen', allLanguages: 'Alle Sprachen (A–Z)', settings: 'Einstellungen',
            prefetchWhole: 'Ganzes Kapitel vorübersetzen', clearLang: 'Cache dieser Sprache leeren', clearAll: 'Gesamten Cache leeren',
            cached: 'Im Cache', cleared: 'Cache geleert',
            bookTranslator: 'Buchübersetzer', modeLabel: 'Modus', sourceLabel: 'Quelle', targetLabel: 'Ziel',
            retryPage: 'Aktuelle Seite erneut versuchen', debug: 'Debug',
            cloudFallback: 'Cloud-Fallback erlauben',
            cloudPrivacy: 'Sendet Buchtext an den konfigurierten Remote-Anbieter. Diese Auswahl wird nicht gespeichert und gilt nur für die aktuelle Lesesitzung dieses Buches in diesem Tab.',
            remoteReview: 'Anbieter geändert. Einstellungen prüfen.',
            approveRemote: 'Buchtext an den neuen Cloud-Anbieter senden',
            cloudActive: 'Cloud-Übersetzung ist aktiv: Buchtext wird an den konfigurierten primären Remote-Anbieter gesendet.',
            cloudSecondary: 'Sekundären Remote-Fallback erlauben',
            cloudSecondaryPrivacy: 'Der primäre Anbieter ist bereits remote. Dies erlaubt zusätzlich den konfigurierten Remote-Fallback für die aktuelle Lesesitzung dieses Buches.',
            barPos: 'Position', posTop: 'Oben', posBottom: 'Unten', posReset: 'Nach unten zurücksetzen', posMoveTop: 'Nach oben verschieben', posMoveBottom: 'Nach unten verschieben', posCustom: 'Frei (verschoben)', posDragHint: 'Leiste berühren oder ziehen, um sie zu verschieben.',
            dbgQueue: 'Warteschlange', dbgGen: 'Generation', dbgTrigger: 'Letzter Auslöser',
            stylePreset: 'Textstil', presetDefault: 'Standard', presetContrast: 'Hoher Kontrast', presetLarge: 'Großer Text',
            glossary: 'Glossar', glossaryAdd: 'Hinzufügen', glossarySource: 'Begriff', glossaryTarget: 'Übersetzung',
            glossaryEmpty: 'Noch keine Glossarbegriffe für dieses Buch.',
            glossaryLoading: "Glossar wird geladen…",
            glossaryLoadError: "Das Glossar konnte nicht geladen werden.",
            glossaryRetry: "Erneut versuchen",
            glossarySaveError: "Speichern fehlgeschlagen. Begriff erneut hinzufügen.",
            glossaryDeleteError: "Entfernen fehlgeschlagen. Bitte erneut versuchen.",
            glossaryRequired: "Begriff und Übersetzung eingeben.",
            glossarySaving: "Glossar wird aktualisiert…",
            glossaryHint: 'Exakte Begriffe werden in diesem Buch immer gleich übersetzt.',
            glossaryDelete: 'Begriff entfernen',
            exportEpub: 'Übersetztes EPUB exportieren',
            exportEmpty: 'Noch nichts übersetzt — nichts zu exportieren.',
            exportFailed: 'EPUB-Export fehlgeschlagen.',
            exportDone: 'EPUB heruntergeladen.',
            exportPartialTitle: 'Teilweiser Kapitelexport',
            exportPartialBody: '{done} von {total} Absätzen sind übersetzt. {missing} fehlende Absätze werden im EPUB ausgelassen.',
            exportOversizedNote: 'Zu große Absätze, die nicht übersetzt werden können: {n}',
            exportFailedNote: 'Zuvor fehlgeschlagene Absätze, die erneut versucht werden: {n}',
            exportDownloadPartial: 'Teilweises EPUB herunterladen',
            exportTranslateMissing: 'Fehlende Absätze übersetzen',
            exportTranslateParts: 'Fehlende Absätze für einen mehrteiligen Export übersetzen',
            exportPart: 'Teil {i} von {n} herunterladen',
            exportPartBody: 'Jeder Teil ist eine eigene EPUB-Datei. Lade die Teile der Reihe nach herunter.',
            exportLimitsUnavailable: 'Exportgrenzen konnten nicht geprüft werden. Versuche es erneut.',
            exportOverLimit: 'Das Kapitel überschreitet die Exportgrenzen. Es wurde keine EPUB-Datei angefordert.',
            exportCancel: 'Abbrechen',
            exportDoneComplete: 'Vollständiges EPUB heruntergeladen. ({done} von {total} Absätzen)',
            exportDonePartial: 'Teilweises EPUB heruntergeladen. ({done} von {total} Absätzen; {missing} fehlend)',
            exportStale: 'Kapitel geändert — Export abgebrochen. Exportieren Sie erneut, um aktuelle Zahlen zu sehen.',
            exportCancelled: 'Export abgebrochen.',
            exportTitleFallback: 'Übersetztes Kapitel', originalLinks: 'Originalverweise', originalLink: 'Originaler Link',
            fbUp: 'Gute Übersetzung',
            fbDown: 'Schlechte Übersetzung',
            offline: 'Offline — wird bei erneuter Verbindung fortgesetzt',
            sourceUnknown: 'Ausgangssprache auswählen',
            autoDetect: 'Auto (erkennen)', autoGroup: 'Automatisch',
        },
        pt: {
            off: 'Original', bilingual: 'Bilíngue', translated: 'Traduzido',
            translatingPage: 'Traduzindo…', translatingChapter: 'Capítulo', done: '✓ Pronto', error: '⚠ Repetir',
            rateLimited: 'Aguardando {n}s…',
            cycleHint: 'Clique para alternar: Original → Bilíngue → Traduzido', langHint: 'Idioma de destino', sourceLangHint: 'Idioma de origem', topLanguages: 'Mais falados', allLanguages: 'Todos os idiomas (A–Z)', settings: 'Ajustes',
            prefetchWhole: 'Pré-traduzir capítulo inteiro', clearLang: 'Limpar cache deste idioma', clearAll: 'Limpar todo o cache',
            cached: 'Em cache', cleared: 'Cache limpo',
            bookTranslator: 'Tradutor de livros', modeLabel: 'Modo', sourceLabel: 'Origem', targetLabel: 'Destino',
            retryPage: 'Repetir página atual', debug: 'Depuração',
            cloudFallback: 'Permitir fallback cloud',
            cloudPrivacy: 'Envia o texto do livro ao provedor remoto configurado. Esta escolha não é salva e aplica-se apenas à sessão de leitura atual deste livro nesta aba.',
            remoteReview: 'Provedor alterado. Verifique as configurações.',
            approveRemote: 'Permitir enviar o texto ao novo provedor na nuvem',
            cloudActive: 'Tradução cloud ativa: o texto do livro é enviado ao provedor remoto principal configurado.',
            cloudSecondary: 'Permitir fallback remoto secundário',
            cloudSecondaryPrivacy: 'O provedor principal já é remoto. Isto também permite o fallback remoto configurado durante a sessão de leitura atual deste livro.',
            barPos: 'Posição', posTop: 'Topo', posBottom: 'Base', posReset: 'Repor na base', posMoveTop: 'Mover para o topo', posMoveBottom: 'Mover para a base', posCustom: 'Livre (arrastada)', posDragHint: 'Toque ou arraste a barra para movê-la.',
            dbgQueue: 'Fila', dbgGen: 'Geração', dbgTrigger: 'Último disparo',
            stylePreset: 'Estilo de texto', presetDefault: 'Padrão', presetContrast: 'Alto contraste', presetLarge: 'Texto grande',
            glossary: 'Glossário', glossaryAdd: 'Adicionar', glossarySource: 'Termo', glossaryTarget: 'Tradução',
            glossaryEmpty: 'Ainda não há termos do glossário para este livro.',
            glossaryLoading: "Carregando glossário…",
            glossaryLoadError: "Não foi possível carregar o glossário.",
            glossaryRetry: "Tentar novamente",
            glossarySaveError: "Falha ao salvar. Adicione o termo novamente.",
            glossaryDeleteError: "Falha ao remover. Tente novamente.",
            glossaryRequired: "Insira o termo e a tradução.",
            glossarySaving: "Atualizando o glossário…",
            glossaryHint: 'Os termos exatos são sempre traduzidos da mesma forma neste livro.',
            glossaryDelete: 'Remover termo',
            exportEpub: 'Exportar EPUB traduzido',
            exportEmpty: 'Nada traduzido ainda — nada a exportar.',
            exportFailed: 'A exportação do EPUB falhou.',
            exportDone: 'EPUB baixado.',
            exportPartialTitle: 'Exportação parcial do capítulo',
            exportPartialBody: '{done} de {total} parágrafos estão traduzidos. {missing} parágrafos faltantes ficarão fora do EPUB.',
            exportOversizedNote: 'Parágrafos grandes demais que não podem ser traduzidos: {n}',
            exportFailedNote: 'Parágrafos que falharam antes e serão tentados novamente: {n}',
            exportDownloadPartial: 'Baixar EPUB parcial',
            exportTranslateMissing: 'Traduzir parágrafos faltantes',
            exportTranslateParts: 'Traduzir os parágrafos em falta para exportar em várias partes',
            exportPart: 'Descarregar parte {i} de {n}',
            exportPartBody: 'Cada parte é um EPUB separado. Descarrega as partes por ordem.',
            exportLimitsUnavailable: 'Não foi possível verificar os limites de exportação. Tenta novamente.',
            exportOverLimit: 'O capítulo excede os limites de exportação. Nenhum EPUB foi solicitado.',
            exportCancel: 'Cancelar',
            exportDoneComplete: 'EPUB completo baixado. ({done} de {total} parágrafos)',
            exportDonePartial: 'EPUB parcial baixado. ({done} de {total} parágrafos; {missing} faltantes)',
            exportStale: 'O capítulo mudou — exportação cancelada. Exporte novamente para ver os números atuais.',
            exportCancelled: 'Exportação cancelada.',
            exportTitleFallback: 'Capítulo traduzido', originalLinks: 'Referências originais', originalLink: 'Link original',
            fbUp: 'Boa tradução',
            fbDown: 'Má tradução',
            offline: 'Offline — retoma ao reconectar',
            sourceUnknown: 'Selecione o idioma de origem',
            autoDetect: 'Auto (detectar)', autoGroup: 'Automático',
        },
    };
    // English is the base; the locale (if any) overrides it, so menu-only keys
    // added only to `en` never come out undefined in another language.
    const t = Object.assign({}, strings.en, strings[browserCode] || {});

    // Language catalog. `code` is the English language name sent to the API
    // (and used as the cache key); `name` is the endonym shown in the picker.
    // The set mirrors the languages Gemma 4 (the default backend model) was
    // pre-trained on; the top-10 most spoken languages get their own group,
    // the rest are alphabetical. Native <select> gives type-to-search.
    // NOTE: must stay in sync with VALID_LANGUAGES in server.py (a test
    // asserts this).
    const TOP_LANGUAGES = [
        { code: 'English', name: 'English' },
        { code: 'Chinese', name: '中文' },
        { code: 'Hindi', name: 'हिन्दी' },
        { code: 'Spanish', name: 'Español' },
        { code: 'French', name: 'Français' },
        { code: 'Arabic', name: 'العربية' },
        { code: 'Bengali', name: 'বাংলা' },
        { code: 'Portuguese', name: 'Português' },
        { code: 'Russian', name: 'Русский' },
        { code: 'Urdu', name: 'اردو' }
    ];

    const MORE_LANGUAGES = [
        { code: 'Afrikaans', name: 'Afrikaans' },
        { code: 'Albanian', name: 'Shqip' },
        { code: 'Amharic', name: 'አማርኛ' },
        { code: 'Aymara', name: 'Aymar aru' },
        { code: 'Basque', name: 'Euskara' },
        { code: 'Bosnian', name: 'Bosanski' },
        { code: 'Bulgarian', name: 'Български' },
        { code: 'Burmese', name: 'မြန်မာ' },
        { code: 'Catalan', name: 'Català' },
        { code: 'Cebuano', name: 'Cebuano' },
        { code: 'Chewa', name: 'Chichewa' },
        { code: 'Chinese (Traditional)', name: '中文（繁體）' },
        { code: 'Croatian', name: 'Hrvatski' },
        { code: 'Czech', name: 'Čeština' },
        { code: 'Danish', name: 'Dansk' },
        { code: 'Dutch', name: 'Nederlands' },
        { code: 'Esperanto', name: 'Esperanto' },
        { code: 'Estonian', name: 'Eesti' },
        { code: 'Finnish', name: 'Suomi' },
        { code: 'Gaelic', name: 'Gàidhlig' },
        { code: 'Galician', name: 'Galego' },
        { code: 'Ganda', name: 'Luganda' },
        { code: 'German', name: 'Deutsch' },
        { code: 'Greek', name: 'Ελληνικά' },
        { code: 'Guarani', name: 'Avañe\'ẽ' },
        { code: 'Gujarati', name: 'ગુજરાતી' },
        { code: 'Hausa', name: 'Hausa' },
        { code: 'Hawaiian', name: 'ʻŌlelo Hawaiʻi' },
        { code: 'Hebrew', name: 'עברית' },
        { code: 'Hungarian', name: 'Magyar' },
        { code: 'Icelandic', name: 'Íslenska' },
        { code: 'Igbo', name: 'Igbo' },
        { code: 'Indonesian', name: 'Bahasa Indonesia' },
        { code: 'Italian', name: 'Italiano' },
        { code: 'Japanese', name: '日本語' },
        { code: 'Javanese', name: 'Basa Jawa' },
        { code: 'Kannada', name: 'ಕನ್ನಡ' },
        { code: 'Kazakh', name: 'Қазақша' },
        { code: 'Khmer', name: 'ខ្មែរ' },
        { code: 'Korean', name: '한국어' },
        { code: 'Kyrgyz', name: 'Кыргызча' },
        { code: 'Lao', name: 'ລາວ' },
        { code: 'Latin', name: 'Latina' },
        { code: 'Latvian', name: 'Latviešu' },
        { code: 'Lingala', name: 'Lingála' },
        { code: 'Lithuanian', name: 'Lietuvių' },
        { code: 'Macedonian', name: 'Македонски' },
        { code: 'Maithili', name: 'मैथिली' },
        { code: 'Malagasy', name: 'Malagasy' },
        { code: 'Malay', name: 'Bahasa Melayu' },
        { code: 'Malayalam', name: 'മലയാളം' },
        { code: 'Maori', name: 'Te Reo Māori' },
        { code: 'Marathi', name: 'मराठी' },
        { code: 'Mongolian', name: 'Монгол' },
        { code: 'Nahuatl', name: 'Nāhuatl' },
        { code: 'Navajo', name: 'Diné bizaad' },
        { code: 'Nepali', name: 'नेपाली' },
        { code: 'Norwegian', name: 'Norsk' },
        { code: 'Odia', name: 'ଓଡ଼ିଆ' },
        { code: 'Oromo', name: 'Afaan Oromoo' },
        { code: 'Pashto', name: 'پښتو' },
        { code: 'Persian', name: 'فارسی' },
        { code: 'Polish', name: 'Polski' },
        { code: 'Punjabi', name: 'ਪੰਜਾਬੀ' },
        { code: 'Quechua', name: 'Runa Simi' },
        { code: 'Romanian', name: 'Română' },
        { code: 'Samoan', name: 'Gagana Samoa' },
        { code: 'Serbian', name: 'Српски' },
        { code: 'Shona', name: 'chiShona' },
        { code: 'Sindhi', name: 'سنڌي' },
        { code: 'Sinhala', name: 'සිංහල' },
        { code: 'Slovak', name: 'Slovenčina' },
        { code: 'Slovenian', name: 'Slovenščina' },
        { code: 'Somali', name: 'Soomaali' },
        { code: 'Sundanese', name: 'Basa Sunda' },
        { code: 'Swahili', name: 'Kiswahili' },
        { code: 'Swedish', name: 'Svenska' },
        { code: 'Tagalog', name: 'Tagalog' },
        { code: 'Tajik', name: 'Тоҷикӣ' },
        { code: 'Tamil', name: 'தமிழ்' },
        { code: 'Telugu', name: 'తెలుగు' },
        { code: 'Thai', name: 'ไทย' },
        { code: 'Tibetan', name: 'བོད་སྐད' },
        { code: 'Turkish', name: 'Türkçe' },
        { code: 'Turkmen', name: 'Türkmençe' },
        { code: 'Ukrainian', name: 'Українська' },
        { code: 'Uzbek', name: 'Oʻzbekcha' },
        { code: 'Vietnamese', name: 'Tiếng Việt' },
        { code: 'Welsh', name: 'Cymraeg' },
        { code: 'Xhosa', name: 'isiXhosa' },
        { code: 'Yoruba', name: 'Yorùbá' },
        { code: 'Zulu', name: 'isiZulu' }
    ];

    const availableLangs = TOP_LANGUAGES.concat(MORE_LANGUAGES);
    const availableLangCodes = new Set(availableLangs.map(language => language.code));
    if (!availableLangCodes.has(TARGET_LANG)) TARGET_LANG = defaultLang;

    // ── Language Normalization & Auto-Detection ────────────────────────
    const ISO_TO_VALID_LANG = {
        'en': 'English', 'eng': 'English',
        'es': 'Spanish', 'spa': 'Spanish',
        'fr': 'French', 'fra': 'French', 'fre': 'French',
        'de': 'German', 'deu': 'German', 'ger': 'German',
        'it': 'Italian', 'ita': 'Italian',
        'pt': 'Portuguese', 'por': 'Portuguese',
        'ru': 'Russian', 'rus': 'Russian',
        'zh': 'Chinese', 'zho': 'Chinese', 'chi': 'Chinese',
        'ja': 'Japanese', 'jpn': 'Japanese',
        'ko': 'Korean', 'kor': 'Korean',
        'ar': 'Arabic', 'ara': 'Arabic',
        'hi': 'Hindi', 'hin': 'Hindi',
        'nl': 'Dutch', 'nld': 'Dutch', 'dut': 'Dutch',
        'pl': 'Polish', 'pol': 'Polish',
        'tr': 'Turkish', 'tur': 'Turkish',
        'uk': 'Ukrainian', 'ukr': 'Ukrainian',
        'cs': 'Czech', 'ces': 'Czech', 'cze': 'Czech',
        'sv': 'Swedish', 'swe': 'Swedish',
        'el': 'Greek', 'ell': 'Greek', 'gre': 'Greek',
        'ro': 'Romanian', 'ron': 'Romanian', 'rum': 'Romanian',
        'hu': 'Hungarian', 'hun': 'Hungarian',
        'da': 'Danish', 'dan': 'Danish',
        'fi': 'Finnish', 'fin': 'Finnish',
        'no': 'Norwegian', 'nor': 'Norwegian',
        'bg': 'Bulgarian', 'bul': 'Bulgarian',
        'sk': 'Slovak', 'slk': 'Slovak', 'slo': 'Slovak',
        'he': 'Hebrew', 'heb': 'Hebrew',
        'id': 'Indonesian', 'ind': 'Indonesian',
        'vi': 'Vietnamese', 'vie': 'Vietnamese',
        'th': 'Thai', 'tha': 'Thai',
        'ca': 'Catalan', 'cat': 'Catalan',
        'eu': 'Basque', 'eus': 'Basque', 'baq': 'Basque',
        'gl': 'Galician', 'glg': 'Galician',
        'lv': 'Latvian', 'lav': 'Latvian',
        'et': 'Estonian', 'est': 'Estonian',
        'hr': 'Croatian', 'hrv': 'Croatian',
        'sr': 'Serbian', 'srp': 'Serbian',
        'lt': 'Lithuanian', 'lit': 'Lithuanian',
        'sl': 'Slovenian', 'slv': 'Slovenian',
        'la': 'Latin', 'lat': 'Latin',
        'fa': 'Persian', 'fas': 'Persian', 'per': 'Persian',
        'bn': 'Bengali', 'ben': 'Bengali',
        'ur': 'Urdu', 'urd': 'Urdu'
    };

    function bcp47ToValidLanguage(code) {
        if (!code || typeof code !== 'string') return null;
        const clean = code.trim().toLowerCase();
        const subtags = clean.split(/[-_]/);
        if (subtags[0] === 'zh') {
            if (subtags.includes('hant') || subtags.includes('tw')
                    || subtags.includes('hk') || subtags.includes('mo')) {
                return 'Chinese (Traditional)';
            }
            if (subtags.includes('hans') || subtags.includes('cn')
                    || subtags.includes('sg')) {
                return 'Chinese';
            }
        }
        if (ISO_TO_VALID_LANG[clean]) return ISO_TO_VALID_LANG[clean];
        const primary = subtags[0];
        if (ISO_TO_VALID_LANG[primary]) return ISO_TO_VALID_LANG[primary];
        for (const lang of availableLangs) {
            if (lang.code.toLowerCase() === clean) return lang.code;
        }
        return null;
    }

    function detectBookLanguage(doc) {
        try {
            if (READER_TYPE === 'kavita') {
                // Kavita's shell is localized independently from its EPUB.
                // Only an explicit language marker on the rendered book
                // content is admissible here; never inspect html/body/meta on
                // the application shell.
                const content = doc && doc.querySelector && doc.querySelector('.book-content');
                const rawLang = content && (content.getAttribute('data-bt-book-language')
                    || content.getAttribute('xml:lang')
                    || content.getAttribute('lang'));
                return bcp47ToValidLanguage(rawLang);
            }
            const reader = (typeof window !== 'undefined') && (window.reader || window.book);
            // CWA sets window.reader to the epub.js Reader; the Book (and its
            // OPF package metadata) hangs off reader.book.
            const book = reader && reader.book ? reader.book : reader;
            if (book) {
                const pkgMeta = book.package && book.package.metadata;
                const rawLang = (pkgMeta && (pkgMeta.language || pkgMeta.lang))
                    || (book.metadata && (book.metadata.language || book.metadata.lang));
                if (rawLang) {
                    const langStr = Array.isArray(rawLang) ? rawLang[0] : (typeof rawLang === 'object' ? (rawLang.value || rawLang.code) : rawLang);
                    const matched = bcp47ToValidLanguage(String(langStr));
                    if (matched) return matched;
                }
            }
            if (doc) {
                const rootLang = doc.documentElement && (doc.documentElement.getAttribute('xml:lang') || doc.documentElement.getAttribute('lang') || doc.documentElement.lang);
                if (rootLang) {
                    const matched = bcp47ToValidLanguage(rootLang);
                    if (matched) return matched;
                }
                const bodyLang = doc.body && (doc.body.getAttribute('xml:lang') || doc.body.getAttribute('lang'));
                if (bodyLang) {
                    const matched = bcp47ToValidLanguage(bodyLang);
                    if (matched) return matched;
                }
                const metaLang = doc.querySelector && doc.querySelector('meta[name*="language" i], meta[http-equiv="content-language" i]');
                if (metaLang && metaLang.getAttribute('content')) {
                    const matched = bcp47ToValidLanguage(metaLang.getAttribute('content'));
                    if (matched) return matched;
                }
            }
        } catch (e) { /* ignore detection errors */ }
        return null;
    }

    function resolveEffectiveSourceLang(doc) {
        if (SOURCE_LANG_SETTING !== 'Auto' && availableLangCodes.has(SOURCE_LANG_SETTING)) {
            return SOURCE_LANG_SETTING;
        }
        if (!detectedSourceLang && doc) {
            detectedSourceLang = detectBookLanguage(doc);
        }
        return detectedSourceLang || null;
    }

    SOURCE_LANG = resolveEffectiveSourceLang(null);

    function sourceLanguageOptions(selected, detected) {
        const autoLabel = detected
            ? `${t.autoDetect} — ${detected}`
            : t.autoDetect;
        const autoSelected = (selected === 'Auto' || !selected) ? ' selected' : '';
        const autoOption = `<option value="Auto"${autoSelected}>${autoLabel}</option>`;
        return `<optgroup label="${t.autoGroup}">${autoOption}</optgroup>` +
            `<optgroup label="${t.topLanguages}">${TOP_LANGUAGES.map(l => `<option value="${l.code}"${l.code === selected ? ' selected' : ''}>${l.name === l.code ? l.code : `${l.name} — ${l.code}`}</option>`).join('')}</optgroup>` +
            `<optgroup label="${t.allLanguages}">${MORE_LANGUAGES.map(l => `<option value="${l.code}"${l.code === selected ? ' selected' : ''}>${l.code} — ${l.name}</option>`).join('')}</optgroup>`;
    }

    function restoreBookPreferences() {
        const nextScope = bookScopeId();
        if (nextScope === activePreferenceScope) return false;

        // SPA navigation keeps this script alive. Abort and discard the old
        // generation before replacing any UI state so an A response cannot
        // appear in B after a fast A → B → A navigation.
        persistCacheNow();
        destinationPreviousParagraphs = getTranslatableElements(getReaderRoot());
        activePreferenceScope = nextScope;
        readerScopeGeneration++;
        SOURCE_LANG_SETTING = bookPrefGet('bt_source_lang')
            || (cfg.sourceLang && cfg.sourceLang !== 'English' ? cfg.sourceLang : 'Auto');
        detectedSourceLang = null;
        SOURCE_LANG = resolveEffectiveSourceLang(null);
        TARGET_LANG = bookPrefGet('bt_lang') || cfg.targetLang || defaultLang;
        if (!availableLangCodes.has(TARGET_LANG)) TARGET_LANG = defaultLang;
        ui.selectMode('off');
        cloudFallbackBook = null;
        newGeneration();
        translatedParagraphs = loadCacheForLang(TARGET_LANG);
        resetGlossaryState();
        closeMenu({ restoreFocus: false });
        // The old paragraph identities remain the destination gate after
        // syncReaderRoute disconnects the observer and restores their text.
        awaitingDestinationContent = true;
        destinationContentPollUntil = Date.now() + DESTINATION_CONTENT_POLL_WINDOW_MS;
        return true;
    }

    function refreshBookPreferenceUI() {
        const bar = document.getElementById('bt-bar');
        if (bar) bar.dataset.mode = ui.mode;
        const modeLabel = document.getElementById('bt-toggle-label');
        if (modeLabel) modeLabel.textContent = ui.mode === 'bilingual'
            ? t.bilingual : ui.mode === 'translated' ? t.translated : t.off;
        const target = document.getElementById('bt-lang');
        if (target) target.value = TARGET_LANG;
        buildMenu();
        refreshStatus();
    }

    function languageOptions(selected) {
        const option = (language, englishFirst) => {
            const label = language.name === language.code ? language.code
                : englishFirst
                    ? `${language.code} — ${language.name}`
                    : `${language.name} — ${language.code}`;
            return `<option value="${language.code}"${language.code === selected ? ' selected' : ''}>${label}</option>`;
        };
        return (
            `<optgroup label="${t.topLanguages}">${TOP_LANGUAGES.map(language => option(language, false)).join('')}</optgroup>` +
            `<optgroup label="${t.allLanguages}">${MORE_LANGUAGES.map(language => option(language, true)).join('')}</optgroup>`
        );
    }

    // ── UI Components ──────────────────────────────────────────────────
    function setMode(mode, { silent = false } = {}) {
        if (mode !== 'off' && !readerRouteActive) return;
        const prevMode = ui.mode;
        if (mode === prevMode) return;
        ui.selectMode(mode);

        const bar = document.getElementById('bt-bar');
        if (bar) bar.dataset.mode = mode;
        const toggle = document.getElementById('bt-toggle-label');
        if (toggle) toggle.textContent = mode === 'bilingual' ? t.bilingual
            : mode === 'translated' ? t.translated : t.off;

        if (mode === 'off') {
            disconnectReaderContentObserver();
            newGeneration();              // cancel in-flight work; next ON starts clean
            withCwaReaderAnchor(() => removeAllTranslations());
            refreshStatus();
            if (!silent) showToast(t.off);
        } else if (prevMode === 'off') {
            attachReaderContentObserver();
            translateCurrentPage();       // fresh start
        } else {
            // bilingual <-> translated: re-render from cache instantly, keep filling gaps
            renderMode(getParagraphs());
            translateCurrentPage();
        }
    }

    // ── Draggable Floating Bar & Position Persistence ────────────────────────
    let isDraggingBar = false;
    let dragStartX = 0, dragStartY = 0;
    let barStartX = 0, barStartY = 0;
    let hasMovedDuringDrag = false;

    function applyBarPosition() {
        const bar = document.getElementById('bt-bar');
        if (!bar) return;
        const raw = storageGet('bt_pos');
        if (!raw || raw === 'bottom') {
            bar.style.top = 'auto';
            bar.style.bottom = '22px';
            bar.style.left = '50%';
            bar.style.transform = 'translateX(-50%)';
            bar.style.cursor = 'default';
        } else if (raw === 'top') {
            bar.style.bottom = 'auto';
            bar.style.top = '22px';
            bar.style.left = '50%';
            bar.style.transform = 'translateX(-50%)';
            bar.style.cursor = 'default';
        } else {
            try {
                const pos = JSON.parse(raw);
                if (pos && typeof pos.x === 'number' && typeof pos.y === 'number') {
                    const maxX = Math.max(10, window.innerWidth / (bar.currentCSSZoom || 1) - (bar.offsetWidth || 280) - 10);
                    const maxY = Math.max(10, window.innerHeight / (bar.currentCSSZoom || 1) - (bar.offsetHeight || 44) - 10);
                    const x = Math.max(10, Math.min(maxX, pos.x));
                    const y = Math.max(10, Math.min(maxY, pos.y));
                    bar.style.bottom = 'auto';
                    bar.style.left = x + 'px';
                    bar.style.top = y + 'px';
                    bar.style.transform = 'none';
                    bar.style.cursor = 'move';
                }
            } catch (e) {
                storageRemove('bt_pos');
            }
        }
        updateMenuPosition();
    }

    function setBarPresetPosition(posName) {
        if (posName === 'custom') return;
        storageSet('bt_pos', posName);
        applyBarPosition();
        buildMenu();
        closeMenu({ restoreFocus: false });
        showToast(posName === 'top' ? (t.posTop || 'Arriba') : (t.posBottom || 'Abajo'));
    }

    function updateMenuPosition() {
        const bar = document.getElementById('bt-bar');
        const menu = document.getElementById('bt-menu');
        if (!bar || !menu) return;
        const rect = bar.getBoundingClientRect();
        // DOMRects include CSS zoom, style offsets and offsetWidth do not.
        const zoom = bar.currentCSSZoom || 1;
        const menuWidth = menu.offsetWidth || 280;
        let left = (rect.left + rect.width / 2) / zoom - (menuWidth / 2);
        left = Math.max(10, Math.min(window.innerWidth / zoom - menuWidth - 10, left));
        menu.style.left = left + 'px';
        menu.style.transform = 'none';

        // The source prompt can wrap to a second row. Place the scrollable
        // dialog on the roomier side instead of pushing it off short screens.
        const above = rect.top / zoom;
        const below = window.innerHeight / zoom - rect.bottom / zoom;
        const available = Math.max(0, Math.max(above, below) - 20);
        menu.style.maxHeight = `min(80vh, 520px, ${available}px)`;
        menu.style.top = above >= below ? 'auto' : (rect.bottom / zoom + 10) + 'px';
        menu.style.bottom = above >= below ? (window.innerHeight / zoom - rect.top / zoom + 10) + 'px' : 'auto';
    }

    function setupBarDragEvents(bar) {
        function onPointerDown(e) {
            if (e.target.closest('#bt-lang, #bt-gear, #bt-source-recovery, select')) return;
            isDraggingBar = true;
            hasMovedDuringDrag = false;
            dragStartX = e.clientX || (e.touches && e.touches[0].clientX) || 0;
            dragStartY = e.clientY || (e.touches && e.touches[0].clientY) || 0;
            const rect = bar.getBoundingClientRect();
            barStartX = rect.left;
            barStartY = rect.top;

            document.addEventListener('pointermove', onPointerMove, { passive: false });
            document.addEventListener('touchmove', onPointerMove, { passive: false });
            document.addEventListener('pointerup', onPointerUp);
            document.addEventListener('touchend', onPointerUp);
        }

        function onPointerMove(e) {
            if (!isDraggingBar) return;
            const cx = e.clientX || (e.touches && e.touches[0].clientX) || 0;
            const cy = e.clientY || (e.touches && e.touches[0].clientY) || 0;
            const dx = cx - dragStartX;
            const dy = cy - dragStartY;

            if (Math.hypot(dx, dy) > 5) {
                hasMovedDuringDrag = true;
                if (e.cancelable) e.preventDefault();
                const maxX = Math.max(10, window.innerWidth / (bar.currentCSSZoom || 1) - bar.offsetWidth - 10);
                const maxY = Math.max(10, window.innerHeight / (bar.currentCSSZoom || 1) - bar.offsetHeight - 10);
                const newX = Math.max(10, Math.min(maxX, (barStartX + dx) / (bar.currentCSSZoom || 1)));
                const newY = Math.max(10, Math.min(maxY, (barStartY + dy) / (bar.currentCSSZoom || 1)));

                bar.style.bottom = 'auto';
                bar.style.left = newX + 'px';
                bar.style.top = newY + 'px';
                bar.style.transform = 'none';
                bar.style.cursor = 'move';
            }
        }

        function onPointerUp(e) {
            if (!isDraggingBar) return;
            isDraggingBar = false;
            document.removeEventListener('pointermove', onPointerMove);
            document.removeEventListener('touchmove', onPointerMove);
            document.removeEventListener('pointerup', onPointerUp);
            document.removeEventListener('touchend', onPointerUp);

            if (hasMovedDuringDrag) {
                const rect = bar.getBoundingClientRect();
                storageSet('bt_pos', JSON.stringify({ x: Math.round(rect.left / (bar.currentCSSZoom || 1)), y: Math.round(rect.top / (bar.currentCSSZoom || 1)) }));
                updateMenuPosition();
            }
        }

        bar.addEventListener('pointerdown', onPointerDown);
        bar.addEventListener('touchstart', onPointerDown, { passive: true });
        window.addEventListener('resize', applyBarPosition);
    }

    function setTargetLanguage(newLang) {
        if (!availableLangCodes.has(newLang) || newLang === TARGET_LANG) return;
        persistCacheNow();
        TARGET_LANG = newLang;
        storageSet('bt_lang', TARGET_LANG);
        bookPrefRemember('bt_lang', TARGET_LANG);

        const barSel = document.getElementById('bt-lang');
        if (barSel && barSel.value !== TARGET_LANG) barSel.value = TARGET_LANG;
        const menuSel = document.getElementById('bt-menu-target-lang');
        if (menuSel && menuSel.value !== TARGET_LANG) menuSel.value = TARGET_LANG;

        newGeneration();
        translatedParagraphs = loadCacheForLang(TARGET_LANG);
        if (ui.mode !== 'off') {
            removeAllTranslations();
            translateCurrentPage();
        }
        buildMenu();
        refreshStatus();
    }

    function createFloatingUI() {
        if (document.getElementById('bt-bar')) return;

        const bar = document.createElement('div');
        bar.id = 'bt-bar';
        bar.dataset.mode = ui.mode;
        bar.dataset.state = 'idle';
        bar.setAttribute('role', 'toolbar');
        bar.setAttribute('aria-label', t.bookTranslator);
        bar.setAttribute('dir', 'auto');
        bar.dataset.preset = stylePreset;

        // Build the language <option> list once: top-10 most spoken first,
        // then every other supported language A-Z.
        // Label format matters for usability:
        //  - top-10: "Endonym — English" (endonym is the recognizable form there)
        //  - A-Z group: "English — Endonym", so the VISIBLE text is what the list
        //    is sorted by (endonym-first looked unsorted) and the native select's
        //    type-to-jump works with a latin keyboard for every language.
        const langOptions = languageOptions(TARGET_LANG);

        bar.innerHTML =
            `<button type="button" id="bt-toggle" title="${t.cycleHint}">` +
                `<span class="bt-dot"></span>` +
                `<span id="bt-toggle-label">${ui.mode === 'bilingual' ? t.bilingual : ui.mode === 'translated' ? t.translated : t.off}</span>` +
            `</button>` +
            `<span class="bt-target-arrow" title="${t.targetLabel || 'Destino'}" aria-hidden="true">→</span>` +
            `<select id="bt-lang" title="${t.targetLabel || 'Destino'}: ${t.langHint}" aria-label="${t.targetLabel || 'Destino'}">${langOptions}</select>` +
            `<div id="bt-status" role="status" aria-live="polite" aria-atomic="true">` +
                `<span id="bt-spinner"></span>` +
                `<span id="bt-status-text"></span>` +
            `</div>` +
            `<button type="button" id="bt-gear" title="${t.settings}" aria-label="${t.settings}" aria-haspopup="dialog" aria-controls="bt-menu" aria-expanded="false">⚙</button>` +
            `<div id="bt-progress" role="progressbar" aria-label="${t.translatingChapter}" aria-valuemin="0" aria-valuemax="100" aria-valuenow="0"><div id="bt-progress-fill"></div></div>`;

        document.body.appendChild(bar);
        bar.ondblclick = (e) => {
            if (e.target.closest('#bt-lang, #bt-gear, select, button')) return;
            setBarPresetPosition('bottom');
        };
        setupBarDragEvents(bar);

        // The settings popover lives at body level (NOT inside #bt-bar) because the
        // bar uses overflow:hidden to clip the progress bar, which would also clip
        // a child popover — that's why the gear "did nothing" before.
        document.getElementById('bt-menu')?.remove();
        const menu = document.createElement('div');
        menu.id = 'bt-menu';
        menu.setAttribute('role', 'dialog');
        menu.setAttribute('aria-label', t.settings);
        menu.setAttribute('aria-hidden', 'true');
        menu.setAttribute('tabindex', '-1');
        menu.setAttribute('dir', 'auto');
        document.body.appendChild(menu);
        setStylePreset(stylePreset);

        document.getElementById('bt-toggle').onclick = () => {
            if (hasMovedDuringDrag) { hasMovedDuringDrag = false; return; }
            setMode(ui.nextMode());
        };

        const sel = document.getElementById('bt-lang');
        sel.onchange = (e) => setTargetLanguage(e.target.value);

        const gear = document.getElementById('bt-gear');
        gear.onclick = (e) => { e.stopPropagation(); toggleMenu(); };


        const retryFailed = () => {
            if (bar.dataset.state === 'error') {
                errorCount = 0;
                failedParagraphs.clear();
                rateLimitResponses.clear();
                if (ui.mode !== 'off') translateCurrentPage();
            }
        };
        const status = document.getElementById('bt-status');
        status.onclick = retryFailed;
        status.onkeydown = (event) => {
            if (event.target !== status) return; // Native controls handle their own keys.
            if (event.key === 'Enter' || event.key === ' ') {
                if (bar.dataset.state === 'error') event.preventDefault();
                retryFailed();
            }
        };

        buildMenu();
        refreshStatus();
    }

    function buildMenu() {
        const menu = document.getElementById('bt-menu');
        if (!menu) return;
        const active = menu.classList.contains('bt-open') && menu.contains(document.activeElement)
            ? document.activeElement : null;
        const oldForm = menu.querySelector('#bt-gloss-form');
        const keepDraft = oldForm?.dataset.scope === String(readerScopeGeneration);
        const scroll = menu.scrollTop;
        const entryCount = Object.keys(translatedParagraphs).length;
        const modeLabel = t[ui.mode] || ui.mode;
        const esc = (s) => String(s).replace(/[&<>]/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;' }[c]));
        const escAttr = (s) => String(s).replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
        const allowCloudFallback = cloudFallbackConsent();
        let privacyControls = '';
        if (providerPolicyState && providerPolicyState.primary === 'remote') {
            privacyControls +=
                `<div class="bt-menu-note bt-menu-warning" data-provider-policy="cloud-active">${remoteApprovalRequired ? t.remoteReview : t.cloudActive}</div>`;
            if (remoteApprovalRequired) {
                privacyControls += `<button type="button" class="bt-menu-item" data-action="approve-remote">${t.approveRemote}</button>`;
            }
            if (providerPolicyState.fallback === 'remote') {
                privacyControls +=
                    `<button type="button" class="bt-menu-item" data-action="cloud-fallback" role="switch" aria-checked="${allowCloudFallback}">` +
                        `<span>${t.cloudSecondary || strings.en.cloudSecondary}</span>` +
                        `<span class="bt-switch${allowCloudFallback ? ' bt-on' : ''}" aria-hidden="true"></span>` +
                    `</button>` +
                    `<div class="bt-menu-note bt-menu-warning" data-provider-policy="remote-secondary">${t.cloudSecondaryPrivacy || strings.en.cloudSecondaryPrivacy}</div>`;
            }
        } else if (providerPolicyState
                && providerPolicyState.primary === 'local'
                && providerPolicyState.fallback === 'remote') {
            privacyControls =
                `<button type="button" class="bt-menu-item" data-action="cloud-fallback" role="switch" aria-checked="${allowCloudFallback}">` +
                    `<span>${t.cloudFallback || strings.en.cloudFallback}</span>` +
                    `<span class="bt-switch${allowCloudFallback ? ' bt-on' : ''}" aria-hidden="true"></span>` +
                `</button>` +
                `<div class="bt-menu-note bt-menu-warning" data-provider-policy="remote-fallback">${t.cloudPrivacy || strings.en.cloudPrivacy}</div>`;
        }
        const curPos = storageGet('bt_pos') || 'bottom';
        const isTop = curPos === 'top';
        const isCustom = curPos !== 'bottom' && curPos !== 'top';
        const posLabel = isTop ? t.posTop : isCustom ? t.posCustom : t.posBottom;

        menu.innerHTML =
            `<div class="bt-menu-header">${t.bookTranslator}<span class="bt-menu-ver">v${BT_UI_VERSION}</span></div>` +
            `<div class="bt-menu-row"><span>${t.modeLabel}</span><span class="bt-menu-val">${modeLabel}</span></div>` +
            `<label class="bt-menu-field" for="bt-source-lang"><span>${t.sourceLabel}</span>` +
                `<select id="bt-source-lang" class="bt-menu-select" title="${t.sourceLangHint}" aria-label="${t.sourceLangHint}">` +
                    `${sourceLanguageOptions(SOURCE_LANG_SETTING, detectedSourceLang)}</select></label>` +
            `<label class="bt-menu-field" for="bt-menu-target-lang"><span>${t.targetLabel}</span>` +
                `<select id="bt-menu-target-lang" class="bt-menu-select" title="${t.langHint}" aria-label="${t.langHint}">` +
                    `${languageOptions(TARGET_LANG)}</select></label>` +
            `<label class="bt-menu-field" for="bt-style-preset"><span>${t.stylePreset}</span>` +
                `<select id="bt-style-preset" class="bt-menu-select" aria-label="${t.stylePreset}">` +
                    `<option value="default"${stylePreset === 'default' ? ' selected' : ''}>${t.presetDefault}</option>` +
                    `<option value="contrast"${stylePreset === 'contrast' ? ' selected' : ''}>${t.presetContrast}</option>` +
                    `<option value="large"${stylePreset === 'large' ? ' selected' : ''}>${t.presetLarge}</option>` +
                `</select></label>` +
            `<div class="bt-menu-row"><span>${t.barPos || 'Posición'}</span><span class="bt-menu-val">${posLabel}</span></div>` +
            `<div class="bt-menu-sep"></div>` +
            `<button type="button" class="bt-menu-item" data-action="toggle-pos">` +
                `<span>↕ ${isTop ? t.posMoveBottom : t.posMoveTop}</span>` +
            `</button>` +
            `<button type="button" class="bt-menu-item" data-action="reset-pos">` +
                `<span>↺ ${t.posReset || 'Restablecer abajo'}</span>` +
            `</button>` +
            `<div class="bt-menu-sep"></div>` +
            `<button type="button" class="bt-menu-item" data-action="prefetch" role="switch" aria-checked="${prefetchEnabled}">` +
                `<span>${t.prefetchWhole}</span>` +
                `<span class="bt-switch${prefetchEnabled ? ' bt-on' : ''}" aria-hidden="true"></span>` +
            `</button>` +
            privacyControls +
            `<button type="button" class="bt-menu-item" data-action="retry"><span>↻ ${t.retryPage}</span></button>` +
            `<button type="button" class="bt-menu-item" data-action="export-epub"><span>⤓ ${t.exportEpub}</span></button>` +
            `<button type="button" class="bt-menu-item" data-action="clear-lang"><span>${t.clearLang}</span></button>` +
            `<button type="button" class="bt-menu-item" data-action="clear-all"><span>${t.clearAll}</span></button>` +
            `<div class="bt-menu-sep"></div>` +
            `<div class="bt-menu-row"><span>${t.glossary}</span><span id="bt-gloss-count" class="bt-menu-val">—</span></div>` +
            `<div class="bt-menu-note" role="status" id="bt-gloss-status"></div>` +
            `<button type="button" class="bt-menu-item" id="bt-gloss-retry" hidden>${t.glossaryRetry}</button>` +
            `<div id="bt-gloss-list"></div>` +
            `<form id="bt-gloss-form" class="bt-gloss-form">` +
                `<input id="bt-gloss-source" class="bt-gloss-input" maxlength="200" placeholder="${escAttr(t.glossarySource)}" aria-label="${escAttr(t.glossarySource)}" autocomplete="off">` +
                `<input id="bt-gloss-target" class="bt-gloss-input" maxlength="200" placeholder="${escAttr(t.glossaryTarget)}" aria-label="${escAttr(t.glossaryTarget)}" autocomplete="off">` +
                `<button type="submit" class="bt-gloss-add">${t.glossaryAdd}</button>` +
            `</form>` +
            `<div class="bt-menu-note" role="status" id="bt-gloss-action"></div>` +
            `<div class="bt-menu-note">${t.glossaryHint}</div>` +
            `<div class="bt-menu-sep"></div>` +
            `<div class="bt-menu-note">💡 ${t.posDragHint || 'Arrastra la barra para moverla libremente.'}</div>` +
            `<div class="bt-menu-note">${t.cached}: ${entryCount} · ${esc(TARGET_LANG)}</div>` +
            `<div class="bt-menu-note">${t.debug}: ${t.dbgQueue} ${prefetchQueue.length} · ${t.dbgGen} ${generation} · ${t.dbgTrigger} ${esc(lastTriggerReason)}</div>`;

        const presetSelect = menu.querySelector('#bt-style-preset');
        if (presetSelect) {
            presetSelect.onchange = (event) => {
                setStylePreset(event.target.value);
                buildMenu();
            };
        }

        const placeholder = menu.querySelector('#bt-gloss-form');
        if (keepDraft) placeholder.replaceWith(oldForm);
        const form = keepDraft ? oldForm : placeholder;
        form.dataset.scope = String(readerScopeGeneration);
        form.onsubmit = (event) => {
            event.preventDefault();
            updateGlossary(form);
        };
        menu.querySelector('#bt-gloss-retry').onclick = () => {
            form.querySelector('#bt-gloss-source').focus();
            loadGlossary();
        };
        renderGlossary();

        const sourceSelect = menu.querySelector('#bt-source-lang');
        if (sourceSelect) {
            sourceSelect.onchange = (event) => {
                persistCacheNow();
                SOURCE_LANG_SETTING = event.target.value;
                bookPrefRemember('bt_source_lang', SOURCE_LANG_SETTING);
                SOURCE_LANG = resolveEffectiveSourceLang(getReaderDoc());
                newGeneration();
                translatedParagraphs = loadCacheForLang(TARGET_LANG);
                removeAllTranslations();
                if (ui.mode !== 'off') translateCurrentPage();
                buildMenu();
                refreshStatus();
            };
        }

        const targetSelect = menu.querySelector('#bt-menu-target-lang');
        if (targetSelect) {
            targetSelect.onchange = (event) => {
                setTargetLanguage(event.target.value);
            };
        }

        menu.querySelectorAll('.bt-menu-item[data-action]').forEach(item => {
            item.onclick = (e) => {
                e.stopPropagation();
                const action = item.dataset.action;
                if (action === 'toggle-pos') {
                    const nextPos = (storageGet('bt_pos') === 'top') ? 'bottom' : 'top';
                    setBarPresetPosition(nextPos);
                } else if (action === 'reset-pos') {
                    setBarPresetPosition('bottom');
                } else if (action === 'prefetch') {
                    prefetchEnabled = !prefetchEnabled;
                    storageSet('bt_prefetch', prefetchEnabled ? '1' : '0');
                    buildMenu();
                    if (!prefetchEnabled) {
                        prefetchQueue = [];
                        refreshStatus();
                    } else if (ui.mode !== 'off') {
                        scheduleTranslate('prefetch_enabled', { immediate: true, forceRediscover: true });
                    }
                } else if (action === 'approve-remote') {
                    if (!remoteApprovalRequired || providerPolicyState?.primary !== 'remote'
                            || !readerBookIsCurrent() || !item.isConnected) return;
                    remoteApprovalRequired = false;
                    errorCount = 0;
                    failedParagraphs.clear();
                    closeMenu();
                    buildMenu();
                    if (ui.mode !== 'off') scheduleTranslate('approved_remote', { immediate: true, forceRediscover: true });
                } else if (action === 'cloud-fallback') {
                    cloudFallbackBook = readerBookIsCurrent() && !cloudFallbackConsent()
                        ? activePreferenceScope : null;
                    buildMenu();
                } else if (action === 'retry') {
                    errorCount = 0;
                    failedParagraphs.clear();
                    closeMenu();
                    if (ui.mode !== 'off') scheduleTranslate('manual_retry', { immediate: true, forceRediscover: true });
                } else if (action === 'export-epub') {
                    closeMenu({ restoreFocus: false });
                    exportTranslatedEpub();
                } else if (action === 'clear-lang') {
                    translatedParagraphs = {};
                    failedParagraphs.clear();
                    rateLimitResponses.clear();
                    storageRemove(CACHE_PREFIX + TARGET_LANG);
                    showToast(t.cleared);
                    buildMenu();
                } else if (action === 'clear-all') {
                    clearBrowserCache({ refresh: true });
                    showToast(t.cleared);
                    buildMenu();
                }
            };
        });
        if (active && keepDraft) {
            const control = active.isConnected ? active : Array.from(menu.querySelectorAll('button, input, select'))
                .find(el => (active.id && el.id === active.id)
                    || (active.dataset.action && el.dataset.action === active.dataset.action)
                    || (active.dataset.source && el.dataset.source === active.dataset.source));
            const fallback = active.classList.contains('bt-gloss-del') && form.querySelector('#bt-gloss-source');
            (control || fallback || null)?.focus({ preventScroll: true });
            menu.scrollTop = scroll;
        }
    }

    function showSourceRecovery(text) {
        if (text.querySelector('#bt-source-recovery')) return;
        const action = document.createElement('button');
        action.type = 'button';
        action.id = 'bt-source-recovery';
        action.textContent = t.sourceUnknown;
        action.setAttribute('aria-haspopup', 'dialog');
        action.setAttribute('aria-controls', 'bt-menu');
        action.setAttribute('aria-expanded', String(document.getElementById('bt-menu')?.classList.contains('bt-open') || false));
        action.onclick = (event) => {
            event.stopPropagation();
            toggleMenu({ focusSource: true });
        };
        text.replaceChildren(action);
    }

    function closeMenu({ restoreFocus = true } = {}) {
        const menu = document.getElementById('bt-menu');
        const gear = document.getElementById('bt-gear');
        const wasOpen = !!(menu && menu.classList.contains('bt-open'));
        if (menu) {
            menu.classList.remove('bt-open');
            menu.setAttribute('aria-hidden', 'true');
        }
        if (gear) gear.setAttribute('aria-expanded', 'false');
        document.getElementById('bt-source-recovery')?.setAttribute('aria-expanded', 'false');
        if (restoreFocus && wasOpen) {
            const trigger = menu.dataset.trigger && document.getElementById(menu.dataset.trigger);
            (trigger || gear)?.focus();
        }
    }

    function toggleMenu({ focusSource = false } = {}) {
        const menu = document.getElementById('bt-menu');
        if (!menu) return;
        if (!menu.classList.contains('bt-open')) {
            buildMenu(); // refresh snapshot (mode/queue/gen)
            updateMenuPosition();
        }
        const isOpen = focusSource || !menu.classList.contains('bt-open');
        menu.classList.toggle('bt-open', isOpen);
        if (isOpen) updateMenuPosition();
        if (isOpen) {
            // Background menu rebuilds never start requests.
            loadGlossary();
        }
        menu.setAttribute('aria-hidden', isOpen ? 'false' : 'true');
        const gear = document.getElementById('bt-gear');
        if (gear) gear.setAttribute('aria-expanded', String(isOpen));
        document.getElementById('bt-source-recovery')?.setAttribute('aria-expanded', String(isOpen));
        if (isOpen) {
            menu.dataset.trigger = focusSource ? 'bt-source-recovery' : 'bt-gear';
            if (focusSource) {
                menu.querySelector('#bt-source-lang')?.focus();
            } else {
                const target = menu.querySelector('select, button, [tabindex="0"]') || menu;
                window.requestAnimationFrame(() => target.focus());
            }
        } else if (gear) {
            gear.focus();
        }
    }

    // Single source of truth for the status zone: derives display from state.
    function refreshStatus() {
        if (typeof document === 'undefined') return;
        const bar = document.getElementById('bt-bar');
        const text = document.getElementById('bt-status-text');
        const progress = document.getElementById('bt-progress');
        const status = document.getElementById('bt-status');
        const fill = document.getElementById('bt-progress-fill');
        if (!bar || !text) return;

        if (doneHideTimer) { clearTimeout(doneHideTimer); doneHideTimer = null; }

        const now = Date.now();
        const state = ui.status({
            sourceKnown: availableLangCodes.has(SOURCE_LANG), offline: isOffline,
            review: remoteApprovalRequired, limited: rateLimitUntil > now,
            failed: errorCount > 0, translating: isTranslating,
            prefetching: isPrefetching || prefetchQueue.length > 0, done: chapterDone > 0
        });
        let progressValue = 0;
        if (state === 'source-unknown') {
            showSourceRecovery(text);
        } else if (state === 'offline') {
            text.textContent = t.offline;
        } else if (state === 'policy-changed') {
            text.textContent = t.remoteReview;
        } else if (state === 'ratelimit') {
            const left = Math.ceil((rateLimitUntil - now) / 1000);
            text.textContent = (t.rateLimited || strings.en.rateLimited).replace('{n}', left);
            // Ensure UI updates countdown
            if (!window.btRateLimitTimer) {
                window.btRateLimitTimer = setInterval(() => {
                    if (Date.now() > rateLimitUntil) { clearInterval(window.btRateLimitTimer); window.btRateLimitTimer = null; }
                    refreshStatus();
                }, 1000);
            }
        } else if (state === 'error') {
            text.textContent = t.error;
        } else if (state === 'page') {
            // Visible-page work: show honest progress when a chapter
            // session is running (done counts BOTH visible and prefetch
            // paragraphs, so it never sits at 0 while translating).
            const p = chapterProgress();
            text.textContent = p.total > 1
                ? `${t.translatingPage} ${Math.min(p.done, p.total)}/${p.total}`
                : t.translatingPage;
        } else if (state === 'chapter') {
            const p = chapterProgress();
            const done = Math.min(p.done, p.total);
            progressValue = p.total > 0 ? Math.round(done / p.total * 100) : 0;
            if (fill) fill.style.width = progressValue + '%';
            text.textContent = `${t.translatingChapter} ${done}/${p.total}`;
        } else if (state === 'done') {
            progressValue = 100;
            if (fill) fill.style.width = '100%';
            text.textContent = t.done;
            doneHideTimer = setTimeout(() => {
                chapterDone = 0;
                doneHideTimer = null;
                refreshStatus();
            }, 2500);
        }
        if (state === 'idle' && text.hasChildNodes()) text.replaceChildren();
        const previous = bar.dataset.state;
        bar.dataset.state = state;
        if (state !== previous && (state === 'source-unknown' || previous === 'source-unknown')) {
            applyBarPosition();
        }
        if (status) {
            if (state === 'error') {
                status.setAttribute('role', 'button');
                status.setAttribute('tabindex', '0');
                status.setAttribute('aria-label', t.retryPage);
            } else {
                status.setAttribute('role', 'status');
                status.removeAttribute('tabindex');
                status.removeAttribute('aria-label');
            }
        }
        if (progress) {
            if (state === 'page') {
                progress.removeAttribute('aria-valuenow');
                progress.setAttribute('aria-valuetext', text.textContent || t.translatingPage);
            } else {
                progress.setAttribute('aria-valuenow', String(progressValue));
                progress.removeAttribute('aria-valuetext');
            }
        }
        if (fill && (state === 'idle' || state === 'page')) {
            // page state uses an indeterminate CSS animation; reset width otherwise
            if (state === 'idle') fill.style.width = '0%';
        }
    }

    // ── Toast Notifications ────────────────────────────────────────────
    function showToast(message) {
        let toast = document.getElementById('bt-toast');
        if (!toast) {
            toast = document.createElement('div');
            toast.id = 'bt-toast';
            toast.setAttribute('dir', 'auto');
            document.body.appendChild(toast);
        }
        toast.textContent = message;
        requestAnimationFrame(() => toast.classList.add('bt-toast-visible'));
        clearTimeout(toast._btHide);
        toast._btHide = setTimeout(() => toast.classList.remove('bt-toast-visible'), 2600);
    }

    // ── DOM Helpers ────────────────────────────────────────────────────
    const HEADING_CLASS_RE = /title|subtitle|chapter|heading|epigraph/i;

    function isHeading(el) {
        if (/^h[1-6]$/i.test(el.tagName)) return true;
        const c = (el.getAttribute && el.getAttribute('class')) || '';
        return HEADING_CLASS_RE.test(c);
    }

    function isCentered(el) {
        try {
            const win = el.ownerDocument.defaultView || window;
            return win.getComputedStyle(el).textAlign === 'center';
        } catch (e) { return false; }
    }

    function isPluginNode(el) {
        return isBtNode(el);
    }

    function isReaderChromeNode(el) {
        return !!(el && el.closest && el.closest(
            '#bt-bar, #bt-menu, #bt-toast, script, style, template, nav, [role="navigation"]'
        ));
    }

    function hasContentDescendant(el, selector) {
        return Array.from(el.querySelectorAll(selector)).some(node => !isBtNode(node));
    }

    const LEAF_PROSE_DIV_DESCENDANTS =
        'div, ul, ol, li, h1, h2, h3, h4, h5, h6, p, blockquote, td, th, table, section, article, aside, nav, form, button, input, select, textarea, [role], header, footer, main, figure, pre, code';

    function isLeafProseDiv(el) {
        return !!el && el.tagName && el.tagName.toLowerCase() === 'div'
            && !hasContentDescendant(el, LEAF_PROSE_DIV_DESCENDANTS);
    }

    function isProseLink(el) {
        if (el.closest('p, blockquote')) return true;
        const wrapper = el.closest('div');
        // A leaf div is prose just like a paragraph. Calibre TOC/chapter
        // wrappers contain list or heading structure and therefore return false.
        return isLeafProseDiv(wrapper);
    }

    // Canonical, de-duplicated set of translatable elements in a given document.
    function getTranslatableElements(doc) {
        if (!doc) return [];
        const rawElements = Array.from(doc.querySelectorAll(
            'p, blockquote, li, td, h1, h2, h3, h4, h5, h6, div, a, ' +
            '[class*="title"], [class*="subtitle"], [class*="chapter"], [class*="author"], ' +
            '[class*="heading"], [class*="epigraph"], [class*="quote"], [class*="verse"]'
        ));

        // 1. Filter for content, layout, and exclusions.
        const filtered = rawElements.filter(el => {
            if (isPluginNode(el) || isReaderChromeNode(el)) return false;
            if (el.hasAttribute('data-original-text') && !originalContent.has(el)) return false;
            const text = (el.dataset.originalText ?? el.textContent).trim();
            if (text.length < 2) return false;

            const tagName = el.tagName.toLowerCase();

            if (tagName === 'a') {
                // Keep prose links with their paragraph, but select leaf links in
                // in-book TOCs so their href and click behaviour remain on the
                // original anchor. A containing li is dropped below.
                if (isProseLink(el)) return false;
                return !hasContentDescendant(el, 'p, blockquote, li, td, div, h1, h2, h3, h4, h5, h6');
            }

            // Blocks containing a link: let the link translate itself (keeps it clickable).
            if (['li', 'td'].includes(tagName) && hasContentDescendant(el, 'a')) return false;
            if (tagName === 'div' && !isLeafProseDiv(el) && hasContentDescendant(el, 'a')) return false;

            // Containers holding other block children: translate the children, not
            // the wrapper. `section`/`article` matter: chapter wrappers like
            // <section class="chapter"> match the [class*="chapter"] selector and,
            // unfiltered, get translated as ONE mega-block containing the whole
            // chapter (seen in production with a Calibre-converted epub).
            if (['div', 'blockquote', 'li', 'td', 'section', 'article', 'aside'].includes(tagName)
                && hasContentDescendant(el, 'p, h1, h2, h3, h4, h5, h6, li, blockquote, div, td, th, section, article, aside, nav, table, ul, ol')) return false;

            // Generic divs are useful in EPUBs that encode a paragraph as a
            // plain leaf div. Accept only text leaves: reader shells, controls,
            // and chapter wrappers all carry one of these descendants.
            if (tagName === 'div' && hasContentDescendant(el,
                'button, input, select, textarea, [role], p, h1, h2, h3, h4, h5, h6, li, blockquote, td, th, section, article, aside, nav, table, ul, ol, form, header, footer, main, figure, pre, code'
            )) return false;

            return true;
        });

        // 2. De-duplicate hierarchy (O(n·depth)): when BOTH a wrapper and its inner
        // paragraphs are selected, keep the SMALLEST units (leaves) and drop the
        // ancestor. Keeping the ancestor — the previous behaviour — translated the
        // whole chapter as one giant block whenever a wrapper slipped through.
        const filteredSet = new Set(filtered);
        const ancestorsToDrop = new Set();
        for (const el of filtered) {
            let parent = el.parentElement;
            while (parent) {
                if (filteredSet.has(parent)) ancestorsToDrop.add(parent);
                parent = parent.parentElement;
            }
        }
        return filtered.filter(el => !ancestorsToDrop.has(el));
    }

    let _cachedParagraphs = null;
    let _cachedRoot = null;
    let _cachedGen = -1;

    function invalidateParagraphsCache() {
        _cachedParagraphs = null;
        _cachedRoot = null;
    }

    function getParagraphs() {
        const root = getReaderRoot();
        if (_cachedParagraphs && _cachedRoot === root && _cachedGen === generation) {
            if (_cachedParagraphs.length === 0 || (_cachedParagraphs[0] && _cachedParagraphs[0].isConnected)) {
                return _cachedParagraphs;
            }
        }
        const elements = getTranslatableElements(root);
        _cachedParagraphs = elements;
        _cachedRoot = root;
        _cachedGen = generation;
        return elements;
    }

    function intersectRects(a, b) {
        const left = Math.max(a.left, b.left);
        const top = Math.max(a.top, b.top);
        const right = Math.min(a.right, b.right);
        const bottom = Math.min(a.bottom, b.bottom);
        return right > left && bottom > top;
    }

    function rectForElement(el) {
        const rect = el.getBoundingClientRect();
        return {
            left: rect.left, top: rect.top,
            right: Number.isFinite(rect.right) ? rect.right : rect.left + rect.width,
            bottom: Number.isFinite(rect.bottom) ? rect.bottom : rect.top + rect.height,
            width: rect.width, height: rect.height
        };
    }

    function cwaClippingViewport(iframe) {
        const viewport = {
            left: 0, top: 0,
            right: window.innerWidth || document.documentElement.clientWidth || 0,
            bottom: window.innerHeight || document.documentElement.clientHeight || 0
        };
        let clip = viewport;
        let node = iframe && iframe.parentElement;
        while (node && node !== document.body) {
            const isKnownReaderClip = node.matches && node.matches('#viewer, .epub-container');
            let clipsOverflow = false;
            try {
                const style = window.getComputedStyle(node);
                clipsOverflow = /hidden|clip|scroll|auto/.test(`${style.overflow} ${style.overflowX} ${style.overflowY}`);
            } catch (e) { /* jsdom / detached nodes */ }
            if (isKnownReaderClip || clipsOverflow) {
                const rect = rectForElement(node);
                if (rect.width > 0 && rect.height > 0) {
                    clip = {
                        left: Math.max(clip.left, rect.left), top: Math.max(clip.top, rect.top),
                        right: Math.min(clip.right, rect.right), bottom: Math.min(clip.bottom, rect.bottom)
                    };
                }
            }
            node = node.parentElement;
        }
        return clip;
    }

    function getVisibleParagraphs() {
        // Filter the SAME canonical, de-duplicated set used everywhere else, so
        // visible-first covers headings/lists too and the prefetch complement is
        // exact (no element falls through the cracks between the two selectors).
        const iframe = getReaderIframe();
        const all = getParagraphs();
        if (READER_TYPE === 'kavita') {
            return all.filter(el => {
                const rect = el.getBoundingClientRect();
                if (rect.width === 0 || rect.height === 0) return false;
                const right = Number.isFinite(rect.right)
                    ? rect.right : rect.left + rect.width;
                const bottom = Number.isFinite(rect.bottom)
                    ? rect.bottom : rect.top + rect.height;
                return right >= -100 && rect.left < window.innerWidth - 20
                    && bottom >= -100 && rect.top < window.innerHeight - 20;
            });
        }
        if (!iframe || !iframe.contentDocument) {
            return all.slice(0, 5);
        }
        // EPUB.js may size this iframe to an entire multi-column chapter. The
        // element coordinates are local to that expanded iframe, while the
        // reader only exposes a clipped part of it through #viewer. Project
        // every fragment into the parent page and intersect that real viewport.
        const iframeRect = rectForElement(iframe);
        const viewport = cwaClippingViewport(iframe);

        return all.filter(el => {
            const fragments = typeof el.getClientRects === 'function'
                ? Array.from(el.getClientRects()) : [];
            const rects = fragments.length ? fragments : [rectForElement(el)];
            return rects.some(rect => {
                if (rect.width === 0 || rect.height === 0) return false;
                const projected = {
                    left: iframeRect.left + rect.left,
                    top: iframeRect.top + rect.top,
                    right: iframeRect.left + (Number.isFinite(rect.right) ? rect.right : rect.left + rect.width),
                    bottom: iframeRect.top + (Number.isFinite(rect.bottom) ? rect.bottom : rect.top + rect.height)
                };
                return intersectRects(projected, viewport);
            });
        });
    }

    let restoringCwaReaderAnchor = false;

    function cwaProjectedFragments(el, iframe) {
        const iframeRect = rectForElement(iframe);
        const fragments = typeof el.getClientRects === 'function'
            ? Array.from(el.getClientRects()) : [];
        const rects = fragments.length ? fragments : [rectForElement(el)];
        return rects.map(rect => ({
            left: iframeRect.left + rect.left,
            top: iframeRect.top + rect.top,
            right: iframeRect.left + (Number.isFinite(rect.right) ? rect.right : rect.left + rect.width),
            bottom: iframeRect.top + (Number.isFinite(rect.bottom) ? rect.bottom : rect.top + rect.height),
            width: rect.width, height: rect.height
        })).filter(rect => rect.width > 0 && rect.height > 0);
    }

    function captureCwaReaderAnchor(visible) {
        if (READER_TYPE !== 'cwa' || restoringCwaReaderAnchor) return null;
        const iframe = getReaderIframe();
        const root = getReaderRoot();
        if (!iframe || !root) return null;
        const viewport = cwaClippingViewport(iframe);
        const element = (visible || getVisibleParagraphs())[0];
        if (!element) return null;
        const fragments = cwaProjectedFragments(element, iframe);
        const fragmentIndex = fragments.findIndex(rect => intersectRects(rect, viewport));
        if (fragmentIndex < 0) return null;
        const scroller = iframe.closest && iframe.closest('.epub-container')
            || document.querySelector('.epub-container');
        return {
            generation, iframe, root, element, fragment: fragments[fragmentIndex], fragmentIndex,
            scrollLeft: scroller ? scroller.scrollLeft : null,
            scrollTop: scroller ? scroller.scrollTop : null,
            scroller
        };
    }

    function restoreCwaReaderAnchor(anchor) {
        if (!anchor || generation !== anchor.generation || getReaderRoot() !== anchor.root
                || !anchor.element.isConnected || !anchor.root.contains(anchor.element)) return;
        if (anchor.scroller && (anchor.scroller.scrollLeft !== anchor.scrollLeft
                || anchor.scroller.scrollTop !== anchor.scrollTop)) return;
        const fragments = cwaProjectedFragments(anchor.element, anchor.iframe);
        const fragment = fragments[Math.min(anchor.fragmentIndex, fragments.length - 1)];
        if (!fragment) return;
        if (anchor.scroller) {
            const nextLeft = anchor.scroller.scrollLeft + fragment.left - anchor.fragment.left;
            const nextTop = anchor.scroller.scrollTop + fragment.top - anchor.fragment.top;
            if (nextLeft !== anchor.scroller.scrollLeft || nextTop !== anchor.scroller.scrollTop) {
                anchor.scroller.scrollLeft = nextLeft;
                anchor.scroller.scrollTop = nextTop;
                const rendition = window.reader && window.reader.rendition;
                const settled = cwaProjectedFragments(anchor.element, anchor.iframe)[
                    Math.min(anchor.fragmentIndex, cwaProjectedFragments(anchor.element, anchor.iframe).length - 1)
                ];
                // EPUB.js can emit relocated synchronously after this owned
                // scroll. Suppress exactly that event, never a later user
                // navigation: the token binds rendition, DOM, generation,
                // source element and final scroll offsets for a short window.
                if (rendition && settled) {
                    pendingAnchorRelocation = {
                        expiresAt: Date.now() + 300,
                        rendition, generation, root: anchor.root, element: anchor.element,
                        scroller: anchor.scroller, scrollLeft: anchor.scroller.scrollLeft,
                        scrollTop: anchor.scroller.scrollTop,
                        fragmentIndex: anchor.fragmentIndex,
                        fragmentLeft: settled.left, fragmentTop: settled.top
                    };
                }
            }
        }
        const text = getParagraphText(anchor.element);
        if (text) lastPageMarker = hashText(text);
    }

    function withCwaReaderAnchor(write, visible) {
        const anchor = captureCwaReaderAnchor(visible);
        restoringCwaReaderAnchor = true;
        try {
            return write();
        } finally {
            restoringCwaReaderAnchor = false;
            restoreCwaReaderAnchor(anchor);
        }
    }

    function getParagraphText(el) {
        if (el.dataset.originalText) {
            paragraphTextCache.set(el, el.dataset.originalText);
            return el.dataset.originalText;
        }
        const cached = paragraphTextCache.get(el);
        if (cached !== undefined) return cached;
        const clone = el.cloneNode(true);
        clone.querySelectorAll('.bt-loading, .bt-translation, .bt-feedback, .bt-original-links').forEach(n => n.remove());
        const text = clone.textContent.trim();
        paragraphTextCache.set(el, text);
        return text;
    }

    // ── Glossary (per-book exact terms, server-injected into prompts) ──
    let glossaryEntries = [];
    let glossaryLoading = null;
    let glossaryLoadedBook = null;
    let glossaryFailed = false;
    let glossaryAction = '';
    let glossaryPending = null;

    function renderGlossary() {
        const list = document.getElementById('bt-gloss-list');
        if (!list) return;
        const known = glossaryLoadedBook === currentBookId();
        document.getElementById('bt-gloss-count').textContent = known ? String(glossaryEntries.length) : '—';
        document.getElementById('bt-gloss-status').textContent = glossaryLoading ? t.glossaryLoading
            : glossaryFailed ? t.glossaryLoadError : known && !glossaryEntries.length ? t.glossaryEmpty : '';
        document.getElementById('bt-gloss-retry').hidden = !glossaryFailed;
        list.setAttribute('aria-busy', String(Boolean(glossaryLoading)));
        list.replaceChildren();
        if (known) {
            for (const { source, target } of glossaryEntries) {
                const row = document.createElement('div');
                row.className = 'bt-gloss-row';
                const terms = document.createElement('span');
                terms.className = 'bt-gloss-terms';
                terms.textContent = source + ' → ' + target;
                const button = document.createElement('button');
                button.type = 'button';
                button.className = 'bt-gloss-del';
                button.dataset.source = source;
                button.title = t.glossaryDelete;
                button.setAttribute('aria-label', t.glossaryDelete + ' ' + source);
                button.textContent = '×';
                button.onclick = () => updateGlossary(document.getElementById('bt-gloss-form'), source);
                row.append(terms, button);
                list.append(row);
            }
        }
        renderGlossaryAction();
    }

    function renderGlossaryAction() {
        const status = document.getElementById('bt-gloss-action');
        if (!status) return;
        status.textContent = glossaryPending ? t.glossarySaving : glossaryAction;
        document.querySelectorAll('#bt-gloss-form button, #bt-gloss-list button').forEach(button => {
            button.setAttribute('aria-disabled', String(Boolean(glossaryPending)));
        });
    }

    async function updateGlossary(form, remove = null) {
        if (glossaryPending || !readerBookIsCurrent() || form.dataset.scope !== String(readerScopeGeneration)) return;
        const source = form.querySelector('#bt-gloss-source');
        const target = form.querySelector('#bt-gloss-target');
        const draft = [source.value, target.value];
        if (remove === null && (!source.value.trim() || !target.value.trim())) {
            glossaryAction = t.glossaryRequired;
            renderGlossaryAction();
            (source.value.trim() ? target : source).focus();
            return;
        }
        glossaryPending = form;
        renderGlossaryAction();
        const success = remove === null ? await saveGlossaryTerm(source.value.trim(), target.value.trim())
            : await deleteGlossaryTerm(remove);
        if (glossaryPending !== form) return;
        glossaryPending = null;
        glossaryAction = success ? '' : remove === null ? t.glossarySaveError : t.glossaryDeleteError;
        if (success && remove === null && source.value === draft[0] && target.value === draft[1]) form.reset();
        renderGlossaryAction();
    }


    function resetGlossaryState() {
        glossaryFailed = false;
        if (glossaryPending?.dataset.scope !== String(readerScopeGeneration)) {
            glossaryAction = '';
            glossaryPending = null;
        }
        glossaryEntries = [];
        glossaryLoading = null;
        glossaryLoadedBook = null;
    }

    function loadGlossary() {
        if (!readerBookIsCurrent()) return Promise.resolve([]);
        if (!TRANSLATOR_URL) {
            glossaryFailed = true;
            renderGlossary();
            return Promise.resolve([]);
        }
        const bookId = currentBookId();
        if (glossaryLoadedBook === bookId) {
            return Promise.resolve(glossaryEntries);
        }
        if (glossaryLoading && glossaryLoading.bookId === bookId) return glossaryLoading.promise;
        const loading = { bookId, promise: null };
        glossaryLoading = loading;
        glossaryFailed = false;
        renderGlossary();
        const scope = translationScope();
        const url = `${TRANSLATOR_URL}/glossary?book_id=${encodeURIComponent(scope.book_id)}` +
            `&chapter_id=${encodeURIComponent(scope.chapter_id)}`;
        loading.promise = fetchWithSessionRefresh(() => fetch(url, {
            headers: apiRequestHeaders(),
            credentials: apiRequestCredentials(),
        }), { isCurrent: () => readerBookIsCurrent() && currentBookId() === bookId })
            .then((resp) => {
            if (!resp || !resp.ok) throw new Error(`HTTP ${resp ? resp.status : 401}`);
            return resp.json();
        }).then((data) => {
            if (!Array.isArray(data?.entries) || !data.entries.every(entry =>
                typeof entry?.source === 'string' && typeof entry.target === 'string')) {
                throw new Error('Invalid glossary response');
            }
            if (glossaryLoading === loading && readerBookIsCurrent() && currentBookId() === bookId) {
                glossaryEntries = data.entries;
                glossaryLoadedBook = bookId;
            }
            return glossaryEntries;
        }).catch(() => {
            if (glossaryLoading === loading) glossaryFailed = true;
            return glossaryEntries;
        }).finally(() => {
            if (glossaryLoading === loading) {
                glossaryLoading = null;
                if (readerBookIsCurrent() && currentBookId() === bookId) renderGlossary();
            }
        });
        return loading.promise;
    }

    function refreshAfterGlossaryChange() {
        resetGlossaryState();
        newGeneration();
        failedParagraphs.clear();
        errorCount = 0;
        withCwaReaderAnchor(() => removeAllTranslations());
        scheduleTranslate('glossary_changed', { immediate: true });
        buildMenu();
    }

    function glossaryChanged(bookId) {
        const cacheReset = invalidateBookCache(bookId);
        if (!readerBookIsCurrent() || currentBookId() !== bookId) {
            if (cacheReset) refreshReaderAfterCacheReset();
            return Promise.resolve(true);
        }
        refreshAfterGlossaryChange();
        // A successful write is final. A slow follow-up read must not
        // hold the edit lock or delay clearing the submitted draft.
        loadGlossary();
        return true;
    }

    function saveGlossaryTerm(source, target) {
        if (!TRANSLATOR_URL || !readerBookIsCurrent()) return Promise.resolve(false);
        const scope = translationScope();
        return fetchWithSessionRefresh(() => fetch(`${TRANSLATOR_URL}/glossary`, {
            method: 'POST',
            headers: apiRequestHeaders({ json: true }),
            credentials: apiRequestCredentials(),
            body: JSON.stringify({
                source, target,
                book_id: scope.book_id, chapter_id: scope.chapter_id,
            }),
        }), { userAction: true, isCurrent: () => readerBookIsCurrent() && currentBookId() === scope.book_id })
            .then((resp) => {
            if (!resp || !resp.ok) throw new Error(`HTTP ${resp ? resp.status : 401}`);
            return glossaryChanged(scope.book_id);
        }).catch(() => false);
    }

    function deleteGlossaryTerm(source) {
        if (!TRANSLATOR_URL || !readerBookIsCurrent()) return Promise.resolve(false);
        const scope = translationScope();
        return fetchWithSessionRefresh(() => fetch(`${TRANSLATOR_URL}/glossary`, {
            method: 'DELETE',
            headers: apiRequestHeaders({ json: true }),
            credentials: apiRequestCredentials(),
            body: JSON.stringify({
                source, book_id: scope.book_id, chapter_id: scope.chapter_id,
            }),
        }), { userAction: true, isCurrent: () => readerBookIsCurrent() && currentBookId() === scope.book_id })
            .then((resp) => {
            if (!resp || !resp.ok) throw new Error(`HTTP ${resp ? resp.status : 401}`);
            return glossaryChanged(scope.book_id);
        }).catch(() => false);
    }

    // ── EPUB export (translated chapter keepsake, server-rebuilt) ──
    // Packages the current chapter's cached paragraphs in document order
    // into a minimal EPUB via POST /export/epub, then downloads the rebuilt
    // file. The whole chapter is counted first — including failed,
    // unvisited, invalid and oversized paragraphs — so a partial export is
    // never downloaded silently. The reader sees the translated/missing
    // counts and must confirm, and missing paragraphs are translated only
    // after explicit consent in the dialog. The request carries the same
    // auth transport and chapter scope as translation traffic.
    let exportInProgress = false;

    function exportFill(template, values) {
        return Object.entries(values).reduce(
            (text, [key, value]) => text.split(`{${key}}`).join(String(value)), template);
    }

    function buildExportSnapshot() {
        // The observer is disconnected in original-only mode, so export
        // must read the current original text rather than a cached DOM memo.
        paragraphTextCache = new WeakMap();
        const root = readerBookIsCurrent() && !destinationContentPending() ? getReaderRoot() : null;
        const elements = root ? getTranslatableElements(root) : [];
        const contexts = elementContextIds(elements);
        const scope = translationScope();
        const entries = elements.map(el => {
            const text = getParagraphText(el);
            const hash = cacheKeyForText(text, contexts.get(el), scope);
            const cached = translatedParagraphs[hash];
            return {
                el, text, hash,
                translation: isBadTranslation(cached) ? null : cached,
                oversized: paragraphTooLong(text),
                failed: failedParagraphs.has(hash),
            };
        });
        const translated = entries.filter(entry => entry.translation !== null);
        const missing = entries.filter(entry => entry.translation === null);
        return {
            entries,
            texts: translated.map(entry => entry.translation),
            total: entries.length,
            translated: translated.length,
            missing: missing.length,
            oversized: missing.filter(entry => entry.oversized).length,
            failed: missing.filter(entry => entry.failed).length,
            eligible: missing.filter(entry => !entry.oversized).length,
            complete: entries.length > 0 && missing.length === 0,
            token: {
                generation, readerScopeGeneration,
                book_id: scope.book_id, chapter_id: scope.chapter_id, root,
                source: SOURCE_LANG, target: TARGET_LANG,
            },
        };
    }

    function exportScopeIsCurrent(snap) {
        const token = snap && snap.token;
        if (!token || !readerBookIsCurrent() || destinationContentPending()) return false;
        if (generation !== token.generation
                || readerScopeGeneration !== token.readerScopeGeneration) return false;
        const scope = translationScope();
        if (scope.book_id !== token.book_id || scope.chapter_id !== token.chapter_id) return false;
        return getReaderRoot() === token.root && SOURCE_LANG === token.source
            && TARGET_LANG === token.target;
    }

    function exportEntryIsCurrent(entry) {
        paragraphTextCache.delete(entry.el);
        return isCurrentReaderElement(entry.el) && getParagraphText(entry.el) === entry.text;
    }

    function exportSnapshotIsCurrent(snap) {
        if (!exportScopeIsCurrent(snap)) return false;
        const now = getTranslatableElements(snap.token.root);
        if (now.length !== snap.entries.length) return false;
        return snap.entries.every((entry, index) => now[index] === entry.el
            && exportEntryIsCurrent(entry));
    }

    function exportTextsUnchanged(snap) {
        const texts = snap.entries.map(entry => {
            const cached = translatedParagraphs[entry.hash];
            return isBadTranslation(cached) ? null : cached;
        }).filter(text => text !== null);
        return texts.length === snap.texts.length
            && texts.every((text, index) => text === snap.texts[index]);
    }

    function promptExportAction(snap, { multipart = false, part = null } = {}) {
        return new Promise(resolve => {
            const gear = document.getElementById('bt-gear');
            const previousFocus = document.activeElement;
            const dialog = document.createElement('div');
            dialog.id = 'bt-export-dialog';
            dialog.setAttribute('role', 'dialog');
            dialog.setAttribute('aria-modal', 'true');
            dialog.setAttribute('aria-labelledby', 'bt-export-title');
            dialog.setAttribute('aria-describedby', 'bt-export-body');
            dialog.setAttribute('dir', 'auto');
            const escText = (value) => String(value).replace(/[&<>"]/g,
                c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));
            const button = (action, label, primary = false) =>
                `<button type="button" class="bt-export-btn${primary ? ' bt-export-primary' : ''}" data-export-action="${action}">${escText(label)}</button>`;
            const notes = [];
            const actions = [];
            let title = t.exportPartialTitle;
            let body = exportFill(t.exportPartialBody, {
                done: snap.translated, total: snap.total, missing: snap.missing });
            if (part) {
                title = exportFill(t.exportPart, part);
                body = t.exportPartBody;
                actions.push(button('download-part', title, true));
            } else {
                if (snap.oversized) notes.push(exportFill(t.exportOversizedNote, { n: snap.oversized }));
                if (snap.failed) notes.push(exportFill(t.exportFailedNote, { n: snap.failed }));
                if (snap.translated) actions.push(button('download-partial', t.exportDownloadPartial, true));
                if (snap.eligible) {
                    const label = multipart ? t.exportTranslateParts : t.exportTranslateMissing;
                    actions.push(button(multipart ? 'translate-parts' : 'translate-missing', `${label} (${snap.eligible})`));
                }
            }
            actions.push(button('cancel', t.exportCancel));
            dialog.innerHTML =
                `<div class="bt-export-title" id="bt-export-title">${escText(title)}</div>` +
                `<p class="bt-export-body" id="bt-export-body">${escText(body)}</p>` +
                notes.map(note => `<p class="bt-export-note">${escText(note)}</p>`).join('') +
                `<div class="bt-export-actions">${actions.join('')}</div>`;
            document.body.appendChild(dialog);
            let settled = false;
            const finish = (action) => {
                if (settled) return;
                settled = true;
                cancelExportDialog = null;
                document.removeEventListener('keydown', onKeydown, true);
                dialog.remove();
                const restore = gear && document.contains(gear) ? gear : previousFocus;
                if (readerRouteActive && restore && typeof restore.focus === 'function') restore.focus();
                resolve(action);
            };
            cancelExportDialog = () => finish('cancel');
            const onKeydown = (event) => {
                if (event.key === 'Escape') {
                    event.preventDefault();
                    finish('cancel');
                } else if (event.key === 'Tab') {
                    const buttons = Array.from(dialog.querySelectorAll('button'));
                    if (!buttons.length) return;
                    if (event.shiftKey && document.activeElement === buttons[0]) {
                        event.preventDefault();
                        buttons[buttons.length - 1].focus();
                    } else if (!event.shiftKey && document.activeElement === buttons[buttons.length - 1]) {
                        event.preventDefault();
                        buttons[0].focus();
                    }
                }
            };
            document.addEventListener('keydown', onKeydown, true);
            dialog.querySelectorAll('[data-export-action]').forEach(button => {
                button.onclick = () => finish(button.dataset.exportAction);
            });
            // Prefer a download over an action that can submit missing text.
            const firstButton = dialog.querySelector('[data-export-action="download-part"]')
                || dialog.querySelector('[data-export-action="download-partial"]')
                || dialog.querySelector('[data-export-action="translate-missing"]')
                || dialog.querySelector('[data-export-action="translate-parts"]')
                || dialog.querySelector('[data-export-action="cancel"]');
            if (firstButton) window.requestAnimationFrame(() => firstButton.focus());
        });
    }

    async function loadExportLimits(snap) {
        const limits = await withRequestDeadline(12000, async signal => {
            const response = await fetchWithSessionRefresh(() => fetch(`${TRANSLATOR_URL}/export/limits`, {
                method: 'GET', headers: apiRequestHeaders(),
                credentials: apiRequestCredentials(), cache: 'no-store', signal,
            }), { userAction: true, isCurrent: () => !signal.aborted && exportSnapshotIsCurrent(snap) });
            return response?.ok ? response.json() : null;
        });
        const keys = ['max_paragraphs', 'max_paragraph_chars', 'max_total_chars',
            'max_title_chars', 'max_content_bytes'];
        if (!limits || !keys.every(key => Number.isSafeInteger(limits[key]) && limits[key] > 0)) return null;
        // The managed nginx location also enforces a 3 MiB body limit.
        return TRANSLATOR_URL === '/bt-api'
            ? { ...limits, max_content_bytes: Math.min(limits.max_content_bytes, 3 * 1024 * 1024) }
            : limits;
    }

    // Plan the entire download before sending a part. Count the UTF-8 bytes
    // of escaped JSON exactly once per paragraph, including array separators.
    function planExport(snap, limits) {
        const payload = {
            title: (document.title || t.exportTitleFallback).trim(),
            source_lang: snap.token.source, target_lang: snap.token.target,
            book_id: snap.token.book_id, chapter_id: snap.token.chapter_id,
            paragraphs: [],
        };
        payload.title = Array.from(payload.title).slice(0, limits.max_title_chars).join('');
        const size = value => new Blob([JSON.stringify(value)]).size;
        const base = size(payload);
        // Even a single nonempty string needs two quotes and one byte.
        if (base + 3 > limits.max_content_bytes) return null;
        const parts = [];
        let bytes = base;
        let chars = 0;
        for (const text of snap.texts) {
            const length = Array.from(text).length;
            const encoded = size(text);
            if (length > limits.max_paragraph_chars || length > limits.max_total_chars
                    || base + encoded > limits.max_content_bytes) return null;
            if (payload.paragraphs.length && (payload.paragraphs.length >= limits.max_paragraphs
                    || chars + length > limits.max_total_chars
                    || bytes + 1 + encoded > limits.max_content_bytes)) {
                parts.push(JSON.stringify(payload));
                payload.paragraphs = [];
                bytes = base;
                chars = 0;
            }
            bytes += encoded + (payload.paragraphs.length ? 1 : 0);
            chars += length;
            payload.paragraphs.push(text);
        }
        if (payload.paragraphs.length) parts.push(JSON.stringify(payload));
        return parts;
    }

    async function downloadExportedEpub(snap, parts) {
        const current = () => exportSnapshotIsCurrent(snap) && exportTextsUnchanged(snap);
        const name = snap.complete ? 'translation-complete' : 'translation-partial';
        for (const [index, body] of parts.entries()) {
            const part = { i: index + 1, n: parts.length };
            if (parts.length > 1 && await promptExportAction(snap, { part }) !== 'download-part') {
                showToast(t.exportCancelled);
                return false;
            }
            if (!current()) {
                showToast(t.exportStale);
                return false;
            }
            const blob = await withRequestDeadline(REQUEST_TIMEOUT_MS, async signal => {
                const response = await fetchWithSessionRefresh(() => fetch(`${TRANSLATOR_URL}/export/epub`, {
                    method: 'POST', headers: apiRequestHeaders({ json: true }),
                    credentials: apiRequestCredentials(), body, signal,
                }), { userAction: true, isCurrent: () => !signal.aborted && current() });
                if (!response?.ok) throw new Error('EPUB export failed');
                return response.blob();
            });
            if (!current()) {
                showToast(t.exportStale);
                return false;
            }
            const url = URL.createObjectURL(blob);
            const anchor = document.createElement('a');
            anchor.href = url;
            const suffix = parts.length > 1 ? `-part-${part.i}-of-${part.n}` : '';
            anchor.download = `${name}${suffix}.epub`;
            document.body.appendChild(anchor);
            anchor.click();
            anchor.remove();
            setTimeout(() => URL.revokeObjectURL(url), 5000);
        }
        showToast(snap.complete
            ? exportFill(t.exportDoneComplete, { done: snap.translated, total: snap.total })
            : exportFill(t.exportDonePartial, {
                done: snap.translated, total: snap.total, missing: snap.missing }));
        return true;
    }

    function releaseExportWork() {
        exportWork?.onIdle?.();
        exportWork = null;
    }

    async function completeMissingForExport(snap) {
        // Explicit consent was given in the dialog. Retry failed entries
        // and queue the unvisited ones through the normal pump so policy,
        // rate limiting and failure marking stay identical to reading.
        // Oversized entries are never sent: one such paragraph would fail
        // the whole batch server-side.
        if (!exportSnapshotIsCurrent(snap)) return null;
        const eligible = snap.entries.filter(
            entry => entry.translation === null && !entry.oversized);
        if (!eligible.length) return buildExportSnapshot();
        eligible.forEach(entry => {
            failedParagraphs.delete(entry.hash);
            if (isBadTranslation(translatedParagraphs[entry.hash])) {
                delete translatedParagraphs[entry.hash];
            }
        });
        const work = { snap, pending: eligible.reverse() };
        exportWork = work;
        try {
            if (ui.mode === 'off') setMode('bilingual', { silent: true });
            else await translateCurrentPage();
            // Each batch has its own deadline. A large chapter may take
            // longer than one request, so wait for idle or invalidation.
            if (exportWork === work && isPumpRunning) {
                await new Promise(resolve => { work.onIdle = resolve; });
            }
            if (exportWork !== work || !exportSnapshotIsCurrent(snap)) return null;
            return buildExportSnapshot();
        } finally {
            if (exportWork === work) releaseExportWork();
        }
    }

    async function runExportFlow(snap) {
        const limits = await loadExportLimits(snap).catch(() => null);
        if (!exportSnapshotIsCurrent(snap)) {
            showToast(t.exportStale);
            return false;
        }
        if (!limits) {
            showToast(t.exportLimitsUnavailable);
            return false;
        }
        paragraphLimit = Math.min(CLIENT_MAX_PARAGRAPH_CHARS, limits.max_paragraph_chars);
        let current = buildExportSnapshot();
        for (;;) {
            const parts = planExport(current, limits);
            if (!parts) {
                showToast(t.exportOverLimit);
                return false;
            }
            if (current.complete) return downloadExportedEpub(current, parts);
            const multipart = parts.length > 1 || current.translated + current.eligible > limits.max_paragraphs;
            const action = await promptExportAction(current, { multipart });
            if (action === 'cancel') {
                showToast(t.exportCancelled);
                return false;
            }
            if (action === 'download-partial') return downloadExportedEpub(current, parts);
            const after = await completeMissingForExport(current);
            if (!after) {
                showToast(t.exportStale);
                return false;
            }
            if (after.total === 0) {
                showToast(t.exportEmpty);
                return false;
            }
            current = after;
        }
    }

    function exportTranslatedEpub() {
        if (exportInProgress) return Promise.resolve(false);
        const snap = buildExportSnapshot();
        if (snap.total === 0) {
            showToast(t.exportEmpty);
            return Promise.resolve(false);
        }
        if (!TRANSLATOR_URL) {
            showToast(snap.translated ? t.exportFailed : t.exportEmpty);
            return Promise.resolve(false);
        }
        if (!availableLangCodes.has(SOURCE_LANG)) {
            showToast(t.sourceUnknown);
            return Promise.resolve(false);
        }
        exportInProgress = true;
        return runExportFlow(snap).catch(() => {
            showToast(exportScopeIsCurrent(snap) ? t.exportFailed : t.exportStale);
            return false;
        }).finally(() => {
            paragraphLimit = CLIENT_MAX_PARAGRAPH_CHARS;
            exportInProgress = false;
        });
    }

    // ── Translation engine ─────────────────────────────────────────────
    const FIRST_VISIBLE_CHUNK = 1; // minimize time to the first translated paragraph
    const VISIBLE_CHUNK = boundedInteger(cfg.batchSize, 1, 50, 5);
    const PREFETCH_CHUNK = VISIBLE_CHUNK;
    const PREFETCH_GAP_MS = boundedInteger(cfg.prefetchGapMs, 0, 10000, 0);
    const REQUEST_TIMEOUT_MS = 90000; // client-side safety net so a hung request can't freeze the UI
    const PROVIDER_POLICY_TIMEOUT_MS = boundedInteger(cfg.providerPolicyTimeoutMs, 100, 30000, 8000);

    // Server rejects paragraphs beyond BT_MAX_PARAGRAPH_CHARS (default 8000)
    // with a 413 that would fail the WHOLE batch. Skip oversized elements
    // client-side — they are almost always mis-detected wrappers, not prose.
    const CLIENT_MAX_PARAGRAPH_CHARS = 7500;
    let paragraphLimit = CLIENT_MAX_PARAGRAPH_CHARS;

    function paragraphTooLong(text) {
        // Both engines count Unicode scalar values, not UTF-16 code units.
        return text.length > paragraphLimit && Array.from(text).length > paragraphLimit;
    }

    function apiRequestCredentials() {
        return configuredCredentials || (
            AUTH_MODE === 'forwarded'
                ? 'include'
                : (AUTH_MODE === 'cwa_session' || AUTH_MODE === 'reader_session'
                    ? (cfg.sendCredentials === true ? 'include' : 'same-origin')
                    : 'omit')
        );
    }

    function apiRequestHeaders({ json = false } = {}) {
        const headers = {};
        if (json) headers['Content-Type'] = 'application/json';
        if (AUTH_MODE === 'token' && cfg.apiToken) {
            headers['X-BT-Token'] = cfg.apiToken;
        }
        return headers;
    }

    function validProviderPolicy(policy) {
        if (!policy || typeof policy !== 'object' || Array.isArray(policy)) return false;
        const keys = Object.keys(policy).sort();
        return keys.length === 3 && keys[0] === 'fallback'
            && keys[1] === 'generation' && keys[2] === 'primary'
            && (policy.primary === 'local' || policy.primary === 'remote')
            && (policy.fallback === null
                || policy.fallback === 'local'
                || policy.fallback === 'remote')
            && typeof policy.generation === 'string'
            && /^[a-f0-9]{32}$/.test(policy.generation);
    }

    async function loadProviderPolicy({ force = false, preserveConsent = false } = {}) {
        if (!force && providerPolicyState) return true;
        if (providerPolicyPromise) return providerPolicyPromise;
        if (!TRANSLATOR_URL) return false;
        const previousPolicy = providerPolicyState;
        const consentScope = preserveConsent && cloudFallbackConsent() ? cloudFallbackBook : null;
        const consentGeneration = readerScopeGeneration;
        const requestGeneration = generation;
        if (force) {
            providerPolicyState = null;
            cloudFallbackBook = null;
            buildMenu();
        }
        providerPolicyPromise = withRequestDeadline(PROVIDER_POLICY_TIMEOUT_MS, async signal => {
            const response = await fetchWithSessionRefresh(() => fetch(`${TRANSLATOR_URL}/provider-policy`, {
                method: 'GET', headers: apiRequestHeaders(),
                credentials: apiRequestCredentials(), cache: 'no-store', signal,
            }), { isCurrent: () => !signal.aborted });
            if (!response?.ok || signal.aborted) return false;
            const policy = await response.json();
            if (signal.aborted || !validProviderPolicy(policy)) return false;
            if (policy.primary === 'local') remoteApprovalRequired = false;
            else if (lastPrimaryLocality === 'local') remoteApprovalRequired = true;
            lastPrimaryLocality = policy.primary;
            providerPolicyState = policy;
            if (policy.fallback !== 'remote') cloudFallbackBook = null;
            else if (consentScope && readerScopeGeneration === consentGeneration
                    && generation === requestGeneration && readerBookIsCurrent(consentScope)
                    && previousPolicy?.generation === policy.generation
                    && previousPolicy.primary === policy.primary
                    && previousPolicy.fallback === policy.fallback) {
                cloudFallbackBook = consentScope;
            }
            buildMenu();
            return true;
        }).catch(e => {
            if (e.name !== 'AbortError') console.error('[BookTranslator] provider privacy policy unavailable');
            return false;
        }).finally(() => { providerPolicyPromise = null; });
        return providerPolicyPromise;
    }

    function requestStillCurrent(expectedGeneration) {
        return expectedGeneration === generation && availableLangCodes.has(SOURCE_LANG)
            && ui.mode !== 'off' && readerBookIsCurrent() && !isOffline;
    }

    function collectUncached(elements) {
        const out = [];
        const seen = new Set();
        const contexts = elementContextIds(elements);
        const scope = translationScope();
        for (const el of elements) {
            const text = getParagraphText(el);
            if (!text || text.length < 2) continue;
            if (paragraphTooLong(text)) {
                console.warn(`[BookTranslator] skipping oversized element (${text.length} chars) — likely a container, not a paragraph`);
                continue;
            }
            const hash = cacheKeyForText(text, contexts.get(el), scope);
            if (translatedParagraphs[hash] || failedParagraphs.has(hash) || seen.has(hash)) continue;
            seen.add(hash);
            out.push({ el, text, hash });
        }
        return out;
    }

    // Abort the consumer's wait even if a shared session refresh or body
    // decoder is still pending. Other consumers retain their own deadlines.
    async function withRequestDeadline(ms, work) {
        const controller = requests.start();
        const { signal } = controller;
        let onAbort;
        let btTimedOut = false;
        const aborted = new Promise((_, reject) => {
            onAbort = () => reject(new DOMException('Request interrupted',
                btTimedOut ? 'TimeoutError' : 'AbortError'));
            signal.addEventListener('abort', onAbort, { once: true });
        });
        const timer = setTimeout(() => { btTimedOut = true; controller.abort(); }, ms);
        try {
            return await Promise.race([work(signal), aborted]);
        } finally {
            clearTimeout(timer);
            signal.removeEventListener('abort', onAbort);
            requests.release(controller);
        }
    }

    async function postBatch(texts, expectedGeneration = generation, stillAllowed = () => true) {
        if (!TRANSLATOR_URL) {
            console.error('[BookTranslator] HTTPS requires a same-origin or TLS apiUrl');
            return { error: 'configuration' };
        }
        const epoch = offlineEpoch;
        const ready = await loadProviderPolicy();
        // The policy request contains no paragraphs. Reconnect can safely
        // rediscover this work even if the offline event was very brief.
        if (isOffline || epoch !== offlineEpoch) return { error: 'aborted' };
        if (!ready || remoteApprovalRequired || !requestStillCurrent(expectedGeneration)) {
            return { error: 'configuration' };
        }
        if (!stillAllowed()) return { error: 'aborted' };
        const submit = async signal => {
            const headers = apiRequestHeaders({ json: true });
            const scope = translationScope();
            const preferenceScope = bookScopeId();
            const requestCredentials = apiRequestCredentials();
            const requestBody = () => JSON.stringify({
                paragraphs: texts,
                source_lang: SOURCE_LANG,
                target_lang: TARGET_LANG,
                book_id: scope.book_id,
                chapter_id: scope.chapter_id,
                allow_cloud_fallback: cloudFallbackConsent(preferenceScope),
                provider_policy: providerPolicyState
            });
            const send = () => fetch(`${TRANSLATOR_URL}/translate/batch`, {
                method: 'POST',
                headers,
                credentials: requestCredentials,
                body: requestBody(),
                signal,
            });
            const resp = await fetchWithSessionRefresh(send, {
                isCurrent: () => !signal.aborted && stillAllowed()
                    && requestStillCurrent(expectedGeneration),
                beforeRetry: async () => await loadProviderPolicy({ force: true, preserveConsent: true })
                    && !remoteApprovalRequired,
            });
            if (signal.aborted) return { error: 'interrupted' };
            if (!resp) return { error: 'configuration' };
            if (!resp.ok) {
                if (resp.status === 409) {
                    providerPolicyState = null;
                    cloudFallbackBook = null;
                    await loadProviderPolicy({ force: true });
                    return { error: 'policy_changed' };
                }
                if (resp.status === 429) {
                    let r = {};
                    try { r = await resp.json(); } catch(e) {}
                    const safeAdmission = r.retry_safe === true
                        && (r.scope === 'api_admission'
                            || r.scope === 'auth_admission');
                    if (!safeAdmission) {
                        return { error: 'provider_unavailable' };
                    }
                    let after = Number(r.retry_after || resp.headers.get('Retry-After'));
                    if (!Number.isFinite(after) || after <= 0) {
                        after = BT_CLIENT_RATE_LIMIT_BACKOFF_MS / 1000;
                    }
                    after = Math.min(BT_CLIENT_MAX_RETRY_AFTER_SECONDS, Math.max(1, after));
                    return { error: 'rate_limited', retry_after: after };
                }
                return null;
            }
            return await resp.json();
        };
        try {
            return await withRequestDeadline(REQUEST_TIMEOUT_MS, submit);
        } catch (e) {
            if (e.name === 'TimeoutError') return { error: 'timeout' };
            if (e.name === 'AbortError') return { error: 'interrupted' };
            throw e;
        }
    }

    async function pumpQueue() {
        if (isPumpRunning) return;
        isPumpRunning = true;
        
        try {
            while (ui.mode !== 'off' && readerRouteActive && !isOffline) {
                const now = Date.now();
                if (rateLimitUntil > now) {
                    refreshStatus();
                    await new Promise(r => setTimeout(r, Math.min(1000, rateLimitUntil - now)));
                    continue;
                }
                
                // Rediscovery may have queued the same paragraph while an
                // earlier request was still pending. Recheck terminal failures.
                const seenHash = new Set();
                const eligible = x => {
                    if (x.gen !== generation || translatedParagraphs[x.hash]
                            || failedParagraphs.has(x.hash) || seenHash.has(x.hash)) return false;
                    seenHash.add(x.hash);
                    return true;
                };
                visibleQueue = visibleQueue.filter(eligible);
                prefetchQueue = prefetchEnabled ? prefetchQueue.filter(eligible) : [];
                
                const work = exportWork;
                const completing = work && work.pending.length && visibleQueue.length === 0;
                if (!completing && visibleQueue.length === 0 && prefetchQueue.length === 0) {
                    break; // Nothing to do
                }

                if (visibleQueue.length === 0 && (completing || prefetchQueue.length > 0)
                        && nextPrefetchAt > now) {
                    isPrefetching = false;
                    refreshStatus();
                    await waitForPrefetchGap(nextPrefetchAt - now);
                    continue;
                }
                
                let isVisible = false;
                let batch = [];
                if (visibleQueue.length > 0) {
                    const chunkSize = firstVisibleBatchCompleted
                        ? VISIBLE_CHUNK : FIRST_VISIBLE_CHUNK;
                    batch = visibleQueue.slice(0, chunkSize);
                    visibleQueue = visibleQueue.slice(chunkSize);
                    isVisible = true;
                } else if (completing) {
                    if (!exportScopeIsCurrent(work.snap)) {
                        releaseExportWork();
                        continue;
                    }
                    while (batch.length < PREFETCH_CHUNK && work.pending.length) {
                        const entry = work.pending.pop();
                        if (!translatedParagraphs[entry.hash] && !failedParagraphs.has(entry.hash)) {
                            batch.push({ ...entry, gen: generation });
                        }
                    }
                    if (!batch.length) continue;
                } else {
                    batch = prefetchQueue.slice(0, PREFETCH_CHUNK);
                    prefetchQueue = prefetchQueue.slice(PREFETCH_CHUNK);
                }

                // A user can turn a page while an earlier batch waits behind
                // another request. Re-check visible work at admission time so
                // a still-connected but now clipped paragraph is never sent.
                if (isVisible) {
                    const visibleNow = new Set(getVisibleParagraphs());
                    batch = batch.filter(item => visibleNow.has(item.el)
                        && isCurrentReaderElement(item.el)
                        && getParagraphText(item.el) === item.text);
                    if (batch.length === 0) continue;
                }
                
                isTranslating = isVisible;
                isPrefetching = !isVisible;
                inflightCount = batch.length;
                refreshStatus();

                // Network failures and timeouts are ambiguous: the server may
                // still be translating after the browser gives up. Mark them
                // terminal for this session and require an explicit user retry.
                const markBatchFailed = (items) => {
                    items.forEach(x => {
                        failedParagraphs.add(x.hash);
                        rateLimitResponses.delete(x.hash);
                    });
                    chapterDone += items.length;
                    errorCount++;
                };

                // Only an explicitly retry-safe admission 429 reaches this path.
                const requeueRateLimited = (items) => {
                    const keep = [];
                    const dropped = [];
                    items.forEach(x => {
                        const responses = (rateLimitResponses.get(x.hash) || 0) + 1;
                        rateLimitResponses.set(x.hash, responses);
                        if (responses < BT_CLIENT_MAX_RATE_LIMIT_RESPONSES) keep.push(x);
                        else dropped.push(x);
                    });
                    if (dropped.length) markBatchFailed(dropped);
                    if (isVisible) visibleQueue.unshift(...keep);
                    else if (completing) work.pending.push(...keep.reverse());
                    else prefetchQueue.unshift(...keep);
                    return keep.length;
                };

                let data = null;
                nextPrefetchAt = Date.now() + PREFETCH_GAP_MS;
                try {
                    data = await postBatch(batch.map(b => b.text), batch[0].gen,
                        () => !completing || (exportWork === work && exportScopeIsCurrent(work.snap)
                            && batch.every(exportEntryIsCurrent)));
                } catch (e) {
                    if (batch[0].gen !== generation || ui.mode === 'off' || !readerRouteActive) continue;
                    console.error("Translation request failed:", e);
                    markBatchFailed(batch);
                    inflightCount = 0;
                    refreshStatus();
                    continue;
                }

                inflightCount = 0;

                // Stale-response guard: page/language/mode may have changed
                // while the request was in flight. Never let an old batch
                // pollute cache, counters, or DOM.
                if ((batch.length ? batch[0].gen : generation) !== generation
                        || ui.mode === 'off' || !readerRouteActive) {
                    refreshStatus();
                    continue;
                }

                if (data && data.error === 'aborted') {
                    // No submission occurred. Reconnection rebuilds visible work.
                    continue;
                }

                if (data && data.error === 'rate_limited') {
                    if (requeueRateLimited(batch) > 0) {
                        rateLimitUntil = Date.now() + (data.retry_after * 1000);
                    }
                    // errorCount not incremented for rate limit
                    refreshStatus();
                    continue;
                }

                if (!data || data.error === 'timeout' || !Array.isArray(data.translations)) {
                    markBatchFailed(batch);
                    refreshStatus();
                    continue;
                }

                const stillCurrent = (item) => isCurrentReaderElement(item.el)
                    && getParagraphText(item.el) === item.text;
                let stored = false, anyGood = false;
                data.translations.forEach((tr, idx) => {
                    if (idx >= batch.length) return; // defensive: never trust response length
                    if (!isBadTranslation(tr) && stillCurrent(batch[idx])) {
                        translatedParagraphs[batch[idx].hash] = tr;
                        rateLimitResponses.delete(batch[idx].hash);
                        stored = true;
                        anyGood = true;
                    }
                });

                // Split the batch into translated vs failed (backend error
                // markers / empty). Only an explicit user action retries a
                // failed paragraph; successful entries remain available.
                const succeeded = batch.filter(b => stillCurrent(b) && translatedParagraphs[b.hash]);
                chapterDone += succeeded.length;
                if (isVisible && succeeded.length > 0) {
                    firstVisibleBatchCompleted = true;
                }
                const failed = batch.filter(b => stillCurrent(b) && !translatedParagraphs[b.hash]);
                if (failed.length) markBatchFailed(failed);
                else if (anyGood) errorCount = 0;
                if (!isVisible) isPrefetching = false;
                else isTranslating = false;
                refreshStatus();
                
                if (stored) {
                    schedulePersist();
                    if (isVisible && batch[0].gen === generation) {
                        // Re-read the viewport after the network wait. Paint from
                        // cache and refresh both queues in that same pass.
                        translateCurrentPage(succeeded.map(item => item.el));
                    }
                }
            }
        } finally {
            isPumpRunning = false;
            exportWork?.onIdle?.();
            isTranslating = false;
            isPrefetching = false;
            refreshStatus();
        }
    }

    async function translateCurrentPage(completed = []) {
        if (ui.mode === 'off' || !readerRouteActive) return;
        if (syncCacheClearEpoch() || pendingCacheClear(cacheClearEpoch)) return;
        if (destinationContentPending()) return;
        
        const myGen = generation;
        const idoc = getReaderDoc();
        if (idoc) {
            const detected = detectBookLanguage(idoc);
            if (detected && detected !== detectedSourceLang) {
                detectedSourceLang = detected;
                if (SOURCE_LANG_SETTING === 'Auto') {
                    SOURCE_LANG = detected;
                    const sourcePicker = document.getElementById('bt-source-lang');
                    if (sourcePicker) sourcePicker.innerHTML = sourceLanguageOptions(SOURCE_LANG_SETTING, detectedSourceLang);
                }
            }
        }
        if (idoc && READER_TYPE === 'cwa') {
            ensureIframeStyles(idoc);
        }
        applyReaderTheme(idoc);

        // A source language is consent-critical request context. Do not infer
        // it from the browser or reader shell; require verified book content
        // metadata or an explicit picker value before sending text.
        if (!availableLangCodes.has(SOURCE_LANG)) {
            visibleQueue = [];
            prefetchQueue = [];
            isTranslating = false;
            isPrefetching = false;
            refreshStatus();
            return;
        }

        let visibleEls = getVisibleParagraphs();
        // Reuse this pass for the CWA anchor. An inline replacement may
        // shrink enough to reveal more paragraphs without a relocation event.
        // Measure only the newly translated elements and rescan on real reflow.
        const visible = new Set(visibleEls);
        const changed = ui.mode === 'translated' ? completed.filter(el => visible.has(el)) : [];
        const before = changed.map(rectForElement);
        renderMode(visibleEls, visibleEls);
        if (changed.some((el, i) => {
            const rect = rectForElement(el);
            return rect.width !== before[i].width || rect.height !== before[i].height;
        })) {
            visibleEls = getVisibleParagraphs();
            renderMode(visibleEls, visibleEls);
        }

        if (READER_TYPE === 'kavita') {
            lastPageMarker = visibleEls[0] || null;
            pendingPageMarker = null;
        }
        visibleQueue = collectUncached(visibleEls).map(x => ({...x, gen: myGen}));
        
        prefetchQueue = [];
        if (prefetchEnabled) {
            const allParagraphs = getParagraphs();
            const visibleSet = new Set(visibleEls);
            // Find the last visible paragraph, then inspect only the bounded
            // forward window instead of filtering the rest of a long chapter.
            let lastVisibleIdx = -1;
            for (let i = allParagraphs.length - 1; i >= 0; i--) {
                if (visibleSet.has(allParagraphs[i])) {
                    lastVisibleIdx = i;
                    break;
                }
            }
            const maxAhead = boundedInteger(cfg.maxPrefetchParagraphs, 1, 50, 8);
            const forwardSlice = [];
            for (let i = lastVisibleIdx + 1;
                    i < allParagraphs.length && forwardSlice.length < maxAhead; i++) {
                if (!visibleSet.has(allParagraphs[i])) forwardSlice.push(allParagraphs[i]);
            }
            prefetchQueue = collectUncached(forwardSlice).map(x => ({...x, gen: myGen}));
        }
        // No snapshot total here: refreshStatus derives done/total live from
        // chapterDone + inflight + queues (see chapterProgress), so re-triggers
        // on page turns / iframe mutations can only ADD newly-discovered work.

        refreshStatus();
        // A running pump may currently own an interruptible background delay.
        // Wake it after publishing the new queues so visible work is admitted
        // immediately instead of inheriting prefetch pacing.
        requests.wakePrefetch();
        pumpQueue();
    }

    function isCurrentReaderElement(el) {
        const root = getReaderRoot();
        return !!(el && el.isConnected && root && root.contains(el));
    }

    // ── Iframe styling (parent-page CSS does not cascade into the EPUB iframe) ──
    const IFRAME_STYLE_ID = 'bt-injected-styles';
    const IFRAME_CSS = `
:root,html{--bt-translation-color:#0c508e;--bt-translation-border:#4680bb;--bt-translation-bg:#eff6ff;}
html[data-bt-theme="dark"]{--bt-translation-color:#b8d9ff;--bt-translation-border:#75a8ee;--bt-translation-bg:#172534;}
html[data-bt-theme="sepia"]{--bt-translation-color:#603b23;--bt-translation-border:#986a46;--bt-translation-bg:#eee2cb;}
.bt-translation{display:block;margin:0.5em 0 0.25em;padding:0.15em 0 0.15em 0.7em;border-left:3px solid var(--bt-translation-border);background:var(--bt-translation-bg);color:var(--bt-translation-color)!important;font-style:italic;font-weight:normal;line-height:1.5;}
.bt-heading-translation{border-left:none;padding-left:0;font-size:0.85em;margin-top:0.3em;break-inside:avoid;page-break-inside:avoid;}
html[data-bt-preset="contrast"]{--bt-translation-color:#003478;}
html[data-bt-theme="dark"][data-bt-preset="contrast"]{--bt-translation-color:white;}
html[data-bt-preset="large"] .bt-translation{line-height:1.8;}
.bt-feedback{display:inline-flex;gap:4px;}
.bt-fb-btn{border:0;border-radius:6px;min-width:24px;min-height:24px;cursor:pointer;background:var(--bt-translation-bg);color:var(--bt-translation-color);}
.bt-fb-btn.bt-fb-active{box-shadow:inset 0 0 0 2px currentColor;}
.bt-fb-btn:focus-visible,.bt-original-link:focus-visible{outline:2px solid currentColor;}
@media(prefers-reduced-motion:reduce){.bt-translation,.bt-fb-btn,.bt-loading{animation:none!important;transition:none!important;}}
.bt-center{text-align:center;}
.bt-loading{opacity:0.6;font-style:italic;}
.bt-original-links[role="group"]{display:inline-flex;gap:0.45em;margin-left:0.4em;font-style:normal;font-size:0.9em;}
.bt-original-links:not([role="group"]){display:contents;}
.bt-original-link{text-decoration:underline;text-underline-offset:0.12em;cursor:pointer;}
.bt-original-link > *{pointer-events:none;}
.bt-reference-target{position:absolute;width:0;height:0;overflow:hidden;}
.bt-reference-target::before,.bt-reference-target::after{content:none!important;}
`;

    function ensureIframeStyles(idoc) {
        try {
            if (!idoc || idoc.getElementById(IFRAME_STYLE_ID)) return;
            const style = idoc.createElement('style');
            style.id = IFRAME_STYLE_ID;
            style.textContent = IFRAME_CSS;
            (idoc.head || idoc.documentElement).appendChild(style);
        } catch (e) { /* cross-origin or detached doc — ignore */ }
    }

    function applyReaderTheme(idoc) {
        try {
            if (!idoc || !idoc.body) return;
            const win = idoc.defaultView || window;
            let m;
            const content = READER_TYPE === 'kavita' ? getReaderRoot() : idoc.body;
            for (let node = content; node; node = node.parentElement) {
                const channels = win.getComputedStyle(node).backgroundColor.match(/[\d.]+/g);
                if (channels?.length >= 3 && Number(channels[3] ?? 1) > 0) {
                    m = channels;
                    break;
                }
            }
            idoc.documentElement.dataset.btPreset = stylePreset;
            let theme = 'light';
            if (m && m.length >= 3) {
                const [r, g, b] = m.map(Number);
                const lum = 0.2126 * r + 0.7152 * g + 0.0722 * b;
                if (lum < 110) theme = 'dark';
                else if (r >= g && g > b && (r - b) > 12) theme = 'sepia';
            }
            idoc.documentElement.dataset.btTheme = theme;
        } catch (e) { /* ignore */ }
    }

    // ── Rendering ──────────────────────────────────────────────────────
    // Original children of inline-replaced elements (including reader event handlers). dataset.originalText
    // (plain text) remains the marker + hash source, but restoring from it
    // would permanently strip markup. Keeping nodes avoids reparsing EPUB
    // markup through an innerHTML sink during restoration.
    const originalContent = new WeakMap();
    const movedReferenceLinks = new WeakMap();
    const decorations = new WeakSet();

    function ownedChild(el, className) {
        // The overlay appends translation and feedback at the end. On a
        // repaint, find them without copying or traversing the host's prose.
        for (let child = el.lastElementChild; child; child = child.previousElementSibling) {
            if (decorations.has(child) && child.classList.contains(className)) return child;
        }
        return null;
    }

    function removeDecorations(root) {
        root.querySelectorAll('.bt-translation, .bt-feedback, .bt-original-links').forEach(node => {
            if (decorations.has(node)) node.remove();
        });
    }

    function restoreReferenceLinks(el) {
        for (const { link, marker, attributes, label, listeners } of movedReferenceLinks.get(el) || []) {
            for (const [type, listener] of listeners) link.removeEventListener(type, listener);
            if (label) label.remove();
            for (const [name, value] of attributes) {
                if (value === null) link.removeAttribute(name);
                else link.setAttribute(name, value);
            }
            marker.replaceWith(link);
        }
        movedReferenceLinks.delete(el);
    }

    function followInternalReference(link, href) {
        const doc = link.ownerDocument;
        if (href.startsWith('#')) {
            let id;
            try { id = decodeURIComponent(href.slice(1)); } catch (e) { return; }
            const target = doc.getElementById(id) || Array.from(doc.getElementsByName(id))[0];
            if (target) target.scrollIntoView();
            return; // A missing fragment must not jump to the chapter start.
        }
        const rendition = window.reader && window.reader.rendition;
        if (READER_TYPE !== 'cwa' || typeof rendition?.display !== 'function') return;
        try {
            // Use only the authoritative spine href, not the cache's CFI,
            // index or document-URL fallback.
            const documentBase = doc.querySelector('base')?.getAttribute('href')?.trim();
            const relativeBase = documentBase && !/^[a-z][a-z0-9+.-]*:/i.test(documentBase)
                && !documentBase.startsWith('//') && !documentBase.startsWith('#');
            const chapter = relativeBase ? documentBase : rendition.currentLocation?.()?.start?.href;
            if (typeof chapter !== 'string' || !chapter || /^epubcfi\(|^\d+$/i.test(chapter)) return;
            const base = new URL(chapter, 'https://epub.invalid/');
            const destination = new URL(href, base);
            if (base.origin === 'https://epub.invalid' && destination.origin === base.origin) {
                Promise.resolve(rendition.display(destination.pathname.slice(1) + destination.search + destination.hash))
                    .catch(() => {});
            }
        } catch (e) { /* reader not ready or invalid spine href */ }
    }

    function moveOriginalReference(el, link, references, { href, internal, kavita }) {
        const marker = link.ownerDocument.createComment('bt-reference');
        link.replaceWith(marker);
        const attributes = ['href', 'class', 'aria-label', 'role', 'tabindex', 'rel']
            .map(name => [name, link.getAttribute(name)]);
        const text = link.textContent.trim();
        const label = text ? null : link.ownerDocument.createTextNode(t.originalLink);
        if (label) link.appendChild(label);
        link.classList.add('bt-original-link');
        link.setAttribute('aria-label', text ? `${t.originalLink}: ${text}` : t.originalLink);
        const listeners = [];
        const on = (type, listener) => {
            link.addEventListener(type, listener);
            listeners.push([type, listener]);
        };
        if (kavita) {
            // Preserve the host's actual page/part anchor and handlers, never
            // expose its no-op JavaScript URL on the reference.
            link.setAttribute('href', '#');
            on('click', event => event.preventDefault());
            on('auxclick', event => event.preventDefault());
        } else if (internal) {
            // A non-navigating, keyboard-accessible anchor allows the original
            // reader's direct and delegated handlers to consume the event.
            // No raw EPUB resource can be opened by auxiliary clicks.
            link.removeAttribute('href');
            link.setAttribute('role', 'link');
            link.setAttribute('tabindex', '0');
            on('keydown', event => {
                if (event.key === 'Enter') { event.preventDefault(); link.click(); }
            });
            on('click', event => {
                // Wait until all host listeners, including delegated ones,
                // have run. A canceled event means the reader handled it.
                setTimeout(() => {
                    if (!event.defaultPrevented && readerRouteActive
                            && link.isConnected && link.closest('.bt-original-links')) {
                        followInternalReference(link, href);
                    }
                }, 0);
            });
        } else if (link.target === '_blank') {
            const rel = new Set((link.getAttribute('rel') || '').split(/\s+/).filter(Boolean));
            rel.add('noopener');
            rel.add('noreferrer');
            link.setAttribute('rel', Array.from(rel).join(' '));
        }
        references.appendChild(link);
        const moved = movedReferenceLinks.get(el) || [];
        moved.push({ link, marker, attributes, label, listeners });
        movedReferenceLinks.set(el, moved);
    }

    function preserveReferenceTargets(original, references) {
        // The original fragment is detached in translated-only mode. Keep
        // addressable, zero-size targets at the translated paragraph so a
        // backlink or host scroll lookup can still find nested IDs and names.
        const seen = new Set();
        original.querySelectorAll('[id], a[name]').forEach(source => {
            const id = source.getAttribute('id');
            const name = source.tagName.toLowerCase() === 'a' ? source.getAttribute('name') : null;
            const keys = [id && 'id:' + id, name && 'name:' + name].filter(Boolean);
            if (!keys.length || keys.every(key => seen.has(key))) return;
            const target = references.ownerDocument.createElement(name ? 'a' : 'span');
            if (id && !seen.has('id:' + id)) target.id = id;
            if (name && !seen.has('name:' + name)) target.setAttribute('name', name);
            keys.forEach(key => seen.add(key));
            target.className = 'bt-reference-target';
            target.setAttribute('aria-hidden', 'true');
            references.appendChild(target);
        });
    }

    function restoreOriginal(el) {
        const fragment = originalContent.get(el);
        if (!fragment) return;
        restoreReferenceLinks(el);
        el.replaceChildren(fragment);
        originalContent.delete(el);
        delete el.dataset.originalText;
    }

    function showTranslationsBilingual(paragraphs) {
        const contexts = elementContextIds(paragraphs);
        const scope = translationScope();
        paragraphs.forEach((el) => {
            const text = getParagraphText(el);
            if (!text) return;
            const hash = cacheKeyForText(text, contexts.get(el), scope);
            const translated = translatedParagraphs[hash];
            if (isBadTranslation(translated) || translated === text) return;

            // If this element was previously inline-translated, restore the clean
            // original (with its markup) first so we never stack a bilingual
            // block onto replaced text.
            restoreOriginal(el);

            // Idempotent: update the existing direct-child translation instead of duplicating.
            let transEl = ownedChild(el, 'bt-translation');
            if (transEl) {
                if (transEl.textContent !== translated) transEl.textContent = translated;
            } else {
                const heading = isHeading(el);
                transEl = el.ownerDocument.createElement(heading ? 'div' : 'span');
                decorations.add(transEl);
                transEl.className = 'bt-translation ' + (heading ? 'bt-heading-translation' : 'bt-translation-bilingual');
                transEl.setAttribute('dir', 'auto');
                if (heading && isCentered(el)) transEl.className += ' bt-center';
                transEl.textContent = translated;
                el.appendChild(transEl);
            }
            attachFeedbackControls(transEl, hash.slice(hash.lastIndexOf(':') + 1));
        });
    }

    // ── Feedback (per-paragraph thumbs, bilingual mode only) ────────────
    // Buttons render as a sibling AFTER .bt-translation so the translation
    // node's textContent stays exactly the translated string. Every overlay
    // guard that knows .bt-translation must also know .bt-feedback and the
    // translated-only original-reference links
    // (isBtNode/isPluginNode, getParagraphText, elementContextIds,
    // removeAllTranslations, restoreOriginal). Handlers are assigned
    // directly because translations may render inside the reader iframe,
    // outside the parent document's delegated listeners. The paragraph key
    // is the opaque client cache hash — raw book text is never sent.
    function sendFeedback(paraKey, rating, controls) {
        if (!TRANSLATOR_URL || !paraKey) return Promise.resolve(false);
        const scope = translationScope();
        return fetchWithSessionRefresh(() => fetch(`${TRANSLATOR_URL}/feedback`, {
            method: 'POST',
            headers: apiRequestHeaders({ json: true }),
            credentials: apiRequestCredentials(),
            body: JSON.stringify({
                para_key: paraKey, rating,
                book_id: scope.book_id, chapter_id: scope.chapter_id,
            }),
        }), { userAction: true, isCurrent: () => readerBookIsCurrent() && currentBookId() === scope.book_id })
            .then((resp) => {
            if (!resp || !resp.ok) return false;
            if (controls) {
                controls.querySelectorAll('.bt-fb-btn').forEach((btn) => {
                    const active = btn.dataset.rating === String(rating);
                    btn.classList.toggle('bt-fb-active', active);
                    btn.setAttribute('aria-pressed', active ? 'true' : 'false');
                });
            }
            return true;
        }).catch(() => false);
    }

    function attachFeedbackControls(transEl, paraKey) {
        if (!transEl || !paraKey || !transEl.ownerDocument) return;
        // Sibling (not child): .bt-translation textContent stays exactly the
        // translated string, which the frontend contract tests assert.
        const host = transEl.parentElement;
        if (!host) return;
        let fb = ownedChild(host, 'bt-feedback');
        if (!fb) {
            fb = transEl.ownerDocument.createElement('span');
            decorations.add(fb);
            fb.className = 'bt-feedback';
            const mk = (rating, glyph, label) => {
                const btn = transEl.ownerDocument.createElement('button');
                btn.type = 'button';
                btn.className = 'bt-fb-btn';
                btn.dataset.rating = String(rating);
                btn.textContent = glyph;
                btn.title = label;
                btn.setAttribute('aria-label', label);
                btn.setAttribute('aria-pressed', 'false');
                btn.onclick = (e) => {
                    e.stopPropagation();
                    sendFeedback(fb.dataset.paraKey, rating, fb);
                };
                return btn;
            };
            fb.appendChild(mk(1, '👍', t.fbUp));
            fb.appendChild(mk(-1, '👎', t.fbDown));
            transEl.after(fb);
        }
        fb.dataset.paraKey = paraKey;
    }

    function showTranslationsInline(mode, paragraphs) {
        const contexts = elementContextIds(paragraphs);
        const scope = translationScope();
        paragraphs.forEach((el) => {
            const text = getParagraphText(el);
            if (!text) return;
            const hash = cacheKeyForText(text, contexts.get(el), scope);
            const translated = translatedParagraphs[hash];
            if (isBadTranslation(translated)) return;

            // Store the CLEAN original so toggling back restores correctly even
            // after bilingual rendering: plain text in dataset (marker + hash
            // source) and actual DOM nodes in the WeakMap (see restoreOriginal).
            if (!originalContent.has(el)) {
                if (el.hasAttribute('data-original-text')) return;
                el.dataset.originalText = text;
                removeDecorations(el);
                const fragment = el.ownerDocument.createDocumentFragment();
                while (el.firstChild) fragment.appendChild(el.firstChild);
                originalContent.set(el, fragment);
            }
            // Plugin-owned original-reference links remain reachable without
            // becoming source text or changing a paragraph's cache identity.
            const first = el.firstChild;
            if (first && first.nodeType === 3 && first.nodeValue === translated
                    && (!first.nextSibling || (first.nextSibling === el.lastChild
                        && first.nextSibling.classList?.contains('bt-original-links')))) return;
            restoreReferenceLinks(el);
            const original = originalContent.get(el);
            const links = original ? Array.from(original.querySelectorAll('a[href]')) : [];
            el.textContent = translated;
            if (original) {
                const references = el.ownerDocument.createElement('span');
                decorations.add(references);
                references.className = 'bt-original-links';
                links.forEach(sourceLink => {
                    const href = sourceLink.getAttribute('href')?.trim();
                    const kavita = READER_TYPE === 'kavita' && href === 'javascript:void(0)'
                        && /^\d+$/.test(sourceLink.getAttribute('kavita-page') || '');
                    if (!href || /[\x00-\x1f\x7f]/.test(href)) return;
                    const internal = href.startsWith('#')
                        || (!/^[a-z][a-z0-9+.-]*:/i.test(href) && !href.startsWith('//'));
                    // An EPUB-relative href can resolve to blob: or about:
                    // in a reader iframe; it is still an inert book reference.
                    if (!kavita && !internal
                            && !['http:', 'https:', 'mailto:', 'tel:'].includes(sourceLink.protocol)) return;
                    moveOriginalReference(el, sourceLink, references, { href, internal, kavita });
                });
                if (references.childNodes.length) {
                    references.setAttribute('role', 'group');
                    references.setAttribute('aria-label', t.originalLinks);
                } else {
                    references.setAttribute('aria-hidden', 'true');
                }
                preserveReferenceTargets(original, references);
                if (references.childNodes.length) el.appendChild(references);
            }
        });
    }

    function removeAllTranslations() {
        const restoreIn = (root) => {
            removeDecorations(root);
            root.querySelectorAll('[data-original-text]').forEach(restoreOriginal);
        };
        restoreIn(document);
        const iframe = getReaderIframe();
        if (iframe && iframe.contentDocument) restoreIn(iframe.contentDocument);
    }

    // ── Observers & Polling ────────────────────────────────────────────
    const isBtNode = (node) => {
        if (!node || node.nodeType !== 1) return false;
        return !!(node.closest && node.closest(
            '#bt-bar, #bt-menu, #bt-toast, .bt-translation, .bt-loading, .bt-feedback, .bt-original-links'
        ));
    };

    function mutationContainsReaderContent(mutation) {
        const target = mutation.target && mutation.target.nodeType === 1
            ? mutation.target
            : mutation.target && mutation.target.parentElement;
        if (target && (isBtNode(target) || (target.closest
                && target.closest('#bt-bar, #bt-menu, #bt-toast, [data-original-text]')))) {
            return false;
        }
        const changedNodes = Array.from(mutation.addedNodes)
            .concat(Array.from(mutation.removedNodes));
        // Character-data edits have no nodes but still change book content.
        if (changedNodes.length === 0) return true;
        return changedNodes.some(node => !isBtNode(node));
    }

    function invalidateMutationTextCache(mutations) {
        // Source edits can reuse the same paragraph element. Its text cache
        // must therefore be discarded even though the paragraph list itself
        // still has the same identity. Plugin-owned nodes never reach here.
        paragraphTextCache = new WeakMap();
        // A previously short/empty source node can become a paragraph through
        // characterData alone. Always re-run candidate discovery for a real
        // book mutation; plugin mutations are filtered before this function.
        invalidateParagraphsCache();
    }

    let translateTimeout = null;
    let lastContentIdentity = null;
    let readerObserver = null;
    let mainObserver = null;
    let mainObserverAttached = false;
    let routePollTimer = null;
    const watchedReaderIframes = new WeakSet();
    let awaitingDestinationContent = false;
    let destinationPreviousParagraphs = [];
    let destinationContentPollUntil = 0;
    const DESTINATION_CONTENT_POLL_WINDOW_MS = 5000;

    function destinationContentPending() {
        return awaitingDestinationContent;
    }

    function destinationContentPollActive() {
        return awaitingDestinationContent && Date.now() < destinationContentPollUntil;
    }

    function confirmDestinationContent() {
        awaitingDestinationContent = false;
        destinationPreviousParagraphs = [];
        destinationContentPollUntil = 0;
    }

    function setOverlayHidden(hidden) {
        ['bt-bar', 'bt-menu', 'bt-toast'].forEach(id => {
            const element = document.getElementById(id);
            if (element) {
                if (element.hidden !== hidden) element.hidden = hidden;
                // Author CSS can override the user-agent [hidden] rule (the
                // toolbar normally uses display:flex), so enforce route
                // deactivation at the inline cascade as well.
                const display = hidden ? 'none' : '';
                if (element.style.display !== display) element.style.display = display;
            }
        });
        if (hidden) closeMenu();
    }

    function stopReaderRouteWork() {
        disconnectReaderContentObserver();
        if (mainObserver) {
            mainObserver.disconnect();
            mainObserverAttached = false;
        }
        if (routePollTimer !== null) {
            clearInterval(routePollTimer);
            routePollTimer = null;
        }
    }

    function syncReaderRoute({ initial = false } = {}) {
        const supported = isSupportedReaderRoute();
        const wasActive = readerRouteActive;
        if (!supported) {
            if (wasActive) {
                readerRouteActive = false;
                readerScopeGeneration++;
                stopReaderRouteWork();
                clearTimeout(translateTimeout);
                ui.selectMode('off');
                cloudFallbackBook = null;
                resetGlossaryState();
                newGeneration();
                removeAllTranslations();
                refreshBookPreferenceUI();
            }
            setOverlayHidden(true);
            return false;
        }

        if (wasActive && activePreferenceScope === bookScopeId()
                && document.getElementById('bt-bar')) return true;

        if (!wasActive) {
            syncCacheClearEpoch();
            pruneExpiredGlossaryMarkers();
        }
        const preferencesChanged = restoreBookPreferences();
        if (preferencesChanged) {
            disconnectReaderContentObserver();
            // The old reader can remain mounted after the URL changes. Keep
            // its nodes for the destination gate, but restore their original
            // text before leaving the prior book.
            removeAllTranslations();
        }
        readerRouteActive = true;
        if (syncGlossaryRevision(cacheBookPrefix(currentBookId()))) resetGlossaryState();
        createFloatingUI();
        applyBarPosition();
        setOverlayHidden(false);
        if (preferencesChanged) refreshBookPreferenceUI();
        if ((!wasActive || preferencesChanged) && !initial && ui.mode !== 'off') {
            if (preferencesChanged) {
                // History can change before Kavita replaces .book-content.
                // Preserve the previous identity and wait for a replacement or
                // content mutation instead of translating A under B's scope.
                attachReaderContentObserver({ rediscover: true });
            } else {
                lastContentIdentity = null;
                attachReaderContentObserver();
                scheduleTranslate('reader_route', { immediate: true, forceRediscover: true });
            }
        }
        setupObservers();
        return true;
    }

    function scheduleTranslate(reason, { immediate = false, forceRediscover = false } = {}) {
        if (ui.mode === 'off' || !readerRouteActive) return;
        if (destinationContentPending()) return;
        lastTriggerReason = reason;

        if (forceRediscover) {
            newGeneration(); // Cancel stale work immediately if it's a chapter/page turn
        }

        clearTimeout(translateTimeout);
        if (immediate) {
            translateCurrentPage();
        } else {
            translateTimeout = setTimeout(() => {
                translateCurrentPage();
            }, 250);
        }
    }

    function watchReaderIframe(iframe) {
        if (!iframe || watchedReaderIframes.has(iframe)) return;
        watchedReaderIframes.add(iframe);
        iframe.addEventListener('load', () => {
            if (!readerRouteActive) return;
            ensureIframeShortcut();
            if (ui.mode !== 'off') {
                attachReaderContentObserver({ rediscover: true });
            }
        });
    }

    function ensureIframeShortcut() {
        if (READER_TYPE !== 'cwa') return;
        const iframe = getReaderIframe();
        watchReaderIframe(iframe);
        try {
            const idoc = iframe && (iframe.contentDocument || iframe.contentWindow.document);
            attachIframeShortcut(idoc);
        } catch (e) { /* cross-origin — ignore */ }
    }

    function disconnectReaderContentObserver() {
        if (readerObserver) readerObserver.disconnect();
        readerObserver = null;
    }

    function attachReaderContentObserver({ rediscover = false, deferTranslation = false } = {}) {
        let content = null;
        if (READER_TYPE === 'kavita') {
            content = getReaderRoot();
        } else {
            const iframe = getReaderIframe();
            watchReaderIframe(iframe);
            try {
                const idoc = iframe && (
                    iframe.contentDocument || iframe.contentWindow.document
                );
                content = idoc && idoc.body;
            } catch (e) { content = null; }
        }
        if (!content || (content === lastContentIdentity && readerObserver)) return false;

        const replacesObservedContent = lastContentIdentity !== null
            && content !== lastContentIdentity;
        lastContentIdentity = content;
        if (awaitingDestinationContent
                && !destinationPreviousParagraphs.some(node => content.contains(node))
                && getTranslatableElements(content).length > 0) {
            // The destination may have filled a reused root while OFF, when
            // no observer event was available. Kavita exposes no book identity
            // on that root: if the old snapshot was empty, meaningful content
            // is the best available signal; captured old nodes always block it.
            confirmDestinationContent();
        }
        invalidateParagraphsCache();
        disconnectReaderContentObserver();
        readerObserver = new MutationObserver((mutations) => {
            const relevant = readerRouteActive && mutations.filter(mutationContainsReaderContent);
            if (!relevant || relevant.length === 0) return;
            invalidateMutationTextCache(relevant);
            // Annotation/lazy-loader mutations can occur in A after the URL
            // switches to B. For a reused root, wait until all captured A
            // paragraphs have left it; arbitrary DOM activity is not proof
            // that the destination has arrived.
            if (awaitingDestinationContent
                    && (destinationPreviousParagraphs.some(node => content.contains(node))
                        || getTranslatableElements(content).length === 0)) return;
            confirmDestinationContent();
            scheduleTranslate(
                READER_TYPE === 'kavita'
                    ? 'kavita_content_mutation' : 'iframe_mutation',
                { forceRediscover: READER_TYPE === 'kavita' }
            );
        });
        if (READER_TYPE === 'cwa') {
            const idoc = content.ownerDocument;
            ensureIframeStyles(idoc);
            applyReaderTheme(idoc);
            attachIframeShortcut(idoc);
        }
        readerObserver.observe(content, { childList: true, characterData: true, subtree: true });
        if (rediscover && !deferTranslation && ui.mode !== 'off') {
            scheduleTranslate('new_reader_content', {
                immediate: true,
                // First attachment may race with work discovered by the main
                // observer. Only a confirmed document replacement makes that
                // work stale enough to abort and replay.
                forceRediscover: replacesObservedContent
            });
        }
        return true;
    }

    function setupObservers() {
        if (!mainObserver) {
            mainObserver = new MutationObserver((mutations) => {
                if (!readerRouteActive || ui.mode === 'off') return;
                const relevant = mutations.some(mutationContainsReaderContent);
                if (relevant) {
                    // Reconcile the reader root before it can admit work. The
                    // content observer handles mutations inside the current
                    // root; this path handles a root/iframe replacement.
                    attachReaderContentObserver({ rediscover: true });
                }
            });
        }
        if (readerRouteActive && !mainObserverAttached) {
            mainObserver.observe(document.body, { childList: true, subtree: true });
            mainObserverAttached = true;
        }

        // The reader document normally exists by DOMContentLoaded. Attach now
        // so the first polling tick cannot mistake it for a chapter change and
        // abort already-admitted provider work. The poll remains as a fallback
        // for readers that replace or create their content asynchronously.
        if (ui.mode !== 'off') attachReaderContentObserver();

        // Track CWA iframe documents and Kavita's stable .book-content host.
        if (routePollTimer === null && readerRouteActive) routePollTimer = setInterval(() => {
            if (!readerRouteActive) {
                stopReaderRouteWork();
                return;
            }
            if (!document.getElementById('bt-bar')) syncReaderRoute();
            if (READER_TYPE === 'cwa') attachEpubHooks();
            if (ui.mode === 'off') {
                // A delayed EPUB iframe still needs Alt+T, without observing
                // chapter mutations or scanning paragraphs while OFF.
                ensureIframeShortcut();
                return;
            }
            if (destinationContentPending() && !destinationContentPollActive()) {
                // A route update without replacement must not keep polling or
                // translate stale content. Existing observers still release
                // the gate whenever the reader eventually renders the book.
                return;
            }
            attachReaderContentObserver({ rediscover: true });
            // Ignore reflow during painting. Two idle observations distinguish
            // a real turn from a transient layout shift.
            if (!epubRenditionHooksActive) {
                if (!isTranslating && !isPrefetching) {
                    observePagePosition(getVisibleParagraphs(), 'page_turn');
                }
            }
        }, 350);
    }

    let hookedEpubRendition = null;
    let epubRenditionHooksActive = false;
    let lastEpubLocationIdentity = null;
    let epubHookRetryTimer = null;
    let pendingAnchorRelocation = null;

    function epubLocationIdentity(location) {
        const start = location && location.start;
        if (!start) return null;
        return start.cfi || start.href || start.index || null;
    }

    function currentEpubLocationIdentity(rendition) {
        // Stock epub.js exposes the rendition before its manager/view is
        // ready. Location reads can throw during startup and layout changes;
        // a missing identity is already handled by the event reconciliation.
        try {
            return epubLocationIdentity(rendition.currentLocation?.());
        } catch (e) {
            return null;
        }
    }

    function attachEpubHooks() {
        if (READER_TYPE !== 'cwa') return;
        const rendition = window.reader && window.reader.rendition;
        if (rendition) {
            if (hookedEpubRendition === rendition) return;
            hookedEpubRendition = rendition;
            epubRenditionHooksActive = typeof rendition.on === 'function';
            lastEpubLocationIdentity = currentEpubLocationIdentity(rendition);
            if (!epubRenditionHooksActive) return;
            rendition.on('relocated', (location) => {
                if (hookedEpubRendition !== rendition) return;
                const identity = epubLocationIdentity(location)
                    || currentEpubLocationIdentity(rendition);
                const token = pendingAnchorRelocation;
                pendingAnchorRelocation = null;
                const tokenIframe = token && getReaderIframe();
                const tokenFragments = tokenIframe
                    ? cwaProjectedFragments(token.element, tokenIframe) : [];
                const tokenFragment = tokenFragments[Math.min(token && token.fragmentIndex || 0,
                    tokenFragments.length - 1)];
                if (token && token.expiresAt >= Date.now()
                        && token.rendition === rendition && token.generation === generation
                        && token.root === getReaderRoot() && token.element.isConnected
                        && token.root.contains(token.element)
                        && token.scroller.scrollLeft === token.scrollLeft
                        && token.scroller.scrollTop === token.scrollTop
                        && tokenFragment && tokenFragment.left === token.fragmentLeft
                        && tokenFragment.top === token.fragmentTop) {
                    lastEpubLocationIdentity = identity;
                    return;
                }
                if (identity !== null && identity === lastEpubLocationIdentity) return;
                lastEpubLocationIdentity = identity;
                // A changed CFI is the reader's authoritative page movement.
                // It is safe to abort stale work; duplicate relocated events are not.
                scheduleTranslate('epub_relocated', { immediate: true, forceRediscover: true });
            });
            rendition.on('rendered', () => {
                if (hookedEpubRendition !== rendition) return;
                const identity = currentEpubLocationIdentity(rendition);
                if (!readerRouteActive || ui.mode === 'off') {
                    if (identity !== null) lastEpubLocationIdentity = identity;
                    return;
                }
                // EPUB.js can emit rendered repeatedly for the same page. Rebind
                // a replacement document, then wait for relocated's authoritative
                // CFI before translating it under a chapter scope. This avoids a
                // next document being sent with the previous chapter identity.
                const attached = attachReaderContentObserver({
                    rediscover: true, deferTranslation: true
                });
                if (attached && identity !== null && identity === lastEpubLocationIdentity) {
                    // A view/body replacement for the same verified location
                    // has no following relocated event in some EPUB.js builds.
                    // It is a real document change, so cancel old work and
                    // reconcile immediately under the already-verified scope.
                    scheduleTranslate('epub_rendered_same_location', {
                        immediate: true, forceRediscover: true
                    });
                } else if (!attached && identity === null) {
                    // Some EPUB.js builds omit a location payload for a
                    // layout-only rendered event. Reconcile it without a
                    // generation reset; queue/cache de-duplication keeps a
                    // repeated event from replaying an admitted request.
                    invalidateParagraphsCache();
                    scheduleTranslate('epub_rendered', { immediate: true });
                }
            });
        } else {
            hookedEpubRendition = null;
            epubRenditionHooksActive = false;
            lastEpubLocationIdentity = null;
            clearTimeout(epubHookRetryTimer);
            epubHookRetryTimer = setTimeout(attachEpubHooks, 1000);
        }
    }

    // ── Start ──────────────────────────────────────────────────────────
    function onShortcutKeydown(e) {
        if (!readerRouteActive) return;
        // Alt+T cycles the mode (Ctrl/Cmd+T is reserved by the browser for new tabs).
        if (e.altKey && !e.ctrlKey && !e.metaKey && (e.key === 't' || e.key === 'T')) {
            e.preventDefault();
            setMode(ui.nextMode());
        }
    }

    function observePagePosition(visible, reason) {
        const first = visible[0];
        // Equal prose at different positions is common in Kavita. Its
        // paragraph nodes are stable until content replacement. CWA uses
        // the text marker captured when restoring the EPUB.js anchor.
        const marker = !first ? null : READER_TYPE === 'kavita'
            ? first : hashText(getParagraphText(first));
        if (marker === null || marker === lastPageMarker) {
            pendingPageMarker = null;
        } else if (reason === 'nav_key' || marker === pendingPageMarker) {
            scheduleTranslate(reason, { immediate: true, forceRediscover: true });
        } else {
            pendingPageMarker = marker;
        }
    }

    function onNavKeydown(e) {
        if (ui.mode === 'off' || !readerRouteActive) return;
        if (READER_TYPE === 'cwa' && epubRenditionHooksActive) return;
        const navKeys = ['ArrowRight', 'ArrowLeft', 'PageDown', 'PageUp', ' '];
        if (navKeys.includes(e.key) && !e.altKey && !e.ctrlKey && !e.metaKey) {
            setTimeout(() => {
                if (readerRouteActive && ui.mode !== 'off') {
                    observePagePosition(getVisibleParagraphs(), 'nav_key');
                }
            }, 80);
        }
    }

    function setupKeyboardShortcut() {
        // Bind dismissal once; it follows the current bar if the host rerenders it.
        document.addEventListener('click', (e) => {
            const menu = document.getElementById('bt-menu');
            const bar = document.getElementById('bt-bar');
            if (menu?.classList.contains('bt-open') && !bar?.contains(e.target) && !menu.contains(e.target)) {
                closeMenu({ restoreFocus: false });
            }
        });
        document.addEventListener('keydown', (e) => {
            if (e.key === 'Escape' && document.getElementById('bt-menu')?.classList.contains('bt-open')) closeMenu();
        });
        document.addEventListener('keydown', onShortcutKeydown);
        document.addEventListener('keydown', onNavKeydown);
    }

    // The reader iframe swallows key events when it has focus (which it almost
    // always does while reading) — attach the same shortcut inside each new
    // chapter document so Alt+T works regardless of focus.
    function attachIframeShortcut(idoc) {
        try {
            if (!idoc || idoc.btShortcutAttached) return;
            idoc.btShortcutAttached = true;
            idoc.addEventListener('keydown', onShortcutKeydown);
            idoc.addEventListener('keydown', onNavKeydown);
        } catch (e) { /* cross-origin — ignore */ }
    }

    function init() {
        window.addEventListener('bt:reader-route', () => {
            if (syncReaderRoute()) {
                void loadProviderPolicy();
                attachEpubHooks();
                ensureIframeShortcut();
            }
        });
        setupKeyboardShortcut();
        if (syncReaderRoute({ initial: true })) {
            void loadProviderPolicy();
            attachEpubHooks();
            ensureIframeShortcut();
        }
        window.addEventListener('pageshow', (event) => {
            if (event.persisted) {
                readerScopeGeneration++;
                cloudFallbackBook = null;
                setMode('off', { silent: true });
                syncCacheClearEpoch();
                if (syncGlossaryRevision(cacheBookPrefix(currentBookId()))) {
                    resetGlossaryState();
                    closeMenu({ restoreFocus: false });
                }
                buildMenu();
            }
        });
        window.addEventListener('storage', (event) => {
            if (event.key === CACHE_CLEAR_EPOCH) {
                syncCacheClearEpoch();
                return;
            }
            if (!event.key || !event.key.startsWith(GLOSSARY_REVISION_PREFIX)) return;
            // The epoch event subsumes removals of its old revision markers.
            // Re-read it here too in case its notification was delayed.
            syncCacheClearEpoch();
            if (pendingCacheClear(cacheClearEpoch)) return;
            const prefix = event.key.slice(GLOSSARY_REVISION_PREFIX.length);
            if (!event.newValue && !storageGet(event.key)) {
                if ((glossaryRevisions.get(prefix) || '0') === '0') return;
                for (const key of Object.keys(translatedParagraphs)) {
                    if (key.startsWith(prefix)) delete translatedParagraphs[key];
                }
            }
            // Ignore delayed events superseded by another successful edit.
            if (!syncGlossaryRevision(prefix)) return;
            if (readerBookIsCurrent() && cacheBookPrefix(currentBookId()) === prefix) {
                refreshAfterGlossaryChange();
                if (document.getElementById('bt-menu')?.classList.contains('bt-open')) {
                    loadGlossary();
                }
            }
        });
        // Persist any pending translations if the user closes/reloads the tab.
        // pagehide covers mobile Safari and bfcache navigations where
        // beforeunload does not fire; persistCacheNow is idempotent.
        window.addEventListener('beforeunload', persistCacheNow);
        window.addEventListener('pagehide', persistCacheNow);
        // Resume unsent work on reconnect. A submitted request may already
        // be running at the provider, so its failure needs an explicit retry.
        window.addEventListener('offline', () => {
            isOffline = true;
            offlineEpoch++;
            requests.cancel();
            refreshStatus();
        });
        window.addEventListener('online', () => {
            isOffline = false;
            refreshStatus();
            if (ui.mode !== 'off') {
                scheduleTranslate('reconnected', { immediate: true });
            }
        });
        document.addEventListener('visibilitychange', () => {
            if (document.visibilityState === 'hidden') persistCacheNow();
        });
        // Brief version toast helps Felix confirm the correct JS is loaded after deploys.
        setTimeout(() => {
            if (readerRouteActive) showToast(`BookTranslator ${BT_UI_VERSION}`);
        }, 1200);
        if (ui.mode !== 'off') {
            translateCurrentPage();
        }
    }

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', init);
    } else {
        init();
    }
})();
