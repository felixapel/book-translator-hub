const { test, expect } = require('@playwright/test');

for (const size of [250, 1000]) {
    test('stable five-paragraph batch scans a ' + size + '-paragraph chapter once', async ({ page }) => {
        await page.addInitScript(() => {
            localStorage.setItem('bt_prefetch', '0');
            localStorage.setItem('bt_mode', 'off');
            const json = Response.prototype.json;
            Response.prototype.json = async function (...args) {
                const data = await json.apply(this, args);
                if (data.translations?.length !== 5) return data;
                // The last paragraph is far outside the viewport. Only a
                // chapter-wide visibility pass needs its fragment rectangles.
                const last = document.querySelector('#viewer iframe').contentDocument.querySelector('p:last-child');
                const rectangles = last.getClientRects.bind(last);
                let scans = 0;
                last.getClientRects = () => { scans++; return rectangles(); };
                const start = performance.now();
                setTimeout(() => {
                    delete last.getClientRects;
                    window.batchMeasurement = { scans, ms: performance.now() - start };
                }, 0);
                return data;
            };
        });
        await page.route('**/chapter/1', route => route.fulfill({
            contentType: 'text/html',
            body: '<html lang="en"><style>body{margin:0}p{margin:0;height:24px;overflow:hidden}p:nth-child(7){margin-top:1100px}</style>' +
                Array.from({ length: size }, (_, i) => '<p>Sample paragraph number ' + i + '</p>').join('') + '</html>',
        }));
        const batches = [];
        await page.route('**/bt-api/translate/batch', route => {
            const { paragraphs } = route.request().postDataJSON();
            batches.push(paragraphs.length);
            return route.fulfill({ json: { translations: paragraphs.map(text => 'Translated ' + text) } });
        });
        await page.goto('/read/42');
        await page.locator('#bt-toggle').click();
        await expect(page.frameLocator('#viewer iframe').locator('.bt-translation')).toHaveCount(6);
        await page.waitForFunction(() => window.batchMeasurement !== undefined);
        const result = await page.evaluate(() => window.batchMeasurement);
        console.log({ size, batches, ...result });
        expect(batches).toEqual([1, 5]);
        expect(result.scans).toBe(1);
    });
}
