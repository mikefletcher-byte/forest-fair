"""Opt-in welcome messages. Shared text, destination-bound approval and durable journal."""
import asyncio
import hashlib
import json
import os
import re
import sqlite3
from contextlib import closing
from pathlib import Path
from dataclasses import dataclass, replace

import aiohttp
from aiogram.types import BufferedInputFile, InlineKeyboardButton, InlineKeyboardMarkup
import ok_publisher as ok

ROOT = Path(__file__).resolve().parent
SITE = "https://forest-fair.ru/"
VK_OWNER = "-236995482"
VK_PHOTO = "photo-236995482_457239107"  # legacy ref, not trusted as cover until verified
COVER_PATH = "Pictures/review_banner.jpg"
COVER_SHA256 = "0e1e3bc5494b93255b2edfe581edb629f487004b93a00c2b1aae22f539526499"
COVER_SIZE = (1200, 896)
OK_GROUP = "70000062509587"
TG_USERNAME = "forestfair70"
TG_GROUP_ID = "-1003559781742"
KNOWN_REVIEW_IDS = frozenset({"354"})  # read-only Bot API confirmed this is the review post
COMMANDS = {"post": ("tg", "vk", "ok"), "posttg": ("tg",), "postvk": ("vk",), "postok": ("ok",)}
LABEL = {"tg": "Telegram", "vk": "VK", "ok": "ОК"}
HELP = ("Приветственные публикации (только администратор):\n"
        "/post - Telegram, VK и ОК\n/posttg - Telegram\n/postvk - VK\n/postok - ОК\n"
        "/posttg bind - один раз в нужной теме Telegram, без публикации\n"
        "/posthelp - справка. Повтор команды не создаёт дубликаты; "
        "неопределённый исход требует сверки.")
TITLE = "🌲 Добро пожаловать в Forest Fair («Лесная ярмарка»), Томск!"
ASSORTMENT = ("🍵 ГАБА Рубиновая, Топаз и Бриллиант; Пуэр Королевский и Ся-То.\n"
              "🍄 Мицелий ежовика гребенчатого (розница от 100 г, опт от 10 кг).\n"
              "🌿 Таёжный сбор трав.")
DELIVERY = ("🚚 Доставка по Томску и России: 500 ₽ за заказ, от 5 000 ₽ бесплатно.\n"
            "По Томску доставляем сами; в другие города через СДЭК, Почту России и Ozon.\n"
            "Самовывоз: пос. Зональная Станция, мкр. Путеец, Сосновый пер., д. 2, "
            "ежедневно 10:00-22:00 по предварительному звонку.\n"
            "Оплата переводом или наличными.")
PROMO = "🎁 Промокод FOREST10: скидка 10% на ассортимент интернет-магазина."
CONTACT = "📞 Матвей, менеджер по заказам: +7 (996) 636-45-66."
FOOTER = "🌿 Forest Fair | Лесная ярмарка\n18+"

def welcome_text(platform):
    intro = {"tg": "Премиальные чаи и дары Сибири и Алтая.",
             "vk": "Мы знакомим вас с натуральными дарами Сибири и Алтая и премиальными сортами чая.",
             "ok": "Рады видеть вас в нашей таёжной лавке! В разделе «Товары» собраны семь карточек."}[platform]
    shop = ("🛒 Выберите фасовку и оформите заказ на сайте:\n" + SITE if platform != "ok"
            else "🛒 Выберите фасовку и оформите заказ в интернет-магазине. Ссылка под фото.")
    help_line = ("💬 Вопросы и заказы: https://t.me/MBarukh" if platform == "tg" else
                 "💬 Напишите в сообщения сообщества. Telegram менеджера: https://t.me/MBarukh" if platform == "vk" else
                 "💬 Напишите в сообщения группы.")
    return "\n\n".join((TITLE, intro, shop, ASSORTMENT, PROMO, DELIVERY, help_line+"\n"+CONTACT, FOOTER))

def tg_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🛒 Открыть магазин", url=SITE)],
        [InlineKeyboardButton(text="💬 Написать менеджеру", url="https://t.me/MBarukh")]])

def valid_id(value):
    return bool(isinstance(value, str) and re.fullmatch(r"[1-9][0-9]{0,20}", value))

