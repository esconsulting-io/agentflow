<script setup lang="ts">
// P17 · Delete a custom agent: the "Delete agent" section at the end of a saved agent's Config page.
// Owner: the P17 scene session (docs/workflows/scenes/README.md). State and the delete: ./P17Delete.ts.
//
// The section is rendered only for an agent this workspace may delete (a custom specialist it can
// edit, live mode). It holds the action, the consequence beside it, and whatever a delete left
// behind: a refusal, or a delete whose outcome has to be checked. One message at a time, here.
import { computed, nextTick, onBeforeUnmount, ref, useId, watch } from "vue";
import { AcornBox, AcornButton, AcornConfirmationDialog, AcornInlineAlert, AcornList, AcornStack } from "@esconsulting-io/acorn-ui-vue";
import { AcornHeading, AcornText } from "../../AcornTypography";
import SettingsSection from "../../settings/SettingsSection.vue";
import type { AgentDetail } from "../../../lib/agents";
import { closeConfirmation, consequenceLines, useP17Delete } from "./P17Delete";

const props = defineProps<{ detail: AgentDetail }>();
const { scene, state, target, notice, pending, request, cancel, confirm, check } = useP17Delete();
const id = useId(), root = ref<HTMLElement | null>(null), launcher = ref<HTMLButtonElement | null>(null), checker = ref<HTMLButtonElement | null>(null), message = ref<HTMLElement | null>(null), progress = ref<HTMLElement | null>(null);
const confirming = computed(() => target.value !== null && state.value.confirming?.id === target.value.id);
const deleteDescription = computed(() => `Deleting removes this agent from all scopes. It can’t be undone.${scene.workspace.editing.value ? " It happens right away: it isn’t part of Save changes, and Cancel doesn’t undo it." : ""}`);
/** What the delete does to the agents this one is a parent of, read when Delete agent was pressed. */
const consequences = computed(() => confirming.value ? consequenceLines(state.value.confirming!.consequences) : []);
const preparing = computed(() => target.value !== null && state.value.preparing === target.value.id);
// The confirmation lives in this section: when the section goes, so does a confirmation it had open.
const own = props.detail.id;
onBeforeUnmount(() => { const current = state.value;if (current.confirming?.id === own || current.preparing === own) closeConfirmation(current); });

function decided(event: CustomEvent<{ action: "confirm" | "cancel" }>) {
  if (event.target !== event.currentTarget) return;
  if (event.detail.action === "confirm") confirm();else cancel();
}
// When a delete or a check ends on this page, its message is brought into view and focus goes to the
// action that is left: Check for an unconfirmed delete, otherwise Delete agent. Focus the user has
// moved elsewhere is left alone.
watch(pending, async (now, before) => {
  // The line that says a delete is running appears under the button, which is the last thing on the page: bring it into view.
  if (now && !before) { await nextTick();progress.value?.scrollIntoView({ block: "nearest" });return; }
  if (now || !before) return;
  await nextTick();
  if (!root.value?.isConnected || !notice.value) return;
  message.value?.scrollIntoView({ block: "nearest" });
  const active = document.activeElement, action = notice.value.kind === "unconfirmed" ? checker.value : launcher.value;
  if (action && (active === null || active === document.body || root.value.contains(active))) action.focus({ preventScroll: true });
});
</script>

<template>
  <section v-if="target" ref="root" class="agent-config-extra-section" :aria-labelledby="`${id}-heading`">
    <SettingsSection variant="card" :heading-level="3" :heading-id="`${id}-heading`" title="Delete agent">
      <AcornStack>
      <!-- While a delete is unconfirmed there is nothing to delete again: the alert's Check is the one action. -->
      <div v-if="notice?.kind !== 'unconfirmed'" data-acorn-settings-action-row>
        <AcornText size="sm"><p :id="`${id}-about`">{{ deleteDescription }}</p></AcornText>
        <AcornButton variant="destructive" size="sm" :loading="pending?.phase === 'deleting' || preparing">
          <button ref="launcher" type="button" :aria-describedby="`${id}-about`" :disabled="!pending && scene.workspace.busy.value" @click="request">Delete agent</button>
        </AcornButton>
      </div>
      <!-- The button shows the spinner; this line says what is happening, to everyone. -->
      <div v-if="pending?.phase === 'deleting'" ref="progress"><AcornText size="sm" role="status"><p>Deleting {{ target.name }}…</p></AcornText></div>
      <div v-else-if="notice" ref="message">
        <AcornInlineAlert :key="notice.kind" :tone="notice.kind === 'unconfirmed' ? 'warning' : 'critical'" announcement="assertive">
          <div data-acorn-inline-alert-message><p>{{ notice.text }}</p></div>
          <div v-if="notice.kind === 'unconfirmed'" data-acorn-inline-alert-actions>
            <AcornButton variant="secondary" size="sm" :loading="pending?.phase === 'checking'">
              <button ref="checker" type="button" @click="check">Check whether it was deleted</button>
            </AcornButton>
          </div>
        </AcornInlineAlert>
      </div>
      </AcornStack>
    </SettingsSection>
    <AcornConfirmationDialog :open="confirming" :final-focus-element="launcher" @confirmation-action="decided">
      <section data-acorn-confirmation-dialog-content class="agents-dialog">
        <header><AcornHeading size="sm"><h2 data-acorn-confirmation-dialog-title>Delete {{ target.name }}?</h2></AcornHeading></header>
        <div data-acorn-confirmation-dialog-body><AcornBox><AcornStack>
          <AcornText size="sm"><p data-acorn-confirmation-dialog-message>This removes {{ target.name }} from all scopes and can’t be undone.</p></AcornText>
          <template v-for="(line, index) in consequences" :key="line.text">
            <AcornText size="sm"><p :id="`${id}-consequence-${index}`">{{ line.text }}</p></AcornText>
            <!-- Many agents are a list under the statement, not a sentence of names. -->
            <AcornList v-if="line.names"><ul :aria-labelledby="`${id}-consequence-${index}`"><li v-for="name in line.names" :key="name"><AcornText size="sm"><span>{{ name }}</span></AcornText></li></ul></AcornList>
          </template>
          <AcornText v-if="scene.workspace.dirty.value" size="sm"><p>Your unsaved changes to this agent will be lost.</p></AcornText>
        </AcornStack></AcornBox></div>
        <footer class="agents-dialog-actions">
          <AcornButton variant="secondary" size="sm"><button type="button" data-acorn-confirmation-dialog-cancel>Cancel</button></AcornButton>
          <AcornButton variant="destructive" size="sm"><button type="button" data-acorn-confirmation-dialog-confirm>Delete agent</button></AcornButton>
        </footer>
      </section>
    </AcornConfirmationDialog>
  </section>
</template>
