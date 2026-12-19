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
        ledger.save_passwords({"admin": "test-admin-pass"})
        self.asha = ledger.add_cashier("Asha", "test-cashier-pass")
        self.ravi = ledger.add_cashier("Ravi", "ravi-pass")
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

    def sign_in(self, role, name="Asha", password=None):
        body = {"role": role, "password": password or ("test-admin-pass" if role == "admin" else "test-cashier-pass")}
        if role == "cashier":
            body["name"] = name
        status, data, cookie = self.request("POST", "/api/login", body=body)
        self.assertEqual((status, data["role"]), (200, role))
        self.assertIn("HttpOnly", cookie)
        return cookie.split(";", 1)[0]

    def test_admin_password_and_cashier_management(self):
        admin = self.sign_in("admin")
        cashier = self.sign_in("cashier")
        self.assertEqual(self.request("GET", "/api/session", cashier)[1], {"role": "cashier", "id": self.asha, "name": "Asha"})
        body = {"currentPassword": "test-admin-pass", "newPassword": "a1"}
        self.assertEqual(self.request("POST", "/api/passwords", body=body)[0], 401)
        self.assertEqual(self.request("POST", "/api/passwords", cashier, body)[0], 403)
        self.assertEqual(self.request("POST", "/api/passwords", admin, {**body, "currentPassword": "wrong"})[0], 400)
        self.assertEqual(self.request("POST", "/api/passwords", admin, body)[0], 200)
        self.assertEqual(self.request("POST", "/api/login", body={"role": "admin", "password": "a1"})[0], 200)
        self.assertEqual(self.request("GET", "/api/session", cashier)[1]["name"], "Asha")
        # Wrong name, wrong password and case-insensitive name.
        self.assertEqual(self.request("POST", "/api/login", body={"role": "cashier", "name": "Nobody", "password": "x"})[0], 401)
        self.assertEqual(self.request("POST", "/api/login", body={"role": "cashier", "name": "Asha", "password": "ravi-pass"})[0], 401)
        self.assertEqual(self.request("POST", "/api/login", body={"role": "cashier", "name": "  ravi ", "password": "ravi-pass"})[1]["name"], "Ravi")
        # Cashier management is admin-only.
        self.assertEqual(self.request("GET", "/api/cashiers", cashier)[0], 403)
        self.assertEqual(self.request("POST", "/api/cashiers", cashier, {"name": "Meena", "password": "m"})[0], 403)
        self.assertEqual(self.request("POST", "/api/cashiers", admin, {"name": "asha", "password": "m"})[0], 409)
        self.assertEqual(self.request("POST", "/api/cashiers", admin, {"name": "Meena", "password": "a1"})[0], 400)
        status, created, _ = self.request("POST", "/api/cashiers", admin, {"name": "Meena", "password": "meena-pass"})
        self.assertEqual(status, 200)
        names = [c["name"] for c in self.request("GET", "/api/cashiers", admin)[1]]
        self.assertEqual(names, ["Asha", "Meena", "Ravi"])
        meena = self.sign_in("cashier", "Meena", "meena-pass")
        # Reset password signs Meena out; turning Asha off blocks her sign-in.
        self.assertEqual(self.request("POST", "/api/cashiers", admin, {"id": created["id"], "password": "new-meena"})[0], 200)
        self.assertEqual(self.request("GET", "/api/session", meena)[1], {"role": None})
        self.sign_in("cashier", "Meena", "new-meena")
        self.assertEqual(self.request("POST", "/api/cashiers", admin, {"id": self.asha, "active": False})[0], 200)
        self.assertEqual(self.request("GET", "/api/session", cashier)[1], {"role": None})
        self.assertEqual(self.request("POST", "/api/login", body={"role": "cashier", "name": "Asha", "password": "test-cashier-pass"})[0], 401)
        self.assertEqual(self.request("POST", "/api/cashiers", admin, {"id": self.asha, "active": True})[0], 200)
        self.sign_in("cashier")

    def test_sales_are_credited_to_each_cashier(self):
        admin = self.sign_in("admin")
        asha = self.sign_in("cashier")
        ravi = self.sign_in("cashier", "Ravi", "ravi-pass")
        day = datetime.now(INDIA).date().isoformat()
        def sale(**extra):
            return {"id": str(uuid4()), "device": str(uuid4()), "time": datetime.now(timezone.utc).isoformat(),
                    "payment": "Cash", "discount": 0, "items": [{"sku": "TEA", "name": "Tea", "price": 100, "quantity": 1}], **extra}
        plain, queued, forged = sale(), sale(cashierId=self.asha), sale(cashierId="made-up")
        self.assertEqual(self.request("POST", "/api/sales", asha, plain)[0], 200)
        # Asha's offline sale uploads after Ravi signs in on the same device: still Asha's.
        self.assertEqual(self.request("POST", "/api/sales", ravi, queued)[0], 200)
        self.assertEqual(self.request("POST", "/api/sales", ravi, forged)[0], 200)
        # Re-sending the same receipt under another sign-in is not a conflict.
        self.assertEqual(self.request("POST", "/api/sales", ravi, plain)[0], 200)
        history = {s["id"]: s["cashier"]["name"] for s in self.request("GET", "/api/sales?day=" + day, admin)[1]}
        self.assertEqual(history, {plain["id"]: "Asha", queued["id"]: "Asha", forged["id"]: "Ravi"})

    def test_legacy_shared_cashier_password_still_works(self):
        legacy = Path(self.database).with_name("legacy.sqlite3")
        Ledger(legacy).save_passwords({"admin": "old-admin", "cashier": "old-cashier"})
        migrated = Ledger(legacy)
        self.assertEqual(set(migrated.credentials()), {"admin"})
        [cashier] = migrated.cashiers()
        self.assertEqual(cashier["name"], "Cashier")
        self.assertTrue(verify_password("old-cashier", cashier["secret"]))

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