def valid_hash(value):
    return bool(isinstance(value, str) and re.fullmatch(r"[a-f0-9]{64}", value))

class WelcomeError(Exception):
    """Fixed labels only, no external payloads, exception text or credentials."""
    def __init__(self, kind):
        self.kind = kind
        super().__init__(kind)

def authorized(message, saved_id, env=None):
    env = os.environ if env is None else env
    # Explicit, trusted ID must agree with the existing admin file; never call
    # check_and_save_manager here (it can auto-register a first visitor).
    configured = env.get("WELCOME_ADMIN_ID", "")
    actor = getattr(message, "from_user", None)
    return (valid_id(configured) and type(saved_id) is int and str(saved_id) == configured
            and actor is not None and not getattr(actor, "is_bot", False)
            and getattr(message, "sender_chat", None) is None
            and type(getattr(actor, "id", None)) is int and actor.id == saved_id)

@dataclass(frozen=True)
class Spec:
    platform: str
    target: str
    action: str
    old_id: str
    old_hash: str
    text: str
    photo_ref: str
    photo_hash: str
    photo_path: str
    approval: str
    thread_id: str = ""
    empty_thread_confirmed: bool = False
    protected_review_ids: tuple = ()
    vk_remote_sha256: str = ""
    vk_write_only: bool = False
    vk_baseline_confirmed: bool = False
    vk_cover_attestation: str = ""

    def payload(self):
        return {"schema": "forest-fair-welcome/v3", "platform": self.platform,
                "target": self.target, "action": self.action, "old_id": self.old_id,
                "old_hash": self.old_hash, "text": self.text, "link": SITE,
                "photo_ref": self.photo_ref, "photo_hash": self.photo_hash,
                "tg_buttons": [[b.model_dump(exclude_none=True) for b in row]
                               for row in tg_keyboard().inline_keyboard] if self.platform == "tg" else None,
                "pin": True, "thread_id": self.thread_id, "empty_thread_confirmed": self.empty_thread_confirmed,
                "protected_review_ids": list(self.protected_review_ids),
                "cover_source": COVER_PATH, "cover_size": list(COVER_SIZE),
                "vk_remote_sha256": self.vk_remote_sha256,
                "vk_write_only":self.vk_write_only,"vk_baseline_confirmed":self.vk_baseline_confirmed,
                "vk_cover_attestation":self.vk_cover_attestation}

    @property
    def fingerprint(self):
        return ok.digest(self.payload())

    @property
    def content_hash(self):
        # Same public content must never be recreated by changing config,
        # action, thread or preflight evidence. New deployed text is distinct.
        return ok.digest({"domain":"forest-fair-welcome-content/v1","platform":self.platform,
                          "target":self.target,"text":self.text,"link":SITE,"photo":self.photo_hash})

