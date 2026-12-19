export const maxDiffLength = 4_000;
export interface DiffPart { text: string; changed: boolean }

export function diffTokens(value: string): string[] {
  return value.match(/\s+|[(),=:{}[\]"]|[^\s(),=:{}[\]"]+/g) ?? [];
}

export function answerDiff(expected: string, candidate: string): DiffPart[] | null {
  if (expected.length > maxDiffLength || candidate.length > maxDiffLength) return null;
  const left = diffTokens(expected), right = diffTokens(candidate);
  const rows = left.length + 1, cols = right.length + 1;
  const table = new Uint16Array(rows * cols);
  for (let i = left.length - 1; i >= 0; i--) {
    for (let j = right.length - 1; j >= 0; j--) {
      table[i * cols + j] = left[i] === right[j] ? table[(i + 1) * cols + j + 1]! + 1
        : Math.max(table[(i + 1) * cols + j]!, table[i * cols + j + 1]!);
    }
  }
  const parts: DiffPart[] = [];
  const push = (text: string, changed: boolean) => {
    const last = parts.at(-1);
    if (last && last.changed === changed) last.text += text;
    else parts.push({ text, changed });
  };
  let i = 0, j = 0;
  while (j < right.length) {
    if (i < left.length && left[i] === right[j]) { push(right[j]!, false); i++; j++; }
    else if (i < left.length && table[(i + 1) * cols + j]! >= table[i * cols + j + 1]!) i++;
    else { push(right[j]!, !/^\s+$/.test(right[j]!)); j++; }
  }
  return parts;
}
