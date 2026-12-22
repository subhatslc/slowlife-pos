import assert from 'node:assert/strict';
import { test } from 'node:test';
import { matchLabel, matchVotes } from './label.js';

const products = ['French Lavender Essential Oil - 15mL', 'Indian Lavender Essential Oil - 15mL', 'Rose Essential Oil - 15mL',
  'Rosemary Essential Oil - 15mL', 'Rosemary Hair Spray - 100mL', 'Rosehip Oil - 50mL', 'Rose Toner - 100mL', 'Eucalyptus Essential Oil - 15mL',
  'Lavender Foot Bath Salt- 100g', 'Extra Virgin Coconut Oil - 200mL', 'Cold Pressed Coconut Oil- 200mL', 'Sesame Oil- 200mL', 'Sesame Oil- 50mL',
].map(name => ({ name }));
const found = text => matchLabel(text, products).map(match => match.product.name);

test('label words pick the right product among similar names', () => {
  assert.deepEqual(found('THE SLOW LIFE CO.\nIndian\nLAVENDER\nEssential Oil\n15 ml'), ['Indian Lavender Essential Oil - 15mL']);
  assert.deepEqual(found('ROSE ESSENTIAL OIL'), ['Rose Essential Oil - 15mL']);
  assert.deepEqual(found('Rosemary essential oil'), ['Rosemary Essential Oil - 15mL']);
  assert.deepEqual(found('rosehip oil 50ml'), ['Rosehip Oil - 50mL']);
  assert.deepEqual(found('cold pressed coconut oil'), ['Cold Pressed Coconut Oil- 200mL']);
});
test('small misreadings are forgiven', () => {
  assert.deepEqual(found('Eucalvptus Essentiai Oil'), ['Eucalyptus Essential Oil - 15mL']);
});
test('unclear labels give a choice or nothing, never a guess', () => {
  assert.deepEqual(found('Lavender Essential Oil').sort(), ['French Lavender Essential Oil - 15mL', 'Indian Lavender Essential Oil - 15mL']);
  assert.deepEqual(found('Essential Oil 15ml'), []);
  assert.deepEqual(found('Coconut water'), []);
  assert.deepEqual(found(''), []);
  assert.equal(found('Sesame Oil 50 ml')[0], 'Sesame Oil- 50mL');
});
test('labels that split words match, and a partial match must be seen twice', () => {
  const list = ['Lemongrass Essential Oil', 'Lavender and Horsetail Shampoo', 'Hair Regrowth Oil', 'Green Tea Facewash'].map(name => ({ name }));
  for (const [text, name] of [['Lemon Grass Essential Oil', list[0]], ['Lavender & Horse Tail Shampoo', list[1]], ['Hair Re Growth Oil', list[2]], ['Green Tea Face Wash', list[3]]]) {
    assert.equal(matchLabel(text, list)[0]?.product, name);
  }
  const vote = matchVotes();
  const partial = [{ product: list[0], score: 0.6 }];
  assert.deepEqual(vote(partial), []);
  assert.deepEqual(vote([]), []);
  assert.deepEqual(vote(partial), partial);
  assert.equal(vote([{ product: list[1], score: 1 }]).length, 1);
});
