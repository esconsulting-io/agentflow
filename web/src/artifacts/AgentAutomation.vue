<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref, shallowRef } from 'vue';
import {
  AcornBadge,
  AcornBox,
  AcornButton,
  AcornCard,
  AcornDialog,
  AcornHeading,
  AcornLoadingIndicator,
  AcornInformationList,
  AcornStack,
  AcornText,
  AcornTooltip,
  TablerIcon,
} from '@es-agentflow/acorn-ui-vue';
import AppIcon from '../components/AppIcon.vue';

import { automationState, type AutomationRef, type Action, type AutomationTransport } from './automation';

const props = defineProps<{
  record: AutomationRef;
  conversationId: string;
  transport: AutomationTransport;
  canWrite: boolean;
}>();
const value = shallowRef<ReturnType<typeof automationState>>();
const dialog = ref<'details' | 'cancel'>();
const now = ref(Date.now());
const pending = ref(false);
const error = ref('');
const controller = new AbortController();
let timer: number;
async function refresh(action?: Action) {
  if (pending.value || controller.signal.aborted) return;
  clearTimeout(timer);
  pending.value = true;
  dialog.value = undefined;
  try {
    const data = await props.transport(props.conversationId, props.record, controller.signal, action);
    value.value = automationState(props.record, data);
    error.value = '';
  } catch {
    error.value = action
      ? 'Could not confirm this change. Refresh to check the current status.'
      : 'Unable to load this automation.';
  } finally {
    pending.value = false;
    now.value = Date.now();
    if (
      !controller.signal.aborted &&
      !document.hidden &&
      (!value.value || ['Waiting', 'Active', 'Paused'].includes(value.value.status))
    ) {
      const next = value.value?.next;
      const remaining = next === null || next === undefined ? 60000 : next - now.value;
      timer = window.setTimeout(() => refresh(), remaining > 0 ? Math.min(60000, remaining) : 15000);
    }
  }
}
function visible() {
  if (!document.hidden) void refresh();
}
onMounted(() => {
  document.addEventListener('visibilitychange', visible);
  void refresh();
});
onUnmounted(() => {
  controller.abort();
  clearTimeout(timer);
  document.removeEventListener('visibilitychange', visible);
});

const due = computed(() => value.value?.next != null && value.value.next <= now.value);
const status = computed(() => (value.value?.kind === 'wait' && due.value ? 'Due' : value.value?.status));
function format(at: number, timeZone?: string) {
  return new Intl.DateTimeFormat('en-US', {
    month: 'short',
    day: 'numeric',
    hour: 'numeric',
    minute: '2-digit',
    timeZone,
    timeZoneName: 'short',
  }).format(at);
}
const timing = computed(() => {
  const row = value.value;
  if (!row || row.next === null) return '';
  if (row.kind === 'recurring') return format(row.next, row.zone);
  const minutes = Math.ceil((row.next - now.value) / 60000);
  if (minutes <= 0 || minutes >= 60) return format(row.next);
  const at = new Intl.DateTimeFormat('en-US', { hour: 'numeric', minute: '2-digit', timeZoneName: 'short' }).format(
    row.next,
  );
  return (minutes === 1 ? 'In 1 minute' : 'In ' + minutes + ' minutes') + ' · ' + at;
});
const cancelLabel = computed(() => (value.value?.kind === 'wait' ? 'Cancel wait' : 'Cancel automation'));
const actions = computed(() => {
  const items: {
    id: string;
    label: string;
    icon: 'info-circle' | 'player-play' | 'player-pause' | 'circle-x';
    run: () => void;
  }[] = [];
  const row = value.value;
  if (!row) return items;
  const edit = props.canWrite && row.editable && !error.value;
  if (row.kind === 'recurring') {
    items.push({
      id: 'details',
      label: 'Open automation details',
      icon: 'info-circle' as const,
      run: () => {
        dialog.value = 'details';
      },
    });
    const paused = row.status === 'Paused';
    if (edit)
      items.push({
        id: 'toggle',
        label: paused ? 'Resume automation' : 'Pause automation',
        icon: paused ? ('player-play' as const) : ('player-pause' as const),
        run: () => refresh(paused ? 'resume' : 'pause'),
      });
  }
  if (edit && (row.kind !== 'wait' || !due.value))
    items.push({
      id: 'cancel',
      label: cancelLabel.value,
      icon: 'circle-x' as const,
      run: () => {
        dialog.value = 'cancel';
      },
    });
  return items;
});
</script>

