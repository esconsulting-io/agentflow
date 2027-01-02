import { expect, test } from 'vitest';
import { checkStreamFrameSize } from '../src/lib/chat-wire/stream-size.js';

test('limits each outstanding SSE frame across chunk boundaries', () => {
 const bytes = new TextEncoder();
 for (const newline of ['\n', '\r', '\r\n']) {
  const check = checkStreamFrameSize(8);
  for (const byte of bytes.encode(('123456' + newline + newline).repeat(100))) check(Uint8Array.of(byte));
  check(bytes.encode('1234'));
  expect(() => check(bytes.encode('56789'))).toThrow(/size limit/);
 }
});
