"""Odnoklassniki policy and manager handoff for shared consultations."""

import re

from consultant_core import ConsultationCore, OUT_OF_SCOPE, PRODUCT_PROFILES, normalize_query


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


class OKConsultant:
    def __init__(self, config, catalog, consult, notify_manager):
        self.core = ConsultationCore(catalog, config.approved_ids, consult, blocked_topic=OK_RESTRICTED_PRODUCTS)
        self.notify_manager = notify_manager

    async def reply(self, message):
        key = (message.chat_id, message.user_id)
        query = normalize_query(message.text)
        generic_manager = GENERIC_MANAGER.fullmatch(query) is not None
        explicit_command = message.text.strip().casefold().startswith("менеджер:")
        if (generic_manager or explicit_command or MANAGER_REQUEST.search(query)) and not NEGATED_REQUEST.search(query):
            if self.core.restricted(query):
                self.core.histories.pop(key, None)
                return OUT_OF_SCOPE
            products = self.core.mentioned(query)
            title = PRODUCT_PROFILES[products[0]].title if len(products) == 1 else None
            if await self.notify_manager(message.user_id, title):
                return "Передал запрос менеджеру сообщества. Оставьте свой вопрос здесь, менеджер ответит в этом диалоге."
            return "Сейчас не удалось уведомить менеджера. Оставьте свой вопрос здесь, в сообщениях сообщества."

        return await self.core.reply(key, message.text)
