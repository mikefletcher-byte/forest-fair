import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

import bot
from cart import load_catalog
from ok_api import OKAPI, OKAPIError
from ok_bot import IncomingMessage, OKConfig, OKConsultant, OKState, poll_updates


GROUP_ID = '70000062509587'
TOKEN = 'mock-group-token'
CHAT_ID = 'chat:C3ecb9d02a600'
CONFIG = OKConfig(GROUP_ID, TOKEN, frozenset({'gaba_diamond'}))


def update(mid='mid:C3ecb9d02a600.e1', sender='user:123', text='Каталог'):
    return {
        'webhookType': 'MESSAGE_CREATED', 'sender': {'user_id': sender},
        'recipient': {'chat_id': CHAT_ID}, 'message': {'mid': mid, 'text': text},
    }


class OKConfigTests(unittest.TestCase):
    def test_disabled_missing_token_and_group_validation(self):
        base = {'OK_GROUP_ID': GROUP_ID}
        self.assertIsNone(OKConfig.from_env({**base, 'OK_BOT_ACCESS_TOKEN': TOKEN}))
        self.assertIsNone(OKConfig.from_env({**base, 'OK_BOT_ENABLED': '1'}))
        self.assertIsNone(OKConfig.from_env({'OK_BOT_ENABLED': '1', 'OK_BOT_ACCESS_TOKEN': TOKEN}))
        config = OKConfig.from_env({
            **base, 'OK_BOT_ENABLED': '1', 'OK_BOT_ACCESS_TOKEN': TOKEN,
            'OK_BOT_APPROVED_PRODUCTS': 'gaba_diamond, red_cap, taiga_herbs',
        })
        self.assertEqual(config.approved_ids, {'gaba_diamond', 'taiga_herbs'})
        self.assertNotIn(TOKEN, repr(config))

    def test_rejects_nontext_outgoing_and_other_event_types(self):
        for event in (
            update(sender=f'user:{GROUP_ID}'), update(sender=f'group:{GROUP_ID}'), update(text=' '),
            {**update(), 'webhookType': 'CHAT_SYSTEM'}, {**update(), 'outgoing': True},
            {**update(), 'recipient': {'chat_id': 'chat:/bad'}},
        ):
            self.assertIsNone(IncomingMessage.parse(event, GROUP_ID))
        self.assertEqual(IncomingMessage.parse(json.dumps(update()), GROUP_ID), IncomingMessage.parse(update(), GROUP_ID))


class BackendLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def test_missing_token_and_disabled_config_keep_backend_running(self):
        for env in ({'OK_BOT_ENABLED': '1'}, {'OK_BOT_ENABLED': '0', 'OK_BOT_ACCESS_TOKEN': TOKEN}):
            with self.subTest(env=env):
                await self.run_backend(env, expect_ok=False)

    async def test_ok_worker_failure_does_not_close_other_services(self):
        await self.run_backend({
            'OK_BOT_ENABLED': '1', 'OK_GROUP_ID': GROUP_ID, 'OK_BOT_ACCESS_TOKEN': TOKEN,
        }, expect_ok=True)

    async def run_backend(self, env, expect_ok):
        started = asyncio.Event()
        stop = asyncio.Event()
        worker_stopped = asyncio.Event()
        telegram = Mock(session=Mock(close=AsyncMock()), delete_webhook=AsyncMock(),
                        get_me=AsyncMock(return_value=SimpleNamespace(username='test')))
        runner = Mock(app={'order_catalog': {}}, cleanup=AsyncMock())
        ok_worker = AsyncMock(side_effect=RuntimeError('test worker failure'))

        async def telegram_poll(*args, **kwargs):
            started.set()
            await stop.wait()

        async def vk_poll(*args):
            try:
                await asyncio.Future()
            finally:
                worker_stopped.set()

        with patch.dict(os.environ, env, clear=True), \
             patch.object(bot, 'Bot', return_value=telegram), \
             patch.object(bot, 'start_http_api', AsyncMock(return_value=runner)), \
             patch.object(bot, 'update_models_pool', AsyncMock()), \
             patch.object(bot, 'customer_reminders_scheduler', AsyncMock()), \
             patch.object(bot, 'auto_blog_scheduler', AsyncMock()), \
             patch.object(bot, 'vk_long_poll_listener', AsyncMock(side_effect=vk_poll)), \
             patch.object(bot, 'run_ok_bot', ok_worker), \
             patch.object(bot.dp, 'start_polling', AsyncMock(side_effect=telegram_poll)):
            task = asyncio.create_task(bot.main())
            try:
                await asyncio.wait_for(started.wait(), 2)
                self.assertEqual(ok_worker.await_count, int(expect_ok))
                self.assertFalse(task.done())
                runner.cleanup.assert_not_awaited()
                self.assertFalse(worker_stopped.is_set())
            finally:
                stop.set()
                await asyncio.wait_for(task, 2)
        self.assertTrue(worker_stopped.is_set())
        runner.cleanup.assert_awaited_once()
        telegram.session.close.assert_awaited_once()


class OKConsultantTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_approved_catalog_facts_and_no_model_prose(self):
        consultant = OKConsultant(CONFIG, load_catalog(), bot.consult, AsyncMock())
        message = IncomingMessage.parse(update(text='Цена на Габбу Бриллиант?'), GROUP_ID)
        with patch.object(bot, 'call_gemini_rest', AsyncMock(return_value=json.dumps({
            'intent': 'products', 'products': ['gaba_diamond'],
        }))) as gemini:
            reply = await consultant.reply(message)
        self.assertIn('Габба Бриллиант — 1 000 ₽ за 50 г', reply)
        self.assertNotIn('Габба Топаз', gemini.await_args.kwargs['system_prompt'])
        self.assertNotIn('Мухомор', gemini.await_args.kwargs['system_prompt'])
        for invalid in (
            '{"intent":"products","products":["red_cap"]}',
            '{"intent":"products","products":["gaba_topaz"]}',
            '{"intent":"payment","products":[],"extra":"лекарство"}',
            '<a href="https://forest-fair.ru/">Купить гриб</a>',
        ):
            with patch.object(bot, 'call_gemini_rest', AsyncMock(return_value=invalid)):
                reply = await consultant.reply(message)
            self.assertNotIn('1 000', reply)
            self.assertNotIn('Купить', reply)
            self.assertNotIn('forest-fair.ru', reply)
        self.assertEqual(len(next(iter(consultant.histories.values()))), 2)

    async def test_empty_approval_config_discloses_no_catalog(self):
        consult = AsyncMock()
        consultant = OKConsultant(OKConfig(GROUP_ID, TOKEN, frozenset()), load_catalog(), consult, AsyncMock())
        reply = await consultant.reply(IncomingMessage.parse(update(), GROUP_ID))
        self.assertNotIn('₽', reply)
        consult.assert_not_awaited()

    async def test_payment_delivery_and_explicit_manager_handoff(self):
        notify = AsyncMock()
        consultant = OKConsultant(CONFIG, load_catalog(), bot.consult, notify)
        for intent, question, expected in (
            ('payment', 'Как оплатить?', 'переводом'),
            ('delivery', 'Есть доставка?', '500 ₽'),
            ('manager', 'Позовите менеджера', 'Менеджер: Габба Бриллиант'),
        ):
            with patch.object(bot, 'call_gemini_rest', AsyncMock(return_value=json.dumps({
                'intent': intent, 'products': ['gaba_diamond'],
            }))):
                reply = await consultant.reply(IncomingMessage.parse(update(text=question), GROUP_ID))
            self.assertIn(expected, reply)
        notify.assert_not_awaited()
        for text in ('Менеджер: Габба Топаз', 'Менеджер: Габба Бриллиант и мухомор'):
            with patch.object(bot, 'call_gemini_rest', AsyncMock(return_value=None)):
                await consultant.reply(IncomingMessage.parse(update(text=text), GROUP_ID))
        notify.assert_not_awaited()
        await consultant.reply(IncomingMessage.parse(update(text='Менеджер: Габба Бриллиант'), GROUP_ID))
        notify.assert_awaited_once_with('123', 'Габба Бриллиант')

    async def test_platform_and_chat_histories_are_separate(self):
        consultant = OKConsultant(CONFIG, load_catalog(), bot.consult, AsyncMock())
        decision = '{"intent":"other","products":[]}'
        with patch.object(bot, 'call_gemini_rest', AsyncMock(side_effect=['tg reply', 'vk reply', decision, decision, decision])) as gemini:
            await bot.consult({}, 123, 'Telegram only')
            await bot.consult({}, (123, 123), 'VK only')
            await consultant.reply(IncomingMessage('mid:1', 'chat:1', '123', 'OK first'))
            await consultant.reply(IncomingMessage('mid:2', 'chat:2', '123', 'OK other chat'))
            await consultant.reply(IncomingMessage('mid:3', 'chat:1', '123', 'OK followup'))
        for call in gemini.await_args_list[1:4]:
            self.assertEqual(len(call.args[0]), 1)
        self.assertEqual([entry['parts'][0]['text'] for entry in gemini.await_args.args[0]],
                         ['OK first', decision, 'OK followup'])


