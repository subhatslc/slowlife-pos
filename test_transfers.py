"""Admin stock transfers between the stall and other Zoho locations.

Runs the real POS server against the fake Zoho server from test_zoho.
"""
import json
import tempfile
import threading
import time
import unittest
from datetime import datetime, timezone
from http.client import HTTPConnection
from pathlib import Path
from uuid import uuid4

import zoho
from server import Ledger, POSServer
from test_zoho import MAIN, STALL, FakeZoho

PEPPERMINT, LAVENDER, WAREHOUSE_ONLY = "11", "12", "13"


class ZohoServerTest(unittest.TestCase):
    """The real POS server connected to the fake Zoho, with an admin and a cashier signed in."""
    app = "inventory"

    def setUp(self):
        self.fake = FakeZoho()
        threading.Thread(target=self.fake.serve_forever, daemon=True).start()
        self.addCleanup(self.fake.server_close)
        self.addCleanup(self.fake.shutdown)
        base = f"http://127.0.0.1:{self.fake.server_port}"
        files = tempfile.TemporaryDirectory()
        self.addCleanup(files.cleanup)
        config_path = Path(files.name) / "zoho.json"
        config_path.write_text(json.dumps({
            "app": self.app, "client_id": "id", "client_secret": "secret", "refresh_token": "refresh", "organization_id": "1",
            "location_id": STALL, "customer_id": "77", "accounts_url": base, "api_url": base,
        }))
        config = zoho.load_config(config_path)
        self.ledger = Ledger(Path(files.name) / "ledger.sqlite3")
        self.ledger.save_passwords({"admin": "admin-pass"})
        self.ledger.add_cashier("Asha", "asha-pass")
        self.sync = zoho.ZohoSync(config, self.ledger, zoho.ZohoClient(config, min_interval=0))
        self.sync.refresh_catalog(full=True)
        self.server = POSServer(0, self.ledger, self.sync)
        worker = threading.Thread(target=self.server.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(worker.join)
        self.addCleanup(self.server.shutdown)
        self.origin = f"http://127.0.0.1:{self.server.server_port}"
        self.admin = self.sign_in({"role": "admin", "password": "admin-pass"})
        self.cashier = self.sign_in({"role": "cashier", "name": "Asha", "password": "asha-pass"})

    # ---- helpers -------------------------------------------------------------------------

    def request(self, method, path, cookie="", body=None, server=None):
        conn = HTTPConnection("127.0.0.1", (server or self.server).server_port, timeout=30)
        try:
            headers = {"Cookie": cookie}
            if body is not None:
                headers.update({"Content-Type": "application/json", "Origin": f"http://127.0.0.1:{(server or self.server).server_port}"})
            conn.request(method, path, json.dumps(body) if body is not None else None, headers)
            response = conn.getresponse()
            return response.status, json.loads(response.read()), response.getheader("Set-Cookie")
        finally:
            conn.close()

    def sign_in(self, body, server=None):
        status, _, cookie = self.request("POST", "/api/login", body=body, server=server)
        self.assertEqual(status, 200)
        return cookie.split(";", 1)[0]

    def move(self, direction, lines, transfer_id=None, other=MAIN, cookie=None):
        body = {"id": transfer_id or str(uuid4()), "direction": direction, "otherLocation": other,
                "lines": [{"itemId": item, "quantity": quantity} for item, quantity in lines]}
        status, data, _ = self.request("POST", "/api/transfers", self.admin if cookie is None else cookie, body)
        return status, data

    def stock(self, item, location):
        return self.fake.items[item]["stock"].get(location, 0)

    def stall_catalog(self, cookie=None):
        status, data, _ = self.request("GET", "/api/catalog", cookie or self.cashier)
        self.assertEqual(status, 200)
        return {p["zoho"]: p["stock"] for p in data["products"]}

    def sell_at_stall(self, item, quantity):
        status, _, _ = self.request("POST", "/api/sales", self.cashier, {
            "id": str(uuid4()), "device": str(uuid4()), "time": datetime.now(timezone.utc).isoformat(),
            "payment": "Cash", "discount": 0,
            "items": [{"sku": self.fake.items[item]["sku"], "name": "x", "price": 100, "quantity": quantity, "zoho": item}],
        })
        self.assertEqual(status, 200)



class PauseTest(ZohoServerTest):
    def act(self, action, cookie=None, **extra):
        return self.request("POST", "/api/zoho", cookie or self.admin, {"action": action, **extra})[0]

    def report(self):
        return self.request("GET", "/api/zoho", self.admin)[1]

    def test_only_admins_can_pause(self):
        self.assertEqual(self.act("pause", self.cashier), 403)
        self.assertFalse(self.report()["paused"])

    def test_pause_stops_every_call_but_selling_continues(self):
        self.request("GET", "/api/zoho/search?q=pepper", self.cashier)  # location names are now known
        self.assertEqual(self.act("pause"), 200)
        self.fake.calls.clear()
        self.sell_at_stall(PEPPERMINT, 2)
        self.sync.post_pending()
        self.sync.refresh_catalog(full=False)
        self.assertEqual(self.stall_catalog()[PEPPERMINT], 10)
        self.sync.status.pop("locations")  # as after a restart
        found = self.request("GET", "/api/zoho/search?q=pepper", self.cashier)[1]
        self.assertEqual([loc["name"] for loc in found["items"][0]["locations"]], ["Stall", "Main"])
        self.request("GET", "/api/zoho/search?q=nothing", self.cashier)
        self.assertEqual(self.act("refresh"), 400)
        status, data = self.move("to-stall", [(PEPPERMINT, 1)])
        self.assertEqual(status, 502)
        self.assertIn("paused", data["error"])
        self.assertEqual(self.fake.calls, [])
        report = self.report()
        self.assertEqual((report["paused"], report["waiting"], report["attention"], report["catalogError"]), (True, 1, 0, None))

    def test_pause_survives_a_restart(self):
        self.act("pause")
        again = zoho.ZohoSync(self.sync.config, self.ledger, zoho.ZohoClient(self.sync.config, min_interval=0))
        self.assertTrue(again.paused)
        again.set_paused(False)
        self.assertFalse(zoho.ZohoSync(self.sync.config, self.ledger, zoho.ZohoClient(self.sync.config)).paused)

    def test_resume_sends_waiting_sales_once_and_reads_stock(self):
        self.act("pause")
        self.sync.start()
        self.addCleanup(self.sync.wake.set)
        self.addCleanup(self.sync.stop.set)
        self.sell_at_stall(PEPPERMINT, 2)
        self.fake.items[LAVENDER]["stock"][STALL] = 9
        time.sleep(0.2)
        self.assertEqual(len(self.fake.invoices), 0)
        self.assertEqual(self.act("resume"), 200)
        deadline = time.monotonic() + 5
        while self.stall_catalog() != {PEPPERMINT: 10, LAVENDER: 9} and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertEqual(self.stall_catalog(), {PEPPERMINT: 10, LAVENDER: 9})
        self.assertEqual(len(self.fake.invoices), 1)
        self.assertEqual((self.report()["posted"], self.report()["waiting"]), (1, 0))


class TransferTest(ZohoServerTest):
    # ---- access --------------------------------------------------------------------------

    def test_only_admins_can_see_or_move_stock(self):
        body = {"id": str(uuid4()), "direction": "to-stall", "otherLocation": MAIN, "lines": [{"itemId": PEPPERMINT, "quantity": 1}]}
        self.assertEqual(self.request("GET", "/api/transfers")[0], 401)
        self.assertEqual(self.request("POST", "/api/transfers", body=body)[0], 401)
        self.assertEqual(self.request("GET", "/api/transfers", self.cashier)[0], 403)
        self.assertEqual(self.request("POST", "/api/transfers", self.cashier, body)[0], 403)
        self.assertEqual(self.request("GET", "/api/transfers", self.admin)[0], 200)
        self.assertEqual(self.fake.transfer_orders, {})

    def test_requests_from_other_sites_are_refused(self):
        conn = HTTPConnection("127.0.0.1", self.server.server_port)
        body = json.dumps({"id": str(uuid4()), "direction": "to-stall", "otherLocation": MAIN,
                           "lines": [{"itemId": PEPPERMINT, "quantity": 1}]})
        conn.request("POST", "/api/transfers", body, {"Cookie": self.admin, "Content-Type": "application/json",
                                                       "Origin": "https://evil.example"})
        self.assertEqual(conn.getresponse().status, 400)
        conn.close()
        self.assertEqual(self.fake.transfer_orders, {})

    def test_without_zoho_transfers_are_unavailable(self):
        files = tempfile.TemporaryDirectory()
        self.addCleanup(files.cleanup)
        ledger = Ledger(Path(files.name) / "plain.sqlite3")
        ledger.save_passwords({"admin": "admin-pass"})
        plain = POSServer(0, ledger)
        threading.Thread(target=plain.serve_forever, daemon=True).start()
        self.addCleanup(plain.server_close)
        self.addCleanup(plain.shutdown)
        admin = self.sign_in({"role": "admin", "password": "admin-pass"}, server=plain)
        self.assertEqual(self.request("GET", "/api/transfers", admin, server=plain)[0], 400)
        body = {"id": str(uuid4()), "direction": "to-stall", "otherLocation": MAIN, "lines": [{"itemId": "11", "quantity": 1}]}
        self.assertEqual(self.request("POST", "/api/transfers", admin, body, server=plain)[0], 400)

    # ---- options -------------------------------------------------------------------------

    def test_options_list_locations_items_and_stock(self):
        status, data, _ = self.request("GET", "/api/transfers", self.admin)
        self.assertEqual(status, 200)
        self.assertEqual(data["stall"], {"id": STALL, "name": "Stall"})
        self.assertEqual(data["locations"], [{"id": MAIN, "name": "Main"}])  # stall and inactive locations left out
        items = {item["zoho"]: item for item in data["items"]}
        self.assertEqual(set(items), {PEPPERMINT, LAVENDER, WAREHOUSE_ONLY})  # items with no stall stock can still be sent
        self.assertEqual((items[PEPPERMINT]["stock"], items[PEPPERMINT]["locations"][MAIN]), (12, 100))
        self.assertEqual(items[WAREHOUSE_ONLY]["stock"], 0)
        self.assertEqual(data["transfers"], [])

    def test_options_report_when_zoho_is_down(self):
        self.fake.down = True
        status, data, _ = self.request("GET", "/api/transfers", self.admin)
        self.assertEqual(status, 502)
        self.assertIn("Zoho", data["error"])

    # ---- validation ----------------------------------------------------------------------

    def test_invalid_requests_are_rejected_before_zoho(self):
        good = {"id": str(uuid4()), "direction": "to-stall", "otherLocation": MAIN, "lines": [{"itemId": PEPPERMINT, "quantity": 1}]}
        bad = [
            {**good, "id": "not-a-uuid"},
            {**good, "id": None},
            {**good, "direction": "sideways"},
            {**good, "direction": None},
            {**good, "otherLocation": None},
            {**good, "otherLocation": 901},
            {**good, "otherLocation": "main"},
            {**good, "otherLocation": "9" * 31},
            {**good, "lines": []},
            {**good, "lines": None},
            {**good, "lines": "11"},
            {**good, "lines": [{"itemId": str(n), "quantity": 1} for n in range(201)]},
            {**good, "lines": [{"itemId": PEPPERMINT, "quantity": 1}, {"itemId": PEPPERMINT, "quantity": 2}]},
            {**good, "lines": [{"itemId": PEPPERMINT, "quantity": 0}]},
            {**good, "lines": [{"itemId": PEPPERMINT, "quantity": -3}]},
            {**good, "lines": [{"itemId": PEPPERMINT, "quantity": 1.5}]},
            {**good, "lines": [{"itemId": PEPPERMINT, "quantity": "2"}]},
            {**good, "lines": [{"itemId": PEPPERMINT, "quantity": True}]},
            {**good, "lines": [{"itemId": PEPPERMINT, "quantity": 100_001}]},
            {**good, "lines": [{"itemId": PEPPERMINT}]},
            {**good, "lines": [{"itemId": 11, "quantity": 1}]},
            {**good, "lines": [{"itemId": "PEP10", "quantity": 1}]},
            {**good, "lines": ["11"]},
        ]
        for body in bad:
            with self.subTest(body=body):
                self.assertEqual(self.request("POST", "/api/transfers", self.admin, body)[0], 400)
        self.assertEqual(self.fake.transfer_orders, {})

    def test_location_checks(self):
        status, data = self.move("to-stall", [(PEPPERMINT, 1)], other=STALL)
        self.assertEqual(status, 400)
        self.assertIn("other than the stall", data["error"])
        self.assertEqual(self.move("to-stall", [(PEPPERMINT, 1)], other="999")[0], 400)  # unknown
        self.assertEqual(self.move("to-stall", [(PEPPERMINT, 1)], other="902")[0], 400)  # inactive
        self.assertEqual(self.fake.transfer_orders, {})

    def test_unknown_item_is_rejected(self):
        status, data = self.move("to-stall", [(PEPPERMINT, 1), ("999", 1)])
        self.assertEqual(status, 400)
        self.assertIn("999", data["error"])
        self.assertEqual(self.fake.transfer_orders, {})

    # ---- sending stock to the stall ------------------------------------------------------

    def test_send_stock_to_the_stall(self):
        status, data = self.move("to-stall", [(PEPPERMINT, 10), (WAREHOUSE_ONLY, 4)])
        self.assertEqual(status, 200)
        self.assertEqual(data["state"], "done")
        self.assertTrue(data["number"].startswith("POS-TO-"))
        [order] = self.fake.transfer_orders.values()
        self.assertEqual((order["from_location_id"], order["to_location_id"], order["status"]), (MAIN, STALL, "transferred"))
        self.assertEqual(order["transfer_order_number"], data["number"])
        self.assertEqual([(l["item_id"], l["name"], l["quantity_transfer"]) for l in order["line_items"]],
                         [(PEPPERMINT, "TSLC Peppermint Oil 10ml", 10), (WAREHOUSE_ONLY, "tslc: Warehouse-only Oil", 4)])
        self.assertEqual((self.stock(PEPPERMINT, MAIN), self.stock(PEPPERMINT, STALL)), (90, 22))
        # The stall sees the new stock straight away, including an item it did not have before.
        self.assertEqual(self.stall_catalog(), {PEPPERMINT: 22, LAVENDER: 5, WAREHOUSE_ONLY: 4})
        history = self.request("GET", "/api/transfers", self.admin)[1]["transfers"]
        self.assertEqual([(t["number"], t["direction"], t["state"]) for t in history], [(data["number"], "to-stall", "done")])

    def test_cannot_send_more_than_the_source_location_has(self):
        status, data = self.move("to-stall", [(PEPPERMINT, 5), (LAVENDER, 41)])
        self.assertEqual(status, 400)
        self.assertIn("Only 40 of Lavender Oil 10ml at that location", data["error"])
        self.assertEqual(self.fake.transfer_orders, {})
        self.assertEqual(self.stock(PEPPERMINT, STALL), 12)
        # Exactly the available amount is fine.
        self.assertEqual(self.move("to-stall", [(LAVENDER, 40)])[0], 200)
        self.assertEqual(self.stock(LAVENDER, MAIN), 0)

    def test_source_stock_is_checked_live_not_from_an_old_read(self):
        self.fake.items[PEPPERMINT]["stock"][MAIN] = 3  # sold online since the POS last read Zoho
        status, data = self.move("to-stall", [(PEPPERMINT, 5)])
        self.assertEqual(status, 400)
        self.assertIn("Only 3", data["error"])

    # ---- returning leftovers -------------------------------------------------------------

    def test_return_leftovers(self):
        status, data = self.move("from-stall", [(PEPPERMINT, 12), (LAVENDER, 2)])
        self.assertEqual(status, 200)
        [order] = self.fake.transfer_orders.values()
        self.assertEqual((order["from_location_id"], order["to_location_id"]), (STALL, MAIN))
        self.assertEqual((self.stock(PEPPERMINT, STALL), self.stock(PEPPERMINT, MAIN)), (0, 112))
        # Fully returned items drop off the stall screen.
        self.assertEqual(self.stall_catalog(), {LAVENDER: 3})

    def test_cannot_return_more_than_is_at_the_stall(self):
        status, data = self.move("from-stall", [(LAVENDER, 6)])
        self.assertEqual(status, 400)
        self.assertIn("Only 5 of Lavender Oil 10ml at the stall", data["error"])
        self.assertEqual(self.move("from-stall", [(WAREHOUSE_ONLY, 1)])[0], 400)  # nothing of it at the stall
        self.assertEqual(self.fake.transfer_orders, {})

    def test_sales_not_yet_in_zoho_cannot_be_returned(self):
        self.sell_at_stall(PEPPERMINT, 3)  # sold at the stall, invoice not sent to Zoho yet
        self.assertEqual(self.stock(PEPPERMINT, STALL), 12)
        status, data = self.move("from-stall", [(PEPPERMINT, 12)])
        self.assertEqual(status, 400)
        self.assertIn("Only 9", data["error"])
        self.assertEqual(self.move("from-stall", [(PEPPERMINT, 9)])[0], 200)
        self.assertEqual(self.stall_catalog()[PEPPERMINT] if PEPPERMINT in self.stall_catalog() else 0, 0)

    # ---- repeats and failures ------------------------------------------------------------

    def test_resending_the_same_transfer_does_nothing_new(self):
        transfer_id = str(uuid4())
        first = self.move("to-stall", [(PEPPERMINT, 2)], transfer_id)
        second = self.move("to-stall", [(PEPPERMINT, 2)], transfer_id)
        self.assertEqual(first, second)
        self.assertEqual(len(self.fake.transfer_orders), 1)
        self.assertEqual(self.stock(PEPPERMINT, STALL), 14)

    def test_same_id_with_different_items_is_refused(self):
        transfer_id = str(uuid4())
        self.assertEqual(self.move("to-stall", [(PEPPERMINT, 2)], transfer_id)[0], 200)
        status, data = self.move("to-stall", [(PEPPERMINT, 3)], transfer_id)
        self.assertEqual(status, 400)
        self.assertIn("different items", data["error"])
        self.assertEqual(self.move("from-stall", [(PEPPERMINT, 2)], transfer_id)[0], 400)
        self.assertEqual(len(self.fake.transfer_orders), 1)

    def test_lost_reply_then_retry_makes_one_transfer(self):
        transfer_id = str(uuid4())
        self.fake.lose_create_reply = True
        status, data = self.move("to-stall", [(PEPPERMINT, 5)], transfer_id)
        self.assertEqual(status, 502)
        self.assertEqual(self.request("GET", "/api/transfers", self.admin)[1]["transfers"][0]["state"], "error")
        # Zoho did create it; the retry must find it rather than create a second one.
        status, data = self.move("to-stall", [(PEPPERMINT, 5)], transfer_id)
        self.assertEqual((status, data["state"]), (200, "done"))
        self.assertEqual(len(self.fake.transfer_orders), 1)
        self.assertEqual((self.stock(PEPPERMINT, MAIN), self.stock(PEPPERMINT, STALL)), (95, 17))

    def test_failed_receive_step_is_finished_on_retry(self):
        transfer_id = str(uuid4())
        self.fake.fail_mark = True
        self.assertEqual(self.move("from-stall", [(LAVENDER, 5)], transfer_id)[0], 502)
        [order] = self.fake.transfer_orders.values()
        self.assertEqual(order["status"], "in_transit")
        self.assertEqual(self.move("from-stall", [(LAVENDER, 5)], transfer_id)[0], 200)
        self.assertEqual((order["status"], self.stock(LAVENDER, STALL), self.stock(LAVENDER, MAIN)), ("transferred", 0, 45))
        self.assertEqual(len(self.fake.transfer_orders), 1)

    def test_zoho_down_creates_nothing_and_can_be_retried(self):
        transfer_id = str(uuid4())
        self.fake.down = True
        status, data = self.move("to-stall", [(PEPPERMINT, 1)], transfer_id)
        self.assertEqual(status, 502)
        self.assertIn("Zoho", data["error"])
        self.fake.down = False
        self.assertEqual(self.move("to-stall", [(PEPPERMINT, 1)], transfer_id)[0], 200)
        self.assertEqual(len(self.fake.transfer_orders), 1)

    def test_double_click_sends_one_transfer(self):
        transfer_id = str(uuid4())
        results = []
        threads = [threading.Thread(target=lambda: results.append(self.move("to-stall", [(PEPPERMINT, 4)], transfer_id)))
                   for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual([status for status, _ in results], [200] * 4)
        self.assertEqual(len(self.fake.transfer_orders), 1)
        self.assertEqual(self.stock(PEPPERMINT, STALL), 16)

    def test_two_transfers_cannot_together_take_more_than_exists(self):
        results = []
        threads = [threading.Thread(target=lambda: results.append(self.move("from-stall", [(LAVENDER, 4)])[0]))
                   for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(sorted(results), [200, 400])
        self.assertEqual(self.stock(LAVENDER, STALL), 1)

    def test_decimal_stock_from_zoho_is_read_as_whole_units(self):
        self.fake.items[LAVENDER]["stock"][STALL] = "5.000000"
        self.sync.refresh_catalog(full=False)
        self.assertEqual(self.stall_catalog()[LAVENDER], 5)
        self.fake.items[LAVENDER]["stock"][STALL] = 5


class BooksOnlyTest(ZohoServerTest):
    app = "books"

    def test_nothing_reaches_zoho_inventory(self):
        catalog = self.request("GET", "/api/catalog", self.admin)[1]
        self.assertFalse(catalog["transfers"])
        for status, data in (self.request("GET", "/api/transfers", self.admin)[:2], self.move("to-stall", [(PEPPERMINT, 1)])):
            self.assertEqual(status, 400)
            self.assertIn("inside Zoho Books", data["error"])
        with self.assertRaises(zoho.ZohoError):
            self.sync.transfer(str(uuid4()), "to-stall", MAIN, [{"itemId": PEPPERMINT, "quantity": 1}])
        self.sell_at_stall(PEPPERMINT, 2)
        self.sync.post_pending()
        self.request("GET", "/api/zoho/search?q=pepper", self.cashier)
        self.sync.refresh_catalog(full=False)
        self.assertEqual(self.stall_catalog()[PEPPERMINT], 10)
        self.assertEqual({path.split("/")[1] for _, path, _ in self.fake.calls}, {"oauth", "books"})


if __name__ == "__main__":
    unittest.main()
