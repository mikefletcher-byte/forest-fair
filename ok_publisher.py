"""Independent, opt-in OK REST publishing. Never log credentials, bodies or upload URLs."""
import argparse
import asyncio
import hashlib
import json
import logging
import os
import re
import sqlite3
import time
from contextlib import closing
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlsplit

import aiohttp

API = "https://api.ok.ru/fb.do"
READ = {"market.getCatalogsByGroup", "market.getProducts", "market.getByIds", "market.getByCatalog", "users.hasAppPermission"}
WRITE = {"mediatopic.post", "photosV2.getUploadUrl", "market.add", "market.edit", "market.setStatus"}
RETRY_CODES = {2, 7, 8, 9, 500}
AUTH_CODES = {10, 101, 102, 103, 104, 200, 453, 514}
MAX_PHOTO = 10 * 1024 * 1024
ROOT = Path(__file__).resolve().parent
TEA_LINK = "https://forest-fair.ru/catalog/chay/"
POST_APPROVAL_VERSION = 2


class OKError(Exception):
    """Only fixed labels and numeric codes, never raw exception text."""
    def __init__(self, kind, code=None):
        self.kind, self.code = kind, code
        super().__init__(kind if code is None else f"{kind}:{code}")


def compact(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def digest(value):
    return hashlib.sha256(compact(value).encode("utf-8")).hexdigest()


def md5(value):
    return hashlib.md5(value.encode("utf-8"), usedforsecurity=False).hexdigest()


def signed_fields(method, params, public_key, token, app_secret):
    reserved = {"method", "application_key", "format", "__online", "access_token", "session_key", "sig"}
    if reserved.intersection(params):
        raise OKError("reserved_parameter")
    data = {"method": method, "application_key": public_key, "format": "json", "__online": "false"}
    data.update({k: str(v) for k, v in params.items()})
    secret = md5(token + app_secret)
    data["sig"] = md5("".join(f"{key}={data[key]}" for key in sorted(data)) + secret)
    data["access_token"] = token
    return data


def valid_group(group):
    return isinstance(group, str) and re.fullmatch(r"[1-9][0-9]*", group) is not None


def photo_mime(data):
    """Use actual JPEG/PNG bytes, not a possibly misleading file extension."""
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg", ".jpg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png", ".png"
    raise OKError("invalid_photo_format")


def valid_upload_url(url):
    """Allow only verified OK upload destinations; never expose a signed URL."""
    if not isinstance(url, str) or not url or any(
            ord(ch) < 33 or ord(ch) == 127 or ch == "\\" or ch.isspace() for ch in url):
        return False
    try:
        u = urlsplit(url)
        host = u.hostname or ""
        port = u.port
        # Exact ASCII authority prevents parser disagreement (userinfo, percent
        # escapes, empty ports, trailing dots, IPv6 and ambiguous spellings).
        if (u.scheme != "https" or u.username is not None or u.password is not None
                or port not in (None, 443) or "#" in url
                or not re.fullmatch(r"[a-z0-9]+(?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9]+(?:[a-z0-9-]*[a-z0-9])?)*", host)
                or u.netloc.lower() not in (host, host + ":443")):
            return False
        # iugp.okcdn.ru was returned by authenticated OK photosV2.getUploadUrl;
        # DNS/TLS and RIPE AS47764 verified. Do not allow arbitrary okcdn.ru hosts.
        return host == "iugp.okcdn.ru" or any(
            host == d or host.endswith("." + d) for d in ("ok.ru", "odnoklassniki.ru", "mycdn.me"))
    except (ValueError, UnicodeError):
        return False


class Settings:
    def __init__(self, env=None):
        explicit_env = env is not None
        env = os.environ if env is None else env
        self.use_local_vault = (not explicit_env and os.name == "nt"
                                and env.get("OK_PUBLISHER_USE_LOCAL_VAULT", "1") != "0")
        self.mode = env.get("OK_PUBLISHER_MODE", "off")
        self.group = env.get("OK_PUBLISHER_GROUP_ID", "") or ("70000062509587" if self.use_local_vault else "")
        self.public = env.get("OK_PUBLISHER_APPLICATION_KEY", "")
        self.token = env.get("OK_PUBLISHER_ACCESS_TOKEN", "")
        self.secret = env.get("OK_PUBLISHER_APPLICATION_SECRET", "")
        self.credential_source = "environment" if all((self.public,self.token,self.secret)) else None
        self.db = Path(env.get("OK_PUBLISHER_DB", str(ROOT / "ok_publisher.sqlite3")))
        self.approved = {v.strip() for v in env.get("OK_PUBLISHER_APPROVED_POSTS", "").split(",") if re.fullmatch(r"[a-f0-9]{64}", v.strip())}
        self.preview = Path(env.get("OK_PUBLISHER_PREVIEW_DIR", str(ROOT / "ok_previews")))
        if self.mode not in {"off", "dry-run", "live"}:
            raise OKError("invalid_mode")

    def require_credentials(self):
        # No disk decryption for off/offline paths; never mix partial environment
        # credentials with a stored profile. Linux retains env-only behavior.
        if self.use_local_vault and not any((self.public,self.token,self.secret)):
            from local_secret_store import load_ok_profile, VaultError
            try:
                values=load_ok_profile()
            except VaultError as exc:
                raise OKError("local_vault_"+exc.kind) from None
            self.public=values["application_key"]
            self.token=values["access_token"]
            self.secret=values["application_secret_key"]
            self.credential_source="dpapi_current_user"
        if not (valid_group(self.group) and self.public and self.token and self.secret):
            raise OKError("missing_configuration")


class Client:
    read_methods = READ
    write_methods = WRITE
    def __init__(self, session, settings, *, allow_write=False, sleep=asyncio.sleep):
        self.session = session
        self.settings = settings
        self.allow_write = allow_write and settings.mode == "live"
        self.sleep = sleep

    async def call(self, method, **params):
        if method not in self.read_methods and (method not in self.write_methods or not self.allow_write):
            raise OKError("write_disabled")
        self.settings.require_credentials()
        data = signed_fields(method, params, self.settings.public, self.settings.token, self.settings.secret)
        for attempt in range(3 if method in self.read_methods else 1):
            try:
                async with self.session.post(API, data=data, allow_redirects=False) as response:
                    if response.status == 429 or response.status >= 500:
                        raise OKError("temporary_http", response.status)
                    if response.status != 200:
                        raise OKError("auth" if response.status in (401, 403) else "http", response.status)
                    header = response.headers.get("invocation-error", "")
                    if header.isdecimal() and len(header) <= 6 and int(header):
                        code = int(header)
                        raise OKError("auth" if code in AUTH_CODES else "api", code)
                    try:
                        value = await response.json(content_type=None)
                    except (ValueError, UnicodeError):
                        raise OKError("invalid_response") from None
                    if isinstance(value, dict) and "error_code" in value:
                        raw = value["error_code"]
                        code = int(raw) if str(raw).isdecimal() and len(str(raw)) <= 6 else None
                        raise OKError("auth" if code in AUTH_CODES else "api", code)
                    return value
            except (aiohttp.ClientError, asyncio.TimeoutError, OSError):
                error = OKError("network")
            except OKError as exc:
                error = exc
            retry = error.kind in {"network", "temporary_http"} or error.code in RETRY_CODES
            if method not in self.read_methods or not retry or attempt == 2:
                raise error from None
            await self.sleep(2 ** attempt)
        raise OKError("network")

    async def photo(self, path, *, expected_hash=None):
        if not self.allow_write:
            raise OKError("write_disabled")
        path = Path(path)
        if path.suffix.lower() not in {".jpg", ".jpeg", ".png"} or not path.is_file():
            raise OKError("invalid_photo")
        if not 0 < path.stat().st_size <= MAX_PHOTO:
            raise OKError("photo_size")
        # Hash the very bytes that will be sent; no file changes between approval and upload.
        data = path.read_bytes()
        if len(data) > MAX_PHOTO or (expected_hash and hashlib.sha256(data).hexdigest() != expected_hash):
            raise OKError("photo_changed")
        mime, suffix = photo_mime(data)
        value = await self.call("photosV2.getUploadUrl", gid=self.settings.group, count=1)
        if not isinstance(value, dict) or not isinstance(value.get("upload_url"), str):
            raise OKError("invalid_upload_response")
        url = value["upload_url"]
        if not valid_upload_url(url):
            raise OKError("invalid_upload_host")
        form = aiohttp.FormData()
        form.add_field("pic1", data, filename="photo" + suffix, content_type=mime)
        try:
            async with self.session.post(url, data=form, allow_redirects=False) as response:
                if response.status != 200:
                    raise OKError("upload_http", response.status)
                result = await response.json(content_type=None)
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError, OSError):
            raise OKError("upload_failed") from None
        photos = result.get("photos") if isinstance(result, dict) else None
        if not isinstance(photos, dict) or len(photos) != 1:
            raise OKError("invalid_upload_response")
        item = next(iter(photos.values()))
        token = item.get("token") if isinstance(item, dict) else None
        if not isinstance(token, str) or not token:
            raise OKError("invalid_upload_token")
        # No photosV2.commit for group topics or market products.
        return token


