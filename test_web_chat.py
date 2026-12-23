import asyncio
import hashlib
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from aiogram.types import ForceReply

import bot
from auth_store import AuthStore
from cart import load_catalog
from web_chat_api import COOKIE, register_web_chat
from web_chat_store import ChatError


ORIGIN = {'Origin': 'https://forest-fair.ru'}
ENABLED = {'WEB_CHAT_ENABLED': '1', 'WEB_CHAT_IP_KEY': 'test-ip-privacy-key-not-used-in-prod'}


class WebChatTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.auth = AuthStore(Path(directory.name) / 'auth.sqlite3')
        self.auth.initialize()
        self.telegram = AsyncMock()
        self.catalog = load_catalog()
        self.replies = []
        self.calls = []

        async def gemini(history, **kwargs):
            self.calls.append(history)
            await kwargs['before_attempt']()
            return self.replies.pop(0) if self.replies else 'Рад помочь. Какой чай вам нравится?'

        patcher = patch.object(bot, 'call_gemini_rest', AsyncMock(side_effect=gemini))
        self.gemini = patcher.start()
        self.addCleanup(patcher.stop)
        self.client, self.service = await self.open_client(ENABLED)

    async def open_client(self, env):
        app = web.Application(client_max_size=16_384)
        service = register_web_chat(app, env, self.auth, self.catalog, bot.consult, self.telegram, lambda: 72)
        client = TestClient(TestServer(app))
        await client.start_server()
        self.addAsyncCleanup(client.close)
        return client, service

    async def request(self, method, path, *, headers=None, client=None, **kwargs):
        response = await (client or self.client).request(method, '/api/chat/' + path,
                                                         headers={**ORIGIN, **(headers or {})}, **kwargs)
        return response, await response.json() if response.status != 204 else None

    async def guest(self, client=None):
        response, result = await self.request('POST', 'session', client=client)
        self.assertEqual(response.status, 200)
        cookie = response.cookies[COOKIE]
        self.assertTrue(cookie['secure'] and cookie['httponly'])
        self.assertEqual(cookie['samesite'], 'Strict')
        self.assertNotIn(cookie.value, str(result))
        return result['chat']['id'], {'Cookie': f'{COOKIE}={cookie.value}'}

    async def send(self, thread, headers, text='Привет', index=1):
        return await self.request('POST', f'{thread}/send', headers=headers,
                                  json={'text': text, 'client_id': f'client-request-{index:04d}'})

    def account(self, identity):
        user, _ = self.auth.get_or_create_user_for_identity('telegram', identity)
        session, token, _ = self.auth.create_session(user)
        return user, session, {'Authorization': f'Bearer {token}'}

    async def read(self, thread, headers, suffix='history', client=None):
        response, data = await self.request('GET', f'{thread}/{suffix}', headers=headers, client=client)
        self.assertEqual(response.status, 200)
        return data

    async def test_guest_context_recovery_dedup_and_forward_pagination(self):
        thread, cookie = await self.guest()
        self.replies = ['Могу рассказать о вкусе Габбы Топаз и предложить способ заваривания.',
                        'Для Топаза подойдёт вода 85–90 °C.']
        response, sent = await self.send(thread, cookie, 'Здравствуйте')
        self.assertEqual(response.status, 200)
        self.assertEqual((await self.send(thread, cookie, 'Здравствуйте'))[1]['message_id'], sent['message_id'])
        self.assertEqual(len(self.calls), 1)
        self.assertEqual((await self.send(thread, cookie, 'Другой текст'))[0].status, 409)
        self.assertEqual((await self.send(thread, cookie, 'А как его заварить?', 2))[0].status, 200)
        self.assertIn('способ заваривания', self.calls[1][-2]['parts'][0]['text'])
        self.assertEqual(self.calls[1][-1]['parts'][0]['text'], 'А как его заварить?')
        records = await self.read(thread, cookie, 'history?limit=2')
        self.assertTrue(records['has_more'])
        old = await self.read(thread, cookie, f"history?before={records['messages'][0]['id']}")
        self.assertEqual(old['messages'][0]['text'], 'Здравствуйте')
        new = await self.read(thread, cookie, f"updates?after={old['messages'][-1]['id']}")
        self.assertEqual(new['messages'], records['messages'])
        self.assertEqual((await self.request('POST', 'session', headers=cookie))[1]['chat']['id'], thread)
        self.assertEqual((await self.request('GET', f'{thread}/history'))[0].status, 404)
        self.assertEqual((await self.request('GET', f'{thread}/history', headers={'Cookie': f'{COOKIE}=' + 'X'*43}))[0].status, 404)
        with self.auth._connect() as db:
            stored = db.execute('SELECT guest_hash FROM web_chat_threads').fetchone()[0]
            self.assertEqual(stored, hashlib.sha256(cookie['Cookie'].split('=', 1)[1].encode()).hexdigest())
        second, _ = await self.open_client(ENABLED)
        self.assertEqual((await self.read(thread, cookie, client=second))['messages'][-1]['role'], 'ai')

    async def test_account_sync_guest_merge_logout_and_clear(self):
        guest, cookie = await self.guest()
        await self.send(guest, cookie, 'История гостя')
        user, session, auth = self.account('100')
        _, _, second = self.account('100')
        _, _, stranger = self.account('101')
        account = (await self.request('POST', 'session', headers=auth))[1]['chat']['id']
        await self.send(account, auth, 'История аккаунта')
        response, data = await self.request('POST', 'merge', headers={**auth, **cookie})
        self.assertEqual(data['chat']['id'], account)
        self.assertEqual(response.cookies[COOKIE]['max-age'], '0')
        records = await self.read(account, second)
        self.assertEqual([row['text'] for row in records['messages'] if row['role'] == 'buyer'],
                         ['История гостя', 'История аккаунта'])
        self.assertEqual((await self.request('GET', f'{guest}/history', headers=cookie))[0].status, 404)
        self.assertEqual((await self.request('GET', f'{account}/history', headers=stranger))[0].status, 404)
        self.assertEqual((await self.request('GET', f'{account}/history', headers={**cookie, 'Authorization': 'Bearer bogus'}))[0].status, 401)
        self.auth.revoke_session(user, session)
        self.assertEqual((await self.request('GET', f'{account}/history', headers=auth))[0].status, 401)
        self.assertEqual((await self.request('POST', 'session', headers=second))[1]['chat']['id'], account)
        self.assertEqual((await self.request('POST', f'{account}/clear', headers=second))[0].status, 200)
        self.assertNotEqual((await self.request('POST', 'session', headers=second))[1]['chat']['id'], account)

    async def test_guest_migration_requires_both_credentials(self):
        thread, cookie = await self.guest()
        _, _, auth = self.account('100')
        self.assertEqual((await self.request('POST', 'merge', headers=auth))[0].status, 404)
        self.assertEqual((await self.request('POST', 'merge', headers=cookie))[0].status, 401)
        self.assertEqual((await self.request('POST', 'merge', headers={**auth, **cookie}))[1]['chat']['id'], thread)
        self.assertEqual((await self.request('GET', f'{thread}/history', headers=cookie))[0].status, 404)

    async def test_budget_counts_attempts_persists_and_emits_429(self):
        self.service.daily = 2
        async def two_attempts(history, *, system_prompt, before_attempt):
            await before_attempt()
            await before_attempt()
            return 'Здравствуйте!'
        self.gemini.side_effect = two_attempts
        thread, cookie = await self.guest()
        self.assertEqual((await self.send(thread, cookie))[0].status, 200)
        self.assertEqual((await self.send(thread, cookie))[0].status, 200)
        new, _ = await self.open_client({**ENABLED, 'WEB_CHAT_DAILY_ATTEMPTS': '2'})
        response, data = await self.request('POST', f'{thread}/send', headers=cookie, client=new,
                                            json={'text': 'Следующий вопрос', 'client_id': 'client-request-0002'})
        self.assertEqual(response.status, 429)
        self.assertIn('Retry-After', response.headers)
        self.assertEqual(data['error'], 'rate_limited')
        self.assertEqual((await self.read(thread, cookie, 'case'))['chat']['latest_buyer']['status'], 'failed')

    async def test_concurrent_turns_manager_wins_and_multiple_tickets(self):
        started, release = asyncio.Event(), asyncio.Event()
        async def slow(history, **kwargs):
            await kwargs['before_attempt']()
            started.set()
            await release.wait()
            return 'Ответ ИИ при подключённом менеджере.'
        self.gemini.side_effect = slow
        thread, cookie = await self.guest()
        pending = asyncio.create_task(self.send(thread, cookie))
        await asyncio.wait_for(started.wait(), 2)
        self.assertEqual((await self.send(thread, cookie))[0].status, 202)
        self.assertEqual((await self.send(thread, cookie, 'Оплата', 2))[0].status, 409)
        self.assertEqual((await self.request('POST', f'{thread}/manager', headers=cookie))[1]['chat']['mode'], 'pending')
        another, cookie2 = await self.guest()
        self.assertEqual((await self.send(another, cookie2, 'Хочу задать менеджеру общий вопрос', 9))[1]['chat']['mode'], 'pending')
        self.assertEqual(self.telegram.send_message.await_count, 2)
        for case in (thread, another):
            await self.manager_command(f'/webchat accept {case}')
        await self.manager_command(f'/webchat reply {another} Не чужой ли это ответ?', actor=73)
        await self.manager_command(f'/webchat reply {thread} Ответ менеджера первому покупателю')
        await self.manager_command(f'/webchat reply {thread} Ответ менеджера первому покупателю')
        await self.manager_command(f'/webchat reply {another} Ответ второму покупателю')
        release.set()
        await pending
        self.assertEqual((await self.send(thread, cookie, 'Спасибо менеджеру', 3))[0].status, 200)
        self.assertIn('Спасибо менеджеру', self.telegram.send_message.await_args.kwargs['text'])
        first_messages = (await self.read(thread, cookie))['messages']
        other_messages = (await self.read(another, cookie2))['messages']
        self.assertNotIn('Первый', str(other_messages))
        self.assertNotIn('Не чужой', str(other_messages))
        self.assertNotIn('Ответ ИИ', str(first_messages))
        self.assertNotIn('второму покупателю', str(first_messages))
        self.assertEqual(sum(row['role'] == 'manager' for row in first_messages), 1)
        self.assertEqual(self.gemini.await_count, 1)
        await self.manager_command(f'/webchat close {thread}')
        mode = (await self.read(thread, cookie, 'case'))['chat']['mode']
        self.assertEqual(mode, 'closed')
        self.gemini.side_effect = None
        self.gemini.return_value = 'Чем могу помочь?'
        self.assertEqual((await self.send(thread, cookie, 'А теперь про чай', 4))[1]['chat']['mode'], 'ai')

    async def manager_command(self, command, actor=72):
        message = SimpleNamespace(text=command, from_user=SimpleNamespace(id=actor),
                                  chat=SimpleNamespace(type='private'), message_id=123, answer=AsyncMock())
        await self.service.telegram_command(message)
        return message.answer

    async def test_manager_notifications_retry_and_disabled_cors(self):
        self.telegram.send_message.side_effect = [RuntimeError(), None]
        thread, cookie = await self.guest()
        self.assertEqual((await self.request('POST', f'{thread}/manager', headers=cookie))[0].status, 503)
        self.assertEqual((await self.read(thread, cookie, 'case'))['chat']['notice'], 'failed')
        self.assertEqual((await self.request('POST', f'{thread}/manager', headers=cookie))[1]['chat']['notice'], 'sent')
        disabled, _ = await self.open_client({})
        self.assertFalse((await self.request('GET', 'status', client=disabled))[1]['enabled'])
        self.assertEqual((await self.request('POST', 'session', client=disabled))[0].status, 503)
        self.assertEqual((await self.request('POST', 'session', headers={'Origin': 'https://other.invalid'}))[0].status, 403)
        preflight = (await self.request('OPTIONS', 'session'))[0]
        self.assertEqual(preflight.headers['Access-Control-Allow-Credentials'], 'true')

    async def test_cancel_race_reopen_and_stale_buttons(self):
        thread, cookie = await self.guest()
        self.telegram.send_message.return_value = SimpleNamespace(message_id=300)
        self.assertEqual((await self.request('POST', f'{thread}/manager', headers=cookie))[0].status, 200)
        old_case = self.service.store.case_id(thread)
        response, data = await self.request('POST', f'{thread}/cancel-manager', headers=cookie)
        self.assertEqual(data['chat']['mode'], 'ai')
        with self.assertRaises(ChatError):
            self.service.store.manager_action(thread, 72, 'accept', case_id=old_case)
        self.service.store.notice_result(thread, True, old_case)
        self.assertEqual((await self.request('POST', f'{thread}/manager', headers=cookie))[0].status, 200)
        new_case = self.service.store.case_id(thread)
        self.assertNotEqual(old_case, new_case)
        self.service.store.manager_action(thread, 72, 'accept', case_id=new_case)
        self.assertEqual((await self.request('POST', f'{thread}/cancel-manager', headers=cookie))[0].status, 409)

    async def test_inline_and_reply_are_authorized_and_deduplicated(self):
        thread, cookie = await self.guest()
        self.telegram.send_message.return_value = SimpleNamespace(message_id=301)
        await self.request('POST', f'{thread}/manager', headers=cookie)
        keyboard = self.telegram.send_message.await_args.kwargs['reply_markup']
        self.assertEqual([x.text for x in keyboard.inline_keyboard[0]],
                         ['Принять и ответить'])
        self.assertEqual([x.text for x in keyboard.inline_keyboard[1]], ['История', 'Завершить'])
        case = self.service.store.case_id(thread)
        callback = SimpleNamespace(
            from_user=SimpleNamespace(id=72),
            message=SimpleNamespace(chat=SimpleNamespace(type='private')),
            data=f'wc:a:{case}',
            answer=AsyncMock(),
        )
        self.telegram.send_message.return_value = SimpleNamespace(message_id=302)
        await self.service.telegram_callback(callback)
        prompt = self.telegram.send_message.await_args.kwargs
        self.assertEqual(prompt['chat_id'], 72)
        self.assertIsInstance(prompt['reply_markup'], ForceReply)
        self.assertEqual(self.service.store.reply_target(72, 301), (thread, case))
        self.assertEqual(self.service.store.reply_target(72, 302), (thread, case))
        message = SimpleNamespace(from_user=SimpleNamespace(id=72), chat=SimpleNamespace(type='private'),
                                  reply_to_message=SimpleNamespace(message_id=302), message_id=400,
                                  text='Здравствуйте! Чем помочь?', answer=AsyncMock())
        self.assertTrue(await self.service.telegram_reply(message))
        self.assertTrue(await self.service.telegram_reply(message))
        manager_replies = [m['text'] for m in (await self.read(thread, cookie))['messages'] if m['role'] == 'manager']
        self.assertEqual(manager_replies, [message.text])
        self.telegram.send_message.return_value = SimpleNamespace(message_id=303)
        callback.data = f'wc:r:{case}'
        await self.service.telegram_callback(callback)
        self.assertEqual(self.service.store.reply_target(72, 303), (thread, case))
        self.telegram.send_message.return_value = SimpleNamespace(message_id=304)
        await self.send(thread, cookie, 'Вопрос клиента менеджеру')
        follow_up = self.telegram.send_message.await_args.kwargs
        reply_button = follow_up['reply_markup'].inline_keyboard[0][0]
        self.assertEqual(reply_button.text, 'Ответить')
        self.telegram.send_message.return_value = SimpleNamespace(message_id=305)
        callback.data = reply_button.callback_data
        await self.service.telegram_callback(callback)
        self.assertIsInstance(self.telegram.send_message.await_args.kwargs['reply_markup'], ForceReply)
        self.assertEqual(self.service.store.reply_target(72, 305), (thread, case))
        message.from_user.id = 73
        self.assertFalse(await self.service.telegram_reply(message))

    async def test_confirmed_promo_and_wrong_discount(self):
        consultant = self.service.consultant
        self.assertIsNotNone(consultant.safe_answer('Промокод FOREST10 даёт скидку 10%.'))
        self.assertIsNone(consultant.safe_answer('Промокод FOREST10 даёт скидку 50%.'))
        self.assertIsNone(consultant.safe_answer('Промокод FOREST20 даёт скидку 10%.'))

    async def test_privacy_invalid_claims_and_generation_error(self):
        thread, cookie = await self.guest()
        self.replies = ['Габба Топаз стоит 1000 ₽ за 50 г.', 'Габба Топаз стоит 700 ₽.', None]
        await self.send(thread, cookie, 'Почта ivan@example.com, пароль: abc123, код из смс 987654. Что стоит Топаз?')
        self.assertFalse(any(value in str(self.calls) for value in ('ivan@example.com', 'abc123', '987654')))
        self.assertIn('1000 ₽', str((await self.read(thread, cookie))['messages']))
        self.assertEqual((await self.send(thread, cookie, 'А цена?', 2))[0].status, 503)
        self.assertNotIn('700 ₽', str((await self.read(thread, cookie))['messages']))
        self.assertEqual((await self.send(thread, cookie, 'А вкус?', 3))[0].status, 503)

    async def test_verified_four_digit_weight_is_not_masked_as_otp(self):
        thread, cookie = await self.guest()
        quote = 'Свежая сибирская лисичка (1-й сорт) — 4200 ₽ за 1000 г.'
        self.replies = [quote]
        response, _ = await self.send(thread, cookie, 'Цена лисичек? Мой код из СМС 123456.')
        self.assertEqual(response.status, 200)
        self.assertEqual((await self.read(thread, cookie))['messages'][-1]['text'], quote)
        self.assertNotIn('123456', str(self.calls))

    async def test_comparison_and_missing_provenance_keep_natural_reply(self):
        thread, cookie = await self.guest()
        comparison = ('Пуэр Королевский стоит 600 ₽ за 50 г и даёт густой древесно-ореховый вкус, '
                      'а у Габбы Топаз (1000 ₽ за 50 г) мягкий золотистый настой.')
        unknown = 'Точный сад и год сбора Топаза в карточке не указаны. Могу рассказать о вкусе или позвать менеджера для уточнения партии.'
        self.replies = [comparison, unknown, 'Для крепкого сна рекомендую Таёжный сбор за 650 ₽.']
        self.assertEqual((await self.send(thread, cookie, 'Сравни Королевский и Топаз, сколько стоят?'))[0].status, 200)
        self.assertEqual((await self.send(thread, cookie, 'А откуда партия Топаза?', 2))[0].status, 200)
        self.assertEqual((await self.send(thread, cookie, 'Что взять для крепкого сна?', 3))[0].status, 200)
        records = [row['text'] for row in (await self.read(thread, cookie))['messages'] if row['role'] == 'ai']
        self.assertEqual(records[:2], [comparison, unknown])
        self.assertIn('врачом', records[-1])
        self.assertNotIn('650 ₽', records[-1])

    async def test_proxy_header_only_used_for_configured_peer(self):
        import ipaddress

        req = SimpleNamespace(remote='127.0.0.1', headers={'X-Real-IP': '192.0.2.15'})
        original = self.service.client_scope(req)
        req.headers['X-Real-IP'] = '192.0.2.16'
        self.assertEqual(self.service.client_scope(req), original)
        self.service.proxies = {ipaddress.ip_address('127.0.0.1')}
        self.assertNotEqual(self.service.client_scope(req), original)
        req.headers['X-Real-IP'] = 'spoofed host'
        with self.assertRaises(ChatError):
            self.service.client_scope(req)

    async def test_global_parallel_limit_timeout_and_restart_recovery(self):
        self.service.parallel = 1
        self.service.timeout = 0.5
        entered = asyncio.Event()
        async def slow(history, **kwargs):
            await kwargs['before_attempt']()
            entered.set()
            await asyncio.Future()
        self.gemini.side_effect = slow
        thread, cookie = await self.guest()
        another, cookie2 = await self.guest()
        first = asyncio.create_task(self.send(thread, cookie))
        await asyncio.wait_for(entered.wait(), 2)
        limited, _ = await self.send(another, cookie2)
        self.assertEqual(limited.status, 429)
        self.assertIn('Retry-After', limited.headers)
        response, _ = await asyncio.wait_for(first, 3)
        self.assertEqual(response.status, 504)
        self.assertEqual((await self.read(thread, cookie, 'case'))['chat']['latest_buyer']['status'], 'failed')
        with self.auth._connect() as db:
            self.service.store.insert(db, thread, 'buyer', 'Вопрос перед остановкой', status='processing')
        restarted, _ = await self.open_client(ENABLED)
        state = (await self.read(thread, cookie, 'case', client=restarted))['chat']
        self.assertEqual(state['latest_buyer']['status'], 'failed')

    async def test_guest_creation_rate_and_expiry_cleanup(self):
        thread, cookie = await self.guest()
        for _ in range(4):
            await self.guest()
        response, _ = await self.request('POST', 'session')
        self.assertEqual(response.status, 429)
        self.assertIn('Retry-After', response.headers)
        with self.auth._connect() as db:
            db.execute('UPDATE web_chat_threads SET expires_at=1 WHERE id=?', (thread,))
        await asyncio.to_thread(self.service.store.cleanup)
        self.assertEqual((await self.request('GET', f'{thread}/history', headers=cookie))[0].status, 404)


