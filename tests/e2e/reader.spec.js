const { test, expect } = require('@playwright/test');

function observeBrowserFailures(page, { allowedConsole = [] } = {}) {
    const failures = [];
    page.on('console', message => {
        if (message.type() === 'error' || message.type() === 'warning') {
            const text = message.text();
            if (!allowedConsole.some(pattern => pattern.test(text))) {
                failures.push(`console ${message.type()}: ${text}`);
            }
        }
    });
    page.on('pageerror', error => failures.push(`page error: ${error.message}`));
    page.on('requestfailed', request => {
        failures.push(`request failed: ${request.method()} ${request.url()}`);
    });
    return failures;
}

test.beforeEach(async ({ page }) => {
    await page.addInitScript(() => {
        localStorage.setItem('bt_mode', 'off');
        localStorage.setItem('bt_prefetch', '0');
        localStorage.setItem('bt_lang', 'Spanish');
    });
});

test('CWA hooks and lifecycle initialize before epub.js can report a location', async ({ page }) => {
    const failures = observeBrowserFailures(page);
    await page.route('**/bt-api/translate/batch', route => route.fulfill({ json: {
        translations: route.request().postDataJSON().paragraphs.map(text => `ES: ${text}`),
    } }));
    await page.addInitScript(() => {
        if (window !== window.top) return;
        window.fixtureLocationReady = false;
        window.fixtureEpubHooks = {};
        window.fixtureEpubSubscriptions = [];
        window.reader = { rendition: {
            currentLocation() {
                if (!window.fixtureLocationReady) throw new TypeError('epub.js manager is not ready');
                return { start: { href: 'chapter.xhtml', cfi: 'epubcfi(/6/2!/4/2)' } };
            },
            on(name, callback) {
                window.fixtureEpubSubscriptions.push(name);
                window.fixtureEpubHooks[name] = callback;
            },
        } };
    });
    await page.goto('/read/42');
    await expect(page.locator('#bt-bar')).toBeVisible();
    expect(failures).toEqual([]);
    expect(await page.evaluate(() => window.fixtureEpubSubscriptions)).toEqual(['relocated', 'rendered']);
    // The stock reader can emit either callback before its manager is ready.
    await page.evaluate(() => {
        window.fixtureEpubHooks.rendered();
        window.fixtureEpubHooks.relocated({});
        window.fixtureLocationReady = true;
        window.fixtureEpubHooks.relocated({ start: { href: 'chapter.xhtml', cfi: 'epubcfi(/6/2!/4/2)' } });
    });
    await page.locator('#bt-toggle').click();
    await expect(page.frameLocator('#viewer iframe').locator('#paragraph-one .bt-translation')).toBeVisible();
    // A thrown location lookup must not prevent init() registering pageshow.
    await page.evaluate(() => {
        window.dispatchEvent(new PageTransitionEvent('pageshow', { persisted: true }));
    });
    await expect(page.locator('#bt-bar')).toHaveAttribute('data-mode', 'off');
    expect(await page.evaluate(() => window.fixtureEpubSubscriptions)).toEqual(['relocated', 'rendered']);
    expect(failures).toEqual([]);
});

test('reader startup and controls work when browser storage is denied', async ({ page }) => {
    await page.addInitScript(() => {
        Object.defineProperty(window, 'localStorage', {
            configurable: true,
            get() { throw new DOMException('storage denied', 'SecurityError'); },
        });
    });
    await page.goto('/read/42');
    await expect(page.locator('#bt-bar')).toBeVisible();
    await page.locator('#bt-gear').click();
    await expect(page.locator('#bt-menu')).toBeVisible();
    await page.locator('#bt-menu-target-lang').selectOption('French');
    await page.locator('[data-action="toggle-pos"]').click();
    await expect(page.locator('#bt-bar')).toHaveCSS('top', '22px');
});

for (const marker of ['old-unversioned', 'expired']) {
    test(`${marker} glossary markers are pruned even for memory-only readers`, async ({ page }) => {
        await page.addInitScript(kind => {
            const value = kind === 'expired' ? `${Date.now() - 91 * 86400000}.old` : 'oldunversioned';
            localStorage.setItem('bt_glossary_revision_old:', value);
            localStorage.setItem('bt_cache_v6_Spanish', JSON.stringify({ 'old:0:cached': 'Old cache' }));
        }, marker);
        await page.goto('/read/42');
        await expect(page.locator('#bt-bar')).toBeVisible();
        expect(await page.evaluate(() => localStorage.getItem('bt_glossary_revision_old:'))).toBeNull();
        expect(await page.evaluate(() => localStorage.getItem('bt_cache_v6_Spanish'))).toBeNull();
    });
}

test('interrupted cache-clear intent is completed before reuse', async ({ page }) => {
    await page.addInitScript(() => {
        window.BOOK_TRANSLATOR = { persistCache: true };
        localStorage.setItem('bt_cache_clear_epoch', 'pending:1:recoveredtoken');
        localStorage.setItem('bt_cache_v6_Spanish', JSON.stringify({ 'old:0:cached': 'Old cache' }));
        localStorage.setItem('bt_glossary_revision_old:', `${Date.now()}.old`);
    });
    await page.goto('/read/42');
    await expect(page.locator('#bt-bar')).toBeVisible();
    await expect.poll(() => page.evaluate(() => localStorage.getItem('bt_cache_clear_epoch')))
        .toBe('recoveredtoken');
    expect(await page.evaluate(() => localStorage.getItem('bt_glossary_revision_old:'))).toBeNull();
    expect(await page.evaluate(() => localStorage.getItem('bt_cache_v6_Spanish'))).toBeNull();
});

test('cache clear resumes active translation and a restored tab rechecks the epoch', async ({ page }) => {
    let revision = 'OLD';
    const requests = [];
    await page.addInitScript(() => { window.BOOK_TRANSLATOR = { persistCache: true }; });
    await page.route('**/bt-api/translate/batch', route => {
        const paragraphs = route.request().postDataJSON().paragraphs;
        requests.push(revision);
        return route.fulfill({ json: { translations: paragraphs.map(text => `${revision}: ${text}`) } });
    });
    await page.goto('/read/42');
    const paragraph = page.frameLocator('#viewer iframe').locator('#paragraph-one .bt-translation');
    await page.locator('#bt-toggle').click();
    await expect(paragraph).toContainText('OLD:');
    revision = 'NEW';
    await page.locator('#bt-gear').click();
    await page.locator('[data-action="clear-all"]').click();
    await expect(paragraph).toContainText('NEW:');
    revision = 'RESTORED';
    // Same-document storage writes do not dispatch a storage event: this
    // models an epoch change missed while the page was frozen in bfcache.
    await page.evaluate(() => {
        localStorage.setItem('bt_cache_clear_epoch', 'new-epoch');
        localStorage.removeItem('bt_cache_v6_Spanish');
        window.dispatchEvent(new PageTransitionEvent('pageshow', { persisted: true }));
    });
    await expect(page.locator('#bt-bar')).toHaveAttribute('data-mode', 'off');
    await page.locator('#bt-toggle').click();
    await expect(paragraph).toContainText('RESTORED:');
    await page.evaluate(() => window.dispatchEvent(new Event('pagehide')));
    expect(await page.evaluate(() => localStorage.getItem('bt_cache_v6_Spanish'))).toContain('RESTORED:');
    expect(requests).toContain('RESTORED');
});

test('short reader sessions renew proportionally instead of once per second across tabs', async ({ page, context }) => {
    let exchanges = 0;
    await context.route('**/bt-config.json', route => route.fulfill({ json: {
        apiUrl: '/bt-api', authMode: 'reader_session', credentials: 'same-origin',
        readerType: 'cwa', readerVersion: '4.1.0', readerContractVersion: 'cwa-epub-v1',
    } }));
    await context.route('**/bt-api/session', route => {
        exchanges++;
        return route.fulfill({ json: {
            status: 'ok', reader_type: 'cwa', reader_version: '4.1.0', expires_in: 60,
        } });
    });
    await page.goto('/read/42');
    const secondTab = await context.newPage();
    await secondTab.goto('/read/42');
    await expect.poll(() => exchanges).toBe(2);
    await page.waitForTimeout(2500);
    expect(exchanges).toBe(2);
    await secondTab.close();
});

