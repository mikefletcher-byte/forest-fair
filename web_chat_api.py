"""HTTP and Telegram transport for the Forest Fair web consultation channel."""

import asyncio
import hashlib
import hmac
import ipaddress
import logging
import re

from aiohttp import web
from aiogram.exceptions import TelegramAPIError
from aiogram.types import ForceReply, InlineKeyboardButton, InlineKeyboardMarkup

from auth_api import get_authenticated_session, SESSION_COOKIE_NAME
from consultant_core import PRODUCT_PROFILES
from web_chat_store import ChatError, WebChatStore
from web_consultant import WebConsultant, redact, wants_manager


ORIGINS = {'https://forest-fair.ru', 'https://www.forest-fair.ru', 'https://mikefletcher-byte.github.io'}
COOKIE = '__Host-ff-webchat'
TOKEN = re.compile(r'[A-Za-z0-9_-]{43}')
THREAD_ID = re.compile(r'[0-9a-f]{32}')
CLIENT_ID = re.compile(r'[A-Za-z0-9_-]{16,64}')
FALLBACK = 'Сейчас не могу надёжно ответить на этот вопрос. Можете позвать менеджера в этом чате.'
logger = logging.getLogger(__name__)


def setting(env, key, default, minimum, maximum):
    value = int(env.get(key, default))
    if not minimum <= value <= maximum:
        raise ValueError(f'Некорректное значение {key}')
    return value


