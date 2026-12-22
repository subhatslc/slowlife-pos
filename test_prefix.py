"""Only Zoho items named with the TSLC prefix reach the POS, and they are shown without it."""
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from urllib.parse import quote

import zoho
from server import Ledger
from test_transfers import LAVENDER, PEPPERMINT, WAREHOUSE_ONLY, ZohoServerTest
from test_zoho import MAIN, STALL

COCONUT, LOOKALIKE, WRAP = "21", "22", "23"


class NamesTest(unittest.TestCase):
    def test_which_names_count_and_how_they_are_shown(self):
        cases = {
            "TSLC Peppermint Oil": "Peppermint Oil",
            "TSLC - Lavender": "Lavender",
            "tslc:Rose": "Rose",
            "TSLC_Tea": "Tea",
            "  TSLC  |  Basil ": "Basil",
            "TSLC/Neem": "Neem",
            "TSLC": "TSLC",      # nothing after the prefix: keep the name rather than show a blank
            "TSLC - ": "TSLC - ",
        }
        for name, shown in cases.items():
            with self.subTest(name=name):
                self.assertTrue(zoho.is_pos_item(name, "TSLC"))
                self.assertEqual(zoho.display_name(name, "TSLC"), shown)
        for name in ("TSLCX Oil", "Coconut TSLC", "Gift wrap by TSLC", "", None, "TSL Oil", "XTSLC Oil"):
            with self.subTest(name=name):
                self.assertFalse(zoho.is_pos_item(name, "TSLC"))

    def test_prefix_with_symbols_and_no_prefix(self):
        self.assertTrue(zoho.is_pos_item("M&H Rose", "M&H"))
        self.assertEqual(zoho.display_name("M&H Rose", "M&H"), "Rose")
        self.assertFalse(zoho.is_pos_item("MXH Rose", "M&H"))
        self.assertTrue(zoho.is_pos_item("Anything", ""))
        self.assertEqual(zoho.display_name("TSLC Rose", ""), "TSLC Rose")


class PrefixTest(ZohoServerTest):
    def search(self, text):
        status, data, _ = self.request("GET", "/api/zoho/search?q=" + quote(text), self.cashier)
        self.assertEqual(status, 200)
        return {item["zoho"]: item["name"] for item in data["items"]}

    def test_stall_stock_shows_only_tslc_items_without_the_prefix(self):
        status, data, _ = self.request("GET", "/api/catalog", self.cashier)
        names = {p["zoho"]: p["name"] for p in data["products"]}
        # Coconut, the look-alike and the gift wrap all have stall stock but are not TSLC products.
        self.assertEqual(names, {PEPPERMINT: "Peppermint Oil 10ml", LAVENDER: "Lavender Oil 10ml"})

    def test_full_read_asks_zoho_for_tslc_names_only(self):
        listing = [query for method, path, query in self.fake.calls if method == "GET" and path == "/inventory/v1/items"]
        self.assertTrue(listing and all(query.get("name_startswith") == "TSLC" for query in listing))
        details = {item_id for _, path, query in self.fake.calls if path == "/inventory/v1/itemdetails" for item_id in query["item_ids"].split(",")}
        self.assertEqual(details, {PEPPERMINT, LAVENDER, WAREHOUSE_ONLY})  # other items' stock is never fetched

    def test_checkout_search_finds_only_tslc_items(self):
        self.assertEqual(self.search("oil"), {PEPPERMINT: "Peppermint Oil 10ml", LAVENDER: "Lavender Oil 10ml",
                                              WAREHOUSE_ONLY: "Warehouse-only Oil"})
        self.assertEqual(self.search("tslc"), self.search("oil"))  # the prefix itself lists every POS product
        self.assertEqual(self.search("coconut"), {})                # live Zoho lookup still filters
        self.assertEqual(self.search("8900000000021"), {})          # nor by barcode
        self.assertEqual(self.search("COCO100"), {})                # nor by SKU
        self.assertEqual(self.search("lookalike"), {})
        self.assertEqual(self.search("wrap"), {})
        self.assertFalse(self.ledger.connect().execute(
            "SELECT 1 FROM zoho_items WHERE item_id IN (?, ?, ?)", (COCONUT, LOOKALIKE, WRAP)).fetchone())

    def test_move_stock_lists_and_moves_only_tslc_items(self):
        status, data, _ = self.request("GET", "/api/transfers", self.admin)
        self.assertEqual({item["zoho"] for item in data["items"]}, {PEPPERMINT, LAVENDER, WAREHOUSE_ONLY})
        self.assertIn("Lavender Oil 10ml", {item["name"] for item in data["items"]})
        status, data = self.move("from-stall", [(COCONUT, 1)])
        self.assertEqual(status, 400)
        self.assertIn("not a TSLC product", data["error"])
        self.assertEqual(self.fake.transfer_orders, {})
        # A short name in a stock message.
        status, data = self.move("from-stall", [(LAVENDER, 6)])
        self.assertIn("Only 5 of Lavender Oil 10ml at the stall", data["error"])

    def test_renaming_in_zoho_adds_or_removes_items(self):
        self.fake.items[LAVENDER]["name"] = "Lavender Oil 10ml (old stock)"   # prefix removed in Zoho
        self.fake.items[COCONUT]["name"] = "TSLC Coconut Oil 100ml"           # prefix added in Zoho
        self.sync.refresh_catalog(full=False)  # a regular stall check sees the rename and drops it at once
        self.assertEqual(self.stall_catalog(), {PEPPERMINT: 12})
        self.sync.refresh_catalog(full=True)
        self.assertEqual(self.stall_catalog(), {PEPPERMINT: 12, COCONUT: 30})
        self.assertEqual(self.search("coconut"), {COCONUT: "Coconut Oil 100ml"})

    def test_sales_of_tslc_items_still_invoice_the_right_zoho_item(self):
        status, _, _ = self.request("POST", "/api/sales", self.cashier, {
            "id": "00000000-0000-4000-8000-000000000001", "device": "00000000-0000-4000-8000-000000000002",
            "time": "2999-01-01T00:00:00+00:00", "payment": "Cash", "discount": 0,
            "items": [{"sku": "LAV10", "name": "Lavender Oil 10ml", "price": 40000, "quantity": 1}],
        })
        self.assertEqual(status, 200)
        self.sync.post_pending()
        [invoice] = self.fake.invoices.values()
        self.assertEqual([line["item_id"] for line in invoice["line_items"]], [LAVENDER])


