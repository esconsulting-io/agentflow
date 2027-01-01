import { z } from 'zod';
import type { CanvasEmbed } from '@es-agentflow/acorn-ui-elements';

export const deck = z.object({
  title: z.string().min(1),
  document: z.looseObject({
    slides: z.array(z.looseObject({ id: z.string(), notes: z.string().optional() })).min(1),
  }),
  snapshots: z.record(z.string(), z.unknown()).nullish(),
});
export type Deck = z.infer<typeof deck>;
export type ResolveFigure = (ref: string, signal: AbortSignal) => Promise<CanvasEmbed>;
