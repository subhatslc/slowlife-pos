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
from contextlib import closing
from datetime import datetime, timedelta, timezone
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from uuid import UUID, uuid4

import zoho

ROOT = Path(__file__).resolve().parent
INDIA = timezone(timedelta(hours=5, minutes=30))
SESSION_DURATION = 12 * 60 * 60
ROLES = ("admin", "cashier")
PASSWORD_ROUNDS = 600_000
STATIC = {
    "/": "index.html", "/index.html": "index.html", "/app.js": "app.js",
    "/register.js": "register.js", "/store.js": "store.js", "/scanner.js": "scanner.js",
    "/style.css": "style.css", "/sw.js": "sw.js",
    "/label.js": "label.js",
    **{f"/fonts/poppins-{weight}.woff2": f"fonts/poppins-{weight}.woff2" for weight in (400, 500, 600)},
    **{f"/{path}": path for path in (
        "node_modules/tesseract.js/dist/tesseract.esm.min.js", "node_modules/tesseract.js/dist/worker.min.js",
        "node_modules/tesseract.js-core/tesseract-core-lstm.wasm.js", "node_modules/tesseract.js-core/tesseract-core-simd-lstm.wasm.js",
        "node_modules/tesseract.js-core/tesseract-core-relaxedsimd-lstm.wasm.js",
        "node_modules/@tesseract.js-data/eng/4.0.0_best_int/eng.traineddata.gz")},
    "/node_modules/@zxing/library/umd/index.min.js": "node_modules/@zxing/library/umd/index.min.js",
}
MIME = {".js": "text/javascript", ".html": "text/html", ".css": "text/css", ".gz": "application/gzip", ".woff2": "font/woff2"}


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
        entry = {"sku": sku, "name": name, "price": price, "quantity": quantity}
        if line.get("zoho"):
            require(isinstance(line["zoho"], str) and line["zoho"].isdigit() and len(line["zoho"]) <= 30)
            entry["zoho"] = line["zoho"]
        if line.get("location"):
            # Sold from a Zoho location other than the stall (for example Head Office stock).
            require(isinstance(line["location"], str) and line["location"].isdigit() and len(line["location"]) <= 30)
            require(entry.get("zoho"), "A product sold from another location must come from Zoho.")
            entry["location"] = line["location"]
        items.append(entry)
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
    sale = {
        "id": sale_id, "device": device, "time": timestamp.astimezone(timezone.utc).isoformat(timespec="milliseconds"),
        "payment": body["payment"], "items": items, "subtotal": subtotal, "discount": discount,
        "total": subtotal - discount, "returns": [],
    }
    # Optional. The register checks the format; here only the shape matters, so a queued sale is never stuck.
    if body.get("customer"):
        require(isinstance(body["customer"], dict))
        customer = {}
        for key, limit in (("name", 80), ("phone", 25), ("email", 120)):
            value = body["customer"].get(key) or ""
            require(isinstance(value, str) and len(value) <= limit)
            if value.strip():
                customer[key] = " ".join(value.split())
        if customer:
            sale["customer"] = customer
    return sale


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
                CREATE TABLE IF NOT EXISTS cashiers (
                    id TEXT PRIMARY KEY, name TEXT NOT NULL UNIQUE COLLATE NOCASE,
                    salt BLOB NOT NULL, digest BLOB NOT NULL, active INTEGER NOT NULL DEFAULT 1
                );
            """)
            # Older versions had one shared cashier password. Keep it working as a cashier named "Cashier".
            legacy = db.execute("SELECT salt, digest FROM credentials WHERE role='cashier'").fetchone()
            if legacy:
                if not db.execute("SELECT 1 FROM cashiers").fetchone():
                    db.execute("INSERT INTO cashiers (id, name, salt, digest) VALUES (?, 'Cashier', ?, ?)", (str(uuid4()), *legacy))
                db.execute("DELETE FROM credentials WHERE role='cashier'")

    def connect(self):
        return sqlite3.connect(self.path, timeout=10)

    def backup(self, folder, keep=30):
        """Copy the ledger to a dated file, once a day. Safe while the POS is in use. Returns the new file, if any."""
        folder = Path(folder)
        folder.mkdir(parents=True, exist_ok=True)
        target = folder / f"ledger-{datetime.now(INDIA).date().isoformat()}.sqlite3"
        if target.exists():
            return None
        part = target.with_suffix(".part")
        part.unlink(missing_ok=True)
        with closing(self.connect()) as source, closing(sqlite3.connect(part)) as copy:
            source.backup(copy)
        part.replace(target)
        for old in sorted(folder.glob("ledger-*.sqlite3"))[:-keep]:
            old.unlink()
        return target

    def credentials(self):
        with self.connect() as db:
            return {role: (salt, digest) for role, salt, digest in db.execute("SELECT role, salt, digest FROM credentials")}

    def cashiers(self):
        with self.connect() as db:
            return [
                {"id": id_, "name": name, "active": bool(active), "secret": (salt, digest)}
                for id_, name, salt, digest, active in db.execute("SELECT id, name, salt, digest, active FROM cashiers ORDER BY name")
            ]

    def add_cashier(self, name, password):
        salt = secrets.token_bytes(16)
        cashier_id = str(uuid4())
        try:
            with self.connect() as db:
                db.execute("INSERT INTO cashiers (id, name, salt, digest) VALUES (?, ?, ?, ?)", (cashier_id, name, salt, password_hash(password, salt)))
        except sqlite3.IntegrityError:
            raise ClientError(409, "A cashier with that name already exists.")
        return cashier_id

    def update_cashier(self, cashier_id, *, password=None, active=None):
        with self.connect() as db:
            if password is not None:
                salt = secrets.token_bytes(16)
                db.execute("UPDATE cashiers SET salt=?, digest=? WHERE id=?", (salt, password_hash(password, salt), cashier_id))
            if active is not None:
                db.execute("UPDATE cashiers SET active=? WHERE id=?", (int(active), cashier_id))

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
            # A queued sale can be re-sent after another cashier signs in, so compare without the cashier stamp.
            unstamped = lambda record: {key: value for key, value in record.items() if key != "cashier"}
            if unstamped(json.loads(existing)) != unstamped(sale):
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
    def __init__(self, port, ledger, zoho_sync=None, *, host="127.0.0.1", setup_code=None, zoho_config=None):
        super().__init__((host, port), Handler)
        self.setup_code = setup_code
        self.zoho_config = zoho_config
        self.connector = zoho.ZohoConnector(zoho_config) if zoho_config else None
        self.connecting = threading.Lock()
        self.ledger = ledger
        self.zoho = zoho_sync
        self.passwords = ledger.credentials()
        self.sessions = {}
        self.attempts = {}
        self.lock = threading.Lock()


def back_up_daily(ledger, folder):
    while True:
        try:
            ledger.backup(folder)
        except (OSError, sqlite3.Error) as error:
            print(f"Backup failed: {error}", flush=True)
        time.sleep(3600)


def clean_name(value):
    require(isinstance(value, str), "Enter the cashier name.")
    name = " ".join(value.split())
    require(0 < len(name) <= 40, "Enter a cashier name of up to 40 characters.")
    return name


def clean_password(value):
    require(isinstance(value, str) and value.strip(), "Enter a nonblank password.")
    require(len(value) <= 200, "Use a password of up to 200 characters.")
    return value


class Handler(BaseHTTPRequestHandler):
    def send_bytes(self, code, data, content_type, cookie=None):
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self' 'wasm-unsafe-eval'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
        if cookie:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()
        self.wfile.write(data)

    def reply(self, data, status=200, cookie=None):
        self.send_bytes(status, json.dumps(data).encode(), "application/json", cookie)

    def session(self):
        """Return the cookie token and the signed-in user ({role, id, name}) or None."""
        jar = SimpleCookie()
        try:
            jar.load(self.headers.get("Cookie", ""))
        except CookieError:
            return "", None
        token = jar["pos_session"].value if "pos_session" in jar else ""
        with self.server.lock:
            entry = self.server.sessions.get(token)
            if entry is None or entry["expires"] <= time.monotonic():
                self.server.sessions.pop(token, None)
                return token, None
            return token, {key: entry[key] for key in ("role", "id", "name")}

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

    def check_password(self, secret, password, attempt_key, now, error_status=401, message="Incorrect password."):
        attempts = [entry for entry in self.server.attempts.get(attempt_key, []) if entry > now - 60]
        if len(attempts) >= 10:
            raise ClientError(429, "Too many attempts. Try again in a minute.")
        if secret is None or not verify_password(password, secret):
            self.server.attempts[attempt_key] = attempts + [now]
            raise ClientError(error_status, message)
        self.server.attempts.pop(attempt_key, None)

    def login(self, body, old_token):
        role, password = body.get("role"), body.get("password")
        require(role in ROLES and isinstance(password, str))
        if role == "admin":
            user, secret, key, message = {"id": "admin", "name": "Admin"}, None, "admin", "Incorrect password."
        else:
            name = clean_name(body.get("name"))
            match = next((c for c in self.server.ledger.cashiers() if c["active"] and c["name"].lower() == name.lower()), None)
            user = match and {"id": match["id"], "name": match["name"]}
            secret, key, message = match and match["secret"], "cashier:" + name.lower(), "Incorrect cashier name or password."
        with self.server.lock:
            now = time.monotonic()
            if role == "admin":
                secret = self.server.passwords.get("admin")
            self.check_password(secret, password, key, now, message=message)
            self.server.sessions = {k: v for k, v in self.server.sessions.items() if v["expires"] > now and k != old_token}
            token = secrets.token_urlsafe(32)
            self.server.sessions[token] = {"role": role, **user, "expires": now + SESSION_DURATION}
        self.reply({"role": role, **user}, cookie=self.cookie(token, SESSION_DURATION))

    def needs_setup(self):
        return bool(self.server.setup_code) and "admin" not in self.server.passwords

    def first_setup(self, body):
        """A hosted POS has no console: the owner sets the first passwords here, with the one-time setup code."""
        if not self.needs_setup():
            raise ClientError(409, "This POS is already set up. Sign in.")
        code = body.get("code")
        require(isinstance(code, str) and len(code) <= 200, "Enter the setup code.")
        admin = clean_password(body.get("adminPassword"))
        name, password = clean_name(body.get("cashierName")), clean_password(body.get("cashierPassword"))
        require(len(admin) >= 8, "Use an admin password of at least 8 characters.")
        require(admin != password, "Use a cashier password that is different from the admin password.")
        with self.server.lock:
            now = time.monotonic()
            attempts = [entry for entry in self.server.attempts.get("setup", []) if entry > now - 60]
            if len(attempts) >= 10:
                raise ClientError(429, "Too many attempts. Try again in a minute.")
            if not hmac.compare_digest(code.strip().encode(), self.server.setup_code.encode()):
                self.server.attempts["setup"] = attempts + [now]
                raise ClientError(400, "That setup code is not right.")
            if "admin" in self.server.passwords:
                raise ClientError(409, "This POS is already set up. Sign in.")
            if not self.server.ledger.cashiers():
                self.server.ledger.add_cashier(name, password)
            self.server.passwords.update(self.server.ledger.save_passwords({"admin": admin}))
        self.reply({})

    def zoho_connection(self, body):
        """The admin's Connect Zoho Books screen."""
        connector = self.server.connector
        if not connector:
            raise ClientError(400, "Connect Zoho on the POS computer with --zoho-setup.")
        def text(key, limit=300):
            value = body.get(key)
            require(isinstance(value, str) and 0 < len(value.strip()) <= limit, "Fill in every field.")
            return value.strip()
        step = body.get("step")
        try:
            if step == "sign-in":
                return self.reply({"organizations": connector.sign_in(text("clientId"), text("clientSecret"), text("code"))})
            if step == "reuse":
                return self.reply({"organizations": connector.sign_in()})
            if step == "organization":
                return self.reply({"locations": connector.organization(text("id"))})
            if step == "customers":
                return self.reply({"customers": connector.customers(text("search", 100))})
            require(step == "finish")
            require(type(body.get("pricesIncludeGst")) is bool, "Say whether your Zoho prices include GST.")
            config = connector.config(text("location"), text("customer"), body["pricesIncludeGst"])
            with self.server.connecting:
                # The old connection must be idle first, or a sale could be sent by both.
                if self.server.zoho and not self.server.zoho.finish():
                    raise ClientError(503, "Zoho is still busy. Try again in a minute.")
                zoho.save_config(connector.path, config)
                sync = zoho.ZohoSync(zoho.load_config(connector.path), self.server.ledger)
                sync.start()
                self.server.zoho = sync
                connector.draft = None
            return self.reply(connector.describe())
        except zoho.ZohoError as error:
            raise ClientError(502 if error.retry else 400, str(error))

    def end_sessions(self, keep, user_id):
        with self.server.lock:
            self.server.sessions = {k: v for k, v in self.server.sessions.items() if k == keep or v["id"] != user_id}

    def confirm_admin(self, body, now_key):
        current = body.get("currentPassword")
        require(isinstance(current, str), "Enter the current admin password.")
        with self.server.lock:
            self.check_password(self.server.passwords["admin"], current, now_key, time.monotonic(), error_status=400,
                                message="Incorrect admin password.")

    def change_admin_password(self, body, token):
        password = clean_password(body.get("newPassword"))
        self.confirm_admin(body, "change-password")
        with self.server.lock:
            self.server.passwords.update(self.server.ledger.save_passwords({"admin": password}))
        self.end_sessions(token, "admin")
        self.reply({})

    def find_cashier(self, cashier_id):
        match = next((c for c in self.server.ledger.cashiers() if c["id"] == cashier_id), None)
        if match is None:
            raise ClientError(404, "Cashier not found.")
        return match

    def not_admin_password(self, password):
        if verify_password(password, self.server.passwords["admin"]):
            raise ClientError(400, "Use a cashier password that is different from the admin password.")

    def save_cashier(self, body):
        """Add a cashier, or for an existing id reset the password and/or turn the account on or off."""
        cashier_id = body.get("id")
        if cashier_id is None:
            name, password = clean_name(body.get("name")), clean_password(body.get("password"))
            self.not_admin_password(password)
            return self.reply({"id": self.server.ledger.add_cashier(name, password)})
        cashier = self.find_cashier(uuid(cashier_id))
        password, active = body.get("password"), body.get("active")
        require(active is None or type(active) is bool)
        if password is not None:
            password = clean_password(password)
            self.not_admin_password(password)
        require(password is not None or active is not None)
        self.server.ledger.update_cashier(cashier["id"], password=password, active=active)
        if password is not None or active is False:
            self.end_sessions(None, cashier["id"])
        self.reply({})

    def stamp(self, sale, body, user):
        """Credit the sale to the cashier who rang it up, even if it uploads later under another sign-in."""
        claimed = body.get("cashierId")
        known = {c["id"]: c["name"] for c in self.server.ledger.cashiers()}
        known["admin"] = "Admin"
        if isinstance(claimed, str) and claimed in known:
            sale["cashier"] = {"id": claimed, "name": known[claimed]}
        else:
            sale["cashier"] = {"id": user["id"], "name": user["name"]}
        return sale

    def zoho_report(self):
        if not self.server.zoho:
            return {"connected": False}
        report = self.server.zoho.summary()
        with self.server.ledger.connect() as db:
            problems = db.execute("""
                SELECT s.payload, z.state, z.message, z.invoice_number FROM zoho_sales z JOIN sales s ON s.id = z.sale_id
                WHERE z.state IN ('error', 'review') ORDER BY s.day DESC LIMIT 100
            """).fetchall()
            since, = db.execute("SELECT value FROM meta WHERE key='zoho_since'").fetchone()
            db.execute("CREATE TABLE IF NOT EXISTS zoho_refunds_entered (refund_id TEXT PRIMARY KEY)")
            refunds = db.execute("""
                SELECT r.payload, s.payload, z.invoice_number FROM refunds r JOIN sales s ON s.id = r.sale_id
                LEFT JOIN zoho_sales z ON z.sale_id = s.id
                WHERE r.id NOT IN (SELECT refund_id FROM zoho_refunds_entered) ORDER BY r.rowid DESC LIMIT 100
            """).fetchall()
        report["problems"] = [
            {"saleId": sale["id"], "time": sale["time"], "total": sale["total"], "state": state, "message": message,
             "invoice": number, "cashier": sale.get("cashier", {}).get("name", "Unassigned")}
            for sale, state, message, number in ((json.loads(p), st, m, n) for p, st, m, n in problems)
        ]
        report["refunds"] = [
            {"id": refund["id"], "time": refund["time"], "total": refund["total"], "restock": refund["restock"],
             "invoice": number, "items": refund["items"], "saleId": sale["id"]}
            for refund, sale, number in ((json.loads(r), json.loads(p), n) for r, p, n in refunds)
            if sale["time"] >= since
        ]
        return report

    def zoho_action(self, body):
        sync = self.server.zoho
        if not sync:
            raise ClientError(400, "Zoho is not connected.")
        action = body.get("action")
        if sync.paused and action in ("refresh", "retry"):
            raise ClientError(400, "Zoho sync is paused. Resume it under Zoho sync first.")
        if action in ("pause", "resume"):
            sync.set_paused(action == "pause")
        elif action == "refresh":
            sync.full_refresh.set()
            sync.wake.set()
        elif action in ("retry", "checked"):
            sale_id = uuid(body.get("saleId"))
            (sync.retry if action == "retry" else sync.mark_checked)(sale_id)
        elif action == "refund-entered":
            refund_id = uuid(body.get("refundId"))
            with self.server.ledger.connect() as db:
                db.execute("CREATE TABLE IF NOT EXISTS zoho_refunds_entered (refund_id TEXT PRIMARY KEY)")
                db.execute("INSERT OR IGNORE INTO zoho_refunds_entered VALUES (?)", (refund_id,))
        elif action == "barcode":
            item_id, barcode = body.get("itemId"), body.get("barcode")
            require(isinstance(item_id, str) and isinstance(barcode, str) and len(barcode.strip()) <= 80)
            try:
                sync.set_barcode(item_id, barcode.strip())
            except zoho.ZohoError as error:
                raise ClientError(400, str(error))
        else:
            raise ClientError(400, "Unknown Zoho action.")
        self.reply({})

    def transfer_options(self):
        sync = self.server.zoho
        if not sync:
            raise ClientError(400, "Zoho is not connected.")
        if not sync.can_transfer:
            raise ClientError(400, "Move stock inside Zoho Books, then press Refresh all from Zoho under Stall stock.")
        try:
            locations = sync.locations()
        except zoho.ZohoError as error:
            raise ClientError(502, str(error))
        stall = str(sync.config["location_id"])
        self.reply({
            "stall": next((loc for loc in locations if loc["id"] == stall), {"id": stall, "name": "Stall"}),
            "locations": [loc for loc in locations if loc["id"] != stall],
            "items": [{key: item[key] for key in ("zoho", "name", "sku", "stock", "locations")} for item in sync.catalog(everything=True)],
            "stockRead": sync.status["catalog"],
            "transfers": sync.transfers(),
        })

    def make_transfer(self, body):
        sync = self.server.zoho
        if not sync:
            raise ClientError(400, "Zoho is not connected.")
        if not sync.can_transfer:
            raise ClientError(400, "Move stock inside Zoho Books, then press Refresh all from Zoho under Stall stock.")
        transfer_id = uuid(body.get("id"))
        direction, other, lines = body.get("direction"), body.get("otherLocation"), body.get("lines")
        require(direction in ("to-stall", "from-stall"), "Choose whether stock goes to or from the stall.")
        require(isinstance(other, str) and other.isdigit() and len(other) <= 30, "Choose the other Zoho location.")
        require(isinstance(lines, list) and 0 < len(lines) <= 200, "Add at least one product to move.")
        clean, seen = [], set()
        for line in lines:
            require(isinstance(line, dict), "Invalid product line.")
            item_id, quantity = line.get("itemId"), line.get("quantity")
            require(isinstance(item_id, str) and item_id.isdigit() and len(item_id) <= 30, "Invalid product.")
            require(item_id not in seen, "Each product can appear only once in a transfer.")
            require(type(quantity) is int and 0 < quantity <= 100_000, "Enter a whole number of units, at least 1.")
            seen.add(item_id)
            clean.append({"itemId": item_id, "quantity": quantity})
        try:
            result = sync.transfer(transfer_id, direction, other, clean)
        except zoho.ZohoError as error:
            raise ClientError(502 if error.retry else 400, str(error))
        self.reply(result)

    def route(self):
        url = urlsplit(self.path)
        if self.command == "GET" and url.path in STATIC:
            path = ROOT / STATIC[url.path]
            if not path.is_file():
                raise ClientError(404, "File unavailable.")
            self.send_bytes(200, path.read_bytes(), MIME[path.suffix] + ("" if path.suffix in (".gz", ".woff2") else "; charset=utf-8"))
            return
        token, user = self.session()
        role = user and user["role"]
        action = self.command, url.path
        if action == ("GET", "/api/session"):
            return self.reply(user or {"role": None, **({"setup": True} if self.needs_setup() else {})})
        if action == ("POST", "/api/setup"):
            return self.first_setup(self.read_body())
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
        protected = (("GET", "/api/sales"), ("POST", "/api/refunds"), ("POST", "/api/passwords"),
                     ("GET", "/api/cashiers"), ("POST", "/api/cashiers"), ("GET", "/api/zoho"), ("POST", "/api/zoho"),
                     ("GET", "/api/transfers"), ("POST", "/api/transfers"),
                     ("GET", "/api/zoho/connection"), ("POST", "/api/zoho/connection"))
        if action in protected and role != "admin":
            raise ClientError(403, "Admin access required.")
        if action == ("POST", "/api/passwords"):
            return self.change_admin_password(self.read_body(), token)
        if action == ("GET", "/api/cashiers"):
            return self.reply([{k: c[k] for k in ("id", "name", "active")} for c in self.server.ledger.cashiers()])
        if action == ("POST", "/api/cashiers"):
            return self.save_cashier(self.read_body())
        if action == ("GET", "/api/sales"):
            day = parse_qs(url.query).get("day", [""])[0]
            require(re.fullmatch(r"\d{4}-\d{2}-\d{2}", day))
            sales = self.server.ledger.history(day)
            if self.server.zoho:
                statuses = self.server.zoho.statuses([sale["id"] for sale in sales])
                for sale in sales:
                    sale["zoho"] = statuses.get(sale["id"])
            return self.reply(sales)
        if action == ("POST", "/api/sales"):
            body = self.read_body()
            self.server.ledger.add(self.stamp(normalized_sale(body), body, user))
            if self.server.zoho:
                self.server.zoho.wake.set()
            return self.reply({})
        if action == ("GET", "/api/catalog"):
            if not self.server.zoho:
                return self.reply({"source": "manual"})
            return self.reply({"source": "zoho", "transfers": self.server.zoho.can_transfer, "products": self.server.zoho.catalog()})
        if action == ("GET", "/api/zoho/search"):
            if not self.server.zoho:
                raise ClientError(400, "Zoho is not connected.")
            query = parse_qs(url.query).get("q", [""])[0]
            require(len(query) <= 200)
            return self.reply(self.server.zoho.search(query))
        if action == ("GET", "/api/zoho/products"):
            if not self.server.zoho:
                raise ClientError(400, "Zoho is not connected.")
            return self.reply({"items": self.server.zoho.all_products()})
        if action == ("GET", "/api/zoho"):
            return self.reply(self.zoho_report())
        if action == ("POST", "/api/zoho"):
            return self.zoho_action(self.read_body())
        if action == ("GET", "/api/zoho/connection"):
            connector = self.server.connector
            return self.reply({**(connector.describe() if connector else {"connected": bool(self.server.zoho)}), "available": bool(connector)})
        if action == ("POST", "/api/zoho/connection"):
            return self.zoho_connection(self.read_body())
        if action == ("GET", "/api/transfers"):
            return self.transfer_options()
        if action == ("POST", "/api/transfers"):
            return self.make_transfer(self.read_body())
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
    cli.add_argument("--host", default="127.0.0.1", help="address to listen on; use 0.0.0.0 only behind an HTTPS proxy")
    cli.add_argument("--backup-dir", type=Path, help="keep a dated copy of the ledger here for each of the last 30 days")
    cli.add_argument("--db", type=Path, default=Path.home() / ".slowlife-pos" / "ledger.sqlite3")
    cli.add_argument("--zoho-config", type=Path, default=Path.home() / ".slowlife-pos" / "zoho.json")
    cli.add_argument("--zoho-setup", action="store_true", help="connect the POS to Zoho Books, then exit")
    args = cli.parse_args()
    if args.zoho_setup:
        zoho.setup(args.zoho_config)
        return
    args.db.parent.mkdir(parents=True, exist_ok=True)
    ledger = Ledger(args.db)
    # Hosted, there is no console to ask on: the owner opens the site and uses this code once.
    setup_code = os.environ.get("POS_SETUP_CODE", "").strip()
    if "admin" not in ledger.credentials() and not setup_code:
        admin = os.environ.get("POS_ADMIN_PASSWORD") or getpass.getpass("Set admin password: ")
        if not admin.strip():
            cli.error("Enter a nonblank admin password.")
        ledger.save_passwords({"admin": admin}, initialize=True)
    if not ledger.cashiers() and not setup_code:
        name = os.environ.get("POS_CASHIER_NAME") or input("First cashier's name: ")
        cashier = os.environ.get("POS_CASHIER_PASSWORD") or getpass.getpass(f"Set password for {name.strip()}: ")
        if verify_password(cashier, ledger.credentials()["admin"]):
            cli.error("Use a cashier password that is different from the admin password.")
        try:
            ledger.add_cashier(clean_name(name), clean_password(cashier))
        except ClientError as error:
            cli.error(str(error))
    config = zoho.load_config(args.zoho_config)
    sync = zoho.ZohoSync(config, ledger) if config else None
    if args.backup_dir:
        threading.Thread(target=back_up_daily, args=(ledger, args.backup_dir), daemon=True, name="backup").start()
    with POSServer(args.port, ledger, sync, host=args.host, setup_code=setup_code, zoho_config=args.zoho_config) as server:
        if sync:
            sync.start()
            if sync.can_transfer:
                print("This connection still uses Zoho Inventory. To use Zoho Books only, run with --zoho-setup.", flush=True)
            print(f"Connected through {zoho.APPS[config['app']][0]}. Stall stock and invoices sync in the background.", flush=True)
        else:
            print("Zoho not connected (stock is managed in the POS). Connect it under Settings > Zoho Books.", flush=True)
        print(f"StallMate is running at http://{args.host}:{args.port}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
