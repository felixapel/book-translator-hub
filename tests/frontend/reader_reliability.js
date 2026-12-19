// Exercise the shipped classic scripts with controlled responses and reader events.
const assert = require('node:assert/strict');
const { JSDOM } = require('jsdom');

const limits = {
    max_paragraphs: 500, max_paragraph_chars: 8000, max_total_chars: 1048576,
    max_title_chars: 200, max_content_bytes: 2097152,
};
const config = {
    apiUrl: '/bt-api', authMode: 'reader_session', credentials: 'same-origin',
    readerType: 'kavita', readerVersion: '0.9.0.2', readerContractVersion: 'kavita-0.9.0.2-epub-v1',
};
const policy = { primary: 'local', fallback: null, generation: '0'.repeat(32) };
const reply = (data, status = 200) => ({ ok: status === 200, status, json: async () => data });
const flush = () => new Promise(resolve => setImmediate(resolve));

function windowForReader() {
    return new JSDOM('<title>📚Test</title><div class="book-content" data-bt-book-language="en"></div>', {
        url: 'https://reader.example.test/library/7/series/42/book/99',
        runScripts: 'outside-only', pretendToBeVisual: true
    }).window;
}

async function reader(code, test, count = 2, setup = () => {}) {
    const w = windowForReader();
    const d = w.document;
    try {
        const root = d.querySelector('.book-content');
        const fixture = {
            w, root, visible: 0, calls: [], exports: [], downloads: [], requests: [], reads: 0,
            find: selector => d.querySelector(selector),
            click: selector => d.querySelector(selector).click(),
            translate: texts => reply({ translations: texts.map(t => 'ES ' + t) }),
            limits: () => reply(limits),
            policy: () => reply(policy),
        };
        w.BOOK_TRANSLATOR = { ...config, targetLang: 'Spanish' };
        const interval = w.setInterval.bind(w);
        w.setInterval = (cb, ms, ...args) => {
            if (ms !== 350) return interval(cb, ms, ...args);
            fixture.tick = cb;
            return 34567;
        };
        for (let i = 0; i < count; i++) {
            const p = d.createElement('p');
            p.textContent = 'Paragraph ' + i;
            p.getBoundingClientRect = () => {
                fixture.reads++;
                return { top: i === fixture.visible ? 0 : 5000, left: 0, width: 100, height: 20 };
            };
            root.appendChild(p);
        }
        w.fetch = async (url, opts) => {
            fixture.requests.push({ url, opts });
            if (url.endsWith('/provider-policy')) return fixture.policy();
            if (url.endsWith('/export/limits')) return fixture.limits(opts);
            if (url.endsWith('/export/epub')) {
                fixture.exports.push(JSON.parse(opts.body));
                return { ok: true, status: 200, blob: async () => new w.Blob(['EPUB']) };
            }
            assert(url.endsWith('/translate/batch'));
            const texts = JSON.parse(opts.body).paragraphs;
            fixture.calls.push(texts);
            return fixture.translate(texts, opts.signal);
        };
        w.URL.createObjectURL = () => 'blob:synthetic';
        w.URL.revokeObjectURL = () => {};
        w.HTMLAnchorElement.prototype.click = function () { fixture.downloads.push(this.download); };
        setup(fixture);
        w.eval(code);
        await flush();
        await test(fixture);
    } finally {
        w.close();
    }
}

exports.terminalFailures = async code => {
    for (const status of [429, 503]) {
        await reader(code, async f => {
            const pending = Promise.withResolvers();
            f.translate = () => pending.promise;
            f.click('#bt-toggle');
            await flush();
            assert.equal(f.calls.length, 1);
            f.click('#bt-toggle');
            pending.resolve(reply({ scope: 'unknown' }, status));
            await flush();
            assert.equal(f.calls.length, 1, 'a mode change must not replay ' + status);
            f.w.dispatchEvent(new f.w.Event('offline'));
            f.w.dispatchEvent(new f.w.Event('online'));
            await flush();
            assert.equal(f.calls.length, 1, 'reconnection must keep terminal failures');
            f.click('[data-action="retry"]');
            await flush();
            assert.equal(f.calls.length, 2, 'explicit retry still works');
        });
    }
};

