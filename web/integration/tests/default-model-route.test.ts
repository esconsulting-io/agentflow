import { expect, test } from 'vitest';
import { defaultModelRoute } from '../src/lib/default-model-route.js';

const id = 'openai/gpt-5.4-nano';
const direct = { id, name: 'Nano', reasoningEfforts: [] };
const unavailable = { ...direct, disabledReason: 'No access' };
const alternate = { ...direct, id: 'openrouter/' + id };

test('uses only an enabled route to the identical unavailable default', () => {
  const other = { ...alternate, id: alternate.id + '-preview' };
  expect(defaultModelRoute(id, [unavailable, other, alternate])).toBe(alternate.id);
  expect(defaultModelRoute(id, [direct, alternate])).toBeUndefined();
  expect(defaultModelRoute(id, [unavailable, other])).toBeUndefined();
  expect(defaultModelRoute(id, [unavailable, { ...alternate, disabledReason: 'No access' }])).toBeUndefined();
  expect(defaultModelRoute(id, [alternate])).toBeUndefined();
  expect(defaultModelRoute(undefined, [alternate])).toBeUndefined();
});
