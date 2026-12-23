"""Static HTML for the food catalog. Checkout stays in the existing PWA."""
import json
import re
from html import escape as esc

from categories import GABA, PUER, GUIDES, ITEMS, SECTIONS, MUSHROOMS

PHONE = "+7 (996) 636-45-66"
TEL = "+79966364566"
VK = "https://vk.ru/forestfair70"
TELEGRAM = "https://t.me/ForestFair70"
STREET = "мкр. Путеец, Сосновый пер., д. 2"
TOWN = "Зональная Станция"
ADDRESS = f"Томская область, Томский район, пос. {TOWN}, {STREET}"
HOURS = "Ежедневно с 10:00 до 22:00"
LAT, LON = 56.431874, 85.0053231
MAP = f"https://yandex.ru/maps/?pt={LON},{LAT},pm2rdm&z=18"
GOOGLE = f"https://www.google.com/maps/search/?api=1&query={LAT},{LON}"
EMAIL = "forest-fair@mail.ru"
SHIPPING = "Доставка по Томску и России — 500 ₽ за заказ. От 5 000 ₽ — бесплатно."
SERVICES = "СДЭК, Почта России и Ozon"
ROUTES = f"По Томску развозим заказы сами. В другие города отправляем через {SERVICES}."
RETURNS = f'По вопросам возврата напишите на <a style="color:inherit" href="mailto:{EMAIL}">{EMAIL}</a>. Укажите номер заказа и опишите ситуацию.'
HOME_TITLE = "Forest Fair — чай и сибирские дикоросы в Томске"
HOME_DESC = "Купить чай ГАБА, пуэр, свежие лисички и таёжные травы в Forest Fair. Самовывоз по звонку в пос. Зональная Станция. Доставка по России от 5 000 ₽ бесплатно."


def jsonld(data):
    payload = json.dumps(data, ensure_ascii=False, separators=(",", ":")).replace("<", "\\u003c")
    return f'<script type="application/ld+json">{payload}</script>'


def shipping_service(base):
    def condition(price, **limits):
        return {
            "@type": "ShippingConditions",
            "shippingDestination": {"@type": "DefinedRegion", "addressCountry": "RU"},
            "orderValue": {"@type": "MonetaryAmount", "currency": "RUB", **limits},
            "shippingRate": {"@type": "MonetaryAmount", "currency": "RUB", "value": price},
        }

    return {"@type": "ShippingService", "@id": base + "/#shipping",
            "name": "Доставка по Томску и России",
            "shippingConditions": [condition(500, minValue=0, maxValue=4999.99),
                                   condition(0, minValue=5000)]}


def home_page(source, base):
    store = {
        "@context": "https://schema.org", "@type": "OnlineStore", "@id": base + "/#store",
        "name": "Forest Fair", "alternateName": "Лесная Ярмарка", "url": base + "/",
        "image": base + "/icon-512.png", "telephone": TEL, "sameAs": [VK, TELEGRAM],
        "areaServed": "Россия", "email": EMAIL, "logo": base + "/icon-512.png",
        "hasShippingService": shipping_service(base),
        "contactPoint": {"@type": "ContactPoint", "telephone": TEL, "contactType": "customer service",
                         "hoursAvailable": {"@type": "OpeningHoursSpecification",
                                            "dayOfWeek": ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"],
                                            "opens": "10:00", "closes": "22:00"}},
    }
    website = {"@context": "https://schema.org", "@type": "WebSite", "url": base + "/",
               "name": store["name"], "alternateName": store["alternateName"],
               "publisher": {"@id": store["@id"]}}
    parts = {
        "head": f'<title>{HOME_TITLE}</title>\n    <meta name="description" content="{HOME_DESC}">\n    {jsonld(store)}\n    {jsonld(website)}',
        "social": f'<meta property="og:title" content="{HOME_TITLE}">\n    <meta property="og:description" content="{HOME_DESC}">',
        "pickup": f'<p style="margin:0 0 12px;line-height:1.55">Самовывоз по предварительному звонку. <a style="color:inherit" href="{esc(MAP)}">{ADDRESS}</a>. {HOURS}. Позвоните по приезде, и мы вынесем заказ.<br><span id="shipping">{SHIPPING} {ROUTES}</span><br>{RETURNS}</p>',
    }
    newline = "\r\n" if "\r\n" in source else "\n"
    for key, block in parts.items():
        start, end = f"<!-- seo:{key} -->", f"<!-- /seo:{key} -->"
        if source.count(start) != 1 or source.count(end) != 1:
            raise ValueError(f"Check index.html markers for {key}")
        source = re.sub(start + ".*?" + end, lambda _: start + block.replace("\n", newline) + end,
                        source, flags=re.S)
    return source


