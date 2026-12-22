// Run with node test_pwa_install.cjs and playwright-core. All requests stay local.
const assert = require('node:assert/strict');
const path = require('node:path');
const { chromium, webkit } = require(process.env.PLAYWRIGHT_CORE || 'playwright-core');
const origin = 'https://forest-fair.ru';
const target = origin + '/?install=1';
const engine = process.env.FF_ENGINE === 'webkit' ? webkit : chromium;

(async () => {
    const browser = await engine.launch({ executablePath: process.env.FF_BROWSER, headless: true });
    const errors = [];
    async function check(name, {device, mode, suffix = '/'}, run) {
        const mobile = !!device;
        const context = await browser.newContext({
            viewport: mobile ? {width: 360, height: 640} : {width: 800, height: 680},
            hasTouch: mobile, isMobile: mobile, serviceWorkers: 'block',
            userAgent: device ? 'Mozilla/5.0 (' + device + ') AppleWebKit/605.1.15 Mobile' : undefined,
        });
        await context.route('**/*', route => {
            const url = new URL(route.request().url());
            if (suffix === '/?install=1' && url.hostname === 'telegram.org') errors.push(url.href);
            if (url.origin !== origin) return route.abort();
            if (url.pathname.startsWith('/api/')) return route.fulfill({ json: {ok:true, user:null} });
            if (url.pathname === '/') return route.fulfill({path:path.join(__dirname, 'index.html')});
            if (/^\/(assets\/[\w./-]+|[\w.-]+\.(js|png|ico|json))$/.test(url.pathname)) {
                return route.fulfill({ path:path.join(__dirname, url.pathname) });
            }
            return route.abort();
        });
        const page = await context.newPage();
        page.setDefaultTimeout(5000);
        page.on('pageerror', err => errors.push(err.message));
        await page.addInitScript(mode => {
            window.requests = [];
            window.prompts = 0;
            Object.defineProperty(navigator, 'install', {value:mode === 'direct' ? async () => { window.prompts++; } : undefined});
            window.sendPrompt = failed => {
                const event = new Event('beforeinstallprompt', {cancelable:true});
                event.prompt = async () => {
                    window.prompts++;
                    if (failed) throw new Error('expired');
                    return {outcome:'dismissed'};
                };
                window.dispatchEvent(event);
            };
            Object.defineProperty(navigator, 'clipboard', {value:{async writeText(value) {
                if (mode === 'android') throw new Error('denied');
                window.copied = value;
            }}});
            if (mode === 'standalone') Object.defineProperty(navigator, 'standalone', {value:true});
            if (mode === 'proxy') {
                window.TelegramWebviewProxy = {postEvent(type, data) {
                    window.requests.push([type, JSON.parse(data)]);
                }};
            } else if (mode === 'desktop') {
                Object.defineProperty(window, 'external', {value:{notify(data) { window.requests.push(JSON.parse(data)); }}});
            } else if (mode && !['missing','direct','standalone'].includes(mode)) {
                window.Telegram = {WebApp:{
                    platform: mode === 'broken' ? 'tdesktop' : mode,
                    openLink(url, options) {
                        if (mode === 'broken') throw new Error('blocked');
                        window.requests.push([url,options]);
                    }
                }};
            }
        }, mode);
        await page.goto(origin + suffix);
        const click = selector => mobile ? page.tap(selector) : page.click(selector);
        await run(page, click);
        assert.deepEqual(errors, []);
        if (process.env.FF_SCREENSHOTS && await page.isVisible('#pwaModal')) {
            await page.screenshot({animations:'disabled',path:path.join(process.env.FF_SCREENSHOTS, name+'.png')});
        }
        await context.close();
        console.log('PASS', name);
    }
    try {
        await check('android', {device:'Linux; Android 14; wv', mode:'android', suffix:'/#tgWebAppData=private'}, async (p, click) => {
            await click('#pwaInstallBtn');
            assert.deepEqual(await p.evaluate(()=>requests), [[target,{try_browser:'chrome'}]]);
            await click('#pwaOpenBrowserWrap button');
            assert.equal(await p.inputValue('#pwaUrl'), target);
            assert.ok(await p.isVisible('#pwaUrl'));
            const next = p.waitForEvent('popup');
            await click('#pwaBrowser');
            assert.equal((await next).url(), target);
            assert.equal(await p.evaluate(()=>requests.length), 1);
        });
        await check('desktop', {mode:'desktop'}, async (p, click) => {
            await click('#pwaInstallBtn');
            assert.deepEqual(await p.evaluate(()=>requests), [{eventType:'web_app_open_link',eventData:{url:target}}]);
            assert.ok(await p.isVisible('#pwaBrowser'));
            await click('#pwaOpenBrowserWrap button');
            assert.equal(await p.evaluate(()=>copied), target);
            await click('#pwaModal > div > .modal-back-btn');
            assert.ok(await p.isHidden('#pwaModal'));
            await click('#pwaInstallBtn');
        });
        await check('proxy', {device:'Android', mode:'proxy'}, async (p, click) => {
            await click('#pwaInstallBtn');
            assert.deepEqual(await p.evaluate(()=>requests), [['web_app_open_link',{url:target,try_browser:'chrome'}]]);
        });
        await check('unknown', {mode:'unknown', suffix:'/#tgWebAppPlatform=tdesktop'}, async (p, click) => {
            await click('#pwaInstallBtn');
            assert.deepEqual(await p.evaluate(()=>requests), [[target,{}]]);
            assert.ok(await p.isVisible('#pwaBrowser'));
        });
        for (const mode of ['broken', 'missing']) {
            await check(mode, {mode, suffix:mode === 'missing' ? '/#tgWebAppPlatform=tdesktop' : '/'}, async (p, click) => {
                const next = p.waitForEvent('popup');
                await click('#pwaInstallBtn');
                assert.equal((await next).url(), target);
                assert.ok(await p.isVisible('#pwaBrowser'));
            });
        }
        await check('unidentified', {mode:'unknown'}, async (p, click) => {
            await click('#pwaInstallBtn');
            assert.ok(await p.isVisible('#pwaTelegramHint'));
            const next = p.waitForEvent('popup');
            await click('#pwaBrowser');
            assert.equal((await next).url(), target);
            assert.deepEqual(await p.evaluate(()=>requests), []);
        });
        await check('iphone', {device:'iPhone', mode:'ios'}, async (p, click) => {
            await click('#pwaInstallBtn');
            assert.deepEqual(await p.evaluate(()=>requests), []);
            assert.match(await p.innerText('#pwaModalText'), /Поделиться.*На экран/);
            await click('#pwaBrowser');
            assert.deepEqual(await p.evaluate(()=>requests), [[target,{try_browser:'safari'}]]);
        });
        await check('safari', {device:'iPhone',suffix:'/?install=1'}, async p => {
            assert.match(await p.innerText('#pwaModalText'), /Домой/);
            assert.ok(await p.isHidden('#pwaBrowser'));
        });
        await check('direct', {mode:'direct',device:'Android',suffix:'/?install=1'}, async (p, click) => {
            await click('#pwaConfirm');
            assert.equal(await p.evaluate(()=>prompts), 1);
            assert.ok(await p.isHidden('#pwaModal'));
        });
        await check('prompt', {suffix:'/?install=1'}, async (p, click) => {
            assert.ok(await p.isVisible('#pwaModal'));
            assert.ok(await p.isHidden('#pwaManual div'));
            await click('#pwaManual summary');
            assert.ok(await p.isVisible('#pwaManual div'));
            await p.evaluate(()=>sendPrompt(false));
            assert.ok(await p.isHidden('#pwaManual'));
            assert.equal(await p.evaluate(()=>prompts), 0);
            await click('#pwaConfirm');
            assert.ok(await p.isHidden('#pwaModal'));
            await click('#pwaInstallBtn');
            assert.equal(await p.evaluate(()=>prompts), 1);
            assert.ok(await p.isHidden('#pwaConfirm'));
            await p.keyboard.press('Escape');
            await p.evaluate(()=>sendPrompt(true));
            await click('#pwaInstallBtn');
            assert.ok(await p.isVisible('#pwaModal'));
            await p.evaluate(()=>sendPrompt(false));
        });
        await check('browser', {mode:'unknown'}, async (p, click) => {
            await p.evaluate(()=>sendPrompt(false));
            await click('#pwaInstallBtn');
            assert.equal(await p.evaluate(()=>prompts), 1);
            assert.ok(await p.isHidden('#pwaModal'));
            await click('#pwaInstallBtn');
            assert.ok(await p.isHidden('#pwaBrowser'));
            await p.evaluate(()=>window.dispatchEvent(new Event('appinstalled')));
            assert.ok(await p.isHidden('#pwaModal'));
            assert.ok(await p.isHidden('#pwaInstallBtn'));
        });
        await check('standalone', {mode:'standalone',suffix:'/?install=1'}, async p => {
            assert.ok(await p.isHidden('#pwaInstallBtn'));
            assert.ok(await p.isHidden('#pwaModal'));
        });
    } finally { await browser.close(); }
})().catch(err => {console.error(err); process.exitCode = 1;});