def load_spec(platform, env=None, root=ROOT):
    env = os.environ if env is None else env
    pre = "WELCOME_"+platform.upper()+"_"
    action = env.get(pre+"ACTION") or "create"
    old_id, old_hash = env.get(pre+"OLD_ID", ""), env.get(pre+"OLD_HASH", "")
    write_only=platform=="vk" and env.get("WELCOME_VK_WRITE_ONLY")=="1"
    baseline=write_only and env.get("WELCOME_VK_BASELINE_CONFIRMED")=="1"
    attestation=env.get("WELCOME_VK_COVER_ATTESTATION","") if platform=="vk" else ""
    if write_only and (not baseline or action=="edit"):
        raise WelcomeError("vk_manual_baseline_required")
    if action not in {"create", "edit", "replace"}:
        raise WelcomeError("action_not_configured")
    if action == "create":
        if old_id or old_hash:
            raise WelcomeError("unexpected_old_record")
    elif not valid_id(old_id) or (not valid_hash(old_hash) and not (write_only and action=="replace" and not old_hash)):
        raise WelcomeError("old_record_not_confirmed")
    target = (env.get("WELCOME_TG_CHAT_ID") or TG_GROUP_ID) if platform == "tg" else (VK_OWNER if platform == "vk" else OK_GROUP)
    if platform == "tg" and not re.fullmatch(r"-100[0-9]{5,16}", target):
        raise WelcomeError("telegram_target_not_configured")
    # All platforms and all actions use the exact same owner-approved bytes.
    # A previous configurable filename/hash cannot authorize a different image.
    if env.get(pre+"PHOTO",COVER_PATH) != COVER_PATH:
        raise WelcomeError("wrong_approved_cover_path")
    if env.get(pre+"PHOTO_SHA256",COVER_SHA256) != COVER_SHA256:
        raise WelcomeError("wrong_approved_cover_hash")
    path = (Path(root)/COVER_PATH).resolve()
    need_path = Path(root).resolve()/COVER_PATH
    if path != need_path or not path.is_file() or not 0 < path.stat().st_size <= ok.MAX_PHOTO:
        raise WelcomeError("approved_cover_missing")
    raw=path.read_bytes()
    if hashlib.sha256(raw).hexdigest()!=COVER_SHA256 or ok.photo_mime(raw)[0]!="image/jpeg":
        raise WelcomeError("approved_cover_changed")
    photo_path,photo_hash=str(path),COVER_SHA256
    photo_ref=env.get("WELCOME_VK_PHOTO_REF",VK_PHOTO) if platform=="vk" else "approved_cover"
    remote_hash=env.get("WELCOME_VK_REMOTE_SHA256","") if platform=="vk" else ""
    if platform=="vk" and not re.fullmatch(r"photo-236995482_[1-9][0-9]{0,20}",photo_ref):
        raise WelcomeError("vk_cover_ref_invalid")
    if remote_hash and not valid_hash(remote_hash):
        raise WelcomeError("vk_cover_hash_invalid")
    if attestation and attestation != photo_ref+":"+COVER_SHA256:
        raise WelcomeError("vk_cover_attestation_invalid")
    text = welcome_text(platform)
    if platform == "tg" and len(text.encode("utf-16-le"))//2 > 1024:
        raise WelcomeError("telegram_caption_too_long")
    thread=env.get("WELCOME_TG_THREAD_ID","") if platform=="tg" else ""
    if thread and thread!="general" and not valid_id(thread):
        raise WelcomeError("invalid_telegram_thread")
    protected=set()
    if platform=="tg":
        protected.update(KNOWN_REVIEW_IDS if target==TG_GROUP_ID else ())
        configured=[i.strip() for i in env.get("WELCOME_TG_PROTECTED_REVIEW_IDS","").split(",") if i.strip()]
        if any(not valid_id(i) for i in configured):raise WelcomeError("invalid_review_id")
        protected.update(configured)
        if old_id in protected:raise WelcomeError("protected_review_post")
    return Spec(platform,target,action,old_id,old_hash,text,photo_ref,photo_hash,photo_path,
                env.get(pre+"APPROVAL",""),thread,platform=="tg" and env.get("WELCOME_TG_EMPTY_THREAD_CONFIRMED")=="1",
                tuple(sorted(protected)),remote_hash,write_only,baseline,attestation)

def checked_photo(spec):
    path = Path(spec.photo_path)
    raw = path.read_bytes()
    if (spec.photo_hash!=COVER_SHA256 or path.name!="review_banner.jpg"
            or not 0 < len(raw) <= ok.MAX_PHOTO or hashlib.sha256(raw).hexdigest()!=COVER_SHA256):
        raise WelcomeError("photo_changed")
    mime, suffix = ok.photo_mime(raw)
    return raw, suffix

