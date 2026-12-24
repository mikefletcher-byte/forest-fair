import asyncio
import io
import json
import logging
import os
import random
import re
import sys
import tempfile
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from html import escape
from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ChatAction, ChatType, ParseMode
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    CallbackQuery,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
    WebAppInfo,
)
import aiohttp
from aiohttp import web

from auth_store import AuthStore, InactiveUser
from auth_api import (
    delete_session_cookie,
    generate_csrf_token,
    get_authenticated_session,
    get_bearer_session,
    list_orders_for_user,
    set_session_cookie,
    validate_csrf_token, QuerylessAccessLogger,
)
from cart import CartError, find_checkout, json_object, load_catalog, open_cart, response, session_user
from consultant_core import build_system_prompt, chanterelles_stock_notice
from consultant_format import STOREFRONT_URL, format_reply
from auth_email import EmailCodeService
from email_auth_api import register_email_auth_routes
from ok_bot import OKConfig, run_ok_bot
from ok_publisher import publish_ok_blog, publish_scheduled_ok_blog, Ledger as BlogLedger, digest as blog_digest
from welcome_posts import handle_command as handle_welcome_command, welcome_text, note_review_post
from web_chat_api import register_web_chat
from telegram_auth import TelegramInitDataError, verify_telegram_init_data
from vk_auth import (
    DEFAULT_VK_REDIRECT_URI,
    handle_vk_auth_callback,
    handle_vk_auth_start,
)
from yandex_auth import (REDIRECT_URI as YANDEX_REDIRECT_URI, handle_yandex_status,
                         handle_yandex_start, handle_yandex_link, handle_yandex_callback, handle_yandex_exchange)
from telegram_oidc import (
    TelegramOIDCClient,
    handle_telegram_oidc_callback,
    handle_telegram_oidc_exchange,
    handle_telegram_oidc_start,
)


# =====================================================================
# КОНФИГУРАЦИЯ И КЛЮЧИ
# =====================================================================
BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def load_secret(filename: str, fallback: str = "") -> str:
    path = os.path.join(BASE_DIR, filename) if not os.path.isabs(filename) else filename
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                return f.read().strip()
        except Exception:
            return fallback
    return fallback


TELEGRAM_TOKEN = load_secret("tg_token.txt", "")
TELEGRAM_OIDC_CLIENT_ID = os.environ.get("TELEGRAM_OIDC_CLIENT_ID", "").strip()
TELEGRAM_OIDC_CLIENT_SECRET = os.environ.get("TELEGRAM_OIDC_CLIENT_SECRET", "").strip()
TELEGRAM_OIDC_REDIRECT_URI = os.environ.get(
    "TELEGRAM_OIDC_REDIRECT_URI",
    "https://api.forest-fair.ru:8443/api/auth/telegram/oidc/callback",
).strip()
TELEGRAM_OIDC_FRONTEND_URL = os.environ.get(
    "TELEGRAM_OIDC_FRONTEND_URL", "https://forest-fair.ru/"
).strip()
VK_ID_APP_ID = os.environ.get("VK_ID_APP_ID", "").strip()
VK_ID_REDIRECT_URI = os.environ.get(
    "VK_ID_REDIRECT_URI", DEFAULT_VK_REDIRECT_URI
).strip()
GEMINI_API_KEY = load_secret("key.txt", "")
VK_TOKEN = load_secret("vk_token.txt", "")
VK_GROUP_ID = 236995482
VK_ALBUM_ID = 312072854

# Пути для поиска картинок блога для Telegram
CANDIDATE_PICS_DIRS = [
    "/root/vkpict",
    "/root/forest_bot/vkpict",
    os.path.join(BASE_DIR, "vkpict"),
    r"E:\forest_bot\vkpict",
    os.path.join(BASE_DIR, "Pictures"),
]

BLOG_INDEX_FILE = os.path.join(BASE_DIR, "blog_pic_index.txt")

WEBAPP_URL = STOREFRONT_URL
TG_SHOP_LINK = "https://t.me/ForestFairTomsk_bot?start=shop"
MANAGER_USERNAME = "MBarukh"
GROUP_USERNAME = "@ForestFair70"

log_handlers = [logging.FileHandler(os.path.join(BASE_DIR, "bot.log"), encoding="utf-8")]
if sys.stdout is not None:
    log_handlers.append(logging.StreamHandler(sys.stdout))

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
    handlers=log_handlers,
)

CACHED_LOGO_ID = None
CHAT_HISTORIES = {}
VK_CHAT_HISTORIES = {}
MANAGER_CHAT_ID_FILE = os.path.join(BASE_DIR, "manager_id.txt")
ADMIN_CHAT_ID_FILE = os.path.join(BASE_DIR, "admin_id.txt")
REMINDERS_FILE = os.path.join(BASE_DIR, "reminders.json")
ORDERS_FILE = os.path.join(BASE_DIR, "orders.json")
AUTH_DB_FILE = os.environ.get("FORESTFAIR_AUTH_DB", os.path.join(BASE_DIR, "auth.sqlite3"))
EMAIL_OTP_PEPPER = os.environ.get("EMAIL_OTP_PEPPER", "")

FILE_LOCK = asyncio.Lock()


def get_saved_id(filepath: str):
    if os.path.exists(filepath):
        try:
            with open(filepath, "r", encoding="utf-8") as f:
                return int(f.read().strip())
        except Exception:
            return None
    return None


async def save_id_async(filepath: str, chat_id: int):
    async with FILE_LOCK:
        try:
            with open(filepath, "w", encoding="utf-8") as f:
                f.write(str(chat_id))
        except Exception as e:
            logging.warning("Не удалось сохранить ID в %s: %s", filepath, e)


async def check_and_save_manager(user):
    if not user:
        return
    if user.username and user.username.lower() == MANAGER_USERNAME.lower():
        await save_id_async(MANAGER_CHAT_ID_FILE, user.id)
    elif get_saved_id(ADMIN_CHAT_ID_FILE) is None:
        await save_id_async(ADMIN_CHAT_ID_FILE, user.id)


