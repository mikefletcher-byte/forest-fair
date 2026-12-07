/* Forest Fair web consultant. Messages are inserted as text, never HTML. */
(() => {
  "use strict";
  const apiBase = /^(localhost|127\.0\.0\.1)$/.test(location.hostname) ? location.origin : "https://api.forest-fair.ru";
  const root = document.createElement("section");
  root.className = "ff-chat"; root.hidden = true; root.setAttribute("role","dialog"); root.setAttribute("aria-label","Онлайн-консультант Forest Fair");
  root.innerHTML = '<header class="ff-chat-head"><svg class="ff-icon" aria-hidden="true"><use href="./assets/icons/forest.svg#chat"></use></svg><div><strong>Forest Fair</strong><small id="ffChatStatus">Подключение…</small></div><button type="button" id="ffChatMin" aria-label="Свернуть">−</button><button type="button" id="ffChatClose" aria-label="Закрыть">×</button></header><div class="ff-chat-log" id="ffChatLog" aria-label="История переписки" aria-live="polite"></div><div class="ff-chat-error" id="ffChatThinking" role="status" hidden>Готовим ответ…</div><div class="ff-chat-error" id="ffChatError" role="status"></div><div class="ff-chat-actions"><button type="button" id="ffChatOlder" hidden>Ранее</button><button type="button" id="ffChatManager">Позвать менеджера</button><button type="button" id="ffChatNotify" hidden>Повторить уведомление</button><button type="button" id="ffChatMerge" hidden>Перенести гостевую переписку</button><button type="button" id="ffChatRetry" hidden>Повторить отправку</button><button type="button" id="ffChatClear">Очистить историю</button></div><div class="ff-chat-footer"><p>Не отправляйте пароли, коды подтверждения и платёжные данные.</p><form class="ff-chat-form"><textarea aria-label="Ваше сообщение" maxlength="800" rows="1" placeholder="Напишите ваш вопрос…" required></textarea><button type="submit" aria-label="Отправить">➤</button></form></div>';
  document.body.appendChild(root);
  const launch = document.createElement("button"); launch.type="button"; launch.className="ff-chat-launch"; launch.hidden=true; launch.textContent="Открыть чат"; document.body.appendChild(launch);
  const phone = document.createElement("div"); phone.className="ff-phone"; phone.hidden=true; phone.setAttribute("role","dialog"); phone.setAttribute("aria-modal","true"); phone.setAttribute("aria-labelledby","ffPhoneTitle");
  phone.innerHTML='<div class="ff-phone-box"><button type="button" class="ff-phone-close" aria-label="Закрыть">×</button><h2 id="ffPhoneTitle">Позвонить менеджеру</h2><p>Матвей<br><strong>+7 (996) 636-45-66</strong></p><button type="button" class="ff-phone-copy">Скопировать номер</button><a href="tel:+79966364566">Позвонить</a><p class="ff-phone-result" role="status"></p></div>'; document.body.appendChild(phone);
  const $ = id => document.getElementById(id);
  const log=$("ffChatLog"), status=$("ffChatStatus"), error=$("ffChatError"), older=$("ffChatOlder"), manager=$("ffChatManager"), merge=$("ffChatMerge"), retry=$("ffChatRetry"), input=root.querySelector("textarea"), form=root.querySelector("form");
  let chat=null, messages=new Map(), hasMore=false, epoch=0, controller=new AbortController(), timer=null, busy=false, pending=null, savedY=0, opener=null, managerAvailable=false, mergeOffer=isAuth();
  const labels={buyer:"Вы",ai:"Консультант",manager:"Менеджер",system:"Статус"};
  const modes={ai:"ИИ-консультант",pending:"Ожидаем менеджера",active:"Менеджер подключён",closed:"Обращение завершено · ИИ готов помочь"};
  function token(){try{return sessionStorage.getItem("forestfair_session_token") || ""}catch(e){return ""}}
  function isAuth(){try{if(window.ForestFairAuth&&typeof window.ForestFairAuth.isSignedIn==="function")return window.ForestFairAuth.isSignedIn();return Boolean(token()||sessionStorage.getItem("forestfair_session_meta"));}catch(e){return false;}}
  function identityChange(){ epoch++; controller.abort(); controller=new AbortController(); clearTimeout(timer); timer=null; chat=null; messages.clear(); pending=null; input.value=""; busy=false; log.replaceChildren(); error.textContent=""; retry.hidden=true; mergeOffer=isAuth(); merge.hidden=!mergeOffer; if(!root.hidden) start(); }
  window.addEventListener("forestfair:session-ended",identityChange);
  window.addEventListener("forestfair:session-changed",identityChange);
  window.addEventListener("forestfair:session-ending",()=>{epoch++;controller.abort();clearTimeout(timer);chat=null;messages.clear();log.replaceChildren();root.hidden=true;launch.hidden=true;unlock();});
  window.addEventListener("storage",e=>{if(e.key==="forestfair_session_token"||e.key==="forestfair_session_meta") identityChange()});
  async function api(path, body, expected=epoch){
    const headers={"Accept":"application/json"}; const auth=token(); if(auth) headers.Authorization="Bearer "+auth;
    if(body!==undefined) headers["Content-Type"]="application/json";
    const requestController=controller; let timedOut=false;
    const timeout=setTimeout(()=>{timedOut=true;requestController.abort()},30000);
    try {
      const response=await fetch(apiBase+"/api/chat/"+path,{method:body===undefined?"GET":"POST",headers,body:body===undefined?undefined:JSON.stringify(body),credentials:"include",cache:"no-store",signal:requestController.signal});
      const data=await response.json().catch(()=>({})); if(expected!==epoch) throw new DOMException("Stale","AbortError");
      if(!response.ok){const e=new Error(data.error||"unavailable"); e.status=response.status;e.retryAfter=response.headers.get("Retry-After");e.messageId=data.message_id;
        if(e.status===401){
          try{sessionStorage.removeItem("forestfair_session_token");}catch(_){}
          if(window.ForestFairAuth && typeof ForestFairAuth.me==="function") ForestFairAuth.me().catch(()=>{});
        }
        throw e;} return data;
    } catch(e) { if(timedOut && expected===epoch) throw new Error("timeout"); throw e; }
    finally {clearTimeout(timeout); if(requestController===controller && requestController.signal.aborted && expected===epoch) controller=new AbortController();}
  }
  function showError(e){
    if(e.name==="AbortError") return;
    if(e.status===401){error.textContent="Сессия истекла. Войдите снова.";return;}
    if(e.status===429){error.textContent="Слишком много запросов. Повторите через "+(e.retryAfter||"несколько")+" сек.";return;}
    if(e.status===404){chat=null;error.textContent="Диалог недоступен или срок его хранения истёк. Откройте чат заново.";return;}
    const map={manager_already_connected:"Менеджер уже подключился.",history_full:"История заполнена. Очистите её, чтобы начать новую.",web_chat_disabled:"Консультант временно отключён."};
    error.textContent=map[e.message] || (navigator.onLine?"Не удалось связаться с консультантом. Попробуйте ещё раз.":"Нет подключения к интернету. Проверьте сеть.");
  }
  function render(scroll){
    const atBottom=log.scrollHeight-log.scrollTop-log.clientHeight<80;
    const rows=[...messages.values()].sort((a,b)=>a.id-b.id);
    log.replaceChildren();
    rows.forEach(m=>{const el=document.createElement("article");el.className="ff-chat-msg "+(["buyer","manager","ai","system"].includes(m.role)?m.role:"system");
      const content=document.createElement("div");content.textContent=m.text; const meta=document.createElement("small");
      const time=new Date(m.created_at*1000);meta.textContent=(labels[m.role]||"Статус")+" · "+(isNaN(time)?"":time.toLocaleTimeString("ru-RU",{hour:"2-digit",minute:"2-digit"}))+(m.status==="processing"?" · готовим ответ":m.status==="failed"?" · не удалось ответить":"");el.append(content,meta);log.append(el);
    });
    if(!rows.length){const el=document.createElement("div");el.className="ff-chat-msg ai";el.textContent="Здравствуйте! Чем могу помочь?";log.append(el);}
    older.hidden=!hasMore; merge.hidden=!mergeOffer; retry.hidden=!pending || busy; $("ffChatThinking").hidden=!(busy && pending && chat && (chat.mode==="ai" || chat.mode==="closed")); status.textContent=chat?(modes[chat.mode]||"Консультант"):"Подключение…";
    if(chat && chat.mode==="pending" && chat.notice==="failed") status.textContent="Не удалось уведомить менеджера";
    $("ffChatNotify").hidden=!(chat && chat.mode==="pending" && chat.notice==="failed");
    $("ffChatNotify").disabled=busy;
    manager.textContent=chat&&chat.mode==="pending"?"Отменить ожидание":"Позвать менеджера";
    manager.hidden=!!chat&&chat.mode==="active";
    manager.disabled=busy||!chat||chat.mode==="active"||(!managerAvailable&&chat.mode!=="pending");
    form.querySelector("button").disabled=busy||!chat; if(scroll||atBottom) log.scrollTop=log.scrollHeight;
  }
  function apply(data, prepend=false){if(data.chat)chat=data.chat; if(data.messages)for(const m of data.messages){messages.set(m.id,m);if(pending && m.client_id===pending.client_id){pending=null;input.value=""}}if(data.chat&&data.chat.latest_buyer){const m=messages.get(data.chat.latest_buyer.id);if(m)m.status=data.chat.latest_buyer.status}if(prepend)hasMore=!!data.has_more;render(false)}
  async function start(){
    const n=epoch; busy=false; chat=null; messages.clear(); render(false); error.textContent=""; status.textContent="Подключение…";
    try {const s=await api("status",undefined,n); if(!s.enabled){status.textContent="Консультант временно недоступен";return}managerAvailable=s.manager_available;
      const session=await api("session",{},n);chat=session.chat;const data=await api(chat.id+"/history?limit=30",undefined,n);apply(data,true);render(true);schedule();
    }catch(e){showError(e);render(false)}
  }
  function schedule(){clearTimeout(timer);if(!root.hidden&&!document.hidden) timer=setTimeout(poll,4000)}
  async function poll(){if(root.hidden||document.hidden||!chat||busy)return schedule();const n=epoch;
    try{let more;do{const ids=[...messages.keys()];const after=ids.length?Math.max(...ids):0;const data=await api(chat.id+"/updates?after="+after+"&limit=30",undefined,n);apply(data);more=data.has_more&&data.messages.length>0}while(more&&n===epoch);error.textContent=""}catch(e){showError(e)}finally{schedule()}}
  async function action(fn){if(busy||!chat)return;controller.abort();controller=new AbortController();busy=true;render(false);const n=epoch;try{await fn(n)}catch(e){if(n===epoch)showError(e)}finally{if(n===epoch){busy=false;render(false);schedule()}}}
  form.addEventListener("submit",e=>{e.preventDefault();const text=input.value.trim();if(!text||pending)return;const bytes=new Uint8Array(16);crypto.getRandomValues(bytes);pending={text,client_id:Array.from(bytes,b=>b.toString(16).padStart(2,"0")).join("")};send()});
  function send(){action(async n=>{const current=pending;try{await api(chat.id+"/send",current,n);if(n!==epoch)return;pending=null;input.value="";error.textContent=""}catch(e){if(e.messageId){pending=null;input.value=""}throw e}finally{if(n===epoch&&chat){try{apply(await api(chat.id+"/history?limit=30",undefined,n),true)}catch(e){}}}})}
  retry.onclick=send;
  older.onclick=()=>action(async n=>{const ids=[...messages.keys()];if(!ids.length)return;const prev=log.scrollHeight;const top=log.scrollTop;apply(await api(chat.id+"/history?before="+Math.min(...ids)+"&limit=30",undefined,n),true);log.scrollTop=top+log.scrollHeight-prev});
  manager.onclick=()=>action(async n=>{const endpoint=chat.mode==="pending"?"cancel-manager":"manager";try{apply(await api(chat.id+"/"+endpoint,{},n))}catch(e){try{apply(await api(chat.id+"/case",undefined,n))}catch(_){}throw e}});
  $("ffChatNotify").onclick=()=>action(async n=>{apply(await api(chat.id+"/manager",{},n))});
  merge.onclick=()=>action(async n=>{if(!confirm("Перенести гостевую переписку в аккаунт?"))return;const data=await api("merge",{},n);messages.clear();chat=data.chat;mergeOffer=false;apply(await api(chat.id+"/history?limit=30",undefined,n),true)});
  $("ffChatClear").onclick=()=>action(async n=>{if(!confirm("Очистить историю переписки?"))return;await api(chat.id+"/clear",{},n);messages.clear();pending=null;chat=(await api("session",{},n)).chat;apply(await api(chat.id+"/history?limit=30",undefined,n),true)});
  function viewport(){if(!root.hidden && matchMedia("(max-width: 600px)").matches && window.visualViewport){root.style.top=window.visualViewport.offsetTop+"px";root.style.height=window.visualViewport.height+"px"}else{root.style.top="";root.style.height=""}}
  if(window.visualViewport){window.visualViewport.addEventListener("resize",viewport);window.visualViewport.addEventListener("scroll",viewport)}
  function lock(){if(matchMedia("(max-width: 600px)").matches){savedY=window.scrollY;document.body.style.top=-savedY+"px";document.body.classList.add("ff-chat-lock")}viewport()}
  function unlock(){root.style.top="";root.style.height="";if(document.body.classList.contains("ff-chat-lock")){document.body.classList.remove("ff-chat-lock");document.body.style.top="";window.scrollTo(0,savedY)}}
  function open(){opener=document.activeElement; if(typeof closeContactSheet==="function")closeContactSheet();launch.hidden=true;root.hidden=false;lock();input.focus();start()}
  function close(minimize){root.hidden=true;launch.hidden=!minimize;clearTimeout(timer);controller.abort();controller=new AbortController();epoch++;unlock();if(opener&&opener.focus)opener.focus()}
  $("ffChatClose").onclick=()=>close(false);$("ffChatMin").onclick=()=>close(true);launch.onclick=open;
  document.addEventListener("visibilitychange",()=>{if(document.hidden){clearTimeout(timer);controller.abort();controller=new AbortController();epoch++}else if(!root.hidden){start()}});
  document.addEventListener("click",e=>{const a=e.target.closest("a");if(!a)return;if(a.dataset.short==="Консультант"||a.getAttribute("href")==="#web-consultant"){e.preventDefault();open()}else if(a.getAttribute("href")==="tel:+79966364566"&&!phone.contains(a)&&!/Android|iPhone|iPad|iPod|Mobile/i.test(navigator.userAgent)){e.preventDefault();if(typeof closeContactSheet==="function")closeContactSheet();opener=a;phone.hidden=false;phone.querySelector("button").focus()}});
  phone.querySelector(".ff-phone-close").onclick=()=>{phone.hidden=true;if(opener)opener.focus()};
  phone.addEventListener("click",e=>{if(e.target===phone)phone.querySelector(".ff-phone-close").click()});
  phone.querySelector(".ff-phone-copy").onclick=async()=>{try{await navigator.clipboard.writeText("+79966364566");phone.querySelector(".ff-phone-result").textContent="Номер скопирован"}catch(e){phone.querySelector(".ff-phone-result").textContent="Не удалось скопировать. Выделите номер вручную."}};
  document.addEventListener("keydown",e=>{if(e.key==="Escape"){if(!phone.hidden)phone.querySelector(".ff-phone-close").click();else if(!root.hidden)close(false)}});
})();