class Journal:
    """One immutable approval per destination. A pending mutation blocks every revision."""
    def __init__(self, path): self.path=Path(path)
    def db(self):
        db=sqlite3.connect(self.path,timeout=5)
        db.execute("PRAGMA busy_timeout=5000")
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA synchronous=FULL")
        db.execute("""CREATE TABLE IF NOT EXISTS welcomes (
            platform TEXT NOT NULL,target TEXT NOT NULL,hash TEXT NOT NULL,
            state TEXT NOT NULL,remote_id TEXT,detail TEXT,content_hash TEXT,verified_hash TEXT,
            PRIMARY KEY(platform,target,hash))""")
        db.execute("""CREATE TABLE IF NOT EXISTS welcome_topic (
            target TEXT PRIMARY KEY, thread_id TEXT NOT NULL)""")
        # Migrate old journal without treating unknown legacy hashes as new approvals.
        db.execute("BEGIN IMMEDIATE")
        cols={row[1] for row in db.execute("PRAGMA table_info(welcomes)")}
        if "content_hash" not in cols:db.execute("ALTER TABLE welcomes ADD COLUMN content_hash TEXT")
        if "verified_hash" not in cols:db.execute("ALTER TABLE welcomes ADD COLUMN verified_hash TEXT")
        db.execute("""CREATE TABLE IF NOT EXISTS welcome_reviews (
            target TEXT NOT NULL,remote_id TEXT NOT NULL,thread_id TEXT,
            PRIMARY KEY(target,remote_id))""")
        db.commit()
        return db
    def topic(self,target):
        if not self.path.exists():return None
        with closing(self.db()) as db:
            row=db.execute("SELECT thread_id FROM welcome_topic WHERE target=?", (target,)).fetchone()
            return row[0] if row else None

    def bind_topic(self,target,thread):
        if target!=TG_GROUP_ID or (thread!="general" and not valid_id(thread)):
            raise WelcomeError("wrong_telegram_topic")
        with closing(self.db()) as db,db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM welcome_reviews WHERE target=? AND thread_id IN (?,?)", (target,thread,"1" if thread=="general" else thread)).fetchone():
                raise WelcomeError("protected_review_topic")
            row=db.execute("SELECT thread_id FROM welcome_topic WHERE target=?",(target,)).fetchone()
            if row:
                if row[0]!=thread:raise WelcomeError("telegram_topic_already_bound")
                return
            db.execute("INSERT INTO welcome_topic VALUES (?,?)",(target,thread))

    def is_review_thread(self,target,thread):
        if not self.path.exists() or not thread:return False
        with closing(self.db()) as db:
            return db.execute("SELECT 1 FROM welcome_reviews WHERE target=? AND thread_id IN (?,?)",
                              (target,thread,"1" if thread=="general" else thread)).fetchone() is not None

    def register_review(self,target,rid,thread_id=None):
        if thread_id=="1":thread_id="general"
        if not re.fullmatch(r"-100[0-9]{5,16}",target) or not valid_id(rid):
            raise WelcomeError("invalid_review_identity")
        with closing(self.db()) as db,db:
            db.execute("INSERT OR IGNORE INTO welcome_reviews VALUES (?,?,?)",(target,rid,thread_id))
    def is_review(self,target,rid):
        if not rid:return False
        if target==TG_GROUP_ID and rid in KNOWN_REVIEW_IDS:return True
        if not self.path.exists():return False
        with closing(self.db()) as db:
            return db.execute("SELECT 1 FROM welcome_reviews WHERE target=? AND remote_id=?",(target,rid)).fetchone() is not None
    def begin(self,spec):
        with closing(self.db()) as db,db:
            db.execute("BEGIN IMMEDIATE")
            rows=db.execute("SELECT hash,state,remote_id,detail,content_hash FROM welcomes WHERE platform=? AND target=? ORDER BY rowid DESC",
                            (spec.platform,spec.target)).fetchall()
            for h,state,rid,detail,content in rows:
                if h==spec.fingerprint or content==spec.content_hash:
                    return state,rid,detail
            if rows:
                _,state,rid,_,_=rows[0]
                receipt_only=state=="manual" and spec.platform=="vk" and spec.vk_write_only and spec.action=="replace"
                if (state!="done" and not receipt_only) or spec.action not in {"edit","replace"} or spec.old_id!=rid:
                    raise WelcomeError("prior_operation_requires_review")
            db.execute("INSERT INTO welcomes(platform,target,hash,state,remote_id,detail,content_hash) VALUES (?,?,?,'pending',NULL,NULL,?)",
                       (spec.platform,spec.target,spec.fingerprint,spec.content_hash))
            return "new",None,None
    def peek(self,spec):
        if not self.path.exists(): return None
        with closing(self.db()) as db:
            return db.execute("SELECT state,remote_id,detail FROM welcomes WHERE platform=? AND target=? AND (hash=? OR content_hash=?) ORDER BY rowid DESC LIMIT 1",
                (spec.platform,spec.target,spec.fingerprint,spec.content_hash)).fetchone()
    def latest(self,spec):
        if not self.path.exists():return None
        with closing(self.db()) as db:
            return db.execute("SELECT state,remote_id,detail,verified_hash FROM welcomes WHERE platform=? AND target=? ORDER BY rowid DESC LIMIT 1",
                              (spec.platform,spec.target)).fetchone()

    def change(self,spec,old,state,rid=None,detail=None,verified_hash=None):
        if verified_hash is not None and not valid_hash(verified_hash):raise WelcomeError("invalid_verified_hash")
        with closing(self.db()) as db,db:
            if db.execute("UPDATE welcomes SET state=?,remote_id=?,detail=?,verified_hash=COALESCE(?,verified_hash) WHERE platform=? AND target=? AND hash=? AND state=?",
                (state,rid,detail,verified_hash,spec.platform,spec.target,spec.fingerprint,old)).rowcount!=1:
                raise WelcomeError("journal_state_changed")
    def cancel_before_dispatch(self,spec):
        with closing(self.db()) as db,db:
            if db.execute("DELETE FROM welcomes WHERE platform=? AND target=? AND hash=? AND state='pending' AND remote_id IS NULL",
                (spec.platform,spec.target,spec.fingerprint)).rowcount!=1:
                raise WelcomeError("journal_state_changed")