def load_reminders():
    if os.path.exists(REMINDERS_FILE):
        try:
            with open(REMINDERS_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return []
    return []


async def save_reminders_async(data):
    async with FILE_LOCK:
        try:
            with open(REMINDERS_FILE, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
        except Exception as e:
            logging.warning("Ошибка сохранения reminders.json: %s", e)


async def register_customer_order(user_id: int, full_name: str):
    async with FILE_LOCK:
        reminders = load_reminders()
        now_ts = time.time()
        reminders.append(
            {
                "user_id": user_id,
                "name": full_name,
                "order_ts": now_ts,
                "review_sent": False,
                "reactivate_sent": False,
            }
        )
        try:
            with open(REMINDERS_FILE, "w", encoding="utf-8") as f:
                json.dump(reminders, f, ensure_ascii=False, indent=2)
        except Exception as e:
            logging.warning("Ошибка сохранения reminders.json: %s", e)


# =====================================================================
# БАЗА ЗАКАЗОВ И СТАТУСОВ
# =====================================================================
def load_orders() -> dict:
    try:
        with open(ORDERS_FILE, "r", encoding="utf-8") as f:
            orders = json.load(f)
    except FileNotFoundError:
        return {}
    if not isinstance(orders, dict):
        raise ValueError("Invalid orders file")
    return orders


def write_orders(orders):
    directory = os.path.dirname(os.path.abspath(ORDERS_FILE))
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=directory, delete=False) as file:
        temp_path = file.name
        try:
            json.dump(orders, file, ensure_ascii=False, indent=2)
            file.flush()
            os.fsync(file.fileno())
        except BaseException:
            file.close()
            os.unlink(temp_path)
            raise
    try:
        os.replace(temp_path, ORDERS_FILE)
        if os.name == "posix":
            directory_fd = os.open(directory, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
    finally:
        if os.path.exists(temp_path):
            os.unlink(temp_path)


async def save_orders_async(data: dict):
    async with FILE_LOCK:
        try:
            write_orders(data)
        except Exception as e:
            logging.warning("Ошибка сохранения orders.json: %s", e)


def create_saved_order(orders, data, user_id, cart_revision):
    next_num = 101 + len(orders)
    order_id = str(next_num)
    while order_id in orders:
        next_num += 1
        order_id = str(next_num)

    now_str = time.strftime("%d.%m.%Y %H:%M", time.localtime())
    record = {
        "order_id": order_id,
        "created_at": now_str,
        "customer_name": data.get("customer_name", "Покупатель"),
        "phone": data.get("phone", "Не указан"),
        "address": data.get("address", "Не указан"),
        "delivery_method": data.get("delivery_method", "Курьер / Доставка"),
        "payment_method": data.get("payment_method", "Переводом"),
        "items": data.get("items", []),
        "total": data.get("total", 0),
        "status_code": "new",
        "status_text": "🟡 Принят, ожидает подтверждения менеджера",
        "track_number": "",
        "tg_user_id": None,
        "user_id": user_id,
        "cart_revision": cart_revision,
    }
    orders[order_id] = record
    write_orders(orders)
    return record


def get_logo_image():
    for filename in ["logo.jpg", "logo.jpeg", "logo.png"]:
        p = os.path.join(BASE_DIR, filename)
        if os.path.exists(p):
            return FSInputFile(p)
    return None


def get_review_banner_image():
    paths = [
        os.path.join(BASE_DIR, "Pictures", "review_banner.jpg"),
        os.path.join(BASE_DIR, "Pictures", "review_banner.jpeg"),
        os.path.join(BASE_DIR, "Pictures", "review_banner.png"),
        os.path.join(BASE_DIR, "review_banner.jpg"),
        os.path.join(BASE_DIR, "logo.jpg"),
    ]
    for p in paths:
        if os.path.exists(p):
            return FSInputFile(p)
    return None


def clean_html_for_vk(text: str) -> str:
    """
    Преобразует HTML-разметку в формат ВКонтакте:
    1. Для внутренних ссылок ВК делает кликабельный синий текст [clubID|Текст].
    2. Для ссылки на бота подменяет её на витрину магазина.
    3. Для внешних ссылок формирует запись без круглых скобок.
    4. Счищает остальные HTML-теги.
    """
    def replace_link(match):
        href = match.group(1).strip()
        label = match.group(2).strip()

        # 1. Если попала ссылка на бота (t.me/...start=shop) — заменяем на веб-витрину
        if "t.me" in href and "start=shop" in href:
            href = WEBAPP_URL

        # 2. Если ссылка ведёт на саму группу ВК
        if f"club{VK_GROUP_ID}" in href or f"public{VK_GROUP_ID}" in href or "forestfair70" in href:
            return f"[club{VK_GROUP_ID}|{label}]"

        # 3. Если ссылка на другое сообщество ВК
        vk_club_match = re.search(r"vk\.com/(?:club|public)(\d+)", href)
        if vk_club_match:
            return f"[club{vk_club_match.group(1)}|{label}]"

        # 4. Внешняя ссылка без круглых скобок ()
        display_url = re.sub(r"^https?://", "", href).rstrip("/")
        if label and label != href:
            return f"{label}: {display_url}"
        return display_url

    text = re.sub(
        r'<a\s+[^>]*href=[\'"]([^\'"]+)[\'"][^>]*>(.*?)</a>',
        replace_link,
        text,
        flags=re.IGNORECASE | re.DOTALL,
    )
    text = re.sub(r"</?[a-zA-Z0-9]+[^>]*>", "", text)
    return text.strip()


# =====================================================================
# НАСТРОЙКА GEMINI REST API
# =====================================================================
_STOCK_CATALOG = load_catalog()

def _stock_label(sku):
    return "В наличии" if _STOCK_CATALOG.get(sku, {}).get("available") is True else "Нет в наличии"

SYSTEM_PROMPT = build_system_prompt(
    f"""Грибы и дикоросы:
• Красный (колпак 1-й сорт) — 1 250 ₽ (50 г)
• Красный (колпак 2-й сорт) — 1 000 ₽ (50 г)
• Пантерный (колпак 1-й сорт) — 4 000 ₽ (50 г)
• Пантерный (колпак 2-й сорт) — 3 750 ₽ (50 г)
• Пантерный (шляпки 1-й сорт) — 3 500 ₽ (50 г)
• Пантерный (шляпки 2-й сорт) — 3 000 ₽ (50 г)
• Лисичка свежая (1-й сорт) — 4 200 ₽ (1 кг) — {_stock_label('chanterelle_1')}
• Лисичка свежая (2-й сорт) — 3 800 ₽ (1 кг) — {_stock_label('chanterelle_2')}

Ежовик и таежные сборы:
• Мицелий Ежовика Гребенчатого (Россия) — 500 ₽ (100 г)
• Мицелий Ежовика Гребенчатого Опт (Россия) — 25 000 ₽ (10 кг)
• Таежный сбор трав (антипаразитарный) — 650 ₽ (50 г)

Премиальные чаи:
• Габба Рубиновая — 1 000 ₽ (50 г)
• Габба Топаз — 1 000 ₽ (50 г)
• Габба Бриллиант — 1 000 ₽ (50 г)
• Пуэр Королевский — 600 ₽ (50 г)
• Пуэр Ся-То — 600 ₽ (50 г)""",
    channel_rules="4. В живой речи вместо прямого слова «мухомор» используй точные названия из нашего ассортимента: «Красный колпак», «Пантерный колпак», «Пантерные шляпки» (обрати внимание: красных раскрытых шляпок у нас нет, красный идет только в форме отборных колпаков 1-го и 2-го сорта!).",
    repeat_rule="НЕ ПОВТОРЯЙ в каждом сообщении одни и те же шаблонные абзацы про телефон менеджера и промокод FOREST10, если уже упоминал их ранее.",
    link="Витрина магазина с выбором веса: оформляй ссылку СТРОГО через HTML: <a href='https://forest-fair.ru/'>Онлайн-витрина «Forest Fair»</a>",
    channel_details="""- Промокод FOREST10 дает скидку 10% на любую продукцию!
- Менеджер: Матвей (@MBarukh), телефон: +7(996)-636-45-66.
""",
)

MODELS_POOL = [
    # These models were verified with the project's API key and GenerateContent.
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
]


async def update_models_pool():
    """Keep the explicitly verified model list; catalog visibility is not quota proof."""
    if not GEMINI_API_KEY:
        logging.warning("GEMINI_API_KEY не найден, генерация Gemini отключена.")
        return
    logging.info("Используется проверенный пул Gemini: %s", MODELS_POOL)


def extract_gemini_text(data: dict) -> str | None:
    """Return only complete text responses; reject empty or truncated candidates."""
    candidates = data.get("candidates") or []
    if not candidates:
        return None
    candidate = candidates[0]
    if candidate.get("finishReason") not in ("STOP",):
        return None
    parts = (candidate.get("content") or {}).get("parts") or []
    chunks = [part.get("text", "") for part in parts if isinstance(part, dict)]
    result = "".join(chunks).strip()
    return result or None


async def call_gemini_rest(contents_list, use_system=True, *, system_prompt=None, before_attempt=None):
    if not GEMINI_API_KEY:
        logging.warning("Gemini: API-ключ не настроен.")
        return None

    headers = {"Content-Type": "application/json", "X-goog-api-key": GEMINI_API_KEY}
    payload = {
        "contents": contents_list,
        "generationConfig": {"temperature": 0.7, "maxOutputTokens": 2048},
    }
    if use_system:
        payload["systemInstruction"] = {"parts": [{"text": SYSTEM_PROMPT if system_prompt is None else system_prompt}]}

    timeout = aiohttp.ClientTimeout(total=35, connect=10)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        for model_name in MODELS_POOL:
            if before_attempt is not None:
                await before_attempt()
            url = (
                "https://generativelanguage.googleapis.com/v1beta/models/"
                + model_name
                + ":generateContent"
            )
            try:
                async with session.post(url, headers=headers, json=payload) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        result = extract_gemini_text(data)
                        if result:
                            logging.info("Gemini: ответ получен от %s.", model_name)
                            return result.replace("**", "")
                        logging.warning(
                            "Gemini %s: пустой или незавершённый ответ; пробую следующую модель.",
                            model_name,
                        )
                    else:
                        # Do not log response bodies: they may contain request or account details.
                        logging.warning("Gemini %s вернула HTTP %s.", model_name, resp.status)
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                logging.warning("Gemini %s: ошибка сети (%s).", model_name, type(exc).__name__)
            except (ValueError, KeyError, TypeError) as exc:
                logging.warning("Gemini %s: некорректный ответ (%s).", model_name, type(exc).__name__)
            await asyncio.sleep(0.4)
    logging.error("Gemini: все проверенные модели недоступны или вернули неполный ответ.")
    return None


async def consult(histories, key, query, *, system_prompt=None, accept=None, before_attempt=None):
    # Keep whole turns and only save replies that passed the channel's validation.
    history = histories.get(key, [])[-10:] + [{"role": "user", "parts": [{"text": query}]}]
    kwargs = {"system_prompt": system_prompt}
    if before_attempt is not None:
        kwargs["before_attempt"] = before_attempt
    reply = chanterelles_stock_notice(query, _STOCK_CATALOG) if system_prompt is None else None
    if reply is None:
        reply = await call_gemini_rest(history, **kwargs)
    if not reply or (accept is not None and not accept(reply)):
        return None
    histories[key] = history + [{"role": "model", "parts": [{"text": reply}]}]
    return reply


# =====================================================================
# СИНХРОННЫЙ ВЫБОР ОБЛОЖКИ ДЛЯ TG И VK ПО ПОРЯДКУ
# =====================================================================
def get_blog_index() -> int:
    """Read the shared blog rotation without consuming the next TG/VK slot."""
    idx = 0
    if os.path.exists(BLOG_INDEX_FILE):
        try:
            with open(BLOG_INDEX_FILE, "r", encoding="utf-8") as f:
                idx = int(f.read().strip())
        except Exception:
            idx = 0

    return idx


def get_and_advance_blog_index() -> int:
    idx = get_blog_index()
    next_idx = idx + 1
    try:
        with open(BLOG_INDEX_FILE, "w", encoding="utf-8") as f:
            f.write(str(next_idx))
    except Exception as e:
        logging.warning("Не удалось сохранить индекс блога: %s", e)

    return idx


def get_tg_blog_image_by_index(idx: int) -> str | None:
    target_dir = None
    for p in CANDIDATE_PICS_DIRS:
        if os.path.exists(p) and os.path.isdir(p):
            target_dir = p
            break

    if not target_dir:
        return None

    valid_exts = (".jpg", ".jpeg", ".png", ".webp")
    files = sorted(
        [
            os.path.join(target_dir, f)
            for f in os.listdir(target_dir)
            if f.lower().endswith(valid_exts) and "logo" not in f.lower()
        ]
    )

    if not files:
        return None

    return files[idx % len(files)]


async def get_vk_album_covers(session: aiohttp.ClientSession) -> list[str]:
    """Считывает список фото из альбома ВК в оригинальном порядке"""
    url_desktop = f"https://vk.com/album-{VK_GROUP_ID}_{VK_ALBUM_ID}"
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    }
    try:
        async with session.get(url_desktop, headers=headers, timeout=12) as resp:
            if resp.status == 200:
                html = await resp.text()
                raw_ids = re.findall(r"photo-" + str(VK_GROUP_ID) + r"_(\d+)", html)
                if not raw_ids:
                    raw_ids = re.findall(r'"-' + str(VK_GROUP_ID) + r'_(\d+)"', html)
                
                seen = set()
                ordered = []
                for pid in raw_ids:
                    if pid not in seen:
                        seen.add(pid)
                        ordered.append(f"photo-{VK_GROUP_ID}_{pid}")
                if ordered:
                    return ordered
    except Exception as e:
        logging.warning("Не удалось спарсить альбом ВК: %s", e)
    return ["photo-236995482_457239083"]


# =====================================================================
# ВКОНТАКТЕ API И ПУБЛИКАЦИЯ НА СТЕНУ
# =====================================================================
async def vk_call_api(
    session: aiohttp.ClientSession, method: str, params: dict
) -> dict:
    if not VK_TOKEN:
        return {}
    params["access_token"] = VK_TOKEN
    params["v"] = "5.199"
    url = "https://api.vk.com/method/" + method
    try:
        async with session.post(url, data=params, timeout=20) as resp:
            data = await resp.json()
            if "error" in data:
                logging.warning("VK API Error (%s): code=%s", method, data["error"].get("error_code") if isinstance(data["error"],dict) else "unknown")
            return data
    except Exception as e:
        logging.warning("Ошибка соединения с VK API (%s): %s", method, e)
        return {}


async def publish_vk_wall_post(
    session: aiohttp.ClientSession, post_text: str, current_idx: int = 0
):
    if not VK_TOKEN:
        logging.warning("VK_TOKEN не найден, публикация в ВК пропущена.")
        return

    clean_text = clean_html_for_vk(post_text)

    # Берем фото из альбома под тем же порядковым номером, что и в Telegram
    covers = await get_vk_album_covers(session)
    chosen_cover = covers[current_idx % len(covers)] if covers else "photo-236995482_457239083"

    params = {
        "owner_id": "-" + str(VK_GROUP_ID),
        "from_group": "1",
        "message": clean_text,
        "attachments": chosen_cover,
    }
    res = await vk_call_api(session, "wall.post", params)
    if res.get("response", {}).get("post_id"):
        logging.info(
            "Пост блога успешно опубликован в ВК! ID: %s (Обложка №%s: %s)",
            res["response"]["post_id"],
            (current_idx % len(covers)) + 1 if covers else 1,
            chosen_cover,
        )
        return True
    else:
        logging.error("Ошибка при публикации поста в ВК.")
        return False


# =====================================================================
# КЛАВИАТУРЫ И ШАБЛОНЫ TELEGRAM
# =====================================================================
main_kb = ReplyKeyboardMarkup(
    keyboard=[
        [
            KeyboardButton(text="🛒 Открыть Магазин")
        ],
        [
            KeyboardButton(text="🍄 Каталог и цены"),
            KeyboardButton(text="📖 Памятка по приему и завариванию"),
        ],
        [
            KeyboardButton(text="📦 Оформить заказ"),
            KeyboardButton(text="🎁 Скидка / Промокод"),
        ],
    ],
    resize_keyboard=True,
    input_field_placeholder="Откройте магазин или задайте вопрос...",
)


shop_webapp_kb = InlineKeyboardMarkup(
    inline_keyboard=[
        [
            InlineKeyboardButton(
                text="🛒 Открыть Магазин",
                web_app=WebAppInfo(url=WEBAPP_URL),
            )
        ]
    ]
)


def get_manager_order_kb(
    order_id: str, tg_user_id=None, full_name="Покупатель"
) -> InlineKeyboardMarkup:
    rows = []
    if tg_user_id:
        rows.append(
            [
                InlineKeyboardButton(
                    text="💬 Написать покупателю (" + str(full_name) + ")",
                    url="tg://user?id=" + str(tg_user_id),
                )
            ]
        )
    rows.append(
        [
            InlineKeyboardButton(
                text="🔵 Собирается", callback_data="st_" + str(order_id) + "_pack"
            ),
            InlineKeyboardButton(
                text="🚚 Отправлен", callback_data="st_" + str(order_id) + "_ship"
            ),
            InlineKeyboardButton(
                text="🟢 Выполнен", callback_data="st_" + str(order_id) + "_done"
            ),
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def get_group_post_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="🛒 Открыть Магазин",
                    url="https://t.me/ForestFairTomsk_bot?start=shop"
                )
            ],
            [
                InlineKeyboardButton(
                    text="💬 Консультация и Подбор продукции",
                    url="https://t.me/ForestFairTomsk_bot?start=welcome"
                )
            ],
            [
                InlineKeyboardButton(
                    text="🍄 Посмотреть Каталог и цены",
                    url="https://t.me/ForestFairTomsk_bot?start=catalog"
                )
            ]
        ]
    )