class WebChat:
    def __init__(self, env, auth_store, catalog, consult, bot, manager_id):
        self.auth_store = auth_store
        self.bot = bot
        self.manager_id = manager_id
        self.daily = setting(env, 'WEB_CHAT_DAILY_ATTEMPTS', 150, 1, 100000)
        self.parallel = setting(env, 'WEB_CHAT_PARALLEL', 2, 1, 20)
        self.timeout = setting(env, 'WEB_CHAT_TIMEOUT', 25, 1, 55)
        self.max_input = setting(env, 'WEB_CHAT_INPUT_LENGTH', 800, 100, 1600)
        self.ip_key = env.get('WEB_CHAT_IP_KEY', '').encode()
        if len(self.ip_key) < 32:
            raise ValueError('WEB_CHAT_IP_KEY must contain at least 32 bytes')
        self.proxies = {ipaddress.ip_address(part.strip()) for part in
                        env.get('WEB_CHAT_TRUSTED_PROXIES', '').split(',') if part.strip()}
        approved = set(part.strip() for part in env.get('WEB_CHAT_PRODUCTS', ','.join(PRODUCT_PROFILES)).split(','))
        self.consultant = WebConsultant(consult, catalog, approved,
                                        max_response=setting(env, 'WEB_CHAT_OUTPUT_LENGTH', 1800, 200, 3000))
        self.store = WebChatStore(auth_store,
                                  guest_days=setting(env, 'WEB_CHAT_GUEST_DAYS', 7, 1, 30),
                                  account_days=setting(env, 'WEB_CHAT_ACCOUNT_DAYS', 90, 1, 365),
                                  message_limit=setting(env, 'WEB_CHAT_MESSAGE_LIMIT', 500, 60, 2000))
        self.generation_lock = asyncio.Lock()
        self.generations = set()

    def client_scope(self, request):
        try:
            address = ipaddress.ip_address(request.remote or '')
            if address in self.proxies:
                # The configured proxy must overwrite this header with its peer address.
                address = ipaddress.ip_address(request.headers.get('X-Real-IP', str(address)))
        except ValueError:
            raise ChatError('invalid_peer', 400) from None
        network = (str(ipaddress.ip_network(f'{address}/64', strict=False))
                   if address.version == 6 else str(address))
        return hmac.new(self.ip_key, network.encode(), hashlib.sha256).hexdigest()

    async def identity(self, request):
        guest = request.cookies.get(COOKIE)
        if not guest or not TOKEN.fullmatch(guest):
            guest = None
        session, _method = await asyncio.to_thread(get_authenticated_session, request, self.auth_store)
        if session:
            return session['user_id'], guest
        if 'Authorization' in request.headers or SESSION_COOKIE_NAME in request.cookies:
            raise ChatError('unauthorized', 401)
        return None, guest

    async def generate(self, thread_id, buyer):
        async def debit():
            await asyncio.to_thread(self.store.debit_generation, thread_id, buyer['id'], self.daily)

        status = 'failed'
        reply = None
        try:
            rows = await asyncio.to_thread(self.store.context, thread_id, buyer['id'])
            reply = await asyncio.wait_for(self.consultant.reply(thread_id, buyer['text'], rows, before_attempt=debit),
                                           self.timeout)
            if reply is None:
                reply = self.consultant.health_fallback(buyer['text'])
            status = 'done' if reply else 'failed'
            return None if reply else ChatError('generation_unavailable', 503)
        except ChatError as exc:
            return exc
        except asyncio.TimeoutError:
            return ChatError('generation_timeout', 504)
        except Exception as exc:
            logger.warning('Web chat generation failed (%s)', type(exc).__name__)
            return ChatError('generation_unavailable', 503)
        finally:
            fallback = self.consultant.health_fallback(buyer['text']) or FALLBACK
            await asyncio.to_thread(self.store.finish_turn, thread_id, buyer['id'], reply or fallback, status)

    async def send_manager_message(self, manager_id, thread_id, case_id, text, *, reply_markup=None):
        delivered = await asyncio.wait_for(self.bot.send_message(
            chat_id=manager_id, text=text, parse_mode=None, reply_markup=reply_markup,
        ), 8)
        message_id = getattr(delivered, 'message_id', None)
        if isinstance(message_id, int):
            await asyncio.to_thread(self.store.record_notice, thread_id, case_id, manager_id, message_id)

    async def notify(self, thread_id, *, initial, text=None, case_id=None):
        sent = False
        case_id = case_id or await asyncio.to_thread(self.store.case_id, thread_id)
        try:
            manager = self.manager_id()
            if manager:
                if initial:
                    rows = await asyncio.to_thread(self.store.context, thread_id, None, 6)
                    context = '\n'.join(f"{row['role']}: {redact(row['text'])[:250]}" for row in rows)
                    content = f'Обращение с сайта\nID: {thread_id}'
                    if context:
                        content += f'\n\n{context}'
                else:
                    content = f'Сообщение с сайта\nID: {thread_id}\n\n{text[:800]}'
                reply_label = 'Принять и ответить' if initial else 'Ответить'
                keyboard = InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text=reply_label, callback_data=f'wc:a:{case_id}')],
                    [
                        InlineKeyboardButton(text='История', callback_data=f'wc:r:{case_id}'),
                        InlineKeyboardButton(text='Завершить', callback_data=f'wc:c:{case_id}'),
                    ],
                ])
                await self.send_manager_message(manager, thread_id, case_id, content, reply_markup=keyboard)
                sent = True
        except Exception as exc:
            logger.warning('Web chat manager notification failed (%s)', type(exc).__name__)
        finally:
            if initial:
                await asyncio.to_thread(self.store.notice_result, thread_id, sent, case_id)
        return sent

    async def telegram_callback(self, callback):
        if not callback.from_user or callback.from_user.id != self.manager_id() or not callback.message or callback.message.chat.type != 'private':
            await callback.answer('Доступ запрещён', show_alert=True)
            return
        match = re.fullmatch(r'wc:([arc]):([0-9a-f]{32})', callback.data or '')
        if not match:
            await callback.answer('Некорректное обращение', show_alert=True)
            return
        case = match[2]
        with self.auth_store._connect() as db:
            row = db.execute('SELECT thread_id FROM web_chat_cases WHERE case_id=?', (case,)).fetchone()
        if not row:
            await callback.answer('Обращение уже завершено или отменено', show_alert=True)
            return
        action = {'a': 'accept', 'r': 'read', 'c': 'close'}[match[1]]
        thread_id = row[0]
        manager_id = callback.from_user.id
        try:
            await asyncio.to_thread(self.store.manager_action, thread_id, manager_id, action, case_id=case)
        except ChatError:
            await callback.answer('Обращение недоступно', show_alert=True)
            return

        try:
            if action == 'accept':
                await callback.answer('Обращение принято')
                await self.send_manager_message(
                    manager_id, thread_id, case,
                    f'Напишите ответ клиенту с сайта.\nID: {thread_id}',
                    reply_markup=ForceReply(force_reply=True, input_field_placeholder='Ответ клиенту'),
                )
            elif action == 'read':
                rows = await asyncio.to_thread(self.store.context, thread_id, None, 8)
                content = '\n'.join(f"{item['role']}: {redact(item['text'])[:300]}" for item in rows)
                await self.send_manager_message(
                    manager_id, thread_id, case, f'История обращения {thread_id}\n\n{content or "Сообщений пока нет."}',
                )
                await callback.answer('История отправлена')
            else:
                await callback.answer('Обращение завершено')
        except (TelegramAPIError, asyncio.TimeoutError) as exc:
            logger.warning('Web chat Telegram action %s failed (%s)', action, type(exc).__name__)

    async def telegram_reply(self, message):
        if not message.from_user or message.from_user.id != self.manager_id() or message.chat.type != 'private' or not message.reply_to_message:
            return False
        target = await asyncio.to_thread(self.store.reply_target, message.from_user.id, message.reply_to_message.message_id)
        if not target:
            return False
        reply = redact(message.text or '', keep_site=True).strip()
        if not 1 <= len(reply) <= 1800:
            await message.answer('Введите ответ длиной до 1800 знаков.', parse_mode=None)
            return True
        try:
            await asyncio.to_thread(self.store.manager_action, target[0], message.from_user.id, 'reply', reply,
                                    source_id=f'tg:{message.from_user.id}:{message.message_id}', case_id=target[1])
            await message.answer('Ответ отправлен покупателю.', parse_mode=None)
        except ChatError:
            await message.answer('Обращение недоступно. Проверьте, что оно принято и активно.', parse_mode=None)
        return True

    async def telegram_command(self, message):
        if not message.from_user or message.from_user.id != self.manager_id() or message.chat.type != 'private':
            return
        args = (message.text or '').split(maxsplit=3)
        if len(args) < 3 or args[1] not in {'accept', 'reply', 'read', 'close'} or not THREAD_ID.fullmatch(args[2]):
            await message.answer('/webchat accept|read|reply|close ID [текст]', parse_mode=None)
            return
        action, thread_id = args[1:3]
        reply = redact(args[3], keep_site=True).strip() if len(args) == 4 else ''
        if action == 'reply' and not 1 <= len(reply) <= 1800:
            await message.answer('Введите ответ длиной до 1800 знаков.', parse_mode=None)
            return
        try:
            await asyncio.to_thread(self.store.manager_action, thread_id, message.from_user.id, action, reply,
                                    source_id=f'tg:{message.from_user.id}:{message.message_id}')
            if action in ('accept', 'read'):
                rows = await asyncio.to_thread(self.store.context, thread_id, None, 8)
                text = '\n'.join(f"{row['role']}: {redact(row['text'])[:300]}" for row in rows)
                result = f'{text or "Сообщений пока нет."}\n\n/webchat reply {thread_id} Текст\n/webchat close {thread_id}'
            else:
                result = 'Ответ сохранён.' if action == 'reply' else 'Обращение завершено.'
        except ChatError:
            result = 'Обращение недоступно. Для ответа сначала примите его.'
        await message.answer(result, parse_mode=None)

    async def body(self, request):
        if request.content_type != 'application/json':
            raise ChatError('json_required', 415)
        try:
            data = await request.json()
        except (ValueError, UnicodeError):
            raise ChatError('invalid_json', 400) from None
        if not isinstance(data, dict):
            raise ChatError('invalid_json', 400)
        return data

    def response(self, request, payload, status=200, *, retry_after=None):
        return web.json_response(payload, status=status, headers=response_headers(request, retry_after))

    async def dispatch(self, request):
        action = request.match_info['action']
        peer = self.client_scope(request)
        await asyncio.to_thread(self.store.debit, [(f'http:{peer}', 90, 60)])
        if action == 'status':
            return self.response(request, {'enabled': True, 'manager_available': bool(self.manager_id())})
        user_id, token = await self.identity(request)
        if action == 'session':
            chat, new_token = await asyncio.to_thread(self.store.session, user_id, token, f'guest:{peer}')
            response = self.response(request, {'chat': chat})
            if new_token:
                response.set_cookie(COOKIE, new_token, secure=True, httponly=True, samesite='Strict',
                                    path='/', max_age=self.store.guest_ttl)
            return response
        if action == 'merge':
            if user_id is None:
                raise ChatError('unauthorized', 401)
            chat = await asyncio.to_thread(self.store.migrate_guest, user_id, token)
            response = self.response(request, {'chat': chat})
            clear_cookie(response)
            return response
        thread = request.match_info.get('thread')
        if not thread or not THREAD_ID.fullmatch(thread):
            raise ChatError('chat_not_found', 404)
        identity = (thread, user_id, token)
        if action == 'case':
            chat, _, _ = await asyncio.to_thread(self.store.page, *identity, limit=1)
            return self.response(request, {'chat': chat})
        if action in ('history', 'updates'):
            try:
                cursor = int(request.query.get('before' if action == 'history' else 'after',
                                               '0' if action == 'updates' else str(2**63 - 1)))
                limit = int(request.query.get('limit', '30'))
            except ValueError:
                raise ChatError('invalid_cursor', 400) from None
            if not 0 <= cursor < 2**63 or not 1 <= limit <= 50:
                raise ChatError('invalid_cursor', 400)
            chat, messages, more = await asyncio.to_thread(
                self.store.page, *identity, before=cursor if action == 'history' else None,
                after=cursor if action == 'updates' else None, limit=limit)
            return self.response(request, {'chat': chat, 'messages': messages, 'has_more': more})
        if action == 'clear':
            await asyncio.to_thread(self.store.clear, *identity)
            response = self.response(request, {'ok': True})
            if user_id is None:
                clear_cookie(response)
            return response
        if action == 'manager':
            started = await asyncio.to_thread(self.store.request_manager, *identity, f'manager:{peer}')
            if started and not await self.notify(thread, initial=True, case_id=started):
                raise ChatError('manager_unavailable', 503)
            chat, _, _ = await asyncio.to_thread(self.store.page, *identity, limit=1)
            return self.response(request, {'chat': chat})
        if action == 'cancel-manager':
            await asyncio.to_thread(self.store.cancel_manager, *identity)
            chat, _, _ = await asyncio.to_thread(self.store.page, *identity, limit=1)
            return self.response(request, {'chat': chat})

        data = await self.body(request)
        text, client_id = data.get('text'), data.get('client_id')
        if not isinstance(client_id, str) or not CLIENT_ID.fullmatch(client_id):
            raise ChatError('invalid_client_id', 400)
        if not isinstance(text, str) or not 1 <= len(text.strip()) <= self.max_input:
            raise ChatError('invalid_message', 400)
        if any(ord(char) < 32 and char not in '\n\r\t' or 0xD800 <= ord(char) <= 0xDFFF for char in text):
            raise ChatError('invalid_message', 400)
        text = redact(text.strip())
        scopes = [(f'send:ip:{peer}', 12, 60), (f'send:chat:{thread}', 6, 60)]
        if user_id is not None:
            scopes.append((f'send:user:{user_id}', 8, 60))
        async with self.generation_lock:
            buyer, operation = await asyncio.to_thread(
                self.store.add_buyer, *identity, client_id, text, handoff=wants_manager(text),
                ai_slot=len(self.generations) < self.parallel, scopes=scopes)
            if operation == 'generate':
                task = asyncio.create_task(self.generate(thread, buyer))
                self.generations.add(task)
                task.add_done_callback(self.generations.discard)
        if operation == 'generate':
            error = await asyncio.shield(task)
            if error is not None:
                return self.response(request, {'error': error.code, 'message_id': buyer['id']}, error.status,
                                     retry_after=error.retry_after)
        elif operation.startswith('notify:'):
            if not await self.notify(thread, initial=True, case_id=operation.split(':', 1)[1]):
                return self.response(request, {'error': 'manager_unavailable', 'message_id': buyer['id']}, 503)
        elif operation == 'manager':
            chat, _, _ = await asyncio.to_thread(self.store.page, *identity, limit=1)
            if chat['mode'] == 'active' and not await self.notify(thread, initial=False, text=text):
                return self.response(request, {'error': 'manager_notification_failed', 'message_id': buyer['id']}, 503)
        chat, _, _ = await asyncio.to_thread(self.store.page, *identity, limit=1)
        status = 202 if operation == 'duplicate' and buyer['status'] == 'processing' else 200
        return self.response(request, {'message_id': buyer['id'], 'chat': chat}, status)