def link_for(spec,rid):
    if not valid_id(rid): return ""
    if spec.platform == "tg": return f"https://t.me/ForestFair70/{rid}"
    if spec.platform == "vk": return f"https://vk.com/wall{VK_OWNER}_{rid}"
    return f"https://ok.ru/group/{OK_GROUP}/topic/{rid}"

def result(spec,status,rid=None,detail=None):
    return {"platform":spec.platform,"status":status,"id":rid,"url":link_for(spec,rid),"detail":detail}

async def deliver(spec,journal,adapter):
    if not valid_hash(spec.approval) or spec.fingerprint!=spec.approval:
        raise WelcomeError("approval_required")
    prior=journal.peek(spec)
    if prior:
        state,rid,detail=prior
        # Never dispatch a write on repeat, even if an earlier readback/pin failed.
        return result(spec,"already_done" if state in {"done","manual"} else "reconciliation_required",rid,detail or state)
    if spec.platform=="tg" and spec.old_id and (spec.old_id in spec.protected_review_ids
            or journal.is_review(spec.target,spec.old_id)):
        raise WelcomeError("protected_review_post")
    before=await adapter.preflight(spec)  # read only, retryable if unavailable
    state,rid,detail=journal.begin(spec)
    if state!="new":
        return result(spec,"already_done" if state in {"done","manual"} else "reconciliation_required",rid,detail or state)
    try:
        # Revalidate under reservation; no publication has been dispatched yet.
        if await adapter.preflight(spec)!=before:
            raise WelcomeError("remote_changed")
        prepared=await adapter.prepare(spec,before)  # local bytes or OK photo token
        if await adapter.preflight(spec)!=before:
            raise WelcomeError("remote_changed")
        # A final read-only cover check must be before dispatch. A failure
        # here is safe to retry; only the actual mutation enters uncertainty.
        final_check=getattr(adapter,"final_check",None)
        if final_check is not None:await final_check(spec,before,prepared)
        if spec.platform=="tg" and spec.old_id and journal.is_review(spec.target,spec.old_id):
            raise WelcomeError("protected_review_post")
    except Exception:
        journal.cancel_before_dispatch(spec)  # No post/edit dispatched; OK photo alone cannot post.
        raise
    try:
        rid=await adapter.write(spec,before,prepared)
        if not valid_id(rid) or (spec.action=="edit" and rid!=spec.old_id):
            raise WelcomeError("write_unconfirmed")
        if spec.platform=="tg" and (rid in spec.protected_review_ids or journal.is_review(spec.target,rid)):
            raise WelcomeError("protected_review_post")
    except Exception:
        # Uncertain publication is never replayed, even if the API returned an error.
        return result(spec,"reconciliation_required",None,"write_pending")
    try:
        journal.change(spec,"pending","acknowledged",rid,"readback_pending")
    except Exception:
        return result(spec,"reconciliation_required",rid,"journal_acknowledgement_failed")
    try:
        verification=await adapter.verify(spec,rid,before,prepared)
        if verification=="pinned":
            journal.change(spec,"acknowledged","done",rid,"pinned",getattr(adapter,"verified_hash",None))
            return result(spec,"complete",rid,"pinned")
        if verification=="manual":
            journal.change(spec,"acknowledged","done",rid,"manual_pin_required",getattr(adapter,"verified_hash",None))
            return result(spec,"published_pin_manual",rid,"manual_pin_required")
        if verification=="manual_unverified":
            # Official success receipt + ID is sufficient to stop resending.
            # Do not claim readback/pin verification, or permit a new revision.
            journal.change(spec,"acknowledged","manual",rid,"vk_readback_and_pin_manual")
            return result(spec,"published_pin_manual",rid,"vk_readback_and_pin_manual")
        if verification!="unpinned":
            raise WelcomeError("readback_unconfirmed")
        if spec.platform=="tg" and (rid in spec.protected_review_ids or journal.is_review(spec.target,rid)):
            raise WelcomeError("protected_review_post")
        journal.change(spec,"acknowledged","pin_pending",rid,"pin_pending")
        pin_result=await adapter.pin(spec,rid,before)
        if pin_result=="manual":
            journal.change(spec,"pin_pending","done",rid,"manual_pin_required",getattr(adapter,"verified_hash",None))
            return result(spec,"published_pin_manual",rid,"manual_pin_required")
        if await adapter.verify(spec,rid,before,prepared)!="pinned":
            raise WelcomeError("pin_readback_unconfirmed")
        journal.change(spec,"pin_pending","done",rid,"pinned",getattr(adapter,"verified_hash",None))
        return result(spec,"complete",rid,"pinned")
    except Exception:
        return result(spec,"reconciliation_required",rid,"readback_or_pin_pending")

