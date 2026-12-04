import asyncio
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import SendMessage

import bot
from consultant_format import STOREFRONT_URL, format_reply


class ConsultantFormatTests(unittest.TestCase):
    def test_formats_storefront_for_telegram_and_plain_chats(self):
        label = 'Онлайн-витрина «Forest Fair»'
        html, plain = format_reply(f'<a href="{STOREFRONT_URL}">{label}</a>')
        self.assertEqual(html, f'<a href="{STOREFRONT_URL}">{label}</a>')
        self.assertEqual(plain, f"{label}: {STOREFRONT_URL}")

    def test_filters_untrusted_markup_and_link_schemes(self):
        html, plain = format_reply(
            '<a href="javascript:alert(1)" onclick="bad()"><b>Текст</b></a>'
            '<script>bad()</script> &amp; <a href="https://forest-fair.ru/?a=1&amp;b=2">Цены</a>'
        )
        self.assertEqual(html, 'Текст &amp; <a href="https://forest-fair.ru/?a=1&amp;b=2">Цены</a>')
        self.assertEqual(plain, 'Текст & Цены: https://forest-fair.ru/?a=1&b=2')
        self.assertEqual(format_reply('<![bogus]> Витрина')[1], 'Витрина')

    def test_normalizes_encoded_markdown_and_legacy_links(self):
        old = 'https://mikefletcher-byte.github.io/forest-fair/'
        for reply in (
            f'&lt;a href="{old}"&gt;Витрина&lt;/a&gt;',
            f'[Витрина]({old})',
            f'<a href="{old}">Витрина',
        ):
            with self.subTest(reply=reply):
                self.assertEqual(format_reply(reply)[1], f'Витрина: {STOREFRONT_URL}')
        self.assertEqual(format_reply(old)[1], STOREFRONT_URL)


class TelegramConsultantTests(unittest.IsolatedAsyncioTestCase):
    async def test_handler_sends_a_clickable_link(self):
        message = AsyncMock()
        message.from_user.id = 121
        message.text = 'Где витрина?'
        reply = f'<a href="{STOREFRONT_URL}">Витрина</a>'
        with patch.object(bot, 'check_and_save_manager', AsyncMock()), \
             patch.object(bot, 'CHAT_HISTORIES', {}), \
             patch.object(bot, 'call_gemini_rest', AsyncMock(return_value=reply)):
            await bot.consultant_handler(message, AsyncMock())
        message.answer.assert_awaited_once_with(text=reply, parse_mode=ParseMode.HTML, reply_markup=bot.main_kb)

    async def test_rejected_format_falls_back_to_full_plain_url(self):
        message = AsyncMock()
        message.answer.side_effect = [TelegramBadRequest(SendMessage(chat_id=1, text='test'), 'entities'), None]
        await bot.send_telegram_consultant_reply(message, f'<a href="{STOREFRONT_URL}">Витрина</a>')
        self.assertEqual(message.answer.await_args.kwargs['text'], f'Витрина: {STOREFRONT_URL}')
        self.assertIsNone(message.answer.await_args.kwargs['parse_mode'])

    async def test_large_reply_splits_under_telegram_limit(self):
        message = AsyncMock()
        await bot.send_telegram_consultant_reply(message, '🍵' * 2200)
        self.assertEqual(message.answer.await_count, 2)
        for call in message.answer.await_args_list:
            self.assertLessEqual(len(call.kwargs['text'].encode('utf-16-le')) // 2, 4000)


class VKConsultantTests(unittest.IsolatedAsyncioTestCase):
    async def test_long_poll_sends_plain_link_and_escapes_manager_alert(self):
        response = AsyncMock()
        response.json.return_value = {'ts': '2', 'updates': [{
            'type': 'message_new', 'object': {'message': {'from_id': 123, 'peer_id': 123, 'text': '<b>Вопрос</b>'}},
        }]}
        session = MagicMock()
        session.__aenter__.return_value = session
        session.get.return_value.__aenter__.side_effect = [response, asyncio.CancelledError]
        with patch.object(bot.aiohttp, 'ClientSession', return_value=session), \
             patch.object(bot, 'VK_TOKEN', 'mock'), patch.object(bot, 'VK_CHAT_HISTORIES', {}), \
             patch.object(bot, 'vk_call_api', AsyncMock(side_effect=[
                 {'response': {'server': 'https://mock.invalid', 'key': 'mock', 'ts': '1'}}, {'response': 1},
             ])) as vk_api, \
             patch.object(bot, 'call_gemini_rest', AsyncMock(return_value=f'<a href="{STOREFRONT_URL}">Витрина</a>')), \
             patch.object(bot, 'send_manager_alerts', AsyncMock()) as alert:
            with self.assertRaises(asyncio.CancelledError):
                await bot.vk_long_poll_listener(AsyncMock())
        self.assertEqual(vk_api.await_args.args[1], 'messages.send')
        self.assertEqual(vk_api.await_args.args[2]['message'], f'Витрина: {STOREFRONT_URL}')
        self.assertIn('&lt;b&gt;Вопрос&lt;/b&gt;', alert.await_args.args[1])