class Ledger:
    """Separate SQLite state. Reserve before external write; ambiguous results never retry automatically."""
    def __init__(self, path):
        self.path = Path(path)

    def connect(self):
        db = sqlite3.connect(self.path, timeout=5)
        db.execute("PRAGMA busy_timeout=5000")
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA synchronous=FULL")
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE IF NOT EXISTS operations (key TEXT PRIMARY KEY, state TEXT NOT NULL, remote_id TEXT, created INTEGER NOT NULL)")
        db.execute("""CREATE TABLE IF NOT EXISTS products (
            group_id TEXT NOT NULL, sku TEXT NOT NULL, remote_id TEXT NOT NULL,
            fingerprint TEXT NOT NULL, status TEXT NOT NULL, expires INTEGER NOT NULL,
            revision INTEGER NOT NULL DEFAULT 0, closed_by_sync INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY(group_id,sku), UNIQUE(group_id,remote_id))""")
        # Migrate only this independent ledger. Older CLOSED rows have no reliable
        # provenance and are deliberately NOT considered closed by the synchronizer.
        columns = {row[1] for row in db.execute("PRAGMA table_info(products)")}
        if "revision" not in columns:
            db.execute("ALTER TABLE products ADD COLUMN revision INTEGER NOT NULL DEFAULT 0")
        if "closed_by_sync" not in columns:
            db.execute("ALTER TABLE products ADD COLUMN closed_by_sync INTEGER NOT NULL DEFAULT 0")
        db.commit()
        return db

    def reserve(self, key):
        with closing(self.connect()) as db, db:
            return db.execute("INSERT OR IGNORE INTO operations VALUES (?, 'pending', NULL, ?)",
                              (key, int(time.time()))).rowcount == 1

    def finish(self, key, remote_id):
        with closing(self.connect()) as db, db:
            db.execute("UPDATE operations SET state='done', remote_id=? WHERE key=? AND state='pending'",
                       (remote_id, key))

    def pending(self, key):
        with closing(self.connect()) as db:
            return db.execute("SELECT state FROM operations WHERE key=?", (key,)).fetchone()

    def read_only(self):
        return sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)

    def products(self, gid):
        if not self.path.exists():
            return {}
        with closing(self.read_only()) as db:
            columns = {row[1] for row in db.execute("PRAGMA table_info(products)")}
            version = "revision" if "revision" in columns else "0"
            provenance = "closed_by_sync" if "closed_by_sync" in columns else "0"
            return {r[0]: {"remote_id": r[1], "fingerprint": r[2], "status": r[3],
                           "estimated_expires_at": r[4], "revision": r[5], "closed_by_sync": bool(r[6])}
                    for r in db.execute(f"SELECT sku,remote_id,fingerprint,status,expires,{version},{provenance} FROM products WHERE group_id=?", (gid,))}

    def reserve_product(self, gid, sku, revision, row_hash):
        """One durable reservation per intended revision, regardless of wall clock.
        A pending old or new operation for this SKU always blocks another attempt.
        """
        prefix = f"market:{gid}:{sku}:"
        key = f"{prefix}v2:{revision}:{row_hash}"
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            prior = db.execute("SELECT revision FROM products WHERE group_id=? AND sku=?", (gid, sku)).fetchone()
            if (prior[0] if prior else 0) != revision:
                raise OKError("stale_product_revision")
            if db.execute("SELECT 1 FROM operations WHERE substr(key,1,?)=? AND state='pending'",
                          (len(prefix), prefix)).fetchone():
                return None
            if not db.execute("""INSERT INTO operations VALUES (?, 'pending', NULL, ?)
                              ON CONFLICT(key) DO UPDATE SET state='pending', remote_id=NULL, created=excluded.created
                              WHERE operations.state='cancelled'""",
                              (key, int(time.time()))).rowcount:
                return None
            return key

    def cancel_product_before_write(self, key):
        """Only the live caller that has NOT dispatched a card write may call this.
        Photo upload tokens alone cannot create a product. Keep the cancelled
        reservation for audit and allow a fresh, revalidated plan to reserve again.
        Never clear pending after a dispatched/uncertain card write.
        """
        with closing(self.connect()) as db, db:
            if not db.execute("UPDATE operations SET state='cancelled' WHERE key=? AND state='pending' AND remote_id IS NULL",
                              (key,)).rowcount:
                raise OKError("reservation_not_pending")

    def complete_product(self, key, gid, sku, remote_id, fingerprint, status, estimate, revision, *, closed_by_sync=False):
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            pending = db.execute("SELECT state FROM operations WHERE key=?", (key,)).fetchone()
            prior = db.execute("SELECT revision,remote_id FROM products WHERE group_id=? AND sku=?", (gid, sku)).fetchone()
            if pending != ("pending",) or (prior[0] if prior else 0) != revision:
                raise OKError("stale_product_revision")
            if prior and prior[1] != remote_id:
                raise OKError("remote_identity_mismatch")
            # UNIQUE(group_id,remote_id) prevents assigning a second SKU to the same ID.
            db.execute("""INSERT INTO products(group_id,sku,remote_id,fingerprint,status,expires,revision,closed_by_sync)
                VALUES(?,?,?,?,?,?,?,?)
                ON CONFLICT(group_id,sku) DO UPDATE SET remote_id=excluded.remote_id,
                fingerprint=excluded.fingerprint,status=excluded.status,expires=excluded.expires,
                revision=excluded.revision,closed_by_sync=excluded.closed_by_sync""",
                       (gid, sku, remote_id, fingerprint, status, estimate, revision + 1, int(closed_by_sync)))
            db.execute("UPDATE operations SET state='done', remote_id=? WHERE key=? AND state='pending'",
                       (remote_id, key))


