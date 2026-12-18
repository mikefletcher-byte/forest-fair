"""Static catalog sections and delivery terms for the Forest Fair website."""

from html import escape

DELIVERY = "Есть самовывоз. Доставка — 500 ₽, при заказе от 5 000 ₽ — бесплатно."

GABA = ("gaba_tea", "gaba_topaz", "gaba_diamond")
PUER = ("puer_tea", "puer_xiatuo")
CHANTERELLES = ("chanterelle_1", "chanterelle_2")

# Slug: (heading, description, product IDs, related sections)
SECTIONS = {
    "chay": (
        "Премиальный чай в Томске",
        "Китайский и тайваньский чай в каталоге Forest Fair. Здесь можно выбрать ГАБА или пуэр и сравнить фасовки и цены.",
        GABA + PUER,
        ("gaba", "puer"),
    ),
    "gaba": (
        "Чай ГАБА в Томске",
        "Габа, или габба — так также пишут название GABA. В каталоге Forest Fair три позиции: Рубиновая, Топаз и Бриллиант.",
        GABA,
        ("chay", "puer"),
    ),
    "puer": (
        "Пуэр в Томске",
        "В каталоге Forest Fair два пуэра: Королевский и порционный Ся-То. На страницах товаров указаны цены и фасовки.",
        PUER,
        ("chay", "gaba"),
    ),
    "dikorosy": (
        "Сибирские дикоросы и таёжные продукты в Томске",
        "В разделе Forest Fair собраны свежие лисички и таёжный сбор трав. Отдельно представлен мицелий ежовика в розничной и оптовой фасовках.",
        CHANTERELLES + ("taiga_herbs", "lion_mane_1kg", "lion_mane"),
        ("lisichki",),
    ),
    "lisichki": (
        "Свежие лисички в Томске",
        "В разделе лесных грибов Forest Fair представлены свежие лисички первого и второго сорта. Сравните цены и проверьте наличие перед заказом.",
        CHANTERELLES,
        ("dikorosy",),
    ),
}

PRODUCT_DETAILS = {
    "gaba_tea": "Чай ГАБА Рубин (Габа Рубиновая, GABA Ruby).",
    "gaba_topaz": "Чай ГАБА Топаз (GABA Topaz).",
    "gaba_diamond": "Чай ГАБА Бриллиант (GABA Diamond).",
    "puer_tea": "Королевский пуэр.",
    "puer_xiatuo": "Порционный пуэр Ся-То.",
    "lion_mane_1kg": "Мицелий ежовика гребенчатого в розничной фасовке.",
    "lion_mane": "Мицелий ежовика гребенчатого оптом.",
    "taiga_herbs": "Таёжный сбор трав из каталога Forest Fair в Томске.",
}

def section_page(slug, catalog, seo_content, base_url, format_weight):
    heading, description, product_ids, related = SECTIONS[slug]
    title = escape(f"{heading} — Forest Fair", quote=True)
    text = escape(description, quote=True)
    url = f"{base_url}/catalog/{slug}/"
    items = []
    for product_id in product_ids:
        product = catalog[product_id]
        name = escape(product["title"])
        product_slug = seo_content[product_id]["slug"]
        price = f"{int(product['basePrice']):,}".replace(",", " ")
        size = format_weight(int(product["baseGrams"]))
        stock = "" if product.get("available") else " · сейчас недоступно"
        items.append(f'<li><a href="/products/{product_slug}/">{name}</a> — {price} ₽ за {size}{stock}</li>')
    links = [
        f'<li><a href="/catalog/{key}/">{escape(SECTIONS[key][0])}</a></li>'
        for key in related
    ]
    return f"""<!doctype html>
<html lang="ru">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{title}</title>
  <meta name="description" content="{text}">
  <link rel="icon" type="image/png" sizes="120x120" href="/favicon.png">
  <link rel="canonical" href="{url}">
  <meta property="og:type" content="website">
  <meta property="og:title" content="{title}">
  <meta property="og:description" content="{text}">
  <meta property="og:url" content="{url}">
  <link rel="stylesheet" href="/seo-pages.css">
</head>
<body class="product-document">
  <main class="product-page">
    <nav class="breadcrumbs" aria-label="Хлебные крошки"><a href="/">Forest Fair</a></nav>
    <h1>{escape(heading)}</h1>
    <p class="intro">{text}</p>
    <section class="catalog-list" aria-labelledby="products">
      <h2 id="products">Товары</h2>
      <ul>{''.join(items)}</ul>
    </section>
    <h2>Доставка и самовывоз</h2>
    <p>{escape(DELIVERY)}</p>
    <nav aria-label="Другие разделы каталога"><ul>{''.join(links)}</ul></nav>
    <footer><a href="/#catalogGrid">Перейти в витрину Forest Fair</a></footer>
  </main>
</body>
</html>
"""