def get_blog_post_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="🛒 Открыть Магазин",
                    url="https://t.me/ForestFairTomsk_bot?start=shop"
                )
            ],
            [
                InlineKeyboardButton(
                    text="💬 Обратная связь / Консультация",
                    url="https://t.me/ForestFairTomsk_bot?start=welcome"
                )
            ]
        ]
    )


def get_review_topic_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="🛒 Открыть Магазин",
                    url="https://t.me/ForestFairTomsk_bot?start=shop",
                )
            ],
            [
                InlineKeyboardButton(
                    text="💬 Написать менеджеру Матвею",
                    url="https://t.me/MBarukh",
                )
            ],
            [
                InlineKeyboardButton(
                    text="✍️ Отзывы",
                    url="https://t.me/ForestFair70/290",
                )
            ],
        ]
    )


WELCOME_TEXT = (
    "🌲 <b>Добро пожаловать в «Forest Fair — Лесная Ярмарка»!</b> 🌲\n\n"
    "Мы находимся в сердце Сибири — в г. <b>Томск</b>, и бережно заготавливаем для вас "
    "таежную продукцию, целебные дикоросы, лесные грибы и премиальные чаи.\n\n"
    "🛒 <b>Нажмите кнопку «Открыть Магазин» под этим сообщением</b>, чтобы открыть интерактивную витрину с расчетом веса и оформлением доставки!\n\n"
    "🌿 Или <b>просто напишите любой вопрос прямо в этот чат</b> — мы подробно проконсультируем вас!\n\n"
    "🔗 <b>Наши контакты:</b>\n"
    "• Сообщество TG: <a href='https://t.me/ForestFair70'>Forest Fair — Лесная Ярмарка</a>\n"
    "• Сообщество VK: <a href='https://vk.com/forestfair70'>vk.com/forestfair70</a>\n"
    "• Заказ у менеджера: @MBarukh (Матвей)\n"
    "• 💻 Digital-архитектура: @DJonWeaK"
)

GROUP_POST_TEXT = welcome_text("tg")


CATALOG_TEXT = (
    "🍄 <b>АКТУАЛЬНЫЙ КАТАЛОГ И ЦЕНЫ «Forest Fair»</b> 🌲\n\n"
    "🔴 <b>Красный (колпак 1-й сорт)</b> — <b>1 250 ₽</b> (50 г)\n"
    "🔴 <b>Красный (колпак 2-й сорт)</b> — <b>1 000 ₽</b> (50 г)\n"
    "✨ <i>Глубокий сон, снятие тревожности и стресса, мягкий вечерний профилактический курс.</i>\n\n"
    "🐆 <b>Пантерный (колпак 1-й сорт)</b> — <b>4 000 ₽</b> (50 г)\n"
    "🐆 <b>Пантерный (колпак 2-й сорт)</b> — <b>3 750 ₽</b> (50 г)\n"
    "🐆 <b>Пантерный (шляпки 1-й сорт)</b> — <b>3 500 ₽</b> (50 г)\n"
    "🐆 <b>Пантерный (шляпки 2-й сорт)</b> — <b>3 000 ₽</b> (50 г)\n"
    "✨ <i>Высокая природная концентрация и активность для опытных ценителей.</i>\n\n"
    f"🧡 <b>Лисичка свежая (1-й сорт)</b> — <b>4 200 ₽</b> (1 кг) — {_stock_label('chanterelle_1')}\n"
    f"🧡 <b>Лисичка свежая (2-й сорт)</b> — <b>3 800 ₽</b> (1 кг) — {_stock_label('chanterelle_2')}\n"
    "\n"
    "🧠 <b>Мицелий Ежовика (Россия)</b> — <b>500 ₽</b> (от 100 г)\n"
    "🧠 <b>Мицелий Ежовика Опт (Россия)</b> — <b>25 000 ₽</b> (от 10 кг)\n"
    "✨ <i>Российский природный ноотроп для памяти, концентрации внимания и нейрогенеза.</i>\n\n"
    "🍵 <b>Премиальный чай Габба:</b>\n"
    "• <b>Габба Рубиновая</b> — <b>1 000 ₽</b> (50 г)\n"
    "• <b>Габба Топаз</b> — <b>1 000 ₽</b> (50 г)\n"
    "• <b>Габба Бриллиант</b> — <b>1 000 ₽</b> (50 г)\n"
    "✨ <i>Высокое содержание природной ГАМК, снятие напряжения без сонливости, ясность мыслей.</i>\n\n"
    "☕️ <b>Выдержанный чай Пуэр:</b>\n"
    "• <b>Пуэр Королевский</b> — <b>600 ₽</b> (50 г)\n"
    "• <b>Пуэр Ся-То</b> — <b>600 ₽</b> (50 г)\n"
    "✨ <i>Мощная ровная бодрость на весь день, здоровая альтернатива кофе и тонус ЖКТ.</i>\n\n"
    "🌿 <b>Таежный сбор трав (Антипаразитарный)</b> — <b>650 ₽</b> (50 г)\n\n"
    "➖➖➖➖➖➖➖➖➖➖➖➖\n"
    "🚚 <b>Доставка:</b> 500 ₽ (при заказе от 5 000 ₽ — <b>БЕСПЛАТНО!</b>) или самовывоз в г. Томск.\n"
    "🎁 <b>Промокод FOREST10</b> дает скидку 10% на любую продукцию!\n\n"
    "🛒 <b>Нажмите кнопку «Открыть Магазин» внизу</b>, чтобы выбрать вес и оформить заказ!"
)

GUIDE_TEXT = (
    "📖 <b>ПАМЯТКА ПО ПРИЕМУ И ЗАВАРИВАНИЮ ДАРОВ «FOREST FAIR»</b> 🌲\n\n"
    "🍄 <b>1. Красный колпак, Пантерный колпак и Пантерные шляпки:</b>\n"
    "• <b>Форма приема:</b> измельченную часть или цельный кусочек запивают теплой водой (до 40°C). Не заливайте крутым кипятком!\n"
    "• <b>Рекомендуемые микро-порции:</b>\n"
    "  — <i>Красный колпак:</i> 0.3 – 0.5 г утром натощак (для ровного фона) и/или 0.5 г вечером за 1 час до сна (для глубокого восстановления).\n"
    "  — <i>Пантерный (колпак / шляпки):</i> начинайте строго с минимальной порции 0.15 – 0.25 г (он в 3–4 раза активнее красного!).\n"
    "• <b>Хранение:</b> в плотно закрытом пакете в темном сухом месте при комнатной температуре.\n\n"
    "🧠 <b>2. Мицелий Ежовика Гребенчатого:</b>\n"
    "• <b>Форма приема:</b> по 1 чайной ложке без горки (3–5 г) 1–2 раза в день за 20 минут до еды, запивая теплой водой или добавляя в теплый напиток.\n"
    "• Отлично сочетается с профилактическим курсом и витамином С.\n\n"
    "🍵 <b>3. Чай Габба (Рубиновая / Топаз / Бриллиант):</b>\n"
    "• <b>Температура воды:</b> 85–90°C (дайте кипятку остыть 3–4 минуты).\n"
    "• <b>Пропорция:</b> 5–7 г заварки на чайник или гайвань (150–250 мл).\n"
    "• Выдерживает до 6–8 проливов, раскрывая медово-фруктовые ноты и мягкое состояние спокойного фокуса.\n\n"
    "☕️ <b>4. Чай Пуэр (Королевский / Ся-То):</b>\n"
    "• <b>Температура воды:</b> 95–98°C. Первую заварку (промывку) слейте через 5 секунд, чтобы разбудить чайный лист.\n"
    "• Пейте в первой половине дня для мощного заряда ровной энергии!\n\n"
    "🌿 <b>5. Таежный сбор трав:</b>\n"
    "• 1 столовую ложку сбора залить 250 мл горячей воды (85–90°C), настоять 20–30 минут под крышкой. Принимать по 1/3 стакана за 20 минут до еды.\n\n"
    "💚 <i>Соблюдайте умеренность, слушайте свой организм и пусть сила сибирской тайги идет вам во благо!</i>"
)

ORDER_TEXT = (
    "📦 <b>КАК ОФОРМИТЬ ЗАКАЗ</b>\n\n"
    "1️⃣ <b>Через витрину:</b> нажмите кнопку <b>«🛒 Открыть Магазин»</b> внизу, выберите нужную продукцию, укажите способ доставки (Курьер / Самовывоз) и подтвердите заказ.\n\n"
    "2️⃣ <b>Напрямую у менеджера:</b>\n"
    "👤 <b>Менеджер:</b> Матвей — @MBarukh\n"
    "📞 <b>Телефон:</b> <code>+7(996)-636-45-66</code>\n\n"
    "🚚 <b>Условия доставки:</b>\n"
    "• Доставка курьером / транспортной службой — <b>500 ₽</b>.\n"
    "• При заказе от <b>5 000 ₽</b> доставка осуществляется <b>БЕСПЛАТНО!</b>\n"
    "• Самовывоз в г. Томск.\n\n"
    "🎁 <i>Промокод <b>FOREST10</b> дает скидку 10% на любую продукцию!</i>"
)

