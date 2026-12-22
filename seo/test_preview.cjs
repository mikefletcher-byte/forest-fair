// Run only on a loopback preview. Never sends a request to the production API.
const assert = require("node:assert/strict");
const { chromium } = require(process.env.PLAYWRIGHT_CORE || "playwright-core");
const base = new URL(process.env.FF_PREVIEW || "http://127.0.0.1:8796/");
assert.equal(base.hostname, "127.0.0.1");
const digits = s => Number(s.replace(/\D/g, ""));
(async () => {
  const b = await chromium.launch({executablePath:process.env.FF_BROWSER,headless:true});
  try {
    const p = await b.newPage({serviceWorkers:"block"});
    const errors = [];
    let user = false;
    p.on("pageerror", e=>errors.push(e.message));
    await p.route("**/*",route=>{
      const url = new URL(route.request().url());
      if (url.pathname === "/api/auth/me") return route.fulfill({json:user ? {ok:true,user:{user_id:91,display_name:"Тест"}} : {ok:true,user:null}});
      if (url.pathname === "/api/cart") return route.fulfill({json:{ok:true,cart:{items:[]}}});
      if (url.origin !== base.origin || route.request().method() !== "GET") return route.abort();
      return route.continue();
    });
    const map = await (await p.request.get(new URL("sitemap.xml",base).href)).text();
    const paths = [...map.matchAll(/<loc>https:\/\/forest-fair\.ru(.*?)<\/loc>/g)].map(m=>m[1]);
    assert.equal(new Set(paths).size,16);
    const titles = new Set(), descriptions = new Set(), offers = [];
    const goto = path => p.goto(new URL(path,base).href,{waitUntil:"load"});
    for (const path of paths) {
      assert.equal((await goto(path)).status(),200);
      titles.add(await p.title());
      descriptions.add(await p.locator('meta[name=description]').getAttribute("content"));
      assert.equal(await p.locator("h1").count(),1);
      assert.equal(await p.locator('link[rel=canonical]').getAttribute("href"),"https://forest-fair.ru"+path);
      assert.equal(await p.locator('link[rel=icon]').getAttribute("href"),"/favicon.png");
      const [data, site] = await p.locator('script[type="application/ld+json"]').evaluateAll(
        nodes => nodes.map(node => JSON.parse(node.textContent)));
      const directives = await p.locator('meta[name=robots]').evaluateAll(nodes=>nodes.map(el=>el.content).join(" "));
      assert(!/noindex/i.test(directives),path);
      for(const width of [320,390,768,1024,1360]){
        await p.setViewportSize({width,height:820});
        assert(await p.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),path+" width "+width);
      }
      if(path==="/") {
        assert.equal(data["@type"],"OnlineStore");
        assert.equal(site["@type"],"WebSite");
        assert.equal(site.publisher["@id"],data["@id"]);
        assert.equal(data.logo,"https://forest-fair.ru/icon-512.png");
        assert.equal(await p.locator('link[rel=apple-touch-icon]').getAttribute("href"),"/icon-192.png");
        assert.equal(data.hasShippingService["@id"],"https://forest-fair.ru/#shipping");
        assert.deepEqual(data.hasShippingService.shippingConditions.map(c =>
          [c.shippingDestination.addressCountry,c.orderValue.minValue,c.orderValue.maxValue,c.shippingRate.currency,c.shippingRate.value]),
          [["RU",0,4999.99,"RUB",500],["RU",5000,undefined,"RUB",0]]);
        assert(!data.geo && !data.hasMap);
        assert.equal(data.contactPoint.hoursAvailable.dayOfWeek.length,7);
        assert.equal(data.contactPoint.hoursAvailable.opens,"10:00");
        assert.equal(data.contactPoint.hoursAvailable.closes,"22:00");
        const verification = await p.locator('meta[name=yandex-verification]').evaluateAll(nodes=>nodes.map(el=>el.content));
        for (const id of ["a72c6a7d58c89d84","1ae3e3f5a4a771df"]) assert(verification.includes(id));
        assert.equal(data.telephone,"+79966364566");
        assert.deepEqual(data.sameAs,["https://vk.ru/forestfair70","https://t.me/ForestFair70"]);
        continue;
      }
      assert.equal(data[1]["@type"],"BreadcrumbList");
      if(path==="/catalog/chay/"){
        assert.equal(await p.locator("h1").innerText(),"Купить чай в Томске");
        assert.equal(await p.locator(".tiles .tile").count(),5);
        assert((await p.locator(".hero").innerText()).includes("доставкой по Томску"));
      }
      if(["/catalog/chay/","/catalog/gaba/","/catalog/puer/","/catalog/lisichki/"].includes(path)){
        assert.equal(await p.locator("#compare").count(),1);
        assert.equal(await p.locator('a[href="#compare"]').count(),1);
        assert.equal(await p.locator("#compare li").count(),await p.locator(".tiles .tile").count());
        const compared=await p.locator("#compare li a").evaluateAll(nodes=>nodes.map(n=>n.getAttribute("href")));
        assert.equal(new Set(compared).size,compared.length);
        for(const href of compared) assert(paths.includes(href),href);
      }
      if(path.startsWith("/products/")){
        const product = data[0];
        assert.equal(product.offers.shippingDetails,undefined);
        assert((await p.locator(".notes a").count())>=1);
        if(!product.sku.startsWith("lion_mane")){
          assert.equal(product.category["@type"],"CategoryCode");
          assert.equal(product.category.codeValue,product.sku.startsWith("chanterelle")?"6653":"2073");
        }
      }
      assert.equal(data[0]["@type"],path.startsWith("/products/")?"Product":"ItemList");
      const hrefs=await p.locator("a[href]").evaluateAll(els=>els.map(e=>e.getAttribute("href")));
      for (const href of hrefs) if(href.startsWith("/")) assert(paths.includes(href.split("#")[0]),href);
      assert(hrefs.includes("tel:+79966364566"));
      assert.deepEqual(await p.locator('#delivery a[href^="tel:"] ~ a').evaluateAll(nodes=>nodes.map(el=>el.href)),["https://vk.ru/forestfair70","https://t.me/ForestFair70"]);
      assert((await p.locator("#delivery").innerText()).includes("Путеец"));
      assert((await p.locator("#delivery").innerText()).includes("вынесем заказ"));
      assert(hrefs.includes("https://www.google.com/maps/search/?api=1&query=56.431874,85.0053231"));
      assert(hrefs.includes("https://yandex.ru/maps/?pt=85.0053231,56.431874,pm2rdm&z=18"));
      assert(!/boxberry|Яндекс Доставка|Самокат/i.test(await p.locator("#delivery").innerText()));
      await p.locator("img").evaluateAll(images=>Promise.all(images.map(img=>{
        img.loading="eager";
        return img.decode();
      })));
      const variants=await p.locator(".weights a").evaluateAll(els=>els.map(a=>[a.hash,a.querySelector("strong").textContent]));
      if (variants.length) {
        assert.equal(variants.length,3);
        assert.equal(Number(data[0].offers.price),digits(variants[0][1]));
        offers.push(...variants);
      }
    }
    assert.equal(titles.size,16);
    assert.equal(descriptions.size,16);
    assert.equal(offers.length,30);
    console.log("16 pages, metadata, structured data and 5 viewport widths OK");
    for(const width of [390,1360]){
      await p.setViewportSize({width,height:840});
      for (const [hash,price] of offers) {
        await goto("/catalog/chay/");
        await goto("/"+hash);
        const [,key,g] = hash.split("-");
        const input = p.locator("#input_"+key);
        assert.equal(await input.inputValue(),g);
        const preview = await p.locator("#preview_"+key).textContent();
        assert.equal(digits(preview.split(":").pop()),digits(price),hash);
        const rect=await p.locator(".card.editing").boundingBox();
        assert(rect.x>=0 && rect.x+rect.width<=width+1,hash+" overflow");
        assert.equal(await p.locator("#cartBadge").textContent(),"0");
      }
      console.log(width,"30 weights and price previews, no cart mutation OK");
    }
    await goto("/products/gaba-topaz/");
    await p.locator(".weights a").nth(1).click();
    await p.locator(".gram-done-btn").click();
    await p.waitForFunction(()=>document.querySelector("#cartBadge").textContent==="1");
    await goto("/catalog/gaba/");
    await p.locator(".btn").first().click();
    assert.equal(await p.locator("#input_gaba_tea").inputValue(),"50");
    assert.deepEqual(await p.evaluate(()=>JSON.parse(localStorage.forestfair_guest_cart_v1).items),{gaba_topaz:100});
    await p.evaluate(()=>localStorage.removeItem("forestfair_guest_cart_v1"));
    for (const hash of ["#buy-unknown","#buy-gaba_topaz-24","#buy-red_cap","#catalogGrid"]) {
      await goto("/catalog/chay/");
      await goto("/"+hash);
      assert.equal(await p.locator(".card.editing").count(),0);
    }
    user=true;
    await goto("/catalog/puer/");
    await goto("/#buy-puer_tea-357");
    await p.waitForFunction(()=>document.querySelector("#mastAccount").textContent==="Тест",{},{timeout:3500});
    await p.waitForLoadState("networkidle");
    assert.equal(await p.locator("#input_puer_tea").inputValue(),"357");
    assert.deepEqual(errors,[]);
    console.log("Guest cart, invalid links, signed-in mock and 357g selection OK");
  } finally { await b.close(); }
})().catch(err=>{console.error(err);process.exitCode=1;});
