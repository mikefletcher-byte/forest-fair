"""Shared Forest Fair prompt and verified facts for consultation channels."""

import re
import unicodedata
from dataclasses import dataclass

from consultant_format import STOREFRONT_URL


@dataclass(frozen=True)
class ProductProfile:
    title: str
    aliases: str
    description: str
    taste: str = ""
    brewing: str = ""


# Use the product-card descriptions in index.htm and the tea section of the
# shop's brewing guide. Keep only the factual, culinary and sensory details.
GABA_BREWING = "Для заваривания возьмите 5–7 г на чайник или гайвань объёмом 150–250 мл и воду 85–90 °C. Чай можно заваривать несколькими проливами."
PUER_BREWING = "Для заваривания возьмите воду 95–98 °C. Первый короткий пролив можно слить примерно через 5 секунд, затем заваривайте чай проливами до желаемой крепости."

PRODUCT_PROFILES = {
    "gaba_diamond": ProductProfile(
        "Габба Бриллиант", r"бриллиант(?:а|у|ом|е)?", "ферментированный чай Габба",
        "Отдельные вкусовые ноты для этого сорта в карточке не указаны.", brewing=GABA_BREWING,
    ),
    "gaba_topaz": ProductProfile(
        "Габба Топаз", r"топаз(?:а|у|ом|е)?", "чай Габба с мягким золотистым настоем",
        "У настоя цветочно-карамельный аромат.", GABA_BREWING,
    ),
    "gaba_tea": ProductProfile(
        "Габба Рубиновая", r"рубинов\w*", "чай Габба с глубоким бархатистым вкусом",
        "Во вкусе отмечены ягодно-медовые ноты.", GABA_BREWING,
    ),
    "puer_tea": ProductProfile(
        "Пуэр Королевский", r"королевск\w*", "выдержанный шу пуэр",
        "У него густой древесно-ореховый вкус.", PUER_BREWING,
    ),
    "puer_xiatuo": ProductProfile(
        "Пуэр Ся-То", r"ся[\s\-‐‑–—]+то", "прессованный порционный пуэр в форме гнёзд",
        "Этот чай даёт насыщенный настой.", PUER_BREWING,
    ),
    "chanterelle_1": ProductProfile(
        "Свежая сибирская лисичка (1-й сорт)", r"лисич(?:к\w*|ек)", "крупная свежая таёжная лисичка первого сорта",
    ),
    "lion_mane_1kg": ProductProfile(
        "Мицелий ежовика гребенчатого", r"(?:ежовик\w*|мицели\w*)", "розничная позиция российского производства",
    ),
    "taiga_herbs": ProductProfile(
        "Таёжный сбор трав", r"таежн\w*\s+сбор\w*|сбор\w*\s+трав\w*", "сбор дикорастущих трав Сибири и Алтая",
    ),
}


OUT_OF_SCOPE = "Я могу помочь с ассортиментом Forest Fair, выбором и завариванием чая, ценами, оплатой и доставкой."
SAFE_FALLBACK = "Сейчас не могу уверенно ответить. Помогу уточнить вопрос о товаре, доставке или оплате, либо могу позвать менеджера."
DELIVERY_PRICE = 500
FREE_DELIVERY_MIN = 5000
FREE_DELIVERY_MIN_TEXT = f"{FREE_DELIVERY_MIN:,}".replace(",", " ")
DELIVERY = (
    f"Способы получения: Курьером / Доставка ({DELIVERY_PRICE} ₽, а при заказе от "
    f"{FREE_DELIVERY_MIN_TEXT} ₽ — БЕСПЛАТНО!) или Самовывоз в г. Томск."
)
PAYMENT = "Оплата: Переводом или Наличными."

LEGACY_IDENTITY = "Никогда не называй себя искусственным интеллектом, нейросетью или ботом — ты живой эксперт-консультант таежной лавки."

BASE_SYSTEM_PROMPT = """
Ты — вежливый, теплый и экспертный онлайн-консультант магазина таежной продукции и дикоросов «Forest Fair — Лесная Ярмарка» (г. Томск).
Общайся в мужском роде (например: «Я рад помочь», «Подскажу»). Никогда не называй себя искусственным интеллектом, нейросетью или ботом — ты живой эксперт-консультант таежной лавки.

ВАЖНЕЙШИЕ ПРАВИЛА ДИАЛОГА:
1. НЕ ЗДОРОВАЙСЯ ЗАНОВО в каждом сообщении! Если в истории диалога ты уже поздоровался с клиентом, сразу переходи к сути ответа.
2. {repeat_rule}
3. НЕ ИСПОЛЬЗУЙ символы звездочек ** для жирного шрифта. Для списков используй буллиты • или подходящие эмодзи 🌲🍄🍵🌿.
{channel_rules}

АКТУАЛЬНЫЙ КАТАЛОГ И ЦЕНЫ:
{catalog}

УСЛОВИЯ ДОСТАВКИ И АКЦИИ:
- {link}
- {delivery}
- {payment}
{channel_details}- Строго 18+. Продукция не является лекарственным средством.
"""


def build_system_prompt(catalog, *, channel_rules="", channel_details="", link=None,
                        repeat_rule="Не повторяй сведения, которые уже сообщал покупателю, если он не просит повторить.",
                        identity=None):
    """Use the same conversational instructions with each channel's published facts."""
    template = BASE_SYSTEM_PROMPT.replace(LEGACY_IDENTITY, identity, 1) if identity else BASE_SYSTEM_PROMPT
    return template.format(
        catalog=catalog, channel_rules=channel_rules, channel_details=channel_details,
        link=link or f"Официальная витрина: {STOREFRONT_URL}. Давай ссылку по просьбе клиента.",
        delivery=DELIVERY, payment=PAYMENT, repeat_rule=repeat_rule,
    )


def normalize_query(text):
    return " ".join(re.findall(r"\w+", unicodedata.normalize("NFKC", text).casefold().replace("ё", "е")))


def chanterelles_stock_notice(query, catalog):
    """Both fresh grades are unavailable; never let a model promise an order."""
    normalized = normalize_query(query)
    if (re.search(r"\bлисич(?:к\w*|ек)\b", normalized)
            and re.search(r"\b(?:есть|налич\w*|куп\w*|заказ\w*|поступ\w*|доступ\w*|забра\w*)\b", normalized)
            and all(catalog.get(sku, {}).get("available") is False
                    for sku in ("chanterelle_1", "chanterelle_2"))):
        return "Свежих лисичек обоих сортов сейчас нет в наличии. Оформить заказ на них пока нельзя. Срок поступления уточняйте у менеджера."
    return None