PROMO_TEXT = (
    "🎁 <b>ВАША СКИДКА 10%</b>\n\n"
    "🎁 Промокод <b>FOREST10</b> дает скидку <b>10%</b> на любую продукцию!\n\n"
    "🔥 Код для копирования: <code>FOREST10</code>\n\n"
    "Активируйте его одной кнопкой внутри нашей витрины <b>«🛒 Открыть Магазин»</b> "
    "или назовите менеджеру @MBarukh при заказе!"
)

REVIEW_TOPIC_TEXT = (
    "🌲 <b>ОТЗЫВЫ И ВПЕЧАТЛЕНИЯ ГОСТЕЙ «FOREST FAIR»</b> 🌲\n\n"
    "Дорогие друзья, гости и ценители сибирской природы!\n\n"
    "В этой ветке вы можете открыто поделиться своими впечатлениями о продукции нашей таежной лавки:\n"
    "• О качестве сбора дикоросов, свежих лисичек и травяных сборов\n"
    "• Об эффекте и ощущениях от курсов Ежовика и целебных грибов\n"
    "• О вкусе и аромате премиальных сортов чая Габба и Пуэр\n\n"
    "💬 <i>Нам очень важно ваше честное мнение, а ваши отзывы помогают новым гостям определиться с выбором!</i>\n\n"
    "🎁 <b>За каждый оставленный отзыв мы дарим приятный таежный комплимент к вашему следующему заказу!</b> 🍵\n\n"
    "🛒 <a href='https://t.me/ForestFairTomsk_bot?start=shop'>Онлайн-витрина лавки</a>\n\n"
    "👤 <b>Заказы и связь с менеджером:</b> @MBarukh (Матвей, тел. +7(996)-636-45-66)"
)

BLOG_TOPICS = [
    "Удивительные дикоросы Сибири и Алтая: как таежные травы помогали сибирским охотникам сохранять выносливость",
    "Влияние утренней разминки, дыхательных практик и контрастного душа на нейропластичность и уровень энергии",
    "История чайной культуры: как ферментированные чаи изменили традиции общения и концентрации внимания на Востоке",
    "Циркадные ритмы и гигиена сна: почему вечерний цифровой детокс и травяной настой восстанавливают нервную систему",
    "Грибное царство в истории человечества: интересные этноботанические и научные факты о лесных грибах",
    "Как прогулки в хвойном лесу (фитонциды сосны и кедра) влияют на иммунитет и снижение уровня кортизола",
]

dp = Dispatcher()


