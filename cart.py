"""Persistent carts and authoritative pricing for storefront checkouts."""

import hashlib
import json
import re
from contextlib import contextmanager
from pathlib import Path
from uuid import UUID

from aiohttp import web

from auth_api import get_authenticated_session, get_bearer_session, validate_csrf_token


MAX_GRAMS = 100_000
MAX_LINES = 64
PRODUCT_ID = re.compile(r"[a-z0-9_]{1,64}")


class CartError(ValueError):
    def __init__(self, code, status=400, **extra):
        super().__init__(code)
        self.status = status
        self.payload = {"ok": False, "error": code, **extra}


def load_catalog():
    return json.loads(Path(__file__).with_name("order_catalog.json").read_text(encoding="utf-8"))


def round_ratio(numerator, denominator):
    return (2 * numerator + denominator) // (2 * denominator)


class Cart:
    """One cart inside an immediate SQLite transaction."""

    def __init__(self, conn, user_id, catalog):
        self.conn = conn
        self.user_id = user_id
        self.catalog = catalog
        row = conn.execute(
            "SELECT revision, items FROM shopping_carts WHERE user_id = ?", (user_id,)
        ).fetchone()
        self.revision, self.items = (row[0], json.loads(row[1])) if row else (0, {})

    def save(self, items):
        if items == self.items:
            return
        self.revision += 1
        self.items = items
        self.conn.execute(
            """INSERT INTO shopping_carts (user_id, revision, items) VALUES (?, ?, ?)
               ON CONFLICT(user_id) DO UPDATE SET revision=excluded.revision, items=excluded.items""",
            (self.user_id, self.revision, json.dumps(items, sort_keys=True)),
        )

    def view(self):
        lines = []
        for product_id, grams in sorted(self.items.items()):
            product = self.catalog.get(product_id, {})
            available = product.get("available", False) and grams >= product["minGrams"]
            lines.append({
                "id": product_id,
                "title": product.get("title"),
                "grams": grams,
                "available": available,
                "basePrice": product.get("basePrice"),
                "baseGrams": product.get("baseGrams"),
                "minGrams": product.get("minGrams"),
                "subtotal": round_ratio(product["basePrice"] * grams, product["baseGrams"])
                if available else None,
            })
        total = sum(line["subtotal"] or 0 for line in lines)
        return {
            "revision": self.revision,
            "items": lines,
            "goods_total": total,
            "discounted_total": round_ratio(total * 9, 10),
            "quote": hashlib.sha256(json.dumps(lines, sort_keys=True).encode()).hexdigest(),
        }

    def check_revision(self, revision):
        if type(revision) is not int or revision < 0:
            raise CartError("invalid_cart_revision")
        if revision != self.revision:
            raise CartError("cart_changed", 409, cart=self.view())

    def update(self, data):
        self.check_revision(data.get("revision"))
        if data.get("clear") is True:
            self.save({})
            return
        product_id = data.get("id")
        grams = data.get("grams")
        validate_line(product_id, grams)
        items = dict(self.items)
        if grams == 0:
            items.pop(product_id, None)
        else:
            product = self.catalog.get(product_id)
            if not product or not product["available"]:
                raise CartError("item_unavailable", 409, cart=self.view())
            if grams < product["minGrams"]:
                raise CartError("invalid_cart_weight")
            items[product_id] = grams
        if len(items) > MAX_LINES:
            raise CartError("invalid_cart_items")
        self.save(items)

    def merge(self, data):
        items = data.get("items")
        try:
            draft_id = str(UUID(data.get("draft_id", "")))
        except (ValueError, AttributeError, TypeError):
            raise CartError("invalid_cart_draft") from None
        if not isinstance(items, dict) or not 1 <= len(items) <= MAX_LINES:
            raise CartError("invalid_cart_items")
        for product_id, grams in items.items():
            validate_line(product_id, grams)
            if grams == 0:
                raise CartError("invalid_cart_weight")
        receipt = self.conn.execute(
            "INSERT OR IGNORE INTO shopping_cart_merges (draft_id, user_id) VALUES (?, ?)",
            (draft_id, self.user_id),
        )
        if not receipt.rowcount:
            return []
        merged = dict(self.items)
        skipped = []
        for product_id, grams in items.items():
            product = self.catalog.get(product_id)
            if not product:
                skipped.append(product_id)
                continue
            # These are bulk goods sold by weight, with one requested weight per SKU.
            merged[product_id] = max(merged.get(product_id, 0), grams)
        if len(merged) > MAX_LINES:
            raise CartError("invalid_cart_items")
        self.save(merged)
        return skipped

    def order_data(self, data):
        self.check_revision(data.get("revision"))
        view = self.view()
        if not view["items"]:
            raise CartError("cart_empty", 409, cart=view)
        if any(not line["available"] for line in view["items"]):
            raise CartError("item_unavailable", 409, cart=view)
        if data.get("quote") != view["quote"]:
            raise CartError("cart_price_changed", 409, cart=view)

        delivery = data.get("delivery")
        payment = data.get("payment_method")
        promo = data.get("promo")
        if (delivery not in ("courier", "pickup") or payment not in ("Переводом", "Наличными")
                or promo not in (None, "FOREST10")):
            raise CartError("invalid_order")
        goods = view["discounted_total"] if promo else view["goods_total"]
        delivery_cost = 500 if delivery == "courier" and goods < 5000 else 0
        return {
            "customer_name": order_field(data, "customer_name", 100) or "Гость приложения",
            "source": order_field(data, "source", 100) or "Веб-витрина",
            "items": [{key: line[key] for key in ("id", "title", "grams", "subtotal")}
                      for line in view["items"]],
            "promo": "FOREST10 (-10%)" if promo else "Нет",
            "goods_total": goods,
            "delivery_method": "Самовывоз" if delivery == "pickup" else "Курьер / Доставка",
            "delivery_cost": delivery_cost,
            "address": "Самовывоз (г. Томск)" if delivery == "pickup"
            else order_field(data, "address", 350, required=True),
            "phone": order_field(data, "phone", 40, required=True),
            "payment_method": payment,
            "comment": order_field(data, "comment", 500) or "Нет",
            "total": goods + delivery_cost,
        }


