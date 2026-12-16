/* Chromium -> TLS edge fixture -> Rust retained nginx/proxy -> Rust API.
 *
 * ADR-026 §2 native Rust browser/session smoke. The containers are already
 * running (scripts/rust-browser-smoke.sh owns them and launches the Rust
 * image's own entrypoint for the API/proxy roles); this driver only drives
 * the browser flow, reusing edge_trust_browser.cjs's shape: negative
 * controls (no proof / forged native cookie mint nothing), native CWA
 * login, loader-driven POST /bt-api/session exchange on a reader route,
 * HttpOnly proof assertions, then clear the proof and prove a fresh one
 * is issued.
 */
'use strict';

const { chromium, expect } = require('@playwright/test');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');

const origin = process.argv[2];
if (!origin) throw new Error('usage: node rust_browser_smoke.cjs ORIGIN');
const artifacts = process.env.BT_RUST_BROWSER_SMOKE_ARTIFACT_DIR
    || fs.mkdtempSync(path.join(os.tmpdir(), 'bth-rust-browser-'));
fs.mkdirSync(artifacts, { recursive: true });

const PLUGIN_COOKIE = '__Host-bt-session';
const USER_AGENT = 'Rust-Browser-Smoke/1.0';

async function pluginCookie(context) {
    return (await context.cookies()).find(cookie => cookie.name === PLUGIN_COOKIE);
}

async function assertProofProperties(page, context) {
    const cookie = await pluginCookie(context);
    expect(cookie, 'reader-session cookie issued').toBeTruthy();
    expect(cookie.httpOnly).toBe(true);
    expect(cookie.secure).toBe(true);
    expect(cookie.path).toBe('/');
    expect(cookie.sameSite).toBe('Strict');
    expect(await page.evaluate(name => document.cookie.includes(name + '='), PLUGIN_COOKIE))
        .toBe(false);
    return cookie;
}

async function assertReaderAccess(page) {
    const result = await page.evaluate(async () => {
        const response = await fetch('/bt-api/provider-policy', {
            credentials: 'same-origin', cache: 'no-store',
        });
        return { status: response.status, body: await response.json() };
    });
    expect(result.status).toBe(200);
    expect(result.body).toHaveProperty('generation');
    for (const route of ['metrics', 'stats']) {
        // APIRequestContext shares the authenticated browser's proof. An
        // intentional HTTP 401 must not count as a browser console error.
        const denied = await page.context().request.get(origin + '/bt-api/' + route);
        expect(denied.status()).toBe(401);
        expect(denied.headers()['cache-control']).toBe('no-store');
    }
}