def format_order_core_text(data: dict, order_id: str = "") -> str:
    items = data.get("items", [])
    promo = data.get("promo", "Нет")
    goods_total = data.get("goods_total", 0)
    delivery_method = data.get("delivery_method", "Курьер / Доставка")
    delivery_cost = data.get("delivery_cost", 0)
    address = data.get("address", "Не указан")
    phone = data.get("phone", "Не указан")
    payment_method = data.get("payment_method", "Переводом")
    comment = data.get("comment", "Нет")
    total = data.get("total", 0)

    header_title = (
        "🌲 <b>ЗАКАЗ #" + str(order_id) + " В «FOREST FAIR»</b> 🌲\n"
        if order_id
        else "🌲 <b>ЗАКАЗ В «FOREST FAIR»</b> 🌲\n"
    )
    core_lines = [header_title]
    core_lines.append("📦 <b>Состав корзины:</b>")

    for idx, item in enumerate(items, start=1):
        title = item.get("title", "Товар")
        grams = item.get("grams", 0)
        subtotal = item.get("subtotal", 0)
        w_label = (
            str(grams // 1000) + " кг"
            if (grams >= 1000 and grams % 1000 == 0)
            else str(grams) + " г"
        )
        core_lines.append(
            "• "
            + str(idx)
            + ". <b>"
            + str(title)
            + "</b> — "
            + w_label
            + " ("
            + str(subtotal)
            + " ₽)"
        )

    if delivery_method == "Самовывоз":
        deliv_line = "Самовывоз"
    else:
        deliv_str = "Бесплатно" if delivery_cost == 0 else str(delivery_cost) + " ₽"
        deliv_line = str(delivery_method) + " (" + deliv_str + ")"

    core_lines.append("\n🎁 <b>Промокод:</b> " + str(promo))
    core_lines.append("🛍 <b>Сумма товаров:</b> " + str(goods_total) + " ₽")
    core_lines.append("🚚 <b>Способ получения:</b> " + deliv_line)
    core_lines.append("📍 <b>Адрес:</b> " + str(address))
    core_lines.append("📞 <b>Телефон:</b> <code>" + str(phone) + "</code>")
    core_lines.append("💳 <b>Оплата:</b> " + str(payment_method))
    core_lines.append("💬 <b>Комментарий:</b> " + str(comment))
    core_lines.append("\n💰 <b>ИТОГО К ОПЛАТЕ:</b> <b>" + str(total) + " ₽</b>")

    return "\n".join(core_lines)


async def send_manager_alerts(bot: Bot, notification_text: str, reply_markup=None) -> bool:
    manager_id = get_saved_id(MANAGER_CHAT_ID_FILE)
    admin_id = get_saved_id(ADMIN_CHAT_ID_FILE)
    delivered = False

    if manager_id:
        try:
            await bot.send_message(
                chat_id=manager_id,
                text=notification_text,
                reply_markup=reply_markup,
            )
            delivered = True
        except Exception as e:
            logging.warning("Не удалось отправить менеджеру (%s): %s", manager_id, e)

    if admin_id and admin_id != manager_id:
        try:
            await bot.send_message(
                chat_id=admin_id,
                text=notification_text,
                reply_markup=reply_markup,
            )
            delivered = True
        except Exception as e:
            logging.warning("Не удалось отправить админу (%s): %s", admin_id, e)
    return delivered


async def send_photo_fast(message: Message, caption: str, reply_markup):
    global CACHED_LOGO_ID

    if CACHED_LOGO_ID:
        try:
            return await message.answer_photo(
                photo=CACHED_LOGO_ID,
                caption=caption,
                reply_markup=reply_markup,
            )
        except Exception:
            CACHED_LOGO_ID = None

    photo = get_logo_image()
    if photo:
        sent_msg = await message.answer_photo(
            photo=photo,
            caption=caption,
            reply_markup=reply_markup,
        )
        if sent_msg.photo:
            CACHED_LOGO_ID = sent_msg.photo[-1].file_id
        return sent_msg
    else:
        return await message.answer(
            text=caption,
            reply_markup=reply_markup,
            disable_web_page_preview=True,
        )


def split_telegram_text(text: str, max_length: int = 4000) -> list[str]:
    """Split long posts into Telegram-safe chunks, preferring paragraph boundaries."""
    remaining = text.strip()
    chunks = []
    while len(remaining) > max_length:
        cut = remaining.rfind("\n\n", 0, max_length + 1)
        if cut < max_length // 2:
            cut = remaining.rfind("\n", 0, max_length + 1)
        if cut < max_length // 2:
            cut = remaining.rfind(" ", 0, max_length + 1)
        if cut <= 0:
            cut = max_length
        chunk = remaining[:cut].strip()
        if not chunk:
            cut = max_length
            chunk = remaining[:cut]
        chunks.append(chunk)
        remaining = remaining[cut:].strip()
    if remaining:
        chunks.append(remaining)
    return chunks


async def publish_blog_to_telegram(bot: Bot, chat_id, text: str, img_path: str | None = None, *, stop_on_uncertain=False) -> bool:
    """Publish a post without letting a photo/caption failure suppress the text."""
    success = True
    caption_sent = False

    if img_path and os.path.exists(img_path):
        try:
            photo = FSInputFile(img_path)
            if len(text) <= 1024:
                await bot.send_photo(
                    chat_id=chat_id,
                    photo=photo,
                    caption=text,
                    reply_markup=get_blog_post_kb(),
                )
                caption_sent = True
            else:
                await bot.send_photo(chat_id=chat_id, photo=photo)
        except Exception as exc:
            success = False
            logging.warning("Не удалось отправить изображение блога в Telegram (%s).", type(exc).__name__)
            if stop_on_uncertain:
                return False

    if not caption_sent:
        chunks = split_telegram_text(text)
        for index, chunk in enumerate(chunks):
            try:
                await bot.send_message(
                    chat_id=chat_id,
                    text=chunk,
                    reply_markup=get_blog_post_kb() if index == len(chunks) - 1 else None,
                    disable_web_page_preview=True,
                )
            except Exception as exc:
                success = False
                logging.error(
                    "Не удалось отправить часть %s/%s поста в Telegram (%s).",
                    index + 1, len(chunks), type(exc).__name__,
                )
                if stop_on_uncertain:
                    return False

    if success:
        logging.info("Пост блога отправлен в Telegram.")
    else:
        logging.warning("Публикация поста в Telegram завершилась частично или с ошибкой.")
    return success


async def generate_blog_article() -> str:
    topic = random.choice(BLOG_TOPICS)
    unavailable = ", ".join(str(item.get("title") or sku) for sku, item in load_catalog().items() if item.get("available") is not True)
    prompt = (
        "Напиши увлекательный, познавательный и достоверный пост для блога нашего сообщества «Forest Fair — Лесная Ярмарка» (г. Томск) "
        "на тему: «" + topic + "».\n"
        "Требования:\n"
        "1. Заголовок и сам текст (3–4 емких абзаца, легко читаемых с телефона).\n"
        "2. Тон: теплый, научно-популярный, вдохновляющий на здоровый образ жизни и уважение к сибирской природе.\n"
        f"Не рекламируй отсутствующие товары ({unavailable}). Не обещай лечебного эффекта.\n"
        "3. Не используй символы звездочек ** (пиши чистым текстом с красивыми эмодзи 🌲🌿🍵).\n"
        "4. В конце текста С НОВОЙ СТРОКИ отдельным абзацем оформи витрину строго так:\n\n"
        f"🛒 <a href='{TG_SHOP_LINK}'>Онлайн-витрина «Forest Fair»</a>\n"
        "(не забудьте использовать промокод FOREST10 на скидку 10%!)."
    )
    contents = [{"role": "user", "parts": [{"text": prompt}]}]
    reply = await call_gemini_rest(contents, use_system=False)

    if reply:
        return "🌲 РУБРИКА «ЛЕСНОЙ БЛОГ FOREST FAIR» 🌲\n\n" + reply.strip()

    return (
        "🌲 РУБРИКА «ЛЕСНОЙ БЛОГ FOREST FAIR» 🌲\n\n"
        "🌿 Сибирская тайга хранит в себе уникальную природную силу. "
        "Бережный сбор трав и целебных дикоросов позволяет поддержать тонус и ясность ума.\n\n"
        f"🛒 <a href='{TG_SHOP_LINK}'>Онлайн-витрина «Forest Fair»</a>\n"
        "(не забудьте использовать промокод FOREST10 на скидку 10%!)."
    )


# =====================================================================
# ОБРАБОТЧИКИ TELEGRAM-БОТА
# =====================================================================
@dp.callback_query(F.data.startswith("st_"))
async def handle_status_change(callback: CallbackQuery, bot: Bot):
    parts = callback.data.split("_")
    if len(parts) < 3:
        await callback.answer("Ошибка данных")
        return

    order_id = parts[1]
    action = parts[2]

    status_map = {
        "pack": ("pack", "🔵 Оплачен / Бережно собирается в лавке"),
        "ship": ("ship", "🚚 Отправлен в доставку"),
        "done": ("done", "🟢 Выполнен / Получен клиентом"),
    }

    if action not in status_map:
        await callback.answer("Неизвестный статус")
        return

    orders = load_orders()
    if order_id not in orders:
        await callback.answer("Заказ #" + order_id + " не найден в базе", show_alert=True)
        return

    code, label = status_map[action]
    orders[order_id]["status_code"] = code
    orders[order_id]["status_text"] = label
    await save_orders_async(orders)

    tg_uid = orders[order_id].get("tg_user_id")
    if tg_uid:
        try:
            await bot.send_message(
                chat_id=tg_uid,
                text="📦 <b>Обновление статуса вашего заказа #"
                + str(order_id)
                + ":</b>\n"
                + label,
            )
        except Exception:
            pass

    await callback.answer("Статус заказа #" + order_id + " изменен: " + label, show_alert=True)


@dp.message(Command("track"))
async def cmd_set_track(message: Message, bot: Bot):
    await check_and_save_manager(message.from_user)
    parts = message.text.split(maxsplit=2)
    if len(parts) < 3:
        await message.answer(
            "Использование: <code>/track НОМЕР_ЗАКАЗА ТРЕК_НОМЕР</code>\nНапример: <code>/track 101 80085553535</code>"
        )
        return

    order_id = parts[1].replace("#", "").strip()
    track_num = parts[2].strip()

    orders = load_orders()
    if order_id not in orders:
        await message.answer("❌ Заказ #" + order_id + " не найден.")
        return

    orders[order_id]["track_number"] = track_num
    orders[order_id]["status_code"] = "ship"
    orders[order_id]["status_text"] = "🚚 Отправлен (Трек: " + track_num + ")"
    await save_orders_async(orders)

    tg_uid = orders[order_id].get("tg_user_id")
    if tg_uid:
        try:
            await bot.send_message(
                chat_id=tg_uid,
                text="🚚 <b>Ваш заказ #"
                + order_id
                + " отправлен!</b>\nТрек-номер для отслеживания: <code>"
                + track_num
                + "</code>",
            )
        except Exception:
            pass

    await message.answer(
        "✅ Трек-номер <code>"
        + track_num
        + "</code> успешно прикреплен к заказу #"
        + order_id
        + "!"
    )


@dp.message(Command("post", "posttg", "postvk", "postok", "posthelp"))
@dp.channel_post(Command("post", "posttg", "postvk", "postok", "posthelp"))
async def cmd_welcome(message: Message, bot: Bot):
    # Never bootstrap admin identity from a publication command. Anonymous
    # channel posts have no verifiable admin user and are deliberately denied.
    command = ((message.text or "").split(maxsplit=1) or [""])[0].split("@", 1)[0].lstrip("/").lower()
    await handle_welcome_command(message, bot, command,
                                 get_saved_id(ADMIN_CHAT_ID_FILE), VK_TOKEN)


@dp.message(Command("reset_index"))
async def cmd_reset_index(message: Message):
    await check_and_save_manager(message.from_user)
    try:
        with open(BLOG_INDEX_FILE, "w", encoding="utf-8") as f:
            f.write("0")
        await message.answer("🔄 Счетчик обложек блога успешно сброшен на 0 (начнется с первой картинки).")
    except Exception as e:
        await message.answer(f"❌ Ошибка сброса: {e}")

@dp.message(Command("catalog_post"))
@dp.channel_post(Command("catalog_post"))
async def cmd_catalog_post_for_group(message: Message):
    await check_and_save_manager(message.from_user)
    try:
        await message.delete()
    except Exception:
        pass
    await message.answer(text=CATALOG_TEXT, reply_markup=get_group_post_kb())


@dp.message(Command("review_post"))
@dp.channel_post(Command("review_post"))
async def cmd_post_review_header(message: Message, bot: Bot):
    await check_and_save_manager(message.from_user)
    try:
        await message.delete()
    except Exception:
        pass

    photo = get_review_banner_image()
    thread_id = message.message_thread_id if message.is_topic_message else None

    if photo:
        sent_msg = await bot.send_photo(
            chat_id=message.chat.id,
            message_thread_id=thread_id,
            photo=photo,
            caption=REVIEW_TOPIC_TEXT,
            reply_markup=get_review_topic_kb(),
        )
    else:
        sent_msg = await bot.send_message(
            chat_id=message.chat.id,
            message_thread_id=thread_id,
            text=REVIEW_TOPIC_TEXT,
            reply_markup=get_review_topic_kb(),
            disable_web_page_preview=True,
        )

    if sent_msg:
        try:
            await sent_msg.pin(disable_notification=False)
        except Exception as e:
            logging.warning("Не удалось закрепить отзыв: %s", e)
        # A local, best-effort record of purpose and ID; does not alter review
        # content, sending, original pin behavior, or any result to the user.
        try:
            await asyncio.to_thread(note_review_post, sent_msg)
        except Exception as exc:
            logging.warning("Не удалось сохранить ID отзыва (%s).", type(exc).__name__)


@dp.message(Command("blogok"))
async def cmd_blogok(message: Message):
    from manual_blogok import handle_command
    await handle_command(message, get_saved_id(ADMIN_CHAT_ID_FILE),
                         cover_supplier=lambda: get_tg_blog_image_by_index(get_blog_index()))


@dp.message(Command("blog"))
@dp.channel_post(Command("blog"))
async def cmd_publish_blog_now(message: Message, bot: Bot):
    await check_and_save_manager(message.from_user)
    try:
        await message.delete()
    except Exception:
        pass

    article = await generate_blog_article()
    current_idx = get_and_advance_blog_index()

    # Принудительно отделяем витрину переносом строки, если Gemini прилепил её к тексту
    article = re.sub(r'([^\n])\s*(🛒?\s*<a\s+[^>]*>)', r'\1\n\n\2', article)

    # Для Telegram гарантируем внутреннюю ссылку на бота
    tg_article = article.replace(WEBAPP_URL, TG_SHOP_LINK)

    # Для ВКонтакте подменяем ссылку на веб-витрину
    vk_article = article.replace(TG_SHOP_LINK, WEBAPP_URL)

    target_chat = (
        message.chat.id
        if message.chat.type != ChatType.PRIVATE
        else message.from_user.id
    )

    # 1. Telegram publication is isolated from VK publication.
    img_path = get_tg_blog_image_by_index(current_idx)
    try:
        await publish_blog_to_telegram(bot, target_chat, tg_article, img_path)
    except Exception as exc:
        logging.warning("Сбой отправки блога в Telegram (%s).", type(exc).__name__)

    # 2. Always attempt VK, even if Telegram delivery failed.
    try:
        async with aiohttp.ClientSession() as session:
            await publish_vk_wall_post(session, vk_article, current_idx=current_idx)
    except Exception as exc:
        logging.warning("Не удалось опубликовать пост блога в VK (%s).", type(exc).__name__)


    # OK is a separate destination; only the configured admin may request it manually.
    if message.from_user and message.from_user.id == get_saved_id(ADMIN_CHAT_ID_FILE):
        await deliver_ok_blog(vk_article, img_path)


@dp.message(CommandStart())
async def cmd_start(message: Message):
    await check_and_save_manager(message.from_user)
    if message.chat.type != ChatType.PRIVATE:
        try:
            await message.delete()
        except Exception:
            pass
        return

    CHAT_HISTORIES.pop(message.from_user.id, None)

    args = message.text.split(maxsplit=1)
    param = args[1] if len(args) > 1 else ""

    if param == "shop":
        shop_text = (
            "🌲 <b>Добро пожаловать в магазин «Forest Fair — Лесная Ярмарка»!</b> 🌲\n\n"
            "👇 <b>Нажмите кнопку «🛒 Открыть Магазин» под этим сообщением</b>, "
            "чтобы открыть интерактивную витрину с выбором веса, промокодом и доставкой!\n\n"
            "💬 А если нужна помощь с подбором — просто напишите свой вопрос прямо в этот чат.\n\n"
            "🔗 <b>Контакты:</b>\n"
            "• Менеджер: @MBarukh (Матвей)\n"
            "• 💻 Digital-архитектура: @DJonWeaK"
        )
        await send_photo_fast(message, shop_text, shop_webapp_kb)
        await message.answer("Дополнительные разделы доступны в меню ниже.", reply_markup=main_kb)
    elif param == "catalog":
        await message.answer(text=CATALOG_TEXT, reply_markup=main_kb)
    elif param == "promo":
        await send_photo_fast(message, PROMO_TEXT, main_kb)
    else:
        await send_photo_fast(message, WELCOME_TEXT, shop_webapp_kb)
        await message.answer("Дополнительные разделы доступны в меню ниже.", reply_markup=main_kb)


@dp.message(F.chat.type == ChatType.PRIVATE, F.text == "🛒 Открыть Магазин")
async def open_shop_from_reply_keyboard(message: Message):
    await message.answer(
        "Нажмите кнопку ниже, чтобы открыть интерактивную витрину Forest Fair.",
        reply_markup=shop_webapp_kb,
    )


@dp.message(F.web_app_data)
async def handle_webapp_order(message: Message):
    """Reject legacy sendData orders; all PWA orders must use authenticated HTTP API."""
    await message.answer(
        "Версия витрины устарела. Откройте магазин заново через кнопку «🛒 Открыть Магазин» "
        "и войдите в аккаунт Forest Fair перед оформлением заказа.",
        reply_markup=main_kb,
    )

@dp.message(F.chat.type == ChatType.PRIVATE, F.text == "🍄 Каталог и цены")
async def show_catalog(message: Message):
    await check_and_save_manager(message.from_user)
    await message.answer(text=CATALOG_TEXT, reply_markup=main_kb)


@dp.message(
    F.chat.type == ChatType.PRIVATE, F.text == "📖 Памятка по приему и завариванию"
)
async def show_guide(message: Message):
    await check_and_save_manager(message.from_user)
    await message.answer(text=GUIDE_TEXT, reply_markup=main_kb)


@dp.message(F.chat.type == ChatType.PRIVATE, F.text == "📦 Оформить заказ")
async def show_order_info(message: Message):
    await check_and_save_manager(message.from_user)
    await message.answer(text=ORDER_TEXT, reply_markup=main_kb)


@dp.message(F.chat.type == ChatType.PRIVATE, F.text == "🎁 Скидка / Промокод")
async def show_promo(message: Message):
    await check_and_save_manager(message.from_user)
    await message.answer(text=PROMO_TEXT, reply_markup=main_kb)


async def web_chat_command_enabled(message: Message, web_chat=None):
    return web_chat is not None


@dp.message(Command("webchat"), F.chat.type == ChatType.PRIVATE, web_chat_command_enabled)
async def web_chat_manager_command(message: Message, web_chat):
    await web_chat.telegram_command(message)


@dp.callback_query(F.data.startswith("wc:"), web_chat_command_enabled)
async def web_chat_manager_callback(callback: CallbackQuery, web_chat):
    await web_chat.telegram_callback(callback)


async def web_chat_reply_enabled(message: Message, web_chat=None):
    if web_chat is None or not message.reply_to_message or not message.from_user:
        return False
    return bool(await asyncio.to_thread(web_chat.store.reply_target, message.from_user.id, message.reply_to_message.message_id))


@dp.message(F.chat.type == ChatType.PRIVATE, F.text, web_chat_reply_enabled)
async def web_chat_manager_reply(message: Message, web_chat):
    await web_chat.telegram_reply(message)


@dp.message(F.chat.type == ChatType.PRIVATE, F.text)
async def consultant_handler(message: Message, bot: Bot):
    await check_and_save_manager(message.from_user)
    user_id = message.from_user.id
    user_query = message.text

    await bot.send_chat_action(chat_id=message.chat.id, action=ChatAction.TYPING)

    reply = await consult(CHAT_HISTORIES, user_id, user_query)
    if reply and await send_telegram_consultant_reply(message, reply):
        return

    logging.error("Ошибка при обращении к Gemini API.")
    await message.answer(
        "🌿 Сейчас все консультанты немного заняты.\n\n"
        "Вы можете открыть интерактивную витрину по кнопке <b>«🛒 Открыть Магазин»</b> "
        "или написать напрямую менеджеру Матвею: @MBarukh (тел. +7(996)-636-45-66).",
        reply_markup=main_kb,
    )


async def send_telegram_consultant_reply(message, reply):
    telegram_html, plain_text = format_reply(reply)
    if not plain_text:
        return False
    # The plain version includes every link target and conservatively bounds the
    # visible length. Long replies use plain-text chunks with automatic URL links.
    if len(plain_text.encode("utf-16-le")) // 2 <= 4000:
        try:
            await message.answer(text=telegram_html, parse_mode=ParseMode.HTML, reply_markup=main_kb)
            return True
        except TelegramBadRequest:
            logging.warning("Telegram отклонил формат ответа консультанта; отправляю обычный текст.")
    for chunk in split_telegram_text(plain_text, max_length=2000):
        await message.answer(text=chunk, parse_mode=None, reply_markup=main_kb)
    return True


# =====================================================================
# ВЕБ-ПРИЕМНИК ЗАКАЗОВ (HTTPS)
# =====================================================================
CORS_ALLOWED_ORIGINS = frozenset({
    "https://forest-fair.ru",
    "https://www.forest-fair.ru",
    "https://mikefletcher-byte.github.io",
})
CORS_BASE_HEADERS = {
    "Access-Control-Allow-Methods": "POST, GET, OPTIONS",
    "Access-Control-Allow-Headers": "Content-Type, Authorization, X-CSRF-Token",
    "Vary": "Origin",
}


def cors_headers(request: web.Request) -> dict:
    """Return CORS headers only for the storefront's trusted origins."""
    headers = dict(CORS_BASE_HEADERS)
    origin = request.headers.get("Origin", "")
    if origin in CORS_ALLOWED_ORIGINS:
        headers["Access-Control-Allow-Origin"] = origin
        headers["Access-Control-Allow-Credentials"] = "true"
    return headers


async def handle_telegram_auth(request: web.Request):
    """Authenticate a Telegram WebApp using Telegram-signed initData."""
    if not TELEGRAM_TOKEN:
        return web.json_response(
            {"ok": False, "error": "telegram_auth_unavailable"},
            status=503,
            headers={**cors_headers(request), "Cache-Control": "no-store"},
        )
    try:
        if request.content_length is not None and request.content_length > 16_384:
            raise TelegramInitDataError("initData is too large")
        payload = await request.json()
        if not isinstance(payload, dict):
            raise TelegramInitDataError("invalid request body")
        init_data = payload.get("initData")
        verified_user = verify_telegram_init_data(init_data, TELEGRAM_TOKEN)
        telegram_id = int(verified_user["id"])
        auth_store: AuthStore = request.app["auth_store"]
        user_id, created = auth_store.get_or_create_user_for_identity(
            "telegram", telegram_id
        )
        first_name = verified_user.get("first_name")
        last_name = verified_user.get("last_name")
        name_parts = [p for p in (first_name, last_name) if p]
        display_name = " ".join(name_parts) if name_parts else verified_user.get("username")
        photo_url = verified_user.get("photo_url")
        profile = auth_store.save_user_profile(user_id, display_name=display_name, avatar_url=photo_url)
        user_agent = request.headers.get("User-Agent", "")[:200] or None
        session_id, session_token, expires_at = auth_store.create_session(
            user_id, device_label=user_agent
        )
        active_session = auth_store.get_session(session_token)
        csrf_token = generate_csrf_token(active_session.get("token_hash", "")) if active_session else ""
        resp = web.json_response(
            {
                "ok": True,
                "token": session_token,
                "expires_at": expires_at,
                "user": profile,
                "account_created": created,
                "session_id": session_id,
                "csrf_token": csrf_token,
            },
            headers={**cors_headers(request), "Cache-Control": "no-store"},
        )
        set_session_cookie(resp, session_token, expires_at - int(time.time()))
        return resp
    except TelegramInitDataError as exc:
        logging.warning("Telegram initData verification failed: %s", exc)
        return web.json_response(
            {"ok": False, "error": "telegram_auth_failed"},
            status=401,
            headers={**cors_headers(request), "Cache-Control": "no-store"},
        )
    except InactiveUser:
        return web.json_response(
            {"ok": False, "error": "account_unavailable"},
            status=403,
            headers={**cors_headers(request), "Cache-Control": "no-store"},
        )
    except (json.JSONDecodeError, UnicodeDecodeError):
        return web.json_response(
            {"ok": False, "error": "invalid_request"},
            status=400,
            headers={**cors_headers(request), "Cache-Control": "no-store"},
        )
    except Exception:
        logging.exception("Ошибка Telegram-аутентификации")
        return web.json_response(
            {"ok": False, "error": "authentication_unavailable"},
            status=500,
            headers={**cors_headers(request), "Cache-Control": "no-store"},
        )


async def handle_auth_me(request: web.Request):
    """Return the account associated with the presented active session."""
    auth_store: AuthStore = request.app["auth_store"]
    session, _auth_method = get_authenticated_session(request, auth_store)
    if not session:
        return web.json_response(
            {"ok": False, "error": "unauthorized"},
            status=401,
            headers={**cors_headers(request), "Cache-Control": "no-store"},
        )
    profile = auth_store.get_user_profile(int(session["user_id"]))
    csrf_token = generate_csrf_token(session.get("token_hash", ""))
    return web.json_response(
        {
            "ok": True,
            "user": profile,
            "csrf_token": csrf_token,
            "session": {
                "id": session["session_id"],
                "created_at": session["created_at"],
                "expires_at": session["expires_at"],
                "device_label": session["device_label"],
            },
        },
        headers={**cors_headers(request), "Cache-Control": "no-store"},
    )


async def handle_auth_logout(request: web.Request):
    """Revoke the current session and clear session cookie."""
    auth_store: AuthStore = request.app["auth_store"]
    session, auth_method = get_authenticated_session(request, auth_store)
    if not session:
        return web.json_response(
            {"ok": False, "error": "unauthorized"},
            status=401,
            headers={**cors_headers(request), "Cache-Control": "no-store"},
        )
    if auth_method == "cookie":
        if not validate_csrf_token(request, session):
            return web.json_response(
                {"ok": False, "error": "csrf_detected"},
                status=403,
                headers={**cors_headers(request), "Cache-Control": "no-store"},
            )
    revoked = auth_store.revoke_session(
        int(session["user_id"]), int(session["session_id"])
    )
    resp = web.json_response(
        {"ok": bool(revoked)},
        headers={**cors_headers(request), "Cache-Control": "no-store"},
    )
    delete_session_cookie(resp)
    return resp


async def handle_options(request: web.Request):
    return web.Response(status=200, headers=cors_headers(request))


async def handle_cart(request: web.Request):
    cors = cors_headers(request)
    try:
        user_id = session_user(request)
        data = await json_object(request) if request.method == "POST" else {}
        skipped = []
        async with FILE_LOCK:
            with open_cart(request.app["auth_store"], user_id, request.app["order_catalog"],
                           load_orders()) as cart:
                if request.path.endswith("/merge"):
                    skipped = cart.merge(data)
                elif request.method == "POST":
                    cart.update(data)
                result = cart.view()
        return response({"ok": True, "cart": result, "skipped": skipped}, cors)
    except CartError as exc:
        return response(exc.payload, cors, exc.status)
    except Exception:
        logging.exception("Ошибка доступа к корзине")
        return response({"ok": False, "error": "cart_unavailable"}, cors, 500)


async def handle_external_order(request: web.Request):
    cors = cors_headers(request)
    try:
        user_id = session_user(request)
        data = await json_object(request)
        revision = data.get("revision")
        if type(revision) is not int or revision < 0:
            raise CartError("checkout_refresh_required", 409)
        order_data = None
        async with FILE_LOCK:
            orders = load_orders()
            with open_cart(request.app["auth_store"], user_id, request.app["order_catalog"],
                           orders) as cart:
                saved_order = find_checkout(orders, user_id, revision)
                if saved_order is None:
                    order_data = cart.order_data(data)
                    saved_order = create_saved_order(orders, order_data, user_id, revision)
                    cart.save({})
                result = cart.view()

        if order_data is not None:
            order_id = saved_order["order_id"]
            customer_name = order_data["customer_name"]
            # The existing formatter targets Telegram HTML.
            safe_data = {key: escape(value) if isinstance(value, str) else value
                         for key, value in order_data.items()}
            safe_data["items"] = [{**item, "title": escape(item["title"])}
                                  for item in order_data["items"]]
            manager_notification = (
                f"🌐 <b>НОВЫЙ ЗАКАЗ #{order_id} ИЗ ПРИЛОЖЕНИЯ!</b> 🔥\n\n"
                f"👤 <b>Имя покупателя:</b> {escape(customer_name)}\n"
                f"📲 <b>Источник:</b> {safe_data['source']}\n"
                f"💡 <i>Добавить трек-номер:</i> <code>/track {order_id} ТРЕК</code>\n"
                "➖➖➖➖➖➖➖➖➖➖➖➖\n" + format_order_core_text(safe_data, order_id)
            )
            try:
                kb = get_manager_order_kb(order_id, tg_user_id=None, full_name=customer_name)
                await send_manager_alerts(request.app["bot"], manager_notification, kb)
            except Exception:
                logging.exception("Ошибка уведомления о заказе %s", order_id)
        return response({"ok": True, "order": saved_order, "cart": result}, cors)
    except CartError as exc:
        return response(exc.payload, cors, exc.status)
    except Exception:
        logging.exception("Ошибка приема авторизованного заказа")
        return response({"ok": False, "error": "order_unavailable"}, cors, 500)


async def handle_get_orders(request: web.Request):
    auth_store: AuthStore = request.app["auth_store"]
    session, _auth_method = get_authenticated_session(request, auth_store)
    if not session:
        return web.json_response(
            {"ok": False, "error": "unauthorized"},
            status=401,
            headers={**cors_headers(request), "Cache-Control": "no-store"},
        )

    try:
        orders = load_orders()
        result = list_orders_for_user(orders, int(session["user_id"]))
        return web.json_response(
            {"ok": True, "orders": result},
            headers={**cors_headers(request), "Cache-Control": "no-store"},
        )
    except Exception:
        logging.exception("Ошибка получения заказов аккаунта")
        return web.json_response(
            {"ok": False, "error": "orders_unavailable"},
            status=500,
            headers={**cors_headers(request), "Cache-Control": "no-store"},
        )


async def start_http_api(bot: Bot):
    order_catalog = load_catalog()
    auth_store = AuthStore(AUTH_DB_FILE)
    auth_store.initialize()
    app = web.Application(client_max_size=16_384)
    oidc_http_session = aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(total=12, connect=5)
    )
    vk_http_session = aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(total=12, connect=5)
    )
    app["bot"] = bot
    app["auth_store"] = auth_store
    app["order_catalog"] = order_catalog
    try:
        app["email_code_service"] = (
            EmailCodeService(
                AUTH_DB_FILE,
                EMAIL_OTP_PEPPER,
                code_ttl_seconds=600,
                resend_cooldown_seconds=60,
                max_attempts=5,
            )
            if EMAIL_OTP_PEPPER
            else None
        )
    except ValueError:
        logging.error("Email OTP pepper configuration is invalid")
        app["email_code_service"] = None
    app["vk_id_app_id"] = VK_ID_APP_ID
    app["vk_redirect_uri"] = VK_ID_REDIRECT_URI
    app["yandex_login_enabled"] = os.environ.get("YANDEX_LOGIN_ENABLED") == "1"
    app["yandex_login_until"] = os.environ.get("YANDEX_LOGIN_CANARY_UNTIL", "")
    app["yandex_client_id"] = os.environ.get("YANDEX_CLIENT_ID", "")
    app["yandex_client_secret"] = os.environ.get("YANDEX_CLIENT_SECRET", "")
    app["yandex_redirect_uri"] = os.environ.get("YANDEX_REDIRECT_URI", YANDEX_REDIRECT_URI)
    app["yandex_http_session"] = vk_http_session
    app["vk_http_session"] = vk_http_session
    app["cors_headers"] = cors_headers
    app["telegram_oidc_http"] = oidc_http_session
    app["telegram_oidc"] = TelegramOIDCClient(
        client_id=TELEGRAM_OIDC_CLIENT_ID,
        client_secret=TELEGRAM_OIDC_CLIENT_SECRET,
        redirect_uri=TELEGRAM_OIDC_REDIRECT_URI,
        frontend_url=TELEGRAM_OIDC_FRONTEND_URL,
        session=oidc_http_session,
    )

    async def close_oidc_http_session(_app):
        await oidc_http_session.close()

    app.on_cleanup.append(close_oidc_http_session)

    async def close_vk_http_session(_app):
        await vk_http_session.close()

    app.on_cleanup.append(close_vk_http_session)
    app.router.add_get("/api/auth/vk/start", handle_vk_auth_start)
    app.router.add_get("/api/auth/yandex/status", handle_yandex_status)
    app.router.add_get("/api/auth/yandex/start", handle_yandex_start)
    app.router.add_post("/api/auth/yandex/link", handle_yandex_link)
    app.router.add_route("OPTIONS", "/api/auth/yandex/link", handle_options)
    app.router.add_get("/api/auth/yandex/callback", handle_yandex_callback)
    app.router.add_post("/api/auth/yandex/exchange", handle_yandex_exchange)
    app.router.add_route("OPTIONS", "/api/auth/yandex/exchange", handle_options)
    app.router.add_get("/api/auth/vk/callback", handle_vk_auth_callback)
    app.router.add_route("OPTIONS", "/api/auth/telegram", handle_options)
    app.router.add_post("/api/auth/telegram", handle_telegram_auth)
    register_email_auth_routes(app)
    app.router.add_get("/api/auth/telegram/oidc/start", handle_telegram_oidc_start)
    app.router.add_get("/api/auth/telegram/oidc/callback", handle_telegram_oidc_callback)
    app.router.add_route("OPTIONS", "/api/auth/telegram/oidc/exchange", handle_options)
    app.router.add_post("/api/auth/telegram/oidc/exchange", handle_telegram_oidc_exchange)
    app.router.add_route("OPTIONS", "/api/auth/me", handle_options)
    app.router.add_get("/api/auth/me", handle_auth_me)
    app.router.add_route("OPTIONS", "/api/auth/logout", handle_options)
    app.router.add_post("/api/auth/logout", handle_auth_logout)
    for path in ("/api/cart", "/api/cart/merge"):
        app.router.add_route("OPTIONS", path, handle_options)
        app.router.add_post(path, handle_cart)
    app.router.add_get("/api/cart", handle_cart)
    app.router.add_route("OPTIONS", "/api/order", handle_options)
    app.router.add_post("/api/order", handle_external_order)
    app.router.add_route("OPTIONS", "/api/orders", handle_options)
    app.router.add_get("/api/orders", handle_get_orders)
    app["web_chat"] = register_web_chat(
        app, os.environ, auth_store, order_catalog, consult, bot,
        lambda: get_saved_id(MANAGER_CHAT_ID_FILE),
    )
    runner = web.AppRunner(app, access_log_class=QuerylessAccessLogger)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 8080)
    try:
        await site.start()
    except BaseException:
        await runner.cleanup()
        raise
    logging.info("HTTP API запущен на 127.0.0.1:8080")
    return runner


