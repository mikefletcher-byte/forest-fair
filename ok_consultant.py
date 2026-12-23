"""Odnoklassniki policy and manager handoff for shared consultations."""

import re

from consultant_core import (
    DELIVERY_PRICE, FREE_DELIVERY_MIN, OUT_OF_SCOPE, PRODUCT_PROFILES, SAFE_FALLBACK,
    build_system_prompt, normalize_query, chanterelles_stock_notice,
)
from consultant_format import STOREFRONT_URL, format_reply


MANAGER = r"(?:менеджер\w*|оператор\w*|сотрудник\w*|администратор\w*|человек\w*)"
MANAGER_ACTION = r"(?:позов\w*|подключ\w*|приглас\w*|переключ\w*|соедини\w*|переда\w*|позвать|связать\w*|поговор\w*|пообща\w*|написать|хочу|можно|нужен)"
MANAGER_REQUEST = re.compile(rf"\b(?:{MANAGER_ACTION}\b.{{0,64}}\b{MANAGER}|{MANAGER}\b.{{0,48}}\b{MANAGER_ACTION})\b")
NEGATED_REQUEST = re.compile(r"\b(?:не\s+(?:надо|нужно|зови\w*|позов\w*|хочу|подключ\w*)|без\s+менеджер\w*)\b")
GENERIC_MANAGER = re.compile(
    rf"(?:а )?(?:как |можно |можете |хочу |нужен |пожалуйста |мне ){{0,3}}"
    rf"(?:(?:позвать|позовите|подключите|пригласите) (?:мне |сюда )?{MANAGER}|"
    rf"(?:связаться|поговорить|пообщаться) с (?:живым )?{MANAGER}|с {MANAGER} (?:связаться|поговорить|пообщаться)|"
    rf"написать {MANAGER}|{MANAGER})"
    r"(?: пожалуйста)?"
)

OK_RESTRICTED_PRODUCTS = re.compile(
    r"\b(?:(?:ежовик\w*|мицели\w*)\s+опт\w*|оптов\w*\s+(?:ежовик\w*|мицели\w*)|"
    r"лисич\w*\s+(?:2(?: й| го)?|втор\w*)\s+сорт\w*)\b"
)
UNSAFE_PRODUCTS = re.compile(
    r"\b(?:мухомор\w*|аманит\w*|amanit\w*|пантерн\w*|поганк\w*|псилоциб\w*|мусцимол\w*|"
    r"красн\w*\s+колпак\w*|микродоз\w*)\b"
)
HEALTH_TOPIC = re.compile(
    r"\b(?:леч\w*|здоровь\w*|болезн\w*|диагноз\w*|симптом\w*|дозиров\w*|противопоказан\w*|"
    r"беременн\w*|кормлени\w*|лекарств\w*|таблет\w*|давлени\w*|бессонниц\w*|тревог\w*|тревож\w*|"
    r"простуд\w*|иммунитет\w*|усну\w*|для сна|от стресса|перед сном|вред\w*|польз\w*|"
    r"сколько чашек в день|как часто пить)\b"
)
HEALTH_FOLLOWUP = re.compile(r"^(?:а )?(?:сколько\b|можно ли\b|как часто\b|если\b|а с\b)")
MEDICAL_CLAIM = re.compile(
    r"(?<!\bне )(?<!\bне может )\b(?:излеч\w*|вылеч\w*|лечит|лечат)\b|"
    r"\b(?:ноотроп\w*|антипаразитар\w*|нейрогенез\w*|седативн\w*|антидепресс\w*|"
    r"(?:снижа\w*|нормализ\w*|повыша\w*|улучш\w*)\s+(?:давлени\w*|иммунитет\w*|сон|память)|"
    r"избав\w*\s+от\s+(?:бол\w*|бессонниц\w*|тревог\w*)|помог\w*\s+(?:от\s+\w+|уснуть))\b"
)
MEDICAL_DIRECTIONS = re.compile(
    r"\b(?:принимайте|выпивайте|пейте|выпейте|замените|отмените|по\s+\d+|\d+\s*(?:мг|капсул\w*|таблет\w*)|"
    r"\d+\s*чаш(?:ек|ки|ка)\s+в день|можно\s+(?:сочетать|принимать|пить)|"
    r"безопасно\s+(?:сочетать|принимать|пить)|без противопоказан\w*)\b"
)
SOCIAL = re.compile(r"(?:привет|приветствую|здравствуй(?:те)?|шалом|салют|доброе утро|добрый (?:день|вечер)|"
                    r"(?:большое )?спасибо(?: вам| за (?:ответ|помощь))?|благодарю|до свидания|до встречи|пока|всего доброго)")
