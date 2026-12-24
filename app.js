import { transaction } from './store.js';
import { addSale, paise, productForBarcode, customerDetails } from './register.js';
import { createScanner } from './scanner.js';
import { labelDecoder } from './label.js';

const byId = id => document.getElementById(id);
const currency = new Intl.NumberFormat('en-IN', { style: 'currency', currency: 'INR' });
const indiaDate = new Intl.DateTimeFormat('en-CA', { timeZone: 'Asia/Kolkata', year: 'numeric', month: '2-digit', day: '2-digit' });
const money = amount => currency.format(amount / 100);
const date = timestamp => indiaDate.format(new Date(timestamp));
const identity = () => ({ id: crypto.randomUUID(), time: new Date().toISOString() });
const receiptNumber = sale => 'TSLC-' + sale.id.toUpperCase();
// Sales from before named cashiers have no stamp and are grouped as Unassigned.
const cashierOf = sale => ({
  id: sale.cashier?.id ?? sale.cashierId ?? 'unassigned',
  name: sale.cashier?.name ?? sale.cashierName ?? 'Unassigned',
});
const bill = byId('bill');
const cart = new Map();
// Products in the bill that are sold from a Zoho location other than the stall, by SKU.
const cartSources = new Map();
let zohoSearch = { query: '', items: null, error: '' };
let zohoSearchTimer;
let state;
let returnSaleId;
let refundId;
let role;
let user;
let cashierList = [];
let dashboardSales = [];
let reportRequest = 0;
let syncing = false;
let zohoMode = false;
let zohoPaused = false;
let zohoTransfers = false;

async function api(path, body) {
  const options = body === undefined ? {} : {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  };
  const response = await fetch('/api/' + path, options);
  if (!response.headers.get('Content-Type')?.includes('application/json')) {
    throw new Error('Start the POS with py server.py instead of the Python file server.');
  }
  const data = await response.json();
  if (!response.ok) throw Object.assign(new Error(data.error), { status: response.status });
  return data;
}

function selectView(view) {
  byId('password-form').reset();
  byId('password-result').textContent = '';
  // Pages opened from a Settings banner keep Settings marked in the menu.
  const menu = byId(view).dataset.parent ?? view;
  for (const tab of document.querySelectorAll('nav button')) tab.setAttribute('aria-pressed', String(tab.dataset.view === menu));
  for (const section of document.querySelectorAll('#register > section')) section.hidden = section.id !== view;
  if (view !== 'zoho-connect') showConnectStep('status');
}

function clearDashboard() {
  reportRequest++;
  dashboardSales = [];
  byId('summary').replaceChildren();
  byId('history').replaceChildren();
  byId('export').disabled = true;
}

function setRole(next) {
  user = next?.role ? next : null;
  role = user?.role;
  clearDashboard();
  for (const id of ['receipt-dialog', 'return-dialog', 'scanner-dialog', 'label-dialog', 'cashier-password-dialog']) {
    if (byId(id).open) byId(id).close();
  }
  byId('receipt').replaceChildren();
  byId('return-lines').replaceChildren();
  byId('login').hidden = !!role;
  byId('register').hidden = !role;
  byId('sidebar').hidden = byId('menu').hidden = !role;
  if (byId('register').hidden) setMenu(false);
  byId('sign-out').hidden = !role;
  byId('session-label').textContent = role === 'admin' ? 'Admin' : role === 'cashier' ? user.name : '';
  updateTabs();
  cart.clear();
  cartSources.clear();
  bill.reset();
  byId('customer-details').open = false;
  byId('confirm-payment').hidden = true;
  selectView('checkout');
  if (state) renderCheckout();
}

async function loadDashboard() {
  if (role !== 'admin') return;
  clearDashboard();
  const request = reportRequest;
  const day = byId('report-date').value;
  if (!day) return;
  try {
    const [sales, cashiers] = await Promise.all([api('sales?' + new URLSearchParams({ day })), api('cashiers')]);
    if (request !== reportRequest || role !== 'admin') return;
    dashboardSales = sales;
    cashierList = cashiers;
    renderSales();
    byId('export').disabled = false;
  } catch (error) {
    if (request !== reportRequest) return;
    if (error.status === 401 || error.status === 403) setRole(null);
    throw error;
  }
}

async function syncRegister() {
  if (!role || !navigator.onLine || syncing) return;
  syncing = true;
  try {
    const device = await transaction(data => { data.device ??= crypto.randomUUID(); });
    for (const sale of device.pending ?? []) {
      await api('sales', { ...sale, device: device.device });
      await transaction(data => { data.pending = data.pending.filter(item => item.id !== sale.id); });
    }
    const catalog = await api('catalog');
    if (catalog.source === 'zoho') {
      // Zoho mode: every device shows the shared stall stock, less this device's sales not yet uploaded.
      await transaction(data => {
        const unsent = new Map();
        for (const sale of data.pending ?? []) for (const line of sale.items) unsent.set(line.sku, (unsent.get(line.sku) ?? 0) + line.quantity);
        data.products = catalog.products.map(item => ({ ...item, stock: Math.max(item.stock - (unsent.get(item.sku) ?? 0), 0) }));
        data.zoho = true;
        data.transfers = catalog.transfers;
      });
    } else if (device.zoho) {
      await transaction(data => { data.zoho = false; });
    }
    const restocks = catalog.source === 'zoho' ? [] : await api('restocks?' + new URLSearchParams({ device: device.device }));
    if (restocks.length) {
      await transaction(data => {
        data.appliedRestocks ??= [];
        for (const entry of restocks) {
          if (data.appliedRestocks.includes(entry.id)) continue;
          const products = entry.items.map(line => data.products.find(item => item.sku === line.sku));
          if (products.some(product => !product)) continue;
          for (const [index, line] of entry.items.entries()) products[index].stock += line.quantity;
          data.appliedRestocks.push(entry.id);
        }
      });
    }
    updates.postMessage('changed');
    await refresh();
  } catch (error) {
    if (error.status === 401) setRole(null);
    byId('notice').textContent = error.message + ' Any unuploaded sales remain saved on this device.';
  } finally {
    syncing = false;
  }
}

function element(tag, value, className) {
  const node = document.createElement(tag);
  if (value !== undefined) node.textContent = value;
  if (className) node.className = className;
  return node;
}

function button(label, action) {
  const node = element('button', label);
  node.type = 'button';
  node.addEventListener('click', () => run(action));
  return node;
}

async function run(action) {
  byId('notice').textContent = '';
  byId('notice').classList.remove('error');
  try {
    await action();
  } catch (error) {
    byId('notice').textContent = error.message;
    byId('notice').classList.add('error');
  }
}

// The message floats over the page: confirmations leave by themselves, problems stay until the next action or a tap.
let noticeTimer;
new MutationObserver(() => {
  clearTimeout(noticeTimer);
  if (byId('notice').textContent && !byId('notice').classList.contains('error')) noticeTimer = setTimeout(() => { byId('notice').textContent = ''; }, 5000);
}).observe(byId('notice'), { childList: true, attributes: true });
byId('notice').addEventListener('click', () => { byId('notice').textContent = ''; });

function addToCart(item) {
  const other = cartSources.get(item.sku);
  if (other) throw new Error(item.name + ' is already in the bill from ' + other.locationName + '.');
  const next = (cart.get(item.sku) ?? 0) + 1;
  if (next > item.stock) throw new Error('No more stall stock is available for ' + item.name + '.');
  cart.set(item.sku, next);
  renderCheckout();
  return next;
}

