"""Odnoklassniki long polling and the community's restricted consultant."""

import asyncio
import json
import logging
import re
import sqlite3
import time
from contextlib import closing
from dataclasses import dataclass, field

import aiohttp

from consultant_core import OUT_OF_SCOPE, PRODUCT_PROFILES
from ok_api import CHAT_ID, MESSAGE_CREATED, OKAPI, OKAPIError
from ok_consultant import OKConsultant


logger = logging.getLogger(__name__)
USER_ID = re.compile(r"user:([0-9]+)", re.IGNORECASE)
MESSAGE_ID = re.compile(r"mid:[a-zA-Z0-9._:-]{1,192}", re.IGNORECASE)


@dataclass(frozen=True)
class OKConfig:
    group_id: str
    token: str = field(repr=False)
    approved_ids: frozenset[str]

    @classmethod
    def from_env(cls, env):
        if env.get("OK_BOT_ENABLED", "").strip().lower() not in {"1", "true", "yes", "on"}:
            return None
        token = env.get("OK_BOT_ACCESS_TOKEN", "").strip()
        group_id = env.get("OK_GROUP_ID", "").strip()
        if not token:
            logger.warning("OK Bot API отключён: не задан OK_BOT_ACCESS_TOKEN.")
            return None
        if not re.fullmatch(r"[1-9][0-9]{0,19}", group_id):
            logger.warning("OK Bot API отключён: некорректный OK_GROUP_ID.")
            return None
        requested = {value.strip() for value in env.get("OK_BOT_APPROVED_PRODUCTS", "").split(",")}
        if requested - PRODUCT_PROFILES.keys() - {""}:
            logger.warning("OK Bot API: неизвестные ID товаров пропущены.")
        return cls(group_id, token, frozenset(requested & PRODUCT_PROFILES.keys()))


@dataclass(frozen=True)
class IncomingMessage:
    mid: str
    chat_id: str
    user_id: str
    text: str

    @classmethod
    def parse(cls, event, group_id):
        if isinstance(event, str):
            try:
                event = json.loads(event)
            except (ValueError, RecursionError):
                return None
        if not isinstance(event, dict) or event.get("webhookType") != MESSAGE_CREATED:
            return None
        sender, recipient, message = (event.get(key) for key in ("sender", "recipient", "message"))
        if not all(isinstance(part, dict) for part in (sender, recipient, message)):
            return None
        user_id = sender.get("user_id")
        chat_id = recipient.get("chat_id")
        mid, text = message.get("mid"), message.get("text")
        if not all(isinstance(value, str) for value in (user_id, chat_id, mid, text)):
            return None
        user = USER_ID.fullmatch(user_id)
        if (not user or user[1] == group_id or event.get("outgoing") or message.get("outgoing")
                or not CHAT_ID.fullmatch(chat_id) or not MESSAGE_ID.fullmatch(mid) or not text.strip()):
            return None
        return cls(mid, chat_id, user[1], text.strip()[:2000])


class OKState:
    """Store the polling cursor and message claims independently of user accounts."""

    def __init__(self, path, group_id):
        self.path = path
        self.group_id = group_id

    def load(self):
        with closing(sqlite3.connect(self.path, timeout=3)) as db, db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS cursors (group_id TEXT PRIMARY KEY, marker TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS processed (
                    group_id TEXT NOT NULL, mid TEXT NOT NULL, seen_at INTEGER NOT NULL,
                    PRIMARY KEY (group_id, mid)
                );
                CREATE INDEX IF NOT EXISTS processed_seen_at ON processed (seen_at);
            """)
            row = db.execute("SELECT marker FROM cursors WHERE group_id = ?", (self.group_id,)).fetchone()
            return row[0] if row else None

    def claim(self, mid):
        with closing(sqlite3.connect(self.path, timeout=3)) as db, db:
            return db.execute(
                "INSERT OR IGNORE INTO processed VALUES (?, ?, ?)", (self.group_id, mid, int(time.time())),
            ).rowcount == 1

    def save(self, marker):
        with closing(sqlite3.connect(self.path, timeout=3)) as db, db:
            db.execute("INSERT OR REPLACE INTO cursors VALUES (?, ?)", (self.group_id, marker))

    def prune(self):
        with closing(sqlite3.connect(self.path, timeout=3)) as db, db:
            db.execute("DELETE FROM processed WHERE seen_at < ?", (int(time.time()) - 30 * 86400,))


async def poll_updates(api, config, state, consultant):
    marker = await asyncio.to_thread(state.load)
    subscribed = marker is not None
    backoff = 1
    last_pruned = None
    while True:
        try:
            today = int(time.time()) // 86400
            if today != last_pruned:
                await asyncio.to_thread(state.prune)
                last_pruned = today
            if not subscribed:
                await api.subscribe()
                subscribed = True
                logger.info("OK Bot API Long Poll запущен для группы %s.", config.group_id)
            next_marker, updates = await api.updates(marker)
        except OKAPIError as exc:
            if not exc.rate_limited and (exc.status in {400, 404} or exc.code == 100):
                # If OK explicitly rejects a parameter in a previously working
                # poll request, retry without the saved marker after subscribing.
                if subscribed and exc.code == 100:
                    marker = None
                subscribed = False
            delay = max(backoff, exc.retry_after, 15 if exc.rate_limited else 0)
            logger.warning("OK Long Poll: %s. Повтор через %.0f с.", exc, delay)
            await asyncio.sleep(delay)
            backoff = min(backoff * 2, 60)
            continue

        backoff = 1
        for event in updates:
            message = IncomingMessage.parse(event, config.group_id)
            if message is None or not await asyncio.to_thread(state.claim, message.mid):
                continue
            try:
                reply = await consultant.reply(message)
            except Exception as exc:
                logger.warning("Сбой консультанта ОК (%s).", type(exc).__name__)
                reply = OUT_OF_SCOPE
            for attempt in range(3):
                try:
                    await api.send_text(message.chat_id, reply)
                    break
                except OKAPIError as exc:
                    logger.warning("Ответ ОК: %s.", exc)
                    # A rate-limit rejection can be retried. A timeout or 5xx may
                    # follow a successful send; never retry an ambiguous delivery.
                    if not exc.rate_limited:
                        break
                    await asyncio.sleep(max(15 * 2**attempt, exc.retry_after))

        if next_marker != marker:
            await asyncio.to_thread(state.save, next_marker)
            marker = next_marker
        else:
            await asyncio.sleep(0.5)


async def run_ok_bot(config, catalog, state_path, consult, notify_manager):
    state = OKState(state_path, config.group_id)
    consultant = OKConsultant(config, catalog, consult, notify_manager)
    async with aiohttp.ClientSession() as session:
        api = OKAPI(session, config.token)
        while True:
            try:
                await poll_updates(api, config, state, consultant)
            except Exception as exc:
                logger.warning("Сбой фоновой задачи ОК (%s). Перезапуск через 30 с.", type(exc).__name__)
                await asyncio.sleep(30)