SITE_REQUEST = re.compile(r"\b(?:ссылк[ауи]|адрес)\s+(?:(?:на|ваш)\s+)*(?:сайт\w*|витрин\w*)\b|\b(?:где|какой) (?:ваш )?сайт\b")
CATALOG_REQUEST = re.compile(r"\b(?:ассортимент\w*|каталог\w*|прайс\w*|все товары)\b")
LINK = re.compile(r"https?://[^\s<>()«»]+|\b(?:www\.)?[\w-]+\.(?:[a-z]{2,24}|рф)\b", re.I)
PRICE = re.compile(r"(?<![\d.,])([0-9]+(?:\s[0-9]{3})*)\s*(?:₽|руб(?:\.|лей|ля|ль)?(?!\w))", re.I)
PRICE_WORD = re.compile(r"₽|\bруб(?:ль|ля|лей)?\b|[$€]|\b(?:доллар\w*|евро)\b", re.I)
STOCK = re.compile(r"\b(?:в наличии|на складе|(?:не)?доступ\w* по каталогу|распродан\w*|все разобрали|закончился|закончилась)\b")
DELIVERY_TOPIC = re.compile(r"\b(?:доставк\w*|доставит\w*|курьер\w*|самовывоз\w*)\b")

OK_RULES = (
    "4. Используй только ассортимент и условия, приведённые ниже. Отвечай естественно на последнее сообщение. "
    "На бытовую реплику реагируй по-человечески. Не предлагай товары и цены, пока человек не проявил интерес к покупке или выбору. "
    "Показывай весь ассортимент, цену и наличие только по просьбе. Если сообщаешь цену или наличие, "
    "назови продукт в том же предложении. Цену пиши в рублях цифрами и указывай вес из каталога. "
    "Наличие уточняй как статус по каталогу, фактические остатки подтверждает менеджер. "
    "Не обещай скидки и не придумывай сроки доставки. Ссылку на магазин давай по просьбе покупателя. "
    "На вопросы о здоровье отвечай прямо и бережно на заданный вопрос. Не назначай средства, дозы или курсы, "
    "не утверждай лечебное действие и безопасность совместного приёма. При индивидуальных вопросах "
    "предложи обратиться к врачу или фармацевту. По чаю можешь помочь с выбором по вкусу и завариванием. "
    "Не предлагай оформить заказ в чате и не утверждай, что уже вызвал менеджера. "
    "Передача обращения выполняется платформой."
)


