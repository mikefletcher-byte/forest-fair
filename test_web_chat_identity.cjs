// Browser-level isolation checks against mocked chat endpoints.
const {chromium,webkit} = require(process.env.PLAYWRIGHT_CORE || 'playwright-core');
const assert = require('node:assert/strict');
(async()=>{
 const browser=await (process.env.FF_ENGINE === 'webkit' ? webkit : chromium).launch({executablePath:process.env.FF_BROWSER,headless:true});
 const page=await browser.newPage({viewport:{width:390,height:740},serviceWorkers:'block'});
 let merges=0, calls=[];
 await page.route("**/api/**", route=>route.fulfill({contentType:"application/json",body:JSON.stringify({ok:true,user:{id:"test"},cart:{items:[],version:0}})}));
 await page.route('**/api/chat/**',async route=>{
  const req=route.request(), url=new URL(req.url()), path=url.pathname.split('/').slice(3).join('/'), token=req.headers().authorization||'';
  const user=token.endsWith('accountA')?'A':token.endsWith('accountB')?'B':'guest';
  calls.push([path,user]);
  let body;
  if(path==='status') body={enabled:true,manager_available:true};
  else if(path==='session') body={chat:{id:user,mode:'ai'}};
  else if(path==='merge'){merges++;body={chat:{id:user,mode:'ai'}}}
  else if(path.endsWith('/history')){
   if(path.startsWith('A/'))await new Promise(r=>setTimeout(r,700));
   const who=path.split('/')[0];
   body={chat:{id:who,mode:'ai'},messages:[{id:who==='B'?2:1,role:'buyer',text:who==='B'?'<img src=x onerror=alert(1)>':who+' secret',created_at:1700000000,status:'done'}],has_more:false};
  } else if(path.endsWith('/send')) return route.fulfill({status:429,headers:{'Retry-After':'12'},contentType:'application/json',body:JSON.stringify({error:'rate_limited'})});
  else body={chat:{id:user,mode:'ai'},messages:[],has_more:false};
  try{await route.fulfill({contentType:'application/json',body:JSON.stringify(body)})}catch(e){}
 });
 try{
  await page.goto(process.env.FF_PREVIEW||'http://127.0.0.1:8778/',{waitUntil:'domcontentloaded'});
  await page.locator('.contacts-grid [data-short="Консультант"]').click();
  await page.getByText('guest secret').waitFor();
  await page.evaluate(()=>{sessionStorage.setItem('forestfair_session_token','accountA');window.dispatchEvent(new Event('forestfair:session-changed'))});
  await page.waitForFunction(()=>document.querySelector('#ffChatLog').textContent.indexOf('guest secret')===-1);
  await page.evaluate(()=>{sessionStorage.setItem('forestfair_session_token','accountB');window.dispatchEvent(new Event('forestfair:session-changed'))});
  await page.getByText('<img src=x onerror=alert(1)>',{exact:true}).waitFor();
  await page.waitForTimeout(900);
  assert.equal(await page.locator('#ffChatLog img').count(),0);
  assert.equal(await page.getByText('A secret').count(),0);
  assert.equal(merges,0);
  page.once('dialog',dialog=>dialog.accept());
  await page.locator('#ffChatMerge').click();
  try { await page.waitForFunction(()=>document.querySelector('#ffChatMerge').hidden, null, {timeout:5000}); } catch(e) { console.log("calls", calls, "status", await page.locator("#ffChatStatus").textContent(), "error", await page.locator("#ffChatError").textContent()); throw e; }
  assert.equal(merges,1);
  await page.locator('.ff-chat textarea').fill('Проверка лимита');
  await page.locator('.ff-chat-form button').click();
  await page.getByText('Слишком много запросов. Повторите через 12 сек.').waitFor();
  await page.evaluate(()=>window.dispatchEvent(new Event('forestfair:session-ending')));
  assert.equal(await page.locator('#ffChatLog').textContent(),'');
  console.log('PASS account isolation, stale request, XSS, explicit merge, rate limit, logout');
 }finally{await browser.close()}
})().catch(error=>{console.error(error);process.exit(1)});