exports.offlineBeforeAndAfterSubmission = async code => {
    for (const duringPost of [true, false]) {
        const pending = Promise.withResolvers();
        await reader(code, async f => {
            if (duringPost) {
                f.translate = (_, signal) => {
                    signal.addEventListener('abort', () => pending.reject(new f.w.DOMException('offline', 'AbortError')));
                    return pending.promise;
                };
            }
            f.click('#bt-toggle');
            await flush();
            assert.equal(f.calls.length, Number(duringPost));
            f.w.dispatchEvent(new f.w.Event('offline'));
            await flush();
            f.policy = () => reply(policy);
            f.translate = () => reply({ translations: ['ES'] });
            f.w.dispatchEvent(new f.w.Event('online'));
            await flush();
            assert.equal(f.calls.length, 1, 'only unsent paragraphs may resume');
            assert.equal(!!f.find('.bt-translation'), !duringPost);
        }, 2, f => {
            if (!duringPost) f.policy = () => pending.promise;
        });
    }
};

exports.sessionDeadline = async code => reader(code, async f => {
    const renewal = Promise.withResolvers();
    let timeout;
    const schedule = f.w.setTimeout.bind(f.w);
    f.w.setTimeout = (cb, ms, ...args) => {
        if (ms === 90000) timeout = cb;
        return schedule(cb, ms, ...args);
    };
    f.w.__BT_REFRESH_SESSION = () => renewal.promise;
    f.translate = () => reply({}, 401);
    f.click('#bt-toggle');
    await flush();
    timeout();
    await flush();
    assert.equal(f.find('#bt-bar').dataset.state, 'error');
    renewal.resolve();
    await flush();
    assert.equal(f.calls.length, 1, 'late refresh must not replay timed-out text');
});

exports.loaderDeadlines = async (_, loader) => {
    for (const stalled of ['config', 'session', 'json']) {
        const w = windowForReader();
        try {
            const pending = Promise.withResolvers();
            const timers = new Map();
            let sessions = 0;
            let signal;
            w.setTimeout = cb => { timers.set(cb, true); return cb; };
            w.clearTimeout = cb => timers.delete(cb);
            const payload = { status: 'ok', expires_in: 300, reader_type: 'kavita', reader_version: '0.9.0.2' };
            w.fetch = async (url, options) => {
                signal = options.signal;
                if (url === '/bt-config.json') return stalled === 'config' ? pending.promise : reply(config);
                sessions++;
                if (sessions > 1) return reply(payload);
                return stalled === 'json' ? { ok: true, json: () => pending.promise } : pending.promise;
            };
            w.console.error = () => {};
            w.eval(loader);
            await flush();
            assert.equal(timers.size, 1, 'a single active deadline must cover ' + stalled);
            for (const cb of [...timers.keys()]) cb();
            await flush();
            assert(signal.aborted);
            pending.resolve(stalled === 'json' ? payload : reply(stalled === 'config' ? config : payload));
            await flush();
            assert(!w.document.querySelector('script[src*="translator.js"]'));
            assert.equal(timers.size, 0, 'late responses cannot schedule renewal');
            if (stalled !== 'config') {
                await Promise.all([w.__BT_REFRESH_SESSION(), w.__BT_REFRESH_SESSION()]);
                assert.equal(sessions, 2, 'later consumers share one fresh exchange');
            }
        } finally { w.close(); }
    }
};

exports.kavitaPosition = async code => reader(code, async f => {
    f.root.lastElementChild.textContent = f.root.firstElementChild.textContent;
    f.click('#bt-toggle');
    await flush();
    f.reads = 0;
    for (let i = 0; i < 8; i++) f.tick();
    assert.equal(f.reads, 16, 'only one visibility scan per stationary tick');
    f.click('[data-action="export-epub"]');
    await flush();
    f.tick();
    f.tick();
    f.click('[data-export-action="download-partial"]');
    await flush();
    assert.equal(f.exports.length, 1, 'stationary polls must preserve export scope');
    f.visible = 1;
    f.tick();
    f.tick();
    await flush();
    assert.equal(f.calls.length, 2, 'a real page turn with equal text must still be detected');
});

