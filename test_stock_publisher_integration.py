import unittest
from pathlib import Path
import ok_market as market

class StockPublisherIntegrationTests(unittest.TestCase):
    def test_owner_held_items_skip_and_active_cards_are_preserved(self):
        desired, excluded = market.load_desired(Path(__file__).parent)
        self.assertEqual(len([sku for sku, row in desired.items() if row["available"]]), 7)
        for sku in market.OWNER_STOCK_HOLD:
            self.assertFalse(desired[sku]["available"])
            self.assertIn("Нет в наличии", desired[sku]["description"])
        catalogs = {"tea":"159274639854355","mushrooms":"159274640247571","herbs":"159274640575251"}
        plan = market.build_plan("70000062509587", desired, excluded, catalogs, {}, {})
        for row in plan["rows"]:
            if row["sku"] in market.OWNER_STOCK_HOLD:
                self.assertEqual(row["action"], "skip_unavailable")
