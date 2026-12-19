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
        // Chromium handles native PageUp/PageDown scrolling. Two snap points
        // put the book's paragraphs in separate, deterministic viewports.
        const doc = el.ownerDocument;
        doc.documentElement.style.scrollSnapType = 'y mandatory';
        doc.body.style.margin = '0';
        el.tabIndex = -1;
        el.innerHTML = '<section><p id="one">First page content</p></section>' +
            '<section><p id="two">Second page content</p></section>';
        for (const section of el.children) {
            section.style.cssText = 'height:100vh;scroll-snap-align:start;display:grid;align-items:center';
        }
    });
    async function turn(key) {
        await root.evaluate(el => el.focus({ preventScroll: true }));
        await page.keyboard.press(key);
        const down = key === 'PageDown';
        await expect(doc.locator(down ? '#two' : '#one')).toBeInViewport();
        await expect(doc.locator(down ? '#one' : '#two')).not.toBeInViewport();
    }
    return { calls, exports, sessions: () => sessions, root, doc, turn };
}

for (const reader of ['CWA', 'Kavita']) {
    test(reader + ' confirms completion and each download when the API requires multiple parts', async ({ page }) => {
        const { exports, calls, doc } = await scenario(page, reader);
        await page.route('**/bt-api/export/limits', route => route.fulfill({ json: {
            max_paragraphs: 1, max_total_chars: 1024, max_title_chars: 80,
            max_paragraph_chars: 8000, max_content_bytes: 4096,
        } }));
        await page.locator('#bt-toggle').click();
        await expect(doc.locator('#one .bt-translation')).toBeVisible();
        await page.locator('#bt-gear').click();
        await page.locator('[data-action="export-epub"]').click();
        const complete = page.locator('[data-export-action="translate-parts"]');
        await expect(complete).toBeVisible();
        expect(calls).toHaveLength(1);
        await complete.click();
        const download = page.locator('[data-export-action="download-part"]');
        for (const part of [1, 2]) {
            await expect(download).toBeFocused();
            expect(exports).toHaveLength(part - 1);
            const file = page.waitForEvent('download');
            await page.keyboard.press('Enter');
            expect((await file).suggestedFilename()).toBe(`translation-complete-part-${part}-of-2.epub`);
        }
        expect(exports.map(e => e.paragraphs)).toEqual([['ES First page content'], ['ES Second page content']]);
        expect(calls).toHaveLength(2);
    });

    test(reader + ' page turns in original, bilingual and translated mode preserve order across renewal', async ({ page }) => {
        const { calls, sessions, doc, root, turn } = await scenario(page, reader, { expire: true });
        const toggle = page.locator('#bt-toggle');
        const original = ['First page content', 'Second page content'];

        // Check the whole chapter after each turn. The paragraph we just
        // left can still retain duplicate nodes, even when the new page is fine.
        async function check(mode, visible, bilingualPages = []) {
            await expect(page.locator('#bt-bar')).toHaveAttribute('data-mode', mode);
            const active = doc.locator('#' + visible);
            await expect(active).toBeVisible();
            await expect(active).toBeInViewport();
            const expected = original.map((text, index) => {
                const paired = bilingualPages.includes(index);
                const translation = 'ES ' + text;
                return {
                    text: mode === 'translated' ? translation : text,
                    saved: mode === 'translated' ? text : null,
                    translations: paired ? [translation] : [],
                    feedback: paired ? 1 : 0,
                    ratings: paired ? ['1', '-1'] : [],
                };
            });
            await expect.poll(() => root.locator('p').evaluateAll(paragraphs => paragraphs.map(p => {
                const copy = p.cloneNode(true);
                copy.querySelectorAll('.bt-translation, .bt-feedback').forEach(node => node.remove());
                return {
                    text: copy.textContent,
                    saved: p.getAttribute('data-original-text'),
                    translations: Array.from(p.querySelectorAll('.bt-translation'), el => el.textContent),
                    feedback: p.querySelectorAll('.bt-feedback').length,
                    ratings: Array.from(p.querySelectorAll('.bt-fb-btn'), el => el.dataset.rating),
                };
            })), { message: reader + ' ' + mode + ' on page ' + visible }).toEqual(expected);
            await expect(root.locator('.bt-translation, .bt-feedback')).toHaveCount(2 * bilingualPages.length);
            await expect(root.locator('.bt-loading, .bt-original-links')).toHaveCount(0);
            if (mode === 'bilingual') {
                await expect(active.locator('.bt-translation')).toBeVisible();
                await expect(active.locator('.bt-translation')).toBeInViewport();
            }
        }

        await check('off', 'one');
        await turn('PageDown');
        await check('off', 'two');
        await turn('PageUp');
        await check('off', 'one');
        expect(calls).toHaveLength(0);
        await toggle.press('Enter');
        await check('bilingual', 'one', [0]);
        expect(sessions()).toBe(2);
        expect(calls).toHaveLength(2);
        expect(calls[0].paragraphs).toEqual(['First page content']);
        expect(calls[1]).toEqual(calls[0]);
        await turn('PageDown');
        await check('bilingual', 'two', [0, 1]);
        await turn('PageUp');
        await check('bilingual', 'one', [0, 1]);
        await toggle.press('Enter');
        await check('translated', 'one');
        await turn('PageDown');
        await check('translated', 'two');
        await turn('PageUp');
        await check('translated', 'one');
        await toggle.press('Enter');
        await check('off', 'one');
        // A warm revisit after restoring the original must render from cache.
        await toggle.press('Enter');
        await check('bilingual', 'one', [0]);
        await turn('PageDown');
        await check('bilingual', 'two', [0, 1]);
        await toggle.press('Enter');
        await check('translated', 'two');
        await toggle.press('Enter');
        await check('off', 'two');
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