function addScannedBarcode(barcode) {
  run(async () => {
    state = await transaction();
    const item = productForBarcode(state.products, barcode);
    if (!item) throw new Error('Barcode ' + barcode + ' is missing from Stall stock.');
    const quantity = addToCart(item);
    byId('notice').textContent = item.name + ' added. Quantity in cart: ' + quantity + '.';
  });
}

function addFromLocation(item, location) {
  const fromStall = cart.has(item.sku) && !cartSources.has(item.sku);
  if (fromStall) throw new Error(item.name + ' is already in the bill from the stall.');
  const next = (cart.get(item.sku) ?? 0) + 1;
  if (next > location.stock) throw new Error('No more stock of ' + item.name + ' at ' + location.name + '.');
  cartSources.set(item.sku, { sku: item.sku, name: item.name, price: item.price, zoho: item.zoho, barcode: item.barcode,
    stock: location.stock, location: location.id, locationName: location.name });
  cart.set(item.sku, next);
  renderCheckout();
  return next;
}

// Where a Zoho search result sells from: the stall if it has it, otherwise the location with the most stock.
function zohoSource(item) {
  const stall = state.products.find(product => product.sku === item.sku);
  const inBill = cartSources.get(item.sku);
  if (inBill) return { location: item.locations.find(loc => loc.id === inBill.location) ?? { id: inBill.location, name: inBill.locationName, stock: inBill.stock } };
  if (stall && (stall.stock > 0 || cart.has(item.sku))) return { stall };
  const best = item.locations.filter(loc => !loc.stall && loc.stock > 0).sort((a, b) => b.stock - a.stock)[0];
  return best ? { location: best } : {};
}

function addZohoResult(item) {
  const source = zohoSource(item);
  if (source.stall) return addToCart(source.stall);
  if (source.location) return addFromLocation(item, source.location);
  throw new Error('No stock of ' + item.name + ' at any location.');
}

function searchZoho() {
  clearTimeout(zohoSearchTimer);
  const query = byId('search').value.trim();
  if (!zohoMode || query.length < 2) {
    zohoSearch = { query: '', items: null, error: '' };
    return;
  }
  if (query === zohoSearch.query && zohoSearch.items) return;
  zohoSearch = { query, items: null, error: navigator.onLine ? '' : 'Zoho search needs internet. Showing stall stock only.' };
  if (!navigator.onLine) return;
  zohoSearchTimer = setTimeout(async function load(again = true) {
    try {
      const result = await api('zoho/search?' + new URLSearchParams({ q: query }));
      if (byId('search').value.trim() !== query) return;
      zohoSearch = { query, items: result.items, error: '' };
      renderCheckout();
      // Some stock figures were older than ten minutes and are being re-read: show the fresh numbers.
      if (result.refreshing && again) zohoSearchTimer = setTimeout(() => load(false), 4000);
    } catch (error) {
      if (byId('search').value.trim() !== query) return;
      zohoSearch = { query, items: null, error: 'Could not search Zoho: ' + error.message + ' Showing stall stock only.' };
      renderCheckout();
    }
  }, 300);
}

// Coloured product types, worked out from the name; anything else simply has no type.
const productTypes = [
  [/essential oil/i, 'Essential oil', 'violet'], [/hair|shampoo/i, 'Hair care', 'brown'], [/infusion|\btea\b(?! tree)(?!.*wash)/i, 'Infusion', 'rose'],
  [/bath/i, 'Bath', 'blue'], [/face|toner|lotion|body/i, 'Skin care', 'green'], [/\boil\b/i, 'Carrier oil', 'gold'],
];

function tileTop(item, note, low) {
  const top = element('span', undefined, 'tile-top');
  const type = productTypes.find(([pattern]) => pattern.test(item.name));
  if (type) top.append(element('span', type[1], 'type ' + type[2]));
  top.append(element('small', note, low ? 'low' : undefined));
  return top;
}

function tileBottom(item) {
  const bottom = element('span', undefined, 'tile-bottom');
  bottom.append(element('span', money(item.price), 'price'));
  const inCart = cart.get(item.sku);
  if (inCart) bottom.append(element('span', inCart + ' in bill', 'in-bill'));
  return bottom;
}

function zohoTile(item) {
  const source = zohoSource(item);
  const inCart = cart.get(item.sku) ?? 0;
  const tile = button('', () => addZohoResult(item));
  tile.className = 'product zoho-product';
  const available = source.stall ? source.stall.stock : source.location?.stock ?? 0;
  tile.disabled = available <= inCart;
  const stock = item.locations.length
    ? item.locations.map(loc => loc.name + ' ' + loc.stock).join(' · ')
    : 'No stock at any location';
  const from = source.stall ? 'Sells from the stall' : source.location ? 'Sells from ' + source.location.name : 'Out of stock';
  tile.append(tileTop(item, available ? available + ' left' : 'Out of stock', available < 3), element('strong', item.name), element('small', item.sku),
    element('small', stock, 'locations'), element('small', from, source.location ? 'elsewhere' : undefined), tileBottom(item));
  return tile;
}

function renderCheckout() {
  const search = byId('search').value.trim().toLowerCase();
  if (zohoSearch.items && search.length >= 2 && zohoSearch.query.toLowerCase() === search) {
    byId('products').replaceChildren(...zohoSearch.items.map(zohoTile));
    if (!zohoSearch.items.length) byId('products').append(element('p', 'No product in Zoho matches “' + zohoSearch.query + '”.'));
    renderBill();
    return;
  }
  const products = state.products.filter(item => [item.name, item.sku, item.barcode].some(value => value.toLowerCase().includes(search)));
  byId('products').replaceChildren(...products.map(item => {
    const tile = button('', () => addToCart(item));
    tile.className = 'product';
    tile.disabled = item.stock <= (cart.get(item.sku) ?? 0);
    tile.append(tileTop(item, item.stock > 0 ? item.stock + ' left' : 'Out of stock', item.stock < 3), element('strong', item.name), element('small', item.sku), tileBottom(item));
    return tile;
  }));
  if (!products.length) byId('products').append(element('p', search ? 'No matching products.' : zohoMode ? noStallStock() : 'Add products under Stall stock to start.'));
  if (zohoMode && search.length >= 2) byId('products').prepend(element('p', zohoSearch.error || 'Searching Zoho…', 'search-status'));
  renderBill();
}