class PlainText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
    def handle_data(self, data):
        self.parts.append(data)
    def handle_starttag(self, tag, attrs):
        if tag in {"p", "br", "li", "div"}:
            self.parts.append("\n")
    def handle_endtag(self, tag):
        if tag in {"p", "div", "li"}:
            self.parts.append("\n")


def blog_cover_dirs():
    # The same established vkpict sources as the bot, excluding the legacy
    # fallback to product Pictures. No arbitrary path or environment override.
    if os.name == "nt":
        return (ROOT / "vkpict", Path(r"E:\forest_bot\vkpict"))
    return (ROOT / "vkpict", Path("/root/vkpict"), Path("/root/forest_bot/vkpict"))


def is_blog_cover(photo):
    if not photo:
        return False
    try:
        path = Path(photo)
        if path.is_symlink() or path.suffix.lower() not in {".jpg", ".jpeg", ".png"} or "logo" in path.name.lower():
            return False
        real = path.resolve(strict=True)
        if real.parent not in {root.resolve() for root in blog_cover_dirs()}:
            return False
        if not real.is_file() or not 0 < real.stat().st_size <= MAX_PHOTO:
            return False
        with real.open("rb") as stream:
            photo_mime(stream.read(8))
        return True
    except (OSError, ValueError, OKError):
        return False


