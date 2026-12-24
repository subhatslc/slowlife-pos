"""Zoho Books connection for the stall POS.

Zoho owns stock. The POS reads the stall location's stock from Zoho and turns each
stall sale into a paid Zoho invoice for that location. Every step is safe to repeat:
before creating an invoice the POS looks for one with the same receipt reference.
"""
import json
import re
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

INDIA = timezone(timedelta(hours=5, minutes=30))
INDIA_ACCOUNTS = "https://accounts.zoho.in"
INDIA_API = "https://www.zohoapis.in"
DEFAULT_PAYMENT_MODES = {"Cash": "Cash", "UPI": "Bank Transfer", "Card": "Credit Card"}
FINISHED = ("paid", "skipped")
MAX_ATTEMPTS = 6
BULK_SIZE = 50          # items read with one API call
LIMIT_PAUSE = 30 * 60   # seconds without API calls after Zoho's daily limit is reached
APPS = {"books": ("Zoho Books", "/books/v3"), "inventory": ("Zoho Inventory", "/inventory/v1")}
BOOKS_SCOPE = "ZohoBooks.fullaccess.all"
FULL_READ_ITEMS = 1000  # with Zoho Books, every stock check covers all items up to this many


class ZohoError(Exception):
    def __init__(self, message, *, retry=True):
        self.retry = retry
        super().__init__(message)


class ZohoLimitError(ZohoError):
    """The organisation's daily API allowance is used up; nothing will work until Zoho resets it."""

    def __init__(self, message, until):
        self.until = until
        super().__init__(message)


class ZohoPausedError(ZohoError):
    """The admin paused Zoho sync; nothing is sent or read until it is resumed."""

    def __init__(self):
        super().__init__("Zoho sync is paused. Resume it under Zoho sync first.")


def load_config(path):
    """Read zoho.json. Returns None when the POS should run without Zoho."""
    path = Path(path)
    if not path.is_file():
        return None
    config = json.loads(path.read_text())
    required = ("client_id", "client_secret", "refresh_token", "organization_id", "location_id", "customer_id")
    missing = [key for key in required if not config.get(key)]
    if missing:
        raise SystemExit(f"{path} is missing: {', '.join(missing)}. Run: py server.py --zoho-setup")
    config.setdefault("accounts_url", INDIA_ACCOUNTS)
    config.setdefault("api_url", INDIA_API)
    config.setdefault("app", "inventory")  # connections made before setup used Zoho Books
    if config["app"] not in APPS:
        raise SystemExit(f'{path}: "app" must be "books" or "inventory".')
    config.setdefault("prices_include_gst", True)
    config.setdefault("payment_modes", DEFAULT_PAYMENT_MODES)
    config.setdefault("payment_accounts", {})
    config.setdefault("stock_refresh_minutes", 30)
    # Only Zoho items whose name starts with this are used by the POS ("" = every item).
    config.setdefault("item_name_prefix", "TSLC")
    return config


def prefix_pattern(prefix):
    # "TSLC Peppermint", "TSLC - Peppermint", "tslc: Peppermint" match; "TSLCX Oil" does not.
    return re.compile(r"^\s*" + re.escape(prefix) + r"(?![A-Za-z0-9])[\s\-:_|.,/]*", re.IGNORECASE)


def is_pos_item(name, prefix):
    return not prefix or bool(prefix_pattern(prefix).match(name or ""))


def display_name(name, prefix):
    """The name shown in the POS: the Zoho name without the prefix."""
    if not prefix:
        return name
    short = prefix_pattern(prefix).sub("", name, count=1).strip()
    return short or name


class ZohoClient:
    """Small Zoho API client: refreshes the access token and spaces out calls."""

    def __init__(self, config, min_interval=0.7):
        self.config = config
        self.token = None
        self.token_expires = 0
        self.lock = threading.Lock()
        self.min_interval = min_interval  # Zoho allows about 100 calls a minute per organisation.
        self.last_call = 0
        self.paused_until = {}  # app -> time.time() until which it is not called, after its daily limit
        self.limit_message = {}
        self.paused = False  # set by the admin's Pause Zoho sync button

    def resume(self):
        """Try Zoho again now, even if the daily limit was reached a moment ago."""
        self.paused_until = {}

    def access_token(self):
        if self.token and time.monotonic() < self.token_expires:
            return self.token
        query = urllib.parse.urlencode({
            "grant_type": "refresh_token", "refresh_token": self.config["refresh_token"],
            "client_id": self.config["client_id"], "client_secret": self.config["client_secret"],
        })
        data = self.send(urllib.request.Request(self.config["accounts_url"] + "/oauth/v2/token?" + query, method="POST"))
        if "access_token" not in data:
            raise ZohoError("Zoho sign-in failed: " + str(data.get("error", "no access token")), retry=False)
        self.token = data["access_token"]
        self.token_expires = time.monotonic() + int(data.get("expires_in", 3600)) - 120
        return self.token

    def send(self, request, app="inventory"):
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                return json.loads(response.read() or b"{}")
        except urllib.error.HTTPError as error:
            try:
                body = json.loads(error.read() or b"{}")
            except ValueError:
                body = {}
            message = body.get("message") or body.get("error") or f"HTTP {error.code}"
            # Code 45 is the daily limit; the per-minute limit (code 44) clears by itself.
            if str(body.get("code")) == "45" or "maximum call rate limit" in str(message):
                self.paused_until[app] = time.time() + LIMIT_PAUSE
                self.limit_message[app] = (f"{APPS[app][0]}'s daily API limit is used up ({message}). The POS keeps the last "
                                           "stock it read and tries again every 30 minutes.")
                raise ZohoLimitError(self.limit_message[app], self.paused_until[app]) from None
            # 4xx other than rate limits and expired sign-ins will not fix themselves on retry.
            retry = error.code in (401, 408, 429) or error.code >= 500
            if error.code == 401:
                self.token = None
            raise ZohoError(f"Zoho: {message}", retry=retry) from None
        except (urllib.error.URLError, TimeoutError, OSError) as error:
            raise ZohoError(f"Zoho unreachable: {error}") from None

    def call(self, method, path, params=None, body=None):
        app = self.config.get("app", "inventory")
        with self.lock:
            if self.paused:
                raise ZohoPausedError()
            if time.time() < self.paused_until.get(app, 0):
                raise ZohoLimitError(self.limit_message[app], self.paused_until[app])
            wait = self.last_call + self.min_interval - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            self.last_call = time.monotonic()
            query = {"organization_id": self.config["organization_id"], **(params or {})}
            url = f"{self.config['api_url']}{APPS[app][1]}{path}?{urllib.parse.urlencode(query)}"
            data = None if body is None else json.dumps(body).encode()
            request = urllib.request.Request(url, data=data, method=method, headers={
                "Authorization": "Zoho-oauthtoken " + self.access_token(), "Content-Type": "application/json",
            })
            result = self.send(request, app)
        if result.get("code", 0) != 0:
            raise ZohoError("Zoho: " + str(result.get("message", "request failed")), retry=False)
        return result

    def pages(self, path, key, params=None):
        page = 1
        while True:
            result = self.call("GET", path, {**(params or {}), "page": page, "per_page": 200})
            yield from result.get(key, [])
            if not result.get("page_context", {}).get("has_more_page"):
                return
            page += 1

    def items(self, item_ids):
        """Full item details, many items per API call. Reading items one by one can use up the daily limit."""
        located = False
        for start in range(0, len(item_ids), BULK_SIZE):
            batch = [str(item_id) for item_id in item_ids[start:start + BULK_SIZE]]
            try:
                found = self.call("GET", "/itemdetails", {"item_ids": ",".join(batch)}).get("items", [])
            except ZohoError as error:
                if error.retry:
                    raise
                found = []  # for example one deleted item in the batch: read these one by one
            details = {str(item.get("item_id")): item for item in found if all(key in item for key in ("name", "rate", "locations"))}
            located = located or bool(details)
            if len(found) > 1 and not located:
                # Never show everything as out of stock, or spend a call per item, because of a Zoho setting.
                raise ZohoError(f"{APPS[self.config.get('app', 'inventory')][0]} did not give stock for each location. "
                                "Check that stock tracking and locations are turned on.", retry=False)
            for item_id in batch:
                yield details.get(item_id) or self.call("GET", f"/items/{item_id}")["item"]