function renderBill() {
  let subtotal = 0;
  byId('cart').replaceChildren(...Array.from(cart, ([sku, quantity]) => {
    const item = cartSources.get(sku) ?? state.products.find(product => product.sku === sku);
    subtotal += item.price * quantity;
    const row = element('div', undefined, 'cart-line');
    const controls = element('div', undefined, 'stepper');
    const decrease = button('−', () => {
      if (quantity === 1) {
        cart.delete(sku);
        cartSources.delete(sku);
      } else cart.set(sku, quantity - 1);
      renderCheckout();
    });
    decrease.setAttribute('aria-label', 'Remove one ' + item.name);
    const increase = button('+', () => {
      cart.set(sku, quantity + 1);
      renderCheckout();
    });
    increase.setAttribute('aria-label', 'Add one ' + item.name);
    increase.disabled = quantity >= item.stock;
    controls.append(decrease, element('span', String(quantity)), increase);
    const label = element('div');
    label.append(element('strong', item.name), element('small', money(item.price) + ' each' + (item.locationName ? ' · from ' + item.locationName : '')));
    row.append(label, controls, element('span', money(item.price * quantity), 'amount'));
    return row;
  }));
  if (!cart.size) byId('cart').append(element('p', 'No products yet. Tap a product or scan it to add it.', 'empty'));
  let discount;
  try { discount = paise(bill.elements.discount.value); } catch { discount = Infinity; }
  byId('subtotal').textContent = money(subtotal);
  byId('total').textContent = discount <= subtotal ? money(subtotal - discount) : '—';
  bill.querySelector('[type=submit]').disabled = !cart.size || discount > subtotal;
  const units = [...cart.values()].reduce((sum, quantity) => sum + quantity, 0);
  byId('view-bill').hidden = !units;
  byId('view-bill-count').textContent = units + (units === 1 ? ' item' : ' items');
  byId('view-bill-total').textContent = byId('total').textContent;
}
// On phones the bill is below the products: a bar leads to it while it is out of sight.
new IntersectionObserver(([entry]) => byId('view-bill').classList.toggle('away', entry.isIntersecting), { rootMargin: '0px 0px -80px' }).observe(bill);
byId('view-bill').addEventListener('click', () => bill.scrollIntoView({ block: 'start' }));

function noStallStock() {
  return zohoTransfers ? 'No stock at the stall yet. The admin can send stock under Move stock.'
    : 'No stock at the stall yet. Move stock to the stall location in Zoho Books; it shows here within 30 minutes.';
}

function updateTabs() {
  for (const tab of document.querySelectorAll('[data-admin]')) tab.hidden = role !== 'admin' || (tab.hasAttribute('data-zoho') && !zohoMode) || (tab.hasAttribute('data-transfers') && !zohoTransfers);
  for (const node of document.querySelectorAll('[data-admin-only]')) node.hidden = role !== 'admin';
  const current = document.querySelector('nav button[aria-pressed=true]');
  if (current?.hidden) selectView('checkout');
}

function renderZohoStock() {
  byId('catalog-status').textContent = state.products.length + ' products at the stall location';
  byId('zoho-list').replaceChildren(...state.products.map(item => {
    const row = element('article', undefined, 'stock-line');
    const label = element('div');
    label.append(element('strong', item.name), element('small', item.sku));
    row.append(label, element('span', money(item.price), 'amount'), element('span', item.stock + ' left', item.stock < 3 ? 'count low' : 'count'));
    if (role === 'admin') {
      const form = element('form', undefined, 'controls');
      const input = element('input');
      input.value = item.barcode ?? '';
      input.maxLength = 80;
      input.placeholder = 'Barcode';
      input.setAttribute('aria-label', 'Barcode for ' + item.name);
      form.append(input, element('button', 'Save barcode'));
      form.addEventListener('submit', event => {
        event.preventDefault();
        run(async () => {
          await api('zoho', { action: 'barcode', itemId: item.zoho, barcode: input.value });
          byId('notice').textContent = 'Barcode saved for ' + item.name + '. It applies on every device.';
          await syncRegister();
        });
      });
      row.append(form);
    } else {
      row.append(element('small', item.barcode ? 'Barcode ' + item.barcode : 'No barcode'));
    }
    return row;
  }));
  if (!state.products.length) byId('zoho-list').append(element('p', noStallStock()));
}

const zohoStates = {
  pending: 'Waiting to send to Zoho', retrying: 'Waiting to send to Zoho (retrying)', invoiced: 'Sending to Zoho',
  paid: 'In Zoho', review: 'Zoho: check total', error: 'Zoho: needs attention',
};
function zohoLabel(sale) {
  if (!sale.zoho) return zohoMode ? 'Waiting to send to Zoho' : '';
  return sale.zoho.state === 'paid' ? 'Zoho ' + sale.zoho.invoice : zohoStates[sale.zoho.state] ?? sale.zoho.state;
}

async function loadZoho() {
  if (role !== 'admin') return;
  let report;
  try {
    report = await api('zoho');
  } catch (error) {
    if (error.status === 401 || error.status === 403) setRole(null);
    throw error;
  }
  if (!report.connected) return;
  const cards = [['Sent to Zoho', report.posted], ['Waiting to send', report.waiting], ['Needs attention', report.attention]];
  byId('zoho-summary').replaceChildren(...cards.map(([label, value]) => {
    const card = element('div');
    card.append(element('small', label), element('h3', String(value)));
    return card;
  }));
  zohoPaused = report.paused;
  byId('pause-zoho').hidden = false;
  byId('pause-zoho').textContent = zohoPaused ? 'Resume Zoho sync' : 'Pause Zoho sync';
  byId('zoho-catalog').textContent = zohoPaused ? 'Zoho sync is paused. You can keep selling; sales wait here and are sent when you resume. Changes made in Zoho do not show in the POS until then.'
    : report.catalogError ? 'Could not read Zoho stock: ' + report.catalogError
    : report.refreshing ? 'Reading stock from Zoho…'
    : report.catalog ? 'Stall stock last read from Zoho ' + new Date(report.catalog).toLocaleString('en-IN') : 'Stall stock not read yet.';
  byId('zoho-problems').replaceChildren(...report.problems.map(problem => {
    const row = element('article', undefined, 'row');
    const label = element('div');
    label.append(element('strong', money(problem.total) + ' · ' + problem.cashier + ' · ' + new Date(problem.time).toLocaleString('en-IN')),
      element('p', problem.message ?? 'Unknown problem.'), element('small', 'Receipt ' + receiptNumber({ id: problem.saleId }) + (problem.invoice ? ' · Zoho ' + problem.invoice : '')));
    const controls = element('div', undefined, 'controls');
    if (problem.state === 'review') controls.append(button('Mark as checked', async () => { await api('zoho', { action: 'checked', saleId: problem.saleId }); await loadZoho(); }));
    else controls.append(button('Try again', async () => { await api('zoho', { action: 'retry', saleId: problem.saleId }); byId('notice').textContent = 'Sending again to Zoho.'; await loadZoho(); }));
    row.append(label, controls);
    return row;
  }));
  if (!report.problems.length) byId('zoho-problems').append(element('p', 'Nothing needs attention.'));
  byId('zoho-refunds').replaceChildren(...report.refunds.map(refund => {
    const row = element('article', undefined, 'row');
    const label = element('div');
    label.append(element('strong', 'Refund ' + money(refund.total) + (refund.invoice ? ' · invoice ' + refund.invoice : '')),
      element('small', refund.items.map(line => line.quantity + ' × ' + line.name).join(', ') + (refund.restock ? ' · return to stall stock' : ' · not restocked')));
    row.append(label, button('Entered in Zoho', async () => { await api('zoho', { action: 'refund-entered', refundId: refund.id }); await loadZoho(); }));
    return row;
  }));
  if (!report.refunds.length) byId('zoho-refunds').append(element('p', 'No refunds to enter.'));
}

