// Synthetic supported reader contracts. No live reader or provider is used.
async function configureKavita(page, onSession = () => {}) {
    await page.addInitScript(() => {
        localStorage.setItem('kavita-user', JSON.stringify({ token: 'e2e-kavita-access' }));
    });
    await page.route('**/bt-config.json', route => route.fulfill({ json: {
        apiUrl: '/bt-api', authMode: 'reader_session', credentials: 'same-origin',
        readerType: 'kavita', readerVersion: '0.9.1.4',
        readerContractVersion: 'kavita-0.9.1.4-epub-v1',
    } }));
    await page.route('**/bt-api/session', route => {
        onSession();
        return route.fulfill({
            headers: { 'Set-Cookie': 'bt-session=e2eopaque012345678901234567890123; Path=/; HttpOnly; SameSite=Strict' },
            json: { status: 'ok', expires_in: 300, reader_type: 'kavita', reader_version: '0.9.1.4' },
        });
    });
}

module.exports = { configureKavita };
