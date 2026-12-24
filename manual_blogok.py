"""Manual, owner-reviewed OK tea posts. No generation; no scheduler-mode changes."""
import json
import logging
import os
import re
from contextlib import closing
from pathlib import Path

import aiohttp
import ok_publisher as pub

TRIAL_TEXT = """Чайная пауза 🍵

Зимой особенно приятно выделить несколько спокойных минут для чашки чая. Не спешите: рассмотрите сухой лист, почувствуйте аромат, а затем насладитесь первым глотком.

Попробуйте заварить чай небольшими порциями и сравнить вкус повторных проливов. Пусть чаепитие станет вашим маленьким ритуалом.

Forest Fair · Лесный блог"""
HELP = ("Команда /blogok — предпросмотр контрольной статьи о чае.\n"
        "Для собственного текста: /blogok <текст>.\n"
        "Обложку выбирает существующий механизм блога из vkpict. "
        "Публикация только после просмотра точного текста и обложки по команде, которую вернёт бот.")


def prepare_preview(settings, article, photo):
    if settings.mode == "off":
        raise pub.OKError("off")
    if not pub.is_blog_cover(photo):
        raise pub.OKError("missing_blog_cover")
    photo = Path(photo).resolve(strict=True)
    preview = pub.automatic_blog_preview(article, photo, group=settings.group)
    if not preview.get("photo"):
        raise pub.OKError("missing_blog_cover")
    # Render before persisting, validating file bytes and content hash.
    html = pub.render_blog_html(preview)
    fingerprint = pub.post_hash(preview)
    folder = settings.preview / "manual"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / (fingerprint + ".html")).write_text(html, encoding="utf-8")
    (folder / (fingerprint + ".json")).write_text(pub.compact(preview), encoding="utf-8")
    return preview, fingerprint


def load_reviewed(settings, fingerprint):
    if not re.fullmatch(r"[a-f0-9]{64}", fingerprint):
        raise pub.OKError("invalid_approval")
    path = settings.preview / "manual" / (fingerprint + ".json")
    if not path.is_file() or path.stat().st_size > 100_000:
        raise pub.OKError("unknown_approval")
    preview = json.loads(path.read_text(encoding="utf-8"))
    if (not isinstance(preview, dict) or set(preview) != {"approval_version", "group_id", "text", "link", "photo"}
            or preview["group_id"] != settings.group or pub.post_hash(preview) != fingerprint
            or not isinstance(preview["photo"], dict)):
        raise pub.OKError("invalid_approval")
    photo = Path(preview["photo"]["path"])
    if not pub.is_blog_cover(photo):
        raise pub.OKError("invalid_blog_cover")
    fresh = pub.automatic_blog_preview(preview["text"], photo, group=settings.group)
    if fresh != preview:
        raise pub.OKError("preview_changed")
    pub.render_blog_html(fresh)
    return fresh


async def publish_reviewed(settings, fingerprint, *, env=None):
    source = os.environ if env is None else env
    # This explicit opt-in grants ONLY this owner-selected hash per invocation.
    # No mutation of os.environ, scheduler, or global dispatch mode.
    if settings.mode == "off" or source.get("OK_PUBLISHER_MANUAL_BLOG") != "1":
        return "disabled", None
    candidate = load_reviewed(settings, fingerprint)
    settings.mode = "live"
    settings.approved = {fingerprint}
    ledger = pub.Ledger(settings.db)
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=25, connect=8)) as session:
        result = await pub.send_blog(pub.Client(session, settings, allow_write=True), ledger, candidate)
    key = f"post:{settings.group}:{pub.digest({'text': ' '.join(candidate['text'].split()), 'link': candidate['link']})}"
    remote_id = None
    if settings.db.is_file():
        with closing(ledger.read_only()) as db:
            row = db.execute("SELECT state,remote_id FROM operations WHERE key=?", (key,)).fetchone()
        if row and row[0] == "done" and str(row[1]).isdecimal():
            remote_id = row[1]
    return result, remote_id


async def handle_command(message, admin_id, *, cover_supplier, env=None):
    # No bootstrapping from an untrusted message, no anonymous/group command.
    sender = getattr(message, "from_user", None)
    if (admin_id is None or sender is None or sender.id != admin_id
            or getattr(message.chat, "type", None) != "private"):
        return
    command = (message.text or "").split(maxsplit=1)
    args = command[1].strip() if len(command) == 2 else ""
    if args == "help":
        await message.answer(HELP, parse_mode=None)
        return
    try:
        settings = pub.Settings(env)
        if args.startswith("publish "):
            fingerprint = args.split(maxsplit=1)[1]
            result, remote_id = await publish_reviewed(settings, fingerprint, env=env)
            if remote_id:
                link = f"https://ok.ru/group/{settings.group}/topic/{remote_id}"
                await message.answer(("Опубликовано: " if result == "published" else "Уже опубликовано: ") + link, parse_mode=None)
            elif result == "disabled":
                await message.answer("Ручная отправка ОК выключена; предпросмотр доступен.", parse_mode=None)
            else:
                await message.answer("Отправка не подтверждена или заблокирована. Не повторяйте, пока не проверите фактическое состояние ОК.", parse_mode=None)
            return
        article = args or TRIAL_TEXT
        preview, fingerprint = prepare_preview(settings, article, cover_supplier())
        from aiogram.types import FSInputFile
        await message.answer_photo(FSInputFile(preview["photo"]["path"]), caption="Обложка предпросмотра ОК", parse_mode=None)
        await message.answer(preview["text"] + "\n\n" + preview["link"], parse_mode=None)
        await message.answer("Для публикации именно этого предпросмотра скопируйте команду:\n/blogok publish " + fingerprint, parse_mode=None)
    except pub.OKError as exc:
        # Fixed code only. Unknown write outcome is never retried.
        await message.answer("ОК: операция остановлена (" + exc.kind + "). Если отправка была начата, сначала проверьте наличие поста.", parse_mode=None)
    except Exception as exc:
        logging.warning("Manual OK blog failed (%s)", type(exc).__name__)
        await message.answer("ОК: результат не подтверждён. Не повторяйте запрос до проверки.", parse_mode=None)