async def customer_reminders_scheduler(bot: Bot):
    DAY_SECONDS = 86400
    while True:
        await asyncio.sleep(3600)
        reminders = load_reminders()
        if not reminders:
            continue

        now_ts = time.time()
        changed = False

        for item in reminders:
            user_id = item.get("user_id")
            order_ts = item.get("order_ts", now_ts)
            elapsed_days = (now_ts - order_ts) / DAY_SECONDS

            if elapsed_days >= 8 and not item.get("review_sent"):
                review_text = (
                    "🌲 <b>Добрый день от таежной лавки «Forest Fair»!</b> 🌲\n\n"
                    "Прошла неделя с момента вашего заказа. Будем очень признательны, если вы поделитесь впечатлениями!\n\n"
                    "🎁 <b>Напишите пару строк о ваших ощущениях в нашей теме «Отзывы» в группе "
                    "<a href='https://t.me/ForestFair70/290'>Forest Fair — Лесная Ярмарка</a> и получите бонус "
                    "в виде премиального чая при повторном заказе!</b> 🍵"
                )
                review_kb = InlineKeyboardMarkup(
                    inline_keyboard=[
                        [
                            InlineKeyboardButton(
                                text="✍️ Оставить отзыв (+ чай в подарок)",
                                url="https://t.me/ForestFair70/290",
                            )
                        ]
                    ]
                )
                try:
                    await bot.send_message(
                        chat_id=user_id,
                        text=review_text,
                        reply_markup=review_kb,
                        disable_web_page_preview=True,
                    )
                except Exception as e:
                    logging.warning("Не удалось отправить отзыв клиенту %s: %s", user_id, e)
                item["review_sent"] = True
                changed = True

            if elapsed_days >= 25 and not item.get("reactivate_sent"):
                reactivate_text = (
                    "🌲 <b>Добрый день! Прошло почти 4 недели с вашего заказа в Forest Fair.</b>\n\n"
                    "Как ваши впечатления от таежных даров? Если ваши запасы подходят к концу, "
                    "желаете ли вы повторить заказ, или подобрать что-то новое?\n\n"
                    "🎁 <b>Также для вас действует бонус постоянного гостя на повторный заказ!</b>\n"
                    "Нажмите кнопку <b>«🛒 Открыть Магазин»</b> внизу или напишите нам прямо в этот чат!"
                )
                try:
                    await bot.send_message(
                        chat_id=user_id, text=reactivate_text, reply_markup=main_kb
                    )
                except Exception as e:
                    logging.warning("Не удалось отправить напоминание %s: %s", user_id, e)
                item["reactivate_sent"] = True
                changed = True

        if changed:
            await save_reminders_async(reminders)


