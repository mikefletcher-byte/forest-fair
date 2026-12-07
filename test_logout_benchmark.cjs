// Isolated regression tests: no network, real credentials or browser dependencies.
const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const root = __dirname;
const source = fs.readFileSync(path.join(root, 'auth-client.js'), 'utf8');
const TOKEN = 'forestfair_session_token';
const META = 'forestfair_session_meta';
const CSRF = 'forestfair_csrf_token';
const original = new Map([
  [TOKEN, 'synthetic-bearer'],
  [META, JSON.stringify({user:{user_id:42,display_name:'Test'},session_id:7,expires_at:4102444800})],
  [CSRF,'synthetic-csrf'],
]);
function deferred() {
  let resolve,reject;
  const promise=new Promise((res,rej)=>{resolve=res;reject=rej;});
  return {promise,resolve,reject};
}
function response(status,body) {
  return {status,ok:status>=200&&status<300,json:async()=>body};
}
function setup(fetch) {
  const values = new Map(original);
  const events=[];
  const storage={
    getItem:k=>values.has(k)?values.get(k):null,
    setItem:(k,v)=>values.set(k,String(v)),
    removeItem:k=>values.delete(k),
  };
  const window={sessionStorage:storage,dispatchEvent:event=>events.push(event.type)};
  vm.runInNewContext(source,{window,Headers,Event,fetch,URLSearchParams});
  return {auth:window.ForestFairAuth,values,events};
}
function stillSignedIn(x) {
  assert.equal(x.auth.isSignedIn(),true);
  assert.deepEqual([...x.values],[...original]);
  assert.deepEqual(x.events,[]);
}
test('client: successful logout clears local state, sends credentials and CSRF',async()=>{
  let request;
  const x=setup(async (url,options)=>{
    request={url,options};
    return response(200,{ok:true});
  });
  assert.equal(await x.auth.logout(),true);
  assert.equal(request.url,'https://api.forest-fair.ru/api/auth/logout');
  assert.equal(request.options.method,'POST');
  assert.equal(request.options.credentials,'include');
  assert.equal(request.options.headers.get('X-CSRF-Token'),'synthetic-csrf');
  assert.equal(x.auth.isSignedIn(),false);
  assert.equal(x.values.size,0);
  assert.deepEqual(x.events,['forestfair:session-ending','forestfair:session-ended']);
});
test('client: pending request must not announce confirmed logout',async()=>{
  const d=deferred();
  const x=setup(()=>d.promise);
  const result=x.auth.logout();
  try {stillSignedIn(x);}
  finally {d.resolve(response(200,{ok:true}));await result;}
});
for(const [name,fetch] of [
  ['network error',async()=>{throw new Error('offline');}],
  ['CSRF rejection',async()=>response(403,{ok:false,error:'csrf_detected'})],
  ['server error',async()=>response(503,{ok:false,error:'authentication_unavailable'})],
  ['malformed response',async()=>({ok:true,status:200,json:async()=>{throw new Error('invalid JSON');}})],
  ['unconfirmed revocation',async()=>response(200,{ok:false})],
]) {
  test('client: '+name+' rejects without clearing session or sending logout events',async()=>{
    const x=setup(fetch);
    await assert.rejects(x.auth.logout());
    stillSignedIn(x);
  });
}
test('client: failed attempt can be retried successfully',async()=>{
  let attempts=0;
  const x=setup(async()=>{
    if(++attempts===1)throw new Error('offline');
    return response(200,{ok:true});
  });
  await assert.rejects(x.auth.logout());
  stillSignedIn(x);
  assert.equal(await x.auth.logout(),true);
  assert.equal(attempts,2);
  assert.equal(x.auth.isSignedIn(),false);
  assert.deepEqual(x.events,['forestfair:session-ending','forestfair:session-ended']);
});
function ui(file,logout) {
  const html=fs.readFileSync(path.join(root,file),'utf8');
  // Execute the actual handler in source and generated HTML with a minimal DOM.
  const match=html.match(/\basync\s+function\s+logoutForestFair\s*\(\s*\)\s*\{[\s\S]*?(?=\n\s*async\s+function\s+restoreAuthState\s*\()/);
  assert.ok(match,'Cannot find the logout handler in '+file);
  const button={disabled:false};
  const message={textContent:''};
  const state={button,message,uiChanges:[],opened:0,calls:0};
  const document={getElementById:id=>({authLogoutBtn:button,authModalMessage:message})[id]||null};
  const context=vm.createContext({
    document,
    ForestFairAuth:{logout:async()=>{state.calls++;return logout();}},
    setAuthUi:user=>state.uiChanges.push(user),
    openAuthModal:()=>state.opened++,
  });
  vm.runInContext(match[0],context);
  state.run=()=>vm.runInContext('logoutForestFair()',context);
  return state;
}
for(const file of ['index.htm','index.html']){
  test(file+': success disables the button in flight, ignores duplicate click, resets UI once',async()=>{
    const d=deferred();
    const x=ui(file,()=>d.promise);
    const first=x.run();
    let duplicate;
    try {
      assert.equal(x.button.disabled,true);
      duplicate=x.run();
      assert.equal(x.calls,1);
      assert.deepEqual(x.uiChanges,[]);
      assert.equal(x.opened,0);
    }finally{
      d.resolve(true);
      await first;
      if(duplicate)await duplicate;
    }
    assert.equal(x.button.disabled,false);
    assert.deepEqual(x.uiChanges,[null]);
    assert.equal(x.opened,1);
  });
  test(file+': failed logout keeps account UI, shows error and allows retry',async()=>{
    const d=deferred();
    const x=ui(file,()=>d.promise);
    const pending=x.run();
    try {assert.equal(x.button.disabled,true);}
    finally{d.reject(new Error('synthetic logout error'));await pending;}
    assert.equal(x.button.disabled,false);
    assert.deepEqual(x.uiChanges,[]);
    assert.equal(x.opened,0);
    assert.equal(x.message.textContent,'synthetic logout error');
  });
}
