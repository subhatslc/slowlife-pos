# The Slow Life Co. Stall POS

First milestone for a private POS. Start with a single device and sample data.

## Run the shared POS on Windows

1. Run `git pull` and `npm ci` in the POS folder. The browser scanner uses the
   installed decoder where native scanning is unavailable.
2. Stop the old `py -m http.server` with Ctrl+C. Run `py server.py` instead.
   On macOS or Linux use `python3 server.py`.
3. On the first run with a new ledger, enter an admin password, then the
   first cashier's name and password when prompted. Passwords are not
   echoed. The server can also read `POS_ADMIN_PASSWORD`,
   `POS_CASHIER_NAME` and `POS_CASHIER_PASSWORD` from its environment
   for this first setup. An existing ledger with the old shared cashier
   password keeps working: that login becomes a cashier named **Cashier**.
4. Open `http://127.0.0.1:8765/`. For phone access, point your protected HTTPS
   tunnel at port 8765 and keep the POS server running. Use the same running
   server on both devices. After an upgrade, close old POS tabs and reopen
   the app. A reload may be needed for the new offline cache.

Choose **Admin** at sign-in to see the **Admin dashboard**, daily payment
totals, receipts, refunds and CSV export. Choose **Cashier**, then type your
own name and password, for checkout, camera scanning, and local stall stock.
Cashier accounts cannot read sales history or submit refunds on the server.

## Multiple cashiers

Each cashier has their own name and password. Admins add cashiers under
**Cashiers**, and can reset a cashier's password or turn the account off
(their past sales are kept). Several cashiers can be signed in at once on
different phones or computers using the same server; on a shared device,
sign out between shifts.

Every sale is stamped with the cashier who rang it up, and the receipt shows
"Served by". A sale queued offline stays credited to that cashier even if it
uploads after someone else signs in. The **Admin dashboard** has a
**By cashier** table (sales count, gross, refunds, net and payment split)
and a cashier filter for the totals, transaction list and CSV export. A return
counts against the cashier who made the original sale. Sales recorded before
this update show as **Unassigned**.

Admins can open **Admin password** to change the admin password. The server
saves salted password hashes in the ledger. Keep the SQLite file when
restarting the server to retain your configured passwords and cashiers.

New sales are queued on the billing device and sent to the shared ledger.
Keep the app open after reconnecting and sign in again if the session expired.
An already-open register can record sales with no connection. Starting the app
and viewing the admin dashboard require the server. Refunds are recorded
online. When the admin chooses to restock, the original selling device updates
its local stock when it syncs. The app records refunds after you issue them
in your payment service.

Sales are linked across devices when both use the same server. Catalog and
stall quantities are still per browser. Sales stored by older versions remain
in their original browser and are not automatically uploaded to the shared ledger.
Changing the address also changes which browser data is available.

The SQLite ledger defaults to `~/.slowlife-pos/ledger.sqlite3` and persists
across server restarts. Sessions are in memory and restart requires sign-in.
The local server binds to 127.0.0.1 for testing behind the protected tunnel.
Deployment on Hostinger and live Zoho syncing require additional setup. Use
sample data and keep the ledger file and passwords private.

Run the billing and scanner checks with `npm test` and the shared-ledger
permissions test with `py -m unittest test_server` on Windows.

## Scan a barcode at checkout

1. Save the barcode printed on the product under **Stall stock**. Include any leading zeros.
2. On your phone, open the POS over HTTPS, choose **Scan barcode**, and allow camera access.
3. Aim at one barcode. A match adds one unit and closes the camera. Tap **Scan barcode**
   again to add another unit, up to the quantity available.
4. Review the cart and total. Record payment and print the receipt from Checkout.

The scanner supports EAN-13, EAN-8, UPC-A, UPC-E, Code 128 and Code 39.
If the camera is unavailable, type the barcode into Search and press Enter or
tap the matching item. The camera processing stays in the browser.

A Python server bound to `127.0.0.1` is accessible on that computer only.
A phone needs an HTTPS test site for camera permission. A plain HTTP address for
the computer on Wi-Fi does not enable the phone camera. For an HTTPS deployment,
include the installed decoder at `node_modules/@zxing/library/umd/index.min.js`
alongside the app and use sample data until staff authentication is in place.

## Integration boundary

Before a Hostinger deployment, configure HTTPS, backups, and server-side credentials.
For the future Zoho integration, the server will import
Zoho item IDs, SKU mappings and stock for the event allocation. It should store
an incoming transaction once by POS receipt UUID before attempting Zoho writes.
After a timeout with an uncertain write outcome, reconcile with Zoho using the
receipt reference before retrying. Verify that the chosen Zoho transaction and
warehouse actually change stock exactly once in a test organization. Apply the
same controls to returns with and without restocking.

Zoho Inventory owns stock. The existing Zoho sync updates the Master Sheet and
Shopify. Verify Shopify receives online-available stock only before issuing
offline stall allocations. Keep walk-away stall receipts out of Shiprocket.
Add backups, approved GST settings, and a tested
multi-device allocation model before live use.
