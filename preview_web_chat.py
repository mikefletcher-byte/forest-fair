"""Loopback QA preview with disposable storage and simulated external services."""

import argparse
import asyncio
import secrets
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from aiohttp import web

from auth_store import AuthStore
from cart import load_catalog
from web_chat_api import COOKIE, register_web_chat
from web_chat_store import ChatError


PAGE = '''<!doctype html>
<html lang="ru">
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Forest Fair · Проверка веб-чата</title>
<style>
  *{box-sizing:border-box} body{margin:0;background:#f1f5ef;color:#173628;font:16px/1.5 system-ui,sans-serif}
  main{width:min(100%,52rem);margin:auto;padding:clamp(1rem,4vw,2.5rem);display:grid;gap:1rem}
  h1{font-size:clamp(1.5rem,4vw,2.1rem);margin:0} header p{margin:.25rem 0 0;color:#415a4a}
  #chat{display:grid;align-content:start;gap:.75rem;min-height:14rem;max-height:46vh;overflow:auto;
      padding:1rem;background:#fff;border:1px solid #becdc2;border-radius:1rem}
  article{max-width:90%;padding:.55rem .85rem;background:#e8f1ea;border-radius:.75rem;overflow-wrap:anywhere;white-space:pre-wrap}
  article.buyer{justify-self:end;background:#184a34;color:#fff} article.manager{background:#fff0d6}
  article.system{justify-self:center;background:#f3f5f2} article strong{display:block;font-size:.8rem}
  form,.actions{display:flex;flex-wrap:wrap;gap:.6rem} label{width:100%;font-weight:600}
  input{flex:1;min-width:0;width:100%;padding:.65rem .75rem;border:1px solid #7d9787;border-radius:.6rem;font:inherit}
  button{font:inherit;border:1px solid #184a34;background:white;color:#184a34;border-radius:.6rem;padding:.6rem .9rem;cursor:pointer}
  button[type=submit]{background:#184a34;color:white} button:disabled{opacity:.55;cursor:default}
  #status,#error{margin:0;min-height:1.5rem} #error{color:#8e2b21}
  @media(max-width:440px){form button,.actions button{flex:1 1 auto}article{max-width:100%}#chat{padding:.75rem}}
</style>
<main>
 <header><h1>Проверка веб-чата Forest Fair</h1><p>Локальный деморежим с тестовыми ответами.</p></header>
 <p id="status" role="status">Подключение…</p>
 <section id="chat" aria-label="Переписка" aria-live="polite"></section>
 <form><label for="text">Сообщение</label><input id="text" autocomplete="off" required maxlength="800">
 <button type="submit" disabled>Отправить</button></form>
 <div class="actions"><button id="handoff" disabled>Позвать менеджера</button>
 <button id="demo" disabled>Ответ тестового менеджера</button><button id="clear" disabled>Очистить чат</button></div>
 <p id="error" role="alert"></p>
</main>
<script>
const $ = id => document.getElementById(id);
const labels = {buyer:'Вы', ai:'Консультант', manager:'Менеджер', system:'Статус'};
const modes = {ai:'Консультация ИИ', pending:'Ожидание менеджера', active:'Менеджер подключён', closed:'Обращение завершено'};
const send = document.querySelector('button[type=submit]');
let id, busy = false, rendered = '', refreshNumber = 0;
async function api(path, body) {
 const response = await fetch('/api/chat/' + path, {cache:'no-store', credentials:'include',
    ...(body === undefined ? {} : {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(body)})});
 const data = await response.json();
 if (!response.ok) throw Error(data.error || response.status);
 return data;
}
async function refresh(){
 const request = ++refreshNumber, thread = id;
 const {chat,messages} = await api(thread + '/history');
 if(request !== refreshNumber || thread !== id) return;
 $('status').textContent = modes[chat.mode];
 $('handoff').disabled = chat.mode === 'active' || chat.mode === 'pending';
 $('demo').disabled = chat.mode !== 'pending' && chat.mode !== 'active';
 const snapshot = JSON.stringify(messages);
 if(snapshot === rendered) return;
 rendered = snapshot;
 const nodes = messages.map(m => {
   const el = document.createElement('article'); el.className = m.role;
   const label = document.createElement('strong'); label.textContent = labels[m.role];
   el.append(label, document.createTextNode(m.text)); return el;
 });
 $('chat').replaceChildren(...nodes); $('chat').scrollTop = $('chat').scrollHeight;
}
async function start(){ id = (await api('session', {})).chat.id; await refresh(); send.disabled = $('clear').disabled = false; }
async function act(task){
 if(busy || !id) return;
 busy = send.disabled = $('clear').disabled = true; $('error').textContent = '';
 try {await task(); await refresh();} catch(e) {$('error').textContent = 'Ошибка: ' + e.message;}
 finally {busy = send.disabled = $('clear').disabled = false;}
}
document.querySelector('form').addEventListener('submit', event => {
 event.preventDefault(); const text = $('text').value.trim(); if (!text) return;
 act(async()=>{ await api(id+'/send',{text,client_id:crypto.randomUUID()}); $('text').value=''; $('text').focus(); });
});
$('handoff').onclick = () => act(() => api(id+'/manager', {}));
$('demo').onclick = () => act(async () => {
 const response = await fetch('/demo-manager', {method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({id})});
 if(!response.ok) throw Error('demo_manager_unavailable');
});
$('clear').onclick = () => act(async () => {await api(id+'/clear',{}); await start();});
start().catch(e=>{ $('status').textContent = 'Связь с API недоступна'; $('error').textContent=e.message; });
setInterval(()=>{if(id&&!busy)refresh().catch(()=>{});},4000);
</script>
'''