def review_record(spec,projection):
    if not projection:return False
    if str(projection.get("id")) in spec.protected_review_ids:return True
    text=str(projection.get("text") or "").lower()
    return ("отзывы и впечатления" in text or "отзывы гостей" in text
            or ("поделиться" in text and "отзыв" in text)
            or text.startswith("отзывы"))

def note_review_post(sent_msg,env=None,root=ROOT):
    """Best-effort local registry only; never edits/sends/pins or changes review response."""
    env=os.environ if env is None else env
    if env.get("WELCOME_MODE","off")!="live":return
    if not sent_msg:return
    journal=Journal(env.get("WELCOME_DB",str(Path(root)/"welcome.sqlite3")))
    journal.register_review(str(sent_msg.chat.id),str(sent_msg.message_id),
                            str(sent_msg.message_thread_id) if getattr(sent_msg,"message_thread_id",None) else None)

def old_check(spec,projection):
    if spec.action=="create":
        if projection is not None:
            raise WelcomeError("existing_record_requires_review")
    elif projection is None or str(projection.get("id"))!=spec.old_id or ok.digest(projection)!=spec.old_hash:
        raise WelcomeError("old_record_changed")
def format_results(results):
    names={"complete":"Готово, закреплено","already_done":"Уже выполнено, повтор не отправлен",
          "published_pin_manual":"Опубликовано, закрепление требует отдельной проверки",
          "reconciliation_required":"Нужна сверка, повтор записи заблокирован",
          "blocked":"Остановлено до отправки поста","off":"Отключено","preview":"Предпросмотр, запись запрещена"}
    explanations={
        "vk_readback_and_pin_manual":"ID получен от VK; откройте ссылку и закрепите запись вручную",
        "manual_pin_required":"проверка закрепления вручную",
        "telegram_forum_thread_not_configured":"один раз выполните /posttg bind в нужной теме",
        "protected_review_topic":"тема отзывов защищена",
        "telegram_topic_binding_conflict":"привязка темы не совпадает с настройкой",
        "telegram_welcome_not_visible":"целевой приветственный пост недоступен для чтения",
        "vk_manual_baseline_required":"сначала подтвердите существующий пост и отсутствие дублей",
        "vk_user_access_required":"чтение VK недоступно; нужна одноразовая сверка для режима старого ключа",
        "vk_cover_not_verified":"обложка VK не подтверждена",
        "vk_cover_attestation_invalid":"привязка обложки VK не совпадает с утверждённым файлом",
        "previous_revision_needs_reconciliation":"нужна сверка предыдущей версии",
        "write_pending":"нет подтверждённого результата; повторная отправка запрещена",
        "pinned":""
    }
    lines=["Приветственные публикации:"]
    for row in results:
        detail=explanations.get(row.get("detail"),row.get("detail"))
        lines.append(LABEL[row["platform"]]+": "+names.get(row["status"],row["status"])
                     +(" | "+detail if detail else "")+("\n"+row["url"] if row.get("url") else ""))
    return "\n".join(lines)

