// Finds a product from the words read on its label.
const IGNORED = new Set(['the', 'and', 'with', 'for', 'of', 'tslc', 'slow', 'life', 'co']);
const SIZE = /(\d+(?:\.\d+)?)\s*(ml|kg|gm|g|l)\b/gi;

function sizes(text) {
  return Array.from(text.matchAll(SIZE), ([, amount, unit]) => Number(amount) + unit.toLowerCase().replace('gm', 'g'));
}

function words(text) {
  const plain = text.replace(SIZE, ' ').normalize('NFKD').replace(/[\u0300-\u036f]/g, '').toLowerCase();
  return (plain.match(/[a-z]{2,}/g) ?? []).filter(word => !IGNORED.has(word));
}

// Labels may split a word that the catalogue joins: "Lemon Grass", "Horse Tail".
function withPairs(list) {
  return [...new Set([...list, ...list.slice(1).map((word, index) => list[index] + word)])];
}

function distance(a, b, limit) {
  if (Math.abs(a.length - b.length) > limit) return limit + 1;
  let row = Array.from({ length: b.length + 1 }, (_, index) => index);
  for (let i = 1; i <= a.length; i++) {
    const next = [i];
    for (let j = 1; j <= b.length; j++) {
      next[j] = Math.min(row[j] + 1, next[j - 1] + 1, row[j - 1] + (a[i - 1] === b[j - 1] ? 0 : 1));
    }
    row = next;
  }
  return row[b.length];
}

// Cameras misread letters, so long words may differ a little. Short ones (Rose) must be exact.
function reads(seen, word) {
  const allowed = word.length >= 8 ? 2 : word.length >= 5 ? 1 : 0;
  return seen.some(item => item === word || (word.length >= 6 && item.includes(word)) || (allowed && distance(item, word, allowed) <= allowed));
}

/** Products whose name fits the text, best first. Rare words (Eucalyptus) count more than common ones (Oil). */
export function matchLabel(text, products) {
  const seen = withPairs(words(text));
  if (!seen.length) return [];
  const seenSizes = sizes(text);
  const named = products.map(product => ({ product, name: [...new Set(words(product.name))], sizes: sizes(product.name) }));
  const count = new Map();
  for (const { name } of named) for (const word of name) count.set(word, (count.get(word) ?? 0) + 1);
  const known = new Map(Array.from(count, ([word, times]) => [word, reads(seen, word) ? Math.log(1 + products.length / times) : 0]));
  const scored = [];
  for (const entry of named) {
    let total = 0;
    let found = 0;
    let telling = false; // at least one word that few products share, not just "Essential Oil"
    for (const word of entry.name) {
      total += Math.log(1 + products.length / count.get(word));
      found += known.get(word);
      telling ||= known.get(word) > 0 && count.get(word) <= Math.max(1, products.length / 4);
    }
    const score = total ? found / total : 0;
    if (telling && score >= 0.5) scored.push({ product: entry.product, score, found, size: entry.sizes.some(size => seenSizes.includes(size)) });
  }
  scored.sort((a, b) => b.score - a.score || Number(b.size) - Number(a.size) || b.found - a.found);
  // Close scores are offered together, but not one that fits only through common words such as "Essential Oil".
  return scored.filter(entry => entry.score >= scored[0].score - 0.1 && entry.found >= scored[0].found * 0.8).slice(0, 3);
}

const MISSING = 'The label reader is not installed. Run npm ci in the POS folder, then reload.';
let reader;

function loadReader() {
  reader ??= (async () => {
    const base = new URL('./node_modules/', import.meta.url).href;
    const { default: Tesseract } = await import(base + 'tesseract.js/dist/tesseract.esm.min.js');
    // Everything is served by the POS itself; no picture leaves the phone.
    const worker = await Tesseract.createWorker('eng', 1, {
      workerPath: base + 'tesseract.js/dist/worker.min.js', workerBlobURL: false,
      corePath: base + 'tesseract.js-core', langPath: base + '@tesseract.js-data/eng/4.0.0_best_int', cacheMethod: 'none',
      errorHandler: () => {},
    });
    return worker;
  })().catch(() => {
    reader = undefined;
    throw new Error(MISSING);
  });
  return reader;
}

// The camera takes these looks in turn. Names run up most of the labels, so the picture is usually turned.
// "part" is how much of the middle of the picture is read; mode 11 finds scattered text, mode 6 a block of it.
// "local" splits light from dark area by area, for labels darker than what is behind them.
const LOOKS = [
  { turn: 90, part: 0.95, mode: '11' },
  { turn: 90, part: 0.65, mode: '6', invert: true },
  { turn: 0, part: 0.95, mode: '11' },
  { turn: 90, part: 0.65, mode: '11' },
  { turn: 90, part: 0.65, mode: '11', local: true },
  { turn: -90, part: 0.95, mode: '11' },
];

/** Text in the middle of a picture or video frame. */
export async function readLabel(source, width, height, { turn = 0, part = 0.95, mode = '11', invert = false, local = false } = {}) {
  const worker = await loadReader();
  const crop = { width: width * part, height: height * part };
  const scale = Math.min(2, 1100 / Math.max(crop.width, crop.height));
  const drawn = { width: Math.round(crop.width * scale), height: Math.round(crop.height * scale) };
  const canvas = document.createElement('canvas');
  canvas.width = turn ? drawn.height : drawn.width;
  canvas.height = turn ? drawn.width : drawn.height;
  const context = canvas.getContext('2d', { willReadFrequently: true });
  context.translate(canvas.width / 2, canvas.height / 2);
  context.rotate(turn * Math.PI / 180);
  context.drawImage(source, (width - crop.width) / 2, (height - crop.height) / 2, crop.width, crop.height,
    -drawn.width / 2, -drawn.height / 2, drawn.width, drawn.height);
  // Black and white with more contrast. Done by hand because Safari has no canvas filters.
  const image = context.getImageData(0, 0, canvas.width, canvas.height);
  for (let index = 0; index < image.data.length; index += 4) {
    const grey = (0.21 * image.data[index] + 0.72 * image.data[index + 1] + 0.07 * image.data[index + 2] - 128) * 1.3 + 128;
    image.data[index] = image.data[index + 1] = image.data[index + 2] = invert ? 255 - grey : grey;
  }
  context.putImageData(image, 0, 0);
  await worker.setParameters({ tessedit_pageseg_mode: mode, thresholding_method: local ? '2' : '0' });
  return (await worker.recognize(canvas)).data.text;
}

/** Collects the matches of each look. A full match counts at once; a partial one must be seen twice. */
export function matchVotes() {
  let looks = [];
  return matches => {
    looks = [...looks, matches].slice(-LOOKS.length);
    const seen = product => looks.filter(look => look.some(match => match.product === product)).length;
    return matches.filter(match => match.score >= 0.9 || seen(match.product) >= 2);
  };
}

/** A decoder for createScanner: keeps reading and offers matches until one is tapped. */
export function labelDecoder(products, showMatches) {
  return async () => {
    await loadReader();
    const vote = matchVotes();
    let frame = 0;
    return async (video, active) => {
      const text = await readLabel(video, video.videoWidth, video.videoHeight, LOOKS[frame++ % LOOKS.length]);
      if (!active()) return;
      const matches = vote(matchLabel(text, products));
      if (matches.length) showMatches(matches.map(match => match.product));
    };
  };
}
