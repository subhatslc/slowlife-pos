import { transaction } from './store.js';
import { addSale, addReturn, paise, productForBarcode } from './register.js';
import { createScanner } from './scanner.js';

const byId = id => document.getElementById(id);
const currency = new Intl.NumberFormat('en-IN', { style: 'currency', currency: 'INR' });
const indiaDate = new Intl.DateTimeFormat('en-CA', { timeZone: 'Asia/Kolkata', year: 'numeric', month: '2-digit', day: '2-digit' });
const money = amount => currency.format(amount / 100);
const date = timestamp => indiaDate.format(new Date(timestamp));
const identity = () => ({ id: crypto.randomUUID(), time: new Date().toISOString() });
const receiptNumber = sale => 'TSLC-' + sale.id.toUpperCase();
const bill = byId('bill');
const cart = new Map();
let state;
let returnSaleId;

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
  try {
    await action();
  } catch (error) {
    byId('notice').textContent = error.message;
  }
}

function addToCart(item) {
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

function renderCheckout() {
  const search = byId('search').value.trim().toLowerCase();
  const products = state.products.filter(item => [item.name, item.sku, item.barcode].some(value => value.toLowerCase().includes(search)));
  byId('products').replaceChildren(...products.map(item => {
    const tile = button('', () => addToCart(item));
    tile.className = 'product';
    tile.disabled = item.stock <= (cart.get(item.sku) ?? 0);
    tile.append(element('strong', item.name), element('small', item.sku + ' · ' + item.stock + ' in stock'), element('span', money(item.price)));
    return tile;
  }));
  if (!products.length) byId('products').append(element('p', search ? 'No matching products.' : 'Add products under Stall stock to start.'));
  let subtotal = 0;
  byId('cart').replaceChildren(...Array.from(cart, ([sku, quantity]) => {
    const item = state.products.find(product => product.sku === sku);
    subtotal += item.price * quantity;
    const row = element('div', undefined, 'row');
    const controls = element('div', undefined, 'controls');
    const decrease = button('−', () => {
      if (quantity === 1) cart.delete(sku);
      else cart.set(sku, quantity - 1);
      renderCheckout();
    });
    decrease.setAttribute('aria-label', 'Remove one ' + item.name);
    controls.append(decrease, element('span', String(quantity)));
    row.append(element('span', item.name), controls);
    return row;
  }));
  if (!cart.size) byId('cart').append(element('p', 'Your cart is empty.'));
  let discount;
  try { discount = paise(bill.elements.discount.value); } catch { discount = Infinity; }
  byId('total').textContent = discount <= subtotal ? money(subtotal - discount) : '—';
  bill.querySelector('[type=submit]').disabled = !cart.size || discount > subtotal;
}

function renderStock() {
  byId('stock-list').replaceChildren(...state.products.map(item => {
    const row = element('article', undefined, 'row');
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
    row.append(element('strong', item.name), element('small', item.sku + ' · ' + item.stock + ' units'), form);
    return row;
  }));
}

function entries() {
  return state.sales.flatMap(sale => [
    { ...sale, type: 'Sale', reference: receiptNumber(sale) },
    ...sale.returns.map(refund => ({ ...refund, total: -refund.total, type: 'Return', reference: receiptNumber(sale), payment: sale.payment })),
  ]).filter(entry => date(entry.time) === byId('report-date').value)
    .sort((a, b) => b.time.localeCompare(a.time));
}

function renderSales() {
  const daily = entries();
  const totals = ['Cash', 'UPI', 'Card'].map(method => [method, daily.filter(entry => entry.payment === method).reduce((sum, entry) => sum + entry.total, 0)]);
  totals.unshift(['Net sales', totals.reduce((sum, [, value]) => sum + value, 0)]);
  byId('summary').replaceChildren(...totals.map(([label, value]) => {
    const card = element('div');
    card.append(element('small', label), element('h3', money(value)));
    return card;
  }));
  byId('history').replaceChildren(...daily.map(entry => {
    const row = element('article', undefined, 'row');
    row.append(element('strong', entry.type + ' · ' + money(entry.total)), element('small', entry.reference + ' · ' + entry.payment));
    if (entry.type === 'Sale') row.append(button('Receipt', () => receipt(entry)));
    return row;
  }));
  if (!daily.length) byId('history').append(element('p', 'No transactions on this date.'));
}

function receipt(sale) {
  const panel = byId('receipt');
  panel.replaceChildren(element('h2', 'The Slow Life Co.'), element('p', 'Stall payment receipt · ' + date(sale.time)), element('small', receiptNumber(sale)));
  for (const item of sale.items) {
    panel.append(element('p', item.quantity + ' × ' + item.name + ' · ' + money(item.price * item.quantity)));
  }
  panel.append(element('p', 'Discount ' + money(sale.discount)), element('strong', 'Paid ' + money(sale.total) + ' by ' + sale.payment));
  if (sale.returns.length) panel.append(element('p', 'Refunded ' + money(sale.returns.reduce((sum, refund) => sum + refund.total, 0))));
  panel.append(element('p', 'Payment receipt only. Tax invoice is issued separately if applicable.'));
  if (sale.items.some(item => sale.returns.flatMap(refund => refund.items).filter(line => line.sku === item.sku).reduce((sum, line) => sum + line.quantity, 0) < item.quantity)) {
    const action = button('Record a return', () => startReturn(sale));
    action.className = 'no-print';
    panel.append(action);
  }
  byId('receipt-dialog').showModal();
}

function startReturn(sale) {
  returnSaleId = sale.id;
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
  renderCheckout();
  renderStock();
  renderSales();
}
async function update(change) {
  await transaction(change);
  updates.postMessage('changed');
  await refresh();
}
updates.onmessage = () => run(refresh);

document.querySelectorAll('nav button').forEach(tab => {
  tab.addEventListener('click', () => {
    document.querySelectorAll('nav button').forEach(item => {
      item.setAttribute('aria-pressed', String(item === tab));
      byId(item.dataset.view).hidden = item !== tab;
    });
  });
});
byId('search').addEventListener('input', renderCheckout);
byId('search').addEventListener('keydown', event => {
  if (event.key !== 'Enter' || event.isComposing || event.repeat) return;
  if (productForBarcode(state.products, event.currentTarget.value)) addScannedBarcode(event.currentTarget.value);
});
byId('scan-barcode').addEventListener('click', createScanner(byId('scanner-dialog'), addScannedBarcode));
bill.elements.discount.addEventListener('input', renderCheckout);
bill.elements.payment.addEventListener('change', () => {
  byId('confirm-payment').hidden = bill.elements.payment.value === 'Cash';
  bill.elements.confirmed.checked = false;
});
bill.addEventListener('submit', event => {
  event.preventDefault();
  if (bill.dataset.saving) return;
  bill.dataset.saving = 'true';
  run(async () => {
    try {
      const key = identity();
      const payment = bill.elements.payment.value;
      const discount = paise(bill.elements.discount.value);
      const confirmed = bill.elements.confirmed.checked;
      await update(data => addSale(data, cart, discount, payment, confirmed, key));
      cart.clear();
      bill.reset();
      byId('confirm-payment').hidden = true;
      renderCheckout();
      receipt(state.sales.find(sale => sale.id === key.id));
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
  if (form.dataset.saving) return;
  form.dataset.saving = 'true';
  run(async () => {
    try {
      const quantities = new Map(Array.from(form.querySelectorAll('[data-sku]'), input => [input.dataset.sku, Number(input.value)]));
      await update(data => addReturn(data, returnSaleId, quantities, form.elements.restock.checked, identity()));
      byId('return-dialog').close();
      byId('notice').textContent = 'Refund recorded.';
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
byId('report-date').addEventListener('change', renderSales);
byId('export').addEventListener('click', () => run(() => {
  const rows = [['Date and time (UTC)', 'Transaction', 'Receipt', 'Type', 'Payment', 'Amount INR']];
  for (const entry of entries()) rows.push([entry.time, entry.id, entry.reference, entry.type, entry.payment, (entry.total / 100).toFixed(2)]);
  const csv = rows.map(row => row.map(value => '"' + String(value).replaceAll('"', '""') + '"').join(',')).join('\r\n');
  const url = URL.createObjectURL(new Blob([csv], { type: 'text/csv' }));
  const link = element('a');
  link.href = url;
  link.download = 'TSLC-sales-' + byId('report-date').value + '.csv';
  link.click();
  setTimeout(() => URL.revokeObjectURL(url), 5000);
}));
const network = () => { byId('network').textContent = navigator.onLine ? 'Online' : 'Offline'; };
window.addEventListener('online', network);
window.addEventListener('offline', network);
network();
if ('serviceWorker' in navigator) {
  navigator.serviceWorker.register('./sw.js').catch(() => { byId('network').textContent = 'Offline cache unavailable'; });
}
await run(refresh);