def blog_preview(article, photo=None, *, group=None):
    """Reuse the generated article, but only expose tea-safe external links, never the mixed storefront."""
    # Remove the existing mixed-store footer, but only its known link and promo format.
    article = re.sub(r"""\s*🛒?\s*<a\s+href=['"](?:https://t\.me/ForestFairTomsk_bot\?start=shop|https://forest-fair\.ru/?)\s*['"]>[^<]*</a>\s*\([^\n]*FOREST10[^\n]*\)\.?\s*$""", "", article, flags=re.I)
    parser = PlainText()
    parser.feed(article)
    text = re.sub(r"https?://[^\s<>]+", "", "".join(parser.parts))
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    if not text or len(text) > 4000:
        raise OKError("invalid_post_length")
    # Conservative rejection before review; the exact text/image hash is additionally owner-approved.
    if re.search(r"мухомор|псилоциб|психотроп|наркот|микродоз|галлюцин|пантерн|противопаразит|лечени|исцел|лечеб|целеб|иммунитет|промокод|онлайн.витрин", text, re.I):
        raise OKError("content_requires_review")
    if not re.search(r"чай|чая|ча[её]м|пу[эе]р|габа|габба|gaba", text, re.I):
        raise OKError("not_tea_content")
    image = None
    if photo:
        path = Path(photo)
        if is_blog_cover(path):
            path = path.resolve(strict=True)
            image = {"path": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
        elif path.name in {"gaba_tea.jpg", "gaba_topaz.jpg", "gaba_diamond.jpg", "puer_tea.jpg", "puer_xiatuo.jpg"} and path.is_file() and path.stat().st_size <= MAX_PHOTO:
            # Backward compatibility for already-supported reviewed posts;
            # new scheduled/manual blog commands never select these pictures.
            image = {"path": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
    preview = {"text": text, "link": TEA_LINK, "photo": image}
    if group is not None:
        if not valid_group(group):
            raise OKError("invalid_group")
        preview.update(approval_version=POST_APPROVAL_VERSION, group_id=group)
    return preview


def post_hash(preview):
    # v1 digests were not tied to a destination. They MUST NOT be upgraded implicitly.
    if (not isinstance(preview, dict) or type(preview.get("approval_version")) is not int
            or preview["approval_version"] != POST_APPROVAL_VERSION
            or not valid_group(preview.get("group_id"))):
        raise OKError("legacy_or_invalid_post_approval")
    return digest({"domain": "ok-rest-group-post/v2", "group_id": preview["group_id"],
                   "text": preview["text"], "link": preview["link"],
                   "photo": (preview["photo"] or {}).get("sha256")})


async def send_blog(client, ledger, preview):
    if not isinstance(preview, dict) or preview.get("group_id") != client.settings.group:
        return "review_required"
    try:
        fingerprint = post_hash(preview)
    except OKError:
        return "review_required"
    if preview.get("link") != TEA_LINK or blog_preview(preview["text"])["text"] != preview["text"]:
        raise OKError("invalid_reviewed_post")
    if not client.allow_write or fingerprint not in client.settings.approved:
        return "review_required"
    client.settings.require_credentials()
    key = f"post:{client.settings.group}:{digest({'text': ' '.join(preview['text'].split()), 'link': preview['link']})}"
    if not ledger.reserve(key):
        return "duplicate_or_pending"
    media = [{"type": "text", "text": preview["text"]}]
    if preview["photo"]:
        p = preview["photo"]
        token = await client.photo(p["path"], expected_hash=p["sha256"])
        media.append({"type": "photo", "list": [{"id": token}]})
    media.append({"type": "link", "url": preview["link"]})
    response = await client.call("mediatopic.post", type="GROUP_THEME", gid=client.settings.group,
                                 attachment=compact({"media": media}))
    if not isinstance(response, str) or not response.isdecimal() or response == "0":
        raise OKError("unconfirmed_post")
    ledger.finish(key, response)
    return "published"


async def publish_ok_blog(article, photo=None, *, env=None):
    """Called after TG/VK. No network or state when off. Send at most one reviewed post per invocation."""
    try:
        settings = Settings(env)
        if settings.mode == "off":
            return "off"
        try:
            preview = blog_preview(article, photo, group=settings.group)
            fingerprint = post_hash(preview)
            settings.preview.mkdir(parents=True, exist_ok=True)
            out = settings.preview / ("post-" + fingerprint + ".json")
            out.write_text(compact(preview), encoding="utf-8")
        except OKError as exc:
            logging.info("OK Publisher preview skipped: %s", exc)
        if settings.mode != "live" or not settings.approved:
            return "review_required"
        # Earlier reviewed previews can be delivered automatically at the next scheduler tick.
        # The v2 hash binds the target group, text, link, and image content.
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=25, connect=8)) as session:
            client, ledger = Client(session, settings, allow_write=True), Ledger(settings.db)
            for approved in sorted(settings.approved):
                path = settings.preview / ("post-" + approved + ".json")
                if not path.is_file() or path.stat().st_size > 100_000:
                    continue
                candidate = json.loads(path.read_text(encoding="utf-8"))
                try:
                    if candidate.get("group_id") != settings.group or post_hash(candidate) != approved:
                        continue
                except (OKError, AttributeError, KeyError, TypeError):
                    continue
                result = await send_blog(client, ledger, candidate)
                if result == "published":
                    return result
        return "review_required_or_duplicate"
    except OKError as exc:
        logging.warning("OK Publisher: %s", exc)
        return "skipped"
    except Exception as exc:
        logging.warning("OK Publisher failed (%s)", type(exc).__name__)
        return "failed"