async def run_selected(command,bot,vk_token,*,env=None,root=ROOT,adapter_factory=None,actor_id=None):
    """One bounded sequence: per-platform failure never skips another selected platform."""
    env=os.environ if env is None else env
    if command not in COMMANDS:raise WelcomeError("unknown_command")
    mode=env.get("WELCOME_MODE","off")
    if mode not in {"off","preview","live"}:raise WelcomeError("invalid_welcome_mode")
    # The authenticated administrator's command is the approval for the
    # deployed canonical template; no externally supplied per-command hash.
    if mode=="live" and (type(actor_id) is not int or str(actor_id)!=env.get("WELCOME_ADMIN_ID")
                         or not valid_id(str(actor_id))):
        raise WelcomeError("admin_command_required")
    rows=[]
    for platform in COMMANDS[command]:
        try:
            if mode=="off":
                rows.append({"platform":platform,"status":"off"});continue
            journal=Journal(env.get("WELCOME_DB",str(Path(root)/"welcome.sqlite3")))
            spec_env=env
            if platform=="tg":
                target=env.get("WELCOME_TG_CHAT_ID") or TG_GROUP_ID
                bound=journal.topic(target)
                configured=env.get("WELCOME_TG_THREAD_ID","")
                if bound and configured and bound!=configured:raise WelcomeError("telegram_topic_binding_conflict")
                if bound and not configured:
                    spec_env=dict(env,WELCOME_TG_THREAD_ID=bound,WELCOME_TG_EMPTY_THREAD_CONFIRMED="1")
            spec=load_spec(platform,spec_env,root)
            if platform=="tg" and journal.is_review_thread(spec.target,spec.thread_id):
                raise WelcomeError("protected_review_topic")
            if mode=="preview":
                rows.append(result(spec,"preview",detail=spec.fingerprint));continue
            # No credentials or connections for already finished / unresolved attempts.
            prior=journal.peek(spec)
            if prior:
                state,rid,detail=prior
                rows.append(result(spec,"already_done" if state in {"done","manual"} else "reconciliation_required",rid,detail or state))
                continue
            latest=journal.latest(spec)
            if latest:
                state,rid,detail,verified_hash=latest
                # A changed, independently deployed template is a new revision.
                # Reuse the last known welcome identity; never re-adopt an
                # arbitrary current pin or ask for per-command environment edits.
                if not valid_id(rid) or state not in {"done","manual"}:
                    rows.append(result(spec,"reconciliation_required",rid,detail or state));continue
                if platform=="vk" and spec.vk_write_only:
                    spec=replace(spec,action="replace",old_id=rid,old_hash="")
                elif state=="done" and valid_hash(verified_hash):
                    spec=replace(spec,action="edit",old_id=rid,old_hash=verified_hash)
                else:
                    rows.append(result(spec,"reconciliation_required",rid,"previous_revision_needs_reconciliation"));continue
            spec=replace(spec,approval=spec.fingerprint)
            if adapter_factory is not None:
                rows.append(await deliver(spec,journal,adapter_factory(platform,spec)));continue
            from welcome_adapters import Telegram,VK,OK,WelcomeOKClient
            if platform=="tg":
                rows.append(await deliver(spec,journal,Telegram(bot)));continue
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=25,connect=8),trust_env=False) as session:
                if platform=="vk":
                    # Existing VK token remains usable for other bot features;
                    # optional already-authorized user credential is never generated here.
                    adapter=VK(session,env.get("WELCOME_VK_USER_TOKEN") or vk_token)
                else:
                    # Reuse environment / DPAPI without modifying automatic blog mode.
                    settings=ok.Settings() if env is os.environ else ok.Settings(env)
                    settings.mode="live"
                    if settings.group!=OK_GROUP:raise WelcomeError("ok_wrong_group")
                    adapter=OK(WelcomeOKClient(session,settings,allow_write=True))
                rows.append(await deliver(spec,journal,adapter))
        except WelcomeError as exc:
            rows.append({"platform":platform,"status":"blocked","detail":exc.kind})
        except ok.OKError as exc:
            rows.append({"platform":platform,"status":"blocked","detail":exc.kind})
        except Exception as exc:
            # No raw bodies / arbitrary exception messages (may contain secrets).
            rows.append({"platform":platform,"status":"blocked","detail":type(exc).__name__})
    return rows