function renderStock() {
  byId('zoho-stock').hidden = !zohoMode;
  byId('manual-stock').hidden = zohoMode;
  if (zohoMode) return renderZohoStock();
  byId('stock-list').replaceChildren(...state.products.map(item => {
    const row = element('article', undefined, 'stock-line');
    const form = element('form', undefined, 'controls');
    const quantity = element('input');
    quantity.type = 'number';
    quantity.min = '-1000000';
    quantity.max = '1000000';
    quantity.required = true;
    quantity.placeholder = '+ / −';
    quantity.setAttribute('aria-label', 'Units moved for ' + item.name);
    const submit = element('button', 'Move units');
    form.append(quantity, submit);
    form.addEventListener('submit', event => {
      event.preventDefault();
      const delta = quantity.valueAsNumber;
      run(async () => {
        await update(data => {
          const product = data.products.find(record => record.sku === item.sku);
          if (!Number.isSafeInteger(delta) || !delta || product.stock + delta < 0 || product.stock + delta > 1000000) {
            throw new Error('Enter a nonzero transfer that keeps stock between 0 and 1,000,000 units.');
          }
          product.stock += delta;
          data.movements.push({ ...identity(), sku: product.sku, delta });
        });
        byId('notice').textContent = 'Local stall stock updated.';
      });
    });
    const label = element('div');
    label.append(element('strong', item.name), element('small', item.sku));
    row.append(label, element('span', money(item.price), 'amount'), element('span', item.stock + ' left', item.stock < 3 ? 'count low' : 'count'), form);
    return row;
  }));
}

function entries(cashierFilter = byId('report-cashier').value) {
  return dashboardSales.flatMap(sale => [
    { ...sale, type: 'Sale', reference: receiptNumber(sale), cashier: cashierOf(sale) },
    // A return counts against the cashier who made the original sale.
    ...sale.returns.map(refund => ({ ...refund, total: -refund.total, type: 'Return', reference: receiptNumber(sale), payment: sale.payment, cashier: cashierOf(sale) })),
  ]).filter(entry => date(entry.time) === byId('report-date').value)
    .filter(entry => !cashierFilter || entry.cashier.id === cashierFilter)
    .sort((a, b) => b.time.localeCompare(a.time));
}

function renderCashierFilter(all) {
  const select = byId('report-cashier');
  const chosen = select.value;
  const names = new Map(cashierList.map(cashier => [cashier.id, cashier.name]));
  for (const entry of all) names.set(entry.cashier.id, entry.cashier.name);
  const options = [...names].sort((a, b) => a[1].localeCompare(b[1]));
  select.replaceChildren(new Option('All cashiers', ''), ...options.map(([id, name]) => new Option(name, id)));
  select.value = names.has(chosen) ? chosen : '';
}

function renderCashierTotals(all) {
  const groups = new Map();
  for (const entry of all) {
    const group = groups.get(entry.cashier.id) ?? { name: entry.cashier.name, count: 0, gross: 0, refunds: 0, Cash: 0, UPI: 0, Card: 0 };
    if (entry.type === 'Sale') { group.count++; group.gross += entry.total; } else group.refunds -= entry.total;
    group[entry.payment] += entry.total;
    groups.set(entry.cashier.id, group);
  }
  const rows = [...groups.values()].sort((a, b) => (b.gross - b.refunds) - (a.gross - a.refunds));
  byId('cashier-totals').tBodies[0].replaceChildren(...rows.map(group => {
    const row = element('tr');
    for (const value of [group.name, String(group.count), money(group.gross), money(group.refunds), money(group.gross - group.refunds), money(group.Cash), money(group.UPI), money(group.Card)]) {
      row.append(element('td', value));
    }
    return row;
  }));
  if (!rows.length) {
    const cell = element('td', 'No sales on this date.');
    cell.colSpan = 8;
    const row = element('tr');
    row.append(cell);
    byId('cashier-totals').tBodies[0].append(row);
  }
}

function renderSales() {
  const all = entries('');
  renderCashierFilter(all);
  renderCashierTotals(all);
  const daily = entries();
  const totals = ['Cash', 'UPI', 'Card'].map(method => [method, daily.filter(entry => entry.payment === method).reduce((sum, entry) => sum + entry.total, 0)]);
  totals.unshift(['Net sales', totals.reduce((sum, [, value]) => sum + value, 0)]);
  byId('summary').replaceChildren(...totals.map(([label, value]) => {
    const card = element('div');
    card.append(element('small', label), element('h3', money(value)));
    return card;
  }));
  byId('history').replaceChildren(...daily.map(entry => {
    const row = element('article', undefined, 'sale-line');
    const zohoText = entry.type === 'Sale' ? zohoLabel(entry) : '';
    const label = element('div');
    const time = new Date(entry.time).toLocaleTimeString('en-IN', { timeZone: 'Asia/Kolkata', hour: 'numeric', minute: '2-digit' });
    label.append(element('strong', entry.type + ' · ' + entry.payment + ' · ' + entry.cashier.name), element('small', time + (entry.customer ? ' · ' + customerText(entry) : '') + (zohoText ? ' · ' + zohoText : '')), element('small', entry.reference, 'reference'));
    row.append(label, element('span', money(entry.total), entry.total < 0 ? 'amount low' : 'amount'));
    if (entry.type === 'Sale') row.append(button('Receipt', () => receipt(entry, true)));
    return row;
  }));
  if (!daily.length) byId('history').append(element('p', 'No transactions on this date.'));
}

function customerText(sale) {
  return ['name', 'phone', 'email'].map(key => sale.customer?.[key]).filter(Boolean).join(' · ');
}

function receipt(sale, allowReturn = false) {
  const panel = byId('receipt');
  panel.replaceChildren(element('h2', 'The Slow Life Co.'), element('p', 'Stall payment receipt · ' + date(sale.time)), element('small', receiptNumber(sale)));
  const line = (label, amount, className = '') => {
    const row = element('div', undefined, 'receipt-line ' + className);
    row.append(element('span', label), element('span', money(amount)));
    return row;
  };
  const lines = element('div', undefined, 'receipt-lines');
  for (const item of sale.items) lines.append(line(item.quantity + ' × ' + item.name + (item.locationName ? ' (from ' + item.locationName + ')' : ''), item.price * item.quantity));
  panel.append(lines);
  if (sale.discount) panel.append(line('Discount', -sale.discount));
  panel.append(line('Paid by ' + sale.payment, sale.total, 'paid'), element('p', 'Served by ' + cashierOf(sale).name));
  if (sale.customer) panel.append(element('p', 'Customer: ' + customerText(sale)));
  if (sale.returns.length) panel.append(line('Refunded', sale.returns.reduce((sum, refund) => sum + refund.total, 0)));
  panel.append(element('p', 'Payment receipt only. Tax invoice is issued separately if applicable.', 'fine'));
  if (allowReturn && role === 'admin' && sale.items.some(item => sale.returns.flatMap(refund => refund.items).filter(line => line.sku === item.sku).reduce((sum, line) => sum + line.quantity, 0) < item.quantity)) {
    const action = button('Record a return', () => startReturn(sale));
    action.className = 'no-print';
    panel.append(action);
  }
  byId('receipt-dialog').showModal();
}

function startReturn(sale) {
  if (role !== 'admin') return;
  returnSaleId = sale.id;
  refundId = crypto.randomUUID();
  byId('receipt-dialog').close();
  byId('return-form').reset();
  byId('return-lines').replaceChildren(...sale.items.flatMap(item => {
    const returned = sale.returns.flatMap(refund => refund.items).filter(line => line.sku === item.sku).reduce((sum, line) => sum + line.quantity, 0);
    if (returned === item.quantity) return [];
    const label = element('label', item.name + ' · up to ' + (item.quantity - returned));
    const input = element('input');
    input.type = 'number';
    input.min = '0';
    input.max = String(item.quantity - returned);
    input.value = '0';
    input.dataset.sku = item.sku;
    label.append(input);
    return [label];
  }));
  byId('return-dialog').showModal();
}

