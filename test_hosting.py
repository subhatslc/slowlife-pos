"""First-time setup, the Connect Zoho Books screen and daily backups of a hosted POS."""
import json
import os
import sqlite3
import tempfile
import threading
import time
import unittest
from contextlib import closing
from datetime import datetime, timezone
from http.client import HTTPConnection
from pathlib import Path
from uuid import uuid4

import zoho
from server import Ledger, POSServer
from test_zoho import MAIN, STALL, FakeZoho

CODE = "one-time-setup-code"


class HostedTest(unittest.TestCase):
    def setUp(self):
        self.fake = FakeZoho()
        threading.Thread(target=self.fake.serve_forever, daemon=True).start()
        self.addCleanup(self.fake.server_close)
        self.addCleanup(self.fake.shutdown)
        self.addCleanup(setattr, zoho, "INDIA_ACCOUNTS", zoho.INDIA_ACCOUNTS)
        zoho.INDIA_ACCOUNTS = f"http://127.0.0.1:{self.fake.server_port}"
        files = tempfile.TemporaryDirectory()
        self.addCleanup(files.cleanup)
        self.folder = Path(files.name)
        self.config = self.folder / "zoho.json"
        self.ledger = Ledger(self.folder / "ledger.sqlite3")
        self.server = POSServer(0, self.ledger, setup_code=CODE, zoho_config=self.config)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.addCleanup(lambda: self.server.zoho and self.server.zoho.finish())
        self.cookie = ""

    def request(self, method, path, body=None, cookie=None):
        conn = HTTPConnection("127.0.0.1", self.server.server_port)
        try:
            headers = {"Cookie": self.cookie if cookie is None else cookie}
            if body is not None:
                headers.update({"Content-Type": "application/json", "Origin": f"http://127.0.0.1:{self.server.server_port}"})
            conn.request(method, path, None if body is None else json.dumps(body), headers)
            response = conn.getresponse()
            return response.status, json.loads(response.read()), response.getheader("Set-Cookie")
        finally:
            conn.close()

    def first_setup(self, **changes):
        return self.request("POST", "/api/setup", {"code": CODE, "adminPassword": "admin-pass-1", "cashierName": "Asha",
                                                   "cashierPassword": "asha-pass", **changes})

    def sign_in(self, role="admin", password="admin-pass-1"):
        status, _, cookie = self.request("POST", "/api/login", {"role": role, "name": "Asha", "password": password}, "")
        self.assertEqual(status, 200)
        return cookie.split(";", 1)[0]

    def step(self, name, **fields):
        return self.request("POST", "/api/zoho/connection", {"step": name, **fields})[:2]

    def connect(self, location=STALL, gst=True):
        self.assertEqual(self.step("organization", id="1")[0], 200)
        self.assertEqual(self.step("customers", search="walk")[1]["customers"], [{"id": "77", "name": "Stall Walk-in Customer"}])
        return self.step("finish", location=location, customer="77", pricesIncludeGst=gst)

    def test_first_setup_needs_the_code_and_works_once(self):
        self.assertTrue(self.request("GET", "/api/session")[1]["setup"])
        self.assertEqual(self.request("POST", "/api/login", {"role": "admin", "password": ""})[0], 401)
        self.assertEqual(self.first_setup(code="wrong")[0], 400)
        self.assertEqual(self.first_setup(adminPassword="short")[0], 400)
        self.assertEqual(self.first_setup(cashierPassword="admin-pass-1")[0], 400)
        self.assertEqual(self.ledger.credentials(), {})
        self.assertEqual(self.ledger.cashiers(), [])
        self.assertEqual(self.first_setup()[0], 200)
        self.assertNotIn("setup", self.request("GET", "/api/session")[1])
        self.assertEqual(self.first_setup(adminPassword="someone-else")[0], 409)
        self.sign_in()
        self.sign_in("cashier", "asha-pass")

    def test_setup_code_cannot_be_guessed_quickly(self):
        for _ in range(10):
            self.first_setup(code="wrong")
        self.assertEqual(self.first_setup()[0], 429)

    def test_setup_is_closed_without_a_code(self):
        self.server.setup_code = ""
        self.assertNotIn("setup", self.request("GET", "/api/session")[1])
        self.assertEqual(self.first_setup(code="")[0], 409)

    def test_connect_sell_and_change_location(self):
        self.first_setup()
        self.cookie = self.sign_in("cashier", "asha-pass")
        self.assertEqual(self.step("reuse")[0], 403)
        self.assertEqual(self.request("GET", "/api/zoho/connection")[0], 403)
        self.cookie = self.sign_in()
        self.assertEqual(self.step("organization", id="1")[0], 400)  # not signed in to Zoho yet
        self.assertEqual(self.step("reuse")[0], 400)
        self.assertEqual(self.step("sign-in", clientId="id", clientSecret="secret", code="old")[0], 400)
        self.assertFalse(self.config.exists())
        status, data = self.step("sign-in", clientId="id", clientSecret="secret", code="good-code")
        self.assertEqual((status, data["organizations"]), (200, [{"id": "1", "name": "Maduras Herbals"}]))
        self.assertEqual(self.step("finish", location=STALL, customer="77", pricesIncludeGst=True)[0], 400)
        self.assertEqual(self.connect(location="999")[0], 400)
        self.assertFalse(self.config.exists())
        status, data = self.connect()
        self.assertEqual((status, data["connected"], data["location"], data["customer"]), (200, True, "Stall", "Stall Walk-in Customer"))
        shown = json.dumps(self.request("GET", "/api/zoho/connection")[1])
        self.assertNotIn("secret", shown)
        self.assertNotIn("saved-refresh", shown)
        if os.name == "posix":
            self.assertEqual(self.config.stat().st_mode & 0o777, 0o600)
        self.server.zoho.client.min_interval = 0
        self.wait(lambda: len(self.request("GET", "/api/catalog")[1]["products"]) == 2)
        sale = {"id": str(uuid4()), "device": str(uuid4()), "time": datetime.now(timezone.utc).isoformat(), "payment": "UPI", "discount": 0,
                "items": [{"sku": "PEP10", "name": "Peppermint Oil 10ml", "price": 35000, "quantity": 2, "zoho": "11"}]}
        self.assertEqual(self.request("POST", "/api/sales", sale)[0], 200)
        self.wait(lambda: self.request("GET", "/api/zoho")[1]["posted"] == 1)
        # Change the location with the saved sign-in: no new code, stock from the new place, nothing sent twice.
        first = self.server.zoho
        self.assertEqual(self.step("reuse")[0], 200)
        self.assertEqual(self.connect(location=MAIN)[0], 200)
        self.assertFalse(first.thread.is_alive())
        self.server.zoho.client.min_interval = 0
        self.wait(lambda: len(self.request("GET", "/api/catalog")[1]["products"]) == 3)
        self.assertEqual(len(self.fake.invoices), 1)

    def wait(self, ready):
        for _ in range(200):
            if ready():
                return
            time.sleep(0.1)
        self.fail("Timed out.")

    def test_gst_is_added_from_zoho_india_tax_preferences(self):
        item = {"tax_percentage": 0, "item_tax_preferences": [{"tax_specification": "inter", "tax_percentage": 12},
                                                             {"tax_specification": "intra", "tax_percentage": 18}]}
        self.assertEqual(zoho.gst_percentage(item), 18)
        self.assertEqual(zoho.gst_percentage({"tax_percentage": 5}), 5)
        self.assertEqual(zoho.gst_percentage({}), 0)

    def test_daily_backup_is_readable_and_old_ones_go(self):
        self.first_setup()
        backups = self.folder / "backups"
        backups.mkdir()
        for day in range(1, 32):
            (backups / f"ledger-2020-01-{day:02}.sqlite3").touch()
        made = self.ledger.backup(backups)
        self.assertIsNone(self.ledger.backup(backups))
        with closing(sqlite3.connect(made)) as copy:
            self.assertEqual(copy.execute("SELECT name FROM cashiers").fetchall(), [("Asha",)])
        self.assertEqual(len(list(backups.glob("*.sqlite3"))), 30)
        self.assertTrue(made.exists())


if __name__ == "__main__":
    unittest.main()