class OKPollingTests(unittest.IsolatedAsyncioTestCase):
    async def test_graph_http_delivery_retry_and_replay_after_restart(self):
        message = update(text='Что есть из чаёв?')
        second = update(mid='mid:C3ecb9d02a600.e2')
        requests = []
        poll_count = 0
        sent = asyncio.Event()
        restarted = asyncio.Event()
        block = asyncio.Event()

        async def handler(request):
            nonlocal poll_count
            self.assertEqual(request.query.get('access_token'), TOKEN)
            body = await request.json() if request.method == 'POST' else None
            requests.append((request.path, dict(request.query), body))
            if request.path.endswith('/subscribe'):
                self.assertEqual(request.headers['Content-Type'], 'application/json;charset=utf-8')
                self.assertEqual(body, {'types': ['MESSAGE_CREATED'], 'longPolling': True})
                return web.json_response({'success': True})
            if request.path.endswith('/updates'):
                poll_count += 1
                self.assertEqual(request.query['commit'], 'false')
                if poll_count == 1:
                    return web.json_response({}, status=503)
                if poll_count == 2:
                    return web.json_response({'marker': 'cursor-1', 'updates': [message, message, update(sender=f'user:{GROUP_ID}')]})
                if poll_count == 3:
                    await block.wait()
                if poll_count == 4:
                    self.assertEqual(request.query['marker'], 'cursor-1')
                    return web.json_response({'marker': 'cursor-2', 'updates': [message, second]})
                return web.json_response({'marker': 'cursor-2', 'updates': []})
            self.assertEqual(request.path, f'/graph/{CHAT_ID}/messages')
            self.assertEqual(body, {'recipient': {'chat_id': CHAT_ID}, 'message': {'text': 'Тестовый ответ'}})
            if not sent.is_set():
                sent.set()
                return web.json_response({'error_code': 11}, status=429, headers={'Retry-After': '20'})
            if poll_count > 3:
                restarted.set()
            return web.json_response({'success': True, 'mid': 'mid:answer'})

        app = web.Application()
        app.router.add_route('*', '/graph/{path:.*}', handler)
        consultant = AsyncMock()
        consultant.reply.return_value = 'Тестовый ответ'
        pauses = []
        real_sleep = asyncio.sleep

        async def sleep(delay):
            pauses.append(delay)
            await real_sleep(0)

        async with TestClient(TestServer(app)) as client:
            api = OKAPI(client.session, TOKEN, str(client.make_url('/graph/')))
            with tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / 'ok.sqlite3'
                state = OKState(path, GROUP_ID)
                with patch('ok_bot.asyncio.sleep', side_effect=sleep):
                    task = asyncio.create_task(poll_updates(api, CONFIG, state, consultant))
                    try:
                        for _ in range(1000):
                            if poll_count == 3 or task.done():
                                break
                            await real_sleep(0.005)
                        self.assertEqual(poll_count, 3)
                    finally:
                        task.cancel()
                        with self.assertRaises(asyncio.CancelledError):
                            await task
                        block.set()
                    self.assertEqual(state.load(), 'cursor-1')
                    task = asyncio.create_task(poll_updates(api, CONFIG, OKState(path, GROUP_ID), consultant))
                    try:
                        await asyncio.wait_for(restarted.wait(), 3)
                    finally:
                        task.cancel()
                        with self.assertRaises(asyncio.CancelledError):
                            await task
        self.assertEqual(consultant.reply.await_count, 2)
        self.assertEqual(sum(path.endswith('/messages') for path, _, _ in requests), 3)
        self.assertIn(1, pauses)
        self.assertIn(20, pauses)

    async def test_ambiguous_send_is_not_retried(self):
        api = AsyncMock()
        api.updates.side_effect = [('cursor', [update(), update()]), asyncio.CancelledError]
        api.send_text.side_effect = OKAPIError(status=503)
        consultant = AsyncMock()
        consultant.reply.return_value = 'Тестовый ответ'
        with tempfile.TemporaryDirectory() as directory:
            state = OKState(Path(directory) / 'ok.sqlite3', GROUP_ID)
            with self.assertRaises(asyncio.CancelledError):
                await poll_updates(api, CONFIG, state, consultant)
        api.send_text.assert_awaited_once()
