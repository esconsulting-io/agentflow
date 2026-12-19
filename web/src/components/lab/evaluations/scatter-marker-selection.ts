const markerHitRadius = 12;
export const scatterMarkerSelector = '[data-chart-mark="scatter"][data-chart-row]';

export function scatterMarkerCenter(mark: SVGGraphicsElement) {
  const matrix = mark.getScreenCTM();
  if (!matrix || !mark.hasAttribute("cx") || !mark.hasAttribute("cy")) return null;
  return new DOMPoint(Number(mark.getAttribute("cx")), Number(mark.getAttribute("cy"))).matrixTransform(matrix);
}

function scatterMarkersInPlot(path: EventTarget[]) {
  const svg = path.find((target): target is SVGSVGElement => target instanceof SVGSVGElement);
  return svg ? [...svg.querySelectorAll<SVGGraphicsElement>(scatterMarkerSelector)] : [];
}

function distanceToMarker(event: MouseEvent, center: DOMPoint) {
  return Math.hypot(event.clientX - center.x, event.clientY - center.y);
}

export function updateScatterMarkerCursor(event: PointerEvent) {
  if (!(event.currentTarget instanceof HTMLElement)) return;
  const hovering = event.type === "pointermove" && event.pointerType !== "touch" &&
    scatterMarkersInPlot(event.composedPath()).some(mark => {
      const center = scatterMarkerCenter(mark);
      return center && distanceToMarker(event, center) <= markerHitRadius;
    });
  event.currentTarget.style.cursor = hovering ? "pointer" : "";
}

export function scatterMarkerAtClick(event: MouseEvent, path: EventTarget[], selectedRow: number) {
  const hits = scatterMarkersInPlot(path).flatMap(mark => {
    const center = scatterMarkerCenter(mark);
    if (!center) return [];
    const distance = distanceToMarker(event, center);
    return distance <= markerHitRadius ? [{ mark, row: Number(mark.getAttribute("data-chart-row")), center, distance }] : [];
  });
  const closest = hits.reduce<typeof hits[number] | undefined>((nearest, hit) =>
    !nearest || hit.distance < nearest.distance ? hit : nearest, undefined);
  if (!closest) return undefined;

  const directHit = hits.find(hit => path.includes(hit.mark) &&
    Math.hypot(hit.center.x - closest.center.x, hit.center.y - closest.center.y) < 1);
  const point = (directHit ?? closest).center;
  const coincident = hits.filter(({ center }) => center.x === point.x && center.y === point.y);
  const selected = coincident.findIndex(hit => hit.row === selectedRow);
  return coincident[(selected + 1) % coincident.length]?.row;
}
