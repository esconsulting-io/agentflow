export function checkStreamFrameSize(limit = 10 * 1024 * 1024) {
 let size = 0;
 let previousCR = false;
 let lineEnded = false;
 return (chunk: Uint8Array) => {
  for (const byte of chunk) {
   if (previousCR && byte === 10) { previousCR = false; continue; }
   previousCR = byte === 13;
   const newline = previousCR || byte === 10;
   if (newline && lineEnded) { size = 0; lineEnded = false; continue; }
   lineEnded = newline;
   if (++size > limit) throw new Error('Conversation stream event exceeded the size limit.');
  }
 };
}