test('expired sessions refresh once and replay glossary, feedback and export actions', async ({ page }) => {
    let sessions = 0;
    let savedTerm = null;
    let releaseGlossaryRefresh;
    let delayNextSession = false;
    const glossaryRefresh = new Promise(resolve => { releaseGlossaryRefresh = resolve; });
    const rejected = new Set();
    await page.route('**/bt-config.json', route => route.fulfill({ json: {
        apiUrl: '/bt-api', authMode: 'reader_session', credentials: 'same-origin',
        readerType: 'cwa', readerVersion: '4.1.0', readerContractVersion: 'cwa-epub-v1',
    } }));
    await page.route('**/bt-api/session', async route => {
        sessions++;
        if (delayNextSession) {
            delayNextSession = false;
            await glossaryRefresh;
        }
        return route.fulfill({ json: {
            status: 'ok', reader_type: 'cwa', reader_version: '4.1.0', expires_in: 300,
        } });
    });
    await page.route('**/bt-api/translate/batch', route => route.fulfill({ json: {
        translations: route.request().postDataJSON().paragraphs.map(text => `ES: ${text}`),
    } }));
    await page.route('**/bt-api/glossary*', route => {
        const method = route.request().method();
        const action = method === 'POST' ? 'glossary-save'
            : method === 'DELETE' ? 'glossary-delete' : null;
        if (action && !rejected.has(action)) {
            rejected.add(action);
            if (action === 'glossary-save') delayNextSession = true;
            return route.fulfill({ status: 401, json: { error: 'expired' } });
        }
        if (method === 'GET') return route.fulfill({ json: { entries: savedTerm ? [savedTerm] : [] } });
        if (method === 'POST') {
            savedTerm = route.request().postDataJSON();
            return route.fulfill({ json: { entry: savedTerm } });
        }
        savedTerm = null;
        return route.fulfill({ json: { deleted: true } });
    });
    await page.route('**/bt-api/feedback', route => {
        if (!rejected.has('feedback')) {
            rejected.add('feedback');
            return route.fulfill({ status: 401, json: { error: 'expired' } });
        }
        return route.fulfill({ json: { ok: true } });
    });
    await page.route('**/bt-api/export/epub', route => {
        if (!rejected.has('export')) {
            rejected.add('export');
            return route.fulfill({ status: 401, json: { error: 'expired' } });
        }
        return route.fulfill({ contentType: 'application/epub+zip', body: 'synthetic epub' });
    });

    await page.goto('/read/42');
    await expect.poll(() => sessions).toBe(1);
    await page.locator('#bt-toggle').click();
    const chapter = page.frameLocator('#viewer iframe');
    await expect(chapter.locator('#paragraph-one .bt-feedback')).toBeVisible();
    await chapter.locator('#paragraph-one .bt-fb-btn').first().click();
    await expect.poll(() => sessions).toBe(2);

    await page.locator('#bt-gear').click();
    await page.locator('#bt-gloss-source').fill('reader');
    await page.locator('#bt-gloss-target').fill('lector');
    await page.locator('#bt-gloss-form button[type="submit"]').click();
    await expect.poll(() => sessions).toBe(3);
    await page.locator('#bt-toggle').click();
    await page.locator('#bt-toggle').click();
    await expect(page.locator('#bt-bar')).toHaveAttribute('data-mode', 'off');
    releaseGlossaryRefresh();
    await expect(page.locator('#bt-gloss-list')).toContainText('lector');
    await page.locator('#bt-toggle').click();

    await page.locator('.bt-gloss-del').click();
    await expect(page.locator('.bt-gloss-del')).toHaveCount(0);
    await expect.poll(() => sessions).toBe(4);

    const download = page.waitForEvent('download');
    await page.locator('[data-action="export-epub"]').click();
    await download;
    await expect.poll(() => sessions).toBe(5);
    expect(Array.from(rejected).sort()).toEqual([
        'export', 'feedback', 'glossary-delete', 'glossary-save',
    ]);
});

for (const changed of [false, true]) {
    test(`session renewal ${changed ? 'clears' : 'retains'} consent for ${changed ? 'a changed' : 'the same'} policy`, async ({ page }) => {
        let sessions = 0;
        const payloads = [];
        await page.route('**/bt-config.json', route => route.fulfill({ json: {
            apiUrl: '/bt-api', authMode: 'reader_session', credentials: 'same-origin',
            readerType: 'cwa', readerVersion: '4.1.0', readerContractVersion: 'cwa-epub-v1',
        } }));
        await page.route('**/bt-api/session', route => {
            sessions++;
            return route.fulfill({ json: { status: 'ok', reader_type: 'cwa',
                reader_version: '4.1.0', expires_in: 300 } });
        });
        await page.route('**/bt-api/provider-policy', route => route.fulfill({ json: {
            primary: 'local', fallback: 'remote',
            generation: changed && payloads.length > 0 ? '1'.repeat(32) : '0'.repeat(32),
        } }));
        await page.route('**/bt-api/translate/batch', route => {
            const payload = route.request().postDataJSON();
            payloads.push(payload);
            if (payloads.length === 1) return route.fulfill({ status: 401, json: { error: 'expired' } });
            return route.fulfill({ json: { translations: payload.paragraphs.map(text => `ES: ${text}`) } });
        });
        await page.goto('/read/42');
        await page.locator('#bt-gear').click();
        const consent = page.locator('[data-action="cloud-fallback"]');
        await consent.click();
        await expect(consent).toHaveAttribute('aria-checked', 'true');
        await page.locator('#bt-toggle').click();
        await expect.poll(() => payloads.length).toBeGreaterThanOrEqual(2);
        expect(payloads[0].allow_cloud_fallback).toBe(true);
        expect(payloads[1].allow_cloud_fallback).toBe(!changed);
        await expect(consent).toHaveAttribute('aria-checked', String(!changed));
    });
}

test('a session refresh that moves the primary to cloud pauses all batches for approval', async ({ page }) => {
    const payloads = [];
    await page.route('**/bt-config.json', route => route.fulfill({ json: {
        apiUrl: '/bt-api', authMode: 'reader_session', credentials: 'same-origin',
        readerType: 'cwa', readerVersion: '4.1.0', readerContractVersion: 'cwa-epub-v1',
    } }));
    await page.route('**/bt-api/session', route => route.fulfill({ json: {
        status: 'ok', reader_type: 'cwa', reader_version: '4.1.0', expires_in: 300,
    } }));
    await page.route('**/bt-api/provider-policy', route => route.fulfill({ json: {
        primary: payloads.length ? 'remote' : 'local', fallback: null,
        generation: payloads.length ? '1'.repeat(32) : '0'.repeat(32),
    } }));
    await page.route('**/bt-api/translate/batch', route => {
        const payload = route.request().postDataJSON();
        payloads.push(payload);
        if (payloads.length === 1) return route.fulfill({ status: 401, json: { error: 'expired' } });
        return route.fulfill({ json: { translations: payload.paragraphs.map(text => 'ES: ' + text) } });
    });
    await page.goto('/read/42');
    await page.locator('#bt-toggle').click();
    const approve = page.locator('[data-action="approve-remote"]');
    await expect(approve).toHaveCount(1);
    await expect(page.locator('#bt-bar')).toHaveAttribute('data-state', 'policy-changed');
    await expect(page.getByRole('status')).toBeVisible();
    await expect(page.locator('#bt-spinner')).toBeHidden();
    await expect(page.locator('#bt-status-text')).toHaveText(/Cloud provider changed|El proveedor ha cambiado/);
    await page.setViewportSize({ width: 360, height: 640 });
    const status = page.locator('#bt-status-text');
    await expect(status).toBeInViewport();
    await expect.poll(() => status.evaluate(el => el.scrollWidth <= el.clientWidth)).toBe(true);
    await page.locator('#bt-gear').click();
    await expect(approve).toBeVisible();
    expect(payloads).toHaveLength(1);
    await approve.focus();
    await page.keyboard.press('Enter');
    await expect.poll(() => payloads.length).toBeGreaterThanOrEqual(2);
    expect(payloads[1].provider_policy.primary).toBe('remote');
    expect(payloads[1].allow_cloud_fallback).toBe(false);
    await expect(approve).toHaveCount(0);
});

test('translated-only mode keeps original inline references keyboard-accessible', async ({ page }) => {
    await page.route('**/chapter/1', route => route.fulfill({
        contentType: 'text/html',
        body: '<html lang="en"><head><base href="/OEBPS/ch01.xhtml"></head><body><p id="with-footnote">A sentence with a footnote <a href="#footnote-1">[1]</a> and <a href="unsupported:reference">another reference</a>.</p><p id="footnote-1">Original note.</p></body></html>',
    }));
    await page.route('**/bt-api/translate/batch', route => route.fulfill({ json: {
        translations: route.request().postDataJSON().paragraphs.map(text => `ES: ${text}`),
    } }));
    await page.goto('/read/42');
    await page.locator('#bt-toggle').click();
    const chapter = page.frameLocator('#viewer iframe');
    await expect(chapter.locator('#with-footnote')).toContainText('ES:');
    await page.locator('#bt-toggle').click();
    const reference = chapter.locator('#with-footnote .bt-original-links a');
    await expect(reference).toHaveAttribute('role', 'link');
    await expect(reference).not.toHaveAttribute('href');
    await expect(reference).toHaveAccessibleName(/(?:original link|enlace original).*\[1\]/i);
    await reference.focus();
    await expect(reference).toBeFocused();
    await reference.press('Enter');
    await expect(chapter.locator('#footnote-1')).toBeInViewport();
});

