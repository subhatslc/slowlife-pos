import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';
import vm from 'node:vm';
import { createScanner } from './scanner.js';

function eanPixels() {
  // EAN-13 5901234123457, with quiet zones and 4 pixels per module.
  const modules = [
    '000000000000', '101',
    '0001011', '0100111', '0110011', '0010011', '0111101', '0011101',
    '01010',
    '1100110', '1101100', '1000010', '1011100', '1001110', '1000100',
    '101', '000000000000',
  ].join('');
  const width = modules.length * 4;
  const height = 80;
  const data = new Uint8ClampedArray(width * height * 4);
  data.fill(255);
  for (let y = 0; y < height; y++) for (let x = 0; x < width; x++) {
    if (modules[Math.floor(x / 4)] === '1') data.fill(0, (y * width + x) * 4, (y * width + x) * 4 + 3);
  }
  return { width, height, data };
}

test('software decoder ignores a blank frame, reads EAN-13 and stops the camera after each scan', async t => {
  const runtime = vm.createContext({ TextEncoder, TextDecoder, BigInt });
  vm.runInContext('globalThis.window = globalThis; globalThis.self = globalThis;', runtime);
  vm.runInContext(readFileSync(new URL('./node_modules/@zxing/library/umd/index.min.js', import.meta.url), 'utf8'), runtime);
  const frame = eanPixels();
  let frames = 0;
  let stopped = 0;
  const video = { readyState: 2, videoWidth: frame.width, videoHeight: frame.height, play: async () => {} };
  const status = {};
  const dialog = new EventTarget();
  dialog.open = false;
  dialog.showModal = () => { dialog.open = true; };
  dialog.close = () => { dialog.open = false; dialog.dispatchEvent(new Event('close')); };
  dialog.querySelector = selector => ({ video, '[role=status]': status, button: new EventTarget() })[selector];
  const globals = {
    ZXing: runtime.ZXing,
    window: Object.assign(new EventTarget(), { isSecureContext: true }),
    document: Object.assign(new EventTarget(), { createElement: () => ({
      getContext: () => ({
        drawImage() {},
        getImageData: () => ({ data: frames++ === 0 ? new Uint8ClampedArray(frame.data.length).fill(255) : frame.data }),
      }),
    }) }),
    navigator: { mediaDevices: { getUserMedia: async () => ({ getTracks: () => [{ stop: () => { stopped++; } }] }) } },
  };
  for (const [key, value] of Object.entries(globals)) {
    const previous = Object.getOwnPropertyDescriptor(globalThis, key);
    Object.defineProperty(globalThis, key, { value, configurable: true });
    t.after(() => { if (previous) Object.defineProperty(globalThis, key, previous); else delete globalThis[key]; });
  }
  let complete;
  const scan = createScanner(dialog, barcode => complete(barcode));
  for (let expectedStops = 1; expectedStops <= 2; expectedStops++) {
    const result = new Promise(resolve => { complete = resolve; });
    await scan();
    let timeout;
    try {
      const scanned = await Promise.race([result, new Promise((_, reject) => {
        timeout = setTimeout(() => reject(new Error(status.textContent)), 1000);
      })]);
      assert.equal(scanned, '5901234123457');
    } finally {
      clearTimeout(timeout);
      if (dialog.open) dialog.dispatchEvent(new Event('cancel'));
    }
    assert.equal(stopped, expectedStops);
    assert.equal(dialog.open, false);
    assert.equal(video.srcObject, null);
  }
});
