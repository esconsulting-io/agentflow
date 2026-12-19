import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { createHash } from 'node:crypto';

test('local fonts preserve every original family, weight, subset and exact font byte', () => {
  const manifest = JSON.parse(readFileSync(new URL('../docs/ci/font-assets.json', import.meta.url), 'utf8'));
  const original = readFileSync(new URL('../' + manifest.sourceStylesheetFile, import.meta.url), 'utf8');
  const digest = (value: string | Buffer) => createHash('sha256').update(value).digest('hex');
  assert.equal(digest(original), manifest.sourceStylesheetSha256);
  let expected = original;
  const urls = new Set([...original.matchAll(/url\((https:\/\/[^)]+)\)/g)].map(match => match[1]));
  assert.equal(urls.size, manifest.files.length);
  for (const entry of manifest.files) {
    assert.ok(urls.delete(entry.source));
    const bytes = readFileSync(new URL('../' + entry.file, import.meta.url));
    assert.equal(bytes.subarray(0, 4).toString(), 'wOF2');
    assert.equal(bytes.length, entry.bytes); assert.equal(digest(bytes), entry.sha256);
    expected = expected.replaceAll(entry.source, '/fonts/' + entry.file.split('/').at(-1));
  }
  assert.equal(urls.size, 0);
  assert.equal(readFileSync(new URL('../public/fonts/fonts.css', import.meta.url), 'utf8'), expected.replace(/\/\*[\s\S]*?\*\/\s*/g, ''));
  const faces = new Set([...original.matchAll(/font-family: '([^']+)';\s*font-style: normal;\s*font-weight: (\d+)/g)].map(match => `${match[1]}:${match[2]}`));
  assert.deepEqual([...faces].sort(), ['Inter:400', 'Inter:500', 'Inter:600', 'Space Grotesk:500']);
  for (const family of ['inter', 'spacegrotesk']) assert.match(readFileSync(new URL(`../public/fonts/${family}-OFL.txt`, import.meta.url), 'utf8'), /SIL OPEN FONT LICENSE/);
  const index = readFileSync(new URL('../index.html', import.meta.url), 'utf8');
  assert.match(index, /href="\/fonts\/fonts.css"/);
  assert.doesNotMatch(index, /fonts\.(?:googleapis|gstatic)\.com/);
});