def automatic_blog_preview(article, photo, *, group):
    """Policy for unattended tea-culture articles; skip ambiguous/non-tea material."""
    preview = blog_preview(article, photo, group=group)
    text = preview["text"]
    # A standalone tea term, not e.g. "случай". This conservative filter
    # screens obvious medical/other-product claims, not a moderation guarantee.
    if not re.search(r"(?<!\w)(?:ча(?:й\w*|я|ю|ем|ём|е|и|ёв|ев)|пу[эе]р\w*|габб?а\w*|gaba)(?!\w)", text, re.I):
        raise OKError("automatic_content_requires_review")
    if re.search(r"гриб|лисич|ежов|трав|дикорос|сбор|саган|доз|здоров|болез|снижа|повыша|кортизол|нейро|антиокс|профилак|лекар|терап|эффект|лечит|лечат|лечить|давлен|сердц|токсин|стресс|концентрац|памяти|сон\b|сна\b|энерг|бодр|тонус|улучш|полезн|цен[ауы]|рубл|₽|в наличии|нет в наличии|купить|заказ|скидк|[*#]|\bwww\.", text, re.I):
        raise OKError("automatic_content_requires_review")
    return preview


def render_blog_html(preview):
    """Self-contained local preview, with escaped plain text and verified image."""
    import base64
    from html import escape
    fingerprint = post_hash(preview)
    photo = ""
    if preview["photo"]:
        item = preview["photo"]
        data = Path(item["path"]).read_bytes()
        if len(data) > MAX_PHOTO or hashlib.sha256(data).hexdigest() != item["sha256"]:
            raise OKError("preview_photo_changed")
        mime, _ = photo_mime(data)
        photo = '<img alt="Фото статьи" src="data:' + mime + ';base64,' + base64.b64encode(data).decode("ascii") + '">'
    return ('<!doctype html><html lang="ru"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">'
            '<title>Forest Fair | Предпросмотр ОК</title><style>body{background:#eff1ea;color:#273d31;font:17px/1.6 system-ui;margin:0;padding:24px}main{max-width:680px;margin:auto;background:white;border-radius:20px;padding:24px}img{width:100%;height:auto;border-radius:12px}p{white-space:pre-wrap}small{overflow-wrap:anywhere;display:block;color:#626e64}a{color:#31583c}</style>'
            '<main><small>Предпросмотр • без публикации • группа ' + escape(preview["group_id"]) + '</small>'
            '<h1>Forest Fair · Лесной блог</h1>' + photo + '<p>' + escape(preview["text"]) + '</p>'
            '<a href="' + escape(preview["link"], quote=True) + '">Чайный каталог Forest Fair</a>'
            '<small>SHA-256: ' + fingerprint + '</small></main></html>')


