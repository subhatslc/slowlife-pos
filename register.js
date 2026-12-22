export function paise(input) {
  const value = String(input).trim();
  if (!/^\d{1,7}(\.\d{1,2})?$/.test(value)) throw new Error('Enter a valid rupee amount with up to two decimal places.');
  const [rupees, fraction = ''] = value.split('.');
  return Number(rupees) * 100 + Number(fraction.padEnd(2, '0'));
}

/** Optional customer details for a sale; undefined when nothing was entered. */
export function customerDetails({ name = '', phone = '', email = '' }) {
  const clean = value => value.replace(/\s+/g, ' ').trim();
  const customer = { name: clean(name), phone: clean(phone), email: clean(email) };
  if (customer.phone && (!/^\+?[\d\s().-]+$/.test(customer.phone) || !/^\d{7,15}$/.test(customer.phone.replace(/\D/g, '')))) {
    throw new Error('Check the customer phone number, or leave it empty.');
  }
  if (customer.email && !/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(customer.email)) throw new Error('Check the customer email, or leave it empty.');
  const entered = Object.fromEntries(Object.entries(customer).filter(([, value]) => value));
  return Object.keys(entered).length ? entered : undefined;
}

export function addSale(state, cart, discount, payment, confirmed, identity) {
  if (!cart.size) throw new Error('Add a product to the sale.');
  if (payment !== 'Cash' && !confirmed) throw new Error('Confirm the payment first.');
  const items = Array.from(cart, ([sku, quantity]) => {
    const product = state.products.find(item => item.sku === sku);
    if (!Number.isSafeInteger(quantity) || quantity < 1 || !product || product.stock < quantity) {
      throw new Error('Available stock has changed. Review the cart.');
    }
    const line = { sku, quantity, price: product.price, name: product.name, zoho: product.zoho };
    // A product sold from another Zoho location (not the stall) carries that location to the invoice.
    if (product.location) Object.assign(line, { location: product.location, locationName: product.locationName });
    return line;
  });
  const subtotal = items.reduce((sum, item) => sum + item.price * item.quantity, 0);
  if (discount > subtotal) throw new Error('Discount cannot exceed the subtotal.');
  // Round the cumulative share so all line discounts sum exactly to the bill discount.
  let running = 0;
  let allocated = 0;
  for (const item of items) {
    running += item.price * item.quantity;
    const cumulative = subtotal ? Number((BigInt(discount) * BigInt(running) + BigInt(Math.floor(subtotal / 2))) / BigInt(subtotal)) : 0;
    item.net = item.price * item.quantity - (cumulative - allocated);
    allocated = cumulative;
    state.products.find(product => product.sku === item.sku).stock -= item.quantity;
  }
  state.sales.unshift({ ...identity, items, discount, subtotal, total: subtotal - discount, payment, returns: [], sync: 'local' });
}

export function addReturn(state, saleId, quantities, restock, identity) {
  const sale = state.sales.find(item => item.id === saleId);
  if (!sale) throw new Error('The original sale is unavailable.');
  const items = sale.items.flatMap(item => {
    const quantity = quantities.get(item.sku) ?? 0;
    const previous = sale.returns.flatMap(refund => refund.items).filter(line => line.sku === item.sku);
    const returned = previous.reduce((sum, line) => sum + line.quantity, 0);
    if (!Number.isSafeInteger(quantity) || quantity < 0 || quantity + returned > item.quantity) {
      throw new Error('Return quantity exceeds the remaining units.');
    }
    if (!quantity) return [];
    const amount = Math.floor(item.net * (returned + quantity) / item.quantity) - previous.reduce((sum, line) => sum + line.amount, 0);
    return [{ sku: item.sku, name: item.name, quantity, amount }];
  });
  if (!items.length) throw new Error('Enter at least one return quantity.');
  if (restock) {
    for (const item of items) {
      // Only stall stock is kept on the device; goods sold from another location go back there in Zoho.
      const line = sale.items.find(entry => entry.sku === item.sku);
      const product = state.products.find(entry => entry.sku === item.sku);
      if (product && !line.location) product.stock += item.quantity;
    }
  }
  sale.returns.push({ ...identity, items, restock, total: items.reduce((sum, item) => sum + item.amount, 0), sync: 'local' });
}

export function productForBarcode(products, input) {
  const barcode = input.trim();
  if (!barcode) return undefined;
  const exact = products.find(item => item.barcode === barcode);
  if (exact) return exact;
  // A decoder can report a UPC-A as the equivalent EAN-13 with a leading zero.
  if (/^\d{12}$/.test(barcode)) return products.find(item => item.barcode === '0' + barcode);
  if (/^0\d{12}$/.test(barcode)) return products.find(item => item.barcode === barcode.slice(1));
  return undefined;
}