const updates = new BroadcastChannel('slowlife-stall-pos');
async function refresh() {
  state = await transaction();
  if (zohoMode !== !!state.zoho || zohoTransfers !== !!state.transfers) {
    zohoMode = !!state.zoho;
    zohoTransfers = !!state.transfers;
    updateTabs();
  }
  renderCheckout();
  renderStock();
  const pending = state.pending?.length ?? 0;
  byId('sync-status').textContent = pending ? pending + ' sale(s) waiting to sync' : '';
}
async function update(change) {
  await transaction(change);
  updates.postMessage('changed');
  await refresh();
}
updates.onmessage = () => run(refresh);

// On phones the sidebar slides in from the Menu button; on wider screens it is always shown.
function setMenu(open) {
  byId('sidebar').classList.toggle('open', open);
  byId('menu-backdrop').hidden = !open;
  byId('menu').setAttribute('aria-expanded', String(open));
}
byId('menu').addEventListener('click', () => {
  setMenu(true);
  document.querySelector('nav button[aria-pressed=true]')?.focus();
});
byId('menu-backdrop').addEventListener('click', () => setMenu(false));
document.addEventListener('keydown', event => {
  if (event.key !== 'Escape' || !byId('sidebar').classList.contains('open')) return;
  setMenu(false);
  byId('menu').focus();
});

for (const tab of document.querySelectorAll('nav button')) {
  tab.addEventListener('click', () => run(async () => {
    if (tab.hasAttribute('data-admin') && role !== 'admin') return;
    await openView(tab.dataset.view);
  }));
}
async function openView(view) {
  setMenu(false);
  selectView(view);
  if (view === 'sales') await loadDashboard();
  else clearDashboard();
  if (view === 'cashiers') await loadCashiers();
  if (view === 'zoho-sync') await loadZoho();
  if (view === 'move-stock') await loadTransfers();
  if (view === 'settings' || view === 'zoho-connect') await loadConnection();
}
for (const link of document.querySelectorAll('[data-open]')) {
  link.addEventListener('click', () => run(async () => { if (role === 'admin') await openView(link.dataset.open); }));
}

byId('login-form').addEventListener('submit', event => {
  event.preventDefault();
  const form = event.currentTarget;
  run(async () => {
    const body = { role: form.elements.role.value, password: form.elements.password.value };
    if (body.role === 'cashier') body.name = form.elements.name.value;
    const data = await api('login', body);
    form.reset();
    toggleLoginName();
    setRole(data);
    await syncRegister();
  });
});
byId('password-form').addEventListener('submit', async event => {
  event.preventDefault();
  const form = event.currentTarget;
  if (role !== 'admin' || form.dataset.saving) return;
  const status = byId('password-result');
  status.textContent = '';
  const currentPassword = form.elements.currentPassword.value;
  const newPassword = form.elements.newPassword.value;
  if (newPassword !== form.elements.confirmPassword.value) {
    status.textContent = 'The new passwords do not match.';
    return;
  }
  const submit = form.querySelector('button');
  form.dataset.saving = 'true';
  submit.disabled = true;
  try {
    await api('passwords', { currentPassword, newPassword });
    form.reset();
    status.textContent = 'Admin password saved. Other admin sessions must sign in again.';
  } catch (error) {
    if (error.status === 401 || error.status === 403) {
      setRole(null);
      byId('notice').textContent = error.message;
    } else {
      status.textContent = error.message;
    }
  } finally {
    delete form.dataset.saving;
    submit.disabled = false;
  }
});
byId('sign-out').addEventListener('click', () => run(async () => {
  await api('logout', {});
  setRole(null);
}));
byId('search').addEventListener('input', () => {
  searchZoho();
  renderCheckout();
});
byId('search').addEventListener('keydown', event => {
  if (event.key !== 'Enter' || event.isComposing || event.repeat) return;
  const typed = event.currentTarget.value.trim();
  if (productForBarcode(state.products, typed)) return addScannedBarcode(typed);
  // A barcode or SKU typed in full that is not at the stall: add it from Zoho if it is in the results.
  const match = zohoSearch.items?.find(item => [item.barcode, item.sku].some(code => code && code.toLowerCase() === typed.toLowerCase()));
  if (match) run(async () => { addZohoResult(match); byId('notice').textContent = match.name + ' added.'; });
});
byId('scan-barcode').addEventListener('click', createScanner(byId('scanner-dialog'), addScannedBarcode));

