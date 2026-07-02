export async function loadUserModule(moduleUrl: string): Promise<Record<string, unknown>> {
  const imported = await import(moduleUrl);
  return imported as Record<string, unknown>;
}