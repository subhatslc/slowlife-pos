"""Tests the Zoho connection against a small fake Zoho Inventory server."""
import contextlib
import io
import json
import tempfile
import threading
import time
import unittest
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import zoho
from server import Ledger, normalized_sale

STALL, MAIN = "900", "901"


class FakeZoho(ThreadingHTTPServer):
    def __init__(self):
        super().__init__(("127.0.0.1", 0), FakeHandler)
        self.items = {
            "11": {"item_id": "11", "name": "TSLC Peppermint Oil 10ml", "sku": "PEP10", "rate": 350, "tax_percentage": 18,
                   "ean": "8901234567890", "product_type": "goods", "stock": {STALL: 12, MAIN: 100}},
            "12": {"item_id": "12", "name": "TSLC - Lavender Oil 10ml", "sku": "LAV10", "rate": 400, "tax_percentage": 18,
                   "product_type": "goods", "stock": {STALL: 5, MAIN: 40}},
            "13": {"item_id": "13", "name": "tslc: Warehouse-only Oil", "sku": "WH1", "rate": 300, "tax_percentage": 18,
                   "product_type": "goods", "stock": {MAIN: 9}},
            # Not TSLC products: the POS must never show, sell or move these.
            "21": {"item_id": "21", "name": "Coconut Oil 100ml", "sku": "COCO100", "rate": 200, "tax_percentage": 5,
                   "ean": "8900000000021", "product_type": "goods", "stock": {STALL: 30, MAIN: 80}},
            "22": {"item_id": "22", "name": "TSLCX Peppermint Lookalike", "sku": "TSLCX1", "rate": 100, "tax_percentage": 18,
                   "product_type": "goods", "stock": {STALL: 4, MAIN: 4}},
            "23": {"item_id": "23", "name": "Gift wrap by TSLC", "sku": "WRAP", "rate": 50, "tax_percentage": 18,
                   "product_type": "goods", "stock": {STALL: 10}},
        }
        self.invoices, self.payments, self.calls = {}, [], []
        self.fail_next_payment = False
        self.round_totals = False
        self.locations = [{"location_id": STALL, "location_name": "Stall", "status": "active"},
                          {"location_id": MAIN, "location_name": "Main", "status": "active"},
                          {"location_id": "902", "location_name": "Old godown", "status": "inactive"}]
        self.transfer_orders = {}
        self.limited = False           # the daily API limit is used up: True, or one app ("books")
        self.down = False              # every API call fails with 503
        self.lose_create_reply = False  # transfer order is created, but the reply is lost
        self.fail_mark = False          # mark-as-received fails once
        self.lock = threading.Lock()
        self.contacts = [
            {"contact_id": "77", "contact_name": "Stall Walk-in Customer", "contact_type": "customer", "notes": ""},
            {"contact_id": "78", "contact_name": "Walker Oils Pvt Ltd", "contact_type": "vendor", "notes": ""},
            {"contact_id": "79", "contact_name": "Asha Retail", "contact_type": "customer", "notes": "walk-in buyer"},
        ]
        self.codes = {"good-code"}

    def over_limit(self, path):
        return self.limited is True or bool(self.limited) and path.startswith(f"/{self.limited}/")

    def details(self, item_id):
        item = self.items[item_id]
        locations = [{"location_id": loc, "location_stock_on_hand": str(qty)} for loc, qty in item["stock"].items()]
        return {**{k: v for k, v in item.items() if k != "stock"}, "locations": locations}


LIMIT_REPLY = {"code": 45, "message": "The API call for this organization has exceeded the maximum call rate limit of 7,500"}


def shared_path(url):
    """Zoho Books answers like Zoho Inventory for the same organisation, but has no transfer orders."""
    if url.path.startswith("/books/v3/") and "transferorders" not in url.path:
        return url._replace(path=url.path.replace("/books/v3/", "/inventory/v1/", 1))
    return url


