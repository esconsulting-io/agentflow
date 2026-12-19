<script setup lang="ts">
import { ref, shallowRef, useId } from "vue";
import { AcornBox, AcornButton, AcornDialog, AcornForm, AcornStack } from "@esconsulting-io/acorn-ui-vue";
import type { AgentRuntimeOverrides } from "../../lib/responses/agents.ts";
import { AcornHeading, AcornText } from "../AcornTypography";
import AppIcon from "../AppIcon.vue";
import ExperimentRunSettings from "./ExperimentRunSettings.vue";
import type { ExperimentCandidate, ExperimentsRepository } from "../../lib/experiments";

defineProps<{
  candidate: ExperimentCandidate | null;
  repository: ExperimentsRepository;
  experimentId?: string;
  returnFocus: HTMLElement | null;
  editable: boolean;
  busy?: boolean;
  canSave?: boolean;
  error?: string;
}>();
const emit = defineEmits<{ close: []; save: [overrides: AgentRuntimeOverrides | null] }>();
const heading = ref<HTMLElement | null>(null);
const formId = useId();
const overrides = shallowRef<AgentRuntimeOverrides | null>(null);
const valid = ref(false);
</script>

<template>
  <Teleport to="body">
    <AcornDialog :open="!!candidate" controlled :initial-focus-element="heading" :final-focus-element="returnFocus"
      @dialog-open-change="!$event.detail.open && !busy && emit('close')">
      <section data-acorn-dialog-content>
        <header>
          <AcornHeading size="sm"><h2 ref="heading" data-acorn-dialog-title tabindex="-1">Run settings for {{ candidate?.name }}</h2></AcornHeading>
          <AcornButton variant="ghost" size="icon-sm"><button type="button" data-acorn-dialog-close aria-label="Close run settings" :disabled="busy">
            <AppIcon name="action.close" data-acorn-button-icon="start" />
          </button></AcornButton>
        </header>
        <div data-acorn-dialog-body>
          <AcornBox><AcornStack>
            <AcornText v-if="error" role="alert"><p>{{ error }}</p></AcornText>
            <AcornForm layout="vertical"><form :id="formId" @submit.prevent="valid && editable && canSave && !busy && emit('save', overrides)">
              <ExperimentRunSettings v-if="candidate" :key="candidate.id" :experiment-id="experimentId" :candidate="candidate"
                :repository="repository" :editable="editable" :busy="!!busy"
                @change="(value, isValid) => { overrides = value; valid = isValid; }" />
            </form></AcornForm>
          </AcornStack></AcornBox>
        </div>
        <footer v-if="editable" class="experiment-dialog-actions">
          <AcornButton variant="primary" size="sm"><button type="submit" :form="formId" :disabled="busy || !canSave || !valid">Save run settings</button></AcornButton>
        </footer>
      </section>
    </AcornDialog>
  </Teleport>
</template>