async def simulated_consult(histories, key, query, *, accept, before_attempt, **kwargs):
    await before_attempt()
    if histories.get(key) and 'завар' in ' '.join(turn['parts'][0]['text'] for turn in histories[key][-2:]).lower():
        answer = 'Для Габба Топаз подойдёт вода 85–90 °C. Попробуйте несколько коротких проливов.'
    elif 'чай' in query.casefold() or 'топаз' in query.casefold():
        answer = 'Габба Топаз даёт мягкий настой с цветочно-карамельным ароматом. Хотите, подскажу, как его заварить?'
    else:
        answer = 'Здравствуйте! Я ИИ-консультант Forest Fair. Чем могу помочь?'
    return answer if accept(answer) else None


async def ignore_telegram(**kwargs):
    pass


def build_preview(directory, port):
    auth = AuthStore(Path(directory) / 'preview.sqlite3')
    auth.initialize()
    host = f'127.0.0.1:{port}'
    origin = f'http://{host}'

    @web.middleware
    async def loopback_only(request, handler):
        if request.host != host or request.remote != '127.0.0.1':
            raise web.HTTPForbidden()
        if request.method == 'POST':
            if request.headers.get('Origin') != origin:
                raise web.HTTPForbidden()
            # Simulate the canonical storefront origin at the preview boundary.
            request = request.clone(headers={**request.headers, 'Origin': 'https://forest-fair.ru'})
        return await handler(request)

    app = web.Application(client_max_size=16_384, middlewares=[loopback_only])
    service = register_web_chat(app, {'WEB_CHAT_ENABLED': '1', 'WEB_CHAT_IP_KEY': secrets.token_hex(32)},
                                auth, load_catalog(), simulated_consult, SimpleNamespace(send_message=ignore_telegram),
                                lambda: 1)

    async def index(request):
        return web.Response(text=PAGE, content_type='text/html', headers={'Cache-Control': 'no-store'})

    async def demo_manager(request):
        try:
            thread = (await request.json())['id']
            await asyncio.to_thread(service.store.page, thread, None, request.cookies.get(COOKIE), limit=1)
            await asyncio.to_thread(service.store.manager_action, thread, 1, 'accept')
            await asyncio.to_thread(service.store.manager_action, thread, 1, 'reply',
                                    'Здравствуйте! Это тестовый ответ менеджера. Чем помочь?')
        except (KeyError, ValueError, ChatError):
            raise web.HTTPConflict() from None
        return web.json_response({'ok': True})

    app.router.add_get('/', index)
    app.router.add_post('/demo-manager', demo_manager)
    return app


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--port', type=int, default=8776)
    args = parser.parse_args()
    with TemporaryDirectory(prefix='forest-fair-web-preview-') as directory:
        web.run_app(build_preview(directory, args.port), host='127.0.0.1', port=args.port)