def clear_cookie(response):
    response.set_cookie(COOKIE, '', max_age=0, secure=True, httponly=True, samesite='Strict', path='/')


def response_headers(request, retry_after=None):
    headers = {'Cache-Control': 'no-store', 'Vary': 'Origin'}
    origin = request.headers.get('Origin')
    if origin in ORIGINS:
        headers.update({'Access-Control-Allow-Origin': origin, 'Access-Control-Allow-Credentials': 'true',
                        'Access-Control-Allow-Methods': 'GET, POST, OPTIONS',
                        'Access-Control-Allow-Headers': 'Content-Type, Authorization, X-CSRF-Token'})
    if retry_after is not None:
        headers['Retry-After'] = str(retry_after)
        headers['Access-Control-Expose-Headers'] = 'Retry-After'
    return headers


def register_web_chat(app, env, auth_store, catalog, consult, bot, manager_id):
    service = None
    if env.get('WEB_CHAT_ENABLED') == '1':
        try:
            service = WebChat(env, auth_store, catalog, consult, bot, manager_id)
            service.store.initialize()
            service.store.cleanup(recovering=True)
        except Exception as exc:
            logger.error('Web chat disabled at startup (%s)', type(exc).__name__)
            service = None

    async def handle(request):
        headers = response_headers(request)
        origin = request.headers.get('Origin')
        if (origin and origin not in ORIGINS) or (request.method == 'POST' and origin not in ORIGINS):
            return web.json_response({'error': 'origin_denied'}, status=403, headers=headers)
        if request.method == 'OPTIONS':
            return web.Response(status=204, headers=headers)
        if service is None:
            if request.match_info['action'] == 'status':
                return web.json_response({'enabled': False, 'manager_available': False}, headers=headers)
            return web.json_response({'error': 'web_chat_disabled'}, status=503, headers=headers)
        try:
            return await service.dispatch(request)
        except ChatError as exc:
            return service.response(request, {'error': exc.code}, exc.status, retry_after=exc.retry_after)
        except web.HTTPRequestEntityTooLarge:
            return service.response(request, {'error': 'message_too_large'}, 413)
        except Exception as exc:
            logger.error('Web chat request failed (%s)', type(exc).__name__)
            return service.response(request, {'error': 'web_chat_unavailable'}, 503)

    for path, methods in ((r'/api/chat/{action:status}', ('GET',)),
                          (r'/api/chat/{action:session|merge}', ('POST',)),
                          (r'/api/chat/{thread}/{action:history|updates|case}', ('GET',)),
                          (r'/api/chat/{thread}/{action:send|manager|cancel-manager|clear}', ('POST',))):
        for method in (*methods, 'OPTIONS'):
            app.router.add_route(method, path, handle)

    if service:
        async def maintain():
            while True:
                await asyncio.sleep(900)
                try:
                    await asyncio.to_thread(service.store.cleanup)
                except Exception as exc:
                    logger.error('Web chat cleanup failed (%s)', type(exc).__name__)

        async def lifecycle(_app):
            cleanup = asyncio.create_task(maintain())
            yield
            tasks = [cleanup, *service.generations]
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

        app.cleanup_ctx.append(lifecycle)
    return service
