import base64, io, json, os, re
from pathlib import Path
from PIL import Image

os.chdir(os.path.dirname(os.path.abspath(__file__)))

# 3. БЕРЕМ ЧИСТЫЙ ИСХОДНИК INDEX.HTM
html = open("index.htm", "r", encoding="utf-8").read().replace("\u00a0", " ")


# The web catalog owns product definitions; publish a server-side price snapshot.
catalog_source = html.split("var products = [", 1)[1].split("\n        ];", 1)[0]
catalog = {}
for block in re.findall(r"\{\n([\s\S]*?)\n            \}", catalog_source):
    fields = dict(re.findall(r"^\s*(\w+):\s*(.+?)(?:,)?$", block, re.M))
    product_id = json.loads(fields["id"])
    if not re.fullmatch(r"[a-z0-9_]{1,64}", product_id) or product_id in catalog:
        raise ValueError(f"Invalid or duplicate catalog ID: {product_id}")
    catalog[product_id] = {
        name: json.loads(fields[name]) for name in ("title", "baseGrams", "basePrice", "minGrams")
    }
    catalog[product_id]["available"] = json.loads(fields.get("available", "true"))
    if (type(catalog[product_id]["available"]) is not bool
            or not all(type(catalog[product_id][name]) is int and catalog[product_id][name] > 0
                       for name in ("baseGrams", "basePrice", "minGrams"))):
        raise ValueError(f"Invalid pricing fields for {product_id}")
if not catalog or len(catalog) != len(re.findall(r"^\s*id:", catalog_source, re.M)):
    raise ValueError("Could not build the complete order pricing catalog")
with open("order_catalog.json", "w", encoding="utf-8", newline="\n") as output:
    json.dump(catalog, output, ensure_ascii=False, indent=2)
    output.write("\n")

# 4. СОЗДАЕМ PNG-ИКОНКИ И ВШИВАЕМ МАНИФЕСТ ПРЯМО В INDEX.HTML
logo_path = next((f for f in ["logo.jpg", "logo.jpeg", "logo.png"] if os.path.exists(f)), None)
if not logo_path and os.path.exists("Pictures"):
    logo_path = next((os.path.join("Pictures", f) for f in os.listdir("Pictures") if f.lower().startswith("red_cap")), None)

if logo_path:
    img_logo = Image.open(logo_path).convert("RGBA")

    # Сохраняем физические файлы иконок
    icon192 = img_logo.resize((192, 192), Image.Resampling.LANCZOS)
    icon512 = img_logo.resize((512, 512), Image.Resampling.LANCZOS)
    icon192.save("icon-192.png", "PNG", optimize=True)
    icon512.save("icon-512.png", "PNG", optimize=True)

    # Переводим иконку 192x192 в Base64, чтобы она 100% открывалась без ошибок 404
    buf192 = io.BytesIO()
    icon192.save(buf192, format="PNG", optimize=True)
    b64_icon192 = "data:image/png;base64," + base64.b64encode(buf192.getvalue()).decode("utf-8")

    # Формируем правильный manifest.json
    manifest_data = {
        "id": "/",
        "name": "Forest Fair — Лесная Ярмарка",
        "short_name": "Forest Fair",
        "description": "Сибирская таежная лавка дикоросов, отборных грибов и премиальных чаев",
        "start_url": "/",
        "scope": "/",
        "display": "standalone",
        "background_color": "#111916",
        "theme_color": "#111916",
        "icons": [
            {
                "src": "icon-192.png",
                "sizes": "192x192",
                "type": "image/png",
                "purpose": "any"
            },
            {
                "src": "icon-512.png",
                "sizes": "512x512",
                "type": "image/png",
                "purpose": "any"
            }
        ]
    }
    open("manifest.json", "w", encoding="utf-8").write(json.dumps(manifest_data, ensure_ascii=False, indent=2))

    # Заменяем иконку в шапке HTML на встроенную Base64, чтобы буква G исчезла навсегда!
    html = html.replace('href="icon-192.png"', 'href="' + b64_icon192 + '"')
    print("OK: Иконки icon-192.png, icon-512.png и manifest.json созданы и вшиты!")

# 5. СЖИМАЕМ И ВШИВАЕМ 16 КАРТИНОК ТОВАРОВ
all_root_files = os.listdir(".")
pic_dir = "Pictures" if os.path.exists("Pictures") else "."
pic_files = os.listdir(pic_dir)

product_images = {
    "red_cap": ["red_cap"],
    "red_cap_2": ["red_cap_2", "red_cap"],
    "panther_extra": ["panther_extra"],
    "panther_cap_2": ["panther_cap_2", "panther_extra"],
    "panther_1": ["panther_1", "panther_extra"],
    "panther_second": ["panther_second"],
    "chanterelle_1": ["chanterelle_1", "red_cap"],
    "chanterelle_2": ["chanterelle_2", "chanterelle_1", "red_cap"],
    "gaba_tea": ["gaba_tea"],
    "gaba_topaz": ["gaba_topaz", "gaba_tea"],
    "gaba_diamond": ["gaba_diamond", "gaba_tea"],
    "puer_tea": ["puer_tea"],
    "puer_xiatuo": ["puer_xiatuo", "puer_tea"],
    "lion_mane_1kg": ["lion_mane_1kg", "lion_mane"],
    "lion_mane": ["lion_mane"],
    "taiga_herbs": ["taiga_herbs"]
}

for prod_id, candidates in product_images.items():
    found_path = None
    for cand in candidates:
        match = next((f for f in pic_files if f.lower().startswith(cand + ".") and f.lower().endswith((".jpg", ".jpeg", ".png"))), None)
        if match:
            found_path = os.path.join(pic_dir, match)
            break
        match_root = next((f for f in all_root_files if f.lower().startswith(cand + ".") and f.lower().endswith((".jpg", ".jpeg", ".png"))), None)
        if match_root:
            found_path = match_root
            break

    if found_path:
        img = Image.open(found_path).convert("RGB")
        img.thumbnail((440, 440), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=72, optimize=True)
        b64 = base64.b64encode(buf.getvalue()).decode("utf-8")
        new_data_uri = "data:image/jpeg;base64," + b64

        pattern = r'(id:\s*"' + prod_id + r'"[\s\S]*?img:\s*")[^"]*(")'
        html = re.sub(pattern, r'\g<1>' + new_data_uri + r'\g<2>', html)
        print("OK для", prod_id, "-> взят файл:", found_path)

# Bundle the visual layer into the same document as its markup on GitHub Pages.
# Source files remain individually editable and work when opening index.htm.
css = Path("assets/storefront.css").read_text(encoding="utf-8")
css = re.sub(r'url\("(forest-[a-z]+\.webp)"\)', r'url("./assets/\1")', css)
script = Path("assets/storefront.js").read_text(encoding="utf-8")
sprite = Path("assets/icons/forest.svg").read_text(encoding="utf-8").replace(
    "<svg ", '<svg class="icon-definitions" aria-hidden="true" ', 1)
html = html.replace('<link rel="stylesheet" href="./assets/storefront.css">',
                    "<style>" + css + "</style>")
html = html.replace('<script src="./assets/storefront.js"></script>', "<script>" + script + "</script>")
html = html.replace("<body>", "<body>" + sprite).replace("./assets/icons/forest.svg#", "#")
open("index.html", "w", encoding="utf-8").write(html)
print("ГОТОВО! Все файлы для PWA и GitHub успешно собраны!")
