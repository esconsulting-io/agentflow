export function positionalArgs(
  args: Record<string, unknown>,
  paramNames: string[],
): unknown[] {
  return paramNames.map((name) => args[name]);
}

export async function callExport(
  target: (...values: unknown[]) => unknown,
  args: Record<string, unknown>,
  paramNames: string[],
): Promise<unknown> {
  const values = positionalArgs(args, paramNames);
  return await target(...values);
}
