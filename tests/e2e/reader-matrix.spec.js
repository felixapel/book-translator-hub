const { test, expect } = require('@playwright/test');
const { configureKavita } = require('./reader-profile');

async function scenario(page, reader, { expire = false } = {}) {
    const calls = [];
    const exports = [];
    let sessions = 0;
    const cwa = reader === 'CWA';
    if (!cwa) {
        await configureKavita(page, () => { sessions++; });
    } else {
        await page.route('**/bt-config.json', route => route.fulfill({ json: {
            apiUrl: '/bt-api', authMode: 'reader_session', credentials: 'same-origin',
            readerType: 'cwa', readerVersion: '4.1.0', readerContractVersion: 'cwa-epub-v1',
        } }));
        await page.route('**/bt-api/session', route => {
            sessions++;
            return route.fulfill({ json: {
                status: 'ok', expires_in: 300, reader_type: 'cwa', reader_version: '4.1.0',
            } });
        });
    }
    await page.route('**/bt-api/translate/batch', route => {
        const payload = route.request().postDataJSON();
        calls.push(payload);
        if (expire && calls.length === 1) return route.fulfill({ status: 401, json: { error: 'expired' } });
        return route.fulfill({ json: { translations: payload.paragraphs.map(text => 'ES ' + text) } });
    });
    await page.route('**/bt-api/export/epub', route => {
        exports.push(route.request().postDataJSON());
        return route.fulfill({ contentType: 'application/epub+zip', body: 'fixture' });
    });
    await page.goto(cwa ? '/read/42' : '/library/7/series/42/book/99');
    await expect(page.locator('#bt-bar')).toHaveAttribute('data-mode', 'off');
    const doc = cwa ? page.frameLocator('#viewer iframe') : page;
    const root = doc.locator(cwa ? 'body' : '.book-content');
    await root.evaluate(el => {
        el.innerHTML = '<p id="one">First page content</p><p id="two" style="margin-top:1100px">Second page content</p>';
        // Simulate the host reader paging without changing the route.
        el.ownerDocument.addEventListener('keydown', event => {
            if (event.key !== 'PageDown' && event.key !== 'PageUp') return;
            event.preventDefault();
            el.ownerDocument.getElementById(event.key === 'PageDown' ? 'two' : 'one').scrollIntoView();
        });
    });
    async function turn(key) {
        await root.evaluate((el, key) => {
            el.dispatchEvent(new KeyboardEvent('keydown', { key, bubbles: true, cancelable: true }));
        }, key);
        await expect(doc.locator(key === 'PageDown' ? '#two' : '#one')).toBeInViewport();
    }
    return { calls, exports, sessions: () => sessions, root, doc, turn };
}

for (const reader of ['CWA', 'Kavita']) {
    test(reader + ' page turns in original, bilingual and translated mode preserve order across renewal', async ({ page }) => {
        const { calls, sessions, doc, turn } = await scenario(page, reader, { expire: true });
        const toggle = page.locator('#bt-toggle');
        await turn('PageDown');
        await turn('PageUp');
        expect(calls).toHaveLength(0);
        await toggle.press('Enter');
        await expect(doc.locator('#one .bt-translation')).toHaveText('ES First page content');
        await expect(doc.locator('#two .bt-translation')).toHaveCount(0);
        expect(sessions()).toBe(2);
        expect(calls).toHaveLength(2);
        expect(calls[0].paragraphs).toEqual(['First page content']);
        expect(calls[1]).toEqual(calls[0]);
        await turn('PageDown');
        await expect(doc.locator('#two .bt-translation')).toHaveText('ES Second page content');
        await toggle.press('Enter');
        await expect(page.locator('#bt-bar')).toHaveAttribute('data-mode', 'translated');
        await expect(doc.locator('#two')).toHaveText('ES Second page content');
        await turn('PageUp');
        await expect(doc.locator('#one')).toHaveText('ES First page content');
        await toggle.press('Enter');
        await expect(page.locator('#bt-bar')).toHaveAttribute('data-mode', 'off');
        await expect(doc.locator('#one')).toHaveText('First page content');
        await expect(doc.locator('#two')).toHaveText('Second page content');
        expect(calls.map(c => c.paragraphs[0])).toEqual(['First page content', 'First page content', 'Second page content']);
    });

    test(reader + ' offline chapter replacement resumes current text when storage is denied', async ({ page, context }) => {
        const { calls, doc, root } = await scenario(page, reader);
        // Keep the authenticated reader session but revoke storage mid-read.
        await page.evaluate(() => {
            Object.defineProperty(window, 'localStorage', {
                get() { throw new DOMException('denied', 'SecurityError'); },
            });
        });
        await page.locator('#bt-toggle').press('Enter');
        await expect(doc.locator('#one .bt-translation')).toBeVisible();
        await context.setOffline(true);
        await expect(page.locator('#bt-bar')).toHaveAttribute('data-state', 'offline');
        await expect(doc.locator('#one .bt-translation')).toBeVisible();
        await root.evaluate(el => { el.innerHTML = '<p id="new">Replacement chapter</p>'; });
        await expect(doc.locator('#new')).toBeVisible();
        expect(calls).toHaveLength(1);
        await context.setOffline(false);
        await expect(doc.locator('#new .bt-translation')).toHaveText('ES Replacement chapter');
        expect(calls.map(c => c.paragraphs)).toEqual([['First page content'], ['Replacement chapter']]);
    });

    test(reader + ' partial export requires keyboard confirmation and sends translated paragraphs only', async ({ page }) => {
        const { exports, calls, doc } = await scenario(page, reader);
        await page.locator('#bt-toggle').press('Enter');
        await expect(doc.locator('#one .bt-translation')).toBeVisible();
        const dialog = page.locator('#bt-export-dialog');
        for (const key of ['Escape', 'Enter']) {
            await page.locator('#bt-gear').press('Enter');
            await page.locator('[data-action="export-epub"]').press('Enter');
            await expect(dialog).toContainText(/1 (de|of) 2/);
            expect(exports).toHaveLength(0);
            await expect(page.locator('[data-export-action="download-partial"]')).toBeFocused();
            const download = key === 'Enter' && page.waitForEvent('download');
            await page.keyboard.press(key);
            await expect(dialog).toHaveCount(0);
            if (download) expect((await download).suggestedFilename()).toContain('partial');
        }
        expect(exports).toHaveLength(1);
        expect(exports[0].paragraphs).toEqual(['ES First page content']);
        expect(calls).toHaveLength(1);
    });
}
