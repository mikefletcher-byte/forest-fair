#!/usr/bin/env python3
"""Generate product pages, sitemap and YML preview from the current order catalog."""

from __future__ import annotations

import html
import json
import sys
from datetime import datetime
from pathlib import Path
from xml.sax.saxutils import escape, quoteattr

from categories import DELIVERY, PRODUCT_DETAILS, SECTIONS, section_page

ROOT = Path(__file__).resolve().parents[1]
BASE_URL = "https://forest-fair.ru"

# Only ordinary food and herbal products are listed here. Toxic amanita products
# are deliberately excluded from SEO pages, structured data and the sitemap.
SEO_CONTENT = {
    "chanterelle_1": {
        "slug": "lisichki-svezhie-1-sort",
        "image": "Pictures/chanterelle_1.jpg",
        "alt": "Свежие лисички, 1-й сорт",
        "description": "Свежие лисички 1-го сорта из каталога Forest Fair в Томске. На странице указаны базовая фасовка и цена; актуальное наличие можно уточнить при оформлении заказа.",
        "category": "Грибы",
        "intro": "Свежие лисички первого сорта. Базовая фасовка — 1 кг.",
        "unit": "kg",
    },
    "chanterelle_2": {
        "slug": "lisichki-svezhie-2-sort",
        "image": "Pictures/chanterelle_2.jpg",
        "alt": "Свежие лисички, 2-й сорт",
        "description": "Свежие лисички 2-го сорта из каталога Forest Fair в Томске. На странице указаны базовая фасовка и цена; актуальное наличие можно уточнить при оформлении заказа.",
        "category": "Грибы",
        "intro": "Свежие лисички второго сорта. Базовая фасовка — 1 кг.",
        "unit": "kg",
    },
    "gaba_tea": {
        "slug": "gaba-rubinovaya",
        "image": "Pictures/gaba_tea.jpg",
        "alt": "Чай Габба Рубиновая",
        "description": "Габба Рубиновая — чай из каталога Forest Fair. Базовая фасовка — 50 г; заказ и уточнение наличия доступны в каталоге магазина.",
        "category": "Чай",
        "intro": "Чай Габба Рубиновая. Базовая фасовка — 50 г.",
        "unit": "g",
    },
    "gaba_topaz": {
        "slug": "gaba-topaz",
        "image": "Pictures/gaba_topaz.jpg",
        "alt": "Чай Габба Топаз",
        "description": "Габба Топаз — чай из каталога Forest Fair. Базовая фасовка — 50 г; заказ и уточнение наличия доступны в каталоге магазина.",
        "category": "Чай",
        "intro": "Чай Габба Топаз. Базовая фасовка — 50 г.",
        "unit": "g",
    },
    "gaba_diamond": {
        "slug": "gaba-brilliant",
        "image": "Pictures/gaba_diamond.jpg",
        "alt": "Чай Габба Бриллиант",
        "description": "Габба Бриллиант — чай из каталога Forest Fair. Базовая фасовка — 50 г; заказ и уточнение наличия доступны в каталоге магазина.",
        "category": "Чай",
        "intro": "Чай Габба Бриллиант. Базовая фасовка — 50 г.",
        "unit": "g",
    },
    "puer_tea": {
        "slug": "puer-korolevskiy",
        "image": "Pictures/puer_tea.jpg",
        "alt": "Чай Пуэр Королевский",
        "description": "Пуэр Королевский — чай из каталога Forest Fair. Базовая фасовка — 50 г; заказ и уточнение наличия доступны в каталоге магазина.",
        "category": "Чай",
        "intro": "Чай Пуэр Королевский. Базовая фасовка — 50 г.",
        "unit": "g",
    },
    "puer_xiatuo": {
        "slug": "puer-sya-tuo",
        "image": "Pictures/puer_xiatuo.jpg",
        "alt": "Чай Пуэр Ся-То",
        "description": "Пуэр Ся-То — чай из каталога Forest Fair. Базовая фасовка — 50 г; заказ и уточнение наличия доступны в каталоге магазина.",
        "category": "Чай",
        "intro": "Чай Пуэр Ся-То. Базовая фасовка — 50 г.",
        "unit": "g",
    },
    "lion_mane_1kg": {
        "slug": "mitseliy-ezhovika",
        "image": "Pictures/lion_mane_1kg.jpg",
        "alt": "Мицелий ежовика, розничная фасовка",
        "description": "Мицелий ежовика российского производства из каталога Forest Fair. Страница содержит сведения о базовой фасовке и цене; характеристики и маркировку сверяйте с информацией на упаковке.",
        "category": "Мицелий",
        "intro": "Мицелий ежовика российского производства. Базовая фасовка — 100 г.",
        "unit": "g",
    },
    "lion_mane": {
        "slug": "mitseliy-ezhovika-optom",
        "image": "Pictures/lion_mane.jpg",
        "alt": "Мицелий ежовика, оптовая фасовка",
        "description": "Оптовая позиция мицелия ежовика российского производства из каталога Forest Fair. Базовая фасовка — 10 кг; характеристики и маркировку сверяйте с информацией на упаковке.",
        "category": "Мицелий",
        "intro": "Оптовая позиция мицелия ежовика российского производства. Базовая фасовка — 10 кг.",
        "unit": "kg",
    },
    "taiga_herbs": {
        "slug": "taezhnyy-sbor-trav",
        "image": "Pictures/taiga_herbs.jpg",
        "alt": "Таёжный сбор трав",
        "description": "Таёжный сбор трав из каталога Forest Fair. Базовая фасовка — 50 г; состав и рекомендации по использованию указаны на маркировке товара.",
        "category": "Травяные сборы",
        "intro": "Таёжный сбор трав. Базовая фасовка — 50 г.",
        "unit": "g",
    },
}