<template>
  <AcornText v-if="error"
    ><p role="alert">{{ error }}</p></AcornText
  >
  <AcornButton v-if="error" variant="secondary" size="sm"
    ><button type="button" :disabled="pending" @click="refresh()">Refresh</button></AcornButton
  >
  <AcornLoadingIndicator v-else-if="!value" variant="spinner" aria-label="Loading automation" />
  <AcornCard v-else>
    <AcornStack>
      <AcornStack class="summary">
        <div class="header">
          <div class="identity">
            <AppIcon :name="value.kind === 'wait' ? 'chip.clock' : 'chip.calendar'" />
            <AcornHeading size="lg"
              ><h3>{{ value.title }}</h3></AcornHeading
            >
          </div>
          <div class="actions">
            <AcornBadge size="sm" role="status" :tone="status === 'Active' ? 'success' : 'neutral'">{{
              status
            }}</AcornBadge>
            <AcornTooltip v-for="action in actions" :key="action.id">
              <AcornButton variant="ghost" size="icon">
                <button
                  type="button"
                  data-acorn-tooltip-toggle
                  :aria-label="action.label"
                  :disabled="pending"
                  @click="action.run"
                >
                  <TablerIcon :name="action.icon" data-acorn-button-icon="start" />
                </button>
              </AcornButton>
              <template #content
                ><span>{{ action.label }}</span></template
              >
            </AcornTooltip>
          </div>
        </div>
        <AcornText tone="secondary"
          ><p>{{ value.instructions }}</p></AcornText
        >
      </AcornStack>
      <AcornInformationList density="compact" separators="none" value-width="full">
        <dl :aria-label="value.title">
          <div v-if="value.kind === 'wait' && value.next !== null">
            <dt>{{ due ? 'Due at' : 'Resumes' }}</dt>
            <dd>{{ timing }}</dd>
          </div>
          <template v-if="value.kind === 'recurring'">
            <div>
              <dt>Schedule</dt>
              <dd>{{ value.schedule }}</dd>
            </div>
            <div v-if="value.next !== null && !due">
              <dt>Next run</dt>
              <dd>{{ timing }}</dd>
            </div>
            <div v-if="value.lastRun">
              <dt>Last run</dt>
              <dd>{{ format(value.lastRun.at, value.zone) }} · {{ value.lastRun.outcome }}</dd>
            </div>
          </template>
          <div v-if="value.kind === 'recurring'">
            <dt>Agent</dt>
            <dd>{{ value.agent }}</dd>
          </div>
          <div v-if="value.kind === 'recurring'">
            <dt>Pre-approved tools</dt>
            <dd>{{ value.approvals }}</dd>
          </div>
        </dl>
      </AcornInformationList>
    </AcornStack>
    <AcornDialog :open="!!dialog" controlled @dialog-open-change="!$event.detail.open && (dialog = undefined)">
      <section data-acorn-dialog-content class="dialog">
        <header>
          <AcornHeading size="lg"
            ><h2 data-acorn-dialog-title>{{ dialog === 'cancel' ? cancelLabel + '?' : value.title }}</h2></AcornHeading
          >
          <AcornButton variant="ghost" size="icon">
            <button type="button" data-acorn-dialog-close aria-label="Close" @click="dialog = undefined">
              <AppIcon name="action.close" data-acorn-button-icon="start" />
            </button>
          </AcornButton>
        </header>
        <div data-acorn-dialog-body>
          <AcornBox>
            <AcornText v-if="dialog === 'cancel'"
              ><p>
                {{
                  value.kind === 'wait'
                    ? 'This cancels the timer and pauses the goal. You can resume the goal later.'
                    : 'This stops future runs. Past runs will remain available.'
                }}
              </p></AcornText
            >
            <AcornStack v-else-if="value.kind === 'recurring'">
              <AcornText
                ><p>{{ value.instructions }}</p></AcornText
              >
              <AcornInformationList density="compact" separators="none" value-width="full">
                <dl>
                  <div>
                    <dt>Runs as</dt>
                    <dd>{{ value.owner }}</dd>
                  </div>
                  <div v-if="value.kind === 'recurring'">
                    <dt>Agent</dt>
                    <dd>{{ value.agent }}</dd>
                  </div>
                  <div>
                    <dt>Schedule</dt>
                    <dd>{{ value.schedule }}</dd>
                  </div>
                  <div>
                    <dt>Pre-approved tools</dt>
                    <dd>{{ value.approvals }}</dd>
                  </div>
                </dl>
              </AcornInformationList>
            </AcornStack>
          </AcornBox>
        </div>
        <footer v-if="dialog === 'cancel'" class="footer">
          <AcornButton variant="secondary" size="sm"
            ><button type="button" @click="dialog = undefined">Go back</button></AcornButton
          >
          <AcornButton variant="destructive" size="sm"
            ><button type="button" :disabled="pending || (value.kind === 'wait' && due)" @click="refresh('cancel')">
              {{ cancelLabel }}
            </button></AcornButton
          >
        </footer>
      </section>
    </AcornDialog>
  </AcornCard>
</template>

<style scoped>
.summary {
  --acorn-stack-gap: var(--acorn-space-sm);
}
.identity,
.header,
.actions,
.footer {
  display: flex;
  align-items: center;
  gap: var(--acorn-space-sm);
}
.header {
  justify-content: space-between;
  flex-wrap: wrap;
}
.actions {
  gap: var(--acorn-space-xs);
}
.dialog {
  inline-size: min(30rem, calc(100vw - 2rem));
}
.footer {
  justify-content: flex-end;
  padding: var(--acorn-space-md);
}
</style>