class SharedPromptTests(unittest.IsolatedAsyncioTestCase):
    def test_existing_social_prompt_only_updates_confirmed_stock(self):
        self.assertEqual(bot.SYSTEM_PROMPT.count(" — Нет в наличии"), 2)
        original = bot.SYSTEM_PROMPT.replace(" — Нет в наличии", "")
        self.assertEqual(hashlib.sha256(original.encode()).hexdigest(),
                         '01f2fc082dc934125da74c2ba94024b3732804711cc85a87acb0dccaffae0031')

    async def test_webchat_manager_command_is_routed_before_ai_handler(self):
        from aiogram import Bot
        from aiogram.types import Update

        service = SimpleNamespace(telegram_command=AsyncMock())
        update = Update.model_validate({'update_id': 3, 'message': {
            'message_id': 4, 'date': 1700000000, 'chat': {'id': 72, 'type': 'private'},
            'from': {'id': 72, 'is_bot': False, 'first_name': 'Test'},
            'text': '/webchat read ' + '0'*32,
        }})
        async with Bot('123456:mock-test-token') as telegram:
            await bot.dp.feed_update(telegram, update, web_chat=service)
        service.telegram_command.assert_awaited_once()

    async def test_budget_hook_runs_before_each_real_client_retry(self):
        def response(status, payload=None):
            request = AsyncMock()
            request.__aenter__.return_value = SimpleNamespace(status=status, json=AsyncMock(return_value=payload))
            return request

        ok = {'candidates': [{'finishReason': 'STOP', 'content': {'parts': [{'text': 'Готово'}]}}]}
        session = AsyncMock()
        session.__aenter__.return_value = SimpleNamespace(post=Mock(side_effect=[response(503), response(200, ok)]))
        debit = AsyncMock()
        with patch.object(bot, 'GEMINI_API_KEY', 'test-key'), patch.object(bot.aiohttp, 'ClientSession', return_value=session):
            result = await bot.consult({}, 'test', 'hello', before_attempt=debit)
        self.assertEqual(result, 'Готово')
        self.assertEqual(debit.await_count, 2)
