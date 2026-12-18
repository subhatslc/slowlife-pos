import assert from 'node:assert/strict';
import test from 'node:test';
import { addSale, addReturn, paise, productForBarcode } from './register.js';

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