exports.hostOwnership = async code => reader(code, async f => {
    const host = f.w.document.createElement('aside');
    host.innerHTML = '<div data-original-text="backup"><strong>Current</strong></div>' +
        '<span class="bt-feedback">host</span><span class="bt-translation">host</span>';
    f.w.document.body.appendChild(host);
    const markup = host.innerHTML;
    const strong = host.querySelector('strong');
    let clicks = 0;
    strong.onclick = () => clicks++;
    const other = f.root.lastElementChild;
    other.dataset.originalText = 'unrelated host value';
    const original = other.firstChild;
    const child = f.w.document.createElement('span');
    child.className = 'bt-feedback';
    child.textContent = 'Native control';
    f.root.firstElementChild.append(child);
    f.click('#bt-toggle');
    await flush();
    f.click('#bt-toggle');
    f.click('#bt-toggle');
    assert.equal(host.innerHTML, markup);
    assert.equal(host.querySelector('strong'), strong);
    strong.click();
    assert.equal(clicks, 1);
    assert.equal(other.firstChild, original);
    assert.equal(other.dataset.originalText, 'unrelated host value');
    assert.equal(child.parentElement, f.root.firstElementChild);
    assert(!child.hasAttribute('data-para-key'));
});

exports.exportPreflight = async code => {
    for (const [count, max] of [[499, 500], [500, 500], [501, 500], [501, 600], [3, 2]]) {
        await reader(code, async f => {
            f.limits = () => reply({ ...limits, max_paragraphs: max });
            f.click('#bt-toggle');
            await flush();
            f.click('[data-action="export-epub"]');
            await flush();
            const check = f.requests.find(r => r.url.endsWith('/export/limits'));
            assert(check, 'check active limits before offering completion');
            assert.equal(check.opts.cache, 'no-store');
            assert.equal(check.opts.credentials, 'same-origin');
            assert(!check.opts.body);
            assert.equal(!!f.find('[data-export-action="translate-missing"]'), count <= max);
            assert.equal(!!f.find('[data-export-action="translate-parts"]'), count > max);
            assert.equal(f.calls.length, 1, 'preflight cannot authorize additional translation');
            assert.equal(f.exports.length, 0);
            f.click('[data-export-action="cancel"]');
            await flush();
        }, count);
    }
};

exports.exportParts = async code => reader(code, async f => {
    f.limits = () => reply({ ...limits, max_paragraphs: 2, max_title_chars: 2 });
    f.click('#bt-toggle');
    await flush();
    f.click('[data-action="export-epub"]');
    await flush();
    f.click('[data-export-action="translate-parts"]');
    for (let i = 0; i < 50 && !f.find('[data-export-action="download-part"]'); i++) {
        await new Promise(resolve => setTimeout(resolve, 10));
    }
    assert.equal(f.exports.length, 0);
    for (let i = 1; i <= 2; i++) {
        f.click('[data-export-action="download-part"]');
        await flush();
        assert.equal(f.exports.length, i);
        assert.equal(f.downloads[i - 1], 'translation-complete-part-' + i + '-of-2.epub');
    }
    assert.deepEqual(f.exports.map(e => e.paragraphs), [['ES Paragraph 0', 'ES Paragraph 1'], ['ES Paragraph 2']]);
    assert(f.exports.every(e => e.title === '📚T'));
}, 3);

exports.exportWaitsForEveryBatch = async code => reader(code, async f => {
    f.limits = () => reply({ ...limits, max_paragraphs: 4 });
    f.click('#bt-toggle');
    await flush();
    f.click('[data-action="export-epub"]');
    await flush();
    const now = f.w.Date.now;
    let elapsed = 0;
    f.w.Date.now = () => now() + elapsed;
    const batches = [];
    f.translate = texts => {
        const pending = Promise.withResolvers();
        batches.push(() => pending.resolve(reply({ translations: texts.map(t => 'ES ' + t) })));
        return pending.promise;
    };
    f.click('[data-export-action="translate-parts"]');
    await flush();
    elapsed = 55000;
    batches[0]();
    await flush();
    assert.equal(batches.length, 2);
    elapsed = 95000; // Two individually timely requests can exceed one request deadline.
    await new Promise(resolve => setTimeout(resolve, 75));
    assert(!f.find('#bt-export-dialog'), 'no premature partial prompt during completion');
    batches[1]();
    await flush();
    assert(f.find('[data-export-action="download-part"]'));
    assert.equal(f.calls.flat().length, 8);
    f.click('[data-export-action="download-part"]');
    await flush();
    assert.equal(f.downloads.length, 1);
    f.w.history.pushState({}, '', '/library');
    f.w.dispatchEvent(new f.w.Event('bt:reader-route'));
    await flush();
    assert(!f.find('#bt-export-dialog'), 'a reader dialog cannot trap focus after navigation');
    assert.equal(f.exports.length, 1, 'leaving the reader must cancel the second download');
}, 8);