class SettingsTest(unittest.TestCase):
    def setUp(self):
        from test_zoho import FakeZoho
        import threading
        self.fake = FakeZoho()
        threading.Thread(target=self.fake.serve_forever, daemon=True).start()
        self.addCleanup(self.fake.server_close)
        self.addCleanup(self.fake.shutdown)
        files = tempfile.TemporaryDirectory()
        self.addCleanup(files.cleanup)
        self.dir = Path(files.name)

    def sync_with(self, **settings):
        base = f"http://127.0.0.1:{self.fake.server_port}"
        path = self.dir / "zoho.json"
        path.write_text(json.dumps({"client_id": "i", "client_secret": "s", "refresh_token": "r", "organization_id": "1",
                                    "location_id": STALL, "customer_id": "77", "accounts_url": base, "api_url": base, **settings}))
        config = zoho.load_config(path)
        ledger = Ledger(self.dir / "ledger.sqlite3")
        return zoho.ZohoSync(config, ledger, zoho.ZohoClient(config, min_interval=0)), ledger

    def test_default_prefix_is_tslc(self):
        sync, _ = self.sync_with()
        self.assertEqual(sync.config["item_name_prefix"], "TSLC")

    def test_empty_prefix_uses_every_item(self):
        sync, _ = self.sync_with(item_name_prefix="")
        sync.refresh_catalog(full=True)
        names = {p["zoho"]: p["name"] for p in sync.catalog()}
        self.assertEqual(names[COCONUT], "Coconut Oil 100ml")
        self.assertEqual(names[PEPPERMINT], "TSLC Peppermint Oil 10ml")  # nothing is stripped either

    def test_upgrade_clears_the_old_copy_and_keeps_barcodes(self):
        ledger = Ledger(self.dir / "ledger.sqlite3")
        with sqlite3.connect(self.dir / "ledger.sqlite3") as db:  # the table as the previous version made it
            db.executescript("""
                CREATE TABLE zoho_items (item_id TEXT PRIMARY KEY, name TEXT NOT NULL, sku TEXT NOT NULL, price INTEGER NOT NULL,
                    stock INTEGER NOT NULL, barcode TEXT NOT NULL DEFAULT '', checked TEXT NOT NULL, active INTEGER NOT NULL,
                    locations TEXT NOT NULL DEFAULT '{}');
                INSERT INTO zoho_items VALUES ('21', 'Coconut Oil 100ml', 'COCO100', 20000, 30, '', '2026-01-01', 1, '{}');
                CREATE TABLE barcodes (item_id TEXT PRIMARY KEY, barcode TEXT NOT NULL);
                INSERT INTO barcodes VALUES ('12', '5551234');
            """)
        sync, ledger = self.sync_with()
        self.assertEqual(sync.catalog(), [])  # the old copy, with Coconut in it, is gone
        sync.refresh_catalog(full=True)
        products = {p["zoho"]: p for p in sync.catalog()}
        self.assertEqual(set(products), {PEPPERMINT, LAVENDER})
        self.assertEqual(products[LAVENDER]["barcode"], "5551234")


if __name__ == "__main__":
    unittest.main()
