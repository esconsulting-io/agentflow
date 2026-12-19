export const ARTIFACT_AUTO_OPEN_VALUES = [
  "never",
  "on_start",
  "on_progress",
  "on_output",
  "on_complete",
] as const;

export type ArtifactAutoOpen = (typeof ARTIFACT_AUTO_OPEN_VALUES)[number];
