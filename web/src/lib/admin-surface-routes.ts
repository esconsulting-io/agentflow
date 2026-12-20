const adminEntries = new Set([
  "/configuration/agent",
  "/configuration/extensions",
  "/configuration/topics",
  "/lab/analytics",
  "/lab/experiments",
  "/lab/evals",
  "/lab/explorer",
]);

export function isAdminSurfacePath(pathname: string): boolean {
  if (adminEntries.has(pathname)) return true;
  const record = /^\/lab\/(?:experiments|explorer(?:\/c)?)\/([^/]+)\/?$/.exec(pathname)?.[1];
  if (!record) return false;
  try {
    const id = decodeURIComponent(record);
    return id !== "." && id !== ".." && !/[\\/\s\u0000-\u0020\u007f]/.test(id);
  } catch {
    return false;
  }
}
