import assert from 'node:assert/strict';
import test from 'node:test';
import { formatModelName, withModelLabels } from '../src/lib/model-display.ts';

test('model labels distinguish providers only for a shared display name', () => {
  const rows = withModelLabels([
    { model: 'gpt-5.4-mini', label: 'OpenAI GPT-5.4 mini' },
    { model: 'openrouter/openai/gpt-5.4-mini', label: 'GPT-5.4 mini' },
    { model: 'openai/gpt-5.4-nano', label: 'GPT-5.4 nano' },
    { model: 'openai/gpt-5.4-nano', labelSuffix: ' · high' },
    { label: 'Automatic' },
  ]);
  assert.deepEqual(rows.map(row => row.label), [
    'OpenAI - GPT-5.4 Mini', 'OpenRouter - GPT-5.4 Mini', 'GPT-5.4 Nano', 'GPT-5.4 Nano · high', 'Automatic',
  ]);
  assert.equal(rows[1].model, 'openrouter/openai/gpt-5.4-mini');

  const grouped = [
    { model: 'openai/gpt-5.4-mini', group: { id: 'openai', label: 'Open AI' } },
    { model: 'openrouter/openai/gpt-5.4-mini', group: { id: 'openrouter', label: 'Router account' } },
    { model: 'azure/gpt-5.4-mini', group: { id: 'favorites', label: 'Favorites' } },
  ];
  assert.deepEqual(withModelLabels(grouped, { omitProviderPrefixInGroup: true }).map(row => row.label), [
    'GPT-5.4 Mini', 'GPT-5.4 Mini', 'Azure OpenAI - GPT-5.4 Mini',
  ]);
  assert.deepEqual(withModelLabels(grouped).map(row => row.label), [
    'OpenAI - GPT-5.4 Mini', 'OpenRouter - GPT-5.4 Mini', 'Azure OpenAI - GPT-5.4 Mini',
  ]);
});

test('custom names are preserved and same-provider collisions show the exact route', () => {
  const name = 'Tenant Approved PII Classifier';
  const model = 'openai/gpt-5.4-mini';
  assert.equal(formatModelName(model, name), name);
  assert.equal(formatModelName('model/basic', 'Basic'), 'Basic');
  const routes = ['openrouter/openai/shared-model', 'openrouter/other/shared-model'];
  assert.deepEqual(withModelLabels(routes.map(model => ({ model, label: name }))).map(row => row.label),
    routes.map(route => `${name} · ${route}`));
});

test('provider aliases and route prefixes produce the same canonical labels', () => {
  const rows = withModelLabels([
    { model: 'openai/gpt-5.4-mini', provider: 'Open AI API' },
    { model: 'open-router/openai/gpt-5.4-mini' },
  ]);
  assert.deepEqual(rows.map(row => row.label), ['OpenAI - GPT-5.4 Mini', 'OpenRouter - GPT-5.4 Mini']);
});
