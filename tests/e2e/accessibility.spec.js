const { test, expect } = require('@playwright/test');
const { configureKavita } = require('./reader-profile');

// Resolve the two pixels (glyph/background) through ancestor backgrounds
// and group opacity before applying the WCAG relative luminance formula.
function contrast(element, pseudo) {
    const rgba = color => color.match(/[\d.]+/g).map(Number);
    const composite = (fg, bg) => {
        const a = fg[3] ?? 1;
        const b = (bg[3] ?? 1) * (1 - a);
        return [...bg.slice(0, 3).map((v, i) => (fg[i] * a + v * b) / (a + b || 1)), a + b];
    };
    const luminance = rgb => rgb.slice(0, 3).reduce((sum, channel, i) => {
        const v = channel / 255;
        return sum + [0.2126, 0.7152, 0.0722][i] * (v <= 0.04045 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4);
    }, 0);
    const ink = getComputedStyle(element, pseudo);
    let fg = rgba(ink.color);
    if (pseudo) fg[3] = (fg[3] ?? 1) * Number(ink.opacity);
    let bg = [0, 0, 0, 0];
    for (let node = element; node; node = node.parentElement) {
        const css = getComputedStyle(node);
        const fill = rgba(css.backgroundColor);
        fg = composite(fg, fill);
        bg = composite(bg, fill);
        fg[3] *= Number(css.opacity);
        bg[3] *= Number(css.opacity);
    }
    const levels = [fg, bg].map(c => luminance(composite(c, [255, 255, 255])));
    return (Math.max(...levels) + 0.05) / (Math.min(...levels) + 0.05);
}

async function readable(locator, pseudo) {
    await expect(locator).toBeVisible();
    expect(await locator.evaluate(contrast, pseudo), String(locator)).toBeGreaterThanOrEqual(4.5);
}

async function fits(locator) {
    expect(await locator.evaluate(el => {
        const r = el.getBoundingClientRect();
        return r.left >= 0 && r.right <= innerWidth && r.top >= 0 && r.bottom <= innerHeight &&
            el.scrollWidth <= el.clientWidth + 1;
    }), String(locator)).toBe(true);
}

test.beforeEach(async ({ page }) => {
    await page.emulateMedia({ reducedMotion: 'reduce' });
    await page.route('**/bt-api/translate/batch', route => route.fulfill({
        json: { translations: route.request().postDataJSON().paragraphs.map(text => 'Sample ' + text) },
    }));
});

for (const zoom of [1, 2]) {
    test('toolbar, settings and keyboard focus at 320 CSS pixels and zoom ' + zoom, async ({ page }) => {
        await page.setViewportSize({ width: 320 * zoom, height: 480 * zoom });
        await page.goto('/read/42');
        await page.evaluate(value => { document.documentElement.style.zoom = value; }, zoom);
        await readable(page.locator('#bt-toggle-label'));
        await page.locator('#bt-toggle').focus();
        await page.keyboard.press('Tab');
        await expect(page.locator('#bt-lang')).toBeFocused();
        await expect(page.locator('#bt-lang')).toHaveCSS('outline-style', 'solid');
        await page.locator('#bt-gear').press('Enter');
        await page.locator('#bt-style-preset').selectOption('large');
        await fits(page.locator('#bt-menu'));
        await readable(page.locator('.bt-menu-ver'));
        await readable(page.locator('#bt-gloss-source'), '::placeholder');
        await readable(page.locator('.bt-gloss-add'));
        await page.locator('#bt-gloss-target').focus();
        await page.keyboard.press('Tab');
        await expect(page.locator('.bt-gloss-add')).toHaveCSS('outline-style', 'solid');
        await page.keyboard.press('Escape');
        await expect(page.locator('#bt-gear')).toBeFocused();
        await page.locator('#bt-toggle').press('Enter');
        await expect(page.locator('#bt-bar')).toHaveAttribute('data-state', 'done');
        await fits(page.locator('#bt-bar'));
        for (const selector of ['#bt-gear', '#bt-lang', '#bt-status']) await fits(page.locator(selector));
        await expect(page.locator('#bt-bar')).toHaveCSS('transition-duration', '0s');
    });
}

for (const reader of ['CWA', 'Kavita']) {
    test(reader + ' translations, feedback and text presets respect the actual page theme', async ({ page }) => {
        if (reader === 'Kavita') await configureKavita(page);
        for (const [theme, background, color] of [
            ['light', 'white', '#181818'], ['dark', '#171717', 'white'], ['sepia', '#f4ecd8', '#402a10'],
        ]) {
            await page.goto(reader === 'CWA' ? '/read/42' : '/library/7/series/42/book/99');
            const root = reader === 'CWA' ? page.frameLocator('#viewer iframe') : page;
            await root.locator('body').evaluate((body, style) => Object.assign(body.style, style), { background, color });
            await page.locator('#bt-toggle').press('Enter');
            const text = root.locator('.bt-translation').first();
            await expect(text).toBeVisible();
            const feedback = root.locator('.bt-fb-btn').first();
            for (const preset of ['default', 'contrast', 'large']) {
                await page.locator('#bt-gear').click();
                await page.locator('#bt-style-preset').selectOption(preset);
                await page.keyboard.press('Escape');
                await readable(text);
                await readable(feedback);
                expect(await text.evaluate(el => getComputedStyle(el).animationName), theme).toBe('none');
                if (preset === 'large') {
                    expect(await text.evaluate(el => parseFloat(getComputedStyle(el).lineHeight) /
                        parseFloat(getComputedStyle(el).fontSize))).toBeGreaterThanOrEqual(1.79);
                }
            }
            await feedback.focus();
            await page.keyboard.press('Tab');
            await expect(root.locator('.bt-fb-btn').nth(1)).toHaveCSS('outline-style', 'solid');
            await page.evaluate(() => localStorage.clear());
        }
    });
}