test('reference links remain plugin-owned and preserve reader handlers after rediscovery', async ({ page }) => {
    const requested = [];
    await page.route('**/chapter/1', route => route.fulfill({
        contentType: 'text/html',
        body: '<html lang="en"><head><base href="/OEBPS/ch01.xhtml"></head><body><h2 id="heading"><a id="icon" href="#note"><img alt=""></a> Chapter heading words</h2><p id="note">Original note.</p><script>document.querySelector("#icon").onclick = event => { event.preventDefault(); window.readerLinkClicks = (window.readerLinkClicks || 0) + 1; };</script></body></html>',
    }));
    await page.route('**/bt-api/translate/batch', route => {
        const paragraphs = route.request().postDataJSON().paragraphs;
        requested.push(...paragraphs);
        return route.fulfill({ json: { translations: paragraphs.map(text => `ES: ${text}`) } });
    });
    await page.goto('/read/42');
    const chapter = page.frameLocator('#viewer iframe');
    await page.locator('#bt-toggle').click();
    await expect(chapter.locator('#heading .bt-translation')).toContainText('ES:');
    await page.locator('#bt-toggle').click();
    const reference = chapter.locator('#heading .bt-original-link');
    await expect(reference).toBeVisible();
    await reference.click();
    await expect.poll(() => chapter.locator('body').evaluate(() => window.readerLinkClicks)).toBe(1);
    await chapter.locator('body').evaluate(el => {
        const p = el.ownerDocument.createElement('p');
        p.textContent = 'New paragraph after mutation.';
        el.appendChild(p);
    });
    await expect.poll(() => requested.includes('New paragraph after mutation.')).toBe(true);
    expect(requested).not.toContain('Enlace original');
    expect(requested).not.toContain('Original link');
    await page.locator('#bt-toggle').click();
    await expect(chapter.locator('#heading #icon')).toBeAttached();
    await chapter.locator('#heading #icon').evaluate(el => el.click());
    await expect.poll(() => chapter.locator('body').evaluate(() => window.readerLinkClicks)).toBe(2);
});

for (const base of ['/OEBPS/ch01.xhtml', 'about:blank']) {
    test(`translated references retain delegated handlers, nested targets and safe spine navigation (${base})`, async ({ page }) => {
        await page.route('**/chapter/1', route => route.fulfill({
            contentType: 'text/html',
            body: `<html lang="en"><head><base href="${base}"></head><body><p id="refs">Read <a id="relative" href="ch02.xhtml#note">next note</a> and <a id="local" href="#inside">local note</a> and <a id="delegated" href="#missing">handled note</a>.</p><p id="note">A <span id="inside">nested target</span> in this note.</p><script>document.body.addEventListener("click", event => { if (event.target.id === "delegated") { event.preventDefault(); window.delegatedClicks = (window.delegatedClicks || 0) + 1; } });</script></body></html>`,
        }));
        await page.route('**/bt-api/translate/batch', route => route.fulfill({ json: {
            translations: route.request().postDataJSON().paragraphs.map(text => `ES: ${text}`),
        } }));
        await page.goto('/read/42');
        await page.evaluate(base => {
            window.bookDisplays = [];
            window.reader = { rendition: {
                currentLocation: () => ({ start: { href: base === 'about:blank' ? 'OEBPS/ch01.xhtml' : 'other/chapter.xhtml' } }),
                display: href => window.bookDisplays.push(href),
            } };
        }, base);
        const chapter = page.frameLocator('#viewer iframe');
        await page.locator('#bt-toggle').click();
        await expect(chapter.locator('#refs .bt-translation')).toBeVisible();
        await page.locator('#bt-toggle').click();
        const target = chapter.locator('#note #inside');
        await expect(target).toBeAttached();
        await expect(chapter.locator('#note .bt-original-links')).not.toHaveAttribute('role', 'group');
        await expect(chapter.locator('#note .bt-original-links')).toHaveCSS('margin-left', '0px');
        await target.evaluate(el => {
            el.scrollIntoView = () => { window.mirroredTargetScrolls = (window.mirroredTargetScrolls || 0) + 1; };
        });
        await chapter.locator('#delegated').click();
        await expect.poll(() => chapter.locator('body').evaluate(() => window.delegatedClicks)).toBe(1);
        await chapter.locator('#local').click();
        await expect.poll(() => chapter.locator('body').evaluate(() => window.mirroredTargetScrolls)).toBe(1);
        expect(await page.evaluate(() => window.bookDisplays)).toEqual([]);
        await chapter.locator('#relative').click();
        await expect.poll(() => page.evaluate(() => window.bookDisplays)).toEqual(['OEBPS/ch02.xhtml#note']);
        await chapter.locator('#relative').click({ button: 'middle' });
        expect(await page.evaluate(() => window.bookDisplays)).toEqual(['OEBPS/ch02.xhtml#note']);
        await page.locator('#bt-toggle').click();
        await expect(chapter.locator('#relative')).toHaveAttribute('href', 'ch02.xhtml#note');
        await expect(chapter.locator('#note span#inside')).toHaveText('nested target');
    });
}

test('overlay loaded just after route exit activates on reentry and recreates removed bar', async ({ page }) => {
    await page.goto('/library');
    await page.evaluate(() => {
        window.BOOK_TRANSLATOR = { readerType: 'cwa', apiUrl: '/bt-api' };
    });
    await page.addScriptTag({ url: '/bt-static/translator.js' });
    await expect(page.locator('#bt-bar')).toHaveCount(0);
    await page.evaluate(() => {
        history.pushState({}, '', '/read/42');
        window.dispatchEvent(new Event('bt:reader-route'));
    });
    await expect(page.locator('#bt-bar')).toBeVisible();
    await page.locator('#bt-bar').evaluate(el => el.remove());
    await expect(page.locator('#bt-bar')).toBeVisible();
    await expect(page.locator('#bt-menu')).toHaveCount(1);
});

test('off-route reader releases its polling timer and document observer', async ({ page }) => {
    await page.addInitScript(() => {
        window.__btActiveIntervals = new Set();
        const set = window.setInterval;
        const clear = window.clearInterval;
        window.setInterval = function (callback, delay, ...args) {
            const id = set.call(this, callback, delay, ...args);
            window.__btActiveIntervals.add(id);
            return id;
        };
        window.clearInterval = function (id) {
            window.__btActiveIntervals.delete(id);
            return clear.call(this, id);
        };
        const NativeObserver = window.MutationObserver;
        window.__btObservers = [];
        window.MutationObserver = class extends NativeObserver {
            constructor(callback) {
                super(callback);
                this.__btObserving = false;
                this.__btStack = new Error().stack;
                window.__btObservers.push(this);
            }
            observe(...args) { this.__btObserving = true; return super.observe(...args); }
            disconnect() { this.__btObserving = false; return super.disconnect(); }
        };
    });
    await page.goto('/read/42');
    await expect.poll(() => page.evaluate(() => window.__btActiveIntervals.size)).toBeGreaterThan(0);
    await page.evaluate(() => {
        history.pushState({}, '', '/library');
        window.dispatchEvent(new Event('bt:reader-route'));
    });
    await page.waitForTimeout(1200);
    await expect.poll(() => page.evaluate(() => window.__btActiveIntervals.size)).toBe(0);
    const activeReaderObservers = () => page.evaluate(() => window.__btObservers
        .filter(observer => observer.__btStack.includes('/bt-static/translator.js'))
        .some(observer => observer.__btObserving));
    await expect.poll(activeReaderObservers).toBe(false);
    await page.evaluate(() => {
        history.pushState({}, '', '/read/42');
        window.dispatchEvent(new Event('bt:reader-route'));
    });
    await expect.poll(() => page.evaluate(() => window.__btActiveIntervals.size)).toBeGreaterThan(0);
    await expect.poll(activeReaderObservers).toBe(true);
});

