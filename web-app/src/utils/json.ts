export function safeJsonParse<T = any>(value: any): { parsed: T | null; error: Error | null } {
  if (typeof value !== 'string') return { parsed: value as T, error: null };
  try {
    return { parsed: JSON.parse(value) as T, error: null };
  } catch (e: any) {
    return { parsed: null, error: e };
  }
} 