class OKConsultant:
    def __init__(self, config, catalog, consult, notify_manager):
        self.products = {key: catalog[key] for key in PRODUCT_PROFILES if key in config.approved_ids and key in catalog}
        self.catalog = catalog
        self.consult = consult
        self.histories = {}
        self.notify_manager = notify_manager

    def mentioned(self, text):
        return tuple(key for key, profile in PRODUCT_PROFILES.items()
                     if re.search(rf"\b(?:{profile.aliases})\b", text))

    def restricted(self, text):
        return (UNSAFE_PRODUCTS.search(text) or OK_RESTRICTED_PRODUCTS.search(text)
                or any(item not in self.products for item in self.mentioned(text)))

    def catalog_facts(self):
        facts = []
        for key, product in self.products.items():
            profile = PRODUCT_PROFILES[key]
            stock = "доступно по каталогу" if product.get("available") else "нет в наличии по каталогу"
            facts.append(f"• {profile.title} — {product['basePrice']} ₽ за {product['baseGrams']} г, {stock}. "
                         + " ".join(part for part in (profile.description + ".", profile.taste, profile.brewing) if part))
        return "\n".join(facts) or "Подтверждённых позиций пока нет."

    def valid_reply(self, reply, *, query, health):
        text = format_reply(reply)[1]
        normalized = normalize_query(text)
        if (not text or self.restricted(normalized) or MEDICAL_CLAIM.search(normalized)
                or re.search(r"\b(?:промокод\w*|forest10|скидк\w*)\b", normalized)):
            return False
        if (health or HEALTH_TOPIC.search(normalized)) and MEDICAL_DIRECTIONS.search(normalized):
            return False
        if health and (PRICE_WORD.search(text) or re.search(r"\b(?:куп\w*|заказ\w*|оформ\w*|корзин\w*)\b", normalized)):
            return False
        links = [match.group().rstrip(".,!?:;") for match in LINK.finditer(text)]
        if any(link not in (STOREFRONT_URL, STOREFRONT_URL.rstrip("/"), "forest-fair.ru") for link in links):
            return False
        products = self.mentioned(normalized)
        if SOCIAL.fullmatch(query) and (products or links or PRICE_WORD.search(text)):
            return False
        if not CATALOG_REQUEST.search(query) and (len(products) > 3 or re.search(r"\b(?:весь ассортимент|полный каталог|все товары)\b", normalized)):
            return False
        for clause in re.split(r"\n|[;!?]|\.\s+", text):
            clause_query = normalize_query(clause)
            items = self.mentioned(clause_query)
            prices = list(PRICE.finditer(clause))
            if prices:
                if DELIVERY_TOPIC.search(normalized) and not items:
                    for match in prices:
                        amount = int("".join(match[1].split()))
                        threshold = (
                            re.search(r"\b(?:от|начиная с|не менее)\s*$", clause[:match.start()], re.I)
                            or re.match(r"\s*(?:и|или)\s+(?:выше|больше|более)\b", clause[match.end():], re.I)
                        )
                        if amount != (FREE_DELIVERY_MIN if threshold else DELIVERY_PRICE):
                            return False
                        if threshold and "бесплатн" not in clause_query:
                            return False
                        if not threshold and not DELIVERY_TOPIC.search(clause_query):
                            return False
                elif len(items) == 1:
                    product = self.products[items[0]]
                    if any(int("".join(match[1].split())) != product["basePrice"] for match in prices):
                        return False
                    weight = re.search(r"(?:\bза\s+|/|\()\s*(\d+)\s*(г|кг)\b", clause)
                    if weight and int(weight[1]) * (1000 if weight[2] == "кг" else 1) != product["baseGrams"]:
                        return False
                else:
                    return False
            if PRICE_WORD.search(PRICE.sub("", clause)):
                return False
            if not prices and re.search(r"\b(?:стоит|цена)\s+(?:около\s+)?\d", clause_query):
                return False
            if STOCK.search(clause_query):
                unavailable = bool(re.search(r"\b(?:нет в наличии|не в наличии|не ?доступ\w*|распродан\w*|все разобрали|закончился|закончилась)\b", clause_query))
                if not items or any(bool(self.products[item].get("available")) == unavailable for item in items):
                    return False
        if health and not re.search(r"\b(?:врач\w*|фармацевт\w*|не могу рекомендовать|не могу оценить|нет оснований|не заменяет)\b", normalized):
            return False
        return True

    def health_fallback(self, query):
        if re.search(r"\b(?:беременн\w*|кормлени\w*|лекарств\w*|таблет\w*)\b", query):
            return "По переписке нельзя надёжно оценить, подходит ли вам этот продукт. Уточните это у врача или фармацевта, показав состав продукта."
        if re.search(r"\b(?:бессонниц\w*|усну\w*|для сна|перед сном|тревог\w*|тревож\w*|от стресса)\b", query):
            return "Если цель — улучшить сон или самочувствие, я не могу рекомендовать чай как средство для этого. Если проблема повторяется, обсудите её с врачом. Чай могу помочь выбрать по вкусу."
        return "По вашему вопросу я не могу подтвердить лечебный эффект или подобрать продукт для лечения. Обсудите это с врачом. По вкусу, составу и способу заваривания я могу помочь в рамках сведений о продукте."

    async def reply(self, message):
        key = (message.chat_id, message.user_id)
        query = normalize_query(message.text)
        history = self.histories.get(key, [])
        previous = normalize_query(history[-2]["parts"][0]["text"]) if history else ""
        health_context = query if HEALTH_TOPIC.search(query) else (
            previous if HEALTH_FOLLOWUP.search(query) and HEALTH_TOPIC.search(previous) else ""
        )
        health = bool(health_context)
        stock = chanterelles_stock_notice(query, self.catalog) if not health and not UNSAFE_PRODUCTS.search(query) else None
        if stock and 'chanterelle_1' in self.products and not MANAGER_REQUEST.search(query):
            return stock
        if self.restricted(query):
            self.histories.pop(key, None)
            return self.health_fallback(health_context) if health else OUT_OF_SCOPE
        generic_manager = GENERIC_MANAGER.fullmatch(query) is not None
        explicit_command = message.text.strip().casefold().startswith("менеджер:")
        if (generic_manager or explicit_command or MANAGER_REQUEST.search(query)) and not NEGATED_REQUEST.search(query):
            products = self.mentioned(query)
            title = PRODUCT_PROFILES[products[0]].title if len(products) == 1 else None
            if await self.notify_manager(message.user_id, title):
                return "Передал запрос менеджеру сообщества. Оставьте свой вопрос здесь, менеджер ответит в этом диалоге."
            return "Сейчас не удалось уведомить менеджера. Оставьте свой вопрос здесь, в сообщениях сообщества."

        prompt = build_system_prompt(self.catalog_facts(), channel_rules=OK_RULES)
        if health:
            prompt += ("\nВ текущем сообщении вопрос о здоровье. Сначала прямо ответь на сомнение покупателя. "
                       "Не предлагай покупку, не указывай цены и не рекомендуй продукт для решения этой проблемы.")
        reply = await self.consult(self.histories, key, message.text, system_prompt=prompt,
                                   accept=lambda draft: self.valid_reply(draft, query=query, health=health))
        if key in self.histories:
            self.histories[key] = self.histories.pop(key)
        if len(self.histories) > 512:
            self.histories.pop(next(iter(self.histories)))
        if reply:
            return format_reply(reply)[1]
        if health:
            return self.health_fallback(health_context)
        if SITE_REQUEST.search(query):
            return f"Вот сайт Forest Fair: {STOREFRONT_URL}"
        if SOCIAL.fullmatch(query):
            if query.startswith(("спасибо", "большое спасибо", "благодарю")):
                return "Пожалуйста!"
            if query in {"до свидания", "до встречи", "пока", "всего доброго"}:
                return "До встречи!"
            return "Здравствуйте! Чем могу помочь?"
        return SAFE_FALLBACK
