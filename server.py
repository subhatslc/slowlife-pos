"""Local POS server. Expose through a trusted HTTPS proxy for phone testing."""
import argparse
import getpass
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

ROOT = Path(__file__).resolve().parent
INDIA = timezone(timedelta(hours=5, minutes=30))
SESSION_DURATION = 12 * 60 * 60
ROLES = ("admin", "cashier")
PASSWORD_ROUNDS = 600_000
STATIC = {
    "/": "index.html", "/index.html": "index.html", "/app.js": "app.js",
    "/register.js": "register.js", "/store.js": "store.js", "/scanner.js": "scanner.js",
    "/style.css": "style.css", "/sw.js": "sw.js",
    "/node_modules/@zxing/library/umd/index.min.js": "node_modules/@zxing/library/umd/index.min.js",
}
MIME = {".js": "text/javascript", ".html": "text/html", ".css": "text/css"}


class ClientError(Exception):
    def __init__(self, status, message):
        self.status = status
        super().__init__(message)


def require(condition, message="Invalid request."):
    if not condition:
        raise ClientError(400, message)


def password_hash(password, salt):
    return hashlib.pbkdf2_hmac("sha256", password.encode(), salt, PASSWORD_ROUNDS)


def verify_password(password, stored):
    salt, digest = stored
    return hmac.compare_digest(password_hash(password, salt), digest)


def uuid(value):
    require(isinstance(value, str) and len(value) == 36)
    require(str(UUID(value)) == value)
    return value


def integer(value, limit):
    return type(value) is int and 0 <= value <= limit


