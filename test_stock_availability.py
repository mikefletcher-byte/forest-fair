import json,re,unittest
from pathlib import Path
from unittest.mock import AsyncMock
from consultant_core import chanterelles_stock_notice
from cart import load_catalog
import bot

class StockAvailabilityTests(unittest.IsolatedAsyncioTestCase):
    def test_static_contract(self):
        catalog=load_catalog()
        for sku,slug in (("chanterelle_1","lisichki-svezhie-1-sort"),("chanterelle_2","lisichki-svezhie-2-sort")):
            self.assertFalse(catalog[sku]["available"])
            for name in ("index.htm","index.html"):
                html=Path(name).read_text(encoding="utf-8")
                row=re.search(r'id: "'+sku+r'",[^}]+',html)[0]
                self.assertIn("available: false",row)
                self.assertIn("showWhenUnavailable: true",row)
                self.assertIn("cart-client.js?v=yandex-link-1",html)
            page=Path("products",slug,"index.html").read_text(encoding="utf-8")
            ld=json.loads(re.search(r'<script type="application/ld\+json">(.*?)</script>',page)[1])[0]
            self.assertEqual(ld["offers"]["availability"],"https://schema.org/OutOfStock")
            self.assertEqual(float(ld["offers"]["price"]),catalog[sku]["basePrice"])
            self.assertNotIn("#buy-"+sku,page)
            self.assertIn("Нет в наличии",page)
            self.assertIn("Pictures/"+sku+".jpg",page)
        for slug in ("lisichki","dikorosy"):
            page=Path("catalog",slug,"index.html").read_text(encoding="utf-8")
            self.assertNotIn("#buy-chanterelle_",page)
            self.assertGreaterEqual(page.count("Нет в наличии"),2)
    async def test_stock_notice_without_llm(self):
        c=load_catalog()
        self.assertIn("нет в наличии",chanterelles_stock_notice("Есть лисички второго сорта?",c))
        self.assertIsNone(chanterelles_stock_notice("Чай",c))
        self.assertIn("Нет в наличии",bot.CATALOG_TEXT)
        self.assertIn("Нет в наличии",bot.SYSTEM_PROMPT)
        from unittest.mock import patch
        with patch.object(bot,"call_gemini_rest",new_callable=AsyncMock) as model:
            self.assertIn("нет в наличии",await bot.consult({}, "test", "Есть лисички?"))
            model.assert_not_called()