class FakeHandler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def reply(self, data, status=200):
        raw = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_POST(self):
        url = urlsplit(self.path)
        server = self.server
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        server.calls.append(("POST", url.path, body))
        if url.path == "/oauth/v2/token":
            query = {key: values[0] for key, values in parse_qs(url.query).items()}
            if query.get("grant_type") == "authorization_code":
                if query.get("code") not in server.codes:
                    return self.reply({"error": "invalid_code"})
                server.codes.discard(query["code"])  # codes work once
                return self.reply({"access_token": "token", "refresh_token": "saved-refresh", "expires_in": 3600,
                                   "api_domain": f"http://127.0.0.1:{server.server_port}"})
            return self.reply({"access_token": "token", "expires_in": 3600})
        assert self.headers["Authorization"] == "Zoho-oauthtoken token"
        if server.over_limit(url.path):
            return self.reply(LIMIT_REPLY, 429)
        url = shared_path(url)
        if server.down:
            return self.reply({"code": 1, "message": "Service unavailable"}, 503)
        if url.path == "/inventory/v1/transferorders":
            query = {key: values[0] for key, values in parse_qs(url.query).items()}
            assert query.get("ignore_auto_number_generation") == "true"
            with server.lock:
                if any(o["transfer_order_number"] == body["transfer_order_number"] for o in server.transfer_orders.values()):
                    return self.reply({"code": 1001, "message": "Transfer order number already exists."}, 400)
                for line in body["line_items"]:
                    stock = server.items[line["item_id"]]["stock"].get(body["from_location_id"], 0)
                    if line["quantity_transfer"] > stock:
                        return self.reply({"code": 2, "message": "Insufficient stock in the source location."}, 400)
                order_id = str(8000 + len(server.transfer_orders))
                order = {"transfer_order_id": order_id, "status": "in_transit", **body}
                server.transfer_orders[order_id] = order
            if server.lose_create_reply:
                server.lose_create_reply = False
                return self.reply({"code": 1, "message": "Gateway timeout"}, 504)
            return self.reply({"code": 0, "transfer_order": order}, 201)
        if url.path.endswith("/markastransferred"):
            if server.fail_mark:
                server.fail_mark = False
                return self.reply({"code": 1, "message": "Server busy"}, 503)
            assert parse_qs(url.query).get("date")
            with server.lock:
                order = server.transfer_orders[url.path.split("/")[-2]]
                if order["status"] != "transferred":
                    for line in order["line_items"]:
                        stock = server.items[line["item_id"]]["stock"]
                        stock[order["from_location_id"]] -= line["quantity_transfer"]
                        stock[order["to_location_id"]] = stock.get(order["to_location_id"], 0) + line["quantity_transfer"]
                    order["status"] = "transferred"
            return self.reply({"code": 0, "message": "The status of the Transfer Order has been updated."})
        if url.path == "/inventory/v1/invoices":
            invoice_id = str(5000 + len(server.invoices))
            total = 0.0
            for line in body["line_items"]:
                item = server.items[line["item_id"]]
                item["stock"][line["location_id"]] -= line["quantity"]
                total += line["rate"] * line["quantity"] - float(line.get("discount", 0))
            if server.round_totals:
                total = round(total)
            invoice = {"invoice_id": invoice_id, "invoice_number": f"INV-{len(server.invoices) + 1:05d}", "status": "draft",
                       "total": round(total, 2), "balance": round(total, 2), **body}
            server.invoices[invoice_id] = invoice
            return self.reply({"code": 0, "invoice": invoice}, 201)
        if url.path.endswith("/status/sent"):
            server.invoices[url.path.split("/")[-3]]["status"] = "sent"
            return self.reply({"code": 0})
        if url.path == "/inventory/v1/customerpayments":
            if server.fail_next_payment:
                server.fail_next_payment = False
                return self.reply({"code": 1, "message": "Server busy"}, 503)
            for applied in body["invoices"]:
                invoice = server.invoices[applied["invoice_id"]]
                invoice["balance"] = round(invoice["balance"] - applied["amount_applied"], 2)
                invoice["status"] = "paid" if invoice["balance"] <= 0 else "partially_paid"
            server.payments.append(body)
            return self.reply({"code": 0, "payment": {"payment_id": str(7000 + len(server.payments))}}, 201)
        self.reply({"code": 404, "message": "not found"}, 404)

    def do_GET(self):
        url = urlsplit(self.path)
        query = {key: values[0] for key, values in parse_qs(url.query).items()}
        server = self.server
        server.calls.append(("GET", url.path, query))
        parts = url.path.split("/")
        if server.over_limit(url.path):
            return self.reply(LIMIT_REPLY, 429)
        url = shared_path(url)
        if server.down and url.path != "/oauth/v2/token":
            return self.reply({"code": 1, "message": "Service unavailable"}, 503)
        if url.path == "/inventory/v1/organizations":
            return self.reply({"code": 0, "organizations": [{"organization_id": "1", "name": "Maduras Herbals"}]})
        if url.path == "/inventory/v1/contacts":
            assert "contact_type" not in query  # not a Zoho filter
            if "search_text" in query:
                text = query["search_text"].lower()
                found = [c for c in server.contacts if text in c["contact_name"].lower() or text in c["notes"].lower()]
            else:
                text = query.get("contact_name_contains", "").lower()
                found = [c for c in server.contacts if text in c["contact_name"].lower()]
            return self.reply({"code": 0, "contacts": found})
        if url.path == "/inventory/v1/locations":
            return self.reply({"code": 0, "locations": server.locations})
        if url.path == "/inventory/v1/transferorders":
            found = [o for o in server.transfer_orders.values() if o["transfer_order_number"] == query.get("transfer_order_number")]
            return self.reply({"code": 0, "transfer_orders": found})
        if url.path == "/inventory/v1/itemdetails":
            ids = query["item_ids"].split(",")
            if any(item_id not in server.items for item_id in ids):
                return self.reply({"code": 2006, "message": "Item does not exist."}, 404)
            return self.reply({"code": 0, "items": [server.details(item_id) for item_id in ids]})
        if url.path.startswith("/inventory/v1/items/") and parts[-1] not in server.items:
            return self.reply({"code": 2006, "message": "Item does not exist."}, 404)
        if url.path == "/inventory/v1/items":
            text = query.get("search_text", "").lower()
            items = [{k: v for k, v in item.items() if k != "stock"} for item in server.items.values()
                     if text in (item["name"] + " " + item["sku"]).lower()]
            return self.reply({"code": 0, "items": items, "page_context": {"has_more_page": False}})
        if url.path.startswith("/inventory/v1/items/"):
            return self.reply({"code": 0, "item": server.details(parts[-1])})
        if url.path == "/inventory/v1/invoices":
            found = [i for i in server.invoices.values() if i["reference_number"] == query.get("reference_number")]
            return self.reply({"code": 0, "invoices": found})
        if url.path.startswith("/inventory/v1/invoices/"):
            return self.reply({"code": 0, "invoice": server.invoices[parts[-1]]})
        self.reply({"code": 404, "message": "not found"}, 404)