def automatic_cover_approved(preview, source):
    """One-time, group-scoped approval of exact shared vkpict image bytes."""
    group, separator, hashes = source.get("OK_PUBLISHER_AUTO_BLOG_COVER_APPROVALS", "").partition(":")
    values = hashes.split(",")
    if (not separator or not valid_group(group) or group != preview.get("group_id")
            or not values or not all(re.fullmatch(r"[a-f0-9]{64}", v) for v in values)):
        return False
    return bool(preview.get("photo") and preview["photo"].get("sha256") in values)


async def publish_scheduled_ok_blog(article, photo=None, *, env=None):
    """Only the current cycle may be sent; never drain stale approved files."""
    try:
        settings = Settings(env)
        if settings.mode == "off":
            return "off"
        source = os.environ if env is None else env
        automatic = source.get("OK_PUBLISHER_AUTO_BLOG") == "1"
        if automatic:
            # Preserve the availability gate, but never substitute product
            # pictures for the existing shared blog-cover rotation.
            from cart import load_catalog
            catalog = load_catalog()
            if not any(catalog.get(sku, {}).get("available") is True
                       for sku in ("gaba_tea", "gaba_topaz", "gaba_diamond", "puer_tea", "puer_xiatuo")):
                return "skipped"
        if photo is not None and not is_blog_cover(photo):
            raise OKError("invalid_blog_cover")
        preview = (automatic_blog_preview if automatic else blog_preview)(
            article, photo, group=settings.group)
        if photo is not None and not preview.get("photo"):
            raise OKError("missing_blog_cover")
        fingerprint = post_hash(preview)
        settings.preview.mkdir(parents=True, exist_ok=True)
        (settings.preview / ("post-" + fingerprint + ".json")).write_text(
            compact(preview), encoding="utf-8")
        (settings.preview / ("post-" + fingerprint + ".html")).write_text(
            render_blog_html(preview), encoding="utf-8")
        if settings.mode != "live":
            return "review_required"
        if automatic:
            # Never publish an unattended article without its cover. An
            # explicitly reviewed whole post still works; otherwise only the
            # reviewed bytes for this exact group may authorize the live post.
            if not preview["photo"] or (fingerprint not in settings.approved
                                        and not automatic_cover_approved(preview, source)):
                return "review_required"
            settings.approved.add(fingerprint)
        if fingerprint not in settings.approved:
            return "review_required"
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=25, connect=8)) as session:
            return await send_blog(Client(session, settings, allow_write=True),
                                   Ledger(settings.db), preview)
    except OKError as exc:
        logging.warning("Scheduled OK blog: %s", exc)
        return "skipped"
    except Exception as exc:
        logging.warning("Scheduled OK blog failed (%s)", type(exc).__name__)
        return "failed"