def icon(symbol):
    return f'<svg aria-hidden="true" focusable="false"><use href="/assets/icons/forest.svg#{symbol}"></use></svg>'


def weight(g):
    return f"{g // 1000} кг" if g % 1000 == 0 else f"{g} г"


def money(p, grams=None):
    g = grams or p["baseGrams"]
    b = p["baseGrams"]
    # Match calcItemPrice, including half-rouble rounding.
    value = (2 * p["basePrice"] * g + b) // (2 * b)
    return f"{value:,}".replace(",", " ") + " ₽"


def path(key, info):
    return f'/products/{info[key]["slug"]}/'


def buy(key, grams=None):
    return f"/#buy-{key}" + (f"-{grams}" if grams else "")


def header():
    return f"""<header><div class="wrap bar">
    <a class="brand" href="/"><img src="/favicon.png" alt="" width="44" height="44"><span>Forest Fair<small>Лесная ярмарка</small></span></a>
    <nav aria-label="Меню"><a href="/catalog/chay/">Чай</a><a href="/catalog/dikorosy/">Дикоросы</a><a href="#delivery">Доставка</a></nav>
    <a class="phone" href="tel:{TEL}" aria-label="Позвонить {PHONE}">{icon('phone')}<span>{PHONE}</span></a>
    <a class="shop" href="/#catalogGrid">{icon('basket')}Витрина</a>
    </div></header>"""


def delivery(fresh):
    note = "Для свежих лисичек уточните возможность отправки перед заказом." if fresh else "Сроки и доступную службу уточните перед заказом."
    return f"""<section id="delivery" aria-label="Получение заказа">
    <div>{icon('home')}<h2>Самовывоз</h2><p>{ADDRESS}.</p>
    <p>Согласуйте время по телефону. Когда приедете, позвоните, и мы вынесем заказ.</p>
    <p><a href="{esc(MAP)}">Яндекс Карты</a> · <a href="{esc(GOOGLE)}">Google Карты</a></p></div>
    <div>{icon('delivery')}<h2>Доставка по Томску и России</h2><p>500 ₽ за заказ. От 5 000 ₽ — бесплатно.</p>
    <p>{ROUTES} {note}</p></div>
    <div>{icon('clock')}<h2>Связаться с нами</h2><p>{HOURS} по томскому времени.</p>
    <p><a href="tel:{TEL}">{PHONE}</a><br><a href="{VK}">ВКонтакте</a> · <a href="{TELEGRAM}">Telegram</a></p>
    <p>{RETURNS}</p></div>
    </section>"""


def shell(title, description, crumbs, image, body, data, base, fresh):
    url = base + crumbs[-1][1]
    items = [{"@type": "ListItem", "position": i, "name": label, "item": base + href}
             for i, (label, href) in enumerate(crumbs, 1)]
    trail = "".join(f'<a href="{href}">{esc(label)}</a>' for label, href in crumbs[:-1])
    bread = {"@context": "https://schema.org", "@type": "BreadcrumbList", "itemListElement": items}
    return f"""<!doctype html>
<html lang="ru">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{esc(title)}</title>
  <meta name="description" content="{esc(description)}">
  <meta name="robots" content="index,follow,max-image-preview:large">
  <link rel="icon" type="image/png" sizes="120x120" href="/favicon.png">
  <link rel="canonical" href="{url}">
  <meta property="og:type" content="{'product' if data['@type']=='Product' else 'website'}">
  <meta property="og:title" content="{esc(title)}">
  <meta property="og:description" content="{esc(description)}">
  <meta property="og:url" content="{url}">
  <meta property="og:image" content="{base}/{image}">
  <link rel="stylesheet" href="/seo-pages.css">
  {jsonld([data, bread])}
</head>
<body>
  {header()}
  <main class="wrap">
    <nav class="crumbs" aria-label="Путь по каталогу">{trail}<span aria-current="page">{esc(crumbs[-1][0])}</span></nav>
    {body}
    {delivery(fresh)}
  </main>
  <footer class="wrap"><a href="/">Forest Fair · Лесная ярмарка</a><a href="/#catalogGrid">Весь каталог {icon('arrow')}</a></footer>
</body>
</html>
"""


def trail(slug):
    s = SECTIONS[slug]
    previous = trail(s.parent) if s.parent else [("Главная", "/")]
    return previous + [(s.name, f"/catalog/{slug}/")]


def guide(slug, key=None):
    pairs = GUIDES[slug]
    if key in GABA + PUER:
        pairs = pairs[-1:]
    elif key and slug == "dikorosy":
        pairs = [pairs[0 if key == "taiga_herbs" else 1]]
    rows = "".join(f"<details><summary>{esc(q)}{icon('plus')}</summary><p>{esc(a)}</p></details>" for q, a in pairs)
    return f'<section class="guide" aria-label="Вопросы и ответы">{rows}</section>'


