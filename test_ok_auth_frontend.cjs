const {test}=require("node:test");
const assert=require("node:assert/strict");
const fs=require("node:fs");
const vm=require("node:vm");
const code=fs.readFileSync(__dirname+"/auth-client.js","utf8");
function fixture(payload) {
 const calls=[], redirects=[];
 const context={window:{sessionStorage:{getItem:k=>k==="forestfair_csrf_token"?"csrf":null},location:{assign:u=>redirects.push(u)}},Headers,URL,URLSearchParams,Event,fetch:async(url,opts)=>{calls.push({url,opts});return {ok:true,json:async()=>payload};}};
 vm.createContext(context);vm.runInContext(code,context);
 return {auth:context.window.ForestFairAuth,calls,redirects};
}
test("OK starts with existing backend and no browser token",async()=>{
 const {auth,redirects,calls}=fixture({});
 await auth.startOK();
 assert.deepEqual(redirects,["https://api.forest-fair.ru/api/auth/ok/start"]);
 assert.equal(calls.length,0);
});
test("OK explicit link uses CSRF and only trusted VK ID endpoint",async()=>{
 const {auth,calls,redirects}=fixture({ok:true,url:"https://id.vk.ru/authorize?provider=ok_ru"});
 await auth.startOK(true);
 assert.equal(calls[0].url,"https://api.forest-fair.ru/api/auth/ok/link");
 assert.equal(calls[0].opts.method,"POST");
 assert.equal(calls[0].opts.headers.get("X-CSRF-Token"),"csrf");
 assert.equal(calls[0].opts.credentials,"include");
 assert.equal(redirects.length,1);
 const bad=fixture({ok:true,url:"https://example.com/authorize"});
 await assert.rejects(bad.auth.startOK(true));
 assert.equal(bad.redirects.length,0);
});
test("availability is opt-in and both responsive pages have disabled-by-default control",async()=>{
 assert.equal(await fixture({ok:true,enabled:false}).auth.okLoginAvailable(),false);
 assert.equal(await fixture({ok:true,enabled:true}).auth.okLoginAvailable(),true);
 for(const file of ["index.htm","index.html"]){
  const html=fs.readFileSync(__dirname+"/"+file,"utf8");
  assert.match(html,/id="okLoginBtn"[^>]+display:none/);
  assert.match(html,/auth-client\.js\?v=ok-auth-1/);
  assert.match(html,/ForestFairAuth\.okLoginAvailable\(\)/);
 }
 assert.match(fs.readFileSync(__dirname+"/sw.js","utf8"),/auth-client\.js\?v=ok-auth-1/);
});