test('paragraph position lookup reads sibling lists once per parent scan', async ({ page }) => {
    await page.route('**/chapter/1', route => route.fulfill({
        contentType: 'text/html',
        body: '<html lang="en"><body><main class="chapter">' + Array.from({ length: 150 }, (_, i) => `<p>Performance paragraph ${i} has enough words for detection.</p>`).join('') + '</main></body></html>',
    }));
    await page.route('**/bt-api/translate/batch', route => route.fulfill({ json: {
        translations: route.request().postDataJSON().paragraphs.map(text => `ES: ${text}`),
    } }));
    await page.goto('/read/42');
    await page.frameLocator('#viewer iframe').locator('p').first().waitFor();
    await page.frameLocator('#viewer iframe').locator('body').evaluate(body => {
        body.querySelectorAll('p').forEach(paragraph => {
            const rect = { x: 0, y: 0, top: 0, right: 20, bottom: 20, left: 0, width: 20, height: 20, toJSON: () => ({}) };
            paragraph.getBoundingClientRect = () => rect;
            paragraph.getClientRects = () => [rect];
        });
        let prototype = body.ownerDocument.defaultView.Element.prototype;
        while (prototype && !Object.prototype.hasOwnProperty.call(prototype, 'children')) {
            prototype = Object.getPrototypeOf(prototype);
        }
        const descriptor = Object.getOwnPropertyDescriptor(prototype, 'children');
        Object.defineProperty(prototype, 'children', {
            configurable: true,
            get() {
                window.__btSiblingListReads = (window.__btSiblingListReads || 0) + 1;
                return descriptor.get.call(this);
            },
        });
        window.__btSiblingListReads = 0;
    });
    await page.locator('#bt-toggle').click();
    await expect(page.frameLocator('#viewer iframe').locator('.bt-translation')).toHaveCount(150);
    const reads = await page.frameLocator('#viewer iframe').locator('body').evaluate(() => window.__btSiblingListReads);
    expect(reads).toBeLessThan(250);
});

test('cloud fallback consent is limited to one reader book session', async ({ page }) => {
    await page.addInitScript(() => { window.BOOK_TRANSLATOR = { bookId: 'legacy-book-hint' }; });
    await page.goto('/read/42');
    await page.locator('#bt-gear').click();
    const fallback = page.locator('[data-action="cloud-fallback"]');
    await expect(fallback).toHaveAttribute('aria-checked', 'false');
    await fallback.click();
    await expect(fallback).toHaveAttribute('aria-checked', 'true');
    // Within the same CWA book, changing the chapter must retain the choice.
    await page.evaluate(() => {
        history.pushState({}, '', '/read/42/epub');
        window.dispatchEvent(new Event('bt:reader-route'));
    });
    await expect(fallback).toHaveAttribute('aria-checked', 'true');
    await page.evaluate(() => window.dispatchEvent(new PageTransitionEvent('pageshow', { persisted: true })));
    await expect(fallback).toHaveAttribute('aria-checked', 'false');
    await fallback.click();
    await page.evaluate(() => {
        history.pushState({}, '', '/read/43');
        window.dispatchEvent(new Event('bt:reader-route'));
    });
    await expect(page.locator('#bt-menu')).toHaveAttribute('aria-hidden', 'true');
    await page.locator('#bt-gear').click();
    await expect(fallback).toHaveAttribute('aria-checked', 'false');
    await expect(page.locator('#bt-bar')).toHaveAttribute('data-mode', 'off');
    await fallback.click();
    await expect(fallback).toHaveAttribute('aria-checked', 'true');
    await page.evaluate(() => {
        history.pushState({}, '', '/library');
        window.dispatchEvent(new Event('bt:reader-route'));
        history.pushState({}, '', '/read/43');
        window.dispatchEvent(new Event('bt:reader-route'));
    });
    await page.locator('#bt-gear').click();
    await expect(fallback).toHaveAttribute('aria-checked', 'false');
});

test('EPUB export uses current chapter document order', async ({ page }) => {
    await page.route('**/bt-api/translate/batch', route => route.fulfill({ json: {
        translations: route.request().postDataJSON().paragraphs.map(text =>
            text === 'Second in reading order.' ? '二' : `ES: ${text}`),
    } }));
    await page.route('**/chapter/p1-two', route => route.fulfill({
        contentType: 'text/html', body: '<html lang="en"><body><p id="first" hidden>First in reading order.</p><p id="second">Second in reading order.</p></body></html>',
    }));
    const exports = [];
    await page.route('**/bt-api/export/epub', route => {
        exports.push(route.request().postDataJSON());
        return route.fulfill({ contentType: 'application/epub+zip', body: 'synthetic download fixture' });
    });
    await page.goto('/read/42');
    await page.locator('#bt-toggle').click();
    const chapter = page.frameLocator('#viewer iframe');
    await expect(chapter.locator('#paragraph-two .bt-translation')).toBeVisible();
    await page.locator('#viewer iframe').evaluate(frame => { frame.src = '/chapter/p1-two'; });
    await expect(chapter.locator('#second .bt-translation')).toHaveText('二');
    await chapter.locator('#first').evaluate(el => { el.hidden = false; });
    await page.locator('#bt-gear').click();
    await page.locator('[data-action="retry"]').click();
    await expect(chapter.locator('#first .bt-translation')).toHaveText('ES: First in reading order.');
    await page.locator('#bt-toggle').click();
    await expect(chapter.locator('#second')).toHaveText('二');
    await page.locator('#bt-gear').click();
    const downloadPromise = page.waitForEvent('download');
    await page.locator('[data-action="export-epub"]').click();
    const download = await downloadPromise;
    expect(download.suggestedFilename()).toContain('complete');
    await expect(page.locator('#bt-export-dialog')).toHaveCount(0);
    await expect(page.locator('#bt-toast')).toContainText(/2 (de|of) 2/);
    expect(exports).toHaveLength(1);
    expect(exports[0].chapter_id).toContain('/chapter/p1-two');
    expect(exports[0].paragraphs).toEqual(['ES: First in reading order.', '二']);
});

test('partial EPUB export counts the chapter, confirms, and can complete missing paragraphs', async ({ page }) => {
    const oversized = `Gamma oversized paragraph. ${'x'.repeat(7600)}`;
    let failBeta = true;
    const batchPayloads = [];
    const exports = [];
    await page.route('**/bt-api/translate/batch', route => {
        const payload = route.request().postDataJSON();
        batchPayloads.push(payload.paragraphs);
        return route.fulfill({ json: {
            translations: payload.paragraphs.map(text =>
                text.startsWith('Beta paragraph.') && failBeta
                    ? '[TRANSLATION ERROR] synthetic failure'
                    : `ES: ${text}`),
        } });
    });
    await page.route('**/chapter/partial', route => route.fulfill({
        contentType: 'text/html',
        body: `<html lang="en"><body><p id="alpha">Alpha paragraph.</p><p id="beta">Beta paragraph.</p><p id="gamma">${oversized}</p></body></html>`,
    }));
    await page.route('**/bt-api/export/epub', route => {
        exports.push(route.request().postDataJSON());
        return route.fulfill({ contentType: 'application/epub+zip', body: 'synthetic download fixture' });
    });
    await page.goto('/read/42');
    await page.locator('#bt-toggle').click();
    await page.locator('#viewer iframe').evaluate(frame => { frame.src = '/chapter/partial'; });
    const chapter = page.frameLocator('#viewer iframe');
    await expect(chapter.locator('#alpha .bt-translation')).toBeVisible();
    await expect.poll(() =>
        batchPayloads.flat().some(text => text.startsWith('Beta paragraph.'))).toBe(true);
    expect(batchPayloads.flat().some(text => text.includes('Gamma oversized'))).toBe(false);

    await page.locator('#bt-gear').click();
    await page.locator('[data-action="export-epub"]').click();
    const dialog = page.locator('#bt-export-dialog');
    await expect(dialog).toBeVisible();
    await expect(dialog).toContainText(/1 (de|of) 3/);
    await expect(page.locator('[data-export-action="download-partial"]')).toBeVisible();
    expect(exports).toHaveLength(0);

    const batchesBeforeCancel = batchPayloads.flat().length;
    await page.keyboard.press('Escape');
    await expect(dialog).toBeHidden();
    await expect(page.locator('#bt-toast')).toContainText(/cancel/i);
    expect(exports).toHaveLength(0);
    expect(batchPayloads.flat()).toHaveLength(batchesBeforeCancel);

    await page.locator('#bt-gear').click();
    await page.locator('[data-action="export-epub"]').click();
    await expect(dialog).toBeVisible();
    failBeta = false;
    await page.locator('[data-export-action="translate-missing"]').click();
    await expect(dialog).toContainText(/2 (de|of) 3/);
    expect(batchPayloads.flat().some(text => text.startsWith('Beta paragraph.'))).toBe(true);
    expect(batchPayloads.flat().some(text => text.includes('Gamma oversized'))).toBe(false);
    expect(exports).toHaveLength(0);

    const downloadPromise = page.waitForEvent('download');
    await page.locator('[data-export-action="download-partial"]').click();
    const download = await downloadPromise;
    expect(download.suggestedFilename()).toContain('partial');
    expect(exports).toHaveLength(1);
    expect(exports[0].paragraphs).toEqual(['ES: Alpha paragraph.', 'ES: Beta paragraph.']);
    await expect(page.locator('#bt-toast')).toContainText(/parcial|partial/);
});

