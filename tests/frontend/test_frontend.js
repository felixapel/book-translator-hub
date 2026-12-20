const fs = require('fs');
const assert = require('assert');
const path = require('path');
const jsdom = require("jsdom");
const { JSDOM, requestInterceptor } = jsdom;

const root = path.resolve(__dirname, '../..');
const code = fs.readFileSync(path.join(root, 'static/translator.js'), 'utf-8');
const loaderCode = fs.readFileSync(path.join(root, 'static/loader.js'), 'utf-8');

assert(!/getItem\(['"]bt_token['"]\)/.test(loaderCode),
    'The proxy loader must never recover a JavaScript-readable API token from localStorage');
assert(/fetch\(['"]\/bt-config\.json['"]/.test(loaderCode)
        && /cache:\s*['"]no-store['"]/.test(loaderCode),
    'The proxy loader must fetch its non-cacheable server-owned auth contract');
assert(/authMode:\s*managed\.authMode/.test(loaderCode)
        && /credentials:\s*managed\.credentials/.test(loaderCode)
        && /apiToken:\s*''/.test(loaderCode)
        && !/authMode:\s*existing\.authMode/.test(loaderCode),
    'Managed authentication settings must not be overridden by page JavaScript');
assert(!/\.refreshToken\b/.test(loaderCode),
    'The Kavita bootstrap must never access the native refresh token');
assert(/AUTH_MODE\s*===\s*'token'\s*&&\s*cfg\.apiToken/.test(code),
    'The browser must send X-BT-Token only in explicit token mode');
assert(/AUTH_MODE\s*===\s*'forwarded'[\s\S]{0,80}?['"]include['"]/.test(code),
    'Forwarded mode must present the browser cookie to the identity edge');
assert(/id="bt-source-lang"/.test(code)
        && /bookPrefRemember\(['"]bt_source_lang['"]/.test(code)
        && /function storageGet\(key\)[\s\S]{0,80}?try/.test(code)
        && /function storageSet\(key, value\)[\s\S]{0,80}?try/.test(code)
        && /source_lang:\s*SOURCE_LANG/.test(code),
    'The reader must expose and persist a bounded source-language selector');
assert(/const FIRST_VISIBLE_CHUNK = 1;/.test(code)
        && /const VISIBLE_CHUNK = boundedInteger\(cfg\.batchSize, 1, 50, 5\);/.test(code)
        && /const PREFETCH_CHUNK = VISIBLE_CHUNK;/.test(code)
        && /const PREFETCH_GAP_MS = boundedInteger\(cfg\.prefetchGapMs, 0, 10000, 0\);/.test(code),
    'The queue must optimize first-paint latency while bounding later batches');
assert(!/BT_CLIENT_MIN_REQUEST_GAP_MS/.test(code),
    'Successful requests must not pay an unconditional client-side delay');
assert(/paragraphTextCache = new WeakMap\(\)/.test(code)
        && /paragraphTextCache\.get\(el\)/.test(code),
    'Paragraph extraction must be cached within one DOM generation');
assert(/status\.onkeydown/.test(code)
        && /event\.key === 'Enter' \|\| event\.key === ' '/.test(code)
        && /status\.setAttribute\('tabindex', '0'\)/.test(code),
    'The visible retry control must be keyboard operable');
assert(/window\.requestAnimationFrame\(\(\) => target\.focus\(\)\)/.test(code)
        && /gear\.focus\(\)/.test(code),
    'The settings dialog must move and restore keyboard focus');

// Locale parity: the English base is merged under every locale, so a key
// missing from a locale silently renders English and a key missing from
// the base is untested rot. Every locale's key set must exactly equal the
// base's, in both directions, against the real dictionary source.
{
    const dictionaryStart = code.indexOf('const strings = {');
    const dictionaryEnd = code.indexOf('// English is the base', dictionaryStart);
    assert(dictionaryStart !== -1 && dictionaryEnd !== -1,
        'translator.js must keep the locale dictionary followed by its merge comment');
    const strings = eval('(' + code.slice(code.indexOf('{', dictionaryStart),
        code.lastIndexOf('}', dictionaryEnd) + 1) + ')');
    const base = Object.keys(strings.en).sort();
    for (const locale of ['es', 'fr', 'de', 'pt']) {
        const keys = Object.keys(strings[locale] || {});
        const missing = base.filter(key => !keys.includes(key));
        const extra = keys.filter(key => !base.includes(key));
        assert(missing.length === 0,
            `locale ${locale} is missing English base keys: ${missing.join(', ')}`);
        assert(extra.length === 0,
            `locale ${locale} defines keys the English base lacks: ${extra.join(', ')}`);
    }
    for (const key of ['autoDetect', 'autoGroup', 'exportTitleFallback']) {
        assert(base.includes(key), `the English base must define ${key}`);
    }
    for (const dead of ['retrying', 'restoring', 'langLabel', 'fbThanks']) {
        assert(!base.includes(dead), `the unused dictionary key ${dead} must stay removed`);
    }
    assert(!/\(t\.autoDetect \|\|/.test(code),
        'the source picker must take the auto-detect label from the dictionary');
    assert(!/label="Auto"/.test(code),
        'the source picker auto group label must not be hardcoded English');
    assert(/label="\$\{t\.autoGroup\}"/.test(code),
        'the source picker auto group label must come from the dictionary');
    assert(!/\|\| 'Translated chapter'/.test(code),
        'the EPUB export title fallback must not be hardcoded English');
    // A bare positive regex could be satisfied by a comment. Slice the real
    // line, strip any // comment first, and require the export request's
    // title property shape — only executable code can satisfy that.
    {
        const fallbackLines = code.split('\n')
            .map(line => line.replace(/\/\/.*$/, ''))
            .filter(line => line.includes('t.exportTitleFallback'));
        assert(fallbackLines.length === 1,
            'the EPUB export title fallback must appear exactly once in code');
        assert(/^\s*title:\s*\(document\.title \|\| t\.exportTitleFallback\)/
            .test(fallbackLines[0]),
            'the EPUB export title fallback must be the export request\'s title property');
    }
}

let fetchCalls = [];
let fetchResponses = [];
let activeFetches = 0;
let maxActiveFetches = 0;

global.fetch = async (url, options) => {
    if (String(url).endsWith('/provider-policy')) {
        return {
            ok: true,
            status: 200,
            json: async () => ({ primary: 'local', fallback: 'remote', generation: '0123456789abcdef0123456789abcdef' }),
            headers: { get: () => null }
        };
    }
    activeFetches++;
    if (activeFetches > maxActiveFetches) {
        maxActiveFetches = activeFetches;
    }
    fetchCalls.push({url, options, time: Date.now()});
    
    // Simulate network delay
    await new Promise(r => setTimeout(r, 50));
    
    const nextResp = fetchResponses.shift();
    activeFetches--;
    
    if (nextResp instanceof Error) throw nextResp;
    if (typeof nextResp === 'function') return nextResp();
    
    return {
        ok: nextResp ? nextResp.status < 400 : false,
        status: nextResp ? nextResp.status : 500,
        json: async () => nextResp.body,
        headers: { get: (k) => nextResp.headers?.[k] }
    };
};

const dom = new JSDOM(`
<!DOCTYPE html>
<html>
<body>
    <div id="viewer">
        <iframe></iframe>
    </div>
</body>
</html>
`, {
    url: "http://localhost/",
    runScripts: "dangerously"
});

const iframeDoc = dom.window.document.querySelector("iframe").contentDocument;
iframeDoc.documentElement.lang = 'en';
// The paragraphs live inside a <section class="chapter"> wrapper — the shape
// Calibre-converted epubs actually ship. The wrapper matches the
// [class*="chapter"] candidate selector; a regression here means the whole
// chapter gets translated as ONE mega-block (seen in production, v2.1.1).
// The fetch-order assertions below double as the regression test: with the
// wrapper bug, the first fetched "paragraph" would be the concatenated text.
iframeDoc.body.innerHTML = `
  <section class="chapter">
    <p class="calibre1">visible 1</p>
    <p class="calibre1">visible 2</p>
    <p class="calibre1">prefetch 1</p>
    <p class="calibre1">prefetch 2</p>
    <p class="calibre1">prefetch 3</p>
    <p class="calibre1">prefetch 4</p>
  </section>
`;

iframeDoc.querySelectorAll('p').forEach((p, idx) => {
    p.getBoundingClientRect = () => ({
        width: 100, height: 20,
        left: 0, top: idx < 2 ? 0 : 1000 // First two are visible
    });
});
iframeDoc.querySelector('section').getBoundingClientRect = () => ({
    width: 100, height: 2000, left: 0, top: 0 // wrapper is "visible" too — worst case
});
dom.window.innerWidth = 800;
dom.window.innerHeight = 600;
dom.window.localStorage.setItem('bt_mode', 'translated');
dom.window.localStorage.setItem('bt_prefetch', '1');
dom.window.localStorage.setItem('bt_lang', 'English');

dom.window.requestAnimationFrame = (cb) => setTimeout(cb, 16);
dom.window.fetch = global.fetch;

const scriptEl = dom.window.document.createElement("script");
scriptEl.textContent = code;
dom.window.document.body.appendChild(scriptEl);

async function wait(ms) {
    return new Promise(r => setTimeout(r, ms));
}

async function activateReader(win, mode = 'bilingual') {
    const deadline = Date.now() + 2000;
    let bar = win.document.getElementById('bt-bar');
    while (!bar && Date.now() < deadline) {
        await wait(10);
        bar = win.document.getElementById('bt-bar');
    }
    assert(bar, 'The reader toolbar must be ready before manual activation');
    const toggle = win.document.getElementById('bt-toggle');
    for (let attempt = 0; bar.dataset.mode !== mode && attempt < 3; attempt++) {
        toggle.click();
    }
    assert.strictEqual(bar.dataset.mode, mode, `Could not activate ${mode} mode`);
}

async function captureAuthTransport(config, enableCloudFallback = false) {
    const authDom = new JSDOM(`
<!DOCTYPE html><html><body><div id="viewer"><iframe></iframe></div></body></html>
`, { url: 'http://reader.example.test/read/1', runScripts: 'dangerously' });
    authDom.window.BOOK_TRANSLATOR = Object.assign({ apiUrl: '/bt-api' }, config);
    authDom.window.localStorage.setItem(
        'bt_mode', enableCloudFallback ? 'off' : 'translated');
    authDom.window.localStorage.setItem('bt_prefetch', '0');
    authDom.window.localStorage.setItem('bt_lang', 'Spanish');
    authDom.window.requestAnimationFrame = (cb) => setTimeout(cb, 0);

    const authDoc = authDom.window.document.querySelector('iframe').contentDocument;
    authDoc.documentElement.lang = 'en';
    authDoc.body.innerHTML = '<p>credential transport probe</p>';
    authDoc.querySelector('p').getBoundingClientRect = () => ({
        width: 100, height: 20, left: 0, top: 0
    });

    let captured = null;
    authDom.window.fetch = async (url, options) => {
        if (String(url).endsWith('/provider-policy')) {
            return {
                ok: true,
                status: 200,
                json: async () => ({ primary: 'local', fallback: 'remote', generation: '0123456789abcdef0123456789abcdef' }),
                headers: { get: () => null }
            };
        }
        captured = captured || { url, options };
        const count = JSON.parse(options.body).paragraphs.length;
        return {
            ok: true,
            status: 200,
            json: async () => ({ translations: Array(count).fill('translated') }),
            headers: { get: () => null }
        };
    };

    const authScript = authDom.window.document.createElement('script');
    authScript.textContent = code;
    authDom.window.document.body.appendChild(authScript);
    if (enableCloudFallback) {
        const controlDeadline = Date.now() + 2000;
        while (
            !authDom.window.document.querySelector('[data-action="cloud-fallback"]')
            && Date.now() < controlDeadline
        ) await wait(20);
        const toggle = authDom.window.document.querySelector(
            '[data-action="cloud-fallback"]');
        assert(toggle, 'Cloud fallback must have an explicit reader control');
        toggle.click();
        authDom.window.document.getElementById('bt-toggle').click();
    } else {
        await activateReader(authDom.window);
    }
    const deadline = Date.now() + 2000;
    while (!captured && Date.now() < deadline) await wait(20);
    assert(captured, `Expected a request for auth mode ${config.authMode}`);
    // Let the successful response finish rendering before closing jsdom;
    // otherwise an intentionally detached Window can race the queue's final
    // cache paint and obscure the transport assertion below.
    await wait(30);
    authDom.window.close();
    return captured.options;
}

async function assertProviderPolicyControls() {
    const cases = [
        {
            policy: { primary: 'remote', fallback: 'local', generation: '0123456789abcdef0123456789abcdef' },
            control: false,
            markers: ['cloud-active']
        },
        {
            policy: { primary: 'local', fallback: 'remote', generation: '0123456789abcdef0123456789abcdef' },
            control: true,
            markers: ['remote-fallback']
        },
        {
            policy: { primary: 'remote', fallback: 'remote', generation: '0123456789abcdef0123456789abcdef' },
            control: true,
            markers: ['cloud-active', 'remote-secondary']
        },
        {
            policy: { primary: 'local', fallback: 'local', generation: '0123456789abcdef0123456789abcdef' },
            control: false,
            markers: []
        },
        {
            policy: { primary: 'local', fallback: null, generation: '0123456789abcdef0123456789abcdef' },
            control: false,
            markers: []
        }
    ];
    for (const scenario of cases) {
        const policyDom = new JSDOM(
            '<!DOCTYPE html><html><body><div id="viewer"><iframe></iframe></div></body></html>',
            { url: 'http://reader.example.test/read/1', runScripts: 'dangerously' }
        );
        policyDom.window.BOOK_TRANSLATOR = { apiUrl: '/bt-api', authMode: 'cwa_session' };
        policyDom.window.localStorage.setItem('bt_mode', 'off');
        policyDom.window.fetch = async (url) => {
            assert(String(url).endsWith('/provider-policy'));
            return {
                ok: true,
                status: 200,
                json: async () => scenario.policy,
                headers: { get: () => null }
            };
        };
        const policyScript = policyDom.window.document.createElement('script');
        policyScript.textContent = code;
        policyDom.window.document.body.appendChild(policyScript);
        const deadline = Date.now() + 2000;
        while (!policyDom.window.document.querySelector('#bt-menu')
                && Date.now() < deadline) await wait(10);
        await wait(20);
        const control = policyDom.window.document.querySelector(
            '[data-action="cloud-fallback"]');
        assert.strictEqual(Boolean(control), scenario.control,
            `Unexpected remote fallback control for ${JSON.stringify(scenario.policy)}`);
        const markers = Array.from(policyDom.window.document.querySelectorAll(
            '[data-provider-policy]')).map(element => element.dataset.providerPolicy);
        assert.deepStrictEqual(markers, scenario.markers,
            `Unexpected privacy marker for ${JSON.stringify(scenario.policy)}`);
        policyDom.window.close();
    }
}

async function renderPositionMenu(language, storedPosition) {
    const dom = new JSDOM(
        '<!DOCTYPE html><html><body><div id="viewer"><iframe></iframe></div></body></html>',
        { url: 'http://reader.example.test/read/1', runScripts: 'dangerously' }
    );
    Object.defineProperty(dom.window.navigator, 'language', { value: language });
    dom.window.BOOK_TRANSLATOR = { apiUrl: '/bt-api', authMode: 'cwa_session' };
    dom.window.localStorage.setItem('bt_mode', 'off');
    if (storedPosition) dom.window.localStorage.setItem('bt_pos', storedPosition);
    dom.window.fetch = async () => ({
        ok: true,
        status: 200,
        json: async () => ({ primary: 'local', fallback: null, generation: '0123456789abcdef0123456789abcdef' }),
        headers: { get: () => null }
    });
    const script = dom.window.document.createElement('script');
    script.textContent = code;
    dom.window.document.body.appendChild(script);
    const deadline = Date.now() + 2000;
    while (!dom.window.document.querySelector('#bt-menu') && Date.now() < deadline) await wait(10);
    await wait(20);
    const menu = dom.window.document.querySelector('#bt-menu');
    const result = {
        move: menu.querySelector('[data-action="toggle-pos"]').textContent.trim(),
        position: Array.from(menu.querySelectorAll('.bt-menu-row'))
            .find(row => row.querySelector('.bt-menu-val')
                && row.textContent.startsWith(language.startsWith('es') ? 'Posición' : 'Position'))
            .querySelector('.bt-menu-val').textContent.trim()
    };
    dom.window.close();
    return result;
}

async function assertPositionControlsFollowTheInterfaceLanguage() {
    const english = await renderPositionMenu('en-US');
    assert.strictEqual(english.move, '↕ Move to top');
    assert.strictEqual(english.position, 'Bottom');
    const englishCustom = await renderPositionMenu('en-US', JSON.stringify({ x: 40, y: 60 }));
    assert.strictEqual(englishCustom.position, 'Free (dragged)');
    assert.strictEqual(englishCustom.move, '↕ Move to top');
    const englishTop = await renderPositionMenu('en-US', 'top');
    assert.strictEqual(englishTop.move, '↕ Move to bottom');
    const spanish = await renderPositionMenu('es-ES');
    assert.strictEqual(spanish.move, '↕ Mover arriba');
    const spanishCustom = await renderPositionMenu('es-ES', JSON.stringify({ x: 40, y: 60 }));
    assert.strictEqual(spanishCustom.position, 'Libre (arrastrada)');
}

async function assertSourcePickerFollowsTheInterfaceLanguage() {
    const dom = new JSDOM(
        '<!DOCTYPE html><html><body><div id="viewer"><iframe></iframe></div></body></html>',
        { url: 'http://reader.example.test/read/1', runScripts: 'dangerously' }
    );
    Object.defineProperty(dom.window.navigator, 'language', { value: 'es-ES' });
    dom.window.BOOK_TRANSLATOR = { apiUrl: '/bt-api', authMode: 'cwa_session' };
    dom.window.localStorage.setItem('bt_mode', 'off');
    dom.window.fetch = async () => ({
        ok: true,
        status: 200,
        json: async () => ({ primary: 'local', fallback: null, generation: '0123456789abcdef0123456789abcdef' }),
        headers: { get: () => null }
    });
    const script = dom.window.document.createElement('script');
    script.textContent = code;
    dom.window.document.body.appendChild(script);
    const deadline = Date.now() + 2000;
    while (!dom.window.document.querySelector('#bt-source-lang') && Date.now() < deadline) await wait(10);
    await wait(20);
    const select = dom.window.document.querySelector('#bt-source-lang');
    assert(select, 'the settings menu must render the source-language picker');
    const autoOption = select.querySelector('option[value="Auto"]');
    const autoGroup = select.querySelector('optgroup');
    assert(autoOption && autoOption.textContent.trim() === 'Auto (detectar)',
        `the Spanish UI must label auto-detection from the dictionary (got ${autoOption && autoOption.textContent.trim()})`);
    assert(autoGroup && autoGroup.label === 'Automático',
        `the auto group label must come from the dictionary (got ${autoGroup && autoGroup.label})`);
    dom.window.close();
}

async function assertPrefetchDefaultsOff() {
    async function prefetchSwitchState(stored) {
        const dom = new JSDOM(
            '<!DOCTYPE html><html><body><div id="viewer"><iframe></iframe></div></body></html>',
            { url: 'http://reader.example.test/read/1', runScripts: 'dangerously' }
        );
        dom.window.BOOK_TRANSLATOR = { apiUrl: '/bt-api', authMode: 'cwa_session' };
        dom.window.localStorage.setItem('bt_mode', 'off');
        if (stored !== null) dom.window.localStorage.setItem('bt_prefetch', stored);
        dom.window.fetch = async () => ({
            ok: true,
            status: 200,
            json: async () => ({ primary: 'local', fallback: null, generation: '0123456789abcdef0123456789abcdef' }),
            headers: { get: () => null }
        });
        const script = dom.window.document.createElement('script');
        script.textContent = code;
        dom.window.document.body.appendChild(script);
        const deadline = Date.now() + 2000;
        while (!dom.window.document.querySelector('#bt-menu') && Date.now() < deadline) await wait(10);
        await wait(20);
        const toggle = dom.window.document.querySelector('[data-action="prefetch"]');
        assert(toggle, 'the settings menu must render the prefetch switch');
        const state = toggle.getAttribute('aria-checked');
        dom.window.close();
        return state;
    }
    assert.strictEqual(await prefetchSwitchState(null), 'false',
        'Background prefetch must default off when bt_prefetch is absent');
    assert.strictEqual(await prefetchSwitchState('1'), 'true',
        'Background prefetch must enable only on explicit opt-in');
    assert.strictEqual(await prefetchSwitchState('0'), 'false',
        'Background prefetch must stay off unless bt_prefetch is exactly 1');
}

async function assertStalePolicyIsRefetchedWithoutTranslationReplay() {
    const staleDom = new JSDOM(
        '<!DOCTYPE html><html><body><div id="viewer"><iframe></iframe></div></body></html>',
        { url: 'http://reader.example.test/read/1', runScripts: 'dangerously' }
    );
    staleDom.window.BOOK_TRANSLATOR = {
        apiUrl: '/bt-api',
        authMode: 'cwa_session',
    };
    staleDom.window.localStorage.setItem('bt_mode', 'translated');
    staleDom.window.localStorage.setItem('bt_prefetch', '0');
    staleDom.window.localStorage.setItem('bt_lang', 'Spanish');
    staleDom.window.requestAnimationFrame = cb => setTimeout(cb, 0);
    staleDom.window.document.querySelector('iframe').contentDocument.documentElement.lang = 'en';
    const paragraph = staleDom.window.document.querySelector('iframe')
        .contentDocument.body.appendChild(
            staleDom.window.document.querySelector('iframe')
                .contentDocument.createElement('p')
        );
    paragraph.textContent = 'policy generation probe';
    paragraph.getBoundingClientRect = () => ({
        width: 100, height: 20, left: 0, top: 0
    });

    let policyCalls = 0;
    let translationCalls = 0;
    let submittedPolicy = null;
    staleDom.window.fetch = async (url, options) => {
        if (String(url).endsWith('/provider-policy')) {
            policyCalls++;
            return {
                ok: true,
                status: 200,
                json: async () => policyCalls === 1
                    ? { primary: 'local', fallback: null, generation: 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa' }
                    : { primary: 'remote', fallback: 'local', generation: 'bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb' },
                headers: { get: () => null },
            };
        }
        translationCalls++;
        submittedPolicy = JSON.parse(options.body).provider_policy;
        return {
            ok: false,
            status: 409,
            json: async () => ({ error: 'provider_policy_changed' }),
            headers: { get: () => null },
        };
    };

    const script = staleDom.window.document.createElement('script');
    script.textContent = code;
    staleDom.window.document.body.appendChild(script);
    await activateReader(staleDom.window);
    const deadline = Date.now() + 2000;
    while ((policyCalls < 2 || translationCalls < 1)
            && Date.now() < deadline) await wait(20);
    await wait(40);

    assert.strictEqual(translationCalls, 1,
        'A policy-generation 409 must not replay book text automatically');
    assert.deepStrictEqual(submittedPolicy, {
        primary: 'local',
        fallback: null,
        generation: 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa',
    });
    assert(staleDom.window.document.querySelector(
        '[data-provider-policy="cloud-active"]'),
    'A stale reader must refetch and render the new remote-primary warning');
    const approval = staleDom.window.document.querySelector('[data-action="approve-remote"]');
    assert(approval, 'A change to a remote primary needs a new, explicit decision');
    staleDom.window.document.querySelector('#bt-status').click();
    await wait(60);
    assert.strictEqual(translationCalls, 1, 'Retry cannot consent to a changed remote primary');
    approval.click();
    const until = Date.now() + 2000;
    while (translationCalls < 2 && Date.now() < until) await wait(20);
    assert.strictEqual(translationCalls, 2, 'The changed primary can run after explicit approval');
    staleDom.window.close();
}

async function assertAmbiguous429IsTerminal() {
    const retryDom = new JSDOM(
        '<!DOCTYPE html><html><body><div id="viewer"><iframe></iframe></div></body></html>',
        { url: 'http://reader.example.test/read/1', runScripts: 'dangerously' }
    );
    retryDom.window.BOOK_TRANSLATOR = {
        apiUrl: '/bt-api', authMode: 'cwa_session'
    };
    retryDom.window.localStorage.setItem('bt_mode', 'translated');
    retryDom.window.localStorage.setItem('bt_prefetch', '0');
    retryDom.window.localStorage.setItem('bt_lang', 'Spanish');
    retryDom.window.requestAnimationFrame = cb => setTimeout(cb, 0);
    retryDom.window.document.querySelector('iframe').contentDocument.documentElement.lang = 'en';
    const paragraph = retryDom.window.document.querySelector('iframe')
        .contentDocument.body.appendChild(
            retryDom.window.document.querySelector('iframe')
                .contentDocument.createElement('p')
        );
    paragraph.textContent = 'ambiguous 429 probe';
    paragraph.getBoundingClientRect = () => ({
        width: 100, height: 20, left: 0, top: 0
    });

    let translationCalls = 0;
    retryDom.window.fetch = async (url) => {
        if (String(url).endsWith('/provider-policy')) {
            return {
                ok: true, status: 200,
                json: async () => ({
                    primary: 'local', fallback: null,
                    generation: '0123456789abcdef0123456789abcdef'
                }),
                headers: { get: () => null },
            };
        }
        translationCalls++;
        return {
            ok: false,
            status: 429,
            json: async () => ({
                error: 'rate_limited', retry_after: 1,
                scope: 'unknown'
            }),
            headers: { get: () => '1' },
        };
    };

    const script = retryDom.window.document.createElement('script');
    script.textContent = code;
    retryDom.window.document.body.appendChild(script);
    await activateReader(retryDom.window);
    await wait(1300);

    assert.strictEqual(translationCalls, 1,
        'A 429 without retry_safe must never replay possibly-admitted book text');
    assert.strictEqual(
        retryDom.window.document.getElementById('bt-bar').dataset.state,
        'error',
        'An ambiguous 429 must become an actionable terminal failure'
    );
    retryDom.window.close();
}

async function assertConfiguredBatchSizeIsUsed() {
    const batchDom = new JSDOM(
        '<!DOCTYPE html><html><body><div id="viewer"><iframe></iframe></div></body></html>',
        { url: 'http://reader.example.test/read/1', runScripts: 'dangerously' }
    );
    batchDom.window.BOOK_TRANSLATOR = {
        apiUrl: '/bt-api', authMode: 'cwa_session', batchSize: 3
    };
    batchDom.window.localStorage.setItem('bt_mode', 'translated');
    batchDom.window.localStorage.setItem('bt_prefetch', '0');
    batchDom.window.localStorage.setItem('bt_lang', 'Spanish');
    batchDom.window.requestAnimationFrame = cb => setTimeout(cb, 0);
    const document = batchDom.window.document.querySelector('iframe').contentDocument;
    document.documentElement.lang = 'en';
    document.body.innerHTML = '<p>one</p><p>two</p><p>three</p><p>four</p><p>five</p>';
    document.querySelectorAll('p').forEach(paragraph => {
        paragraph.getBoundingClientRect = () => ({
            width: 100, height: 20, left: 0, top: 0
        });
    });
    const batchLengths = [];
    batchDom.window.fetch = async (url, options) => {
        if (String(url).endsWith('/provider-policy')) {
            return {
                ok: true, status: 200,
                json: async () => ({
                    primary: 'local', fallback: null,
                    generation: '0123456789abcdef0123456789abcdef'
                }),
                headers: { get: () => null },
            };
        }
        const payload = JSON.parse(options.body);
        batchLengths.push(payload.paragraphs.length);
        return {
            ok: true, status: 200,
            json: async () => ({
                translations: payload.paragraphs.map(text => `ES: ${text}`)
            }),
            headers: { get: () => null },
        };
    };
    const script = batchDom.window.document.createElement('script');
    script.textContent = code;
    batchDom.window.document.body.appendChild(script);
    await activateReader(batchDom.window);
    const deadline = Date.now() + 2000;
    while (batchLengths.reduce((sum, count) => sum + count, 0) < 5
            && Date.now() < deadline) await wait(20);

    assert.deepStrictEqual(batchLengths, [1, 3, 1],
        'Managed batchSize must preserve first paint and enlarge later batches');
    batchDom.window.close();
}

async function assertSafe429RetryBoundSurvivesRediscovery() {
    const retryDom = new JSDOM(
        '<!DOCTYPE html><html><body><div id="viewer"><iframe></iframe></div></body></html>',
        { url: 'http://reader.example.test/read/1', runScripts: 'dangerously' }
    );
    retryDom.window.BOOK_TRANSLATOR = {
        apiUrl: '/bt-api', authMode: 'cwa_session'
    };
    retryDom.window.localStorage.setItem('bt_mode', 'translated');
    retryDom.window.localStorage.setItem('bt_prefetch', '0');
    retryDom.window.localStorage.setItem('bt_lang', 'Spanish');
    retryDom.window.requestAnimationFrame = cb => setTimeout(cb, 0);
    const document = retryDom.window.document.querySelector('iframe').contentDocument;
    document.documentElement.lang = 'en';
    document.body.innerHTML = '<p>stable rate-limit paragraph</p>';
    document.querySelector('p').getBoundingClientRect = () => ({
        width: 100, height: 20, left: 0, top: 0
    });
    let translationCalls = 0;
    retryDom.window.fetch = async url => {
        if (String(url).endsWith('/provider-policy')) {
            return {
                ok: true, status: 200,
                json: async () => ({
                    primary: 'local', fallback: null,
                    generation: '0123456789abcdef0123456789abcdef'
                }),
                headers: { get: () => null },
            };
        }
        translationCalls++;
        return {
            ok: false, status: 429,
            json: async () => ({
                error: 'rate_limited', retry_after: 1,
                retry_safe: true, scope: 'api_admission'
            }),
            headers: { get: () => '1' },
        };
    };
    const script = retryDom.window.document.createElement('script');
    script.textContent = code;
    retryDom.window.document.body.appendChild(script);
    await activateReader(retryDom.window);

    // Rediscover the same paragraph during each admission wait. Queue objects
    // are transient; the retry budget must remain stable for this generation.
    [300, 1300, 2300].forEach(delay => setTimeout(() => {
        const marker = document.createElement('div');
        document.body.appendChild(marker);
    }, delay));
    await wait(3400);

    assert.strictEqual(translationCalls, 3,
        'Rediscovery must not reset the three-response safe 429 bound');
    assert.strictEqual(
        retryDom.window.document.getElementById('bt-bar').dataset.state,
        'error',
        'Exhausting safe admission retries must become an actionable failure'
    );
    retryDom.window.close();
}

async function assertVisibleWorkInterruptsPrefetchDelay() {
    const pacingDom = new JSDOM(
        '<!DOCTYPE html><html><body><div id="viewer"><iframe></iframe></div></body></html>',
        { url: 'http://reader.example.test/read/1', runScripts: 'dangerously' }
    );
    pacingDom.window.BOOK_TRANSLATOR = {
        apiUrl: '/bt-api', authMode: 'cwa_session',
        batchSize: 1, prefetchGapMs: 1000
    };
    pacingDom.window.localStorage.setItem('bt_mode', 'translated');
    pacingDom.window.localStorage.setItem('bt_prefetch', '1');
    pacingDom.window.localStorage.setItem('bt_lang', 'Spanish');
    pacingDom.window.requestAnimationFrame = cb => setTimeout(cb, 0);
    const document = pacingDom.window.document.querySelector('iframe').contentDocument;
    document.documentElement.lang = 'en';
    document.body.innerHTML = '<p id="first">first visible</p><p id="background">background</p>';
    document.getElementById('first').getBoundingClientRect = () => ({
        width: 100, height: 20, left: 0, top: 0
    });
    document.getElementById('background').getBoundingClientRect = () => ({
        width: 100, height: 20, left: 0, top: 1000
    });
    let renderedHook = null;
    pacingDom.window.reader = {
        rendition: { on: (name, callback) => {
            if (name === 'rendered') renderedHook = callback;
        } }
    };
    const calls = [];
    pacingDom.window.fetch = async (url, options) => {
        if (String(url).endsWith('/provider-policy')) {
            return {
                ok: true, status: 200,
                json: async () => ({
                    primary: 'local', fallback: null,
                    generation: '0123456789abcdef0123456789abcdef'
                }),
                headers: { get: () => null },
            };
        }
        const payload = JSON.parse(options.body);
        calls.push({ time: Date.now(), paragraphs: payload.paragraphs });
        return {
            ok: true, status: 200,
            json: async () => ({
                translations: payload.paragraphs.map(text => `ES: ${text}`)
            }),
            headers: { get: () => null },
        };
    };
    const script = pacingDom.window.document.createElement('script');
    script.textContent = code;
    pacingDom.window.document.body.appendChild(script);
    await activateReader(pacingDom.window);
    let deadline = Date.now() + 1000;
    while ((calls.length < 1 || !renderedHook) && Date.now() < deadline) {
        await wait(10);
    }
    assert(renderedHook, 'The EPUB rendered hook must be attached');
    await wait(30); // ensure the sole pump is waiting on the background gap

    const paragraph = document.createElement('p');
    paragraph.textContent = 'new visible work';
    paragraph.getBoundingClientRect = () => ({
        width: 100, height: 20, left: 0, top: 0
    });
    document.body.appendChild(paragraph);
    const admittedAt = Date.now();
    renderedHook();
    deadline = Date.now() + 500;
    while (!calls.some(call => call.paragraphs.includes('new visible work'))
            && Date.now() < deadline) await wait(5);
    const visibleCall = calls.find(call => call.paragraphs.includes('new visible work'));

    assert(visibleCall, 'New visible work must preempt a paced background queue');
    assert(visibleCall.time - admittedAt < 150,
        'Visible work must not inherit any part of the 1000ms prefetch delay');
    pacingDom.window.close();
}

async function assertFeedbackControls() {
    // Source-level contract: per-paragraph thumbs must POST an opaque
    // paragraph key plus rating to /feedback, never raw book text.
    assert(/function attachFeedbackControls\(transEl, paraKey\)/.test(code)
        && /`?\$\{TRANSLATOR_URL\}\/feedback`?/.test(code)
        && /para_key: paraKey, rating,/.test(code),
    'Feedback must POST the opaque paragraph key plus rating to /feedback');
    assert(/\.bt-feedback/.test(code)
        && /transEl\.after\(fb\)/.test(code),
    'Feedback buttons must render as siblings so translation text stays exact');

    // Behavioral contract: bilingual translations gain a feedback sibling
    // whose vote posts the paragraph key; the translation text itself must
    // stay exactly the translated string (regression: buttons used to live
    // inside .bt-translation and polluted its textContent).
    const fbDom = new JSDOM(`<!DOCTYPE html><html><body>
      <main class="book-container">
        <div class="book-content" data-bt-book-language="en"><p id="fb-one">Feedback paragraph one.</p></div>
      </main>
    </body></html>`, {
        url: 'https://kavita.example.test/library/7/series/42/book/99',
        runScripts: 'dangerously'
    });
    fbDom.window.BOOK_TRANSLATOR = {
        apiUrl: '/bt-api',
        authMode: 'reader_session',
        credentials: 'same-origin',
        readerType: 'kavita',
        readerVersion: '0.9.0.2',
        readerContractVersion: 'kavita-0.9.0.2-epub-v1'
    };
    fbDom.window.localStorage.setItem('bt_mode', 'bilingual');
    fbDom.window.localStorage.setItem('bt_prefetch', '0');
    fbDom.window.localStorage.setItem('bt_lang', 'Spanish');
    fbDom.window.requestAnimationFrame = cb => setTimeout(cb, 0);
    const feedbackPosts = [];
    fbDom.window.fetch = async (url, options) => {
        if (String(url).endsWith('/provider-policy')) {
            return {
                ok: true,
                status: 200,
                json: async () => ({ primary: 'local', fallback: null, generation: '0123456789abcdef0123456789abcdef' }),
                headers: { get: () => null }
            };
        }
        if (String(url).endsWith('/feedback')) {
            feedbackPosts.push(JSON.parse(options.body));
            return { ok: true, status: 200, json: async () => ({}), headers: { get: () => null } };
        }
        const payload = JSON.parse(options.body);
        return {
            ok: true,
            status: 200,
            json: async () => ({
                translations: payload.paragraphs.map(text => `ES: ${text}`)
            }),
            headers: { get: () => null }
        };
    };
    const first = fbDom.window.document.getElementById('fb-one');
    first.getBoundingClientRect = () => ({
        width: 100, height: 20, left: 0, top: 0
    });
    const script = fbDom.window.document.createElement('script');
    script.textContent = code;
    fbDom.window.document.body.appendChild(script);
    await activateReader(fbDom.window);
    let deadline = Date.now() + 3000;
    while (!first.querySelector('.bt-translation')
            && Date.now() < deadline) await wait(20);
    const transEl = first.querySelector('.bt-translation');
    assert(transEl, 'Bilingual mode must render a translation node');
    assert.strictEqual(transEl.textContent, 'ES: Feedback paragraph one.',
        'Translation text must stay exactly the translated string');
    const fb = transEl.nextElementSibling;
    assert(fb && fb.classList.contains('bt-feedback'),
        'A feedback control must follow the translation node');
    const buttons = fb.querySelectorAll('.bt-fb-btn');
    assert.strictEqual(buttons.length, 2,
        'Feedback must offer exactly up and down votes');
    assert(fb.dataset.paraKey && fb.dataset.paraKey.length > 0,
        'Feedback must carry the opaque paragraph key');
    assert(!/Feedback paragraph one/.test(fb.dataset.paraKey),
        'The paragraph key must not contain raw book text');
    buttons[0].click();
    deadline = Date.now() + 2000;
    while (feedbackPosts.length === 0 && Date.now() < deadline) await wait(20);
    // The mock records the POST synchronously on fetch, but the pressed
    // state lands in the response microtask — poll for it explicitly.
    deadline = Date.now() + 2000;
    while (buttons[0].getAttribute('aria-pressed') !== 'true'
            && Date.now() < deadline) await wait(20);
    assert.strictEqual(feedbackPosts.length, 1,
        'Voting must POST one feedback record');
    assert.strictEqual(feedbackPosts[0].para_key, fb.dataset.paraKey,
        'The posted key must match the paragraph key');
    assert.strictEqual(feedbackPosts[0].rating, 1,
        'An up vote must post rating +1');
    assert.strictEqual(feedbackPosts[0].book_id, '7:42',
        'Feedback must carry the book scope');
    assert.strictEqual(buttons[0].getAttribute('aria-pressed'), 'true',
        'The voted button must expose its pressed state');
    fbDom.window.close();
}

async function assertOfflineResilience() {
    // Source-level contract. This overlay is injected into stock reader
    // pages, so it must NEVER register a Service Worker (that would claim
    // scope over the host reader origin). Offline resilience means gating
    // our own pump on online/offline events instead.
    assert(!/serviceWorker/.test(code)
        && !/navigator\.serviceWorker\.register/.test(code),
    'The overlay must never register a Service Worker on reader pages');
    assert(/let isOffline = typeof navigator !== 'undefined' && navigator\.onLine === false/.test(code)
        && /readerRouteActive && !isOffline/.test(code)
        && /addEventListener\('offline'/.test(code)
        && /addEventListener\('online'/.test(code),
    'The pump must pause on offline and resume on online');

    // Behavioral contract: boot offline -> zero translation fetches and an
    // offline status; reconnect -> the pending paragraph translates.
    const offDom = new JSDOM(`<!DOCTYPE html><html><body>
      <main class="book-container">
        <div class="book-content" data-bt-book-language="en"><p id="off-one">Offline paragraph one.</p></div>
      </main>
    </body></html>`, {
        url: 'https://kavita.example.test/library/7/series/42/book/99',
        runScripts: 'dangerously'
    });
    Object.defineProperty(offDom.window.navigator, 'onLine', {
        value: false, configurable: true
    });
    offDom.window.BOOK_TRANSLATOR = {
        apiUrl: '/bt-api',
        authMode: 'reader_session',
        credentials: 'same-origin',
        readerType: 'kavita',
        readerVersion: '0.9.0.2',
        readerContractVersion: 'kavita-0.9.0.2-epub-v1'
    };
    offDom.window.localStorage.setItem('bt_mode', 'bilingual');
    offDom.window.localStorage.setItem('bt_prefetch', '0');
    offDom.window.localStorage.setItem('bt_lang', 'Spanish');
    offDom.window.requestAnimationFrame = cb => setTimeout(cb, 0);
    let translationFetches = 0;
    offDom.window.fetch = async (url, options) => {
        if (String(url).endsWith('/provider-policy')) {
            return {
                ok: true,
                status: 200,
                json: async () => ({ primary: 'local', fallback: null, generation: '0123456789abcdef0123456789abcdef' }),
                headers: { get: () => null }
            };
        }
        translationFetches += 1;
        const payload = JSON.parse(options.body);
        return {
            ok: true,
            status: 200,
            json: async () => ({
                translations: payload.paragraphs.map(text => `ES: ${text}`)
            }),
            headers: { get: () => null }
        };
    };
    const first = offDom.window.document.getElementById('off-one');
    first.getBoundingClientRect = () => ({
        width: 100, height: 20, left: 0, top: 0
    });
    const script = offDom.window.document.createElement('script');
    script.textContent = code;
    offDom.window.document.body.appendChild(script);
    await activateReader(offDom.window);
    await wait(400);
    assert.strictEqual(translationFetches, 0,
        'No translation fetch may issue while offline');
    const statusText = offDom.window.document.getElementById('bt-status-text');
    assert(statusText && /Offline/.test(statusText.textContent),
        'The bar must show the offline state while disconnected');

    Object.defineProperty(offDom.window.navigator, 'onLine', {
        value: true, configurable: true
    });
    offDom.window.dispatchEvent(new offDom.window.Event('online'));
    let deadline = Date.now() + 3000;
    while (!first.querySelector('.bt-translation')
            && Date.now() < deadline) await wait(20);
    assert(first.querySelector('.bt-translation'),
        'The pending paragraph must translate after reconnect');
    assert.strictEqual(
        first.querySelector('.bt-translation').textContent,
        'ES: Offline paragraph one.');
    offDom.window.close();
}

async function assertLegacyReasoningCacheIsRefreshed() {
    // Fixed keys from the pre-sanitization browser cache contract at 2.4.2.
    // A release must not restore provider reasoning from that cache, while
    // literal <think> source text must still survive a fresh translation.
    const cases = [
        {
            source: 'The house is red.',
            legacyKey: '0u27ss40guueds',
            legacyTranslation: '<think>The user wants Spanish.</think>\n\nLa casa es roja.',
            translation: 'La casa es roja.'
        },
        {
            source: '<think>Remember me.</think> She closed the notebook.',
            legacyKey: '07jd59p1pbi8v3',
            legacyTranslation: '<think>Recuérdame.</think> Cerró el cuaderno.',
            translation: '<think>Recuérdame.</think> Cerró el cuaderno.'
        }
    ];
    for (const scenario of cases) {
        const cacheDom = new JSDOM(`<!DOCTYPE html><html><body>
          <main class="book-container">
            <div class="book-content" data-bt-book-language="en"><p></p></div>
          </main>
        </body></html>`, {
            url: 'https://kavita.example.test/library/7/series/42/book/99',
            runScripts: 'dangerously'
        });
        try {
            const win = cacheDom.window;
            const paragraph = win.document.querySelector('p');
            paragraph.textContent = scenario.source;
            paragraph.getBoundingClientRect = () => ({
                width: 100, height: 20, left: 0, top: 0
            });
            win.BOOK_TRANSLATOR = {
                apiUrl: '/bt-api', authMode: 'reader_session',
                credentials: 'same-origin', readerType: 'kavita',
                readerVersion: '0.9.0.2',
                readerContractVersion: 'kavita-0.9.0.2-epub-v1',
                persistCache: true
            };
            win.localStorage.setItem('bt_lang', 'Spanish');
            win.localStorage.setItem('bt_prefetch', '0');
            win.localStorage.setItem('bt_cache_v3_Spanish', JSON.stringify({
                [scenario.legacyKey]: scenario.legacyTranslation
            }));
            win.localStorage.setItem('bt_cache_v4_Spanish', JSON.stringify({
                [scenario.legacyKey]: scenario.legacyTranslation
            }));
            win.localStorage.setItem('bt_cache_v5_Spanish', JSON.stringify({
                [scenario.legacyKey]: 'Incomplete provider output'
            }));
            win.requestAnimationFrame = cb => setTimeout(cb, 0);
            let translationRequests = 0;
            win.fetch = async url => {
                const policy = String(url).endsWith('/provider-policy');
                if (!policy) {
                    assert(String(url).endsWith('/translate/batch'));
                    translationRequests += 1;
                }
                return {
                    ok: true, status: 200,
                    json: async () => policy
                        ? { primary: 'local', fallback: null, generation: '0123456789abcdef0123456789abcdef' }
                        : { translations: [scenario.translation] },
                    headers: { get: () => null }
                };
            };
            const script = win.document.createElement('script');
            script.textContent = code;
            win.document.body.appendChild(script);
            await activateReader(win);
            const deadline = Date.now() + 3000;
            while (!paragraph.querySelector('.bt-translation')
                    && Date.now() < deadline) await wait(10);
            assert.strictEqual(translationRequests, 1,
                'Pre-sanitization persisted rows must be refreshed through the backend');
            assert.strictEqual(paragraph.querySelector('.bt-translation')?.textContent,
                scenario.translation, 'Only the fresh translation may be rendered');
            assert.strictEqual(win.localStorage.getItem('bt_cache_v3_Spanish'), null,
                'Pre-sanitization text must not remain available for EPUB export');
            assert.strictEqual(win.localStorage.getItem('bt_cache_v4_Spanish'), null,
                'Legacy entries without a book invalidation namespace must be refreshed');
            win.dispatchEvent(new win.Event('pagehide'));
            assert.strictEqual(win.localStorage.getItem('bt_cache_v5_Spanish'), null,
                'Older persisted provider results must be refreshed');
            const saved = JSON.parse(win.localStorage.getItem('bt_cache_v6_Spanish'));
            assert.deepStrictEqual(Object.values(saved), [scenario.translation],
                'Opt-in persistence must retain fresh translations including literal tags');
        } finally {
            cacheDom.window.close();
        }
    }
}

async function assertLegacyIndexedDbIsPurged() {
    // The removed IndexedDB layer was never evicted or cleared, and it holds
    // translated book text. The overlay deletes it on load and never opens
    // IndexedDB again, even with opt-in persistence.
    const idbDom = new JSDOM(`<!DOCTYPE html><html><body>
      <main class="book-container">
        <div class="book-content" data-bt-book-language="en"><p>Stored paragraph.</p></div>
      </main>
    </body></html>`, {
        url: 'https://kavita.example.test/library/7/series/42/book/99',
        runScripts: 'dangerously'
    });
    const opened = [];
    const deleted = [];
    idbDom.window.indexedDB = {
        open: name => { opened.push(name); return {}; },
        deleteDatabase: name => { deleted.push(name); return {}; }
    };
    idbDom.window.BOOK_TRANSLATOR = {
        apiUrl: '/bt-api',
        authMode: 'reader_session',
        credentials: 'same-origin',
        readerType: 'kavita',
        readerVersion: '0.9.0.2',
        readerContractVersion: 'kavita-0.9.0.2-epub-v1',
        persistCache: true
    };
    idbDom.window.requestAnimationFrame = cb => setTimeout(cb, 0);
    idbDom.window.fetch = async () => ({
        ok: true,
        status: 200,
        json: async () => ({ primary: 'local', fallback: null, generation: '0123456789abcdef0123456789abcdef' }),
        headers: { get: () => null }
    });
    const script = idbDom.window.document.createElement('script');
    script.textContent = code;
    idbDom.window.document.body.appendChild(script);
    await wait(100);
    assert.deepStrictEqual(deleted, ['BookTranslatorDB'],
        'The legacy IndexedDB translation cache must be deleted on load');
    assert.deepStrictEqual(opened, [],
        'The overlay must not open IndexedDB');
    idbDom.window.close();
}

async function assertManagedLoaderContract() {
    const loaderDom = new JSDOM(
        '<!DOCTYPE html><html><head></head><body></body></html>',
        { url: 'https://books.example.test/read/1', runScripts: 'dangerously' }
    );
    let request = null;
    loaderDom.window.BOOK_TRANSLATOR = {
        authMode: 'token', apiToken: 'page-spoof', targetLang: 'Spanish'
    };
    loaderDom.window.fetch = async (url, options) => {
        request = { url, options };
        return {
            ok: true,
            json: async () => ({
                apiUrl: '/bt-api', authMode: 'forwarded', credentials: 'include',
                batchSize: 10, prefetchGapMs: 1000
            })
        };
    };
    const element = loaderDom.window.document.createElement('script');
    element.textContent = loaderCode;
    loaderDom.window.document.head.appendChild(element);
    const deadline = Date.now() + 1000;
    while (!loaderDom.window.document.querySelector('script[src*="translator.js"]')
            && Date.now() < deadline) await wait(10);

    assert(request, 'Loader must request the managed browser configuration');
    assert.strictEqual(request.url, '/bt-config.json');
    assert.strictEqual(request.options.credentials, 'same-origin');
    assert.strictEqual(request.options.cache, 'no-store');
    assert.strictEqual(loaderDom.window.BOOK_TRANSLATOR.authMode, 'forwarded');
    assert.strictEqual(loaderDom.window.BOOK_TRANSLATOR.credentials, 'include');
    assert.strictEqual(loaderDom.window.BOOK_TRANSLATOR.apiToken, '');
    assert.strictEqual(loaderDom.window.BOOK_TRANSLATOR.batchSize, 10);
    assert.strictEqual(loaderDom.window.BOOK_TRANSLATOR.prefetchGapMs, 1000);
    assert.strictEqual(loaderDom.window.BOOK_TRANSLATOR.targetLang, 'Spanish');
    assert(loaderDom.window.document.querySelector('link[href*="translator.css"]'));
    assert(loaderDom.window.document.querySelector('script[src*="translator.js"]'));
    loaderDom.window.close();
}

async function assertLoaderPropagatesCompoundAssetVersion() {
    const version = '2.4.1-0123456789ab';
    const loaderDom = new JSDOM(
        `<!doctype html><html><head><script src="/bt-static/loader.js?v=${version}" defer></script></head><body></body></html>`,
        {
            url: 'https://books.example.test/read/1', runScripts: 'dangerously',
            resources: {
                interceptors: [requestInterceptor(async request => {
                    if (request.url === `https://books.example.test/bt-static/loader.js?v=${version}`) {
                        return new Response(loaderCode, { headers: { 'Content-Type': 'application/javascript' } });
                    }
                    if (request.url === `https://books.example.test/bt-static/translator.js?v=${version}`
                            || request.url === `https://books.example.test/bt-static/translator.css?v=${version}`) {
                        return new Response('', { headers: { 'Content-Type': 'text/plain' } });
                    }
                    throw new Error(`Unexpected asset request in isolated loader test: ${request.url}`);
                })]
            },
            beforeParse(window) {
                window.fetch = async () => ({
                    ok: true,
                    json: async () => ({
                        apiUrl: '/bt-api', authMode: 'cwa_session', credentials: 'same-origin'
                    })
                });
            }
        }
    );
    const deadline = Date.now() + 1000;
    while (!loaderDom.window.document.querySelector('script[src*="translator.js"]')
            && Date.now() < deadline) await wait(10);
    const translator = loaderDom.window.document.querySelector('script[src*="translator.js"]');
    const stylesheet = loaderDom.window.document.querySelector('link[href*="translator.css"]');
    assert(translator && stylesheet, 'A loaded compound-version loader must inject both overlay assets');
    assert.strictEqual(new URL(translator.src).searchParams.get('v'), version);
    assert.strictEqual(new URL(stylesheet.href).searchParams.get('v'), version);
    loaderDom.window.close();
}

async function assertKavitaSessionLoaderContract() {
    const loaderDom = new JSDOM(
        '<!DOCTYPE html><html><head></head><body><main>Library</main></body></html>',
        {
            url: 'https://kavita.example.test/library',
            runScripts: 'dangerously'
        }
    );
    loaderDom.window.localStorage.setItem('kavita-user', JSON.stringify({
        token: 'native-access-token',
        refreshToken: 'must-never-be-forwarded'
    }));
    const requests = [];
    loaderDom.window.fetch = async (url, options) => {
        requests.push({ url, options });
        if (url === '/bt-config.json') {
            return {
                ok: true,
                status: 200,
                json: async () => ({
                    apiUrl: '/bt-api',
                    authMode: 'reader_session',
                    credentials: 'same-origin',
                    readerType: 'kavita',
                    readerVersion: '0.9.0.2',
                    readerContractVersion: 'kavita-0.9.0.2-epub-v1'
                })
            };
        }
        assert.strictEqual(url, '/bt-api/session');
        return {
            ok: true,
            status: 200,
            json: async () => ({
                status: 'ok', expires_in: 300,
                reader_type: 'kavita', reader_version: '0.9.0.2'
            })
        };
    };

    const element = loaderDom.window.document.createElement('script');
    element.textContent = loaderCode;
    loaderDom.window.document.head.appendChild(element);
    await wait(30);
    assert.strictEqual(
        loaderDom.window.document.querySelectorAll('script[src*="translator.js"]').length,
        0,
        'Kavita assets must stay inert outside the exact EPUB reader route'
    );

    loaderDom.window.history.pushState(
        {}, '', '/library/7/series/42/book/99'
    );
    const deadline = Date.now() + 1000;
    while (!loaderDom.window.document.querySelector('script[src*="translator.js"]')
            && Date.now() < deadline) await wait(10);

    assert.strictEqual(requests.length, 2,
        'SPA activation must perform one config fetch and one session exchange');
    const exchange = requests[1];
    assert.strictEqual(exchange.options.method, 'POST');
    assert.strictEqual(exchange.options.credentials, 'same-origin');
    assert.strictEqual(exchange.options.cache, 'no-store');
    assert.strictEqual(exchange.options.redirect, 'error');
    assert.strictEqual(exchange.options.headers.Authorization,
        'Bearer native-access-token');
    assert.strictEqual(exchange.options.body, undefined,
        'The credential exchange must have an empty body');
    assert(!JSON.stringify(exchange).includes('must-never-be-forwarded'),
        'The Kavita refresh token must never leave localStorage');
    assert.strictEqual(loaderDom.window.BOOK_TRANSLATOR.readerType, 'kavita');
    assert.strictEqual(loaderDom.window.BOOK_TRANSLATOR.readerVersion, '0.9.0.2');
    assert.strictEqual(
        loaderDom.window.BOOK_TRANSLATOR.readerContractVersion,
        'kavita-0.9.0.2-epub-v1'
    );
    assert.strictEqual(typeof loaderDom.window.__BT_REFRESH_SESSION, 'function');
    loaderDom.window.close();
}


async function assertKavitaDirectLoaderContract(readerVersion, readerContractVersion) {
    const loaderDom = new JSDOM(
        '<!DOCTYPE html><html><head></head><body><main>Library</main></body></html>',
        {
            url: 'https://kavita.example.test/library',
            runScripts: 'dangerously'
        }
    );
    loaderDom.window.localStorage.setItem('kavita-user', JSON.stringify({
        token: 'native-access-token'
    }));
    const requests = [];
    loaderDom.window.fetch = async (url, options) => {
        requests.push({ url, options });
        if (url === '/bt-config.json') {
            return {
                ok: true,
                status: 200,
                json: async () => ({
                    apiUrl: '/bt-api',
                    authMode: 'reader_session',
                    credentials: 'same-origin',
                    readerType: 'kavita',
                    readerVersion,
                    readerContractVersion,
                    batchSize: 6,
                    prefetchGapMs: 0
                })
            };
        }
        assert.strictEqual(url, '/bt-api/session');
        return {
            ok: true,
            status: 200,
            json: async () => ({
                status: 'ok', expires_in: 300,
                reader_type: 'kavita', reader_version: readerVersion
            })
        };
    };

    const element = loaderDom.window.document.createElement('script');
    element.textContent = loaderCode;
    loaderDom.window.document.head.appendChild(element);
    await wait(30);
    assert.strictEqual(
        loaderDom.window.document.querySelectorAll('script[src*="translator.js"]').length,
        0,
        'Kavita assets must stay inert outside the exact EPUB reader route'
    );

    loaderDom.window.history.pushState(
        {}, '', '/library/7/series/42/book/99'
    );
    const deadline = Date.now() + 1000;
    while (!loaderDom.window.document.querySelector('script[src*="translator.js"]')
            && Date.now() < deadline) await wait(10);

    assert(loaderDom.window.document.querySelector('script[src*="translator.js"]'),
        `The pinned ${readerVersion} reader-session contract must load the Kavita overlay`);
    assert.strictEqual(requests.length, 2, 'Kavita must exchange a reader session before loading');
    assert.strictEqual(loaderDom.window.BOOK_TRANSLATOR.readerType, 'kavita');
    assert.strictEqual(loaderDom.window.BOOK_TRANSLATOR.readerVersion, readerVersion);
    assert.strictEqual(
        loaderDom.window.BOOK_TRANSLATOR.readerContractVersion,
        readerContractVersion
    );
    assert.strictEqual(loaderDom.window.BOOK_TRANSLATOR.batchSize, 6);
    loaderDom.window.close();
}

async function assertKavitaUnsupportedManagedConfigsAreRejected() {
    const unsupportedConfigs = [
        {
            authMode: 'cwa_session', credentials: 'same-origin',
            readerVersion: '0.9.1.4', readerContractVersion: 'kavita-0.9.1.4-epub-v1'
        },
        {
            authMode: 'reader_session', credentials: 'same-origin',
            readerVersion: '0.9.1.4', readerContractVersion: 'kavita-0.9.0.2-epub-v1'
        },
        {
            authMode: 'reader_session', credentials: 'same-origin',
            readerVersion: '0.9.1.4', readerContractVersion: 'kavita-0.9.2.0-epub-v1'
        },
        {
            authMode: 'reader_session', credentials: 'same-origin',
            readerVersion: '0.9.2.0', readerContractVersion: 'kavita-0.9.1.4-epub-v1'
        },
        {
            authMode: 'reader_session', credentials: 'same-origin',
            readerVersion: '0.9.2.1', readerContractVersion: 'kavita-0.9.2.1-epub-v1'
        }
    ];
    for (const config of unsupportedConfigs) {
        const loaderDom = new JSDOM('<!DOCTYPE html><html><head></head><body></body></html>', {
            url: 'https://kavita.example.test/library/7/series/42/book/99', runScripts: 'dangerously'
        });
        loaderDom.window.console.error = () => {};
        const requests = [];
        loaderDom.window.fetch = async (url) => {
            requests.push(url);
            return {
                ok: true, status: 200,
                json: async () => Object.assign({ apiUrl: '/bt-api', readerType: 'kavita' }, config)
            };
        };
        const element = loaderDom.window.document.createElement('script');
        element.textContent = loaderCode;
        loaderDom.window.document.head.appendChild(element);
        await wait(30);
        assert.deepStrictEqual(requests, ['/bt-config.json'],
            'An unsupported contract must never send a session request');
        assert.strictEqual(loaderDom.window.document.querySelectorAll('script[src*="translator.js"]').length, 0,
            `Unsupported Kavita configuration must fail closed: ${JSON.stringify(config)}`);
        loaderDom.window.close();
    }
}

async function assertKavitaReaderAdapterContract(readerVersion, readerContractVersion) {
    const kavitaDom = new JSDOM(`<!DOCTYPE html><html><body>
      <main class="book-container">
        <div class="book-content" data-bt-book-language="en"><p id="kavita-one">Kavita paragraph one.</p></div>
      </main>
    </body></html>`, {
        url: 'https://kavita.example.test/library/7/series/42/book/99',
        runScripts: 'dangerously'
    });
    kavitaDom.window.BOOK_TRANSLATOR = {
        apiUrl: '/bt-api',
        authMode: 'reader_session',
        credentials: 'same-origin',
        readerType: 'kavita',
        readerVersion,
        readerContractVersion
    };
    kavitaDom.window.localStorage.setItem('bt_mode', 'bilingual');
    kavitaDom.window.localStorage.setItem('bt_prefetch', '0');
    kavitaDom.window.localStorage.setItem('bt_lang', 'Spanish');
    kavitaDom.window.requestAnimationFrame = cb => setTimeout(cb, 0);
    const payloads = [];
    kavitaDom.window.fetch = async (url, options) => {
        if (String(url).endsWith('/provider-policy')) {
            return {
                ok: true,
                status: 200,
                json: async () => ({ primary: 'local', fallback: null, generation: '0123456789abcdef0123456789abcdef' }),
                headers: { get: () => null }
            };
        }
        const payload = JSON.parse(options.body);
        payloads.push(payload);
        return {
            ok: true,
            status: 200,
            json: async () => ({
                translations: payload.paragraphs.map(text => `ES: ${text}`)
            }),
            headers: { get: () => null }
        };
    };
    const first = kavitaDom.window.document.getElementById('kavita-one');
    first.getBoundingClientRect = () => ({
        width: 100, height: 20, left: 0, top: 0
    });

    const script = kavitaDom.window.document.createElement('script');
    script.textContent = code;
    kavitaDom.window.document.body.appendChild(script);
    await activateReader(kavitaDom.window);
    let deadline = Date.now() + 2000;
    while (payloads.length === 0 && Date.now() < deadline) await wait(20);
    while (!first.querySelector('.bt-translation') && Date.now() < deadline) await wait(20);

    assert.strictEqual(payloads[0].book_id, '7:42');
    assert.strictEqual(payloads[0].chapter_id, '99');
    assert.strictEqual(payloads[0].paragraphs[0], 'Kavita paragraph one.');
    assert.strictEqual(
        first.querySelector('.bt-translation').textContent,
        'ES: Kavita paragraph one.'
    );

    const root = kavitaDom.window.document.querySelector('.book-content');
    root.innerHTML = '<p id="kavita-two">Kavita paragraph two.</p>';
    const second = kavitaDom.window.document.getElementById('kavita-two');
    second.getBoundingClientRect = () => ({
        width: 100, height: 20, left: 0, top: 0
    });
    deadline = Date.now() + 2000;
    while (!payloads.some(payload => payload.paragraphs.includes('Kavita paragraph two.'))
            && Date.now() < deadline) await wait(20);
    assert(payloads.some(payload => payload.paragraphs.includes('Kavita paragraph two.')),
        'Angular innerHtml replacement must trigger bounded rediscovery');

    const callsBeforeManga = payloads.length;
    kavitaDom.window.history.pushState({}, '', '/library/7/series/42/manga/99');
    kavitaDom.window.dispatchEvent(new kavitaDom.window.CustomEvent('bt:reader-route'));
    await wait(50);
    assert.strictEqual(kavitaDom.window.document.getElementById('bt-bar').hidden, true,
        'The overlay must deactivate outside Kavita EPUB routes');
    root.innerHTML = '<p>Manga route text must stay local.</p>';
    await wait(400);
    assert.strictEqual(payloads.length, callsBeforeManga,
        'Kavita manga/PDF routes must never send content for translation');
    kavitaDom.window.close();
}

async function assertReaderSafetyAndLanguageResolution() {
    // A CWA shell may contain arbitrary text while an EPUB iframe is still
    // loading. It is never book content and must not reach the API.
    const shellDom = new JSDOM(`<!DOCTYPE html><html lang="en"><body>
      <main><p id="shell-decoy">Host page text must stay local.</p></main>
    </body></html>`, {
        url: 'https://reader.example.test/read/no-iframe', runScripts: 'dangerously'
    });
    shellDom.window.BOOK_TRANSLATOR = {
        apiUrl: '/bt-api', authMode: 'cwa_session', credentials: 'same-origin'
    };
    shellDom.window.localStorage.setItem('bt_mode', 'bilingual');
    shellDom.window.localStorage.setItem('bt_prefetch', '0');
    let shellRequests = 0;
    shellDom.window.fetch = async (url) => {
        if (String(url).endsWith('/provider-policy')) {
            return {
                ok: true, status: 200,
                json: async () => ({ primary: 'local', fallback: null, generation: '0123456789abcdef0123456789abcdef' }),
                headers: { get: () => null }
            };
        }
        shellRequests++;
        return { ok: true, status: 200, json: async () => ({ translations: [] }), headers: { get: () => null } };
    };
    const shellScript = shellDom.window.document.createElement('script');
    shellScript.textContent = code;
    shellDom.window.document.body.appendChild(shellScript);
    await activateReader(shellDom.window);
    await wait(120);
    assert.strictEqual(shellRequests, 0,
        'CWA must wait for a readable EPUB iframe instead of translating host-page text');
    shellDom.window.close();

    async function captureKavitaSource(bookLanguage, attribute = 'data-bt-book-language') {
        const attr = bookLanguage ? ` ${attribute}="${bookLanguage}"` : '';
        const kavitaDom = new JSDOM(`<!DOCTYPE html><html lang="en"><body>
          <main><div class="book-content"${attr}><p>Book-only language probe.</p></div></main>
        </body></html>`, {
            url: 'https://kavita.example.test/library/7/series/42/book/101', runScripts: 'dangerously'
        });
        kavitaDom.window.BOOK_TRANSLATOR = {
            apiUrl: '/bt-api', authMode: 'reader_session', credentials: 'same-origin',
            readerType: 'kavita', readerVersion: '0.9.1.4',
            readerContractVersion: 'kavita-0.9.1.4-epub-v1'
        };
        kavitaDom.window.localStorage.setItem('bt_mode', 'bilingual');
        kavitaDom.window.localStorage.setItem('bt_prefetch', '0');
        kavitaDom.window.localStorage.setItem('bt_lang', 'Spanish');
        kavitaDom.window.requestAnimationFrame = cb => setTimeout(cb, 0);
        const payloads = [];
        kavitaDom.window.fetch = async (url, options) => {
            if (String(url).endsWith('/provider-policy')) {
                return {
                    ok: true, status: 200,
                    json: async () => ({ primary: 'local', fallback: null, generation: '0123456789abcdef0123456789abcdef' }),
                    headers: { get: () => null }
                };
            }
            payloads.push(JSON.parse(options.body));
            return {
                ok: true, status: 200,
                json: async () => ({ translations: ['translated'] }), headers: { get: () => null }
            };
        };
        const paragraph = kavitaDom.window.document.querySelector('.book-content p');
        paragraph.getBoundingClientRect = () => ({ width: 100, height: 20, left: 0, top: 0 });
        const script = kavitaDom.window.document.createElement('script');
        script.textContent = code;
        kavitaDom.window.document.body.appendChild(script);
        await activateReader(kavitaDom.window);
        await wait(160);
        return { kavitaDom, payloads };
    }

    const traditional = await captureKavitaSource('zh-Hant', 'lang');
    assert.strictEqual(traditional.payloads.length, 1,
        'A language attribute on Kavita book content must permit auto translation');
    assert.strictEqual(traditional.payloads[0].source_lang, 'Chinese (Traditional)',
        'zh-Hant must remain distinct from simplified Chinese');
    traditional.kavitaDom.window.close();

    const unknown = await captureKavitaSource(null);
    assert.strictEqual(unknown.payloads.length, 0,
        'Kavita shell html language must not be treated as book language');
    const unknownDoc = unknown.kavitaDom.window.document;
    unknownDoc.getElementById('bt-gear').click();
    unknownDoc.querySelector('[data-action="export-epub"]').click();
    assert.strictEqual(unknownDoc.querySelector('[data-export-action="translate-missing"]'), null,
        'Export completion must never bypass the source language requirement');
    assert.strictEqual(unknown.payloads.length, 0);
    assert.match(unknown.kavitaDom.window.document.querySelector('#bt-status-text').textContent,
        /select a source language/i,
        'Unknown source language must request a manual selection before translation');
    const dialogDocument = unknown.kavitaDom.window.document;
    const recovery = dialogDocument.querySelector('#bt-source-recovery');
    assert(recovery && !recovery.hidden,
        'Unknown source language must expose a visible source-picker recovery action');
    assert.strictEqual(dialogDocument.querySelector('#bt-status').getAttribute('role'), 'status',
        'Unknown-source updates must remain announced through a live status region');
    assert.strictEqual(recovery.getAttribute('type'), 'button');
    recovery.click();
    assert.strictEqual(dialogDocument.querySelector('#bt-menu').classList.contains('bt-open'), true,
        'Keyboard activation of the recovery action must open settings');
    assert.strictEqual(unknown.payloads.length, 0,
        'Opening the source picker must not send any paragraphs');
    let picker = dialogDocument.querySelector('#bt-source-lang');
    assert.strictEqual(dialogDocument.activeElement, picker,
        'Recovery must focus the existing source-language picker');
    picker.value = 'English';
    picker.dispatchEvent(new unknown.kavitaDom.window.Event('change', { bubbles: true }));
    const recoveryDeadline = Date.now() + 2000;
    while (!unknown.payloads.length && Date.now() < recoveryDeadline) await wait(10);
    assert.strictEqual(dialogDocument.querySelector('#bt-source-recovery'), null,
        'The prompt must disappear once a valid language is selected');
    assert.strictEqual(unknown.payloads.length, 1,
        'Choosing a valid source language must resume translation');
    assert.strictEqual(unknown.payloads[0].source_lang, 'English');
    picker = dialogDocument.querySelector('#bt-source-lang');
    assert.strictEqual(dialogDocument.activeElement, picker,
        'The source picker must retain focus after the asynchronous recovery update');
    unknown.kavitaDom.window.close();
}

async function assertBookPreferencesFollowSpaNavigation() {
    const navDom = new JSDOM(`<!DOCTYPE html><html><body>
      <main><div class="book-content" data-bt-book-language="en"><p>Book A text.</p></div></main>
    </body></html>`, {
        url: 'https://kavita.example.test/library/7/series/42/book/99', runScripts: 'dangerously'
    });
    navDom.window.BOOK_TRANSLATOR = {
        apiUrl: '/bt-api', authMode: 'reader_session', credentials: 'same-origin',
        readerType: 'kavita', readerVersion: '0.9.0.2',
        readerContractVersion: 'kavita-0.9.0.2-epub-v1'
    };
    navDom.window.localStorage.setItem('bt_mode', 'translated');
    navDom.window.localStorage.setItem('bt_book_7:42:99_bt_mode', 'bilingual');
    navDom.window.localStorage.setItem('bt_book_7:42:100_bt_mode', 'translated');
    navDom.window.localStorage.setItem('bt_lang', 'Spanish');
    navDom.window.localStorage.setItem('bt_prefetch', '0');
    navDom.window.requestAnimationFrame = cb => setTimeout(cb, 0);
    const paragraph = navDom.window.document.querySelector('.book-content p');
    paragraph.getBoundingClientRect = () => ({ width: 100, height: 20, left: 0, top: 0 });
    navDom.window.fetch = async (url, options) => {
        if (String(url).endsWith('/provider-policy')) {
            return {
                ok: true, status: 200,
                json: async () => ({ primary: 'local', fallback: null, generation: '0123456789abcdef0123456789abcdef' }),
                headers: { get: () => null }
            };
        }
        const payload = JSON.parse(options.body);
        return {
            ok: true, status: 200,
            json: async () => ({ translations: payload.paragraphs.map(() => 'translated') }),
            headers: { get: () => null }
        };
    };
    const script = navDom.window.document.createElement('script');
    script.textContent = code;
    navDom.window.document.body.appendChild(script);
    await wait(30);
    assert.strictEqual(navDom.window.document.getElementById('bt-bar').dataset.mode, 'off',
        'A stored mode must never activate translation on reader entry');

    const target = navDom.window.document.getElementById('bt-lang');
    target.value = 'French';
    target.dispatchEvent(new navDom.window.Event('change', { bubbles: true }));
    navDom.window.document.getElementById('bt-toggle').click();
    await wait(30);

    navDom.window.history.pushState({}, '', '/library/7/series/42/book/100');
    navDom.window.dispatchEvent(new navDom.window.CustomEvent('bt:reader-route'));
    await wait(30);
    assert.strictEqual(navDom.window.document.getElementById('bt-toggle-label').textContent, 'Original',
        'Book B must not inherit Book A translation mode');
    assert.strictEqual(navDom.window.document.getElementById('bt-lang').value, 'Spanish',
        'Book B must start from the captured legacy target default');

    const targetB = navDom.window.document.getElementById('bt-lang');
    targetB.value = 'German';
    targetB.dispatchEvent(new navDom.window.Event('change', { bubbles: true }));
    navDom.window.document.getElementById('bt-toggle').click();
    await wait(30);

    navDom.window.history.pushState({}, '', '/library/7/series/42/book/99');
    navDom.window.dispatchEvent(new navDom.window.CustomEvent('bt:reader-route'));
    await wait(30);
    assert.strictEqual(navDom.window.document.getElementById('bt-toggle-label').textContent, 'Original',
        'Returning to Book A must still require explicit activation');
    assert.strictEqual(navDom.window.document.getElementById('bt-lang').value, 'French',
        'Returning to Book A must restore its target language');
    navDom.window.close();
}

async function assertManualSourceChoiceStaysWithItsBook() {
    // "Auto (detect)" is per book: a manual source pick in one book (or a
    // stale origin-wide pick from older versions) must not disable
    // detection in every other book.
    const dom = new JSDOM(`<!DOCTYPE html><html><body>
      <main><div class="book-content" data-bt-book-language="de"><p>Ein deutscher Absatz.</p></div></main>
    </body></html>`, {
        url: 'https://kavita.example.test/library/7/series/42/book/99', runScripts: 'dangerously'
    });
    dom.window.BOOK_TRANSLATOR = {
        apiUrl: '/bt-api', authMode: 'reader_session', credentials: 'same-origin',
        readerType: 'kavita', readerVersion: '0.9.0.2',
        readerContractVersion: 'kavita-0.9.0.2-epub-v1'
    };
    dom.window.localStorage.setItem('bt_source_lang', 'English');
    dom.window.localStorage.setItem('bt_lang', 'Spanish');
    dom.window.localStorage.setItem('bt_prefetch', '0');
    dom.window.requestAnimationFrame = cb => setTimeout(cb, 0);
    dom.window.document.querySelector('.book-content p').getBoundingClientRect =
        () => ({ width: 100, height: 20, left: 0, top: 0 });
    const payloads = [];
    dom.window.fetch = async (url, options) => {
        if (String(url).endsWith('/provider-policy')) {
            return { ok: true, status: 200, json: async () => ({
                primary: 'local', fallback: null, generation: '0123456789abcdef0123456789abcdef'
            }), headers: { get: () => null } };
        }
        const payload = JSON.parse(options.body);
        payloads.push(payload);
        return { ok: true, status: 200, json: async () => ({
            translations: payload.paragraphs.map(() => 'translated')
        }), headers: { get: () => null } };
    };
    const script = dom.window.document.createElement('script');
    script.textContent = code;
    dom.window.document.body.appendChild(script);
    await activateReader(dom.window);
    let deadline = Date.now() + 1500;
    while (!payloads.length && Date.now() < deadline) await wait(10);
    assert.strictEqual(payloads.length, 1, 'Book A must translate');
    assert.strictEqual(payloads[0].source_lang, 'German',
        'A stale origin-wide source pick must not override the detected book language');

    const picker = dom.window.document.getElementById('bt-source-lang');
    picker.value = 'French';
    picker.dispatchEvent(new dom.window.Event('change', { bubbles: true }));
    await wait(30);
    assert.notStrictEqual(dom.window.localStorage.getItem('bt_source_lang'), 'French',
        'A manual source pick must not become the origin-wide default');

    dom.window.history.pushState({}, '', '/library/7/series/42/book/100');
    dom.window.dispatchEvent(new dom.window.CustomEvent('bt:reader-route'));
    await wait(30);
    assert.strictEqual(dom.window.document.getElementById('bt-source-lang').value, 'Auto',
        'Book B must start on Auto (detect), not Book A\'s manual pick');

    dom.window.history.pushState({}, '', '/library/7/series/42/book/99');
    dom.window.dispatchEvent(new dom.window.CustomEvent('bt:reader-route'));
    await wait(30);
    assert.strictEqual(dom.window.document.getElementById('bt-source-lang').value, 'French',
        'Returning to Book A must restore its manual source pick');
    dom.window.close();
}

async function assertSpaNavigationWaitsForDestinationContent() {
    const navDom = new JSDOM(`<!DOCTYPE html><html><body>
      <main><div class="book-content" data-bt-book-language="en"><p id="book-a">Book A must not be sent as Book B.</p></div></main>
    </body></html>`, {
        url: 'https://kavita.example.test/library/7/series/42/book/99', runScripts: 'dangerously'
    });
    navDom.window.BOOK_TRANSLATOR = {
        apiUrl: '/bt-api', authMode: 'reader_session', credentials: 'same-origin',
        readerType: 'kavita', readerVersion: '0.9.0.2',
        readerContractVersion: 'kavita-0.9.0.2-epub-v1'
    };
    navDom.window.localStorage.setItem('bt_book_7:42:99_bt_mode', 'bilingual');
    navDom.window.localStorage.setItem('bt_book_7:42:99_bt_lang', 'French');
    navDom.window.localStorage.setItem('bt_book_7:42:100_bt_mode', 'bilingual');
    navDom.window.localStorage.setItem('bt_book_7:42:100_bt_lang', 'German');
    navDom.window.localStorage.setItem('bt_prefetch', '0');
    navDom.window.requestAnimationFrame = cb => setTimeout(cb, 0);
    const NativeMutationObserver = navDom.window.MutationObserver;
    let activeReaderObservers = 0;
    navDom.window.MutationObserver = class extends NativeMutationObserver {
        observe(target, options) {
            if (target.classList?.contains('book-content')) {
                this.observingReader = true;
                activeReaderObservers++;
            }
            return super.observe(target, options);
        }
        disconnect() {
            if (this.observingReader) activeReaderObservers--;
            this.observingReader = false;
            return super.disconnect();
        }
    };
    const visible = (element) => {
        element.getBoundingClientRect = () => ({ width: 100, height: 20, left: 0, top: 0 });
    };
    visible(navDom.window.document.getElementById('book-a'));
    const payloads = [];
    navDom.window.fetch = async (url, options) => {
        if (String(url).endsWith('/provider-policy')) {
            return {
                ok: true, status: 200,
                json: async () => ({ primary: 'local', fallback: null, generation: '0123456789abcdef0123456789abcdef' }),
                headers: { get: () => null }
            };
        }
        const payload = JSON.parse(options.body);
        payloads.push(payload);
        return {
            ok: true, status: 200,
            json: async () => ({ translations: payload.paragraphs.map(() => 'translated') }),
            headers: { get: () => null }
        };
    };
    const script = navDom.window.document.createElement('script');
    script.textContent = code;
    navDom.window.document.body.appendChild(script);
    await activateReader(navDom.window);
    assert.strictEqual(activeReaderObservers, 1,
        'Manual activation must attach one reader content observer');
    let deadline = Date.now() + 1000;
    while (!payloads.some(payload => payload.paragraphs.includes('Book A must not be sent as Book B.'))
            && Date.now() < deadline) await wait(10);
    payloads.length = 0;

    navDom.window.history.pushState({}, '', '/library/7/series/42/book/100');
    navDom.window.dispatchEvent(new navDom.window.CustomEvent('bt:reader-route'));
    assert.strictEqual(navDom.window.document.getElementById('bt-bar').dataset.mode, 'off',
        'A new book must begin with translation off');
    assert.strictEqual(activeReaderObservers, 0,
        'The reader content observer must disconnect as soon as navigation turns translation off');
    await activateReader(navDom.window);
    assert.strictEqual(activeReaderObservers, 1,
        'Manual activation must reattach the reader content observer');
    // Simulate the route update arriving before Angular replaces the current
    // .book-content node. This is the production race: B preferences are
    // active while A text remains mounted briefly.
    await wait(450);
    assert.strictEqual(payloads.length, 0,
        'Destination preferences must not translate stale source-book content while waiting for DOM replacement');

    const root = navDom.window.document.querySelector('.book-content');
    const annotation = navDom.window.document.createElement('span');
    annotation.textContent = 'Reader annotation loaded late';
    root.appendChild(annotation);
    await wait(450);
    assert.strictEqual(payloads.length, 0,
        'An unrelated mutation in the old book must not release the destination gate');
    root.innerHTML = '<p id="book-b">Book B content arrives later.</p>';
    visible(navDom.window.document.getElementById('book-b'));
    deadline = Date.now() + 1000;
    while (!payloads.some(payload => payload.paragraphs.includes('Book B content arrives later.'))
            && Date.now() < deadline) await wait(10);
    assert(payloads.some(payload => payload.target_lang === 'German'
        && payload.paragraphs.includes('Book B content arrives later.')),
    'A same-node book-content replacement must release the destination translation exactly after new content arrives');
    assert(!payloads.some(payload => payload.paragraphs.includes('Book A must not be sent as Book B.')),
        'No request may label stale Book A text with Book B preferences');

    // Reverse the route after B has rendered in translated mode. The old book
    // remains mounted while the URL changes, and the destination replaces its
    // content before the user enables translation again.
    await activateReader(navDom.window, 'translated');
    const bookB = navDom.window.document.getElementById('book-b');
    assert.strictEqual(bookB.textContent, 'translated',
        'The old book should be visibly translated before leaving it');
    payloads.length = 0;
    navDom.window.history.pushState({}, '', '/library/7/series/42/book/99');
    navDom.window.dispatchEvent(new navDom.window.CustomEvent('bt:reader-route'));
    assert.strictEqual(navDom.window.document.getElementById('bt-bar').dataset.mode, 'off');
    assert.strictEqual(bookB.textContent, 'Book B content arrives later.',
        'Navigating away must restore the old book text immediately, even before the next book renders');
    assert.strictEqual(activeReaderObservers, 0,
        'OFF must disconnect the content observer while waiting for the destination');

    root.innerHTML = '<p id="book-a-return">Book A returns while translation is off.</p>';
    visible(navDom.window.document.getElementById('book-a-return'));
    await wait(450);
    assert.strictEqual(payloads.length, 0,
        'Replacing book content while OFF must not issue translation requests');
    await activateReader(navDom.window);
    assert.strictEqual(activeReaderObservers, 1,
        'Manual reactivation must observe destination content');
    deadline = Date.now() + 1000;
    while (!payloads.some(payload => payload.paragraphs.includes('Book A returns while translation is off.'))
            && Date.now() < deadline) await wait(10);
    assert(payloads.some(payload => payload.target_lang === 'French'
        && payload.paragraphs.includes('Book A returns while translation is off.')),
    'Content replaced before activation must translate under the destination book preferences');
    assert(!payloads.some(payload => payload.paragraphs.includes('Book B content arrives later.')),
        'The previous book must never be requested under the destination scope');

    await activateReader(navDom.window, 'off');
    assert.strictEqual(activeReaderObservers, 0,
        'Turning translation OFF must disconnect the reader observer');
    payloads.length = 0;
    navDom.window.history.pushState({}, '', '/library/7/series/42/book/100');
    navDom.window.dispatchEvent(new navDom.window.CustomEvent('bt:reader-route'));
    assert.strictEqual(navDom.window.document.getElementById('bt-bar').dataset.mode, 'off');
    root.innerHTML = '<p id="book-b-early">Book B loads before manual activation.</p>';
    visible(navDom.window.document.getElementById('book-b-early'));
    await wait(450);
    assert.strictEqual(payloads.length, 0,
        'A OFF to B loaded before activation must remain network-idle');
    await activateReader(navDom.window);
    deadline = Date.now() + 1000;
    while (!payloads.some(payload => payload.paragraphs.includes('Book B loads before manual activation.'))
            && Date.now() < deadline) await wait(10);
    assert(payloads.some(payload => payload.target_lang === 'German'
        && payload.paragraphs.includes('Book B loads before manual activation.')),
    'A OFF to B loaded before activation must translate B after the user enables it');
    assert(!payloads.some(payload => payload.paragraphs.includes('Book A returns while translation is off.')),
        'A text must not be sent under B preferences after OFF-route navigation');
    await activateReader(navDom.window, 'off');
    await wait(30);
    navDom.window.close();
}

async function assertEmptyPreviousBookCanActivateDestination() {
    const navDom = new JSDOM(`<!DOCTYPE html><html><body>
      <main><div class="book-content" data-bt-book-language="en"></div></main>
    </body></html>`, {
        url: 'https://kavita.example.test/library/7/series/42/book/99', runScripts: 'dangerously'
    });
    navDom.window.BOOK_TRANSLATOR = {
        apiUrl: '/bt-api', authMode: 'reader_session', credentials: 'same-origin',
        readerType: 'kavita', readerVersion: '0.9.0.2',
        readerContractVersion: 'kavita-0.9.0.2-epub-v1'
    };
    navDom.window.localStorage.setItem('bt_prefetch', '0');
    navDom.window.requestAnimationFrame = cb => setTimeout(cb, 0);
    const payloads = [];
    navDom.window.fetch = async (url, options) => {
        if (String(url).endsWith('/provider-policy')) {
            return {
                ok: true, status: 200,
                json: async () => ({ primary: 'local', fallback: null, generation: '0123456789abcdef0123456789abcdef' }),
                headers: { get: () => null }
            };
        }
        const payload = JSON.parse(options.body);
        payloads.push(payload);
        return {
            ok: true, status: 200,
            json: async () => ({ translations: payload.paragraphs.map(() => 'translated') }),
            headers: { get: () => null }
        };
    };
    const script = navDom.window.document.createElement('script');
    script.textContent = code;
    navDom.window.document.body.appendChild(script);
    await wait(30);
    navDom.window.history.pushState({}, '', '/library/7/series/42/book/100');
    navDom.window.dispatchEvent(new navDom.window.CustomEvent('bt:reader-route'));
    const root = navDom.window.document.querySelector('.book-content');
    root.innerHTML = '<p>Book B arrives in the previously empty reader.</p>';
    root.querySelector('p').getBoundingClientRect = () => ({ width: 100, height: 20, left: 0, top: 0 });
    await wait(450);
    assert.strictEqual(payloads.length, 0,
        'An empty previous book must remain network-idle while the destination is OFF');
    await activateReader(navDom.window);
    const deadline = Date.now() + 1000;
    while (!payloads.some(payload => payload.paragraphs.includes('Book B arrives in the previously empty reader.'))
            && Date.now() < deadline) await wait(10);
    assert(payloads.some(payload => payload.paragraphs.includes('Book B arrives in the previously empty reader.')),
        'A destination loaded into a reused empty root must translate after manual activation');
    await activateReader(navDom.window, 'off');
    await wait(30);
    navDom.window.close();
}

async function assertCwaIframeLoadStaysDisconnectedWhenOff() {
    const cwaDom = new JSDOM(`<!DOCTYPE html><html><body>
      <div id="viewer"><iframe></iframe></div>
    </body></html>`, {
        url: 'https://books.example.test/read/42/epub', runScripts: 'dangerously'
    });
    cwaDom.window.BOOK_TRANSLATOR = {
        apiUrl: '/bt-api', authMode: 'cwa_session', credentials: 'same-origin',
        readerType: 'cwa'
    };
    cwaDom.window.requestAnimationFrame = cb => setTimeout(cb, 0);
    const iframe = cwaDom.window.document.querySelector('iframe');
    iframe.contentDocument.body.innerHTML = '<p>Readable EPUB chapter text.</p>';
    iframe.contentDocument.documentElement.lang = 'en';
    let renderedHook = null;
    cwaDom.window.reader = { rendition: {
        currentLocation: () => ({ start: { cfi: 'epubcfi(/6/2!/4/2)' } }),
        on: (name, callback) => { if (name === 'rendered') renderedHook = callback; }
    } };
    const NativeMutationObserver = cwaDom.window.MutationObserver;
    let activeReaderObservers = 0;
    cwaDom.window.MutationObserver = class extends NativeMutationObserver {
        observe(target, options) {
            if (target === iframe.contentDocument.body) {
                this.observingReader = true;
                activeReaderObservers++;
            }
            return super.observe(target, options);
        }
        disconnect() {
            if (this.observingReader) activeReaderObservers--;
            this.observingReader = false;
            return super.disconnect();
        }
    };
    cwaDom.window.fetch = async (url, options) => {
        if (String(url).endsWith('/provider-policy')) {
            return {
                ok: true, status: 200,
                json: async () => ({ primary: 'local', fallback: null, generation: '0123456789abcdef0123456789abcdef' }),
                headers: { get: () => null }
            };
        }
        const payload = JSON.parse(options.body);
        return {
            ok: true, status: 200,
            json: async () => ({ translations: payload.paragraphs.map(() => 'translated') }),
            headers: { get: () => null }
        };
    };
    const script = cwaDom.window.document.createElement('script');
    script.textContent = code;
    cwaDom.window.document.body.appendChild(script);
    let bar = cwaDom.window.document.getElementById('bt-bar');
    const deadline = Date.now() + 2000;
    while (!bar && Date.now() < deadline) {
        await wait(10);
        bar = cwaDom.window.document.getElementById('bt-bar');
    }
    assert(bar, 'CWA toolbar must be mounted before testing iframe keyboard access');
    assert.strictEqual(bar.dataset.mode, 'off');
    assert.strictEqual(activeReaderObservers, 0,
        'CWA must not observe EPUB content before manual activation');
    iframe.contentDocument.documentElement.innerHTML = '<head></head><body><p>OFF replacement must stay idle.</p></body>';
    renderedHook();
    await wait(20);
    assert.strictEqual(activeReaderObservers, 0,
        'A rendered EPUB replacement while OFF must not attach a content observer');
    iframe.contentDocument.dispatchEvent(new cwaDom.window.KeyboardEvent('keydown', {
        key: 't', altKey: true, bubbles: true, cancelable: true
    }));
    assert.strictEqual(bar.dataset.mode, 'bilingual',
        'Alt+T inside the focused EPUB document must activate translation from default OFF');
    assert.strictEqual(activeReaderObservers, 1,
        'CWA keyboard activation must attach its iframe content observer');
    await activateReader(cwaDom.window, 'off');
    assert.strictEqual(activeReaderObservers, 0,
        'CWA OFF must disconnect its iframe content observer');
    iframe.dispatchEvent(new cwaDom.window.Event('load'));
    await wait(20);
    assert.strictEqual(activeReaderObservers, 0,
        'An iframe load after CWA is OFF must not reattach its content observer');
    await wait(30);
    cwaDom.window.close();
}

async function assertCwaUsesEpubPackageLanguage() {
    // CWA exposes epub.js as window.reader (the Reader); the OPF metadata
    // lives on reader.book.package. The package dc:language is the book's
    // declared language and must win over chapter markup, which is often a
    // template leftover or missing entirely.
    async function captureCwaSource(packageLanguage, chapterLang) {
        const dom = new JSDOM('<!doctype html><body><div id="viewer"><iframe></iframe></div></body>', {
            url: 'https://books.example.test/read/42/epub', runScripts: 'dangerously'
        });
        dom.window.BOOK_TRANSLATOR = {
            apiUrl: '/bt-api', authMode: 'cwa_session', credentials: 'same-origin', readerType: 'cwa'
        };
        dom.window.localStorage.setItem('bt_prefetch', '0');
        dom.window.requestAnimationFrame = cb => setTimeout(cb, 0);
        dom.window.reader = {
            book: { package: { metadata: { language: packageLanguage } } },
            rendition: { currentLocation: () => ({ start: { cfi: 'epubcfi(/6/2!/4/2)' } }), on: () => {} }
        };
        const frameDoc = dom.window.document.querySelector('iframe').contentDocument;
        if (chapterLang) frameDoc.documentElement.lang = chapterLang;
        frameDoc.body.innerHTML = '<p id="source">Als Gregor Samsa eines Morgens erwachte.</p>';
        frameDoc.getElementById('source').getBoundingClientRect = () => ({ width: 100, height: 20, left: 0, top: 0 });
        const payloads = [];
        dom.window.fetch = async (url, options) => {
            if (String(url).endsWith('/provider-policy')) {
                return { ok: true, status: 200, json: async () => ({
                    primary: 'local', fallback: null, generation: '0123456789abcdef0123456789abcdef'
                }), headers: { get: () => null } };
            }
            const payload = JSON.parse(options.body);
            payloads.push(payload);
            return { ok: true, status: 200, json: async () => ({
                translations: payload.paragraphs.map(() => 'translated')
            }), headers: { get: () => null } };
        };
        const script = dom.window.document.createElement('script');
        script.textContent = code;
        dom.window.document.body.appendChild(script);
        await activateReader(dom.window);
        const deadline = Date.now() + 1500;
        while (!payloads.length && Date.now() < deadline) await wait(10);
        dom.window.close();
        return payloads;
    }

    const templateLang = await captureCwaSource('de', 'en');
    assert.strictEqual(templateLang.length, 1, 'A CWA book with package metadata must translate');
    assert.strictEqual(templateLang[0].source_lang, 'German',
        'The EPUB package dc:language must win over leftover chapter markup');

    const noMarkup = await captureCwaSource('de', null);
    assert.strictEqual(noMarkup.length, 1,
        'A CWA book without chapter lang attributes must still be detected from its package');
    assert.strictEqual(noMarkup[0].source_lang, 'German');
}

async function assertCwaMutationRefreshesTextWithoutReplayingPluginWrites() {
    const mutationDom = new JSDOM('<!doctype html><body><div id="viewer"><iframe></iframe></div></body>', {
        url: 'https://books.example.test/read/42/epub', runScripts: 'dangerously'
    });
    mutationDom.window.BOOK_TRANSLATOR = {
        apiUrl: '/bt-api', authMode: 'cwa_session', credentials: 'same-origin', readerType: 'cwa'
    };
    mutationDom.window.localStorage.setItem('bt_prefetch', '0');
    mutationDom.window.requestAnimationFrame = cb => setTimeout(cb, 0);
    const frameDoc = mutationDom.window.document.querySelector('iframe').contentDocument;
    frameDoc.documentElement.lang = 'en';
    const calls = [];
    let resolveFirst;
    mutationDom.window.fetch = async (url, options) => {
        if (String(url).endsWith('/provider-policy')) {
            return { ok: true, status: 200, json: async () => ({
                primary: 'local', fallback: null, generation: '0123456789abcdef0123456789abcdef'
            }), headers: { get: () => null } };
        }
        const payload = JSON.parse(options.body);
        calls.push(payload);
        if (calls.length === 1) return new Promise(resolve => { resolveFirst = resolve; });
        return { ok: true, status: 200, json: async () => ({
            translations: payload.paragraphs.map(text => `new: ${text}`)
        }), headers: { get: () => null } };
    };
    const script = mutationDom.window.document.createElement('script');
    script.textContent = code;
    mutationDom.window.document.body.appendChild(script);
    await activateReader(mutationDom.window);
    // First discover a one-character node (not a translation candidate), then
    // turn it into prose through characterData only. This used to retain the
    // cached empty candidate list indefinitely.
    frameDoc.body.innerHTML = '<p id="source">x</p>';
    const paragraph = frameDoc.getElementById('source');
    paragraph.getBoundingClientRect = () => ({ width: 100, height: 20, left: 0, top: 0 });
    await wait(320);
    paragraph.firstChild.data = 'before edit';
    let deadline = Date.now() + 1500;
    while (calls.length < 1 && Date.now() < deadline) await wait(10);
    assert.strictEqual(calls[0].paragraphs[0], 'before edit',
        'CWA must rediscover a paragraph after a character-data-only source edit');
    paragraph.firstChild.data = 'after edit';
    await wait(320);
    resolveFirst({ ok: true, status: 200, json: async () => ({ translations: ['old response'] }), headers: { get: () => null } });
    deadline = Date.now() + 1500;
    while (calls.length < 2 && Date.now() < deadline) await wait(10);
    assert.strictEqual(calls[1].paragraphs[0], 'after edit',
        'A character-data source edit must invalidate its cached paragraph text');
    deadline = Date.now() + 1500;
    while (!paragraph.querySelector('.bt-translation') && Date.now() < deadline) await wait(10);
    assert.strictEqual(paragraph.querySelector('.bt-translation').textContent, 'new: after edit',
        'A stale response must never paint over revised source text');
    await wait(350);
    assert.strictEqual(calls.length, 2,
        'Plugin-owned translation rendering must not trigger another source scan');
    mutationDom.window.close();
}

async function assertProviderPolicyDeadlineFailsClosed() {
    const policyDom = new JSDOM('<!doctype html><body><div class="book-content" data-bt-book-language="en"><p>policy timeout text</p></div></body>', {
        url: 'https://kavita.example.test/library/7/series/42/book/99', runScripts: 'dangerously'
    });
    policyDom.window.BOOK_TRANSLATOR = {
        apiUrl: '/bt-api', authMode: 'reader_session', credentials: 'same-origin',
        readerType: 'kavita', readerVersion: '0.9.0.2', readerContractVersion: 'kavita-0.9.0.2-epub-v1',
        providerPolicyTimeoutMs: 100
    };
    policyDom.window.localStorage.setItem('bt_prefetch', '0');
    policyDom.window.requestAnimationFrame = cb => setTimeout(cb, 0);
    policyDom.window.document.documentElement.lang = 'en';
    policyDom.window.document.querySelector('p').getBoundingClientRect = () => ({ width: 100, height: 20, left: 0, top: 0 });
    let policyCalls = 0;
    let translations = 0;
    policyDom.window.fetch = async (url, options) => {
        if (String(url).endsWith('/provider-policy')) {
            policyCalls++;
            if (policyCalls === 1) return new Promise(() => {});
            return { ok: true, status: 200, json: async () => ({
                primary: 'local', fallback: null, generation: '0123456789abcdef0123456789abcdef'
            }), headers: { get: () => null } };
        }
        translations++;
        const payload = JSON.parse(options.body);
        return { ok: true, status: 200, json: async () => ({ translations: payload.paragraphs.map(() => 'translated') }), headers: { get: () => null } };
    };
    const script = policyDom.window.document.createElement('script');
    script.textContent = code;
    policyDom.window.document.body.appendChild(script);
    await activateReader(policyDom.window);
    await wait(180);
    assert.strictEqual(translations, 0, 'A hung provider-policy bootstrap must fail closed before /translate');
    policyDom.window.document.getElementById('bt-status').click();
    let deadline = Date.now() + 1200;
    while (translations < 1 && Date.now() < deadline) await wait(10);
    assert.strictEqual(translations, 1, 'Explicit reactivation may recover after a bounded policy failure');
    policyDom.window.close();
}

async function assertRenderedSameLocationReconcilesReplacementOnce() {
    const hookDom = new JSDOM('<!doctype html><body><div id="viewer"><iframe></iframe></div></body>', {
        url: 'https://books.example.test/read/42/epub', runScripts: 'dangerously'
    });
    hookDom.window.BOOK_TRANSLATOR = { apiUrl: '/bt-api', authMode: 'cwa_session', readerType: 'cwa' };
    hookDom.window.localStorage.setItem('bt_prefetch', '0');
    hookDom.window.requestAnimationFrame = cb => setTimeout(cb, 0);
    const frame = hookDom.window.document.querySelector('iframe');
    const chapter = frame.contentDocument;
    chapter.documentElement.lang = 'en';
    chapter.body.innerHTML = '<p>same location original</p>';
    chapter.querySelector('p').getBoundingClientRect = () => ({ width: 100, height: 20, left: 0, top: 0 });
    const hooks = {};
    hookDom.window.reader = { rendition: {
        currentLocation: () => ({ start: { cfi: 'epubcfi(/6/2!/4/2)' } }),
        on: (name, callback) => { hooks[name] = callback; }
    } };
    const calls = [];
    hookDom.window.fetch = async (url, options) => {
        if (String(url).endsWith('/provider-policy')) return { ok: true, status: 200, json: async () => ({
            primary: 'local', fallback: null, generation: '0123456789abcdef0123456789abcdef'
        }), headers: { get: () => null } };
        const payload = JSON.parse(options.body);
        calls.push(payload);
        return { ok: true, status: 200, json: async () => ({ translations: payload.paragraphs.map(() => 'translated') }), headers: { get: () => null } };
    };
    const script = hookDom.window.document.createElement('script');
    script.textContent = code;
    hookDom.window.document.body.appendChild(script);
    await activateReader(hookDom.window);
    let deadline = Date.now() + 1000;
    while (calls.length < 1 && Date.now() < deadline) await wait(10);
    hooks.relocated({ start: { cfi: 'epubcfi(/6/2!/4/2)' } });
    await wait(80);
    assert.strictEqual(calls.length, 1, 'Duplicate relocated events must not replay admitted work');
    chapter.documentElement.innerHTML = '<head></head><body><p>same location replacement</p></body>';
    chapter.querySelector('p').getBoundingClientRect = () => ({ width: 100, height: 20, left: 0, top: 0 });
    hooks.rendered();
    deadline = Date.now() + 1000;
    while (!calls.some(payload => payload.paragraphs.includes('same location replacement')) && Date.now() < deadline) await wait(10);
    assert(calls.some(payload => payload.paragraphs.includes('same location replacement')),
        'A rendered-only replacement at the same CFI must reconcile without waiting forever for relocated');
    hookDom.window.close();
}

async function assertPluginChildrenDoNotHideTitleOrHeadingAnchor() {
    const titleDom = new JSDOM('<!doctype html><body><div id="viewer"><iframe></iframe></div></body>', {
        url: 'https://books.example.test/read/42/epub', runScripts: 'dangerously'
    });
    titleDom.window.BOOK_TRANSLATOR = { apiUrl: '/bt-api', authMode: 'cwa_session', readerType: 'cwa' };
    titleDom.window.localStorage.setItem('bt_prefetch', '0');
    titleDom.window.requestAnimationFrame = cb => setTimeout(cb, 0);
    const chapter = titleDom.window.document.querySelector('iframe').contentDocument;
    chapter.documentElement.lang = 'en';
    chapter.body.innerHTML = '<div class="title" id="title">Heading text</div><a id="heading-link" href="#next">Heading anchor</a>';
    chapter.querySelectorAll('#title,#heading-link').forEach(node => {
        node.getBoundingClientRect = () => ({ width: 100, height: 20, left: 0, top: 0 });
    });
    let cfi = 'epubcfi(/6/2!/4/2)';
    const hooks = {};
    titleDom.window.reader = { rendition: {
        currentLocation: () => ({ start: { cfi, href: '/chapter.xhtml' } }), on: (name, callback) => { hooks[name] = callback; }
    } };
    const payloads = [];
    titleDom.window.fetch = async (url, options) => {
        if (String(url).endsWith('/provider-policy')) return { ok: true, status: 200, json: async () => ({
            primary: 'local', fallback: null, generation: '0123456789abcdef0123456789abcdef'
        }), headers: { get: () => null } };
        const payload = JSON.parse(options.body);
        payloads.push(payload);
        return { ok: true, status: 200, json: async () => ({
            translations: payload.paragraphs.map(text => `ES: ${text}`)
        }), headers: { get: () => null } };
    };
    const script = titleDom.window.document.createElement('script');
    script.textContent = code;
    titleDom.window.document.body.appendChild(script);
    await activateReader(titleDom.window);
    let deadline = Date.now() + 1500;
    while (payloads.length < 2 && Date.now() < deadline) await wait(10);
    assert.strictEqual(payloads.flatMap(payload => payload.paragraphs).length, 2);
    assert(chapter.querySelector('#title > .bt-translation'));
    assert(chapter.querySelector('#heading-link > .bt-translation'));
    cfi = 'epubcfi(/6/2!/4/4)';
    hooks.relocated({ start: { cfi, href: '/chapter.xhtml' } });
    await wait(80);
    await activateReader(titleDom.window, 'translated');
    assert.strictEqual(chapter.querySelector('#title').textContent, 'ES: Heading text');
    assert.strictEqual(chapter.querySelector('#heading-link').textContent, 'ES: Heading anchor');
    assert.strictEqual(chapter.querySelector('#heading-link').getAttribute('href'), '#next');
    assert.strictEqual(payloads.flatMap(payload => payload.paragraphs).length, 2,
        'Cached title and anchor renders must not create extra provider work after relocated');
    await activateReader(titleDom.window, 'off');
    assert.strictEqual(chapter.querySelector('#title').textContent, 'Heading text');
    assert.strictEqual(chapter.querySelector('#heading-link').textContent, 'Heading anchor');
    assert.strictEqual(chapter.querySelector('#heading-link').getAttribute('href'), '#next');
    titleDom.window.close();
}

async function assertCalibreTocAnchorsRemainDistinctFromProseLinks() {
    const tocDom = new JSDOM('<!doctype html><body><div id="viewer"><iframe></iframe></div></body>', {
        url: 'https://books.example.test/read/42/epub', runScripts: 'dangerously'
    });
    tocDom.window.BOOK_TRANSLATOR = { apiUrl: '/bt-api', authMode: 'cwa_session', readerType: 'cwa' };
    tocDom.window.localStorage.setItem('bt_prefetch', '0');
    tocDom.window.requestAnimationFrame = cb => setTimeout(cb, 0);
    const chapter = tocDom.window.document.querySelector('iframe').contentDocument;
    chapter.documentElement.lang = 'en';
    chapter.body.innerHTML = `<div class="calibre1" id="toc"><ul>
      <li class="calibre5"><a id="toc-one" class="feed" href="#one">First chapter</a></li>
      <li class="calibre5"><a id="toc-two" class="feed" href="#two">Second chapter</a></li>
    </ul></div><p id="prose">Read <a id="prose-link" href="#prose">this prose link</a>.</p>
    <div id="leaf-prose">Leaf <a id="leaf-link" href="#leaf">prose link</a>.</div>
    <div id="header-wrapper"><header>Contents</header><a id="header-link" href="#header">Header entry</a></div>`;
    chapter.querySelectorAll('a,p,div').forEach(node => {
        node.getBoundingClientRect = () => ({ width: 100, height: 20, left: 0, top: 0 });
    });
    const payloads = [];
    tocDom.window.fetch = async (url, options) => {
        if (String(url).endsWith('/provider-policy')) return { ok: true, status: 200, json: async () => ({
            primary: 'local', fallback: null, generation: '0123456789abcdef0123456789abcdef'
        }), headers: { get: () => null } };
        const payload = JSON.parse(options.body);
        payloads.push(payload);
        return { ok: true, status: 200, json: async () => ({ translations: payload.paragraphs.map(text => `ES: ${text}`) }), headers: { get: () => null } };
    };
    const script = tocDom.window.document.createElement('script');
    script.textContent = code;
    tocDom.window.document.body.appendChild(script);
    await activateReader(tocDom.window);
    let deadline = Date.now() + 1500;
    while (payloads.flatMap(payload => payload.paragraphs).length < 5 && Date.now() < deadline) await wait(10);
    const requested = payloads.flatMap(payload => payload.paragraphs);
    assert.deepStrictEqual(requested.sort(), ['First chapter', 'Second chapter', 'Read this prose link.', 'Leaf prose link.', 'Header entry'].sort(),
        'Calibre TOC anchors must be selected once while prose links remain with their paragraph or leaf div');
    assert.strictEqual(chapter.querySelector('#toc').querySelectorAll('.bt-translation').length, 2,
        'The Calibre wrapper and list items must not become duplicate translation candidates');
    assert.strictEqual(chapter.querySelector('#toc-one').getAttribute('href'), '#one');
    assert.strictEqual(chapter.querySelector('#toc-two').getAttribute('href'), '#two');
    assert.strictEqual(chapter.querySelector('#leaf-prose > .bt-translation').textContent, 'ES: Leaf prose link.',
        'A prose leaf div must be translated once as a whole while its inline link stays intact');
    assert.strictEqual(chapter.querySelector('#leaf-link .bt-translation'), null,
        'A prose link in a leaf div must not become a duplicate candidate');
    assert.strictEqual(chapter.querySelector('#header-wrapper > .bt-translation'), null,
        'A structural wrapper must not become a translation candidate');
    assert(chapter.querySelector('#header-link > .bt-translation'),
        'An anchor below a structural wrapper must remain individually selectable');
    assert.strictEqual(chapter.querySelector('#header-link').getAttribute('href'), '#header');
    tocDom.window.close();
}

async function assertExportCountsChapterAndConfirmsPartial() {
    const exportLimits = {
        max_paragraphs: 500, max_total_chars: 1048576, max_title_chars: 200,
        max_paragraph_chars: 8000, max_content_bytes: 2097152,
    };
    // Source contract: export must snapshot the whole chapter, show counts
    // in an explicit dialog, and never POST a partial EPUB silently.
    assert(/function buildExportSnapshot\(\)/.test(code),
        'Export must snapshot the whole current chapter before deciding completeness');
    assert(/\.id = 'bt-export-dialog'/.test(code) && /data-export-action="download-partial"/.test(code)
        && /data-export-action="translate-missing"/.test(code),
        'Partial export must require an explicit confirmation dialog');
    assert(/exportSnapshotIsCurrent/.test(code),
        'Export must guard against stale navigation or chapter changes');

    const oversizedText = `Gamma oversized paragraph. ${'x'.repeat(7600)}`;
    const dom = new JSDOM(`<!DOCTYPE html><html><body>
      <main class="book-container">
        <div class="book-content" data-bt-book-language="en">
          <p id="alpha">Alpha paragraph.</p>
          <p id="beta">Beta paragraph.</p>
          <p id="gamma">${oversizedText}</p>
          <p id="delta">Delta paragraph.</p>
        </div>
      </main>
    </body></html>`, {
        url: 'https://kavita.example.test/library/7/series/42/book/99',
        runScripts: 'dangerously'
    });
    try {
        const win = dom.window;
        win.BOOK_TRANSLATOR = {
            apiUrl: '/bt-api', authMode: 'reader_session', credentials: 'same-origin',
            readerType: 'kavita', readerVersion: '0.9.0.2',
            readerContractVersion: 'kavita-0.9.0.2-epub-v1'
        };
        win.localStorage.setItem('bt_mode', 'bilingual');
        win.localStorage.setItem('bt_prefetch', '0');
        win.localStorage.setItem('bt_lang', 'Spanish');
        win.requestAnimationFrame = cb => setTimeout(cb, 0);
        const doc = win.document;
        const setRect = (id, top) => {
            doc.getElementById(id).getBoundingClientRect = () => ({
                width: 100, height: 20, left: 0, top
            });
        };
        setRect('alpha', 0);
        setRect('beta', 30);
        setRect('gamma', 5000);
        setRect('delta', 5000);
        const batchTexts = [];
        const exportPosts = [];
        const downloads = [];
        let betaAttempts = 0;
        win.URL.createObjectURL = () => 'blob:synthetic-export';
        win.URL.revokeObjectURL = () => {};
        win.HTMLAnchorElement.prototype.click = function () {
            downloads.push(this.download);
        };
        win.fetch = async (url, options) => {
            const path = String(url);
            if (path.endsWith('/provider-policy')) {
                return {
                    ok: true, status: 200,
                    json: async () => ({ primary: 'local', fallback: null, generation: '0123456789abcdef0123456789abcdef' }),
                    headers: { get: () => null }
                };
            }
            if (path.endsWith('/export/limits')) return { ok: true, status: 200, json: async () => exportLimits };
            if (path.endsWith('/export/epub')) {
                exportPosts.push(JSON.parse(options.body));
                return {
                    ok: true, status: 200,
                    blob: async () => ({ synthetic: true }),
                    json: async () => ({}),
                    headers: { get: () => null }
                };
            }
            if (path.includes('/glossary')) {
                return { ok: true, status: 200, json: async () => ({ entries: [] }), headers: { get: () => null } };
            }
            const payload = JSON.parse(options.body);
            batchTexts.push(...payload.paragraphs);
            return {
                ok: true, status: 200,
                json: async () => ({
                    translations: payload.paragraphs.map(text => {
                        if (text.startsWith('Beta paragraph.') && betaAttempts++ === 0) {
                            return '[TRANSLATION ERROR] synthetic failure';
                        }
                        return `ES: ${text}`;
                    })
                }),
                headers: { get: () => null }
            };
        };
        const script = doc.createElement('script');
        script.textContent = code;
        doc.body.appendChild(script);
        await activateReader(win);
        const alpha = doc.getElementById('alpha');
        const beta = doc.getElementById('beta');
        const delta = doc.getElementById('delta');
        let deadline = Date.now() + 4000;
        while (!(alpha.querySelector('.bt-translation') && betaAttempts === 1)
                && Date.now() < deadline) await wait(20);
        assert(alpha.querySelector('.bt-translation'),
            'The visible alpha paragraph must be translated before export');
        assert.strictEqual(betaAttempts, 1,
            'The visible beta paragraph must have failed exactly once');
        assert(!batchTexts.some(text => text.includes('Gamma oversized')),
            'Oversized paragraphs must never be sent to the provider');
        assert(!batchTexts.some(text => text.includes('Delta paragraph')),
            'Unvisited offscreen paragraphs must not be sent before export consent');

        const openExport = async () => {
            doc.getElementById('bt-gear').click();
            const button = doc.querySelector('[data-action="export-epub"]');
            assert(button, 'The settings menu must offer EPUB export');
            button.click();
            const dialogDeadline = Date.now() + 3000;
            let dialog = doc.getElementById('bt-export-dialog');
            while (!dialog && Date.now() < dialogDeadline) {
                await wait(20);
                dialog = doc.getElementById('bt-export-dialog');
            }
            assert(dialog, 'Partial export must open the confirmation dialog');
            return dialog;
        };

        let dialog = await openExport();
        assert(dialog.textContent.includes('1 of 4'),
            `Dialog must count the whole chapter (got: ${dialog.textContent})`);
        assert(dialog.textContent.includes('3 missing'),
            `Dialog must report the missing count (got: ${dialog.textContent})`);
        assert(dialog.textContent.includes('Oversized paragraphs') && dialog.textContent.includes(': 1'),
            `Dialog must explain oversized paragraphs (got: ${dialog.textContent})`);
        deadline = Date.now() + 2000;
        while (!dialog.contains(win.document.activeElement) && Date.now() < deadline) await wait(20);
        assert(dialog.contains(win.document.activeElement),
            'Opening the export dialog must move keyboard focus into it');
        assert.strictEqual(exportPosts.length, 0,
            'No EPUB may be downloaded before explicit partial confirmation');

        // Stale guard: editing the chapter while the dialog is open must
        // abort the download instead of exporting the confirmed snapshot.
        delta.textContent = 'Delta paragraph revised.';
        dialog.querySelector('[data-export-action="download-partial"]').click();
        deadline = Date.now() + 3000;
        while (!doc.getElementById('bt-toast')?.textContent.includes('Chapter changed')
                && Date.now() < deadline) await wait(20);
        assert(doc.getElementById('bt-toast').textContent.includes('Chapter changed'),
            'A changed chapter must cancel the stale export');
        assert.strictEqual(exportPosts.length, 0,
            'A stale snapshot must never reach the export endpoint');

        // Cancellation: no download and no paragraph text sent.
        dialog = await openExport();
        const batchesBeforeCancel = batchTexts.length;
        dialog.querySelector('[data-export-action="cancel"]').click();
        deadline = Date.now() + 3000;
        while (!doc.getElementById('bt-toast')?.textContent.includes('Export cancelled')
                && Date.now() < deadline) await wait(20);
        assert(doc.getElementById('bt-toast').textContent.includes('Export cancelled'),
            'Cancelling the dialog must be reported');
        assert.strictEqual(exportPosts.length, 0, 'Cancel must not download an EPUB');
        assert.strictEqual(batchTexts.length, batchesBeforeCancel,
            'Cancel must not send any paragraph text');

        // Completion requires explicit consent and excludes oversized text.
        dialog = await openExport();
        const translateButton = dialog.querySelector('[data-export-action="translate-missing"]');
        assert(translateButton && translateButton.textContent.includes('(2)'),
            'Translate-missing must disclose how many paragraphs will be sent');
        translateButton.click();
        deadline = Date.now() + 5000;
        let refreshed = doc.getElementById('bt-export-dialog');
        while (!(refreshed && refreshed.textContent.includes('3 of 4'))
                && Date.now() < deadline) {
            await wait(20);
            refreshed = doc.getElementById('bt-export-dialog');
        }
        assert(refreshed, `Completing missing paragraphs must return to the dialog (got: ${refreshed?.textContent})`);
        assert(batchTexts.some(text => text.includes('Beta paragraph.')),
            'The failed paragraph must be retried only after explicit consent');
        assert(batchTexts.some(text => text.includes('Delta paragraph revised.')),
            'The unvisited paragraph must be sent only after explicit consent');
        assert(!batchTexts.some(text => text.includes('Gamma oversized')),
            'Completing missing paragraphs must still exclude oversized text');
        assert.strictEqual(exportPosts.length, 0,
            'Translation consent alone must not download the still-partial EPUB');

        refreshed.querySelector('[data-export-action="download-partial"]').click();
        deadline = Date.now() + 3000;
        while (exportPosts.length === 0 && Date.now() < deadline) await wait(20);
        assert.strictEqual(exportPosts.length, 1,
            'Confirming must download exactly one partial EPUB');
        assert.deepStrictEqual(exportPosts[0].paragraphs, [
            'ES: Alpha paragraph.',
            'ES: Beta paragraph.',
            'ES: Delta paragraph revised.'
        ], 'Partial export must keep current document order and skip only the oversized paragraph');
        deadline = Date.now() + 3000;
        while (!downloads.some(name => name.includes('partial')) && Date.now() < deadline) await wait(20);
        assert(downloads.some(name => name.includes('partial')),
            `Partial downloads must be labelled partial (got: ${downloads.join(', ')})`);
        assert(doc.getElementById('bt-toast').textContent.includes('Partial EPUB downloaded')
            && doc.getElementById('bt-toast').textContent.includes('3 of 4'),
            'The completion toast must label the partial download with counts');
    } finally {
        dom.window.close();
    }

    // Complete chapters download directly; empty chapters report nothing
    // to export without opening a dialog or calling the endpoint.
    const runSimple = async (paragraphs, expectDialog, finishChapter = false) => {
        const simpleDom = new JSDOM(`<!DOCTYPE html><html><body>
          <main class="book-container"><div class="book-content" data-bt-book-language="en">
            ${paragraphs.map((text, i) => `<p id="p${i}">${text}</p>`).join('')}
          </div></main></body></html>`, {
            url: 'https://kavita.example.test/library/7/series/42/book/99',
            runScripts: 'dangerously'
        });
        const simplePosts = [];
        const simpleDownloads = [];
        const sent = [];
        let releaseVisible;
        const visibleResponse = new Promise(resolve => { releaseVisible = resolve; });
        try {
            const win = simpleDom.window;
            win.BOOK_TRANSLATOR = {
                apiUrl: '/bt-api', authMode: 'reader_session', credentials: 'same-origin',
                readerType: 'kavita', readerVersion: '0.9.0.2',
                readerContractVersion: 'kavita-0.9.0.2-epub-v1'
            };
            win.localStorage.setItem('bt_mode', 'bilingual');
            win.localStorage.setItem('bt_prefetch', '0');
            win.localStorage.setItem('bt_lang', 'Spanish');
            win.requestAnimationFrame = cb => setTimeout(cb, 0);
            win.URL.createObjectURL = () => 'blob:synthetic-export';
            win.URL.revokeObjectURL = () => {};
            win.HTMLAnchorElement.prototype.click = function () { simpleDownloads.push(this.download); };
            win.document.querySelectorAll('p').forEach((p, index) => {
                p.getBoundingClientRect = () => ({ width: 100, height: 20, left: 0, top: index && finishChapter ? 5000 : 0 });
            });
            win.fetch = async (url, options) => {
                const path = String(url);
                if (path.endsWith('/provider-policy')) {
                    return { ok: true, status: 200, json: async () => ({ primary: 'local', fallback: null, generation: '0123456789abcdef0123456789abcdef' }), headers: { get: () => null } };
                }
                if (path.endsWith('/export/limits')) return { ok: true, status: 200, json: async () => exportLimits };
                if (path.endsWith('/export/epub')) {
                    simplePosts.push(JSON.parse(options.body));
                    return { ok: true, status: 200, blob: async () => ({}), json: async () => ({}), headers: { get: () => null } };
                }
                if (path.includes('/glossary')) {
                    return { ok: true, status: 200, json: async () => ({ entries: [] }), headers: { get: () => null } };
                }
                const payload = JSON.parse(options.body);
                sent.push(...payload.paragraphs);
                if (finishChapter && sent.length === 1) await visibleResponse;
                return { ok: true, status: 200, json: async () => ({ translations: payload.paragraphs.map(text => `ES: ${text}`) }), headers: { get: () => null } };
            };
            const script = win.document.createElement('script');
            script.textContent = code;
            win.document.body.appendChild(script);
            await activateReader(win);
            if (finishChapter) {
                const deadline = Date.now() + 2000;
                while (!sent.length && Date.now() < deadline) await wait(10);
                assert.deepStrictEqual(sent, [paragraphs[0]]);
            } else if (paragraphs.length && !expectDialog) {
                const doneDeadline = Date.now() + 3000;
                while (win.document.querySelectorAll('.bt-translation').length < paragraphs.length
                        && Date.now() < doneDeadline) await wait(20);
            }
            win.document.getElementById('bt-gear').click();
            win.document.querySelector('[data-action="export-epub"]').click();
            if (finishChapter) {
                const dialogDeadline = Date.now() + 2000;
                while (!win.document.querySelector('[data-export-action="translate-missing"]')
                        && Date.now() < dialogDeadline) await wait(10);
                win.document.querySelector('[data-export-action="translate-missing"]').click();
                await wait(30);
                releaseVisible();
            }
            const postDeadline = Date.now() + 3000;
            while (simplePosts.length === 0
                    && !win.document.getElementById('bt-toast')?.textContent.includes('Nothing translated')
                    && win.document.getElementById('bt-export-dialog') === null
                    && Date.now() < postDeadline) await wait(20);
            if (!expectDialog && paragraphs.length) {
                const downloadDeadline = Date.now() + 3000;
                while (!simpleDownloads.length && Date.now() < downloadDeadline) await wait(20);
            }
            assert.strictEqual(Boolean(win.document.getElementById('bt-export-dialog')), expectDialog,
                expectDialog ? 'An empty translation must be explained before any download'
                    : 'A complete chapter must download without a confirmation dialog');
            return {
                sent,
                posts: simplePosts,
                downloads: simpleDownloads,
                toast: win.document.getElementById('bt-toast')?.textContent || '',
                dialogDownload: Boolean(win.document.querySelector('[data-export-action="download-partial"]')),
                dialogTranslate: Boolean(win.document.querySelector('[data-export-action="translate-missing"]'))
            };
        } finally {
            simpleDom.window.close();
        }
    };
    const complete = await runSimple(['One complete paragraph.', 'Two complete paragraph.'], false);
    assert.strictEqual(complete.posts.length, 1, 'A complete chapter must export on the menu action');
    assert(complete.downloads.some(name => name.includes('complete')),
        `Complete downloads must be labelled complete (got: ${complete.downloads.join(', ')})`);
    assert(complete.toast.includes('Complete EPUB downloaded') && complete.toast.includes('2 of 2'),
        'The completion toast must label the complete download with counts');
    const longChapter = Array.from({ length: 19 }, (_, i) => 'Chapter paragraph ' + i);
    const finished = await runSimple(longChapter, false, true);
    assert.deepStrictEqual(finished.sent, longChapter,
        'A visible response must not drop or duplicate off-screen chapter completion work');
    assert.strictEqual(finished.posts.length, 1);
    assert.deepStrictEqual(finished.posts[0].paragraphs, longChapter.map(text => 'ES: ' + text));
    const empty = await runSimple([], false);
    assert.strictEqual(empty.posts.length, 0, 'An empty chapter must not call the export endpoint');
    assert(empty.toast.includes('Nothing translated yet'),
        `An empty chapter must say there is nothing to export (got: ${empty.toast})`);
    const nothingTranslated = await runSimple(
        [`Oversized only paragraph. ${'x'.repeat(7600)}`], true);
    assert.strictEqual(nothingTranslated.posts.length, 0,
        'A chapter with nothing translated must not call the export endpoint');
    assert.strictEqual(nothingTranslated.dialogDownload, false,
        'A chapter with nothing translated must not offer a partial download');
    assert.strictEqual(nothingTranslated.dialogTranslate, false,
        'Oversized-only missing paragraphs must not offer a translation that cannot be sent');
}

async function runTest() {
    await require('./reader_modules')(code);
    console.log("Starting frontend assertions test...");
    await assertManagedLoaderContract();
    await assertLoaderPropagatesCompoundAssetVersion();
    
    // 1. Initial page load will trigger visible queue (1 chunk) then prefetch queue (3 chunks).
    // Let's provide a 429 response first for the visible request.
    fetchResponses.push({
        status: 429,
        body: {
            error: 'rate_limited', retry_after: 1,
            retry_safe: true, scope: 'api_admission'
        } // wait 1s
    });
    await activateReader(dom.window, 'translated');
    
    await wait(800);
    
    // Wait for the UI state to update after 429
    const btBar = dom.window.document.getElementById('bt-bar');
    const statusText = dom.window.document.getElementById('bt-status-text').textContent;
    
    console.log("Status text after 429:", statusText);
    assert(btBar.dataset.state === 'ratelimit', 'State should be ratelimit');
    // Copy is intentionally short (see i18n): "Waiting {n}s…". The point of this
    // assertion is that a 429 shows a benign waiting state, not a fatal error —
    // matched via the ratelimit state above plus the countdown text below.
    assert(/waiting/i.test(statusText) && !statusText.includes('Error'), 'Should show a benign waiting message, not a fatal error');
    assert(maxActiveFetches <= 1, 'Only one fetch active at a time');
    
    // Provide a valid response for when it resumes (for visible 1)
    fetchResponses.push({
        status: 200,
        body: { translations: ["Translated visible 1"] }
    });
    // Provide a valid response for visible 2
    fetchResponses.push({
        status: 200,
        body: { translations: ["Translated visible 2"] }
    });
    
    // Provide one bounded response for the remaining prefetch block
    fetchResponses.push({
        status: 200,
        body: { translations: [
            "Translated prefetch 1", "Translated prefetch 2",
            "Translated prefetch 3", "Translated prefetch 4"
        ] }
    });
    
    const timeBeforeResume = Date.now();
    await wait(3000); // Wait for the 1s retry_after + gap + all fetches to complete

    // The second and third fetch calls should happen AFTER the retry_after delay
    assert(fetchCalls.length >= 2, 'Queue should resume after 429');
    
    const delay = fetchCalls[1].time - fetchCalls[0].time;
    console.log("Delay before retry (ms):", delay);
    assert(delay >= 950, 'Retry-After delay should be honored approximately'); // >= 1000ms theoretically
    
    // Look at the bodies of the first few fetch calls to ensure visible happens before prefetch
    const call1Body = JSON.parse(fetchCalls[0].options.body); // was 429
    const call2Body = JSON.parse(fetchCalls[1].options.body); // visible 1 retry
    const call3Body = JSON.parse(fetchCalls[2].options.body); // visible 2
    
    assert(call1Body.paragraphs[0] === 'visible 1', 'First fetch should be visible 1');
    assert(call2Body.paragraphs[0] === 'visible 1', 'Second fetch (retry) should be visible 1');
    assert(call3Body.paragraphs[0] === 'visible 2', 'Third fetch should be visible 2');
    
    const allFetchedParagraphs = fetchCalls.map(c => JSON.parse(c.options.body).paragraphs).flat();
    
    fetchCalls.forEach((c, i) => {
        console.log(`Fetch ${i}:`, JSON.parse(c.options.body).paragraphs);
    });

    fetchCalls.forEach((c) => {
        const body = JSON.parse(c.options.body);
        assert(typeof body.book_id === 'string' && body.book_id.length > 0,
            'Every translation request must carry a bounded book cache scope');
        assert(typeof body.chapter_id === 'string' && body.chapter_id.length > 0,
            'Every translation request must carry a bounded chapter cache scope');
        assert.strictEqual(c.options.credentials, 'same-origin',
            'Cookie credentials must not be sent cross-origin without explicit opt-in');
        assert.strictEqual(body.allow_cloud_fallback, false,
            'Cloud fallback consent must be false unless the reader explicitly opts in');
    });
    
    // visible 1, visible 1, visible 2, prefetch 1, prefetch 2, prefetch 3, prefetch 4
    // We expect 7 paragraphs in total passed to fetch
    const uniqueParagraphs = new Set(allFetchedParagraphs);
    console.log("All fetched paragraphs:", allFetchedParagraphs);
    
    // Ensure no accidental duplicates beyond the retry
    const nonRetryParagraphs = allFetchedParagraphs.slice(1);
    const hasDups = new Set(nonRetryParagraphs).size !== nonRetryParagraphs.length;
    assert(!hasDups, 'There should be no duplicate translation blocks requested');
    
    assert(maxActiveFetches === 1, 'Never exceeded one active fetch');

    // An ambiguous transport failure must not automatically create duplicate
    // provider work. It remains failed until the user explicitly retries.
    const failedParagraph = iframeDoc.createElement('p');
    failedParagraph.textContent = 'network failure';
    failedParagraph.getBoundingClientRect = () => ({
        width: 100, height: 20, left: 0, top: 0
    });
    fetchResponses.push(new Error('synthetic network failure'));
    iframeDoc.querySelector('section').appendChild(failedParagraph);
    await wait(1800);
    const failureCalls = fetchCalls.filter(c =>
        JSON.parse(c.options.body).paragraphs.includes('network failure'));
    assert.strictEqual(failureCalls.length, 1,
        'Ambiguous transport failures must wait for an explicit user retry');
    assert.strictEqual(btBar.dataset.state, 'error',
        'Terminal transport failures must surface an actionable error state');

    // Regression guard for the status-bar flicker bug: the position-based
    // page-turn poll (every 350ms) used to run unconditionally, including
    // while a translation pass was actively inserting bilingual blocks --
    // which changes paragraph heights and can shift which element counts as
    // "first visible" with no real page turn. That false positive forced a
    // full newGeneration() reset (hides the status pill) immediately followed
    // by a fresh translateCurrentPage() (shows it again) on every poll tick
    // for as long as work was in progress -- visible as the status pill
    // blinking on/off rapidly. The fix gates that poll on genuinely being
    // idle; real navigation while work is in flight is still caught
    // immediately via the epub.js relocated/rendered hooks, which don't
    // depend on visual position. A full behavioral reproduction needs a
    // real layout engine (jsdom does not compute live reflow from DOM
    // changes), so this locks the source-level guard in place instead.
    assert(
        /if\s*\(\s*!isTranslating\s*&&\s*!isPrefetching\s*\)\s*\{[\s\S]{0,400}?getVisibleParagraphs/.test(code),
        'Page-turn poll must be gated on being idle (regression: status-bar flicker while translating)'
    );

    // Regression guard: "Translated" mode used to store only PLAIN TEXT of the
    // original and restore via textContent, permanently stripping the
    // paragraph's markup (italics/bold/links) when toggling back. The fix
    // keeps cloned DOM nodes in a WeakMap and restores them without reparsing
    // serialized EPUB markup through innerHTML.
    assert(
        /const originalContent = new WeakMap\(\)/.test(code)
            && /function restoreOriginal\(el\)/.test(code)
            && /originalContent\.set\(el,\s*fragment\)/.test(code)
            && /el\.replaceChildren\(/.test(code)
            && !/el\.innerHTML\s*=/.test(code),
        'Inline mode must restore cloned markup without an innerHTML parser sink'
    );

    assert(
        /let prefetchEnabled = storageGet\(['"]bt_prefetch['"]\) === ['"]1['"]/.test(code),
        'Whole-chapter prefetch must be explicit opt-in, not the default'
    );

    // Regression guard: ambiguous timeouts/network failures must never spawn a
    // second provider request automatically. Only admission-rejected 429s may
    // requeue, and those responses have a strict bound.
    assert(
        !/requeueForRetry/.test(code)
            && /function|const markBatchFailed/.test(code)
            && /requeueRateLimited/.test(code)
            && /BT_CLIENT_MAX_RATE_LIMIT_RESPONSES/.test(code),
        'Only bounded 429 admission retries may be automatic'
    );

    // Regression guard: the client safety-net timeout must be distinguishable
    // from a deliberate abort (mode/language/page change), so timeouts become
    // visible terminal failures while deliberate aborts discard stale work.
    assert(
        /btTimedOut/.test(code) && /'timeout'/.test(code) && /'aborted'/.test(code),
        'Timeout failures must be distinguished from deliberate aborts'
    );

    assert(
        /const PERSIST_CACHE = cfg\.persistCache === true/.test(code)
            && /function cacheKeyForText\(text/.test(code)
            && /function elementContextIds\(elements\)/.test(code)
            && /const contexts = elementContextIds\(elements\)/.test(code)
            && /scope\.book_id, scope\.chapter_id, elementContext, text/.test(code)
            && /BT_UI_VERSION, SOURCE_LANG, TARGET_LANG/.test(code)
            && !/BT_UI_VERSION, generation, SOURCE_LANG, TARGET_LANG/.test(code),
        'Persistent browser caching must be opt-in and keys must be context-scoped'
    );

    await assertProviderPolicyControls();
    await assertPrefetchDefaultsOff();
    await assertPositionControlsFollowTheInterfaceLanguage();
    await assertSourcePickerFollowsTheInterfaceLanguage();
    await assertStalePolicyIsRefetchedWithoutTranslationReplay();
    for (const test of Object.values(require('./reader_reliability'))) await test(code, loaderCode);
    await assertAmbiguous429IsTerminal();
    await assertConfiguredBatchSizeIsUsed();
    await assertSafe429RetryBoundSurvivesRediscovery();
    await assertVisibleWorkInterruptsPrefetchDelay();
    await assertFeedbackControls();
    await assertExportCountsChapterAndConfirmsPartial();
    await assertOfflineResilience();
    await assertLegacyReasoningCacheIsRefreshed();
    await assertLegacyIndexedDbIsPurged();

    const [tokenTransport, forwardedTransport, cwaTransport, consentedTransport] = await Promise.all([
        captureAuthTransport({ authMode: 'token', apiToken: 'browser-token' }),
        captureAuthTransport({ authMode: 'forwarded', apiToken: 'must-not-leak' }),
        captureAuthTransport({ authMode: 'cwa_session', sendCredentials: true }),
        captureAuthTransport({ authMode: 'cwa_session' }, true)
    ]);
    assert.strictEqual(tokenTransport.credentials, 'omit',
        'Token mode must omit CWA cookies');
    assert.strictEqual(tokenTransport.headers['X-BT-Token'], 'browser-token',
        'Token mode must send only its explicit compatibility token');
    assert.strictEqual(forwardedTransport.credentials, 'include',
        'Forwarded mode must present the SSO cookie to the same-origin identity edge');
    assert(!('X-BT-Token' in forwardedTransport.headers),
        'Forwarded mode must not leak an accidentally configured token');
    assert.strictEqual(cwaTransport.credentials, 'include',
        'Explicit cross-origin CWA-session mode must include its HttpOnly cookie');
    assert(!('X-BT-Token' in cwaTransport.headers),
        'CWA-session mode must not send a compatibility token');
    assert.strictEqual(JSON.parse(tokenTransport.body).allow_cloud_fallback, false,
        'A fresh reader must not consent to cloud fallback');
    assert.deepStrictEqual(JSON.parse(tokenTransport.body).provider_policy, {
        primary: 'local',
        fallback: 'remote',
        generation: '0123456789abcdef0123456789abcdef'
    }, 'Every official-reader translation must bind the current provider policy');
    assert.strictEqual(JSON.parse(consentedTransport.body).allow_cloud_fallback, true,
        'The explicit privacy control must consent only subsequent requests');
    assert(!/localStorage\.(?:getItem|setItem)\([^)]*cloud/i.test(code),
        'Cloud fallback consent must never persist across reader sessions');

    await assertKavitaSessionLoaderContract();
    await assertKavitaDirectLoaderContract('0.9.1.4', 'kavita-0.9.1.4-epub-v1');
    await assertKavitaDirectLoaderContract('0.9.2.0', 'kavita-0.9.2.0-epub-v1');
    await assertKavitaUnsupportedManagedConfigsAreRejected();
    await assertKavitaReaderAdapterContract('0.9.0.2', 'kavita-0.9.0.2-epub-v1');
    await assertKavitaReaderAdapterContract('0.9.2.0', 'kavita-0.9.2.0-epub-v1');
    await assertReaderSafetyAndLanguageResolution();
    await assertCwaUsesEpubPackageLanguage();
    await assertBookPreferencesFollowSpaNavigation();
    await assertManualSourceChoiceStaysWithItsBook();
    await assertSpaNavigationWaitsForDestinationContent();
    await assertEmptyPreviousBookCanActivateDestination();
    await assertCwaIframeLoadStaysDisconnectedWhenOff();
    await assertCwaMutationRefreshesTextWithoutReplayingPluginWrites();
    await assertProviderPolicyDeadlineFailsClosed();
    await assertRenderedSameLocationReconcilesReplacementOnce();
    await assertPluginChildrenDoNotHideTitleOrHeadingAnchor();
    await assertCalibreTocAnchorsRemainDistinctFromProseLinks();

    console.log("All assertions passed.");
    process.exit(0);
}

runTest().catch(err => {
    console.error("Test failed:", err);
    process.exit(1);
});