async def deliver_ok_blog(article, img_path, *, scheduled=False):
    try:
        # TG/VK already attempted. A slow OK API cannot block other platforms.
        publisher = publish_scheduled_ok_blog if scheduled else publish_ok_blog
        return await asyncio.wait_for(publisher(article, img_path), timeout=60)
    except Exception as exc:
        logging.warning("OK blog delivery failed (%s).", type(exc).__name__)


def blog_next_run(now, db_path, *, initial_seed=None):
    """Persist the three-day Tomsk cadence; skip missed slots rather than backfill."""
    import sqlite3
    from contextlib import closing
    with closing(sqlite3.connect(db_path, timeout=5)) as conn, conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=FULL")
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("CREATE TABLE IF NOT EXISTS schedule (id INTEGER PRIMARY KEY CHECK(id=1), next_run TEXT NOT NULL)")
        row = conn.execute("SELECT next_run FROM schedule WHERE id=1").fetchone()
        if row:
            next_run = datetime.fromisoformat(row[0])
        elif initial_seed:
            next_run = datetime.fromisoformat(initial_seed)
            if (next_run.utcoffset() != timedelta(hours=7) or
                    (next_run.hour, next_run.minute, next_run.second, next_run.microsecond) != (12, 0, 0, 0)):
                raise ValueError("Invalid Tomsk migration seed")
        else:
            next_run = now.replace(hour=12, minute=0, second=0, microsecond=0)
            if next_run <= now:
                next_run += timedelta(days=1)
        while next_run < now - timedelta(minutes=5):
            next_run += timedelta(days=3)
        conn.execute("INSERT OR REPLACE INTO schedule VALUES (1,?)", (next_run.isoformat(),))
        return next_run


def _blog_cycle_table(db):
    db.execute("""CREATE TABLE IF NOT EXISTS scheduled_cycles (
        slot TEXT PRIMARY KEY, payload TEXT NOT NULL, payload_hash TEXT NOT NULL)""")


def _blog_plan(ledger, slot):
    from contextlib import closing
    with closing(ledger.connect()) as db, db:
        _blog_cycle_table(db)
        row = db.execute("SELECT payload,payload_hash FROM scheduled_cycles WHERE slot=?", (slot,)).fetchone()
        if row:
            data = json.loads(row[0])
            if blog_digest(data) != row[1] or data.get("slot") != slot or data.get("version") != 1:
                raise ValueError("Corrupt scheduled blog plan")
            return data
        return None


def _save_blog_plan(ledger, plan):
    from contextlib import closing
    with closing(ledger.connect()) as db, db:
        _blog_cycle_table(db)
        db.execute("INSERT INTO scheduled_cycles VALUES (?,?,?)",
                   (plan["slot"], json.dumps(plan, ensure_ascii=False), blog_digest(plan)))


def _latest_blog_resume(ledger, now):
    """Only resume the latest unfinished plan, before its next scheduled slot."""
    from contextlib import closing
    with closing(ledger.connect()) as db, db:
        _blog_cycle_table(db)
        row=db.execute("SELECT slot FROM scheduled_cycles ORDER BY slot DESC LIMIT 1").fetchone()
    if not row:
        return None
    slot=row[0]
    due=datetime.fromisoformat(slot)
    if due <= now < due + timedelta(days=3) and ledger.pending("scheduled-blog:"+slot)==("pending",):
        return slot
    return None


