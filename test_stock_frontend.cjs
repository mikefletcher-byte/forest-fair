const {test}=require("node:test");
const assert=require("node:assert/strict");
const fs=require("node:fs");
const vm=require("node:vm");
const src=fs.readFileSync(__dirname+"/cart-client.js","utf8");
const change=src.slice(src.indexOf("async function changeCart("),src.indexOf("function cartLines("));
const lines=src.slice(src.indexOf("function cartLines("),src.indexOf("function cartMoney("));
const checkout=src.slice(src.indexOf("async function openCheckoutModal("),src.indexOf("async function submitFinalOrder("));
function fixture(account=null){
  const events=[];
  const context={cartAccount:account,cartTask:false,orderSubmitting:false,cartSnapshot:{revision:1,items:[]},
    guestDraft:{items:{chanterelle_1:1000}},cartGrams:{chanterelle_1:1000},
    getProductById:id=>({id,available:id!=="chanterelle_1",minGrams:1000,basePrice:4200,baseGrams:1000}),
    saveGuestCart:items=>events.push(["save",items]),renderCartState:()=>events.push(["render"]),
    syncCart:()=>{events.push(["network"]);return Promise.resolve(true)},openCart:()=>events.push(["cart"]),
    closeCart:()=>events.push(["close"]),openAuthModal:()=>events.push(["auth"]),
    calcItemPrice:()=>4200};
  vm.createContext(context);
  vm.runInContext(change+lines+checkout,context);
  return {context,events};
}
test("guest cannot add unavailable and can remove a saved line",async()=>{
  const {context:c,events}=fixture();
  assert.equal(await c.changeCart("chanterelle_1",1000),false);
  assert.equal(events.length,0);
  assert.equal(c.cartLines()[0].available,false);
  assert.equal(c.cartLines()[0].subtotal,null);
  await c.openCheckoutModal();
  assert.equal(events[0][0],"cart");
  assert.equal(await c.changeCart("chanterelle_1",0),true);
  assert.deepEqual(Object.keys(events.find(x=>x[0]==="save")[1]),[]);
});
test("authenticated client will not send an add request for unavailable",async()=>{
  const {context:c,events}=fixture("user");
  assert.equal(await c.changeCart("chanterelle_1",1000),false);
  assert.equal(events.length,0);
  assert.equal(await c.changeCart("chanterelle_1",0),true);
  assert.equal(events[0][0],"network");
});
