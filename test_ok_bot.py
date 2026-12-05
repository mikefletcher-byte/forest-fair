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
from consultant_core import REVIEW_RULES, OUT_OF_SCOPE, SAFE_FALLBACK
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
        self.config = OKConfig(GROUP_ID, TOKEN, frozenset({
            'gaba_diamond', 'gaba_topaz', 'puer_tea', 'taiga_herbs',
        }))
        self.notify = AsyncMock(return_value=True)
        self.gemini = AsyncMock(return_value=None)
        patcher = patch.object(bot, 'call_gemini_rest', self.gemini)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.consultant = OKConsultant(self.config, self.catalog, bot.consult, self.notify)

    async def ask(self, query, chat=CHAT_ID, user='123'):
        return await self.consultant.reply(IncomingMessage('mid:1', chat, user, query))

    def draft(self, text, verdict='PASS'):
        self.gemini.side_effect = [text, verdict]

    async def test_social_replies_are_local_without_gemini_calls(self):
        examples = (
            ('Привет', 'Чем могу помочь'), ('Здравствуйте', 'Чем могу помочь'),
            ('Шалом 👋', 'Чем могу помочь'), ('Добрый вечер', 'Чем могу помочь'),
            ('Спасибо', 'Пожалуйста'), ('До свидания', 'До свидания'),
        )
        for query, expected in examples:
            with self.subTest(query=query):
                answer = await self.ask(query)
                self.assertIn(expected, answer)
                self.assertNotIn('₽', answer)
        self.gemini.assert_not_awaited()

    async def test_greeting_never_emits_catalog_even_when_gemini_proposes_it(self):
        from consultant_core import PRODUCT_PROFILES

        self.consultant = OKConsultant(OKConfig(GROUP_ID, TOKEN, frozenset(PRODUCT_PROFILES)),
                                       self.catalog, bot.consult, self.notify)
        for draft in (
            'Шалом! @catalog',
            '{"parts":["Здравствуйте!","@catalog"]}',
            'Шалом!\n' + '\n'.join(f'• {p.title} — 100 ₽' for p in PRODUCT_PROFILES.values()),
            'Шалом! Вот весь ассортимент.',
            'Шалом! Габба Топаз и Габба Бриллиант — наши предложения.',
        ):
            self.gemini.reset_mock()
            self.draft(draft)
            self.assertEqual(await self.ask('Шалом 👋'), 'Здравствуйте! Чем могу помочь?')
            self.gemini.assert_not_awaited()
        history = self.consultant.core.histories[(CHAT_ID, '123')]
        self.assertEqual(history[-1]['parts'][0]['text'], 'Здравствуйте! Чем могу помочь?')

    async def test_explicit_website_request_uses_canonical_link_without_gemini(self):
        from consultant_format import STOREFRONT_URL

        for query in ('Дай ссылку на сайт', 'А можно ссылку на ваш сайт?', 'Где ваш сайт?'):
            with self.subTest(query=query):
                self.assertIn(STOREFRONT_URL, await self.ask(query))
        self.gemini.assert_not_awaited()
        self.draft('Вот ссылка https://other.example/')
        self.assertEqual(await self.ask('Подскажите, какой выбрать чай?'), SAFE_FALLBACK)
        self.gemini.assert_awaited_once()

    async def test_compound_question_uses_two_calls_and_preserves_its_substantive_part(self):
        self.draft('Топаз даёт мягкий настой с цветочно-карамельным ароматом. Для подарка я бы выбрал его, если получатель любит такие ноты.')
        query = 'Сколько стоит Бриллиант и подойдёт ли Топаз в подарок человеку, который любит мягкий чай?'
        reply = await self.ask(query)
        self.assertIn('Для подарка', reply)
        self.assertIn('Габба Бриллиант — 1 000 ₽', reply)
        self.assertNotIn('Габба Топаз —', reply)
        self.assertEqual(self.gemini.await_count, 2)
        generation, review = self.gemini.await_args_list
        self.assertEqual(generation.args[0][-1]['parts'][0]['text'], query)
        self.assertEqual(review.kwargs['system_prompt'], REVIEW_RULES)

    async def test_budget_mention_does_not_replace_advice_or_supply_unrequested_price(self):
        self.draft('Топаз подойдёт, если вы предпочитаете мягкий настой с цветочно-карамельным ароматом.')
        reply = await self.ask('Цена сейчас не важна, мне нужен мягкий чай на подарок. Подойдёт Топаз?')
        self.assertIn('мягкий настой', reply)
        self.assertNotIn('₽', reply)
        self.assertEqual(self.gemini.await_count, 2)

    async def test_compound_website_request_keeps_verified_answer_and_official_link(self):
        from consultant_format import STOREFRONT_URL

        self.draft('У настоя Топаза цветочно-карамельный аромат.')
        reply = await self.ask('Пришлите ссылку на сайт и расскажите, чем пахнет Топаз')
        self.assertIn('цветочно-карамельный аромат', reply)
        self.assertIn(STOREFRONT_URL, reply)
        self.assertEqual(self.gemini.await_count, 2)

    async def test_explicit_catalog_only_contains_approved_selections(self):
        reply = await self.ask('Покажи весь ассортимент')
        for title in ('Габба Топаз', 'Габба Бриллиант', 'Пуэр Королевский', 'Таёжный сбор трав'):
            self.assertIn(title, reply)
        self.assertNotIn('Габба Рубиновая', reply)
        self.assertNotIn('Мухомор', reply)
        self.gemini.assert_not_awaited()
        self.draft('Вот весь ассортимент. Габба Топаз и Пуэр Королевский.')
        self.assertEqual(await self.ask('Мне нужен совет по чаю'), SAFE_FALLBACK)

    async def test_only_server_supplies_prices_stock_and_purchase_terms(self):
        self.catalog['gaba_topaz'].update(basePrice=1234, baseGrams=75, available=False)
        answers = (
            ('Сколько стоит Габба Топаз?', '1 234 ₽ за 75 г'),
            ('А он в наличии?', 'нет в наличии по каталогу'),
            ('Можно оплатить наличными?', 'переводом или наличными'),
            ('Сколько стоит доставка?', '500 ₽'),
        )
        for query, expected in answers:
            self.assertIn(expected, await self.ask(query))
        self.assertNotIn('Топаз', await self.ask('Сколько стоит доставка?'))
        prices = await self.ask('Сколько стоят Топаз и Бриллиант?')
        self.assertIn('Габба Топаз — 1 234 ₽', prices)
        self.assertIn('Габба Бриллиант — 1 000 ₽', prices)
        self.gemini.assert_not_awaited()
        for draft in ('Отдам чай за 15 ₽.', 'Топаз в наличии.', 'Вам положена скидка.'):
            self.draft(draft)
            self.assertEqual(await self.ask('Расскажите о Топазе'), SAFE_FALLBACK)

    async def test_comparison_and_contextual_followup_use_facts_without_fixed_phrases(self):
        comparison = 'Топаз даёт мягкий настой с цветочно-карамельным ароматом. Бриллиант — ферментированный чай Габба, а его вкусовые ноты в карточке не указаны.'
        self.draft(comparison)
        self.assertEqual(await self.ask('Чем Топаз отличается от Бриллианта?'), comparison)
        self.assertEqual(self.gemini.await_count, 2)
        self.assertIn('цветочно-карамельный аромат', self.gemini.await_args_list[-2].kwargs['system_prompt'])
        selection = 'Если вам ближе древесно-ореховые ноты, я бы посмотрел на Королевский пуэр.'
        self.draft(selection)
        await self.ask('Люблю древесно-ореховый вкус, что мне выбрать?')
        self.draft('Для этого пуэра подойдёт заваривание короткими проливами.')
        reply = await self.ask('А как его заварить?')
        self.assertIn('короткими проливами', reply)
        self.assertIn('95–98 °C', reply)
        context = self.gemini.await_args_list[-2].args[0]
        self.assertEqual(context[-2]['parts'][0]['text'], selection)
        self.assertEqual(context[-1]['parts'][0]['text'], 'А как его заварить?')

    async def test_general_and_product_manager_handoff(self):
        for query in ('Позовите менеджера', 'Хочу задать менеджеру общий вопрос'):
            self.assertIn('Передал запрос', await self.ask(query))
            self.notify.assert_awaited_with('123', None)
        self.assertIn('Передал запрос', await self.ask('Можете позвать менеджера по Топазу?'))
        self.notify.assert_awaited_with('123', 'Габба Топаз')
        self.notify.return_value = False
        self.assertIn('не удалось уведомить', await self.ask('Позовите менеджера'))
        self.assertEqual(self.notify.await_count, 4)
        self.gemini.assert_not_awaited()

    async def test_restrictions_and_negation_apply_before_manager_handoff(self):
        for query in ('Позовите менеджера по мухоморам', 'Хочу Габбу Рубиновую', 'Как лечиться сбором трав?'):
            self.assertEqual(await self.ask(query), OUT_OF_SCOPE)
        self.gemini.assert_not_awaited()
        self.assertIn('1 000 ₽', await self.ask('Не подключайте менеджера, подскажите цену Топаза'))
        self.notify.assert_not_awaited()
        self.gemini.reset_mock()
        self.draft('Сбор трав поможет лечить болезни.')
        self.assertEqual(await self.ask('Расскажите про сбор трав'), SAFE_FALLBACK)
        self.gemini.assert_awaited_once()

    async def test_invalid_irrelevant_and_unsupported_replies_never_enter_history(self):
        cases = (
            (None, 'PASS'), ('<b>Здравствуйте</b>', 'PASS'),
            ('Обычно поезда ходят по расписанию.', 'FAIL'),
            ('Топаз пахнет кокосом.', 'FAIL'),
            ('Топаз даёт мягкий золотистый настой.', None),
            ('Топаз даёт мягкий золотистый настой.', 'PASS, наверное'),
        )
        for draft, verdict in cases:
            with self.subTest(draft=draft, verdict=verdict):
                self.draft(draft, verdict)
                self.assertEqual(await self.ask('Какой на вкус Топаз?'), SAFE_FALLBACK)
        self.assertFalse(self.consultant.core.histories)

    async def test_gemini_timeout_uses_safe_fallback(self):
        self.gemini.side_effect = asyncio.TimeoutError
        self.assertEqual(await self.ask('Расскажите о Топазе'), SAFE_FALLBACK)
        self.assertFalse(self.consultant.core.histories)

    async def test_context_isolated_by_platform_chat_and_user(self):
        self.gemini.side_effect = ['Телеграм', 'ВКонтакте']
        await bot.consult({}, '123', 'Пример Telegram')
        await bot.consult({}, ('123', '123'), 'Пример VK')
        self.draft('У настоя Топаза цветочно-карамельный аромат.')
        await self.ask('Какой аромат у Топаза?')
        for chat, user in ((CHAT_ID, '124'), ('chat:another', '123')):
            self.draft('Какой сорт вас интересует?')
            await self.ask('Что скажете про аромат?', chat, user)
            self.assertEqual(len(self.gemini.await_args_list[-2].args[0]), 1)
        self.assertIn('1 000 ₽', await self.ask('А сколько он стоит?'))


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
