const {test}=require("node:test");
const assert=require("node:assert/strict");
const fs=require("node:fs");
const vm=require("node:vm");
const code=fs.readFileSync(__dirname+"/auth-client.js","utf8");
function fixture(payload,hash="") {
 const calls=[], redirects=[], history=[];
 const data=new Map([["forestfair_csrf_token","csrf"]]);
 const context={window:{sessionStorage:{getItem:k=>data.get(k)||null,setItem:(k,v)=>data.set(k,v),removeItem:k=>data.delete(k)},location:{assign:u=>redirects.push(u),hash,pathname:"/",search:""},history:{replaceState:(...a)=>history.push(a)},dispatchEvent:()=>{}},document:{title:"Forest Fair"},Headers,URL,URLSearchParams,Event,fetch:async(url,opts)=>{calls.push({url,opts});return {ok:true,json:async()=>payload};}};
 vm.createContext(context);vm.runInContext(code,context);
 return {auth:context.window.ForestFairAuth,calls,redirects,history,data};
}
test("login starts through backend only",async()=>{
 const {auth,redirects,calls}=fixture({});
 await auth.startYandex();
 assert.deepEqual(redirects,["https://api.forest-fair.ru/api/auth/yandex/start"]);
 assert.equal(calls.length,0);
});
test("link CSRF and endpoint allowlist",async()=>{
 const {auth,calls,redirects}=fixture({ok:true,url:"https://oauth.yandex.ru/authorize?response_type=code"});
 await auth.startYandex(true);
 assert.equal(calls[0].url,"https://api.forest-fair.ru/api/auth/yandex/link");
 assert.equal(calls[0].opts.method,"POST");
 assert.equal(calls[0].opts.headers.get("X-CSRF-Token"),"csrf");
 assert.equal(calls[0].opts.credentials,"include");
 assert.equal(redirects.length,1);
 for(const url of ["https://example.com/authorize","https://oauth.yandex.ru/other","http://oauth.yandex.ru/authorize"]){
  const bad=fixture({ok:true,url});
  await assert.rejects(bad.auth.startYandex(true));
  assert.equal(bad.redirects.length,0);
 }
});
test("link completes via me without ticket exchange",async()=>{
 const f=fixture({ok:true,user:{user_id:2,providers:["email","yandex"]}},"#yandex_linked=1");
 const user=await f.auth.completeTelegramOIDCRedirect();
 assert.equal(user.user_id,2);
 assert.equal(f.calls[0].url,"https://api.forest-fair.ru/api/auth/me");
 assert.equal(f.history.length,1);
});
test("login ticket removed before exchange, provider tokens never stored",async()=>{
 const f=fixture({ok:true,user:{user_id:3},csrf_token:"test-csrf",token:"not-for-browser-storage"},"#yandex_ticket=fake-ticket");
 assert.equal((await f.auth.completeTelegramOIDCRedirect()).user_id,3);
 assert.equal(f.history.length,1);
 assert.equal(f.calls[0].url,"https://api.forest-fair.ru/api/auth/yandex/exchange");
 assert.deepEqual(JSON.parse(f.calls[0].opts.body),{ticket:"fake-ticket"});
 assert.equal(f.data.has("forestfair_session_token"),false);
});
test("errors cleared, no exchange",async()=>{
 const f=fixture({},"#yandex_error=identity_conflict");
 await assert.rejects(f.auth.completeTelegramOIDCRedirect(),/Яндекс ID/);
 assert.equal(f.history.length,1); assert.equal(f.calls.length,0);
});
test("availability opt-in and official button both pages",async()=>{
 assert.equal(await fixture({ok:true,enabled:false}).auth.yandexLoginAvailable(),false);
 assert.equal(await fixture({ok:true,enabled:true}).auth.yandexLoginAvailable(),true);
 for(const file of ["index.htm","index.html"]){
  const html=fs.readFileSync(__dirname+"/"+file,"utf8");
  assert.match(html,/id="yandexLoginWrap"[^>]+display:none/);
  assert.match(html,/auth-client\.js\?v=yandex-auth-1/);
  assert.match(html,/ForestFairAuth\.yandexLoginAvailable\(\)/);
  assert.doesNotMatch(html,/id="okLoginBtn"/);
 }
 assert.match(fs.readFileSync(__dirname+"/sw.js","utf8"),/auth-client\.js\?v=yandex-auth-1/);
 assert.match(fs.readFileSync(__dirname+"/assets/icons/yandex.svg","utf8"),/<svg width="200" height="56"/);
});

test("link result without verified Yandex identity fails",async()=>{
 const f=fixture({ok:true,user:{user_id:2,providers:["email"]}},"#yandex_linked=1");
 await assert.rejects(f.auth.completeTelegramOIDCRedirect(),/привязку/);
});
test("reject ambiguous mixed callback",async()=>{
 const f=fixture({},"#yandex_ticket=a&vk_ticket=b");
 await assert.rejects(f.auth.completeTelegramOIDCRedirect(),/Некорректный/);
 assert.equal(f.calls.length,0);
});
test("restoring cart after link loads existing cart without guest merge",()=>{
 const source=fs.readFileSync(__dirname+"/cart-client.js","utf8");
 const code=source.slice(source.indexOf("function setCartAccount("),source.indexOf("function cartRequest("));
 const calls=[];
 const context={cartAccount:"restoring",cartEpoch:0,cartSnapshot:null,cartTask:null,cartMessage:"",openPicker:{},
 document:{getElementById:()=>({style:{},value:"",textContent:""})},
 renderCartState:()=>{},refreshCart:()=>calls.push("merge-eligible"),
 syncCart:path=>calls.push(path)};
 vm.createContext(context);vm.runInContext(code,context);
 context.setCartAccount({user_id:42},false);
 assert.deepEqual(calls,["/api/cart"]);
 context.setCartAccount({user_id:42},false);
 assert.equal(calls.length,1);
 context.setCartAccount({user_id:43});
 assert.equal(calls[1],"merge-eligible");
});
