<script setup lang="ts">
import { computed } from "vue";
import { AcornBadge, AcornStack } from "@esconsulting-io/acorn-ui-vue";
import { AcornText } from "../../AcornTypography";
import EvaluationAnswerBlock from "./EvaluationAnswerBlock.vue";
import { readable } from "./evaluation-format";

const props = defineProps<{ messages: readonly { role: string; text: string }[]; roles?: Record<string, string> }>();

type Part = { kind: "text"; text: string } | { kind: "json"; text: string };
interface Verdict { verdict: string; reason: string; turns: { turn: number; verdict: string; reason: string }[] }
interface Message { role: string; sections: { title: string | null; parts: Part[] }[]; verdict: Verdict | null }

function parsed(text: string): unknown {
  const trimmed = text.trim();
  if (!/^[[{]/.test(trimmed)) return undefined;
  try { return JSON.parse(trimmed); } catch { return undefined; }
}
function part(text: string): Part {
  const value = parsed(text);
  return value === undefined ? { kind: "text", text: text.trim() } : { kind: "json", text: JSON.stringify(value, null, 2) };
}
function verdictOf(text: string): Verdict | null {
  const value = parsed(text);
  if (!value || typeof value !== "object" || Array.isArray(value)) return null;
  const record = value as Record<string, unknown>;
  if (typeof record.verdict !== "string" || typeof record.reason !== "string") return null;
  const turns = Array.isArray(record.turns) ? record.turns.flatMap(turn => {
    const item = turn as Record<string, unknown>;
    return typeof item?.verdict === "string" && typeof item.reason === "string"
      ? [{ turn: Number(item.turn) || 0, verdict: item.verdict, reason: item.reason }] : [];
  }) : [];
  return { verdict: record.verdict, reason: record.reason, turns };
}
function sections(text: string) {
  const pieces = text.split(/^##\s+(.+)$/m);
  const result: Message["sections"] = [];
  if (pieces[0]?.trim()) result.push({ title: null, parts: [part(pieces[0])] });
  for (let index = 1; index < pieces.length; index += 2) {
    const body = pieces[index + 1] ?? "";
    result.push({ title: pieces[index]!.trim(), parts: body.trim() ? [part(body)] : [] });
  }
  return result;
}
const items = computed<Message[]>(() => props.messages.map(message => {
  const verdict = verdictOf(message.text);
  return { role: props.roles?.[message.role] ?? readable(message.role), verdict, sections: verdict ? [] : sections(message.text) };
}));
const tone = (verdict: string) => verdict === "pass" ? "success" : verdict === "fail" ? "warning" : "neutral";
</script>
<template>
  <ol class="evaluation-transcript">
    <li v-for="(message, messageIndex) in items" :key="messageIndex">
      <AcornStack gap="sm">
        <AcornText size="sm"><strong>{{ message.role }}</strong></AcornText>
        <template v-if="message.verdict">
          <div class="evaluation-transcript-line">
            <AcornBadge size="sm" :tone="tone(message.verdict.verdict)">{{ readable(message.verdict.verdict) }}</AcornBadge>
          </div>
          <AcornText size="sm"><p class="evaluation-transcript-text">{{ message.verdict.reason }}</p></AcornText>
          <AcornText v-for="turn in message.verdict.turns" :key="turn.turn" size="sm" tone="secondary">
            <p class="evaluation-transcript-text">Turn {{ turn.turn }} · {{ readable(turn.verdict) }} · {{ turn.reason }}</p>
          </AcornText>
        </template>
        <AcornStack v-for="(section, sectionIndex) in message.sections" :key="sectionIndex" gap="xs">
          <AcornText v-if="section.title" size="sm" tone="secondary"><span>{{ section.title }}</span></AcornText>
          <template v-for="(item, partIndex) in section.parts" :key="partIndex">
            <EvaluationAnswerBlock v-if="item.kind === 'json'" :content="item.text" :label="section.title ?? message.role" tone="neutral" />
            <AcornText v-else size="sm"><p class="evaluation-transcript-text">{{ item.text }}</p></AcornText>
          </template>
        </AcornStack>
      </AcornStack>
    </li>
  </ol>
</template>
<style scoped>
.evaluation-transcript { display: grid; gap: var(--acorn-space-lg); margin: 0; padding: 0; list-style: none; }
.evaluation-transcript-line { display: flex; flex-wrap: wrap; align-items: center; gap: var(--acorn-space-sm); }
.evaluation-transcript-text { overflow-wrap: anywhere; white-space: pre-wrap; }
</style>
