// Run against preview_storefront_chat.py using locally installed playwright-core.
const {chromium,webkit} = require(process.env.PLAYWRIGHT_CORE || 'playwright-core');
const assert = require('node:assert/strict');
const out = process.env.FF_SCREENSHOTS || '.';
(async () => {
  const browser = await (process.env.FF_ENGINE === 'webkit' ? webkit : chromium).launch({executablePath:process.env.FF_BROWSER, headless:true});
  const context = await browser.newContext({viewport:{width:1366,height:768}});
  const page = await context.newPage();
  const errors = [];
  page.on('pageerror', e => errors.push(e.message));
  try {
    await page.goto(process.env.FF_PREVIEW || 'http://127.0.0.1:8778/', {waitUntil:'domcontentloaded'});
    await page.locator('.contacts-grid [data-short="Консультант"]').click();
    await page.getByText('ИИ-консультант', {exact:true}).waitFor();
    await page.locator('.ff-chat textarea').fill('Посоветуйте чай');
    await page.locator('.ff-chat-form button').click();
    await page.getByText('Габба Топаз даёт мягкий настой', {exact:false}).first().waitFor();
    await page.screenshot({path:out+'/chat-desktop.png'});
    await page.locator('#ffChatManager').click();
    await page.getByText('Ожидаем менеджера', {exact:true}).waitFor();
    await page.locator('#ffChatManager').click();
    await page.getByText('ИИ-консультант', {exact:true}).waitFor();
    await page.locator('#ffChatManager').click();
    await page.getByText('Ожидаем менеджера', {exact:true}).waitFor();
    const chatId = await page.evaluate(async () => (await (await fetch('/api/chat/session',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}',credentials:'include'})).json()).chat.id);
    const demoStatus = await page.evaluate(async id => (await fetch('/demo-manager',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({id})})).status, chatId);
    assert.equal(demoStatus,200);
    await page.getByText('Менеджер подключён', {exact:true}).waitFor({timeout:15000});
    await page.getByText('Это тестовый ответ менеджера', {exact:false}).waitFor({timeout:15000});
    await page.locator('#ffChatMin').click();
    await page.locator('.ff-chat-launch').click();
    await page.getByText('Посоветуйте чай', {exact:true}).waitFor();
    for (const width of [1366,1920,320,360,390,430]) {
      await page.setViewportSize({width,height:width>600?768:740});
      assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true, 'horizontal overflow '+width);
      assert.equal(await page.locator('.ff-chat-form button').isVisible(), true);
      if (width===390) await page.screenshot({path:out+'/chat-mobile.png'});
      console.log('PASS viewport '+width);
    }
    await page.setViewportSize({width:1366,height:768});
    await page.locator('#ffChatClose').click();
    await page.locator('.contacts-grid [data-short="Телефон"]').click();
    await page.locator('#ffPhoneTitle').waitFor();
    await page.screenshot({path:out+'/phone-desktop.png'});
    await page.locator('.ff-phone-copy').click();
    await page.getByText('Номер скопирован', {exact:true}).waitFor();
    assert.deepEqual(errors,[]);
    console.log('PASS guest, send, response, manager, cancel, minimize, restore, phone copy');
  } finally { await context.close(); await browser.close(); }
})().catch(error => {console.error(error);process.exit(1)});
