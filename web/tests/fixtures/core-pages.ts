function page(url: URL, rows: readonly unknown[], cursorName: "after" | "cursor") {
  const query = url.searchParams, limit = Number(query.get("limit") ?? 50), after = query.get(cursorName);
  if (Number(query.get("offset") ?? 0) !== 0) {
    return { status: 422 as const, json: { detail: [{ type: "less_than_equal", loc: ["query", "offset"], msg: "Input should be less than or equal to 0" }] } };
  }
  const start = after === null ? 0 : Number(/^after-(\d+)$/.exec(after)?.[1]);
  if (!Number.isInteger(start)) return { status: cursorName === "after" ? 422 as const : 400 as const, json: { detail: "Invalid or mismatched listing cursor." } };
  const end = start + limit;
  return { rows: rows.slice(start, end), facts: { total: rows.length, limit, offset: 0, next_cursor: end < rows.length ? `after-${end}` : null } };
}

export function memoryPage<T>(url: URL, rows: readonly T[]) {
  const result = page(url, rows, "after");
  return "json" in result ? result : { status: 200 as const, json: { memories: result.rows, ...result.facts } };
}

export function evaluationPage(url: URL, key: "runs" | "question_sets", rows: readonly unknown[]) {
  const result = page(url, rows, "cursor");
  return "json" in result ? result
    : { status: 200 as const, json: { [key]: result.rows, ...result.facts, has_more: result.facts.next_cursor !== null } };
}
