import { z } from "zod";

const exactId = z
  .string()
  .min(1)
  .max(255)
  .refine((value) => value === value.trim(), "Use an exact source identifier");

const generation = z
  .string()
  .regex(/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/);

export const knowledgeBaseSourceVersionSchema = z
  .object({ document_id: exactId, generation })
  .strict();
