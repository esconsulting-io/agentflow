export type ViewportLane = 'all' | 'functional' | 'responsive';

export function viewportLane(value = process.env.CI_VIEWPORT_LANE ?? 'all'): ViewportLane {
  if (value !== 'all' && value !== 'functional' && value !== 'responsive') throw Error(`Unknown viewport lane: ${value}`);
  return value;
}

export function viewportTag(width: number) {
  if (!Number.isFinite(width) || width <= 0) throw Error('Viewport width must be positive.');
  return { tag: width < 1280 ? '@responsive-only' : '@functional' };
}

export function viewportValues<T>(values: readonly T[], width: (value: T) => number, lane = viewportLane()): T[] {
  const selected = values.filter(value => {
    const size = width(value);
    if (!Number.isFinite(size) || size <= 0) throw Error('Viewport width must be positive.');
    return lane === 'all' || (lane === 'functional' ? size >= 1280 : size < 1280);
  });
  if (!selected.length) throw Error(`The ${lane} viewport matrix would execute no scenarios. Classify the test explicitly instead.`);
  return selected;
}

export function viewportWidths(values: readonly number[], lane = viewportLane()): number[] {
  return viewportValues(values, width => width, lane);
}

export function responsiveCoverage(lane = viewportLane()): boolean {
  return lane !== 'functional';
}
