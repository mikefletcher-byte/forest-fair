// Storefront contact, mobile phone, cart and offline shell smoke checks.
const {chromium}=require(process.env.PLAYWRIGHT_CORE || 'playwright-core');
const assert=require('node:assert/strict');
(async()=>{
 const browser=await chromium.launch({executablePath:process.env.FF_BROWSER,headless:true});
 const ctx=await browser.newContext({viewport:{width:390,height:740},isMobile:true,hasTouch:true,userAgent:'Mozilla/5.0 (Linux; Android 13) AppleWebKit/537.36 Chrome/120.0.0.0 Mobile Safari/537.36'});
 const p=await ctx.newPage();
 try{
  await p.goto(process.env.FF_PREVIEW||'http://127.0.0.1:8782/',{waitUntil:'load'});
  assert.equal(await p.locator('.contacts-grid [data-short="Консультант"]').count(),1);
  assert.equal(await p.locator('#sheetLinks [data-short="Консультант"]').count(),1);
  assert.equal(await p.locator('#railLinks [data-short="Консультант"]').count(),1);
  assert.equal(await p.locator('a[href*="ForestFairTomsk_bot"]').count(),0);
  await p.evaluate(()=>document.addEventListener('click',e=>{if(e.target.closest('a[href^="tel:"]'))e.preventDefault()},true));
  await p.locator('.contacts-grid [data-short="Телефон"]').click();
  assert.equal(await p.locator('.ff-phone').isHidden(),true);
  assert.equal(await p.locator('.contacts-grid [data-short="Телефон"]').getAttribute('href'),'tel:+79966364566');
  await p.locator('#cartOpenBtn').click(); assert.equal(await p.locator('#cartDialog').isVisible(),true); await p.locator('#cartDialog button[aria-label]').first().click();
  await p.evaluate(()=>navigator.serviceWorker.ready);
  await p.reload({waitUntil:'load'});
  await ctx.setOffline(true);
  await p.reload({waitUntil:'domcontentloaded'});
  assert.equal(await p.locator('#catalogGrid').count(),1);
  console.log('PASS contacts, mobile tel, cart, PWA offline shell');
 }finally{await ctx.close();await browser.close()}
})().catch(e=>{console.error(e);process.exit(1)});