def _blog_image_hash(path):
    import hashlib
    if not path:
        return None
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


async def scheduled_blog_cycle(bot, slot, ledger):
    # Reserve generation before the costly request. If interrupted before
    # a plan is committed, fail closed: no regenerated article is sent.
    key = "scheduled-blog:" + slot
    if ledger.pending(key) == ("done",):
        return "duplicate_or_pending"
    plan = _blog_plan(ledger, slot)
    if plan is None:
        if not ledger.reserve(key):
            return "duplicate_or_pending"
        article = await generate_blog_article()
        current_idx = get_and_advance_blog_index()
        article = re.sub(r'([^\n])\s*(🛒?\s*<a\s+[^>]*>)', r'\1\n\n\2', article)
        img_path = get_tg_blog_image_by_index(current_idx)
        plan = {"version":1,"slot":slot,"article":article,
                "tg":article.replace(WEBAPP_URL,TG_SHOP_LINK),
                "vk":article.replace(TG_SHOP_LINK,WEBAPP_URL),
                "index":current_idx,"image":img_path,"image_hash":_blog_image_hash(img_path),
                "tg_target":GROUP_USERNAME,"vk_target":str(VK_GROUP_ID),
                "ok_target":os.environ.get("OK_PUBLISHER_GROUP_ID",""),
                "ok_mode":os.environ.get("OK_PUBLISHER_MODE","off"),
                "ok_auto":os.environ.get("OK_PUBLISHER_AUTO_BLOG","0")}
        _save_blog_plan(ledger, plan)
    if ledger.pending(key) != ("pending",):
        return "duplicate_or_pending"
    article, current_idx, img_path = plan["article"],plan["index"],plan["image"]
    tg_article, vk_article = plan["tg"],plan["vk"]
    results = {}
    async def attempt(platform, operation):
        op = key + ":" + platform
        # A committed reservation means the request *could* have reached
        # the provider, even when the process crashed before receiving a reply.
        if not ledger.reserve(op):
            return "duplicate_or_pending"
        targets = {"tg":GROUP_USERNAME,"vk":str(VK_GROUP_ID),"ok":os.environ.get("OK_PUBLISHER_GROUP_ID","")}
        if plan[platform+"_target"] != targets[platform]:
            ledger.finish(op,"target_changed")
            return "target_changed"
        if platform == "ok" and (plan.get("ok_mode") != os.environ.get("OK_PUBLISHER_MODE","off") or
                                  plan.get("ok_auto") != os.environ.get("OK_PUBLISHER_AUTO_BLOG","0")):
            ledger.finish(op,"policy_changed")
            return "policy_changed"
        if platform in {"tg","ok"}:
            try:
                unchanged = _blog_image_hash(img_path) == plan["image_hash"]
            except OSError:
                unchanged = False
            if not unchanged:
                ledger.finish(op,"image_changed")
                return "image_changed"
        content_key = "scheduled-blog-content:" + platform + ":" + blog_digest(" ".join(article.split()))
        if platform != "ok" and not ledger.reserve(content_key):
            ledger.finish(op, "duplicate_or_pending")
            return "duplicate_or_pending"
        try:
            result = await operation()
            if result is True or (isinstance(result, str) and result in {"published", "off", "review_required", "skipped", "duplicate_or_pending"}):
                ledger.finish(op, str(result))
                if platform != "ok": ledger.finish(content_key, str(result))
            return result
        except Exception as exc:
            logging.warning("Scheduled blog %s failed (%s)", platform, type(exc).__name__)
            return "failed"
    async def vk_send():
        async with aiohttp.ClientSession() as session:
            return await publish_vk_wall_post(session, vk_article, current_idx=current_idx)
    results["tg"] = await attempt("tg", lambda: publish_blog_to_telegram(bot, GROUP_USERNAME, tg_article, img_path, stop_on_uncertain=True))
    results["vk"] = await attempt("vk", vk_send)
    results["ok"] = await attempt("ok", lambda: deliver_ok_blog(vk_article, img_path, scheduled=True))
    ledger.finish(key, "attempted")
    logging.info("Scheduled blog results: %s", results)
    return results


async def auto_blog_scheduler(bot: Bot):
    tomsk_tz = ZoneInfo("Asia/Tomsk")
    db_path = os.environ.get("BLOG_SCHEDULE_DB", os.path.join(BASE_DIR, "blog_schedule.sqlite3"))
    ledger = BlogLedger(db_path)
    now = datetime.now(tomsk_tz)
    try:
        next_run = blog_next_run(now, db_path, initial_seed=os.environ.get("BLOG_SCHEDULE_FIRST_RUN"))
        interrupted = _latest_blog_resume(ledger, now)
    except Exception as exc:
        logging.error("Blog scheduler unavailable (%s)", type(exc).__name__)
        return
    if interrupted:
        try:
            await scheduled_blog_cycle(bot, interrupted, ledger)
        except Exception as exc:
            logging.warning("Interrupted blog cycle blocked (%s)", type(exc).__name__)
    while True:
        delay = (next_run - datetime.now(tomsk_tz)).total_seconds()
        if delay > 0:
            await asyncio.sleep(delay)
        try:
            await scheduled_blog_cycle(bot, next_run.isoformat(), ledger)
        except Exception as exc:
            logging.warning("Scheduled blog cycle failed (%s)", type(exc).__name__)
        # A cancellation leaves the old slot durable; restart resumes only
        # unclaimed platforms. Otherwise advance the persisted cadence.
        try:
            next_run = blog_next_run(max(datetime.now(tomsk_tz), next_run + timedelta(minutes=6)), db_path)
        except Exception as exc:
            logging.error("Blog scheduler unavailable (%s)", type(exc).__name__)
            return
        logging.info("Next scheduled blog: %s (Asia/Tomsk)", next_run.isoformat())


async def vk_long_poll_listener(bot: Bot):
    if not VK_TOKEN:
        logging.warning("VK_TOKEN не найден. VK Long Poll отключен.")
        return

    logging.info("Запуск слушателя ВКонтакте Long Poll для группы ID: %s", VK_GROUP_ID)
    async with aiohttp.ClientSession() as session:
        while True:
            try:
                server_data = await vk_call_api(
                    session, "groups.getLongPollServer", {"group_id": str(VK_GROUP_ID)}
                )
                resp = server_data.get("response")
                if not resp:
                    logging.warning("Не удалось получить Long Poll сервер ВК. Повтор через 10 сек...")
                    await asyncio.sleep(10)
                    continue

                server = resp.get("server")
                key = resp.get("key")
                ts = resp.get("ts")

                while True:
                    lp_url = server + "?act=a_check&key=" + key + "&ts=" + str(ts) + "&wait=25"
                    try:
                        async with session.get(lp_url, timeout=35) as lp_resp:
                            lp_data = await lp_resp.json()
                    except Exception as e:
                        logging.warning("Таймаут Long Poll ВК: %s", e)
                        await asyncio.sleep(2)
                        break

                    if "failed" in lp_data:
                        failed = lp_data["failed"]
                        if failed == 1:
                            ts = lp_data.get("ts", ts)
                        elif failed in (2, 3):
                            break
                        continue

                    ts = lp_data.get("ts", ts)
                    updates = lp_data.get("updates", [])

                    for upd in updates:
                        upd_type = upd.get("type")
                        if upd_type == "message_new":
                            msg_obj = upd.get("object", {}).get("message", {})
                            from_id = msg_obj.get("from_id")
                            peer_id = msg_obj.get("peer_id")
                            user_text = msg_obj.get("text", "").strip()

                            if not user_text or not isinstance(from_id, int) or from_id <= 0 or msg_obj.get("out"):
                                continue

                            logging.info("Входящее сообщение ВК от %s: %s", from_id, user_text)

                            reply = await consult(VK_CHAT_HISTORIES, (peer_id, from_id), user_text)
                            vk_text = format_reply(reply)[1] if reply else ""
                            if not vk_text:
                                vk_text = (
                                    "Здравствуйте! Рад помочь вам. Подробный каталог с расчетом веса доступен в нашей витрине: "
                                    f"{WEBAPP_URL}\n"
                                    "Или напишите менеджеру Матвею: +7(996)-636-45-66 (Telegram: @MBarukh)"
                                )
                            send_params = {
                                "peer_id": str(peer_id),
                                "random_id": str(random.randint(1, 2147483647)),
                                "message": vk_text,
                            }
                            await vk_call_api(session, "messages.send", send_params)

                            vk_alert_text = (
                                "💬 <b>НОВОЕ ОБРАЩЕНИЕ ВКОНТАКТЕ!</b> 🌲\n\n"
                                "👤 <b>Клиент:</b> <a href='https://vk.com/id"
                                + str(from_id)
                                + "'>vk.com/id"
                                + str(from_id)
                                + "</a>\n"
                                "❓ <b>Вопрос:</b> "
                                + escape(user_text[:1000])
                                + "\n\n"
                                "🤖 <b>Ответ консультанта:</b>\n"
                                + escape(vk_text[:350])
                                + "..."
                            )
                            await send_manager_alerts(bot, vk_alert_text)

            except Exception as e:
                logging.error("Сбой Long Poll ВК: %s", e)
                await asyncio.sleep(5)


async def main():
    bot = Bot(
        token=TELEGRAM_TOKEN,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    tasks = []
    runner = None
    try:
        await update_models_pool()
        runner = await start_http_api(bot)
        await bot.delete_webhook(drop_pending_updates=True)
        me = await bot.get_me()
        logging.info("Telegram-бот @%s успешно запущен!", me.username)

        tasks = [
            asyncio.create_task(customer_reminders_scheduler(bot)),
            asyncio.create_task(auto_blog_scheduler(bot)),
            asyncio.create_task(vk_long_poll_listener(bot)),
        ]
        ok_config = OKConfig.from_env(os.environ)
        if ok_config is not None:
            async def notify_ok_manager(user_id, product_name):
                topic = f" по позиции «{escape(product_name)}»" if product_name else " (общий вопрос)"
                return await send_manager_alerts(
                    bot, f"Обращение в Одноклассниках{topic}.\n"
                    f"Покупатель: https://ok.ru/profile/{user_id}\n"
                    f"Ответьте в сообщениях группы https://ok.ru/group/{ok_config.group_id}",
                )

            tasks.append(asyncio.create_task(run_ok_bot(
                ok_config, runner.app["order_catalog"], os.path.join(BASE_DIR, "ok_bot.sqlite3"),
                consult, notify_ok_manager,
            ), name="ok-long-poll"))

        web_chat = runner.app.get("web_chat")
        if web_chat is not None:
            await dp.start_polling(bot, close_bot_session=False, web_chat=web_chat)
        else:
            await dp.start_polling(bot, close_bot_session=False)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        try:
            if runner is not None:
                await runner.cleanup()
        finally:
            await bot.session.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logging.info("Бот остановлен пользователем.")