def validate_line(product_id, grams):
    if not isinstance(product_id, str) or not PRODUCT_ID.fullmatch(product_id):
        raise CartError("invalid_cart_item")
    if type(grams) is not int or not 0 <= grams <= MAX_GRAMS:
        raise CartError("invalid_cart_weight")


def order_field(data, key, max_length, *, required=False):
    value = data.get(key, "")
    if not isinstance(value, str) or len(value) > max_length or (required and not value.strip()):
        raise CartError("invalid_order")
    return value.strip()


def find_checkout(orders, user_id, revision):
    return next(
        (order for order in orders.values()
         if order.get("user_id") == user_id and order.get("cart_revision") == revision),
        None,
    )


@contextmanager
def open_cart(store, user_id, catalog, orders):
    with store._connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        cart = Cart(conn, user_id, catalog)
        # orders.json is the durable receipt. Recover if the process stopped
        # after replacing the order file but before committing the cart update.
        if cart.items and find_checkout(orders, user_id, cart.revision):
            cart.save({})
        yield cart
        conn.commit()


def session_user(request):
    store = request.app["auth_store"]
    session, auth_method = get_authenticated_session(request, store)
    if not session:
        raise CartError("unauthorized", 401)
    if auth_method == "cookie" and request.method not in ("GET", "HEAD", "OPTIONS"):
        if not validate_csrf_token(request, session):
            raise CartError("csrf_detected", 403)
    return int(session["user_id"])


async def json_object(request):
    try:
        data = await request.json()
    except (ValueError, UnicodeError):
        raise CartError("invalid_json") from None
    if not isinstance(data, dict):
        raise CartError("invalid_json")
    return data


def response(payload, cors, status=200):
    return web.json_response(payload, status=status, headers={**cors, "Cache-Control": "no-store"})