exports.exportDeadlineAndRetry = async code => reader(code, async f => {
    f.click('#bt-toggle');
    await flush();
    const renewal = Promise.withResolvers();
    f.w.__BT_REFRESH_SESSION = () => renewal.promise;
    f.limits = () => reply({}, 401);
    let expire;
    const schedule = f.w.setTimeout.bind(f.w);
    f.w.setTimeout = (cb, ms, ...args) => {
        if (ms === 12000) expire = cb;
        return schedule(cb, ms, ...args);
    };
    f.click('[data-action="export-epub"]');
    await flush();
    expire();
    await flush();
    assert.match(f.find('#bt-toast').textContent, /limit/i);
    renewal.resolve();
    await flush();
    const checks = () => f.requests.filter(r => r.url.endsWith('/export/limits')).length;
    assert.equal(checks(), 1, 'a late session renewal cannot retry the expired check');
    f.limits = () => reply({ ...limits, max_paragraph_chars: 10 });
    f.click('[data-action="export-epub"]');
    await flush();
    assert.equal(checks(), 2);
    assert.match(f.find('#bt-toast').textContent, /limit/i, 'an existing translation too large to export blocks completion');
    assert.equal(f.calls.length, 1);
    assert.equal(f.exports.length, 0);
});

exports.exportPayloadBoundaries = async code => {
    await reader(code, async f => {
        f.translate = () => reply({ translations: ['📚'.repeat(12)] });
        f.click('#bt-toggle');
        await flush();
        let caps = { ...limits, max_paragraph_chars: 12 };
        f.limits = () => reply(caps);
        const start = async () => { f.click('[data-action="export-epub"]'); await flush(); };
        await start();
        assert.equal(f.exports.length, 1, 'non-BMP characters count once');
        const bytes = Buffer.byteLength(JSON.stringify(f.exports[0]));
        caps.max_content_bytes = bytes;
        await start();
        assert.equal(f.exports.length, 2);
        caps.max_content_bytes--;
        await start();
        assert.equal(f.exports.length, 2, 'oversized UTF-8 body must never be posted');
        assert.match(f.find('#bt-toast').textContent, /limit/i);
        caps = { ...limits, max_paragraph_chars: 11 };
        await start();
        assert.equal(f.exports.length, 2, 'do not truncate a translated paragraph');
    }, 1);
    await reader(code, async f => {
        f.visible = 0;
        f.translate = () => reply({ translations: ['x'.repeat(513)] });
        f.limits = () => reply({ ...limits, max_total_chars: 1024 });
        f.click('#bt-toggle');
        await flush();
        f.visible = 1;
        f.tick();
        f.tick();
        await flush();
        f.click('[data-action="export-epub"]');
        await flush();
        assert(f.find('[data-export-action="download-part"]'), 'split on total character cap');
        assert.equal(f.exports.length, 0);
    });
};

exports.exportLimitsUnavailable = async code => {
    for (const failure of [reply({}, 404), reply({ ...limits, max_paragraphs: 0 })]) {
        await reader(code, async f => {
            f.limits = () => failure;
            f.click('#bt-toggle');
            await flush();
            f.click('[data-action="export-epub"]');
            await flush();
            assert(!f.find('[data-export-action="translate-missing"]'));
            assert.match(f.find('#bt-toast').textContent, /limit/i);
            assert.equal(f.exports.length, 0);
            assert.equal(f.calls.length, 1);
        });
    }
};

exports.exportCannotFitEvenOneParagraph = async code => reader(code, async f => {
    f.visible = -1;
    f.click('#bt-toggle');
    await flush();
    f.limits = () => reply({ ...limits, max_content_bytes: 64 });
    f.click('[data-action="export-epub"]');
    await flush();
    assert(!f.find('#bt-export-dialog'), 'do not ask to translate a chapter when even the metadata cannot fit');
    assert.match(f.find('#bt-toast').textContent, /limit/i);
    assert.equal(f.calls.length, 0);
    assert.equal(f.exports.length, 0);
});

exports.exportLimitsStale = async code => reader(code, async f => {
    const pending = Promise.withResolvers();
    f.limits = () => pending.promise;
    f.click('#bt-toggle');
    await flush();
    f.click('[data-action="export-epub"]');
    await flush();
    f.root.lastElementChild.textContent = 'New chapter';
    pending.resolve(reply(limits));
    await flush();
    assert(!f.find('#bt-export-dialog'));
    assert.equal(f.exports.length, 0);
    assert.equal(f.calls.length, 1);
});