class ZohoSyncTest(unittest.TestCase):
    app = "inventory"

    def setUp(self):
        self.fake = FakeZoho()
        threading.Thread(target=self.fake.serve_forever, daemon=True).start()
        self.addCleanup(self.fake.server_close)
        self.addCleanup(self.fake.shutdown)
        base = f"http://127.0.0.1:{self.fake.server_port}"
        files = tempfile.TemporaryDirectory()
        self.addCleanup(files.cleanup)
        path = Path(files.name) / "zoho.json"
        path.write_text(json.dumps({
            "app": self.app, "client_id": "id", "client_secret": "secret", "refresh_token": "refresh", "organization_id": "1",
            "location_id": STALL, "customer_id": "77", "accounts_url": base, "api_url": base,
        }))
        self.config = zoho.load_config(path)
        self.ledger = Ledger(Path(files.name) / "ledger.sqlite3")
        self.sync = zoho.ZohoSync(self.config, self.ledger, zoho.ZohoClient(self.config, min_interval=0))

    def sell(self, lines, discount=0, payment="UPI"):
        time.sleep(0.002)  # keep sale times after the connection time
        sale = normalized_sale({
            "id": str(uuid4()), "device": str(uuid4()), "time": datetime.now(timezone.utc).isoformat(),
            "payment": payment, "discount": discount, "items": lines,
        })
        sale["cashier"] = {"id": "c1", "name": "Asha"}
        self.ledger.add(sale)
        return sale

    def test_catalog_reads_only_stall_location_stock(self):
        self.sync.refresh_catalog(full=True)
        products = {p["sku"]: p for p in self.sync.catalog()}
        self.assertEqual(set(products), {"PEP10", "LAV10"})
        self.assertEqual((products["PEP10"]["stock"], products["PEP10"]["price"], products["PEP10"]["barcode"]), (12, 35000, "8901234567890"))
        self.sync.set_barcode("12", "123456")
        self.assertEqual({p["sku"]: p["barcode"] for p in self.sync.catalog()}["LAV10"], "123456")

    def test_stock_read_uses_few_api_calls(self):
        for number in range(100, 220):
            self.fake.items[str(number)] = {"item_id": str(number), "name": f"TSLC Oil {number}", "sku": f"OIL{number}", "rate": 100,
                                            "product_type": "goods", "stock": {STALL: 3}}
        self.sync.refresh_catalog(full=True)
        self.assertEqual(len(self.sync.catalog()), 122)
        self.fake.calls.clear()
        self.sync.refresh_catalog(full=False)
        self.assertEqual([path for _, path, _ in self.fake.calls], [zoho.APPS[self.app][1] + "/itemdetails"] * 3)

    def test_daily_limit_pauses_calls_and_keeps_stock_and_sales(self):
        self.sync.refresh_catalog(full=True)
        self.fake.limited = True
        self.sync.refresh_catalog(full=False)
        self.assertIn("daily API limit", self.sync.summary()["catalogError"])
        self.assertEqual(len(self.sync.catalog()), 2)
        sale = self.sell([{"sku": "PEP10", "name": "Peppermint", "price": 35000, "quantity": 1, "zoho": "11"}])
        self.fake.calls.clear()
        for _ in range(zoho.MAX_ATTEMPTS + 1):
            self.sync.record(sale["id"], next_try=0)
            self.sync.post_pending()
        self.assertEqual(self.fake.calls, [])
        self.assertEqual(self.sync.statuses([sale["id"]])[sale["id"]]["state"], "retrying")
        self.fake.limited = False
        self.sync.client.resume()
        self.sync.record(sale["id"], next_try=0)
        self.sync.post_pending()
        self.assertEqual(self.sync.statuses([sale["id"]])[sale["id"]]["state"], "paid")

    def test_full_read_cut_short_by_the_limit_is_done_again(self):
        self.fake.limited = True
        self.sync.refresh_catalog(full=True)
        self.assertFalse(self.sync.full_read_done())
        self.fake.limited = False
        self.sync.client.resume()
        self.sync.start()
        self.addCleanup(self.sync.wake.set)
        self.addCleanup(self.sync.stop.set)
        deadline = time.monotonic() + 5
        while not self.sync.full_read_done() and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertTrue(self.sync.full_read_done())
        self.assertEqual(len(self.sync.catalog()), 2)

    def test_prices_without_gst_are_grossed_up(self):
        self.config["prices_include_gst"] = False
        self.sync.refresh_catalog(full=True)
        self.assertEqual({p["sku"]: p["price"] for p in self.sync.catalog()}["PEP10"], 41300)

    def test_sale_becomes_one_paid_invoice_even_when_retried(self):
        self.sync.refresh_catalog(full=True)
        sale = self.sell([{"sku": "PEP10", "name": "Peppermint", "price": 35000, "quantity": 2, "zoho": "11"},
                          {"sku": "LAV10", "name": "Lavender", "price": 40000, "quantity": 1}], discount=5000)
        # Stock drops in the POS straight away, before Zoho has the invoice.
        self.assertEqual({p["sku"]: p["stock"] for p in self.sync.catalog()}, {"PEP10": 10, "LAV10": 4})
        self.fake.fail_next_payment = True
        self.sync.post_pending()
        self.assertEqual(self.sync.statuses([sale["id"]])[sale["id"]]["state"], "retrying")
        self.sync.retry(sale["id"])
        self.sync.post_pending()
        self.sync.post_pending()
        self.assertEqual(len(self.fake.invoices), 1)
        [invoice] = self.fake.invoices.values()
        self.assertEqual((invoice["status"], invoice["total"], invoice["balance"]), ("paid", 1050.0, 0))
        self.assertTrue(invoice["is_inclusive_tax"])
        self.assertEqual(invoice["reference_number"], "TSLC-" + sale["id"].upper())
        self.assertEqual([line["location_id"] for line in invoice["line_items"]], [STALL, STALL])
        self.assertIn("Asha", invoice["notes"])
        self.assertEqual(self.fake.payments[0]["payment_mode"], "Bank Transfer")
        self.assertEqual(self.sync.statuses([sale["id"]])[sale["id"]], {"state": "paid", "invoice": "INV-00001", "message": None})
        # After Zoho's stock is read again the sale is not subtracted twice.
        self.sync.refresh_catalog(full=False)
        self.assertEqual({p["sku"]: p["stock"] for p in self.sync.catalog()}, {"PEP10": 10, "LAV10": 4})

    def test_customer_details_are_optional_and_noted_on_the_invoice(self):
        self.sync.refresh_catalog(full=True)
        line = {"sku": "PEP10", "name": "Peppermint", "price": 35000, "quantity": 1, "zoho": "11"}
        body = {"id": str(uuid4()), "device": str(uuid4()), "time": datetime.now(timezone.utc).isoformat(), "payment": "Cash", "discount": 5000, "items": [line]}
        self.assertNotIn("customer", normalized_sale(body))
        self.assertNotIn("customer", normalized_sale({**body, "customer": {"name": "  "}}))
        sale = normalized_sale({**body, "customer": {"name": "Priya", "phone": "+91 98765 43210", "other": "x"}})
        self.assertEqual(sale["customer"], {"name": "Priya", "phone": "+91 98765 43210"})
        with self.assertRaises(Exception):
            normalized_sale({**body, "customer": {"name": "x" * 81}})
        self.ledger.add(sale)
        self.ledger.add(sale)  # sent twice by the phone
        self.sync.post_pending()
        invoice, = self.fake.invoices.values()
        self.assertIn("Customer: Priya, +91 98765 43210", invoice["notes"])
        self.assertEqual(invoice["total"], 300)

    def test_lost_reply_does_not_create_a_second_invoice(self):
        self.sync.refresh_catalog(full=True)
        sale = self.sell([{"sku": "PEP10", "name": "Peppermint", "price": 35000, "quantity": 1}])
        self.sync.post_pending()
        # Simulate the POS forgetting it already created the invoice (for example a crash mid-reply).
        with self.ledger.connect() as db:
            db.execute("UPDATE zoho_sales SET state='pending', invoice_id=NULL, payment_id=NULL WHERE sale_id=?", (sale["id"],))
        self.sync.post_pending()
        self.assertEqual((len(self.fake.invoices), len(self.fake.payments)), (1, 1))

    def test_total_mismatch_and_unknown_sku_need_attention(self):
        self.sync.refresh_catalog(full=True)
        self.fake.round_totals = True
        odd = self.sell([{"sku": "PEP10", "name": "Peppermint", "price": 35050, "quantity": 1}], payment="Cash")
        unknown = self.sell([{"sku": "NOPE", "name": "Mystery", "price": 100, "quantity": 1}])
        self.sync.post_pending()
        statuses = self.sync.statuses([odd["id"], unknown["id"]])
        self.assertEqual(statuses[odd["id"]]["state"], "review")
        self.assertEqual(statuses[unknown["id"]]["state"], "error")
        self.assertIn("NOPE", statuses[unknown["id"]]["message"])
        self.assertEqual(self.sync.summary()["attention"], 2)
        self.sync.mark_checked(odd["id"])
        self.sync.post_pending()
        self.assertEqual(self.sync.summary()["attention"], 1)
        self.assertEqual(len(self.fake.invoices), 1)

    def test_sales_before_connecting_are_not_sent(self):
        old = normalized_sale({"id": str(uuid4()), "device": str(uuid4()), "time": "2026-01-01T10:00:00+00:00",
                               "payment": "Cash", "discount": 0, "items": [{"sku": "PEP10", "name": "P", "price": 1, "quantity": 1}]})
        self.ledger.add(old)
        self.sync.refresh_catalog(full=True)
        self.sync.post_pending()
        self.assertEqual(self.fake.invoices, {})


