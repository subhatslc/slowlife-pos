let libraryRequest;

function loadDecoder() {
  if (globalThis.ZXing) return Promise.resolve(globalThis.ZXing);
  libraryRequest ??= new Promise((resolve, reject) => {
    const script = document.createElement('script');
    script.src = new URL('./node_modules/@zxing/library/umd/index.min.js', import.meta.url).href;
    script.onload = () => globalThis.ZXing ? resolve(globalThis.ZXing) : reject(new Error('Barcode decoder unavailable.'));
    script.onerror = () => reject(new Error('Barcode decoder unavailable. Install the project dependencies, or enter the barcode manually.'));
    document.head.append(script);
  }).catch(error => {
    libraryRequest = undefined;
    throw error;
  });
  return libraryRequest;
}

async function frameDecoder() {
  const formats = ['ean_13', 'ean_8', 'upc_a', 'upc_e', 'code_128', 'code_39'];
  if (typeof globalThis.BarcodeDetector === 'function') {
    try {
      const supported = await BarcodeDetector.getSupportedFormats();
      if (formats.every(format => supported.includes(format))) {
        const detector = new BarcodeDetector({ formats });
        return async video => (await detector.detect(video))[0]?.rawValue;
      }
    } catch {
      // Fall through to the software decoder when native detection is unavailable.
    }
  }
  const ZXing = await loadDecoder();
  const canvas = document.createElement('canvas');
  const context = canvas.getContext('2d', { willReadFrequently: true });
  if (!context) throw new Error('Barcode scanning is unavailable in this browser.');
  const reader = new ZXing.MultiFormatReader();
  reader.setHints(new Map([[ZXing.DecodeHintType.POSSIBLE_FORMATS, formats.map(format => ZXing.BarcodeFormat[format.toUpperCase()])]]));
  return video => {
    const scale = Math.min(1, 960 / Math.max(video.videoWidth, video.videoHeight));
    const width = Math.max(1, Math.round(video.videoWidth * scale));
    const height = Math.max(1, Math.round(video.videoHeight * scale));
    if (canvas.width !== width || canvas.height !== height) {
      canvas.width = width;
      canvas.height = height;
    }
    context.drawImage(video, 0, 0, width, height);
    const rgba = context.getImageData(0, 0, width, height).data;
    const gray = new Uint8ClampedArray(width * height);
    for (let index = 0; index < gray.length; index++) {
      gray[index] = (rgba[index * 4] + 2 * rgba[index * 4 + 1] + rgba[index * 4 + 2]) >> 2;
    }
    const source = new ZXing.RGBLuminanceSource(gray, width, height);
    try {
      return reader.decodeWithState(new ZXing.BinaryBitmap(new ZXing.HybridBinarizer(source))).getText();
    } catch (error) {
      if (!(error instanceof ZXing.NotFoundException)) throw error;
    }
  };
}

function cameraError(error) {
  switch (error.name) {
    case 'NotAllowedError': return 'Camera access was denied. Allow it in your browser, or enter the barcode manually.';
    case 'NotFoundError': return 'No camera was found. You can enter the barcode manually.';
    case 'NotReadableError': return 'The camera is unavailable. Close other apps using it, or enter the barcode manually.';
    default: return error.message || 'Could not start the camera. You can enter the barcode manually.';
  }
}

// Options for other kinds of scanning: a hint, and a function that prepares the frame decoder.
export function createScanner(dialog, onBarcode, { hint = 'Hold one product barcode in view.', prepare = frameDecoder } = {}) {
  const video = dialog.querySelector('video');
  const status = dialog.querySelector('[role=status]');
  let current;
  function stop() {
    if (!current) return;
    clearTimeout(current.timer);
    current.stream?.getTracks().forEach(track => track.stop());
    current = undefined;
    video.srcObject = null;
  }
  function close() {
    stop();
    if (dialog.open) dialog.close();
  }
  dialog.addEventListener('close', () => { if (!dialog.open) stop(); });
  dialog.addEventListener('cancel', stop);
  window.addEventListener('pagehide', close);
  document.addEventListener('visibilitychange', () => { if (document.hidden) close(); });
  dialog.querySelector('button').addEventListener('click', close);

  return async function scan() {
    if (dialog.open) return;
    const session = {};
    current = session;
    video.hidden = true;
    status.textContent = 'Starting camera…';
    dialog.showModal();
    try {
      if (!window.isSecureContext || !navigator.mediaDevices?.getUserMedia) {
        throw new Error('Open the POS over HTTPS to use your phone camera. You can enter the barcode manually here.');
      }
      const decode = await prepare();
      if (current !== session) return;
      const stream = await navigator.mediaDevices.getUserMedia({ audio: false, video: { facingMode: { ideal: 'environment' }, width: { ideal: 1280 }, height: { ideal: 720 } } });
      if (current !== session) {
        stream.getTracks().forEach(track => track.stop());
        return;
      }
      session.stream = stream;
      video.srcObject = stream;
      video.hidden = false;
      await video.play();
      if (current !== session) return;
      status.textContent = hint;
      const tick = async () => {
        if (current !== session) return;
        try {
          const barcode = video.readyState >= 2 ? await decode(video, () => current === session) : undefined;
          if (current !== session) return;
          if (barcode) {
            close();
            onBarcode(barcode);
          } else {
            session.timer = setTimeout(tick, 160);
          }
        } catch (error) {
          if (current !== session) return;
          stop();
          video.hidden = true;
          status.textContent = cameraError(error);
        }
      };
      await tick();
    } catch (error) {
      if (current !== session) return;
      stop();
      video.hidden = true;
      status.textContent = cameraError(error);
    }
  };
}