def stock(p):
    return '<span class="stock">В наличии</span>' if p["available"] else '<span class="stock out">Нет в наличии</span>'


def card(key, catalog, info, i):
    p, item = catalog[key], ITEMS[key]
    link = path(key, info)
    cta = f'<a class="btn" aria-label="Купить {item.name}" href="{buy(key)}">Купить {icon("arrow")}</a>' if p["available"] else ""
    return f"""<li class="tile">
      <a class="photo" href="{link}" aria-label="{item.name}"><img src="/assets/catalog/{key}.jpg" width="440" height="440" alt="{info[key]['alt']}" loading="{'eager' if i < 3 else 'lazy'}">{stock(p)}</a>
      <div class="copy"><h2><a href="{link}">{item.name}</a></h2><p>{item.short}</p>
      <div class="actions"><strong>{money(p)} <small>/ {weight(p['baseGrams'])}</small></strong>{cta}</div>
      </div></li>"""


def comparison(slug, catalog, info):
    """Compare real catalog entries using the same prices and weights as checkout."""
    headings = {
        "chay": "Сравнить ГАБА и пуэр",
        "gaba": "Сравнить чай ГАБА",
        "puer": "Сравнить пуэры",
        "lisichki": "Сравнить сорта лисичек",
    }
    if slug not in headings:
        return ""
    rows = []
    for key in SECTIONS[slug].products:
        item, product = ITEMS[key], catalog[key]
        status = "" if product["available"] else " · Нет в наличии"
        rows.append(
            f'<li><a href="{path(key, info)}">{esc(item.name)}</a>'
            f'<span>{esc(item.short)}</span>'
            f'<span class="compare-price">{money(product)} / {weight(product["baseGrams"])}{status}</span></li>'
        )
    return f"""<section class="comparison" id="compare" aria-labelledby="compare-title">
      <h2 id="compare-title">{headings[slug]}</h2>
      <ul>{''.join(rows)}</ul>
    </section>"""


def section_page(slug, catalog, info, base):
    s = SECTIONS[slug]
    first = s.products[0]
    meta = intro = s.intro
    title = f"Купить {s.heading[0].lower() + s.heading[1:]} — Forest Fair"
    if slug == "gaba":
        p = catalog[first]
        title = f"Купить чай ГАБА в Томске — {money(p)} за {weight(p['baseGrams'])} | Forest Fair"
        meta = f"Чай ГАБА (GABA) в Томске. Рубиновая, Топаз и Бриллиант. Фасовки {', '.join(map(weight, p['sizes']))}. Самовывоз и доставка по России."
        intro = s.intro.format(sizes=", ".join(map(weight, p["sizes"])))
    elif slug == "chay":
        def starting_price(keys):
            options = [catalog[k] for k in keys if catalog[k]["available"]]
            if not options:
                return "нет в наличии"
            p = min(options, key=lambda x: x["basePrice"])
            return f"от {money(p)} за {weight(p['baseGrams'])}"
        title = "Купить чай в Томске — ГАБА и пуэр с доставкой | Forest Fair"
        prices = f"Пуэр {starting_price(PUER)}, ГАБА {starting_price(GABA)}."
        meta = f"{prices} Закажите китайский и тайваньский чай с доставкой по Томску или самовывозом из Зональной Станции. От 5 000 ₽ доставим бесплатно."
        intro = f"{prices} {s.intro}"
    elif slug == "dikorosy":
        title = "Сибирские дикоросы в Томске — грибы и травяные сборы | Forest Fair"
    entries = [{"@type": "ListItem", "position": i, "url": base + path(k, info), "name": ITEMS[k].name}
               for i, k in enumerate(s.products, 1)]
    data = {"@context": "https://schema.org", "@type": "ItemList", "name": s.heading, "itemListElement": entries}
    cards = "\n".join(card(k, catalog, info, i) for i, k in enumerate(s.products))
    tabs = ("chay", "gaba", "puer") if slug in ("chay", "gaba", "puer") else ("dikorosy", "lisichki")
    links = "".join(f'<a href="/catalog/{k}/">{SECTIONS[k].heading}</a>' for k in tabs if k != slug)
    related = f'<nav class="related" aria-label="Другие разделы">{links}</nav>'
    tiles = f'<ul class="tiles {"pair" if len(entries)==2 else ""}">{cards}</ul>'
    catalog_blocks = (related, tiles) if slug == "chay" else (tiles, related)
    compare_nav = ('\n    <nav class="related compare-link" aria-label="Сравнение">'
                   '<a href="#compare">Сравнить варианты ↓</a></nav>'
                   if slug in ("chay", "gaba", "puer", "lisichki") else "")
    compare_section = comparison(slug, catalog, info)
    if compare_section:
        compare_section = "\n    " + compare_section
    body = f"""<div class="hero">
      <div class="ornament">{icon('sprig')}</div><h1>{s.heading}</h1>
      <p>{intro}</p>
    </div>{compare_nav}
    {catalog_blocks[0]}
    {catalog_blocks[1]}{compare_section}
    {guide(slug)}"""
    return shell(title, meta, trail(slug), info[first]["image"], body, data, base, bool(set(s.products) & set(MUSHROOMS)))


