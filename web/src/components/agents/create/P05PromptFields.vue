<script setup lang="ts">
import { AcornFormField, AcornInput, AcornSelect, AcornStack, AcornTextArea } from "@es-agentflow/acorn-ui-vue";
import type { SelectChangeRequestDetail } from "@es-agentflow/acorn-ui-vue";
import type { PromptChip } from "../../../lib/responses/prompts.ts";
import { chipFieldAttribute, chipFieldName, chipIcons, chipLabelLimit, chipProblems, chipPromptLimit, remaining } from "../../../lib/agents/chips";

const props = defineProps<{
  id: string;
  index: number;
  row: { key: string; label: string; prompt: string };
  icon: PromptChip["icon"];
  attempted: boolean;
  disabled: boolean;
}>();
const emit = defineEmits<{
  text: [field: "label" | "prompt", value: string];
  icon: [icon: PromptChip["icon"]];
}>();

const count = (value: string, limit: number) => `${remaining(value, limit).toLocaleString("en-US")} of ${limit.toLocaleString("en-US")} characters remaining`;
function error(field: "label" | "prompt") {
  const problem = chipProblems(props.row)[field];
  if (problem === "long") return field === "label" ? "The label can be at most 120 characters." : "The prompt can be at most 4,000 characters.";
  if (problem === "blank" && props.attempted) return field === "label" ? "Enter a label." : "Enter a prompt.";
  return "";
}

function setIcon(event: CustomEvent<SelectChangeRequestDetail>) {
  const option = chipIcons.find(item => item.value === event.detail.value);
  if (option) emit("icon", option.value);
}
</script>

<template>
  <div>
    <div>
      <AcornStack>
        <AcornInput>
          <AcornFormField label="Label (required)" :help-text="count(row.label, chipLabelLimit)" :error-message="error('label')">
            <input
              :id="`${id}-${row.key}-label`" type="text" autocomplete="off" data-acorn-item-initial-focus
              placeholder="e.g. Weekly summary"
              :data-p05-control="`label:${row.key}`" v-bind="{ [chipFieldAttribute]: chipFieldName(index, 'label') }"
              :value="row.label" :disabled="disabled" aria-required="true" :aria-invalid="error('label') ? 'true' : undefined"
              @input="emit('text', 'label', ($event.target as HTMLInputElement).value)"
            >
          </AcornFormField>
        </AcornInput>
        <AcornTextArea>
          <AcornFormField layout="vertical" label="Prompt (required)" :help-text="count(row.prompt, chipPromptLimit)" :error-message="error('prompt')">
            <textarea
              :id="`${id}-${row.key}-prompt`" rows="3"
              placeholder="e.g. Summarize my team’s work this week."
              :data-p05-control="`prompt:${row.key}`" v-bind="{ [chipFieldAttribute]: chipFieldName(index, 'prompt') }"
              :value="row.prompt" :disabled="disabled" aria-required="true" :aria-invalid="error('prompt') ? 'true' : undefined"
              @input="emit('text', 'prompt', ($event.target as HTMLTextAreaElement).value)"
            />
          </AcornFormField>
        </AcornTextArea>
        <AcornFormField label="Icon">
          <AcornSelect :value="icon" controlled fit-content @select-change-request="setIcon">
            <select :id="`${id}-${row.key}-icon`" data-acorn-select-control :disabled="disabled">
              <option v-if="!chipIcons.some(option => option.value === icon)" :value="icon">Saved icon</option>
              <option v-for="option in chipIcons" :key="option.value" :value="option.value">{{ option.label }}</option>
            </select>
          </AcornSelect>
        </AcornFormField>
      </AcornStack>
    </div>
  </div>
</template>