def normalized_sale(body):
    sale_id, device = uuid(body["id"]), uuid(body["device"])
    timestamp = datetime.fromisoformat(body["time"])
    require(timestamp.tzinfo is not None)
    require(body["payment"] in ("Cash", "UPI", "Card"))
    require(isinstance(body["items"], list) and 0 < len(body["items"]) <= 500)
    items = []
    seen = set()
    for line in body["items"]:
        sku, name, price, quantity = (line[key] for key in ("sku", "name", "price", "quantity"))
        require(isinstance(sku, str) and 0 < len(sku) <= 80 and sku not in seen)
        require(isinstance(name, str) and 0 < len(name) <= 120)
        require(integer(price, 999_999_999) and integer(quantity, 1_000_000) and quantity > 0)
        seen.add(sku)
        items.append({"sku": sku, "name": name, "price": price, "quantity": quantity})
    subtotal = sum(line["price"] * line["quantity"] for line in items)
    require(subtotal <= 9_007_199_254_740_991 and integer(body["discount"], subtotal))
    discount = body["discount"]
    running = allocated = 0
    for line in items:
        gross = line["price"] * line["quantity"]
        running += gross
        cumulative = (discount * running + subtotal // 2) // subtotal if subtotal else 0
        line["net"] = gross - (cumulative - allocated)
        allocated = cumulative
    return {
        "id": sale_id, "device": device, "time": timestamp.astimezone(timezone.utc).isoformat(timespec="milliseconds"),
        "payment": body["payment"], "items": items, "subtotal": subtotal, "discount": discount,
        "total": subtotal - discount, "returns": [],
    }


class Ledger:
    def __init__(self, path):
        self.path = path
        with self.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS credentials (role TEXT PRIMARY KEY, salt BLOB NOT NULL, digest BLOB NOT NULL);
                CREATE TABLE IF NOT EXISTS sales (id TEXT PRIMARY KEY, device TEXT NOT NULL, day TEXT NOT NULL, payload TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS refunds (id TEXT PRIMARY KEY, sale_id TEXT NOT NULL, day TEXT NOT NULL, payload TEXT NOT NULL);
                CREATE INDEX IF NOT EXISTS sales_day ON sales(day);
                CREATE INDEX IF NOT EXISTS refunds_day ON refunds(day);
                CREATE INDEX IF NOT EXISTS refunds_sale ON refunds(sale_id);
                CREATE INDEX IF NOT EXISTS sales_device ON sales(device);
            """)

    def connect(self):
        return sqlite3.connect(self.path, timeout=10)

    def credentials(self):
        with self.connect() as db:
            return {role: (salt, digest) for role, salt, digest in db.execute("SELECT role, salt, digest FROM credentials")}

    def save_passwords(self, passwords, *, initialize=False):
        credentials = {}
        for role, password in passwords.items():
            salt = secrets.token_bytes(16)
            credentials[role] = (salt, password_hash(password, salt))
        with self.connect() as db:
            statement = "INSERT OR IGNORE" if initialize else "INSERT OR REPLACE"
            db.executemany(f"{statement} INTO credentials VALUES (?, ?, ?)", (
                (role, salt, digest) for role, (salt, digest) in credentials.items()
            ))
        return credentials

    def add(self, sale):
        payload = json.dumps(sale)
        with self.connect() as db:
            db.execute("INSERT OR IGNORE INTO sales VALUES (?, ?, ?, ?)", (
                sale["id"], sale["device"], self.day(sale["time"]), payload,
            ))
            existing, = db.execute("SELECT payload FROM sales WHERE id=?", (sale["id"],)).fetchone()
            if existing != payload:
                raise ClientError(409, "Receipt ID already belongs to another sale.")

    @staticmethod
    def day(timestamp):
        return datetime.fromisoformat(timestamp).astimezone(INDIA).date().isoformat()

    @staticmethod
    def refunds(db, sale_id):
        return [json.loads(row[0]) for row in db.execute("SELECT payload FROM refunds WHERE sale_id=? ORDER BY rowid", (sale_id,))]

    def history(self, day):
        with self.connect() as db:
            db.execute("BEGIN")
            rows = db.execute("""
                SELECT payload FROM sales WHERE day=? OR id IN (SELECT sale_id FROM refunds WHERE day=?)
            """, (day, day))
            sales = [json.loads(row[0]) for row in rows]
            for sale in sales:
                sale["returns"] = self.refunds(db, sale["id"])
            return sales

    def refund(self, body):
        sale_id, refund_id = uuid(body["saleId"]), uuid(body["id"])
        quantities, restock = body["quantities"], body["restock"]
        require(isinstance(quantities, dict) and type(restock) is bool)
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT payload FROM sales WHERE id=?", (sale_id,)).fetchone()
            if row is None:
                raise ClientError(404, "Original sale unavailable.")
            sale = json.loads(row[0])
            previous = self.refunds(db, sale_id)
            for refund in previous:
                if refund["id"] == refund_id:
                    original = {item["sku"]: item["quantity"] for item in refund["items"]}
                    if original != {sku: n for sku, n in quantities.items() if n} or refund["restock"] != restock:
                        raise ClientError(409, "That refund was already recorded with different details.")
                    return
            require(set(quantities) <= {item["sku"] for item in sale["items"]})
            lines = []
            for item in sale["items"]:
                quantity = quantities.get(item["sku"], 0)
                require(integer(quantity, item["quantity"]))
                if not quantity:
                    continue
                prior = [line for refund in previous for line in refund["items"] if line["sku"] == item["sku"]]
                returned = sum(line["quantity"] for line in prior) + quantity
                require(returned <= item["quantity"], "Return quantity exceeds the remaining units.")
                amount = item["net"] * returned // item["quantity"] - sum(line["amount"] for line in prior)
                lines.append({"sku": item["sku"], "name": item["name"], "quantity": quantity, "amount": amount})
            require(lines, "Enter at least one return quantity.")
            timestamp = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
            refund = {"id": refund_id, "time": timestamp, "items": lines, "restock": restock, "total": sum(line["amount"] for line in lines)}
            db.execute("INSERT INTO refunds VALUES (?, ?, ?, ?)", (refund_id, sale_id, self.day(timestamp), json.dumps(refund)))

    def restocks(self, device):
        with self.connect() as db:
            rows = db.execute("SELECT r.payload FROM refunds r JOIN sales s ON s.id=r.sale_id WHERE s.device=?", (device,))
            records = [json.loads(row[0]) for row in rows]
            return [
                {"id": record["id"], "items": [{"sku": line["sku"], "quantity": line["quantity"]} for line in record["items"]]}
                for record in records if record["restock"]
            ]


class POSServer(ThreadingHTTPServer):
    def __init__(self, port, ledger):
        super().__init__(("127.0.0.1", port), Handler)
        self.ledger = ledger
        self.passwords = ledger.credentials()
        self.sessions = {}
        self.attempts = {}
        self.lock = threading.Lock()


class Handler(BaseHTTPRequestHandler):
    def send_bytes(self, code, data, content_type, cookie=None):
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
        if cookie:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()
        self.wfile.write(data)

    def reply(self, data, status=200, cookie=None):
        self.send_bytes(status, json.dumps(data).encode(), "application/json", cookie)

    def session(self):
        jar = SimpleCookie()
        try:
            jar.load(self.headers.get("Cookie", ""))
        except CookieError:
            return "", None
        token = jar["pos_session"].value if "pos_session" in jar else ""
        with self.server.lock:
            role, expires = self.server.sessions.get(token, (None, 0))
            if expires <= time.monotonic():
                self.server.sessions.pop(token, None)
                return token, None
        return token, role

    def cookie(self, token, age):
        local = self.headers.get("Host") in (f"localhost:{self.server.server_port}", f"127.0.0.1:{self.server.server_port}")
        secure = "" if local else "; Secure"
        return f"pos_session={token}; Path=/; HttpOnly; SameSite=Strict; Max-Age={age}{secure}"

    def read_body(self):
        origin = self.headers.get("Origin", "")
        host = self.headers.get("Host", "")
        local_hosts = (f"localhost:{self.server.server_port}", f"127.0.0.1:{self.server.server_port}")
        require(origin == f"https://{host}" or (host in local_hosts and origin == f"http://{host}"), "Invalid request origin.")
        require(self.headers.get_content_type() == "application/json")
        size = int(self.headers.get("Content-Length", "0"))
        require(0 < size <= 256_000)
        body = json.loads(self.rfile.read(size))
        require(isinstance(body, dict))
        return body

    def check_password(self, role, password, attempt_key, now, error_status=401):
        attempts = [entry for entry in self.server.attempts.get(attempt_key, []) if entry > now - 60]
        if len(attempts) >= 10:
            raise ClientError(429, "Too many attempts. Try again in a minute.")
        if not verify_password(password, self.server.passwords[role]):
            self.server.attempts[attempt_key] = attempts + [now]
            raise ClientError(error_status, "Incorrect password.")
        self.server.attempts.pop(attempt_key, None)

    def login(self, body, old_token):
        role, password = body.get("role"), body.get("password")
        require(role in ROLES and isinstance(password, str))
        with self.server.lock:
            now = time.monotonic()
            self.check_password(role, password, role, now)
            self.server.sessions = {key: value for key, value in self.server.sessions.items() if value[1] > now and key != old_token}
            token = secrets.token_urlsafe(32)
            self.server.sessions[token] = (role, now + SESSION_DURATION)
        self.reply({"role": role}, cookie=self.cookie(token, SESSION_DURATION))

    def change_password(self, body, token):
        current, role, password = (body.get(key) for key in ("currentPassword", "role", "newPassword"))
        require(isinstance(current, str) and role in ROLES)
        require(isinstance(password, str) and password.strip(), "Enter a nonblank new password.")
        other_role = "cashier" if role == "admin" else "admin"
        with self.server.lock:
            now = time.monotonic()
            active_role, expires = self.server.sessions.get(token, (None, 0))
            if active_role != "admin" or expires <= now:
                raise ClientError(401, "Sign in again as admin.")
            self.check_password("admin", current, "change-password", now, error_status=400)
            if verify_password(password, self.server.passwords[other_role]):
                raise ClientError(400, "Use different passwords for admin and cashier.")
            self.server.passwords.update(self.server.ledger.save_passwords({role: password}))
            self.server.sessions = {
                key: value for key, value in self.server.sessions.items() if key == token or value[0] != role
            }
        self.reply({})

    def route(self):
        url = urlsplit(self.path)
        if self.command == "GET" and url.path in STATIC:
            path = ROOT / STATIC[url.path]
            if not path.is_file():
                raise ClientError(404, "File unavailable.")
            self.send_bytes(200, path.read_bytes(), MIME[path.suffix] + "; charset=utf-8")
            return
        token, role = self.session()
        action = self.command, url.path
        if action == ("GET", "/api/session"):
            return self.reply({"role": role})
        if action == ("POST", "/api/login"):
            return self.login(self.read_body(), token)
        if action == ("POST", "/api/logout"):
            self.read_body()
            with self.server.lock:
                self.server.sessions.pop(token, None)
            return self.reply({}, cookie=self.cookie("", 0))
        if not url.path.startswith("/api/"):
            raise ClientError(404, "Page unavailable.")
        if role is None:
            raise ClientError(401, "Sign in to continue.")
        protected = (("GET", "/api/sales"), ("POST", "/api/refunds"), ("POST", "/api/passwords"))
        if action in protected and role != "admin":
            raise ClientError(403, "Admin access required.")
        if action == ("POST", "/api/passwords"):
            return self.change_password(self.read_body(), token)
        if action == ("GET", "/api/sales"):
            day = parse_qs(url.query).get("day", [""])[0]
            require(re.fullmatch(r"\d{4}-\d{2}-\d{2}", day))
            return self.reply(self.server.ledger.history(day))
        if action == ("POST", "/api/sales"):
            self.server.ledger.add(normalized_sale(self.read_body()))
            return self.reply({})
        if action == ("POST", "/api/refunds"):
            self.server.ledger.refund(self.read_body())
            return self.reply({})
        if action == ("GET", "/api/restocks"):
            device = uuid(parse_qs(url.query).get("device", [""])[0])
            return self.reply(self.server.ledger.restocks(device))
        raise ClientError(404, "Page unavailable.")

    def handle_request(self):
        try:
            self.route()
        except ClientError as error:
            self.reply({"error": str(error)}, error.status)
        except (ValueError, KeyError, TypeError, OverflowError, AttributeError):
            self.reply({"error": "Invalid request."}, 400)
        except sqlite3.IntegrityError:
            self.reply({"error": "Transaction ID already exists."}, 409)

    do_GET = handle_request
    do_POST = handle_request

    def log_message(self, _format, *args):
        # Avoid logging query parameters, device IDs, or credentials.
        return


def main():
    cli = argparse.ArgumentParser()
    cli.add_argument("--port", type=int, default=8765)
    cli.add_argument("--db", type=Path, default=Path.home() / ".slowlife-pos" / "ledger.sqlite3")
    args = cli.parse_args()
    args.db.parent.mkdir(parents=True, exist_ok=True)
    ledger = Ledger(args.db)
    credentials = ledger.credentials()
    if not credentials:
        passwords = {
            role: os.environ.get(f"POS_{role.upper()}_PASSWORD") or getpass.getpass(f"Set {role} password: ")
            for role in ROLES
        }
        if len(set(passwords.values())) != len(ROLES) or any(not value.strip() for value in passwords.values()):
            cli.error("Enter a different, nonblank password for each role.")
        ledger.save_passwords(passwords, initialize=True)
        del passwords
    elif set(credentials) != set(ROLES):
        cli.error("The saved password setup is incomplete.")
    with POSServer(args.port, ledger) as server:
        print(f"Slow Life Co. POS is running at http://127.0.0.1:{args.port}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