async def handle_command(message,bot,command,saved_id,vk_token,*,env=None,runner=None):
    """All four routes share exact authorization, including calls from channel posts."""
    if not authorized(message,saved_id,env):
        if str(getattr(getattr(message,"chat",None),"type",""))=="private":
            await message.answer("Команда доступна только администратору.")
        return
    if command=="posthelp":
        await bot.send_message(saved_id,HELP,parse_mode=None)
        return
    env=os.environ if env is None else env
    args=(getattr(message,"text","") or "").split()[1:]
    if args:
        if command=="posttg" and args==["bind"]:
            try:
                target=env.get("WELCOME_TG_CHAT_ID") or TG_GROUP_ID
                chat=getattr(message,"chat",None)
                if str(getattr(chat,"id",""))!=target or target!=TG_GROUP_ID:
                    raise WelcomeError("bind_in_forest_fair_group")
                thread=str(getattr(message,"message_thread_id",None) or "general") if getattr(message,"is_topic_message",False) else "general"
                thread="general" if thread=="1" else thread
                replied=getattr(message,"reply_to_message",None)
                j=Journal(env.get("WELCOME_DB",str(Path(ROOT)/"welcome.sqlite3")))
                topic_name=getattr(getattr(replied,"forum_topic_created",None),"name","")
                if replied and (j.is_review(target,str(replied.message_id)) or
                    "отзыв" in str(getattr(replied,"caption",None) or getattr(replied,"text","")).lower()
                    or "отзыв" in str(topic_name).lower()):
                    raise WelcomeError("protected_review_topic")
                if env.get("WELCOME_TG_THREAD_ID") and env["WELCOME_TG_THREAD_ID"]!=thread:
                    raise WelcomeError("telegram_topic_binding_conflict")
                j.bind_topic(target,thread)
                await bot.send_message(saved_id,"Тема приветствий сохранена: "+thread+". Публикаций не было. Теперь /posttg или /post.",parse_mode=None)
            except WelcomeError as exc:
                await bot.send_message(saved_id,"Привязка остановлена: "+exc.kind,parse_mode=None)
            return
        await bot.send_message(saved_id,HELP,parse_mode=None)
        return
    runner=run_selected if runner is None else runner
    try:
        rows=await runner(command,bot,vk_token,env=env,actor_id=saved_id)
        await bot.send_message(saved_id,format_results(rows),parse_mode=None,disable_web_page_preview=True)
    except WelcomeError as exc:
        await bot.send_message(saved_id,"Приветственные публикации остановлены: "+exc.kind,parse_mode=None)

def cli():
    """Offline approval manifest for a single configured platform; never contacts APIs."""
    import argparse
    parser=argparse.ArgumentParser(description="Offline welcome publication manifest (no network)")
    parser.add_argument("--manifest",choices=tuple(LABEL),required=True)
    arg=parser.parse_args()
    try:
        spec=load_spec(arg.manifest)
        print(json.dumps({"manifest":spec.payload(),"approval_hash":spec.fingerprint,
                          "read_only":True},ensure_ascii=False,indent=2))
    except WelcomeError as exc:
        print(json.dumps({"error":exc.kind}));raise SystemExit(2) from None
    except Exception as exc:
        print(json.dumps({"error":type(exc).__name__}));raise SystemExit(2) from None

if __name__=="__main__":
    cli()