test('glossary mutations refresh the book cache and retain another book across reload', async ({ page }) => {
    await page.addInitScript(() => { window.BOOK_TRANSLATOR = { persistCache: true }; });
    await page.route('**/read/43', async route => route.fulfill({
        response: await route.fetch({ url: new URL('/read/42', route.request().url()).href }),
    }));
    let term = null;
    const translatedBooks = [];
    await page.route('**/bt-api/glossary*', route => {
        const method = route.request().method();
        if (method === 'GET') return route.fulfill({ json: { entries: term ? [term] : [] } });
        if (method === 'POST') {
            const { source, target } = route.request().postDataJSON();
            term = { source, target };
            return route.fulfill({ json: { entry: term } });
        }
        term = null;
        return route.fulfill({ json: { deleted: true } });
    });
    await page.route('**/bt-api/translate/batch', route => {
        const { book_id, paragraphs } = route.request().postDataJSON();
        translatedBooks.push(book_id);
        const prefix = book_id === '42' && term ? term.target : `Book ${book_id}`;
        return route.fulfill({ json: { translations: paragraphs.map(text => `${prefix}: ${text}`) } });
    });
    const chapter = page.frameLocator('#viewer iframe');
    const first = chapter.locator('#paragraph-one .bt-translation');
    const second = chapter.locator('#paragraph-two .bt-translation');
    await page.goto('/read/43');
    await page.locator('#bt-toggle').click();
    await expect(second).toContainText('Book 43:');
    await page.goto('/read/42');
    await page.locator('#bt-toggle').click();
    await expect(second).toContainText('Book 42:');
    const feedbackKey = await chapter.locator('#paragraph-one .bt-feedback').getAttribute('data-para-key');
    await page.locator('#bt-gear').click();
    await page.locator('#bt-gloss-source').fill('paragraph');
    await page.locator('#bt-gloss-target').fill('Updated');
    await page.locator('#bt-gloss-form button[type="submit"]').click();
    await expect(first).toContainText('Updated:');
    await expect(second).toContainText('Updated:');
    await expect(chapter.locator('#paragraph-one .bt-feedback')).toHaveAttribute('data-para-key', feedbackKey);
    await expect(page.locator('#bt-gloss-list')).toContainText('Updated');
    const previousCalls = translatedBooks.length;
    await page.goto('/read/43');
    await page.locator('#bt-toggle').click();
    await expect(second).toContainText('Book 43:');
    expect(translatedBooks).toHaveLength(previousCalls);
    await page.goto('/read/42');
    await page.locator('#bt-toggle').click();
    await expect(second).toContainText('Updated:');
    expect(translatedBooks).toHaveLength(previousCalls);
    await page.locator('#bt-gear').click();
    await page.locator('.bt-gloss-del').click();
    await expect(first).toContainText('Book 42:');
    await expect(second).toContainText('Book 42:');
    await expect(page.locator('.bt-gloss-del')).toHaveCount(0);
});

test('a delayed glossary response from the previous book cannot replace the current glossary', async ({ page }) => {
    let releasePrevious;
    const previousGate = new Promise(resolve => { releasePrevious = resolve; });
    let previousRequested = false;
    let previousDelivered = false;
    await page.route('**/bt-api/glossary?*', async route => {
        const book = new URL(route.request().url()).searchParams.get('book_id');
        if (book === '42') {
            previousRequested = true;
            await previousGate;
            await route.fulfill({ json: { entries: [{ source: 'Previous', target: 'Previous term' }] } });
            previousDelivered = true;
            return;
        }
        await route.fulfill({ json: { entries: [{ source: 'Current', target: 'Current term' }] } });
    });
    try {
        await page.goto('/read/42');
        await page.locator('#bt-gear').click();
        await expect.poll(() => previousRequested).toBe(true);
        await page.evaluate(() => {
            history.pushState({}, '', '/read/43');
            window.dispatchEvent(new Event('bt:reader-route'));
        });
        await page.locator('#bt-gear').click();
        await expect(page.locator('#bt-gloss-list')).toContainText('Current term');
        const previousResponse = page.waitForResponse(response =>
            response.url().includes('/glossary?book_id=42&'));
        releasePrevious();
        await (await previousResponse).finished();
        await page.evaluate(() => new Promise(resolve => requestAnimationFrame(resolve)));
        await expect.poll(() => previousDelivered).toBe(true);
        await expect(page.locator('#bt-gloss-list')).toContainText('Current term');
        await expect(page.locator('#bt-gloss-list')).not.toContainText('Previous term');
    } finally {
        releasePrevious();
    }
});

test('late glossary save with an expired marker refreshes the active book', async ({ page }) => {
    let releaseSave;
    let started = false;
    const gate = new Promise(resolve => { releaseSave = resolve; });
    let prefix = 'BEFORE';
    await page.route('**/bt-api/glossary*', async route => {
        if (route.request().method() === 'POST') {
            started = true;
            await gate;
            return route.fulfill({ json: { entry: route.request().postDataJSON() } });
        }
        return route.fulfill({ json: { entries: [] } });
    });
    await page.route('**/bt-api/translate/batch', route => {
        const payload = route.request().postDataJSON();
        return route.fulfill({ json: { translations: payload.paragraphs.map(text => `${prefix} ${payload.book_id}: ${text}`) } });
    });
    try {
        await page.goto('/read/42');
        await page.locator('#bt-gear').click();
        await page.locator('#bt-gloss-source').fill('reader');
        await page.locator('#bt-gloss-target').fill('lector');
        await page.locator('#bt-gloss-form button[type="submit"]').click();
        await expect.poll(() => started).toBe(true);
        await page.evaluate(() => {
            history.pushState({}, '', '/read/43');
            window.dispatchEvent(new Event('bt:reader-route'));
            document.querySelector('#viewer iframe').src = '/chapter/1?book=43';
        });
        await page.locator('#bt-toggle').click();
        const second = page.frameLocator('#viewer iframe').locator('#paragraph-two .bt-translation');
        await expect(second).toContainText('BEFORE 43:');
        await page.evaluate(() => localStorage.setItem('bt_glossary_revision_expired:',
            `${Date.now() - 91 * 86400000}.old`));
        prefix = 'AFTER';
        releaseSave();
        await expect(second).toContainText('AFTER 43:');
    } finally {
        releaseSave();
    }
});

test('a glossary edit in a memory-only tab refreshes another tab with opt-in persistence', async ({ page, context }) => {
    let term = null;
    await context.route('**/bt-api/glossary*', route => {
        if (route.request().method() === 'POST') {
            const { source, target } = route.request().postDataJSON();
            term = { source, target };
            return route.fulfill({ json: { entry: term } });
        }
        return route.fulfill({ json: { entries: term ? [term] : [] } });
    });
    const batches = [];
    const requestsByPage = new Map();
    await context.route('**/bt-api/translate/batch', route => {
        const { paragraphs } = route.request().postDataJSON();
        batches.push(paragraphs);
        const reader = route.request().frame().page();
        requestsByPage.set(reader, (requestsByPage.get(reader) || 0) + 1);
        return route.fulfill({ json: { translations: paragraphs.map(text => `${term?.target || 'Original'}: ${text}`) } });
    });
    const persisted = await context.newPage();
    await persisted.addInitScript(() => { window.BOOK_TRANSLATOR = { persistCache: true }; });
    await page.goto('/read/42');
    await persisted.goto('/read/42');
    await page.locator('#bt-toggle').click();
    await persisted.locator('#bt-toggle').click();
    const translated = reader => reader.frameLocator('#viewer iframe').locator('#paragraph-two .bt-translation');
    await expect(translated(page)).toContainText('Original:');
    await expect(translated(persisted)).toContainText('Original:');
    const initialBatches = requestsByPage.get(persisted);
    await persisted.evaluate(() => window.dispatchEvent(new Event('pagehide')));
    await page.locator('#bt-gear').click();
    await page.locator('#bt-gloss-source').fill('paragraph');
    await page.locator('#bt-gloss-target').fill('Revised');
    await page.locator('#bt-gloss-form button[type="submit"]').click();
    await expect(translated(page)).toContainText('Revised:');
    await expect(translated(persisted)).toContainText('Revised:');
    const previousCalls = batches.length;
    await persisted.reload();
    await persisted.locator('#bt-toggle').click();
    await expect(translated(persisted)).toContainText('Revised:');
    expect(batches).toHaveLength(previousCalls);
    const persistedBeforeClear = requestsByPage.get(persisted);
    await persisted.locator('#bt-gear').click();
    await expect(persisted.locator('#bt-gloss-list')).toContainText('Revised');
    await expect(page.locator('#bt-gloss-list')).toContainText('Revised');
    await page.locator('[data-action="clear-all"]').click();
    await expect.poll(() => page.evaluate(() => Object.keys(localStorage)
        .filter(key => key.startsWith('bt_glossary_revision_')).length)).toBe(0);
    await expect.poll(() => batches.length).toBeGreaterThan(previousCalls);
    await expect(translated(persisted)).toContainText('Revised:');
    await expect(persisted.locator('#bt-gloss-list')).toContainText('Revised');
    await expect(page.locator('#bt-gloss-list')).toContainText('Revised');
    expect(requestsByPage.get(persisted) - persistedBeforeClear).toBe(initialBatches);
    await persisted.close();
});

