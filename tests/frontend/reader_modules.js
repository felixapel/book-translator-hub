// Load only the private factories from the single classic browser asset.
// No window, DOM, or network is installed for these contract tests.
const assert = require('node:assert/strict');
const vm = require('node:vm');

module.exports = async function readerModules(code) {
    const start = code.indexOf('    function createReaderAdapter(');
    const end = code.indexOf('    // End private reader modules', start);
    assert(start >= 0 && end > start, 'reader modules must be independently constructible');
    const {createReaderAdapter, createCacheIdentity, createRequestCoordinator, createReaderUiState} =
        vm.runInNewContext(code.slice(start, end) +
        '\n({createReaderAdapter, createCacheIdentity, createRequestCoordinator, createReaderUiState})',
        {AbortController, setTimeout, clearTimeout});

    const host = {location: {pathname: '/read/42'}, document: {querySelector: () => null}};
    const cwa = createReaderAdapter(host, {readerType: 'cwa', strict: true});
    assert.equal(cwa.bookScopeId(), '42');
    assert.equal(cwa.getReaderRoot(), null, 'the CWA page shell is never book content');
    const chapter = {body: {}, documentURI: 'chapter1'};
    host.document.querySelector = () => ({contentDocument: chapter});
    assert.equal(cwa.getReaderRoot(), chapter);
    assert.equal(cwa.currentChapterId(), 'chapter1');
    host.location.pathname = '/library/3/series/5/book/9';
    const kavita = createReaderAdapter(host, {readerType: 'kavita', strict: true});
    assert.equal(cwa.isSupportedReaderRoute(), false);
    assert.equal(kavita.currentBookId(), '3:5');
    assert.equal(kavita.bookScopeId(), '3:5:9');
    assert.equal(kavita.currentChapterId(), '9');
    host.location.pathname = '/library/3/series/5/book/10';
    assert.equal(kavita.bookScopeId(), '3:5:10');

    let revision = '0';
    const cache = createCacheIdentity({readerType: 'cwa', version: 'test',
        languages: () => ({source: 'English', target: 'Spanish'}),
        glossaryRevision: () => revision, translationScope: () => ({book_id: 1, chapter_id: 2})});
    const key = cache.cacheKeyForText('synthetic');
    assert.notEqual(key, cache.cacheKeyForText('synthetic', 'another element'));
    assert.notEqual(key, cache.cacheKeyForText('synthetic', undefined, {book_id: 1, chapter_id: 3}));
    revision = '1';
    assert.notEqual(key, cache.cacheKeyForText('synthetic'));

    const ui = createReaderUiState();
    assert.equal(ui.mode, 'off');
    for (const mode of ['bilingual', 'translated', 'off']) {
        assert.equal(ui.nextMode(), mode);
        ui.selectMode(mode);
    }
    assert.equal(ui.status({offline: true}), 'idle');
    ui.selectMode('bilingual');
    assert.equal(ui.status({sourceKnown: false, offline: true}), 'source-unknown');
    assert.equal(ui.status({sourceKnown: true, offline: true}), 'offline');

    let generation = 1;
    let route = 1;
    let refreshes = 0;
    let replies = 0;
    const requests = createRequestCoordinator({
        generation: () => generation, routeGeneration: () => route,
        bookScopeId: () => '42', readerBookIsCurrent: scope => scope === '42',
        refreshSession: () => async () => { refreshes++; }
    });
    const deny = async () => { replies++; return {status: 401}; };
    assert.equal((await requests.fetchWithSessionRefresh(deny)).status, 401);
    assert.deepEqual([refreshes, replies], [1, 2]);
    assert.equal(await requests.fetchWithSessionRefresh(deny, {beforeRetry: () => ++generation}), null);
    assert.equal(await requests.fetchWithSessionRefresh(deny, {userAction: true, beforeRetry: () => ++route}), null);
    assert.equal(replies, 4, 'suppress stale replays even on an A-B-A book return');
    const controller = requests.start();
    requests.cancel();
    assert(controller.signal.aborted);
    const settled = requests.start();
    requests.release(settled);
    requests.cancel();
    assert(!settled.signal.aborted);
};
