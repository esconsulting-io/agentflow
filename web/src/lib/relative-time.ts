const units = [
  { size: 86_400_000, suffix: 'd' },
  { size: 3_600_000, suffix: 'h' },
  { size: 60_000, suffix: 'm' },
  { size: 1_000, suffix: 's' },
] as const;

export function formatCompactRelativeTime(timestamp: number, now = Date.now()): string {
  const difference = timestamp - now;
  if (!Number.isFinite(difference)) return '—';

  const age = Math.abs(difference);
  if (age < 1_000) return 'Just now';

  let remainder = Math.floor(age / 1_000) * 1_000;
  const parts: string[] = [];
  for (const unit of units) {
    const amount = Math.floor(remainder / unit.size);
    if (amount > 0) {
      parts.push(`${amount}${unit.suffix}`);
      remainder -= amount * unit.size;
      if (parts.length === 2) break;
    }
  }

  const relative = parts.join(' ');
  return difference > 0 ? `in ${relative}` : `${relative} ago`;
}
