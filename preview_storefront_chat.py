"""Local storefront preview with an isolated web-chat database and mock services."""
import argparse
from pathlib import Path
from tempfile import TemporaryDirectory
from aiohttp import web
import preview_web_chat
import web_chat_api

ROOT = Path(__file__).resolve().parent

def build_preview(directory, port):
    demo_control = """
    <script>
    window.addEventListener('load', function () {
    const button = document.createElement('button');
    button.type = 'button'; button.textContent = 'Тест: ответ менеджера';
    document.querySelector('.ff-chat-actions').appendChild(button);
    button.onclick = async function () {
      try {
        const session = await fetch('/api/chat/session', {method:'POST',headers:{'Content-Type':'application/json'},body:'{}'});
        const data = await session.json();
        const response = await fetch('/demo-manager', {method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({id:data.chat.id})});
        alert(response.ok ? 'Тестовый менеджер ответил. Сообщение появится в чате.' : 'Сначала нажмите «Позвать менеджера» в чате.');
      } catch (_) { alert('Тестовый менеджер недоступен.'); }
    };
    });
    </script>"""
    preview_web_chat.PAGE = (ROOT / 'index.html').read_text(encoding='utf-8').replace('</body>', demo_control + '</body>')
    # Loopback HTTP needs a separate, non-secure cookie in WebKit. Production uses
    # the original __Host- cookie over HTTPS; this process listens only on loopback.
    web_chat_api.COOKIE = preview_web_chat.COOKIE = 'ff-preview-chat'
    app = preview_web_chat.build_preview(directory, port)
    @web.middleware
    async def preview_cookie(request, handler):
        response = await handler(request)
        if 'ff-preview-chat' in response.cookies:
            response.cookies['ff-preview-chat']['secure'] = ''
        return response
    app.middlewares.append(preview_cookie)
    app.router.add_static('/assets/', ROOT / 'assets')
    async def static_file(request):
        name = request.match_info['name']
        if name not in {'index.html', 'auth-client.js', 'cart-client.js', 'sw.js', 'manifest.json', 'icon-192.png', 'icon-512.png'}:
            raise web.HTTPNotFound()
        if name == 'auth-client.js':
            # Keep login, cart, and checkout requests inside this disposable preview.
            source = (ROOT / name).read_text(encoding='utf-8').replace('https://api.forest-fair.ru', f'http://127.0.0.1:{port}')
            return web.Response(text=source, content_type='application/javascript', headers={'Cache-Control': 'no-store'})
        return web.FileResponse(ROOT / name)
    app.router.add_get('/{name}', static_file)
    return app

if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--port', type=int, default=8777)
    args = parser.parse_args()
    with TemporaryDirectory(prefix='forest-store-preview-') as directory:
        web.run_app(build_preview(directory, args.port), host='127.0.0.1', port=args.port)
