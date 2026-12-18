import json
import tempfile
import threading
import unittest
from datetime import datetime, timezone
from http.client import HTTPConnection
from pathlib import Path
from uuid import uuid4

from server import INDIA, Ledger, POSServer, verify_password


class PermissionsTest(unittest.TestCase):
    def setUp(self):
        files = tempfile.TemporaryDirectory()
        self.addCleanup(files.cleanup)
        self.database = Path(files.name) / "test.sqlite3"
        ledger = Ledger(self.database)
        ledger.save_passwords({
            "admin": "test-admin-pass", "cashier": "test-cashier-pass",
        })
        self.server = POSServer(0, ledger)
        worker = threading.Thread(target=self.server.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(worker.join)
        self.addCleanup(self.server.shutdown)
        self.origin = f"http://127.0.0.1:{self.server.server_port}"

    def request(self, method, path, cookie="", body=None, origin=None):
        conn = HTTPConnection("127.0.0.1", self.server.server_port)
        with self.subTest(method=method, path=path):
            try:
                headers = {"Cookie": cookie}
                if body is not None:
                    headers.update({"Content-Type": "application/json", "Origin": origin or self.origin})
                conn.request(method, path, json.dumps(body) if body is not None else None, headers)
                response = conn.getresponse()
                return response.status, json.loads(response.read()), response.getheader("Set-Cookie")
            finally:
                conn.close()

    def sign_in(self, role):
        status, data, cookie = self.request("POST", "/api/login", body={"role": role, "password": f"test-{role}-pass"})
        self.assertEqual((status, data), (200, {"role": role}))
        self.assertIn("HttpOnly", cookie)
        return cookie.split(";", 1)[0]

    def test_only_admin_can_persist_password_changes(self):
        admin = self.sign_in("admin")
        cashier = self.sign_in("cashier")
        body = {"role": "cashier", "currentPassword": "test-admin-pass", "newPassword": "c2"}
        self.assertEqual(self.request("POST", "/api/passwords", body=body)[0], 401)
        self.assertEqual(self.request("POST", "/api/passwords", cashier, body)[0], 403)
        self.assertEqual(self.request("POST", "/api/passwords", admin, {**body, "currentPassword": "wrong"})[0], 400)
        self.assertEqual(self.request("POST", "/api/passwords", admin, {**body, "newPassword": "test-admin-pass"})[0], 400)
        self.assertEqual(self.request("POST", "/api/passwords", admin, body)[0], 200)
        self.assertEqual(self.request("GET", "/api/session", cashier)[1], {"role": None})
        self.assertEqual(self.request("GET", "/api/session", admin)[1], {"role": "admin"})
        self.assertEqual(self.request("POST", "/api/login", body={"role": "cashier", "password": "test-cashier-pass"})[0], 401)
        self.assertEqual(self.request("POST", "/api/login", body={"role": "cashier", "password": "c2"})[0], 200)
        self.assertTrue(verify_password("c2", Ledger(self.database).credentials()["cashier"]))
        admin_change = {**body, "role": "admin", "newPassword": "a1"}
        self.assertEqual(self.request("POST", "/api/passwords", admin, admin_change)[0], 200)
        self.assertEqual(self.request("POST", "/api/login", body={"role": "admin", "password": "a1"})[0], 200)

    def test_cashier_sale_admin_report_and_refund(self):
        admin = self.sign_in("admin")
        cashier = self.sign_in("cashier")
        day = datetime.now(INDIA).date().isoformat()
        report = "/api/sales?day=" + day
        sale = {
            "id": str(uuid4()), "device": str(uuid4()), "time": datetime.now(timezone.utc).isoformat(),
            "payment": "UPI", "discount": 101,
            "items": [{"sku": "TEA", "name": "Tea", "price": 10000, "quantity": 3}],
        }
        self.assertEqual(self.request("GET", report)[0], 401)
        self.assertEqual(self.request("GET", report, cashier)[0], 403)
        self.assertEqual(self.request("POST", "/api/sales", cashier, sale, "https://elsewhere.example")[0], 400)
        self.assertEqual(self.request("POST", "/api/sales", cashier, sale)[0], 200)
        self.assertEqual(self.request("POST", "/api/sales", cashier, sale)[0], 200)
        self.assertEqual(self.request("POST", "/api/sales", cashier, {**sale, "discount": 102})[0], 409)
        refund = {"id": str(uuid4()), "saleId": sale["id"], "quantities": {"TEA": 2}, "restock": True}
        self.assertEqual(self.request("POST", "/api/refunds", cashier, refund)[0], 403)
        self.assertEqual(self.request("POST", "/api/refunds", admin, refund)[0], 200)
        self.assertEqual(self.request("POST", "/api/refunds", admin, refund)[0], 200)
        self.assertEqual(self.request("POST", "/api/refunds", admin, {**refund, "id": str(uuid4())})[0], 400)
        status, history, _ = self.request("GET", report, admin)
        self.assertEqual((status, len(history)), (200, 1))
        self.assertEqual(history[0]["total"], 29899)
        self.assertEqual([record["total"] for record in history[0]["returns"]], [19932])
        self.assertEqual(self.request("GET", "/api/restocks?device=" + sale["device"], cashier)[1], [
            {"id": refund["id"], "items": [{"sku": "TEA", "quantity": 2}]}
        ])
        self.assertEqual(self.request("GET", "/api/restocks?device=" + str(uuid4()), cashier)[1], [])
        self.assertEqual(self.request("POST", "/api/logout", admin, {})[0], 200)
        self.assertEqual(self.request("GET", report, admin)[0], 401)


if __name__ == "__main__":
    unittest.main()
