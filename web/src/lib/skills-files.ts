export function skillsFilePathError(path: string, files?: Readonly<Record<string, string>>): string {
  const value = path.trim();
  if (!value) return 'Enter a file path.';
  if (value.includes('\\')) return 'Use forward slashes, not backslashes.';
  if (value.startsWith('/')) return 'Path must be relative (no leading slash).';
  if (value.split('/').includes('..')) return 'Path may not contain a “..” segment.';
  if (files && Object.hasOwn(files, value)) return 'A file with this path already exists.';
  return '';
}
export const skillsRemovedFiles = (baseline: Readonly<Record<string, string>>, draft: Readonly<Record<string, string>>) => Object.keys(baseline).filter(path => !Object.hasOwn(draft, path));