let labelProducts = [];
function showLabelMatches(products) {
  byId('label-matches').replaceChildren(element('p', products.length > 1 ? 'Which product is it?' : 'Tap to add it to the bill:'), ...products.map(item => {
    const choice = button('', async () => {
      byId('label-dialog').close();
      state = await transaction();
      const quantity = item.locations ? addZohoResult(item) : addToCart(state.products.find(product => product.sku === item.sku));
      byId('notice').textContent = item.name + ' added. Quantity in cart: ' + quantity + '.';
    });
    choice.className = 'product';
    choice.append(element('strong', item.name), element('span', money(item.price)));
    return choice;
  }));
}
const scanLabel = createScanner(byId('label-dialog'), () => {}, {
  hint: 'Hold the front label close and steady, so the product name fills the picture.',
  prepare: () => {
    byId('label-dialog').querySelector('[role=status]').textContent = 'Preparing the label reader. The first time can take a minute…';
    return labelDecoder(labelProducts, showLabelMatches)();
  },
});
byId('scan-label').addEventListener('click', () => run(async () => {
  byId('label-matches').replaceChildren();
  labelProducts = state.products;
  if (zohoMode && navigator.onLine) {
    // Compare with every product, so one that is not at the stall is not mistaken for one that is.
    try { labelProducts = (await api('zoho/products')).items; } catch { /* the stall products still work */ }
  }
  await scanLabel();
}));
bill.elements.discount.addEventListener('input', renderCheckout);
bill.addEventListener('change', event => {
  if (event.target.name !== 'payment') return;
  byId('confirm-payment').hidden = bill.elements.payment.value === 'Cash';
  bill.elements.confirmed.checked = false;
});
bill.addEventListener('submit', event => {
  event.preventDefault();
  if (!role || bill.dataset.saving) return;
  bill.dataset.saving = 'true';
  run(async () => {
    try {
      // Stamp the cashier now so a sale queued offline is still credited to them after a shift change.
      const key = { ...identity(), cashierId: user.id, cashierName: user.name };
      const payment = bill.elements.payment.value;
      const discount = paise(bill.elements.discount.value);
      const confirmed = bill.elements.confirmed.checked;
      const customer = customerDetails({ name: bill.elements.customerName.value, phone: bill.elements.customerPhone.value, email: bill.elements.customerEmail.value });
      if (customer) key.customer = customer;
      let sale;
      await update(data => {
        data.pending ??= [];
        // Products from other locations are copies, so a failed save leaves nothing half-deducted.
        const elsewhere = Array.from(cartSources.values(), product => ({ ...product }));
        addSale({ products: [...data.products, ...elsewhere], sales: data.pending }, cart, discount, payment, confirmed, key);
        sale = data.pending[0];
      });
      cart.clear();
      cartSources.clear();
      byId('search').value = '';
      searchZoho();
      bill.reset();
      byId('customer-details').open = false;
      byId('confirm-payment').hidden = true;
      renderCheckout();
      receipt(sale);
      void syncRegister();
    } finally {
      delete bill.dataset.saving;
    }
  });
});
byId('add-product').addEventListener('submit', event => {
  event.preventDefault();
  const form = event.currentTarget;
  const fields = new FormData(form);
  run(async () => {
    const item = Object.fromEntries(Array.from(fields, ([key, value]) => [key, value.trim()]));
    if (!item.name || !item.sku) throw new Error('Product name and SKU are required.');
    item.price = paise(item.price);
    item.stock = Number(item.stock);
    await update(data => {
      if (data.products.some(product => product.sku.toLowerCase() === item.sku.toLowerCase() || (item.barcode && product.barcode === item.barcode))) {
        throw new Error('That SKU or barcode already exists.');
      }
      data.products.push(item);
      if (item.stock) data.movements.push({ ...identity(), sku: item.sku, delta: item.stock });
    });
    form.reset();
  });
});
byId('return-form').addEventListener('submit', event => {
  event.preventDefault();
  const form = event.currentTarget;
  if (role !== 'admin' || form.dataset.saving) return;
  form.dataset.saving = 'true';
  run(async () => {
    try {
      const quantities = Object.fromEntries(Array.from(form.querySelectorAll('[data-sku]'), input => [input.dataset.sku, Number(input.value)]));
      await api('refunds', { id: refundId, saleId: returnSaleId, quantities, restock: form.elements.restock.checked });
      byId('return-dialog').close();
      byId('notice').textContent = 'Refund recorded.';
      void run(loadDashboard);
      void syncRegister();
    } catch (error) {
      let alert = byId('return-error');
      if (!alert) {
        alert = element('p');
        alert.id = 'return-error';
        alert.setAttribute('role', 'alert');
        form.append(alert);
      }
      alert.textContent = error.message;
    } finally {
      delete form.dataset.saving;
    }
  });
});
byId('cancel-return').addEventListener('click', () => byId('return-dialog').close());
byId('return-dialog').addEventListener('close', () => byId('return-error')?.remove());
byId('print').addEventListener('click', () => window.print());
byId('report-date').value = date(Date.now());
byId('report-date').addEventListener('change', () => run(loadDashboard));
byId('refresh-zoho-sync').addEventListener('click', () => run(loadZoho));
byId('pause-zoho').addEventListener('click', () => run(async () => {
  const pause = !zohoPaused;
  byId('pause-zoho').disabled = true;
  try {
    await api('zoho', { action: pause ? 'pause' : 'resume' });
    byId('notice').textContent = pause ? 'Zoho sync paused.' : 'Zoho sync resumed. Sending waiting sales and reading stock.';
    await loadZoho();
  } finally {
    byId('pause-zoho').disabled = false;
  }
}));
byId('refresh-zoho').addEventListener('click', () => run(async () => {
  await api('zoho', { action: 'refresh' });
  byId('notice').textContent = 'Reading every item from Zoho. This can take a few minutes for a large catalogue; stock updates here as it finishes.';
}));
setInterval(() => { if (!byId('zoho-sync').hidden && navigator.onLine) void run(loadZoho); }, 15000);
byId('report-cashier').addEventListener('change', () => run(async () => renderSales()));
byId('refresh-sales').addEventListener('click', () => run(loadDashboard));
byId('export').addEventListener('click', () => run(() => {
  if (role !== 'admin' || byId('export').disabled) return;
  const rows = [['Date and time (UTC)', 'Transaction', 'Receipt', 'Type', 'Payment', 'Cashier', 'Amount INR', 'Customer name', 'Customer phone', 'Customer email']];
  // A leading apostrophe stops a spreadsheet from treating typed text such as +91… or =… as a formula.
  const typed = value => /^[=+\-@]/.test(value ?? '') ? "'" + value : value ?? '';
  for (const entry of entries()) rows.push([entry.time, entry.id, entry.reference, entry.type, entry.payment, entry.cashier.name, (entry.total / 100).toFixed(2),
    typed(entry.customer?.name), typed(entry.customer?.phone), typed(entry.customer?.email)]);
  const csv = rows.map(row => row.map(value => '"' + String(value).replaceAll('"', '""') + '"').join(',')).join('\r\n');
  const url = URL.createObjectURL(new Blob([csv], { type: 'text/csv' }));
  const link = element('a');
  link.href = url;
  const cashier = byId('report-cashier');
  const suffix = cashier.value ? '-' + cashier.selectedOptions[0].text.replace(/[^\p{L}\p{N}]+/gu, '-') : '';
  link.download = 'TSLC-sales-' + byId('report-date').value + suffix + '.csv';
  link.click();
  setTimeout(() => URL.revokeObjectURL(url), 5000);
}));

function toggleLoginName() {
  const cashier = byId('login-form').elements.role.value === 'cashier';
  byId('login-name').hidden = !cashier;
  byId('login-form').elements.name.required = cashier;
}
byId('login-form').elements.role.addEventListener('change', toggleLoginName);
toggleLoginName();

async function loadCashiers() {
  if (role !== 'admin') return;
  try {
    cashierList = await api('cashiers');
  } catch (error) {
    if (error.status === 401 || error.status === 403) setRole(null);
    throw error;
  }
  if (role !== 'admin') return;
  byId('cashier-list').replaceChildren(...cashierList.map(cashier => {
    const row = element('article', undefined, 'row');
    const label = element('div');
    label.append(element('strong', cashier.name), element('small', cashier.active ? 'Active' : 'Turned off — cannot sign in'));
    const controls = element('div', undefined, 'controls');
    controls.append(
      button('Reset password', () => startCashierPassword(cashier)),
      button(cashier.active ? 'Turn off' : 'Turn on', async () => {
        await api('cashiers', { id: cashier.id, active: !cashier.active });
        byId('notice').textContent = cashier.name + (cashier.active ? ' can no longer sign in. Their past sales are kept.' : ' can sign in again.');
        await loadCashiers();
      }),
    );
    row.append(label, controls);
    if (!cashier.active) row.classList.add('inactive');
    return row;
  }));
  if (!cashierList.length) byId('cashier-list').append(element('p', 'No cashiers yet.'));
}

