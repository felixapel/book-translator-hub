const { test, expect } = require('@playwright/test');

test.use({ locale: 'en-US' });

async function open(page) {
    await page.goto('/read/42');
    await page.locator('#bt-gear').click();
}

test('glossary distinguishes loading, failure, malformed data and confirmed empty without losing the draft', async ({ page }) => {
    let release;
    const pending = new Promise(resolve => { release = resolve; });
    let count = 0;
    await page.route('**/bt-api/glossary*', async route => {
        if (++count === 1) {
            await pending;
            return route.fulfill({ status: 503 });
        }
        return route.fulfill({ json: { entries: count === 2 ? [{ source: 'broken' }] : [] } });
    });
    try {
        await open(page);
        const source = page.locator('#bt-gloss-source');
        const status = page.locator('#bt-gloss-status');
        await expect(status).toContainText('Loading');
        await expect(page.locator('#bt-gloss-count')).toHaveText('—');
        await source.fill('draft');
        await source.evaluate(el => el.setSelectionRange(1, 3));
        release();
        await expect(status).toContainText('Could not load');
        await expect(source).toBeFocused();
        expect(await source.evaluate(el => [el.selectionStart, el.selectionEnd])).toEqual([1, 3]);
        await page.locator('#bt-gloss-retry').press('Enter');
        await expect.poll(() => count).toBe(2);
        await expect(status).toContainText('Could not load');
        await page.locator('#bt-gloss-retry').press('Space');
        await expect(status).toContainText('No glossary terms');
        await expect(page.locator('#bt-gloss-count')).toHaveText('0');
        await expect(source).toHaveValue('draft');
        await expect(source).toBeFocused();
    } finally { release(); }
});

test('glossary preserves a newer draft on save and exposes retryable save and delete errors', async ({ page }) => {
    let posts = 0;
    let deletes = 0;
    let release;
    const pending = new Promise(resolve => { release = resolve; });
    let entries = [];
    await page.route('**/bt-api/glossary*', async route => {
        if (route.request().method() === 'POST') {
            if (++posts === 1) return route.fulfill({ status: 503 });
            await pending;
            entries = [route.request().postDataJSON()];
        } else if (route.request().method() === 'DELETE') {
            if (++deletes === 1) return route.fulfill({ status: 503 });
            entries = [];
        }
        return route.fulfill({ json: { entries } });
    });
    try {
        await open(page);
        const source = page.locator('#bt-gloss-source');
        const target = page.locator('#bt-gloss-target');
        const action = page.locator('#bt-gloss-action');
        await source.fill('<b>word</b>');
        await target.fill('meaning');
        await target.press('Enter');
        await expect(action).toContainText('Could not save');
        await expect(target).toHaveValue('meaning');
        await target.press('Enter');
        await expect.poll(() => posts).toBe(2);
        await source.fill('next');
        release();
        await expect(page.locator('.bt-gloss-terms')).toHaveText('<b>word</b> → meaning');
        await expect(page.locator('.bt-gloss-terms b')).toHaveCount(0);
        await expect(source).toHaveValue('next');
        await expect(source).toBeFocused();
        const del = page.locator('.bt-gloss-del');
        await del.click();
        await expect(action).toContainText('Could not remove');
        await del.press('Enter');
        await expect(source).toBeFocused();
        await expect(page.locator('#bt-gloss-count')).toHaveText('0');
        await expect(source).toHaveValue('next');
    } finally { release(); }
});

test('glossary ignores late entries and resets draft when a different book opens', async ({ page }) => {
    let release;
    const pending = new Promise(resolve => { release = resolve; });
    await page.route('**/bt-api/glossary*', async route => {
        const book = new URL(route.request().url()).searchParams.get('book_id');
        if (book === '42') await pending;
        return route.fulfill({ json: { entries: [{ source: book, target: 'term' }] } });
    });
    try {
        await open(page);
        await page.locator('#bt-gloss-source').fill('original');
        await page.evaluate(() => {
            history.pushState({}, '', '/read/43');
            window.dispatchEvent(new Event('bt:reader-route'));
            document.querySelector('#viewer iframe').src = '/chapter/1?book=43';
        });
        await expect(page.locator('#bt-toggle')).toBeVisible();
        if (!await page.locator('#bt-menu').isVisible()) await page.locator('#bt-gear').click();
        await expect(page.locator('.bt-gloss-terms')).toContainText('43');
        await expect(page.locator('#bt-gloss-source')).toHaveValue('');
        await page.locator('#bt-gloss-target').fill('new book');
        const response = page.waitForResponse(resp => resp.url().includes('glossary?book_id=42'));
        release();
        await response;
        await expect(page.locator('.bt-gloss-terms')).toHaveText('43 → term');
        await expect(page.locator('#bt-gloss-target')).toHaveValue('new book');
    } finally { release(); }
});

test('glossary accepts the next edit while a post-save refresh stalls', async ({ page }) => {
    let release;
    const pending = new Promise(resolve => { release = resolve; });
    let requests = 0;
    const terms = [];
    await page.route('**/bt-api/glossary*', async route => {
        if (route.request().method() === 'POST') {
            terms.push(route.request().postDataJSON().source);
            return route.fulfill({ json: { ok: true } });
        }
        if (++requests === 2) await pending;
        return route.fulfill({ json: { entries: [] } });
    });
    try {
        await open(page);
        await expect(page.locator('#bt-gloss-count')).toHaveText('0');
        for (const word of ['alpha', 'beta']) {
            await page.locator('#bt-gloss-source').fill(word);
            await page.locator('#bt-gloss-target').fill('translation');
            await page.locator('#bt-gloss-target').press('Enter');
            await expect(page.locator('#bt-gloss-source')).toHaveValue('');
        }
        expect(terms).toEqual(['alpha', 'beta']);
        await expect(page.locator('#bt-gloss-count')).toHaveText('0');
    } finally { release(); }
});