test('the loader stays inert outside reader routes', async ({ page }) => {
    const failures = observeBrowserFailures(page);
    await page.goto('/library');
    await expect(page.locator('#bt-bar')).toHaveCount(0);
    expect(failures).toEqual([]);
});

test('Kavita activates only on the pinned EPUB route and refreshes one rejected session', async ({ page }) => {
    const failures = observeBrowserFailures(page, {
        allowedConsole: [/^Failed to load resource:.*status of 401\b/],
    });
    await page.addInitScript(() => {
        localStorage.setItem('kavita-user', JSON.stringify({
            token: 'e2e-kavita-access',
            refreshToken: 'must-remain-local'
        }));
    });
    await page.route('**/bt-config.json', route => route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({
            apiUrl: '/bt-api',
            authMode: 'reader_session',
            credentials: 'same-origin',
            readerType: 'kavita',
            readerVersion: '0.9.1.4',
            readerContractVersion: 'kavita-0.9.1.4-epub-v1',
        }),
    }));
    const exchanges = [];
    await page.route('**/bt-api/session', async route => {
        exchanges.push({
            method: route.request().method(),
            headers: route.request().headers(),
            body: route.request().postData(),
        });
        await route.fulfill({
            status: 200,
            contentType: 'application/json',
            headers: {
                'Cache-Control': 'no-store',
                'Set-Cookie': 'bt-session=e2eopaque012345678901234567890123; Path=/; HttpOnly; SameSite=Strict',
            },
            body: JSON.stringify({
                status: 'ok', expires_in: 300,
                reader_type: 'kavita', reader_version: '0.9.1.4',
            }),
        });
    });
    const payloads = [];
    let batchAttempts = 0;
    await page.route('**/bt-api/translate/batch', async route => {
        batchAttempts++;
        if (batchAttempts === 1) {
            await route.fulfill({
                status: 401,
                contentType: 'application/json',
                body: JSON.stringify({ error: 'unauthorized' }),
            });
            return;
        }
        const payload = route.request().postDataJSON();
        payloads.push(payload);
        await route.fulfill({
            status: 200,
            contentType: 'application/json',
            body: JSON.stringify({
                translations: payload.paragraphs.map(text => `ES: ${text}`),
            }),
        });
    });

    await page.goto('/library/7/series/42/book/99');
    await expect(page.getByRole('toolbar', { name: /book translator/i })).toBeVisible();
    await page.locator('#bt-toggle').click();
    await expect.poll(() => exchanges.length).toBe(2);
    await expect.poll(() => payloads.length).toBe(1);

    expect(exchanges[0].method).toBe('POST');
    expect(exchanges[0].body).toBeNull();
    expect(exchanges[0].headers.authorization).toBe('Bearer e2e-kavita-access');
    expect(JSON.stringify(exchanges)).not.toContain('must-remain-local');
    expect(payloads[0].book_id).toBe('7:42');
    expect(payloads[0].chapter_id).toBe('99');
    await expect(page.locator('#kavita-paragraph .bt-translation')).toHaveText(
        'ES: A Kavita EPUB paragraph.'
    );

    // Kavita's rewritten footnote anchors carry reader-owned navigation
    // attributes and a no-op href. Preserve their native DOM listeners.
    await page.evaluate(() => {
        const paragraph = document.createElement('p');
        paragraph.id = 'kavita-reference';
        paragraph.textContent = 'A reference in the original chapter ';
        const link = document.createElement('a');
        link.href = 'javascript:void(0)';
        link.setAttribute('kavita-page', '21');
        link.setAttribute('kavita-part', 'note');
        const child = document.createElement('span');
        child.textContent = '[1]';
        link.appendChild(child);
        link.addEventListener('click', e => {
            if (e.target !== link) return;
            e.preventDefault();
            window.kavitaReferenceClicks = (window.kavitaReferenceClicks || 0) + 1;
        });
        paragraph.appendChild(link);
        document.querySelector('.book-content').appendChild(paragraph);
    });
    await expect(page.locator('#kavita-reference .bt-translation')).toBeVisible();
    await page.locator('#bt-toggle').click();
    const note = page.locator('#kavita-reference .bt-original-link');
    await expect(note).toHaveAttribute('kavita-page', '21');
    await expect(note).toHaveAttribute('href', '#');
    await note.click();
    await expect.poll(() => page.evaluate(() => window.kavitaReferenceClicks)).toBe(1);
    expect(await note.evaluate(el => !el.dispatchEvent(new MouseEvent('auxclick', {
        bubbles: true, cancelable: true, button: 1,
    })))).toBe(true);
    await page.locator('#bt-toggle').click();
    await expect(page.locator('#kavita-reference a')).toHaveAttribute('href', 'javascript:void(0)');
    await page.locator('#bt-toggle').click();


    await page.locator('#bt-gear').click();
    const fallback = page.locator('[data-action="cloud-fallback"]');
    await fallback.click();
    await expect(fallback).toHaveAttribute('aria-checked', 'true');
    await page.locator('#bt-gear').click();
    await page.evaluate(() => {
        history.pushState({}, '', '/library/7/series/42/book/100');
        document.querySelector('.book-content').innerHTML = '<p id="next-book">A new EPUB fixture paragraph.</p>';
    });
    await expect(page.locator('#bt-bar')).toHaveAttribute('data-mode', 'off');
    await page.locator('#bt-gear').click();
    await expect(fallback).toHaveAttribute('aria-checked', 'false');
    await page.locator('#bt-gear').click();
    await page.locator('#bt-toggle').click();
    await expect(page.locator('#next-book .bt-translation')).toHaveText('ES: A new EPUB fixture paragraph.');
    expect(payloads.at(-1).chapter_id).toBe('100');
    expect(payloads.at(-1).allow_cloud_fallback).toBe(false);

    const attemptsBeforeManga = batchAttempts;
    await page.evaluate(() => {
        history.pushState({}, '', '/library/7/series/42/manga/99');
        document.querySelector('.book-content').innerHTML =
            '<p>Manga content must not be translated.</p>';
    });
    await expect(page.locator('#bt-bar')).toBeHidden();
    await page.waitForTimeout(500);
    expect(batchAttempts).toBe(attemptsBeforeManga);
    expect(failures).toEqual([]);
});

test('Kavita manga routes never load the overlay', async ({ page }) => {
    const failures = observeBrowserFailures(page);
    await page.route('**/bt-config.json', route => route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({
            apiUrl: '/bt-api', authMode: 'reader_session',
            credentials: 'same-origin', readerType: 'kavita',
            readerVersion: '0.9.0.2',
            readerContractVersion: 'kavita-0.9.0.2-epub-v1',
        }),
    }));
    let exchangeCount = 0;
    await page.route('**/bt-api/session', route => {
        exchangeCount++;
        return route.abort();
    });

    await page.goto('/library/7/series/42/manga/99');
    await page.waitForTimeout(100);
    await expect(page.locator('#bt-bar')).toHaveCount(0);
    expect(exchangeCount).toBe(0);
    expect(failures).toEqual([]);
});