def product_page(key, catalog, info, base):
    p, item, entry = catalog[key], ITEMS[key], info[key]
    slug = item.section
    name = item.name
    size = weight(p["baseGrams"])
    title_name = "чай " + name if key in GABA else name[:1].lower() + name[1:]
    title = f"Купить {title_name} в Томске — {money(p)} за {size} | Forest Fair"
    description = f"{name}. {item.short} {money(p)} за {size}. Самовывоз по звонку в пос. Зональная Станция. Доставка по России."
    target = path(key, info)
    image = base + "/" + entry["image"]
    offer = {"@type": "Offer", "url": base + target, "price": f"{p['basePrice']:.2f}", "priceCurrency": "RUB",
             "availability": "https://schema.org/" + ("InStock" if p["available"] else "OutOfStock"),
             "priceSpecification": {"@type": "UnitPriceSpecification", "price": p["basePrice"], "priceCurrency": "RUB",
                                    "referenceQuantity": {"@type": "QuantitativeValue", "value": p["baseGrams"], "unitCode": "GRM"}}}
    if not p["available"]:
        title = f"{name} в Томске: нет в наличии | Forest Fair"
        description = f"{name}. {item.short} {money(p)} за {size}. Сейчас нет в наличии. Уточните поступление по телефону."
    data = {"@context": "https://schema.org", "@type": "Product", "name": name, "sku": key,
            "description": description, "image": [image],
            "brand": {"@type": "Brand", "name": "Forest Fair"}, "offers": offer}
    # Keep storefront labels separate from the Google product taxonomy.
    code = "2073" if key in GABA + PUER + ("taiga_herbs",) else "6653" if key in MUSHROOMS else None
    if code:
        data["category"] = {"@type": "CategoryCode", "codeValue": code,
                            "inCodeSet": "https://www.google.com/basepages/producttype/taxonomy-with-ids.en-US.txt"}
    choices = "".join(f'<a href="{buy(key,g)}"><b>{weight(g)}</b><strong>{money(p,g)}</strong><span>Купить {icon("arrow")}</span></a>' for g in p["sizes"])
    if p["available"]:
        options = f'<h2>Выберите вес</h2><div class="weights">{choices}</div><small>Вес можно изменить в витрине до добавления в корзину.</small>'
    else:
        prices = "".join(f'<li>{weight(g)} — {money(p,g)}</li>' for g in p["sizes"])
        options = f'<h2>Нет в наличии</h2><ul>{prices}</ul><p><a href="tel:{TEL}">Уточнить поступление</a></p>'
    other = item.alternative
    alternative = (f'<a href="{path(other, info)}">{esc(ITEMS[other].name)} {icon("arrow")}</a>'
                   if other else "")
    section_link = f"/catalog/{slug}/" + ("#compare" if slug in ("chay", "gaba", "puer", "lisichki") else "")
    section_anchor = f'<a href="{section_link}">Раздел «{esc(SECTIONS[slug].name)}» {icon("arrow")}</a>'
    related_links = "\n      ".join(link for link in (alternative, section_anchor) if link)
    body = f"""<article class="product">
      <div class="portrait"><img src="/assets/catalog/{key}.jpg" srcset="/assets/catalog/{key}.jpg 440w, /{entry['image']} 1024w" sizes="(max-width: 760px) 92vw, 510px" width="440" height="440" alt="{entry['alt']}">{stock(p)}</div>
      <div><div class="kind">{icon('sprig')} {entry['category']} · Томск</div>
      <h1>{name}</h1><p class="lead">{item.short}</p>
      {options}</div>
    </article>
    <div class="notes"><p>{item.detail if p["available"] else "Сейчас товар отсутствует. Уточните дату следующего поступления у менеджера."}</p><div>
      {related_links}
    </div></div>
    {guide(slug,key)}"""
    return shell(title, description, trail(slug)+[(name,target)], entry["image"], body, data, base, key in MUSHROOMS)