class BooksSyncTest(ZohoSyncTest):
    """Everything above again, connected through Zoho Books."""
    app = "books"

    def test_selling_uses_only_books(self):
        self.sync.refresh_catalog(full=True)
        self.fake.limited = "inventory"
        sale = self.sell([{"sku": "PEP10", "name": "Peppermint", "price": 35000, "quantity": 1, "zoho": "11"}])
        self.sync.post_pending()
        self.sync.search("pepper")
        self.assertEqual(self.sync.statuses([sale["id"]])[sale["id"]]["state"], "paid")
        self.assertEqual({path.split("/")[1] for _, path, _ in self.fake.calls}, {"oauth", "books"})

    def test_stock_moved_inside_books_shows_at_the_next_check(self):
        self.sync.refresh_catalog(full=True)
        self.sync.config["stock_refresh_minutes"] = 0
        self.sync.start()
        self.addCleanup(self.sync.wake.set)
        self.addCleanup(self.sync.stop.set)
        self.fake.items["13"]["stock"][STALL] = 4  # was not at the stall before
        deadline = time.monotonic() + 5
        while len(self.sync.catalog()) < 3 and time.monotonic() < deadline:
            self.sync.wake.set()
            time.sleep(0.05)
        self.assertEqual({p["sku"]: p["stock"] for p in self.sync.catalog()}["WH1"], 4)

    def test_missing_location_stock_is_an_error_not_zero(self):
        self.sync.refresh_catalog(full=True)
        self.fake.details = lambda item_id: {k: v for k, v in self.fake.items[item_id].items() if k != "stock"}
        self.fake.calls.clear()
        self.sync.refresh_catalog(full=False)
        self.assertIn("stock tracking", self.sync.summary()["catalogError"])
        self.assertEqual(len(self.sync.catalog()), 2)
        self.assertEqual(len(self.fake.calls), 1)