def format_weight(grams: int) -> str:
    if grams >= 1000 and grams % 1000 == 0:
        return f"{grams // 1000} кг"
    return f"{grams} г"

def market_yml(catalog: dict) -> str:
    """Build a review copy of a Yandex Market YML product feed."""
    categories = {}
    for info in SEO_CONTENT.values():
        categories.setdefault(info["category"], len(categories) + 1)

    generated_at = datetime.now().astimezone().isoformat(timespec="seconds")
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        f"<yml_catalog date={quoteattr(generated_at)}>",
        "  <shop>",
        "    <name>Forest Fair</name>",
        "    <company>Forest Fair</company>",
        f"    <url>{BASE_URL}/</url>",
        "    <currencies><currency id=\"RUR\" rate=\"1\"/></currencies>",
        "    <categories>",
    ]
    for category, category_id in categories.items():
        lines.append(f"      <category id={quoteattr(str(category_id))}>{escape(category)}</category>")
    lines.extend(["    </categories>", "    <offers>"])

    for product_id, info in SEO_CONTENT.items():
        product = catalog[product_id]
        size = format_weight(int(product["baseGrams"]))
        available = "true" if product.get("available", False) else "false"
        product_name = product["title"]
        image_url = f"{BASE_URL}/{info['image']}"
        product_url = f"{BASE_URL}/products/{info['slug']}/"
        lines.extend([
            f"      <offer id={quoteattr(product_id)} available={quoteattr(available)}>",
            f"        <url>{escape(product_url)}</url>",
            f"        <price>{int(product['basePrice'])}</price>",
            "        <currencyId>RUR</currencyId>",
            f"        <categoryId>{categories[info['category']]}</categoryId>",
            f"        <picture>{escape(image_url)}</picture>",
            f"        <name>{escape(product_name)}</name>",
            "        <vendor>Forest Fair</vendor>",
            f"        <description>{escape(info['description'])}</description>",
            f"        <param name=\"Фасовка\">{escape(size)}</param>",
            "      </offer>",
        ])

    lines.extend(["    </offers>", "  </shop>", "</yml_catalog>", ""])
    return "\n".join(lines)

