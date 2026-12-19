import assert from 'node:assert/strict';
import { test } from 'node:test';
import { formatCompactRelativeTime } from '../src/lib/relative-time.ts';

test('formats relative times with at most two nonzero compact units', () => {
  const now = 30 * 86_400_000;
  assert.equal(formatCompactRelativeTime(now - 5 * 60_000, now), '5m ago');
  assert.equal(formatCompactRelativeTime(now - (86_400_000 + 6 * 3_600_000), now), '1d 6h ago');
  assert.equal(formatCompactRelativeTime(now - (13 * 86_400_000 + 10 * 3_600_000), now), '13d 10h ago');
  assert.equal(formatCompactRelativeTime(now - 90 * 60_000, now), '1h 30m ago');
});

test('formats future values and timestamps under one second', () => {
  assert.equal(formatCompactRelativeTime(180_000, 90_000), 'in 1m 30s');
  assert.equal(formatCompactRelativeTime(90_999, 90_000), 'Just now');
});

test('returns an em dash for non-finite timestamps or reference times', () => {
  assert.equal(formatCompactRelativeTime(Number.NaN, 0), '—');
  assert.equal(formatCompactRelativeTime(Number.POSITIVE_INFINITY, 0), '—');
  assert.equal(formatCompactRelativeTime(0, Number.NaN), '—');
});