let passwordCashier;
function startCashierPassword(cashier) {
  passwordCashier = cashier;
  byId('cashier-password-form').reset();
  byId('cashier-password-error').textContent = '';
  byId('cashier-password-for').textContent = 'New password for ' + cashier.name + '. They will be signed out on other devices.';
  byId('cashier-password-dialog').showModal();
}
byId('cancel-cashier-password').addEventListener('click', () => byId('cashier-password-dialog').close());
byId('cashier-password-form').addEventListener('submit', async event => {
  event.preventDefault();
  const form = event.currentTarget;
  const alert = byId('cashier-password-error');
  if (form.elements.password.value !== form.elements.confirm.value) {
    alert.textContent = 'The new passwords do not match.';
    return;
  }
  try {
    await api('cashiers', { id: passwordCashier.id, password: form.elements.password.value });
    byId('cashier-password-dialog').close();
    byId('notice').textContent = 'Password saved for ' + passwordCashier.name + '.';
  } catch (error) {
    alert.textContent = error.message;
  }
});
byId('add-cashier').addEventListener('submit', event => {
  event.preventDefault();
  const form = event.currentTarget;
  run(async () => {
    const name = form.elements.name.value.trim();
    await api('cashiers', { name, password: form.elements.password.value });
    form.reset();
    byId('notice').textContent = name + ' added. They can now sign in as a cashier with their name and password.';
    await loadCashiers();
  });
});
// ---- First-time setup of a hosted POS ----
function showSetup(needed) {
  byId('setup-form').hidden = !needed;
  byId('login-title').hidden = byId('login-form').hidden = needed;
}
byId('setup-form').addEventListener('submit', event => {
  event.preventDefault();
  const form = event.currentTarget;
  run(async () => {
    const { code, adminPassword, adminAgain, cashierName, cashierPassword } = form.elements;
    if (adminPassword.value !== adminAgain.value) throw new Error('The admin passwords do not match.');
    await api('setup', { code: code.value, adminPassword: adminPassword.value, cashierName: cashierName.value, cashierPassword: cashierPassword.value });
    form.reset();
    showSetup(false);
    byId('login-form').elements.role.value = 'admin';
    toggleLoginName();
    byId('notice').textContent = 'StallMate is set up. Sign in with your new admin password.';
  });
});

// ---- Connect Zoho Books (admin) ----
const connectSteps = ['status', 'sign-in', 'organization', 'location', 'customer'];
function showConnectStep(step) {
  for (const name of connectSteps) byId('connect-' + name).hidden = name !== step;
  byId('connect-error').textContent = '';
  if (step === 'status') for (const name of connectSteps.slice(1)) byId('connect-' + name).reset();
}
async function loadConnection() {
  const connection = await api('zoho/connection');
  const place = [connection.organization, connection.location, connection.customer].filter(Boolean).join(' · ');
  byId('zoho-banner').textContent = connection.connected ? 'Connected' + (place ? ': ' + place : '') : 'Not connected. Tap to connect.';
  byId('connect-summary').textContent = connection.connected
    ? 'Connected to ' + connection.organization + '. Stock comes from ' + connection.location + ' and sales go to ' + connection.customer + '. Prices in Zoho ' + (connection.pricesIncludeGst ? 'include GST.' : 'are without GST.')
    : 'Not connected. Connect to bring in products, prices and stock, and to turn each sale into a paid invoice.';
  byId('connect-start').hidden = !connection.available;
  byId('connect-start').textContent = connection.connected ? 'Connect again with a new code' : 'Connect Zoho Books';
  byId('connect-start').classList.toggle('primary', !connection.connected);
  byId('connect-reuse').hidden = !connection.available || !connection.canReuse;
}
function fillSelect(select, options, label) {
  select.replaceChildren(...(options.length === 1 ? [] : [new Option(options.length ? 'Choose…' : label, '')]), ...options.map(item => new Option(item.name, item.id)));
}
// Zoho answers slowly at times: hold the buttons and show problems beside the step, not only at the top.
async function connectAction(action) {
  const buttons = [...byId('zoho-connect').querySelectorAll('button')];
  byId('connect-error').textContent = '';
  for (const item of buttons) item.disabled = true;
  try {
    await action();
  } catch (error) {
    if (error.status === 401 || error.status === 403) setRole(null);
    byId('connect-error').textContent = error.message;
  } finally {
    for (const item of buttons) item.disabled = false;
  }
}
const connectApi = body => api('zoho/connection', body);
function showOrganizations(result) {
  if (!result.organizations.length) throw new Error('This Zoho user has no Zoho Books organisation.');
  fillSelect(byId('connect-organization').elements.id, result.organizations);
  showConnectStep('organization');
}
async function findCustomer() {
  const form = byId('connect-customer');
  const search = form.elements.search.value.trim();
  if (!search) throw new Error('Type part of the customer name.');
  const { customers } = await connectApi({ step: 'customers', search });
  fillSelect(form.elements.customer, customers, 'No customer found');
}
byId('connect-start').addEventListener('click', () => showConnectStep('sign-in'));
byId('connect-reuse').addEventListener('click', () => connectAction(async () => showOrganizations(await connectApi({ step: 'reuse' }))));
byId('copy-scope').addEventListener('click', () => run(async () => {
  await navigator.clipboard.writeText(byId('connect-scope').textContent);
  byId('notice').textContent = 'Scope copied.';
}));
byId('find-customer').addEventListener('click', () => connectAction(findCustomer));
byId('connect-customer').elements.search.addEventListener('keydown', event => {
  if (event.key !== 'Enter') return;
  event.preventDefault();
  void connectAction(findCustomer);
});
byId('connect-sign-in').addEventListener('submit', event => {
  event.preventDefault();
  const form = event.currentTarget;
  void connectAction(async () => {
    const { clientId, clientSecret, code } = form.elements;
    const result = await connectApi({ step: 'sign-in', clientId: clientId.value, clientSecret: clientSecret.value, code: code.value });
    form.reset();
    showOrganizations(result);
  });
});
byId('connect-organization').addEventListener('submit', event => {
  event.preventDefault();
  const id = event.currentTarget.elements.id.value;
  void connectAction(async () => {
    const { locations } = await connectApi({ step: 'organization', id });
    fillSelect(byId('connect-location').elements.id, locations, 'No active location');
    showConnectStep('location');
  });
});
byId('connect-location').addEventListener('submit', event => {
  event.preventDefault();
  void connectAction(async () => {
    showConnectStep('customer');
    await findCustomer();
  });
});
byId('connect-customer').addEventListener('submit', event => {
  event.preventDefault();
  const form = event.currentTarget;
  void connectAction(async () => {
    await connectApi({ step: 'finish', location: byId('connect-location').elements.id.value, customer: form.elements.customer.value, pricesIncludeGst: form.elements.gst.value === 'yes' });
    showConnectStep('status');
    byId('notice').textContent = 'Zoho Books is connected. The first stock read can take a few minutes.';
    await loadConnection();
    await syncRegister();
  });
});

// ---- Move stock (admin, Zoho only) ----
let transferOptions;
let transferId = crypto.randomUUID();
const transferQuantities = new Map();
const transferDirection = () => byId('transfer-form').elements.direction.value;
const newTransfer = () => { transferId = crypto.randomUUID(); };

async function loadTransfers() {
  if (role !== 'admin') return;
  try {
    transferOptions = await api('transfers');
  } catch (error) {
    if (error.status === 401 || error.status === 403) setRole(null);
    throw error;
  }
  const select = byId('transfer-location');
  const chosen = select.value;
  select.replaceChildren(...transferOptions.locations.map(loc => new Option(loc.name, loc.id)));
  if (transferOptions.locations.some(loc => loc.id === chosen)) select.value = chosen;
  renderTransferForm();
  byId('transfer-history').replaceChildren(...transferOptions.transfers.map(transfer => {
    const row = element('article', undefined, 'row');
    const label = element('div');
    const where = transferOptions.locations.find(loc => loc.id === transfer.otherLocation)?.name ?? 'other location';
    const units = transfer.lines.reduce((sum, line) => sum + line.quantity, 0);
    const names = new Map(transferOptions.items.map(item => [item.zoho, item.name]));
    label.append(
      element('strong', (transfer.direction === 'to-stall' ? where + ' → Stall' : 'Stall → ' + where) + ' · ' + units + ' units · ' + transfer.number),
      element('small', new Date(transfer.created).toLocaleString('en-IN') + ' · ' + transfer.lines.map(line => line.quantity + ' × ' + (names.get(line.itemId) ?? line.itemId)).join(', ')),
    );
    if (transfer.state !== 'done') label.append(element('p', 'Not finished: ' + (transfer.message ?? 'unknown problem') + ' Submit the same transfer again to finish it.'));
    row.append(label);
    return row;
  }));
  if (!transferOptions.transfers.length) byId('transfer-history').append(element('p', 'No transfers yet.'));
}

