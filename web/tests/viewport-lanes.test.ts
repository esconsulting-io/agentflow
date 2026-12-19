import test from 'node:test';
import assert from 'node:assert/strict';
import { responsiveCoverage, viewportLane, viewportTag, viewportValues, viewportWidths } from './browser/viewport-lanes.ts';

test('functional and responsive lanes partition actual viewport dimensions without losing one', () => {
  const widths = [1600, 1440, 1280, 1024, 390, 320];
  assert.deepEqual(viewportWidths(widths, 'functional'), [1600, 1440, 1280]);
  assert.deepEqual(viewportWidths(widths, 'responsive'), [1024, 390, 320]);
  assert.deepEqual(viewportWidths(widths, 'all'), widths);
  assert.deepEqual(new Set([...viewportWidths(widths, 'functional'), ...viewportWidths(widths, 'responsive')]), new Set(widths));
});

test('described viewport scenarios retain their original data', () => {
  const wide = { width: 1600, label: 'wide' }, narrow = { width: 390, label: 'narrow' };
  assert.deepEqual(viewportValues([wide, narrow], value => value.width, 'functional'), [wide]);
  assert.deepEqual(viewportValues([wide, narrow], value => value.width, 'responsive'), [narrow]);
});

test('empty matrices, invalid widths and invalid lane settings fail instead of passing zero scenarios', () => {
  assert.throws(() => viewportWidths([390], 'functional'), /no scenarios/);
  assert.throws(() => viewportWidths([1440], 'responsive'), /no scenarios/);
  assert.throws(() => viewportTag(NaN), /positive/);
  assert.throws(() => viewportWidths([-1], 'all'), /positive/);
  assert.throws(() => viewportLane('misspelled'), /Unknown/);
});

test('viewport-specific declarations have explicit lane ownership', () => {
  assert.deepEqual(viewportTag(390), { tag: '@responsive-only' });
  assert.deepEqual(viewportTag(1440), { tag: '@functional' });
  assert.equal(responsiveCoverage('functional'), false);
  assert.equal(responsiveCoverage('responsive'), true);
  assert.equal(responsiveCoverage('all'), true);
});

test('a missing real browser case makes viewport coverage fail', async () => {
  const { assertViewportCoverage } = await import('../scripts/ci/viewport-coverage.mjs');
  assert.deepEqual(assertViewportCoverage(['desktop', 'phone', 'matrix'], ['desktop', 'matrix'], ['phone', 'matrix']),
    { all: 3, functional: 2, responsive: 2, shared: 1, missing: 0 });
  assert.throws(() => assertViewportCoverage(['desktop', 'phone'], ['desktop'], []), /lost 1/);
  assert.throws(() => assertViewportCoverage(['desktop'], ['desktop'], ['invented']), /invented 1/);
});
