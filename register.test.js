import assert from 'node:assert/strict';
import test from 'node:test';
import { addSale, addReturn, customerDetails, paise, productForBarcode } from './register.js';

const product = (sku, price) => ({ sku, name: sku, price, stock: 4 });
const identity = id => ({ id, time: '2026-12-18T06:00:00Z' });

test('cash sale and split refunds conserve discounted revenue and stock', () => {
  const state = { products: [product('tea', 10001), product('oil', 9999)], sales: [] };
  addSale(state, new Map([['tea', 3], ['oil', 1]]), 101, 'Cash', false, identity('sale'));
  const [sale] = state.sales;
  assert.equal(sale.items.reduce((sum, item) => sum + item.net, 0), sale.total);
  assert.deepEqual(state.products.map(p => p.stock), [1, 3]);
  addReturn(state, 'sale', new Map([['tea', 1]]), false, identity('first'));
  addReturn(state, 'sale', new Map([['tea', 2], ['oil', 1]]), true, identity('second'));
  assert.equal(sale.returns.reduce((sum, refund) => sum + refund.total, 0), sale.total);
  assert.deepEqual(state.products.map(p => p.stock), [3, 4]);
  assert.throws(() => addReturn(state, 'sale', new Map([['tea', 1]]), true, identity('extra')), /quantity/);
});

test('unconfirmed payment and overselling leave stock untouched', () => {
  const state = { products: [product('tea', 10000)], sales: [] };
  assert.throws(() => addSale(state, new Map([['tea', 1]]), 0, 'UPI', false, identity('upi')), /Confirm/);
  assert.throws(() => addSale(state, new Map([['tea', 5]]), 0, 'Cash', false, identity('oversell')), /stock/);
  assert.equal(state.products[0].stock, 4);
  assert.equal(state.sales.length, 0);
});

test('money parses precisely and rejects unsupported precision', () => {
  assert.equal(paise('0.29'), 29);
  assert.equal(paise('12.5'), 1250);
  assert.throws(() => paise('0.001'));
});

test('barcode matching preserves leading zeroes and supports UPC-A decoder normalization', () => {
  const tea = { barcode: '036000291452', sku: 'tea' };
  const oil = { barcode: '0036000291452', sku: 'oil' };
  assert.equal(productForBarcode([tea, oil], '0036000291452'), oil);
  assert.equal(productForBarcode([tea], '0036000291452'), tea);
  assert.equal(productForBarcode([oil], '036000291452'), oil);
  assert.equal(productForBarcode([tea], '36000291452'), undefined);
  assert.equal(productForBarcode([{ barcode: '' }], ''), undefined);
});

test('a product sold from another Zoho location carries that location and never touches stall stock', () => {
  const stall = { sku: 'tea', name: 'Tea', price: 500, stock: 2, zoho: '11' };
  const elsewhere = { sku: 'oil', name: 'Oil', price: 1000, stock: 7, zoho: '12', location: '901', locationName: 'Head Office' };
  const products = [stall];
  const state = { products: [...products, { ...elsewhere }], sales: [] };
  addSale(state, new Map([['tea', 1], ['oil', 3]]), 0, 'Cash', false, identity('mixed'));
  const [sale] = state.sales;
  assert.deepEqual(sale.items.map(item => [item.sku, item.location ?? null, item.locationName ?? null]),
    [['tea', null, null], ['oil', '901', 'Head Office']]);
  assert.equal(stall.stock, 1);
  assert.equal(elsewhere.stock, 7); // the caller passes a copy, so its own record is untouched
  // Asking for more than that location has is refused.
  const again = { products: [{ ...elsewhere }], sales: [] };
  assert.throws(() => addSale(again, new Map([['oil', 8]]), 0, 'Cash', false, identity('too-many')), /stock/);
});

test('restocking a refund of goods from another location leaves stall stock alone', () => {
  const tea = { sku: 'tea', name: 'Tea', price: 500, stock: 2, zoho: '11' };
  const state = { products: [tea, { sku: 'oil', name: 'Oil', price: 1000, stock: 5, zoho: '12', location: '901', locationName: 'Head Office' }], sales: [] };
  addSale(state, new Map([['tea', 1], ['oil', 2]]), 0, 'Cash', false, identity('sale'));
  state.products = [tea]; // the device only keeps stall stock
  addReturn(state, 'sale', new Map([['tea', 1], ['oil', 2]]), true, identity('refund'));
  assert.equal(tea.stock, 2);
  assert.equal(state.sales[0].returns[0].total, 2500);
});

test('customer details are optional and checked before saving', () => {
  assert.equal(customerDetails({ name: ' ', phone: '', email: '' }), undefined);
  assert.deepEqual(customerDetails({ name: ' Priya  S ', phone: '+91 98765 43210' }), { name: 'Priya S', phone: '+91 98765 43210' });
  assert.deepEqual(customerDetails({ email: 'priya@example.com' }), { email: 'priya@example.com' });
  assert.throws(() => customerDetails({ phone: '12ab' }), /phone/);
  assert.throws(() => customerDetails({ phone: '123' }), /phone/);
  assert.throws(() => customerDetails({ email: 'priya@' }), /email/);
});