function renderTransferForm() {
  if (!transferOptions) return;
  const toStall = transferDirection() === 'to-stall';
  const other = byId('transfer-location').value;
  const otherName = transferOptions.locations.find(loc => loc.id === other)?.name ?? 'location';
  byId('other-label').textContent = toStall ? 'From location' : 'Return to location';
  byId('other-column').textContent = 'At ' + otherName;
  byId('fill-leftovers').hidden = toStall;
  const query = byId('transfer-search').value.trim().toLowerCase();
  const source = item => toStall ? (item.locations[other] ?? 0) : item.stock;
  const rows = transferOptions.items
    .filter(item => source(item) > 0 || transferQuantities.get(item.zoho))
    .filter(item => !query || (item.name + ' ' + item.sku).toLowerCase().includes(query));
  byId('transfer-note').textContent = transferOptions.locations.length
    ? (toStall ? 'Products with stock at ' + otherName : 'Products at the stall') + ' · stock read ' + (transferOptions.stockRead ? new Date(transferOptions.stockRead).toLocaleString('en-IN') : 'not yet') + '. Zoho is re-checked when you submit.'
    : 'Zoho has no other active location.';
  byId('transfer-table').tBodies[0].replaceChildren(...rows.map(item => {
    const row = element('tr');
    const input = element('input');
    input.type = 'number';
    input.min = '0';
    input.max = String(source(item));
    input.step = '1';
    input.inputMode = 'numeric';
    input.value = transferQuantities.get(item.zoho) ?? '';
    input.setAttribute('aria-label', 'Units of ' + item.name + ' to move');
    input.addEventListener('input', () => {
      const value = Number(input.value);
      if (input.value === '' || value === 0) transferQuantities.delete(item.zoho);
      else transferQuantities.set(item.zoho, value);
      newTransfer();
      renderTransferSummary();
    });
    const name = element('td');
    name.append(element('strong', item.name), element('small', item.sku));
    const cell = element('td');
    cell.append(input);
    row.append(name, element('td', String(item.locations[other] ?? 0)), element('td', String(item.stock)), cell);
    return row;
  }));
  if (!rows.length) {
    const cell = element('td', query ? 'No matching products.' : toStall ? 'No stock at ' + otherName + '.' : 'Nothing at the stall to return.');
    cell.colSpan = 4;
    const row = element('tr');
    row.append(cell);
    byId('transfer-table').tBodies[0].append(row);
  }
  renderTransferSummary();
}

function transferLines() {
  return [...transferQuantities].filter(([, quantity]) => quantity > 0).map(([itemId, quantity]) => ({ itemId, quantity }));
}

function transferProblem() {
  const toStall = transferDirection() === 'to-stall';
  const other = byId('transfer-location').value;
  if (!other) return 'Choose a location.';
  for (const { itemId, quantity } of transferLines()) {
    const item = transferOptions.items.find(entry => entry.zoho === itemId);
    const available = toStall ? (item.locations[other] ?? 0) : item.stock;
    if (!Number.isInteger(quantity) || quantity < 1) return 'Enter whole units for ' + item.name + '.';
    if (quantity > available) return 'Only ' + available + ' of ' + item.name + (toStall ? ' at that location.' : ' at the stall.');
  }
  return transferLines().length ? '' : 'Enter units for at least one product.';
}

function renderTransferSummary() {
  const lines = transferLines();
  const units = lines.reduce((sum, line) => sum + line.quantity, 0);
  byId('transfer-summary').textContent = lines.length ? lines.length + (lines.length === 1 ? ' product, ' : ' products, ') + units + (units === 1 ? ' unit' : ' units') + ' selected.' : '';
  byId('transfer-error').textContent = lines.length ? transferProblem() : '';
}

for (const input of byId('transfer-form').elements.direction) input.addEventListener('change', () => { transferQuantities.clear(); newTransfer(); renderTransferForm(); });
byId('transfer-location').addEventListener('change', () => { transferQuantities.clear(); newTransfer(); renderTransferForm(); });
byId('transfer-search').addEventListener('input', renderTransferForm);
byId('fill-leftovers').addEventListener('click', () => {
  transferQuantities.clear();
  for (const item of transferOptions.items) if (item.stock > 0) transferQuantities.set(item.zoho, item.stock);
  newTransfer();
  renderTransferForm();
});
byId('transfer-form').addEventListener('submit', event => {
  event.preventDefault();
  const problem = transferProblem();
  byId('transfer-error').textContent = problem;
  if (problem) return;
  const toStall = transferDirection() === 'to-stall';
  const where = byId('transfer-location').selectedOptions[0].text;
  const lines = transferLines();
  const units = lines.reduce((sum, line) => sum + line.quantity, 0);
  if (!confirm((toStall ? 'Send ' + units + ' units from ' + where + ' to the stall?' : 'Return ' + units + ' units from the stall to ' + where + '?') + ' This creates a transfer order in Zoho.')) return;
  const submit = byId('transfer-submit');
  submit.disabled = true;
  run(async () => {
    try {
      const transfer = await api('transfers', { id: transferId, direction: transferDirection(), otherLocation: byId('transfer-location').value, lines });
      transferQuantities.clear();
      newTransfer();
      byId('notice').textContent = 'Transfer ' + transfer.number + ' created in Zoho and received. Stall stock is updated.';
      await syncRegister();
    } catch (error) {
      byId('transfer-error').textContent = error.message + (error.status >= 500 || !error.status ? ' Nothing was lost: press the button again to finish this transfer.' : '');
      throw error;
    } finally {
      submit.disabled = false;
      await loadTransfers();
    }
  });
});

const network = () => {
  byId('network').textContent = navigator.onLine ? 'Online' : 'Offline';
  byId('network').className = navigator.onLine ? '' : 'offline';
};
window.addEventListener('online', () => {
  network();
  void syncRegister();
  if (!byId('sales').hidden) void run(loadDashboard);
});
window.addEventListener('offline', () => {
  network();
  clearDashboard();
  if (byId('return-dialog').open) byId('return-dialog').close();
  if (byId('receipt-dialog').open) byId('receipt-dialog').close();
  byId('receipt').replaceChildren();
});
setInterval(() => { void syncRegister(); }, 15000);
setInterval(() => { if (!byId('sales').hidden && navigator.onLine) void run(loadDashboard); }, 15000);
network();
if ('serviceWorker' in navigator) {
  navigator.serviceWorker.register('./sw.js').catch(() => { byId('network').textContent = 'Offline cache unavailable'; });
}
await run(async () => {
  await refresh();
  const session = await api('session');
  setRole(session);
  showSetup(!!session.setup);
  void syncRegister();
});