for (const reader of ['CWA', 'Kavita']) {
    test(`${reader} unknown EPUB language prompts for a source before sending text`, async ({ page }) => {
        const failures = observeBrowserFailures(page);
        const requests = [];
        page.on('request', request => {
            if (new URL(request.url()).pathname.startsWith('/bt-api/translate')) {
                requests.push(request.postDataJSON());
            }
        });
        await page.route('**/bt-api/translate/batch', route => route.fulfill({ json: {
            translations: route.request().postDataJSON().paragraphs.map(text => `ES: ${text}`),
        } }));

        let paragraph;
        if (reader === 'CWA') {
            await page.setViewportSize({ width: 320, height: 568 });
            await page.goto('/read/42');
            const chapter = page.frameLocator('#viewer iframe');
            paragraph = chapter.locator('#paragraph-one');
            await paragraph.waitFor();
            await chapter.locator('html').evaluate(html => html.removeAttribute('lang'));
        } else {
            await page.addInitScript(() => {
                localStorage.setItem('kavita-user', JSON.stringify({ token: 'e2e-kavita-access' }));
            });
            await page.route('**/bt-config.json', route => route.fulfill({ json: {
                apiUrl: '/bt-api', authMode: 'reader_session', credentials: 'same-origin',
                readerType: 'kavita', readerVersion: '0.9.1.4',
                readerContractVersion: 'kavita-0.9.1.4-epub-v1',
            } }));
            await page.route('**/bt-api/session', route => route.fulfill({
                headers: { 'Set-Cookie': 'bt-session=e2eopaque012345678901234567890123; Path=/; HttpOnly; SameSite=Strict' },
                json: { status: 'ok', expires_in: 300, reader_type: 'kavita', reader_version: '0.9.1.4' },
            }));
            await page.goto('/library/7/series/42/book/99');
            paragraph = page.locator('#kavita-paragraph');
            await page.locator('.book-content').evaluate(root => root.removeAttribute('data-bt-book-language'));
        }
        const original = reader === 'CWA' ? 'A quiet production test paragraph.' : 'A Kavita EPUB paragraph.';
        const action = page.getByRole('button', { name: 'Selecciona el idioma de origen', exact: true });
        await expect(action).toBeHidden();
        await page.locator('#bt-toggle').click();
        await expect(page.locator('#bt-bar')).toHaveAttribute('data-state', 'source-unknown');
        await expect(page.getByRole('status')).toHaveAttribute('aria-live', 'polite');
        await expect(page.getByRole('status')).toContainText('Selecciona el idioma de origen');
        await expect(page.locator('#bt-spinner')).toBeHidden();
        await expect(action).toBeVisible();
        await expect(action).toHaveAttribute('aria-expanded', 'false');
        await expect(action).toBeInViewport({ ratio: 1 });
        await expect(page.locator('#bt-gear')).toBeInViewport({ ratio: 1 });
        expect(await action.evaluate(button => button.scrollWidth <= button.clientWidth)).toBe(true);
        const scrollBefore = await page.evaluate(() => window.scrollY);
        await action.press(reader === 'CWA' ? 'Enter' : 'Space');
        await expect(action).toHaveAttribute('aria-expanded', 'true');
        await expect(page.locator('#bt-menu')).toBeInViewport({ ratio: 1 });
        expect(await page.evaluate(() => window.scrollY)).toBe(scrollBefore);
        const picker = page.locator('#bt-source-lang');
        await expect(picker).toBeFocused();
        await expect(picker).toBeInViewport({ ratio: 1 });
        expect(requests).toEqual([]);
        await page.keyboard.press('Escape');
        await expect(page.locator('#bt-menu')).toBeHidden();
        await expect(action).toBeFocused();
        await expect(action).toHaveAttribute('aria-expanded', 'false');
        await action.click();
        await expect(picker).toBeFocused();
        expect(requests).toEqual([]);
        await picker.selectOption('English');
        await expect(paragraph.locator('.bt-translation')).toHaveText(`ES: ${original}`);
        await expect(action).toBeHidden();
        await expect(picker).toBeFocused();
        const expected = reader === 'CWA'
            ? [original, 'A second paragraph checks queue order.'] : [original];
        await expect.poll(() => requests.flatMap(request => request.paragraphs)).toEqual(expected);
        for (const request of requests) expect(request.source_lang).toBe('English');
        await page.keyboard.press('Escape');
        await expect(page.locator('#bt-gear')).toBeFocused();
        expect(failures).toEqual([]);
    });
}

test('the real overlay translates, reports state, and keeps cloud consent explicit', async ({ page }) => {
    const failures = observeBrowserFailures(page);
    const payloads = [];

    await page.route('**/bt-api/translate/batch', async route => {
        const payload = route.request().postDataJSON();
        payloads.push(payload);
        await route.fulfill({
            status: 200,
            contentType: 'application/json',
            body: JSON.stringify({
                translations: payload.paragraphs.map(
                    text => `${payload.source_lang}->${payload.target_lang}: ${text}`
                ),
                backends: payload.paragraphs.map(() => 'e2e'),
                cached: payload.paragraphs.map(() => false),
            }),
        });
    });

    await page.goto('/read/42');

    const toolbar = page.getByRole('toolbar', { name: /book translator/i });
    await expect(toolbar).toBeVisible();
    // The live region is intentionally visually hidden while the plugin is idle;
    // role locators exclude hidden elements by default, so inspect its contract
    // directly until translation work makes it visible.
    await expect(page.locator('#bt-status')).toHaveAttribute('role', 'status');
    await expect(page.locator('#bt-status')).toHaveAttribute('aria-live', 'polite');
    await expect(page.getByRole('progressbar')).toHaveAttribute('aria-valuenow', '0');

    await page.locator('#bt-toggle').click();
    await expect.poll(() => payloads.length).toBeGreaterThan(0);
    await expect(page.getByRole('status')).toBeVisible();
    expect(payloads[0].allow_cloud_fallback).toBe(false);
    expect(payloads[0].book_id).toBe('42');

    const chapter = page.frameLocator('iframe[title="Book chapter"]');
    await expect(chapter.locator('#paragraph-one .bt-translation')).toHaveText(
        'English->Spanish: A quiet production test paragraph.'
    );
    await expect(chapter.locator('#paragraph-two .bt-translation')).toHaveText(
        'English->Spanish: A second paragraph checks queue order.'
    );

    const settings = page.getByRole('button', { name: /settings|ajustes/i });
    await expect(settings).toHaveAttribute('aria-expanded', 'false');
    await settings.click();
    await expect(settings).toHaveAttribute('aria-expanded', 'true');

    const cloudConsent = page.getByRole('switch', { name: /cloud|nube/i });
    await expect(cloudConsent).toHaveAttribute('aria-checked', 'false');
    await cloudConsent.click();
    await expect(cloudConsent).toHaveAttribute('aria-checked', 'true');

    await page.locator('#bt-lang').selectOption('French');
    await expect.poll(() => payloads.some(payload => (
        payload.source_lang === 'English'
        && payload.target_lang === 'French'
        && payload.allow_cloud_fallback === true
    ))).toBe(true);
    await expect(chapter.locator('#paragraph-two .bt-translation')).toHaveText(
        'English->French: A second paragraph checks queue order.'
    );

    await page.locator('#bt-source-lang').selectOption('Spanish');
    await expect.poll(() => payloads.some(payload => (
        payload.source_lang === 'Spanish'
        && payload.target_lang === 'French'
        && payload.allow_cloud_fallback === true
    ))).toBe(true);
    await expect(chapter.locator('#paragraph-two .bt-translation')).toHaveText(
        'Spanish->French: A second paragraph checks queue order.'
    );

    const feedbackPosts = [];
    await page.route('**/bt-api/feedback', async route => {
        feedbackPosts.push(route.request().postDataJSON());
        await route.fulfill({
            status: 200,
            contentType: 'application/json',
            body: JSON.stringify({ feedback: { para_key: 'e2e', rating: 1 } }),
        });
    });
    await chapter.locator('#paragraph-one .bt-feedback .bt-fb-btn').first().click();
    await expect.poll(() => feedbackPosts.length).toBe(1);
    expect(feedbackPosts[0].rating).toBe(1);
    expect(typeof feedbackPosts[0].para_key).toBe('string');
    expect(feedbackPosts[0].book_id).toBe('42');

    const snapshot = await toolbar.ariaSnapshot();
    expect(snapshot).toContain('button');
    expect(snapshot).toContain('combobox');
    const screenshot = await page.screenshot({ animations: 'disabled' });
    expect(screenshot.byteLength).toBeGreaterThan(1000);
    expect(failures).toEqual([]);
});

