"""Checkout search over Zoho products, and selling from a location other than the stall."""
import time
import unittest
from datetime import datetime, timezone
from uuid import uuid4

from test_transfers import LAVENDER, PEPPERMINT, WAREHOUSE_ONLY, ZohoServerTest
from test_zoho import MAIN, STALL


class SearchTest(ZohoServerTest):
    def search(self, text, cookie=None):
        from urllib.parse import quote
        status, data, _ = self.request("GET", "/api/zoho/search?q=" + quote(text), self.cashier if cookie is None else cookie)
        return status, data

    def names(self, text):
        status, data = self.search(text)
        self.assertEqual(status, 200)
        return [item["name"] for item in data["items"]]

    def sell(self, lines):
        sale = {"id": str(uuid4()), "device": str(uuid4()), "time": datetime.now(timezone.utc).isoformat(),
                "payment": "Cash", "discount": 0, "items": lines}
        status, data, _ = self.request("POST", "/api/sales", self.cashier, sale)
        return status, data, sale

    # ---- access --------------------------------------------------------------------------

    def test_search_needs_sign_in_and_is_open_to_cashiers(self):
        self.assertEqual(self.search("oil", cookie="")[0], 401)
        self.assertEqual(self.search("oil")[0], 200)
        self.assertEqual(self.search("oil", cookie=self.admin)[0], 200)
        self.assertEqual(self.search("x" * 201)[0], 400)

    # ---- matching ------------------------------------------------------------------------

    def test_matches_name_words_sku_and_barcode(self):
        self.assertEqual(self.names("lavender"), ["Lavender Oil 10ml"])
        self.assertEqual(self.names("OIL pepper"), ["Peppermint Oil 10ml"])     # any order, any case
        self.assertEqual(self.names("  pep   10 "), ["Peppermint Oil 10ml"])    # extra spaces
        self.assertEqual(self.names("wh1"), ["Warehouse-only Oil"])             # SKU
        self.assertEqual(self.names("8901234567890"), ["Peppermint Oil 10ml"])  # barcode
        self.assertEqual(len(self.names("oil")), 3)
        self.assertEqual(self.names("rosemary"), [])
        self.assertEqual(self.names("o"), [])                                   # too short to search
        self.assertEqual(self.names(""), [])

    def test_label_scanner_gets_every_product_with_locations(self):
        status, data, _ = self.request("GET", "/api/zoho/products", self.cashier)
        self.assertEqual(status, 200)
        items = {item["name"]: item for item in data["items"]}
        self.assertIn("Warehouse-only Oil", items)  # not at the stall, so it is not mistaken for something that is
        self.assertEqual([loc["name"] for loc in items["Peppermint Oil 10ml"]["locations"]], ["Stall", "Main"])
        self.assertEqual(self.request("GET", "/api/zoho/products")[0], 401)

    def test_exact_sku_comes_first(self):
        self.fake.items["14"] = {"item_id": "14", "name": "TSLC Lavender Gift Box", "sku": "LAV10-BOX", "rate": 900,
                                 "tax_percentage": 18, "product_type": "goods", "stock": {MAIN: 3}}
        self.sync.refresh_catalog(full=True)
        self.assertEqual(self.names("lav10")[0], "Lavender Oil 10ml")

    def test_symbols_in_the_query_are_harmless(self):
        for text in ("%", "' OR 1=1 --", "oil%", "_x", "<b>oil</b>"):
            with self.subTest(text=text):
                self.assertEqual(self.search(text)[0], 200)

    # ---- stock by location ---------------------------------------------------------------

    def test_shows_stock_at_each_location_with_the_stall_first(self):
        _, data = self.search("peppermint")
        [item] = data["items"]
        self.assertEqual((item["zoho"], item["sku"], item["price"], item["barcode"]), (PEPPERMINT, "PEP10", 35000, "8901234567890"))
        self.assertEqual(item["locations"], [
            {"id": STALL, "name": "Stall", "stock": 12, "stall": True},
            {"id": MAIN, "name": "Main", "stock": 100, "stall": False},
        ])
        _, data = self.search("warehouse")
        self.assertEqual([(loc["name"], loc["stock"]) for loc in data["items"][0]["locations"]], [("Main", 9)])

    def test_unsent_sales_lower_stock_at_the_location_they_came_from(self):
        self.assertEqual(self.sell([
            {"sku": "PEP10", "name": "Peppermint", "price": 35000, "quantity": 2, "zoho": PEPPERMINT},
            {"sku": "LAV10", "name": "Lavender", "price": 40000, "quantity": 4, "zoho": LAVENDER, "location": MAIN},
        ])[0], 200)
        _, data = self.search("oil 10ml")
        stock = {item["sku"]: {loc["name"]: loc["stock"] for loc in item["locations"]} for item in data["items"]}
        self.assertEqual(stock["PEP10"], {"Stall": 10, "Main": 100})
        self.assertEqual(stock["LAV10"], {"Stall": 5, "Main": 36})
        # The stall screen is only about the stall location.
        self.assertEqual(self.stall_catalog(), {PEPPERMINT: 10, LAVENDER: 5})

    # ---- keeping results fresh -----------------------------------------------------------

    def test_products_added_to_zoho_later_are_found(self):
        self.fake.items["15"] = {"item_id": "15", "name": "TSLC Rosemary Oil 15ml", "sku": "ROS15", "rate": 450,
                                 "tax_percentage": 18, "product_type": "goods", "stock": {MAIN: 20}}
        self.assertEqual(self.names("rosemary"), ["Rosemary Oil 15ml"])
        # Products without a SKU are never offered: sales are matched by SKU.
        self.fake.items["16"] = {"item_id": "16", "name": "TSLC Basil Oil", "sku": "", "rate": 300,
                                 "tax_percentage": 18, "product_type": "goods", "stock": {MAIN: 5}}
        self.assertEqual(self.names("basil"), [])

    def test_old_stock_figures_are_reread_in_the_background(self):
        with self.ledger.connect() as db:
            db.execute("UPDATE zoho_items SET checked='2026-01-01T00:00:00.000+00:00'")
        self.fake.items[LAVENDER]["stock"][MAIN] = 7  # changed in Zoho since the POS last looked
        status, data = self.search("lavender")
        self.assertTrue(data["refreshing"])
        for _ in range(50):
            _, data = self.search("lavender")
            if not data["refreshing"]:
                break
            time.sleep(0.1)
        self.assertFalse(data["refreshing"])
        self.assertEqual({loc["name"]: loc["stock"] for loc in data["items"][0]["locations"]}["Main"], 7)

    def test_search_still_answers_when_zoho_is_down(self):
        self.search("lavender")  # caches location names
        self.fake.down = True
        self.assertEqual(self.names("lavender"), ["Lavender Oil 10ml"])
        self.assertEqual(self.names("rosemary"), [])  # no live lookup possible, and no error

    # ---- selling from another location ---------------------------------------------------

    def test_sale_from_another_location_is_invoiced_there(self):
        status, _, sale = self.sell([
            {"sku": "PEP10", "name": "Peppermint", "price": 35000, "quantity": 1, "zoho": PEPPERMINT},
            {"sku": "WH1", "name": "Warehouse-only Oil", "price": 30000, "quantity": 2, "zoho": WAREHOUSE_ONLY, "location": MAIN},
        ])
        self.assertEqual(status, 200)
        self.sync.post_pending()
        [invoice] = self.fake.invoices.values()
        self.assertEqual([(line["item_id"], line["location_id"]) for line in invoice["line_items"]],
                         [(PEPPERMINT, STALL), (WAREHOUSE_ONLY, MAIN)])
        self.assertEqual((invoice["status"], invoice["balance"]), ("paid", 0))
        self.assertEqual((self.stock(PEPPERMINT, STALL), self.stock(WAREHOUSE_ONLY, MAIN)), (11, 7))
        # After Zoho is re-read the sale is not counted twice.
        self.sync.refresh_catalog(full=True)
        _, data = self.search("warehouse")
        self.assertEqual(data["items"][0]["locations"][0]["stock"], 7)

    def test_bad_location_on_a_sale_line_is_rejected(self):
        line = {"sku": "WH1", "name": "Warehouse-only Oil", "price": 30000, "quantity": 1, "zoho": WAREHOUSE_ONLY}
        for location in ("main", "", 901, "9" * 31):
            with self.subTest(location=location):
                status = self.sell([{**line, "location": location}])[0]
                self.assertEqual(status, 200 if location == "" else 400)  # empty means the stall
        no_zoho = {k: v for k, v in line.items() if k != "zoho"}
        self.assertEqual(self.sell([{**no_zoho, "location": MAIN}])[0], 400)

    def test_returnable_and_sendable_stock_count_unsent_sales_from_that_location(self):
        self.sell([{"sku": "LAV10", "name": "Lavender", "price": 40000, "quantity": 38, "zoho": LAVENDER, "location": MAIN}])
        status, data = self.move("to-stall", [(LAVENDER, 3)])
        self.assertEqual(status, 400)
        self.assertIn("Only 2 of Lavender Oil 10ml at that location", data["error"])
        self.assertEqual(self.move("to-stall", [(LAVENDER, 2)])[0], 200)


if __name__ == "__main__":
    unittest.main()
