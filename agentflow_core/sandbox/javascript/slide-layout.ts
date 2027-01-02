// OPF boxes use fractions of the page. Move the original shapes without changing drawing order.
function arrange(items, axis, anchor) {
  const size = axis === "x" ? "width" : "height";
  if (
    !Array.isArray(items) ||
    !items.length ||
    items.some((item) => !Number.isFinite(item[axis]) || !Number.isFinite(item[size]) || item[size] < 0)
  ) {
    throw new TypeError(`Expected shapes with numeric ${axis} and ${size}`);
  }
  const sorted = [...items].sort((a, b) => a[axis] - b[axis]);
  const start = sorted[0][axis];
  const end = sorted.reduce((max, item) => Math.max(max, item[axis] + item[size]), start);
  if (anchor !== undefined) {
    for (const item of sorted) item[axis] = start + anchor * (end - start - item[size]);
  } else if (sorted.length > 2) {
    const available = sorted.at(-1)[axis] - start;
    const gap =
      (available - sorted.slice(0, -1).reduce((sum, item) => sum + item[size], 0)) / (sorted.length - 1);
    if (gap < -1e-10) throw new RangeError("Not enough space between the outer shapes");
    for (let i = 1; i < sorted.length - 1; i++) {
      const previous = sorted[i - 1];
      sorted[i][axis] = previous[axis] + previous[size] + gap;
    }
  }
  return items;
}

export const slideLayout = {
  align(items, edge) {
    const edges = ["left", "center", "right", "top", "middle", "bottom"];
    const index = edges.indexOf(edge);
    if (index < 0) throw new RangeError("Choose " + edges.join(", "));
    return arrange(items, index < 3 ? "x" : "y", (index % 3) / 2);
  },
  distribute(items, direction) {
    if (direction !== "horizontal" && direction !== "vertical")
      throw new RangeError("Choose horizontal or vertical");
    return arrange(items, direction === "horizontal" ? "x" : "y", undefined);
  },
};