test('attaching the reader observer does not cancel or duplicate active translation work', async ({ page }) => {
    const failures = observeBrowserFailures(page);
    const payloads = [];

    await page.route('**/bt-api/translate/batch', async route => {
        const payload = route.request().postDataJSON();
        payloads.push(payload);
        // Keep the first request active beyond the legacy 350 ms observer poll.
        // Late observer attachment used to abort this admitted request and send
        // the same paragraph again, wasting provider quota.
        if (payloads.length === 1) await new Promise(resolve => setTimeout(resolve, 500));
        await route.fulfill({
            status: 200,
            contentType: 'application/json',
            body: JSON.stringify({
                translations: payload.paragraphs.map(text => `ES: ${text}`),
            }),
        });
    });

    await page.goto('/read/42');
    await page.locator('#bt-toggle').click();

    const chapter = page.frameLocator('iframe[title="Book chapter"]');
    await expect(chapter.locator('#paragraph-two .bt-translation')).toHaveText(
        'ES: A second paragraph checks queue order.'
    );
    expect(payloads.flatMap(payload => payload.paragraphs)).toEqual([
        'A quiet production test paragraph.',
        'A second paragraph checks queue order.',
    ]);
    expect(failures).toEqual([]);
});

test('CWA admits only paragraphs intersecting the clipped multi-column viewport', async ({ page }) => {
    const failures = observeBrowserFailures(page);
    const payloads = [];
    await page.route('**/bt-api/translate/batch', async route => {
        const payload = route.request().postDataJSON();
        payloads.push(payload);
        await route.fulfill({
            status: 200, contentType: 'application/json',
            body: JSON.stringify({ translations: payload.paragraphs.map(text => `ES: ${text}`) }),
        });
    });

    await page.goto('/read/wide');
    await page.locator('#bt-toggle').click();
    const chapter = page.frameLocator('iframe[title="Book chapter"]');
    await expect(chapter.locator('#wide-visible .bt-translation')).toHaveText(
        'ES: The first rendered EPUB column is visible.'
    );
    await page.waitForTimeout(250);
    expect(payloads.flatMap(payload => payload.paragraphs)).toEqual([
        'The first rendered EPUB column is visible.',
    ]);
    await expect(chapter.locator('#wide-offscreen-one .bt-translation')).toHaveCount(0);
    expect(failures).toEqual([]);
});

test('route re-entry attaches its observer before starting translation work', async ({ page }) => {
    const failures = observeBrowserFailures(page);
    const payloads = [];

    await page.route('**/bt-api/translate/batch', async route => {
        const payload = route.request().postDataJSON();
        payloads.push(payload);
        if (payloads.length === 1) await new Promise(resolve => setTimeout(resolve, 500));
        await route.fulfill({
            status: 200,
            contentType: 'application/json',
            body: JSON.stringify({
                translations: payload.paragraphs.map(text => `ES: ${text}`),
            }),
        });
    });

    await page.goto('/read/42');
    await expect(page.locator('#bt-toggle')).toHaveCount(1);
    await page.evaluate(() => {
        history.pushState({}, '', '/library');
        window.dispatchEvent(new Event('bt:reader-route'));
    });
    await expect(page.locator('#bt-bar')).toBeHidden();
    await page.evaluate(() => {
        history.pushState({}, '', '/read/42');
        window.dispatchEvent(new Event('bt:reader-route'));
    });
    await expect(page.locator('#bt-bar')).toHaveAttribute('data-mode', 'off');
    await page.locator('#bt-toggle').click();

    const chapter = page.frameLocator('iframe[title="Book chapter"]');
    await expect(chapter.locator('#paragraph-two .bt-translation')).toHaveText(
        'ES: A second paragraph checks queue order.'
    );
    expect(payloads.flatMap(payload => payload.paragraphs)).toEqual([
        'A quiet production test paragraph.',
        'A second paragraph checks queue order.',
    ]);
    expect(failures).toEqual([]);
});

test('polling fallback attaches a delayed iframe without replaying admitted work', async ({ page }) => {
    const failures = observeBrowserFailures(page);
    const payloads = [];

    await page.route('**/bt-api/translate/batch', async route => {
        const payload = route.request().postDataJSON();
        payloads.push(payload);
        if (payloads.length === 1) await new Promise(resolve => setTimeout(resolve, 500));
        await route.fulfill({
            status: 200,
            contentType: 'application/json',
            body: JSON.stringify({
                translations: payload.paragraphs.map(text => `ES: ${text}`),
            }),
        });
    });

    await page.goto('/read/delayed');
    await page.locator('#bt-toggle').click();

    const chapter = page.frameLocator('iframe[title="Book chapter"]');
    await expect(chapter.locator('#paragraph-two .bt-translation')).toHaveText(
        'ES: A second paragraph checks queue order.'
    );
    expect(payloads.flatMap(payload => payload.paragraphs)).toEqual([
        'A quiet production test paragraph.',
        'A second paragraph checks queue order.',
    ]);
    expect(failures).toEqual([]);
});

test('replacing an observed iframe attaches the new document before translation', async ({ page }) => {
    const failures = observeBrowserFailures(page);
    const payloads = [];

    await page.route('**/bt-api/translate/batch', async route => {
        const payload = route.request().postDataJSON();
        payloads.push(payload);
        if (payloads.length === 1) await new Promise(resolve => setTimeout(resolve, 500));
        await route.fulfill({
            status: 200,
            contentType: 'application/json',
            body: JSON.stringify({
                translations: payload.paragraphs.map(text => `ES: ${text}`),
            }),
        });
    });

    await page.goto('/read/42');
    // Ensure the original document has been observed, then replace it and
    // populate the new same-origin document in one task. The mutation callback
    // must attach before the next browser action starts translation.
    await page.waitForTimeout(400);
    await page.evaluate(() => {
        const replacement = document.createElement('iframe');
        replacement.title = 'Book chapter';
        document.querySelector('iframe[title="Book chapter"]').replaceWith(replacement);
        const doc = replacement.contentDocument;
        doc.open();
        doc.write(`<!doctype html><html lang="en"><body><main class="chapter">
          <p id="replacement-one">A replacement chapter paragraph.</p>
          <p id="replacement-two">A second replacement paragraph.</p>
        </main></body></html>`);
        doc.close();
    });
    await page.locator('#bt-toggle').click();

    const chapter = page.frameLocator('iframe[title="Book chapter"]');
    await expect(chapter.locator('#replacement-two .bt-translation')).toHaveText(
        'ES: A second replacement paragraph.'
    );
    expect(payloads.flatMap(payload => payload.paragraphs)).toEqual([
        'A replacement chapter paragraph.',
        'A second replacement paragraph.',
    ]);
    expect(failures).toEqual([]);
});

test('forwarded auth presents the SSO cookie to the identity edge without a token', async ({ page, context }) => {
    const failures = observeBrowserFailures(page);
    await context.addCookies([{
        name: 'authentik_session',
        value: 'browser-edge-proof',
        domain: '127.0.0.1',
        path: '/',
        httpOnly: true,
        sameSite: 'Lax',
    }]);
    await page.route('**/bt-config.json', route => route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({
            apiUrl: '/bt-api', authMode: 'forwarded', credentials: 'include',
        }),
    }));
    let requestHeaders = null;
    await page.route('**/bt-api/translate/batch', async route => {
        requestHeaders = route.request().headers();
        const payload = route.request().postDataJSON();
        await route.fulfill({
            status: 200,
            contentType: 'application/json',
            body: JSON.stringify({
                translations: payload.paragraphs.map(text => `ES: ${text}`),
            }),
        });
    });

    await page.goto('/read/42');
    await page.locator('#bt-toggle').click();
    await expect.poll(() => requestHeaders).not.toBeNull();

    expect(requestHeaders.cookie).toContain('authentik_session=browser-edge-proof');
    expect(requestHeaders['x-bt-token']).toBeUndefined();
    expect(failures).toEqual([]);
});

test('rate limiting is presented as a visible non-fatal wait state', async ({ page }) => {
    // Chromium reports an expected HTTP 429 as a console resource error even
    // though fetch receives and handles it. Only that exact scenario is allowed.
    const failures = observeBrowserFailures(page, {
        allowedConsole: [/^Failed to load resource:.*status of 429\b/],
    });
    await page.route('**/bt-api/translate/batch', route => route.fulfill({
        status: 429,
        contentType: 'application/json',
        headers: { 'Retry-After': '1' },
        body: JSON.stringify({
            error: 'rate_limited',
            retry_after: 1,
            retry_safe: true,
            scope: 'api_admission',
        }),
    }));

    await page.goto('/read/42');
    await page.locator('#bt-toggle').click();

    await expect(page.locator('#bt-bar')).toHaveAttribute('data-state', 'ratelimit');
    await expect(page.getByRole('status')).toBeVisible();
    await expect(page.getByRole('status')).toContainText(/waiting|esperando/i);
    expect(failures).toEqual([]);
});