async function main() {
    let browser;
    let page;
    try {
        browser = await chromium.launch({
            headless: true,
            ...(process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH
                ? { executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH } : {}),
        });
        const context = await browser.newContext({
            userAgent: USER_AGENT,
            serviceWorkers: 'block',
            // The smoke's TLS edge terminates a self-signed fixture
            // certificate; the Secure __Host- proof requires a real HTTPS
            // origin, so certificate errors are ignored for this fixture only.
            ignoreHTTPSErrors: true,
        });
        page = await context.newPage();
        const errors = [];
        const exchanges = [];
        page.on('console', message => {
            if (['error', 'warning'].includes(message.type())) {
                errors.push(message.type() + ': ' + message.text());
            }
        });
        page.on('pageerror', error => errors.push('page exception: ' + error.message));
        page.on('requestfailed', request => {
            errors.push('request failed: ' + request.url()
                + ' ' + (request.failure()?.errorText || 'unknown'));
        });
        // Chromium aborts a navigation with net::ERR_NETWORK_CHANGED when
        // the host's network interfaces change mid-load (Docker creating
        // networks or veths on the runner). It then loads its own
        // chrome-error page, and a retry issued at once is interrupted by
        // that load. Retry only this transient, after the error page has
        // settled, at most twice, and drop exactly its requestfailed
        // records; any other failure still fails the smoke.
        const networkChanged = 'net::ERR_NETWORK_CHANGED';
        const interruptedByErrorPage = 'interrupted by another navigation to "chrome-error://';
        const gotoRetryingNetworkChange = async (url) => {
            for (let attempt = 1; ; attempt++) {
                try {
                    return await page.goto(url);
                } catch (error) {
                    const message = String(error && error.message);
                    const transient = message.includes(networkChanged)
                        || message.includes(interruptedByErrorPage);
                    if (!transient || attempt > 2) throw error;
                    for (let index; (index = errors.indexOf('request failed: ' + url + ' ' + networkChanged)) !== -1;) {
                        errors.splice(index, 1);
                    }
                    console.log('navigation to ' + url + ' was aborted by a host network change; retry '
                        + attempt + ' of 2');
                    await page.waitForLoadState('load').catch(() => {});
                    await page.waitForTimeout(500);
                }
            }
        };
        page.on('response', response => {
            const pathname = new URL(response.url()).pathname;
            if (pathname === '/bt-api/session' && response.request().method() === 'POST') {
                exchanges.push(response.status());
            }
        });

        // Negative controls: the exchange must mint no proof without a
        // valid native credential. APIRequestContext shares the jar but
        // bypasses the page, so these intentional rejections stay out of
        // the page-error gate. Correct Origin/Sec-Fetch-Site headers make
        // proof validation (not the origin check) reject them.
        const exchangeHeaders = {
            Origin: origin,
            'Sec-Fetch-Site': 'same-origin',
        };
        const noProof = await context.request.post(origin + '/bt-api/session', {
            headers: exchangeHeaders,
        });
        expect([401, 403], 'session exchange without native proof must be rejected')
            .toContain(noProof.status());
        expect(await pluginCookie(context),
            'no proof cookie may be minted without native proof').toBeUndefined();
        const forgedContext = await browser.newContext({ ignoreHTTPSErrors: true });
        try {
            await forgedContext.addCookies([{
                name: 'session', value: 'forged-native-proof', url: origin,
            }]);
            const forged = await forgedContext.request.post(origin + '/bt-api/session', {
                headers: exchangeHeaders,
            });
            expect([401, 403], 'session exchange with a forged native cookie must be rejected')
                .toContain(forged.status());
            expect((await forgedContext.cookies())
                .find(cookie => cookie.name === PLUGIN_COOKIE),
            'no proof cookie may be minted from a forged native cookie').toBeUndefined();
        } finally {
            await forgedContext.close();
        }

        // Native reader login through the retained proxy (sets the bound
        // strong-session fixture cookie); no plugin session exists yet.
        await gotoRetryingNetworkChange(origin + '/fixture/login?user=3');
        await page.waitForLoadState('networkidle');
        const native = (await context.cookies()).find(cookie => cookie.name === 'session');
        expect(native && native.httpOnly).toBe(true);
        // APIRequest shares the browser context's cookie jar but bypasses the
        // page, so the intentional 401 does not pollute the page-error gate.
        const anonymous = await context.request.get(origin + '/bt-api/provider-policy');
        expect(anonymous.status()).toBe(401);

        // The retained Rust proxy injects loader.js on the reader route; the
        // loader exchanges the native proof (POST /bt-api/session) and only
        // then loads the overlay assets.
        await gotoRetryingNetworkChange(origin + '/read/42');
        await page.waitForLoadState('networkidle');
        const bar = page.locator('#bt-bar');
        await expect(bar).toHaveAttribute('data-mode', 'off');
        expect(exchanges).toEqual([200]);
        const first = await assertProofProperties(page, context);
        await assertReaderAccess(page);

        // Clear only the plugin proof; the native login is retained. Reload
        // must exchange a different HttpOnly proof and leave translation OFF.
        await context.clearCookies({ name: PLUGIN_COOKIE });
        expect(await pluginCookie(context)).toBeUndefined();
        await page.reload();
        await page.waitForLoadState('networkidle');
        await expect(bar).toHaveAttribute('data-mode', 'off');
        expect(exchanges).toEqual([200, 200]);
        const fresh = await assertProofProperties(page, context);
        expect(fresh.value).not.toBe(first.value);
        await assertReaderAccess(page);

        expect(errors).toEqual([]);
        await page.screenshot({ path: path.join(artifacts, 'rust-reader.png') });
        console.log('PASS: Chromium reader-session exchange over the Rust retained proxy, '
            + 'HttpOnly __Host-bt-session absent from document.cookie, fresh proof after clear');
    } catch (error) {
        if (page) await page.screenshot({ path: path.join(artifacts, 'failure.png') }).catch(() => {});
        throw error;
    } finally {
        if (browser) await browser.close();
    }
}

main().catch(error => {
    console.error(error);
    process.exitCode = 1;
});
