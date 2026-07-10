import { clsx, type ClassValue } from "clsx"
import { twMerge } from "tailwind-merge"

export function cn(...inputs: ClassValue[]) {
  return twMerge(clsx(inputs))
}

const ENTITY_ID_PATTERN = /^[a-zA-Z0-9_-]{1,64}$/;

/** Normalize a display name into a worker-valid entity id. */
export function slugifyEntityId(raw: string, fallbackPrefix = "dataset"): string {
  const slug = raw
    .trim()
    .toLowerCase()
    .replace(/[^a-z0-9_-]+/g, "_")
    .replace(/_+/g, "_")
    .replace(/^_|_$/g, "")
    .slice(0, 64);

  if (slug && ENTITY_ID_PATTERN.test(slug)) {
    return slug;
  }

  const suffix = crypto.randomUUID().replace(/-/g, "").slice(0, 8);
  return `${fallbackPrefix}_${suffix}`.slice(0, 64);
}