def product_page(product_id: str, product: dict) -> str:
    info = SEO_CONTENT[product_id]
    name = product["title"]
    slug = info["slug"]
    url = f"{BASE_URL}/products/{slug}/"
    image_url = f"{BASE_URL}/{info['image']}"
    title = f"{name} — Forest Fair, Томск"
    description = info["description"]
    grams = int(product["baseGrams"])
    price = int(product["basePrice"])
    availability = "https://schema.org/InStock" if product.get("available", False) else "https://schema.org/OutOfStock"
    size = format_weight(grams)
    price_spec = {
        "@type": "UnitPriceSpecification",
        "price": price,
        "priceCurrency": "RUB",
        "referenceQuantity": {"@type": "QuantitativeValue", "value": grams, "unitCode": "GRM"},
    }
    structured = {
        "@context": "https://schema.org",
        "@type": "Product",
        "name": name,
        "description": description,
        "image": [image_url],
        "category": info["category"],
        "brand": {"@type": "Brand", "name": "Forest Fair"},
        "offers": {
            "@type": "Offer",
            "url": url,
            "price": f"{price:.2f}",
            "priceCurrency": "RUB",
            "availability": availability,
            "priceSpecification": price_spec,
        },
    }
    crumbs = {
        "@context": "https://schema.org",
        "@type": "BreadcrumbList",
        "itemListElement": [
            {"@type": "ListItem", "position": 1, "name": "Главная", "item": f"{BASE_URL}/"},
            {"@type": "ListItem", "position": 2, "name": name, "item": url},
        ],
    }
    data = json.dumps([structured, crumbs], ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
    escaped_title = html.escape(title, quote=True)
    escaped_description = html.escape(description, quote=True)
    escaped_name = html.escape(name)
    escaped_category = html.escape(info["category"])
    escaped_intro = html.escape(PRODUCT_DETAILS.get(product_id, info["intro"]))
    section_links = "".join(
        f'<li><a href="/catalog/{slug}/">{html.escape(section[0])}</a></li>'
        for slug, section in SECTIONS.items() if product_id in section[2]
    )
    escaped_image = html.escape("/" + info["image"], quote=True)
    escaped_alt = html.escape(info["alt"], quote=True)
    price_text = f"{price:,}".replace(",", " ")
    return f"""<!doctype html>
<html lang="ru">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{escaped_title}</title>
  <meta name="description" content="{escaped_description}">
  <meta name="robots" content="index,follow">
  <link rel="icon" type="image/png" sizes="120x120" href="/favicon.png">
  <link rel="canonical" href="{url}">
  <meta property="og:type" content="product">
  <meta property="og:title" content="{escaped_title}">
  <meta property="og:description" content="{escaped_description}">
  <meta property="og:url" content="{url}">
  <meta property="og:image" content="{image_url}">
  <link rel="stylesheet" href="../../seo-pages.css">
  <script type="application/ld+json">{data}</script>
</head>
<body class="product-document">
  <main class="product-page">
    <nav class="breadcrumbs" aria-label="Хлебные крошки"><a href="/">Forest Fair</a><span aria-hidden="true">/</span><span>{escaped_name}</span></nav>
    <article>
      <p class="eyebrow">{escaped_category} · Forest Fair · Томск</p>
      <h1>{escaped_name}</h1>
      <div class="product-layout">
        <img class="product-image" src="{escaped_image}" alt="{escaped_alt}" width="900" height="900">
        <div class="product-copy">
          <p class="intro">{escaped_intro}</p>
          <p class="price">{price_text} ₽ <span>за {size}</span></p>
          <p class="availability">{'В каталоге отмечено в наличии' if product.get('available', False) else 'Сейчас позиция недоступна'}.</p>
          <a class="button" href="/#catalogGrid">Перейти в каталог</a>
        </div>
      </div>
      <h2>Доставка и самовывоз</h2>
      <p>{html.escape(DELIVERY)}</p>
      <p class="note">Цена и наличие могут изменяться. Перед заказом сверяйте сведения в каталоге и на маркировке товара.</p>
      <nav aria-label="Разделы каталога"><ul>{section_links}</ul></nav>
    </article>
    <footer><a href="/">Forest Fair — сибирская таёжная лавка в Томске</a></footer>
  </main>
</body>
</html>
"""

def main() -> None:
    catalog_path = ROOT / "order_catalog.json"
    catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
    pages = []
    for product_id, info in SEO_CONTENT.items():
        product = catalog.get(product_id)
        if not product:
            raise SystemExit(f"Missing product in order_catalog.json: {product_id}")
        slug = info["slug"]
        output = ROOT / "products" / slug / "index.html"
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(product_page(product_id, product), encoding="utf-8", newline="\n")
        pages.append(f"{BASE_URL}/products/{slug}/")

    for slug in SECTIONS:
        output = ROOT / "catalog" / slug / "index.html"
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(
            section_page(slug, catalog, SEO_CONTENT, BASE_URL, format_weight),
            encoding="utf-8", newline="\n",
        )
        pages.append(f"{BASE_URL}/catalog/{slug}/")

    urls = [f"{BASE_URL}/", *pages]
    xml = '<?xml version="1.0" encoding="UTF-8"?>\n'
    xml += '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
    xml += "".join(f"  <url><loc>{escape(url)}</loc></url>\n" for url in urls)
    xml += "</urlset>\n"
    (ROOT / "sitemap.xml").write_text(xml, encoding="utf-8", newline="\n")
    print(f"Generated {len(pages)} product and category pages; sitemap has {len(urls)} URLs.")
    if "--market-preview" in sys.argv[1:]:
        feed_path = ROOT / "seo" / "yandex-market-preview.xml"
        feed_path.write_text(market_yml(catalog), encoding="utf-8", newline="\n")

if __name__ == "__main__":
    main()
