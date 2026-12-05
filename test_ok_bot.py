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
from ok_bot import IncomingMessage, OKConfig, OKState, poll_updates
from consultant_core import BASE_SYSTEM_PROMPT, OUT_OF_SCOPE, SAFE_FALLBACK
from ok_consultant import OKConsultant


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
    async def test_manager_alert_reports_successful_delivery(self):
        telegram = AsyncMock()
        with patch.object(bot, 'get_saved_id', side_effect=[None, None]):
            self.assertFalse(await bot.send_manager_alerts(telegram, 'Тестовое обращение'))
        telegram.send_message.assert_not_awaited()
        telegram.send_message.side_effect = [RuntimeError('test rejection'), None]
        with patch.object(bot, 'get_saved_id', side_effect=[111, 222]):
            self.assertTrue(await bot.send_manager_alerts(telegram, 'Тестовое обращение'))
        self.assertEqual([call.kwargs['chat_id'] for call in telegram.send_message.await_args_list], [111, 222])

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
    def setUp(self):
        self.catalog = load_catalog()
        self.config = OKConfig(GROUP_ID, TOKEN, frozenset({'gaba_diamond', 'gaba_topaz', 'puer_tea', 'taiga_herbs'}))
        self.notify = AsyncMock(return_value=True)
        self.consultant = OKConsultant(self.config, self.catalog, bot.consult, self.notify)
        self.gemini = AsyncMock(return_value=None)
        patcher = patch.object(bot, 'call_gemini_rest', self.gemini)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def ask(self, query, chat=CHAT_ID, user='123'):
        return await self.consultant.reply(IncomingMessage('mid:1', chat, user, query))

    async def test_dialogue_uses_shared_prompt_and_single_model_call_per_turn(self):
        turns = (
            ('Шалом 👋', 'Шалом! Рад, что заглянули. Чем могу помочь?'),
            ('Да вот только с работы, устал сегодня', 'Понимаю. Устраивайтесь поудобнее. Хотите просто поболтать или подобрать чай по вкусу?'),
            ('Как отличить Топаз от Бриллианта и сколько стоит Топаз?',
             'У Топаза мягкий золотистый настой и цветочно-карамельный аромат. Бриллиант — ферментированный чай Габба, его вкусовые ноты в карточке не указаны. Топаз стоит 1 000 ₽ за 50 г.'),
            ('А как его лучше заварить?', 'Для Топаза возьмите 5–7 г на чайник или гайвань объёмом 150–250 мл и воду 85–90 °C. Чай можно заваривать несколькими проливами.'),
            ('И сколько стоит доставка?', 'Доставка стоит 500 ₽, а если сумма заказа достигнет 5 000 ₽ или более, доставка будет бесплатной. Есть самовывоз в Томске.'),
            ('Спасибо!', 'Пожалуйста, обращайтесь!'),
        )
        self.gemini.side_effect = [answer for _, answer in turns]
        for index, (query, answer) in enumerate(turns, 1):
            with self.subTest(query=query):
                self.assertEqual(await self.ask(query), answer)
                self.assertEqual(self.gemini.await_count, index)
        opening = BASE_SYSTEM_PROMPT.split('{repeat_rule}')[0]
        self.assertTrue(bot.SYSTEM_PROMPT.startswith(opening))
        prompt = self.gemini.await_args.kwargs['system_prompt']
        self.assertTrue(prompt.startswith(opening))
        self.assertIn('цветочно-карамельный аромат', prompt)
        self.assertIn('Габба Топаз — 1000 ₽ за 50 г', prompt)
        for excluded in ('Мухомор', 'Габба Рубиновая', 'FOREST10', 'MBarukh'):
            self.assertNotIn(excluded, prompt)
        history = self.gemini.await_args.args[0]
        self.assertEqual(history[-2]['parts'][0]['text'], turns[-2][1])
        self.assertEqual(history[-1]['parts'][0]['text'], turns[-1][0])

    async def test_regression_never_sends_full_catalog_on_hello(self):
        self.gemini.return_value = 'Шалом! Вот весь ассортимент: Топаз — 1000 ₽ за 50 г.'
        self.assertEqual(await self.ask('Шалом 👋'), 'Здравствуйте! Чем могу помочь?')
        self.gemini.assert_awaited_once()
        self.assertFalse(self.consultant.histories)

    async def test_requested_catalog_and_stock_use_verified_product_facts(self):
        self.catalog['gaba_topaz']['available'] = False
        self.gemini.return_value = ('Габба Топаз — 1000 ₽ за 50 г, нет в наличии по каталогу.\n'
                                    'Габба Бриллиант — 1000 ₽ за 50 г, доступно по каталогу.\n'
                                    'Пуэр Королевский — 600 ₽ за 50 г, доступно по каталогу.\n'
                                    'Таёжный сбор трав — 650 ₽ за 50 г, доступно по каталогу.')
        self.assertEqual(await self.ask('Покажи весь ассортимент'), self.gemini.return_value)
        self.assertEqual(self.gemini.await_count, 1)
        self.assertIn('Габба Топаз — 1000 ₽ за 50 г, нет в наличии', self.gemini.await_args.kwargs['system_prompt'])

    async def test_rejects_unverified_prices_missing_products_and_stock_claims(self):
        self.catalog['gaba_topaz']['available'] = False
        for bad in (
            'Топаз стоит 700 ₽.', 'Топаз стоит 700.', 'Топаз стоит 1000 ₽ за 100 г.',
            'Топаз в наличии.', 'Рубиновая стоит 1000 ₽.', 'Могу предложить пантерный колпак.',
            'На Топаз действует промокод FOREST10.', 'Доставка стоит 5000 ₽.',
        ):
            with self.subTest(reply=bad):
                self.gemini.return_value = bad
                self.assertEqual(await self.ask('Подскажите про Топаз'), SAFE_FALLBACK)
        self.assertFalse(self.consultant.histories)

    async def test_health_questions_receive_relevant_cautious_replies(self):
        answer = 'Я не могу оценить совместимость чая с вашим лекарством по переписке. Лучше уточните это у фармацевта, показав состав.'
        self.gemini.return_value = answer
        self.assertEqual(await self.ask('Можно пить Топаз вместе с лекарствами?'), answer)
        self.gemini.assert_awaited_once()
        self.gemini.return_value = 'Советую 2 чашки в день.'
        self.assertIn('фармацевта', await self.ask('А сколько можно?'))
        self.gemini.return_value = 'Топаз стоит 1000 ₽ за 50 г. По поводу бессонницы лучше спросить у врача.'
        self.assertNotIn('₽', await self.ask('Подходит Топаз от бессонницы?'))
        self.gemini.return_value = 'Этот чай лечит бессонницу. Принимайте по 2 чашки перед сном.'
        fallback = await self.ask('Поможет ли Топаз от бессонницы?')
        self.assertIn('сон', fallback)
        self.assertIn('врачом', fallback)
        self.assertNotIn('2 чашки', fallback)
        self.assertEqual(self.gemini.await_count, 4)
        safe = 'Габба Топаз не лечит бессонницу. По вопросу сна лучше проконсультироваться с врачом.'
        self.gemini.return_value = safe
        self.assertEqual(await self.ask('То есть Топаз не поможет от бессонницы?'), safe)
        self.assertIn('врачом', await self.ask('Мухомор поможет лечить бессонницу?'))
        self.assertEqual(self.gemini.await_count, 5)

    async def test_sends_clickable_official_url_and_refuses_other_links(self):
        from consultant_format import STOREFRONT_URL

        self.gemini.return_value = f'Вот <a href="{STOREFRONT_URL}">наш сайт</a>. '
        self.assertEqual(await self.ask('Можно ссылку на ваш сайт?'), f'Вот наш сайт: {STOREFRONT_URL}.')
        self.gemini.return_value = 'Зайдите на https://elsewhere.example/'
        reply = await self.ask('Пришлите ссылку на сайт')
        self.assertIn(STOREFRONT_URL, reply)
        self.assertNotIn('elsewhere', reply)
        self.assertEqual(self.gemini.await_count, 2)

    async def test_manager_handoff_and_restrictions_stay_in_adapter(self):
        self.assertIn('Передал запрос', await self.ask('Хочу задать менеджеру общий вопрос'))
        self.notify.assert_awaited_once_with('123', None)
        self.assertIn('Передал запрос', await self.ask('Позовите менеджера по Топазу'))
        self.notify.assert_awaited_with('123', 'Габба Топаз')
        self.assertEqual(await self.ask('Позовите менеджера по мухоморам'), OUT_OF_SCOPE)
        self.assertEqual(await self.ask('Хочу Габбу Рубиновую'), OUT_OF_SCOPE)
        self.gemini.assert_not_awaited()

    async def test_context_isolated_and_model_error_has_safe_fallback(self):
        self.gemini.side_effect = ['Телеграм', 'ВКонтакте', 'Шалом! Чем помочь?', 'Какой сорт вас интересует?',
                                   'Можете назвать сорт?', None]
        await bot.consult({}, '123', 'Пример Telegram')
        await bot.consult({}, ('123', '123'), 'Пример VK')
        await self.ask('Шалом')
        for chat, user in ((CHAT_ID, '124'), ('chat:another', '123')):
            await self.ask('Какие ноты?', chat, user)
            self.assertEqual(len(self.gemini.await_args.args[0]), 1)
        self.assertEqual(await self.ask('Какой на вкус?'), SAFE_FALLBACK)
        history = self.gemini.await_args.args[0]
        self.assertEqual([entry['parts'][0]['text'] for entry in history],
                         ['Шалом', 'Шалом! Чем помочь?', 'Какой на вкус?'])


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
                    return web.json_response({'marker': 'cursor-1', 'updates': []})
                if poll_count == 4:
                    self.assertEqual(request.query['marker'], 'cursor-1')
                    return web.json_response({'marker': 'cursor-2', 'updates': [message, second]})
                # The next poll starts only after the cursor has been saved in
                # the worker thread. Keep it pending until the test cancels.
                restarted.set()
                await block.wait()
                return web.json_response({'marker': 'cursor-2', 'updates': []})
            self.assertEqual(request.path, f'/graph/{CHAT_ID}/messages')
            self.assertEqual(body, {'recipient': {'chat_id': CHAT_ID}, 'message': {'text': 'Тестовый ответ'}})
            if not sent.is_set():
                sent.set()
                return web.json_response({'error_code': 11}, status=429, headers={'Retry-After': '20'})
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
                    block.clear()
                    task = asyncio.create_task(poll_updates(api, CONFIG, OKState(path, GROUP_ID), consultant))
                    try:
                        await asyncio.wait_for(restarted.wait(), 3)
                    finally:
                        task.cancel()
                        with self.assertRaises(asyncio.CancelledError):
                            await task
                        block.set()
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
