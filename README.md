# The Slow Life Co. Stall POS

First milestone for a private POS. Start with a single device and sample data.

## Run locally

Run `npm ci` from this directory to install the camera decoder and enable the
scanner on browsers without native barcode detection. For basic checkout the
dependency is optional. Then run `python3 -m http.server 8080 --bind 127.0.0.1` and open
`http://localhost:8080/`. Open the app online once so it can cache the register.
Run the sales and returns checks with `npm test`.

1. Under **Stall stock**, add a product, SKU, price and quantity. Barcode and Zoho item ID are optional.
2. Under **Checkout**, add items and select payment. For UPI or card, confirm payment independently first.
3. Use **Sales & returns** to reopen a receipt, record an externally issued refund, or download the daily CSV. Daily summaries use India time.
4. Use **Move units** to record local stock arriving or leaving the stall.

The app stores sales and stock in browser IndexedDB on the device and origin where
they were entered. Clearing site data or changing device or domain leaves that
copy behind. The daily CSV is a reconciliation export. Receipts are payment
receipts and GST invoice generation remains outside this milestone.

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

Production needs a private authenticated server before deployment on Hostinger.
Store credentials in server-side environment variables. The server will import
Zoho item IDs, SKU mappings and stock for the event allocation. It should store
an incoming transaction once by POS receipt UUID before attempting Zoho writes.
After a timeout with an uncertain write outcome, reconcile with Zoho using the
receipt reference before retrying. Verify that the chosen Zoho transaction and
warehouse actually change stock exactly once in a test organization. Apply the
same controls to returns with and without restocking.

Zoho Inventory owns stock. The existing Zoho sync updates the Master Sheet and
Shopify. Verify Shopify receives online-available stock only before issuing
offline stall allocations. Keep walk-away stall receipts out of Shiprocket.
Add staff authentication, server-side audit history, backup and restore, approved
GST settings, and a tested multi-device allocation model before live use.