class SetupTest(unittest.TestCase):
    def setUp(self):
        self.fake = FakeZoho()
        threading.Thread(target=self.fake.serve_forever, daemon=True).start()
        self.addCleanup(self.fake.server_close)
        self.addCleanup(self.fake.shutdown)
        self.original = zoho.INDIA_ACCOUNTS
        zoho.INDIA_ACCOUNTS = f"http://127.0.0.1:{self.fake.server_port}"
        self.addCleanup(setattr, zoho, "INDIA_ACCOUNTS", self.original)
        files = tempfile.TemporaryDirectory()
        self.addCleanup(files.cleanup)
        self.path = Path(files.name) / "zoho.json"

    def run_setup(self, answers):
        answers = iter(answers)
        prompts = []
        def ask(prompt):
            prompts.append(prompt)
            return next(answers)
        with contextlib.redirect_stdout(io.StringIO()) as output:
            try:
                zoho.setup(self.path, ask)
            except SystemExit as stop:
                return prompts, output.getvalue() + str(stop)
        return prompts, output.getvalue()

    def test_full_setup(self):
        _, output = self.run_setup(["id", "secret", "good-code", "1", "1", "Stall Walk-in Customer", "1", "y"])
        config = zoho.load_config(self.path)
        self.assertEqual((config["organization_id"], config["location_id"], config["customer_id"], config["refresh_token"]),
                         ("1", STALL, "77", "saved-refresh"))
        self.assertIn("Customer: Stall Walk-in Customer", output)

    def test_setup_uses_only_books(self):
        self.fake.limited = "inventory"
        _, output = self.run_setup(["id", "secret", "good-code", "1", "1", "walk", "1", "y"])
        self.assertEqual(zoho.load_config(self.path)["app"], "books")
        self.assertIn("ZohoBooks.fullaccess.all", output)
        self.assertNotIn("Inventory", output)
        self.assertEqual({call[1].split("/")[1] for call in self.fake.calls}, {"oauth", "books"})

    def test_older_inventory_connection_keeps_working_until_setup_replaces_it(self):
        old = {"client_id": "a", "client_secret": "b", "refresh_token": "old", "organization_id": "1", "location_id": STALL, "customer_id": "77"}
        self.path.write_text(json.dumps(old))
        self.assertEqual(zoho.load_config(self.path)["app"], "inventory")
        prompts, _ = self.run_setup(["id", "secret", "good-code", "1", "1", "walk", "1", "y"])
        self.assertFalse(any("already saved" in prompt for prompt in prompts))  # its sign-in cannot use Books
        config = zoho.load_config(self.path)
        self.assertEqual((config["app"], config["refresh_token"]), ("books", "saved-refresh"))

    def test_lists_leave_out_suppliers_and_inactive_locations(self):
        prompts, output = self.run_setup(["id", "secret", "good-code", "1", "2", "walk", "1", "n"])
        self.assertIn("1. Stall Walk-in Customer", output)
        self.assertNotIn("Walker Oils", output)   # a supplier, not a customer
        self.assertNotIn("Asha Retail", output)   # matched only on its notes
        self.assertNotIn("Old godown", output)    # inactive location
        config = zoho.load_config(self.path)
        self.assertEqual((config["location_id"], config["prices_include_gst"]), (MAIN, False))

    def test_customer_not_found_then_found_on_second_try(self):
        _, output = self.run_setup(["id", "secret", "good-code", "1", "1", "Counter sale", "y", "walk-in", "1", "y"])
        self.assertIn("No active customer matching 'Counter sale'", output)
        self.assertEqual(zoho.load_config(self.path)["customer_id"], "77")

    def test_paused_setup_resumes_without_a_new_code(self):
        _, output = self.run_setup(["id", "secret", "good-code", "1", "1", "Counter sale", "n"])
        self.assertIn("Setup paused", output)
        with self.assertRaises(SystemExit):
            zoho.load_config(self.path)  # not usable until finished, so the POS will not start half-connected
        # The code was used up, but the saved sign-in is reused.
        prompts, output = self.run_setup(["y", "1", "1", "walk", "1", "y"])
        self.assertFalse(any("code" in prompt.lower() for prompt in prompts))
        self.assertEqual(zoho.load_config(self.path)["customer_id"], "77")

    def test_rejected_code_saves_nothing(self):
        _, output = self.run_setup(["id", "secret", "old-code"])
        self.assertIn("did not accept the code", output)
        self.assertFalse(self.path.exists())


if __name__ == "__main__":
    unittest.main()