def paise(value):
    return int(round(float(value or 0) * 100))


def gst_percentage(item):
    """The item's GST rate. Zoho India gives it under item_tax_preferences (within the state) and leaves tax_percentage at 0."""
    if item.get("tax_percentage"):
        return float(item["tax_percentage"])
    rates = {tax.get("tax_specification"): float(tax.get("tax_percentage") or 0) for tax in item.get("item_tax_preferences") or []}
    return rates.get("intra") or rates.get("inter") or 0


def rupees(amount):
    return round(amount / 100, 2)


class ZohoSync:
    """Keeps the stall catalog in step with Zoho and posts sales as paid invoices."""

    def __init__(self, config, ledger, client=None):
        self.config = config
        self.ledger = ledger
        self.client = client or ZohoClient(config)
        self.wake = threading.Event()
        self.stop = threading.Event()
        self.full_refresh = threading.Event()
        self.transfer_lock = threading.Lock()
        self.status = {"catalog": None, "catalog_error": None, "refreshing": False}
        with ledger.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS zoho_items (
                    item_id TEXT PRIMARY KEY, name TEXT NOT NULL, sku TEXT NOT NULL, price INTEGER NOT NULL,
                    stock INTEGER NOT NULL, barcode TEXT NOT NULL DEFAULT '', checked TEXT NOT NULL, active INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS zoho_sales (
                    sale_id TEXT PRIMARY KEY, state TEXT NOT NULL, invoice_id TEXT, invoice_number TEXT,
                    invoice_total INTEGER, payment_id TEXT, message TEXT, attempts INTEGER NOT NULL DEFAULT 0,
                    next_try REAL NOT NULL DEFAULT 0, posted TEXT
                );
                CREATE TABLE IF NOT EXISTS barcodes (item_id TEXT PRIMARY KEY, barcode TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS zoho_transfers (
                    id TEXT PRIMARY KEY, number TEXT NOT NULL UNIQUE, direction TEXT NOT NULL, other_location TEXT NOT NULL,
                    lines TEXT NOT NULL, state TEXT NOT NULL, transfer_order_id TEXT, message TEXT, created TEXT NOT NULL
                );
            """)
            columns = [row[1] for row in db.execute("PRAGMA table_info(zoho_items)")]
            if "locations" not in columns:
                db.execute("ALTER TABLE zoho_items ADD COLUMN locations TEXT NOT NULL DEFAULT '{}'")
            if "zoho_name" not in columns:
                # Older copies were saved without the full Zoho name, so the name filter cannot be checked:
                # start again and read Zoho afresh (barcodes set in the POS are kept).
                db.execute("ALTER TABLE zoho_items ADD COLUMN zoho_name TEXT NOT NULL DEFAULT ''")
                db.execute("DELETE FROM zoho_items")
            # Connected to another organisation or stall location: the saved stock belongs to the old one.
            target = f"{config['organization_id']}:{config['location_id']}"
            old = db.execute("SELECT value FROM meta WHERE key='zoho_target'").fetchone()
            if old and old[0] != target:
                db.execute("DELETE FROM zoho_items")
                db.execute("DELETE FROM meta WHERE key IN ('zoho_full_read', 'zoho_locations')")
                if old[0].split(":")[0] != config["organization_id"]:
                    db.execute("DELETE FROM barcodes")
                    db.execute("DELETE FROM meta WHERE key='zoho_since'")
            db.execute("INSERT OR REPLACE INTO meta VALUES ('zoho_target', ?)", (target,))
            # Only sales made after Zoho was connected go to Zoho; older ones were never in its stock.
            db.execute("INSERT OR IGNORE INTO meta VALUES ('zoho_since', ?)", (now(),))
            # A pause lasts until the admin resumes it, even if the POS is restarted.
            self.client.paused = db.execute("SELECT 1 FROM meta WHERE key='zoho_paused'").fetchone() is not None

    @property
    def can_transfer(self):
        """Zoho Books has no documented API for transfer orders, so stock is moved inside Zoho Books."""
        return self.config["app"] == "inventory"

    @property
    def paused(self):
        return self.client.paused

    def set_paused(self, paused):
        """Stop or restart every Zoho call. Sales made while paused wait, and are sent after resuming."""
        with self.ledger.connect() as db:
            if paused:
                db.execute("INSERT OR IGNORE INTO meta VALUES ('zoho_paused', ?)", (now(),))
            else:
                db.execute("DELETE FROM meta WHERE key='zoho_paused'")
        self.client.paused = paused
        self.wake.set()

    # ---- catalog -------------------------------------------------------------------------

    def refresh_catalog(self, full):
        """Read stall-location stock. A full refresh checks every item; otherwise only stall items."""
        self.status["refreshing"] = True
        try:
            location = self.config["location_id"]
            if full:
                prefix = self.config["item_name_prefix"]
                params = {"filter_by": "Status.Active", **({"name_startswith": prefix} if prefix else {})}
                listed = [item for item in self.client.pages("/items", "items", params)
                          if item.get("product_type", "goods") == "goods" and item.get("sku")
                          and is_pos_item(item.get("name"), prefix)]
                ids = [item["item_id"] for item in listed]
            else:
                with self.ledger.connect() as db:
                    ids = [row[0] for row in db.execute("SELECT item_id FROM zoho_items WHERE active=1")]
            for item in self.client.items(ids):
                if self.stop.is_set():
                    return
                self.save_item(item)
            if full:
                with self.ledger.connect() as db:
                    db.execute(f"UPDATE zoho_items SET active=0 WHERE item_id NOT IN ({','.join('?' * len(ids))})", ids)
                    db.execute("INSERT OR REPLACE INTO meta VALUES ('zoho_full_read', ?)", (now(),))
            self.status.update(catalog=now(), catalog_error=None)
        except ZohoPausedError:
            pass  # read again after resuming
        except ZohoError as error:
            self.status["catalog_error"] = str(error)
        finally:
            self.status["refreshing"] = False

    def save_item(self, item):
        """Store an item from GET /items/{id}, with its stock at every location.

        Items outside the POS (name without the prefix, or no SKU) are removed instead; returns whether kept.
        """
        if not is_pos_item(item.get("name"), self.config["item_name_prefix"]) or not item.get("sku"):
            with self.ledger.connect() as db:
                db.execute("DELETE FROM zoho_items WHERE item_id=?", (str(item["item_id"]),))
            return False
        locations = {str(loc.get("location_id")): int(float(loc.get("location_stock_on_hand") or 0))
                     for loc in item.get("locations", [])}
        quantity = locations.get(str(self.config["location_id"]), 0)
        price = paise(item.get("rate"))
        if not self.config["prices_include_gst"]:
            price = round(price * (1 + gst_percentage(item) / 100))
        barcode = str(item.get("ean") or item.get("upc") or item.get("isbn") or "").strip()
        with self.ledger.connect() as db:
            db.execute("""
                INSERT INTO zoho_items (item_id, name, sku, price, stock, barcode, checked, active, locations, zoho_name)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(item_id) DO UPDATE SET name=excluded.name, sku=excluded.sku, price=excluded.price,
                    stock=excluded.stock, barcode=excluded.barcode, checked=excluded.checked, active=excluded.active,
                    locations=excluded.locations, zoho_name=excluded.zoho_name
            """, (str(item["item_id"]), display_name(item["name"], self.config["item_name_prefix"])[:120],
                  item["sku"][:80], price, quantity, barcode, now(), int(quantity > 0), json.dumps(locations), item["name"][:200]))
        return True

    def uncounted(self):
        """Stall-POS sales Zoho has not counted yet, by (item id or SKU, location) -> [(posted, quantity)]."""
        stall = str(self.config["location_id"])
        result = {}
        with self.ledger.connect() as db:
            since, = db.execute("SELECT value FROM meta WHERE key='zoho_since'").fetchone()
            rows = db.execute("""
                SELECT s.payload, z.posted FROM sales s LEFT JOIN zoho_sales z ON z.sale_id = s.id
                WHERE COALESCE(z.state, 'pending') != 'skipped'
            """).fetchall()
        for payload, posted in rows:
            sale = json.loads(payload)
            if sale["time"] < since:
                continue
            for line in sale["items"]:
                key = (line.get("zoho") or line["sku"], line.get("location") or stall)
                result.setdefault(key, []).append((posted, line["quantity"]))
        return result

    @staticmethod
    def remaining(stock, item_id, sku, location, checked, uncounted):
        """Zoho's stock at a location, less POS sales Zoho had not counted when it was read."""
        pending = uncounted.get((item_id, location), []) + uncounted.get((sku, location), [])
        sold = sum(quantity for posted, quantity in pending if posted is None or posted > checked)
        return max(stock - sold, 0)

    def catalog(self, everything=False):
        """Stall items with stock = Zoho stock minus stall sales Zoho had not counted when it was read."""
        stall = str(self.config["location_id"])
        with self.ledger.connect() as db:
            items = db.execute(f"""
                SELECT z.item_id, z.name, z.sku, z.price, z.stock, COALESCE(NULLIF(b.barcode, ''), z.barcode), z.checked, z.locations,
                       z.zoho_name
                FROM zoho_items z LEFT JOIN barcodes b ON b.item_id = z.item_id {"" if everything else "WHERE z.active=1"} ORDER BY z.name
            """).fetchall()
        uncounted = self.uncounted()
        products = []
        for item_id, name, sku, price, stock, barcode, checked, locations, zoho_name in items:
            product = {"sku": sku, "name": name, "price": price, "zoho": item_id, "barcode": barcode,
                       "stock": self.remaining(stock, item_id, sku, stall, checked, uncounted)}
            if everything:
                product["zohoName"] = zoho_name
                product["locations"] = {loc: self.remaining(qty, item_id, sku, loc, checked, uncounted)
                                        for loc, qty in json.loads(locations).items()}
            products.append(product)
        return products

    # ---- checkout search ---------------------------------------------------------------------

    def location_names(self):
        """Active Zoho locations, cached for an hour."""
        cached = self.status.get("locations")
        if cached and cached[0] > time.monotonic():
            return cached[1]
        names = {loc["id"]: loc["name"] for loc in self.locations()}
        self.status["locations"] = (time.monotonic() + 3600, names)
        with self.ledger.connect() as db:
            db.execute("INSERT OR REPLACE INTO meta VALUES ('zoho_locations', ?)", (json.dumps(names),))
        return names

    def saved_location_names(self):
        """The names last read from Zoho, for when it cannot be asked."""
        with self.ledger.connect() as db:
            row = db.execute("SELECT value FROM meta WHERE key='zoho_locations'").fetchone()
        return json.loads(row[0]) if row else {}

    def search(self, text, limit=12):
        """Find Zoho products by name, SKU or barcode, with stock at each location.

        Answers from the POS's copy of Zoho at once. Products whose copy is over ten minutes old are
        re-read from Zoho in the background; if nothing matches, Zoho itself is searched so products
        added since the last full read are found too.
        """
        text = " ".join(text.split())[:60]
        if len(text) < 2:
            return {"items": [], "refreshing": False}
        matches = self.search_saved(text, limit)
        if not matches:
            self.search_zoho(text)
            matches = self.search_saved(text, limit)
        stale = [] if self.paused else [m["zoho"] for m in matches if m["checked"] < stamp(time.time() - 600)][:6]
        if stale and not self.status.get("freshening"):
            self.status["freshening"] = True
            threading.Thread(target=self.freshen, args=(stale,), daemon=True).start()
        return {"items": self.name_locations(matches), "refreshing": bool(stale)}

    def all_products(self):
        """Every saved product, shaped like search results, for matching a label read by the camera."""
        return self.name_locations(self.search_saved("", None))

    def name_locations(self, matches):
        try:
            names = self.location_names()
        except ZohoError:
            names = self.saved_location_names()
        stall = str(self.config["location_id"])
        for match in matches:
            stock = match.pop("locations")
            known = [loc for loc in names if loc in stock] + [loc for loc in stock if loc not in names and stock[loc] > 0]
            match["locations"] = [{"id": loc, "name": names.get(loc, "Location " + loc), "stock": stock[loc], "stall": loc == stall}
                                  for loc in sorted(known, key=lambda loc: (loc != stall, names.get(loc, loc).lower()))]
        return matches

    def search_saved(self, text, limit):
        words = text.lower().split()
        found = []
        for product in self.catalog(everything=True):
            haystack = " ".join((product["zohoName"], product["name"], product["sku"], product["barcode"])).lower()
            if all(word in haystack for word in words):
                found.append(product)
        exact = [p for p in found if text.lower() in (p["sku"].lower(), p["barcode"].lower())]
        found = exact + [p for p in found if p not in exact]
        with self.ledger.connect() as db:
            checked = dict(db.execute("SELECT item_id, checked FROM zoho_items").fetchall())
        return [{"zoho": p["zoho"], "sku": p["sku"], "name": p["name"], "price": p["price"], "barcode": p["barcode"],
                 "locations": p["locations"], "checked": checked.get(p["zoho"], "")} for p in found[:limit]]

    def search_zoho(self, text):
        try:
            listed = self.client.call("GET", "/items", {"search_text": text, "filter_by": "Status.Active", "per_page": 10}).get("items", [])
            prefix = self.config["item_name_prefix"]
            wanted = [i["item_id"] for i in listed if i.get("product_type", "goods") == "goods" and i.get("sku")
                      and is_pos_item(i.get("name"), prefix)][:5]
            for item in self.client.items(wanted):
                self.save_item(item)
        except ZohoError:
            pass  # offline or rate-limited: the saved copy is the best answer for now

    def freshen(self, item_ids):
        try:
            for item in self.client.items(item_ids):
                self.save_item(item)
        except ZohoError:
            pass  # the saved copy stays in use
        finally:
            self.status["freshening"] = False

    # ---- stock transfers (admin only) ------------------------------------------------------

    def locations(self):
        return [{"id": str(loc["location_id"]), "name": loc.get("location_name") or loc.get("name") or str(loc["location_id"])}
                for loc in self.client.call("GET", "/locations").get("locations", [])
                if loc.get("status", "active") == "active"]

    def transfers(self, limit=20):
        with self.ledger.connect() as db:
            rows = db.execute("""
                SELECT id, number, direction, other_location, lines, state, message, created
                FROM zoho_transfers ORDER BY created DESC LIMIT ?
            """, (limit,)).fetchall()
        return [{"id": id_, "number": number, "direction": direction, "otherLocation": other, "lines": json.loads(lines),
                 "state": state, "message": message, "created": created}
                for id_, number, direction, other, lines, state, message, created in rows]

    def transfer(self, transfer_id, direction, other_location, lines):
        """Move stock between the stall and another location with one Zoho transfer order.

        Safe to repeat with the same id: the transfer order number is derived from the id, and Zoho
        is searched for that number before anything is created.
        """
        if not self.can_transfer:
            raise ZohoError("Move stock inside Zoho Books.", retry=False)
        stall = str(self.config["location_id"])
        number = "POS-TO-" + transfer_id.replace("-", "")[:12].upper()
        with self.transfer_lock:
            with self.ledger.connect() as db:
                row = db.execute("SELECT direction, other_location, lines, state, transfer_order_id FROM zoho_transfers WHERE id=?",
                                 (transfer_id,)).fetchone()
            if row:
                if (row[0], row[1], json.loads(row[2])) != (direction, other_location, lines):
                    raise ZohoError("This transfer was already started with different items. Start a new transfer.", retry=False)
                if row[3] == "done":
                    return self.transfers_by_id(transfer_id)
                order_id = row[4]
            else:
                order_id = None
            # Check stock with Zoho's latest numbers before anything is created.
            if not order_id and not self.find_transfer(number):
                if other_location == stall:
                    raise ZohoError("Choose a location other than the stall.", retry=False)
                if other_location not in {loc["id"] for loc in self.locations()}:
                    raise ZohoError("That Zoho location was not found or is inactive.", retry=False)
                source = other_location if direction == "to-stall" else stall
                names = {}
                for line in lines:
                    try:
                        item = self.client.call("GET", f"/items/{line['itemId']}")["item"]
                    except ZohoError as error:
                        if error.retry:
                            raise
                        raise ZohoError(f"Item {line['itemId']} was not found in Zoho.", retry=False) from None
                    if not self.save_item(item):
                        raise ZohoError(f"{item['name']} is not a {self.config['item_name_prefix']} product, so the POS does not move it.", retry=False)
                    names[line["itemId"]] = item["name"]
                    available = self.available(line["itemId"], source)
                    if line["quantity"] > available:
                        where = "at the stall" if source == stall else "at that location"
                        short = display_name(item["name"], self.config["item_name_prefix"])
                        raise ZohoError(f"Only {available} of {short} {where}; you asked to move {line['quantity']}.", retry=False)
                with self.ledger.connect() as db:
                    db.execute("""
                        INSERT INTO zoho_transfers (id, number, direction, other_location, lines, state, created)
                        VALUES (?, ?, ?, ?, ?, 'pending', ?)
                        ON CONFLICT(id) DO UPDATE SET state='pending', message=NULL
                    """, (transfer_id, number, direction, other_location, json.dumps(lines), now()))
            else:
                names = {}
                with self.ledger.connect() as db:
                    db.execute("""
                        INSERT OR IGNORE INTO zoho_transfers (id, number, direction, other_location, lines, state, created)
                        VALUES (?, ?, ?, ?, ?, 'pending', ?)
                    """, (transfer_id, number, direction, other_location, json.dumps(lines), now()))
            try:
                order = self.find_transfer(number)
                if not order:
                    with self.ledger.connect() as db:
                        known = dict(db.execute("SELECT item_id, zoho_name FROM zoho_items").fetchall())
                    from_location, to_location = (other_location, stall) if direction == "to-stall" else (stall, other_location)
                    order = self.client.call("POST", "/transferorders", {"ignore_auto_number_generation": "true"}, {
                        "transfer_order_number": number, "date": datetime.now(INDIA).date().isoformat(),
                        "from_location_id": from_location, "to_location_id": to_location,
                        "description": "Stall POS: " + ("stock sent to the stall" if direction == "to-stall" else "leftovers returned from the stall"),
                        "line_items": [{"item_id": line["itemId"], "name": names.get(line["itemId"]) or known.get(line["itemId"], line["itemId"]),
                                        "quantity_transfer": line["quantity"]} for line in lines],
                    })["transfer_order"]
                order_id = str(order["transfer_order_id"])
                self.set_transfer(transfer_id, state="created", transfer_order_id=order_id)
                if order.get("status") != "transferred":
                    self.client.call("POST", f"/transferorders/{order_id}/markastransferred",
                                     {"date": datetime.now(INDIA).date().isoformat()})
                self.set_transfer(transfer_id, state="done", message=None)
            except ZohoError as error:
                self.set_transfer(transfer_id, state="error", message=str(error))
                raise
            # Show the new stall stock straight away rather than waiting for the next refresh.
            for line in lines:
                try:
                    self.save_item(self.client.call("GET", f"/items/{line['itemId']}")["item"])
                except ZohoError:
                    pass
            return self.transfers_by_id(transfer_id)

    def transfers_by_id(self, transfer_id):
        return next(t for t in self.transfers(limit=10_000) if t["id"] == transfer_id)

    def find_transfer(self, number):
        found = self.client.call("GET", "/transferorders", {"transfer_order_number": number}).get("transfer_orders", [])
        return next((order for order in found if order.get("transfer_order_number") == number), None)

    def set_transfer(self, transfer_id, **fields):
        with self.ledger.connect() as db:
            db.execute(f"UPDATE zoho_transfers SET {', '.join(k + '=?' for k in fields)} WHERE id=?", (*fields.values(), transfer_id))

    def available(self, item_id, location):
        """Units that can leave a location: Zoho's stock there less POS sales Zoho has not counted yet."""
        product = next((p for p in self.catalog(everything=True) if p["zoho"] == item_id), None)
        if not product:
            return 0
        if location == str(self.config["location_id"]):
            return product["stock"]
        return product["locations"].get(location, 0)

    def set_barcode(self, item_id, barcode):
        with self.ledger.connect() as db:
            if not db.execute("SELECT 1 FROM zoho_items WHERE item_id=?", (item_id,)).fetchone():
                raise ZohoError("That item is not in the stall catalog.", retry=False)
            if barcode:
                db.execute("INSERT OR REPLACE INTO barcodes VALUES (?, ?)", (item_id, barcode))
            else:
                db.execute("DELETE FROM barcodes WHERE item_id=?", (item_id,))

    # ---- sales -----------------------------------------------------------------------------

    def queue(self):
        """Sales to post: new ones since Zoho was connected, plus any due for a retry."""
        with self.ledger.connect() as db:
            since, = db.execute("SELECT value FROM meta WHERE key='zoho_since'").fetchone()
            rows = db.execute("""
                SELECT s.payload FROM sales s LEFT JOIN zoho_sales z ON z.sale_id = s.id
                WHERE z.state IS NULL OR (z.state NOT IN ('paid', 'skipped', 'review') AND z.next_try <= ?)
            """, (time.time(),)).fetchall()
        sales = [json.loads(row[0]) for row in rows]
        return [sale for sale in sales if sale["time"] >= since]

    def record(self, sale_id, **fields):
        with self.ledger.connect() as db:
            db.execute("INSERT OR IGNORE INTO zoho_sales (sale_id, state) VALUES (?, 'pending')", (sale_id,))
            if fields:
                db.execute(f"UPDATE zoho_sales SET {', '.join(k + '=?' for k in fields)} WHERE sale_id=?", (*fields.values(), sale_id))
            return dict(zip(
                ("state", "invoice_id", "invoice_number", "invoice_total", "payment_id", "attempts"),
                db.execute("SELECT state, invoice_id, invoice_number, invoice_total, payment_id, attempts FROM zoho_sales WHERE sale_id=?", (sale_id,)).fetchone(),
            ))

    def item_ids(self):
        with self.ledger.connect() as db:
            return {sku.lower(): item_id for item_id, sku in db.execute("SELECT item_id, sku FROM zoho_items")}

    def post_sale(self, sale):
        """Create, send and pay the invoice. Each step checks Zoho first, so a retry never duplicates."""
        state = self.record(sale["id"])
        reference = "TSLC-" + sale["id"].upper()
        day = datetime.fromisoformat(sale["time"]).astimezone(INDIA).date().isoformat()
        if not state["invoice_id"]:
            found = self.client.call("GET", "/invoices", {"reference_number": reference}).get("invoices", [])
            found = [entry for entry in found if entry.get("reference_number") == reference]
            if found:
                invoice = found[0]
            else:
                known = self.item_ids()
                lines = []
                for line in sale["items"]:
                    item_id = line.get("zoho") or known.get(line["sku"].lower())
                    if not item_id:
                        raise ZohoError(f"SKU {line['sku']} is not in Zoho. Refresh the stall stock, then retry.", retry=False)
                    gross = line["price"] * line["quantity"]
                    entry = {"item_id": item_id, "quantity": line["quantity"], "rate": rupees(line["price"]),
                             "location_id": line.get("location") or self.config["location_id"]}
                    if gross != line["net"]:
                        entry["discount"] = str(rupees(gross - line["net"]))
                    lines.append(entry)
                cashier = sale.get("cashier", {}).get("name", "Unassigned")
                customer = ", ".join(sale.get("customer", {}).values())
                body = {
                    "customer_id": self.config["customer_id"], "date": day, "reference_number": reference,
                    "is_inclusive_tax": True, "discount_type": "item_level", "line_items": lines,
                    "notes": f"Stall sale. Paid by {sale['payment']}. Cashier: {cashier}." + (f" Customer: {customer}" if customer else ""),
                }
                for key in ("place_of_supply", "template_id"):
                    if self.config.get(key):
                        body[key] = self.config[key]
                invoice = self.client.call("POST", "/invoices", body=body)["invoice"]
            state = self.record(sale["id"], state="invoiced", invoice_id=str(invoice["invoice_id"]),
                                invoice_number=invoice.get("invoice_number"), invoice_total=paise(invoice.get("total")),
                                posted=now())
        invoice = self.client.call("GET", f"/invoices/{state['invoice_id']}")["invoice"]
        if invoice.get("status") == "draft":
            self.client.call("POST", f"/invoices/{state['invoice_id']}/status/sent")
        balance = paise(invoice.get("balance"))
        total = paise(invoice.get("total"))
        if balance > 0 and not state["payment_id"]:
            amount = min(balance, sale["total"])
            body = {
                "customer_id": self.config["customer_id"], "payment_mode": self.config["payment_modes"].get(sale["payment"], sale["payment"]),
                "amount": rupees(amount), "date": day, "reference_number": reference,
                "invoices": [{"invoice_id": state["invoice_id"], "amount_applied": rupees(amount)}],
            }
            account = self.config["payment_accounts"].get(sale["payment"])
            if account:
                body["account_id"] = account
            payment = self.client.call("POST", "/customerpayments", body=body)["payment"]
            self.record(sale["id"], payment_id=str(payment["payment_id"]))
        if total != sale["total"]:
            # Usually GST rounding or an item price set without GST in Zoho. Someone should look.
            self.record(sale["id"], state="review", invoice_total=total, message=(
                f"Zoho invoice total ₹{total / 100:.2f} differs from the ₹{sale['total'] / 100:.2f} collected. "
                "Check the invoice in Zoho, then mark it as checked."))
        else:
            self.record(sale["id"], state="paid", invoice_total=total, message=None)

    def post_pending(self):
        for sale in self.queue():
            if self.stop.is_set():
                return
            try:
                self.post_sale(sale)
            except ZohoPausedError:
                return  # sales stay as they are and carry on after resuming
            except ZohoLimitError as error:
                # Not the sale's fault: keep it waiting without using up its attempts.
                self.record(sale["id"], state="retrying", message=str(error), next_try=error.until)
            except ZohoError as error:
                attempts = self.record(sale["id"])["attempts"] + 1
                give_up = not error.retry or attempts >= MAX_ATTEMPTS
                self.record(sale["id"], state="error" if give_up else "retrying", message=str(error), attempts=attempts,
                            next_try=float("inf") if give_up else time.time() + min(60 * 2 ** attempts, 3600))
            except (KeyError, ValueError, TypeError) as error:
                self.record(sale["id"], state="error", message=f"Unexpected Zoho reply ({error}).", next_try=float("inf"))

    def retry(self, sale_id):
        self.record(sale_id, state="pending", attempts=0, next_try=0, message=None)
        self.client.resume()
        self.wake.set()

    def mark_checked(self, sale_id):
        self.record(sale_id, state="paid", message="Total difference checked by admin.")

    def statuses(self, sale_ids):
        if not sale_ids:
            return {}
        with self.ledger.connect() as db:
            rows = db.execute(f"""
                SELECT sale_id, state, invoice_number, message FROM zoho_sales WHERE sale_id IN ({','.join('?' * len(sale_ids))})
            """, list(sale_ids)).fetchall()
        return {sale_id: {"state": state, "invoice": number, "message": message} for sale_id, state, number, message in rows}

    def summary(self):
        with self.ledger.connect() as db:
            counts = dict(db.execute("SELECT state, COUNT(*) FROM zoho_sales GROUP BY state").fetchall())
            later = db.execute("SELECT COUNT(*) FROM zoho_sales WHERE state='retrying' AND next_try > ?", (time.time(),)).fetchone()[0]
        waiting = len(self.queue()) + later
        return {
            "connected": True, "catalog": self.status["catalog"], "catalogError": self.status["catalog_error"],
            "refreshing": self.status["refreshing"], "paused": self.paused, "waiting": waiting,
            "attention": counts.get("error", 0) + counts.get("review", 0), "posted": counts.get("paid", 0),
        }

    # ---- background worker ---------------------------------------------------------------

    def run(self):
        next_stock = 0
        first = True
        while not self.stop.is_set():
            if self.paused:
                next_stock = 0  # read stock as soon as sync is resumed
                self.wake.wait(20)
                self.wake.clear()
                continue
            self.post_pending()
            if self.full_refresh.is_set() or first or time.monotonic() >= next_stock:
                if self.full_refresh.is_set():
                    self.client.resume()
                    self.forget_full_read()
                    self.full_refresh.clear()
                # A full read that was cut short is started again, or products would stay missing.
                full = first and not self.has_catalog() or not self.full_read_done() or self.small_books_catalog()
                self.refresh_catalog(full)
                first = False
                next_stock = time.monotonic() + self.config["stock_refresh_minutes"] * 60
            self.wake.wait(20)
            self.wake.clear()

    def small_books_catalog(self):
        """Stock moved to the stall inside Zoho Books must show up without anyone pressing Refresh all."""
        with self.ledger.connect() as db:
            count, = db.execute("SELECT COUNT(*) FROM zoho_items").fetchone()
        return self.config["app"] == "books" and count <= FULL_READ_ITEMS

    def full_read_done(self):
        with self.ledger.connect() as db:
            return db.execute("SELECT 1 FROM meta WHERE key='zoho_full_read'").fetchone() is not None

    def forget_full_read(self):
        with self.ledger.connect() as db:
            db.execute("DELETE FROM meta WHERE key='zoho_full_read'")

    def has_catalog(self):
        with self.ledger.connect() as db:
            return db.execute("SELECT 1 FROM zoho_items LIMIT 1").fetchone() is not None

    def start(self):
        self.thread = threading.Thread(target=self.run, daemon=True, name="zoho-sync")
        self.thread.start()

    def finish(self, timeout=60):
        """Stop the background worker. Returns False if it is still busy with a Zoho call."""
        self.stop.set()
        self.wake.set()
        thread = getattr(self, "thread", None)
        if thread:
            thread.join(timeout)
        return not (thread and thread.is_alive())


def now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def stamp(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat(timespec="milliseconds")




def find_customers(client, text):
    """Search by name; Zoho's search_text also matches notes, so keep customers whose name matches."""
    found = {}
    for params in ({"search_text": text}, {"contact_name_contains": text}):
        try:
            contacts = client.call("GET", "/contacts", {**params, "filter_by": "Status.Active"}).get("contacts", [])
        except ZohoError:
            continue
        for contact in contacts:
            if contact.get("contact_type", "customer") == "customer":
                found[str(contact["contact_id"])] = contact.get("contact_name") or contact.get("company_name") or str(contact["contact_id"])
    words = text.lower().split()
    named = {cid: name for cid, name in found.items() if all(word in name.lower() for word in words)}
    return sorted((named or found).items(), key=lambda entry: entry[1].lower())


def exchange_code(client_id, client_secret, code):
    """Turn a Self Client code into a saved sign-in (the start of a zoho.json)."""
    query = urllib.parse.urlencode({"grant_type": "authorization_code", "client_id": client_id,
                                    "client_secret": client_secret, "code": code})
    tokens = ZohoClient({}, min_interval=0).send(urllib.request.Request(INDIA_ACCOUNTS + "/oauth/v2/token?" + query, method="POST"))
    if "refresh_token" not in tokens:
        raise ZohoError("Zoho did not accept the code: " + str(tokens.get("error", "no sign-in returned")), retry=False)
    return {"app": "books", "client_id": client_id, "client_secret": client_secret, "refresh_token": tokens["refresh_token"],
            "accounts_url": INDIA_ACCOUNTS, "api_url": tokens.get("api_domain", INDIA_API)}


class ZohoConnector:
    """Connects the POS to Zoho Books from the admin's screen, one step at a time.

    Nothing is saved until the last step, so an existing connection keeps working meanwhile.
    """

    def __init__(self, path):
        self.path = Path(path)
        self.draft = None
        self.lists = {}
        self.lock = threading.Lock()

    def saved(self):
        try:
            return json.loads(self.path.read_text())
        except (OSError, ValueError):
            return {}

    def describe(self):
        """What the admin may see. Never includes the key."""
        config = self.saved()
        ready = all(config.get(key) for key in ("refresh_token", "organization_id", "location_id", "customer_id"))
        return {"connected": ready, "canReuse": bool(config.get("refresh_token")) and config.get("app") == "books",
                "organization": config.get("organization_name") or config.get("organization_id"),
                "location": config.get("location_name") or config.get("location_id"),
                "customer": config.get("customer_name") or config.get("customer_id"),
                "pricesIncludeGst": config.get("prices_include_gst", True)}

    def client(self):
        if not self.draft:
            raise ZohoError("Start again from the first step.", retry=False)
        return ZohoClient(self.draft, min_interval=0)

    def choose(self, kind, value, message):
        found = self.lists.get(kind, {}).get(value)
        if not found:
            raise ZohoError(message, retry=False)
        return found

    @staticmethod
    def options(found):
        return [{"id": key, "name": name} for key, name in found.items()]

    def sign_in(self, client_id=None, client_secret=None, code=None):
        """Start with a new Zoho code or, without one, with the sign-in already saved."""
        with self.lock:
            if code:
                draft = exchange_code(client_id, client_secret, code)
            else:
                draft = self.saved()
                if not draft.get("refresh_token") or draft.get("app") != "books":
                    raise ZohoError("There is no saved Zoho Books sign-in. Enter the details from Zoho.", retry=False)
            self.draft, self.lists = draft, {}
            client = self.client()
            found = client.send(urllib.request.Request(
                draft["api_url"] + APPS["books"][1] + "/organizations",
                headers={"Authorization": "Zoho-oauthtoken " + client.access_token()}), "books").get("organizations", [])
            self.lists["organization"] = {str(o["organization_id"]): o["name"] for o in found}
            return self.options(self.lists["organization"])

    def organization(self, organization_id):
        with self.lock:
            name = self.choose("organization", organization_id, "Choose an organisation from the list.")
            self.draft = {**self.draft, "organization_id": organization_id, "organization_name": name}
            self.lists.pop("customer", None)
            self.lists["location"] = {str(l["location_id"]): l.get("location_name") or l.get("name") or str(l["location_id"])
                                      for l in self.client().call("GET", "/locations").get("locations", [])
                                      if l.get("status", "active") == "active"}
            return self.options(self.lists["location"])

    def customers(self, text):
        with self.lock:
            if not (self.draft or {}).get("organization_id"):
                raise ZohoError("Choose the organisation first.", retry=False)
            found = dict(find_customers(self.client(), text)[:25])
            self.lists["customer"] = {**self.lists.get("customer", {}), **found}
            return self.options(found)

    def config(self, location_id, customer_id, prices_include_gst):
        """The finished settings, ready to save."""
        with self.lock:
            location = self.choose("location", location_id, "Choose a stall location from the list.")
            customer = self.choose("customer", customer_id, "Choose a customer from the list.")
            config = {**self.draft, "location_id": location_id, "location_name": location, "customer_id": customer_id,
                      "customer_name": customer, "prices_include_gst": prices_include_gst}
            config.setdefault("payment_modes", DEFAULT_PAYMENT_MODES)
            config.setdefault("payment_accounts", {})
            config.setdefault("stock_refresh_minutes", 30)
            return config


def setup(config_path, ask=input):
    """Interactive one-time setup: turn a Self Client code into saved settings.

    The Zoho sign-in is saved as soon as it works, so if a later step stops (for example the
    walk-in customer does not exist yet), running setup again does not need a new code.
    """
    path = Path(config_path)
    saved = json.loads(path.read_text()) if path.is_file() else {}
    print("Zoho Books setup for the stall POS\n")
    if saved.get("refresh_token") and saved.get("app") != "books":
        print("The saved connection uses Zoho Inventory. Zoho Books needs a new sign-in.\n")
        saved = {}
    if saved.get("refresh_token") and ask("A Zoho sign-in is already saved. Use it? (y/n): ").strip().lower() != "n":
        config = saved
    else:
        print("1. Open https://api-console.zoho.in, choose Add Client -> Self Client -> Create.")
        print("2. Copy the Client ID and Client Secret into the prompts below.")
        print("3. On the Generate Code tab enter the scope  " + BOOKS_SCOPE)
        print("   choose 10 minutes, add a description, click Create and copy the code.\n")
        client_id = ask("Client ID: ").strip()
        client_secret = ask("Client Secret: ").strip()
        code = ask("Generated code: ").strip()
        try:
            config = exchange_code(client_id, client_secret, code)
        except ZohoError as error:
            raise SystemExit(f"{error}\nCodes expire after the time you chose. Generate a new one and run setup again.") from None
        save_config(path, config)
    config["organization_id"] = config.get("organization_id") or "x"
    client = ZohoClient(config, min_interval=0)
    def choose(label, options):
        for number, (_, name) in enumerate(options, 1):
            print(f"  {number}. {name}")
        while True:
            answer = ask(f"Choose the {label} (number): ").strip()
            if answer.isdigit() and 1 <= int(answer) <= len(options):
                return options[int(answer) - 1]

    organizations = client.send(urllib.request.Request(
        config["api_url"] + APPS["books"][1] + "/organizations",
        headers={"Authorization": "Zoho-oauthtoken " + client.access_token()}), "books").get("organizations", [])
    if not organizations:
        raise SystemExit("No Zoho organisation is available to this user.")
    print("\nOrganisations:")
    org_id, org_name = choose("organisation", [(str(o["organization_id"]), o["name"]) for o in organizations])
    config["organization_id"] = org_id
    locations = [(str(l["location_id"]), l["location_name"]) for l in client.call("GET", "/locations").get("locations", [])
                 if l.get("status", "active") == "active"]
    print("\nLocations. Choose where the stall sells from: a separate stall location, or your main location")
    print("if you decided to sell from it directly.")
    location_id, location_name = choose("stall location", locations)
    config.update(location_id=location_id, organization_name=org_name, location_name=location_name)
    save_config(path, config)
    while True:
        text = ask("\nName (or part of the name) of the Zoho customer used for stall sales, for example walk-in: ").strip()
        customers = find_customers(client, text) if text else []
        if customers:
            print("Customers found:")
            customer_id, customer_name = choose("customer", customers)
            break
        print(f"No active customer matching '{text}' was found in {org_name}.")
        print("Try a shorter part of the name (for example walk or cash), or ask your Zoho admin to create")
        print("the customer, then run setup again; your Zoho sign-in is saved, so no new code is needed.")
        if ask("Search again? (y/n): ").strip().lower() == "n":
            raise SystemExit("Setup paused. Run  py server.py --zoho-setup  again when the customer exists.")
    config.update(customer_id=customer_id, customer_name=customer_name)
    answer = ask("\nDo your Zoho item selling prices already include GST? (y/n): ").strip().lower()
    config["prices_include_gst"] = answer != "n"
    config.setdefault("payment_modes", DEFAULT_PAYMENT_MODES)
    config.setdefault("payment_accounts", {})
    config.setdefault("stock_refresh_minutes", 30)
    save_config(path, config)
    print(f"\nConnected to {org_name}. Stall location: {location_name}. Customer: {customer_name}.")
    print(f"Settings saved to {path}. Keep this file private. Start the POS with: py server.py")


def save_config(path, config):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(config, indent=2))
    try:
        path.chmod(0o600)
    except OSError:
        pass