async def cli(args):
    settings = Settings()
    if args.preview_file:
        # Explicit local input; no API call or DB.
        path = Path(args.preview_file)
        if path.stat().st_size > 100_000:
            raise OKError("input_too_large")
        preview = blog_preview(path.read_text(encoding="utf-8"), args.photo, group=settings.group)
        if args.photo and preview["photo"] is None:
            raise OKError("invalid_photo")
        fingerprint = post_hash(preview)
        settings.preview.mkdir(parents=True, exist_ok=True)
        (settings.preview / ("post-" + fingerprint + ".json")).write_text(compact(preview), encoding="utf-8")
        print(compact({"hash": fingerprint, "preview": preview}))
        return
    fingerprint = args.send_approved
    if settings.mode != "live" or fingerprint not in settings.approved:
        raise OKError("approval_required")
    path = settings.preview / ("post-" + fingerprint + ".json")
    if not path.is_file() or path.stat().st_size > 100_000:
        raise OKError("invalid_preview")
    candidate = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(candidate, dict) or candidate.get("group_id") != settings.group or post_hash(candidate) != fingerprint:
        raise OKError("preview_changed")
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=25, connect=8)) as session:
        print(await send_blog(Client(session, settings, allow_write=True), Ledger(settings.db), candidate))


def main():
    parser = argparse.ArgumentParser(description="OK-only post preview or exact approved delivery")
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--preview-file", help="Local UTF-8 reviewed article input; no network")
    action.add_argument("--send-approved", metavar="APPROVED_POST_HASH", help="Requires explicit live mode and approved hash")
    parser.add_argument("--photo", help="Local allowed photo for preview only")
    args = parser.parse_args()
    if args.photo and not args.preview_file:
        parser.error("--photo is only allowed together with --preview-file")
    try:
        asyncio.run(cli(args))
    except OKError as exc:
        print(f"OK Publisher: {exc}")
        raise SystemExit(2) from None
    except Exception as exc:
        print(f"OK Publisher failed ({type(exc).__name__})")
        raise SystemExit(2) from None


if __name__ == "__main__":
    main()
