<script setup lang="ts">
import { computed, inject, ref, shallowRef, useId, watch } from 'vue';
import { AcornButton, AcornColorPicker, AcornCombobox, AcornPopover, AcornStack } from '@esconsulting-io/acorn-ui-vue';
import type { ComboboxChangeDetail, ComboboxOption } from '@esconsulting-io/acorn-ui-vue';
import { AcornText } from '../AcornTypography';
import AppIcon from '../AppIcon.vue';
import RecordIcon from '../RecordIcon.vue';
import TenantIconManager from './TenantIconManager.vue';
import { tenantIconsKey, useTenantIconImages } from '../../composables/tenant-icons';
import { agentIconOptions, iconColors, type AgentAppearance } from '../../lib/agent-icons';
import { recordIconSource, resolveRecordIcon } from '../../lib/record-icons';
import { appIconPaths, type AppSuppliedIconName } from '../../lib/app-icon-paths';
import { isTenantIcon, type IconLibrary } from '../../lib/tenant-icons';
import { settleToolsFocus } from '../../lib/tools-focus';

const props = defineProps<{ value: AgentAppearance; savedIcon?: string; disabled: boolean; readonly?: boolean; vertical?: boolean; error?: string }>();
const emit = defineEmits<{ change: [next: AgentAppearance]; busy: [busy: boolean]; libraryChange: [] }>();
const id = useId();
const service = inject(tenantIconsKey)!;
const library = shallowRef<IconLibrary>();
const libraryError = ref('');
const busy = ref(false);
const open = ref(false);
const trigger = ref<HTMLButtonElement | null>(null);
const managing = ref(false);
watch(managing, active => {
  const parent = trigger.value?.closest<HTMLElement>('[data-acorn-dialog-content]');
  if (!active && parent) void settleToolsFocus(trigger.value, true, () => !managing.value, [parent]);
}, { flush: 'post' });
const palette = ref(false);
const disabled = computed(() => props.disabled || busy.value);
const tenant = computed(() => isTenantIcon(props.value.icon));
const colorable = computed(() => !tenant.value && !props.value.icon.startsWith('crew-'));
const colors = Object.entries(iconColors).map(([name, value]) => ({ value, label: name[0].toUpperCase() + name.slice(1) }));
const color = computed(() => colors.find(option => option.value === iconColors[props.value.iconColor ?? '']) ?? colors[0]);
const preview = computed(() => ({ ...props.value, iconColor: colorable.value ? props.value.iconColor ?? 'blue' : null }));
const refresh = ref(0);
watch([service, () => props.readonly, refresh], async ([owner, readonly], previous, cleanup) => {
  if (owner !== previous[0] || readonly) {
    library.value = undefined;
    managing.value = false;
  }
  libraryError.value = '';
  if (!owner || readonly) return;
  const controller = new AbortController();
  cleanup(() => controller.abort());
  try {
    const next = await owner.list(controller.signal);
    if (!controller.signal.aborted) {
      library.value = next;
      if (!next.can_manage && managing.value) {
        managing.value = false;
        libraryError.value = 'You no longer have permission to manage tenant icons.';
      }
    }
  } catch {
    if (controller.signal.aborted) return;
    library.value = undefined;
    managing.value = false;
    libraryError.value = 'Tenant icons couldn’t load. Open the icon picker to retry.';
  }
}, { immediate: true });

const thumbnails = useTenantIconImages(() => open.value || managing.value ? library.value?.icons.map(icon => icon.id) ?? [] : []);
const symbols = new Map<string, AppSuppliedIconName>();
const builtins: ComboboxOption[] = agentIconOptions.map(item => {
  const record = { icon: item.value };
  const graphic = resolveRecordIcon(record);
  if (graphic.kind === 'outline' && Object.hasOwn(appIconPaths, graphic.name)) {
    const key = id + '-' + graphic.name;
    symbols.set(key, graphic.name as AppSuppliedIconName);
    return { ...item, icon: { kind: 'symbol', href: '#' + key, viewBox: [0, 0, 24, 24] } };
  }
  return { ...item, icon: recordIconSource(record) };
});
const options = computed(() => {
  const custom = (library.value?.icons ?? []).map(({ id, name }) => ({
    value: id, label: name, avatar: thumbnails.value[id], group: 'Custom icons',
  }));
  const items = [...custom, ...builtins];
  const saved = props.value.icon;
  if (saved && !tenant.value && !items.some(item => item.value === saved)) {
    items.push({ value: saved, label: saved, group: 'Current icon', icon: recordIconSource({ icon: saved }) });
  }
  return items;
});
const selection = computed<{ value: string; label: string } | null>(previous => {
  const value = props.value.icon;
  if (!value) return null;
  const label = tenant.value ? library.value?.icons.find(item => item.id === value)?.name ?? 'Tenant icon'
    : builtins.find(item => item.value === value)?.label ?? value;
  return previous?.value === value && previous.label === label ? previous : { value, label };
});
const label = computed(() => selection.value?.label ?? 'Select icon');

function choose(event: CustomEvent<ComboboxChangeDetail>) {
  const { reason, state } = event.detail;
  open.value = state.open;
  if (reason === 'open') refresh.value++;
  const next = state.value;
  if (disabled.value || reason !== 'select' || !next || !('value' in next)) return;
  emit('change', { ...props.value, icon: next.value });
}
function manage() {
  if (disabled.value || !library.value?.can_manage) return;
  open.value = false;
  managing.value = true;
}
function pickColor(hex: string | null) {
  const name = Object.keys(iconColors).find(key => iconColors[key] === hex?.toUpperCase());
  if (name && !disabled.value) emit('change', { ...props.value, iconColor: name });
  palette.value = false;
}
function changed(deletedId?: string) {
  if (deletedId && deletedId === props.value.icon) emit('change', { ...props.value, icon: props.savedIcon ?? '' });
  emit('libraryChange');
  refresh.value++;
}
function setBusy(value: boolean) {
  busy.value = value;
  emit('busy', value);
}
</script>

<template>
  <div data-agent-icon class="agent-icon"
    :class="{ 'agent-icon-vertical': vertical }" role="group" :aria-labelledby="id">
    <AcornText size="sm"><p :id="id"><strong>Icon &amp; color</strong></p></AcornText>
    <div v-if="readonly" class="icon-controls">
      <RecordIcon :record="preview" />
      <AcornText size="sm"><span>{{ value.icon ? label : 'Default icon' }}</span></AcornText>
    </div>
    <AcornStack v-else class="icon-fields" gap="--acorn-space-sm">
      <div hidden>
        <AppIcon v-for="[key, icon] in symbols" :key="key" name="page.agents" :icon="icon" :symbol-id="key" />
      </div>
      <div class="icon-controls">
        <AcornCombobox :options="options" :value="selection" :open="open"
          search="local" empty-message="No matching icons" @combobox-change-request="choose">
          <button ref="trigger" type="button" data-acorn-combobox-control aria-label="Icon" :aria-describedby="id + '-selection'" :disabled="disabled">
            <RecordIcon :record="preview" data-acorn-button-icon="start" />
            <span :id="id + '-selection'" class="icon-name">{{ label }}</span>
          </button>
          <input type="text" autocomplete="off" data-acorn-combobox-input placeholder="Search icons" aria-label="Search icons" :disabled="disabled">
          <div data-acorn-combobox-footer :hidden="!library?.can_manage">
            <AcornStack v-if="library?.can_manage" class="icon-footer" align="start">
              <hr data-acorn-renderer-divider aria-hidden="true">
              <AcornButton variant="ghost" size="md">
                <button type="button" :disabled="disabled" aria-haspopup="dialog" @click="manage">
                  <AppIcon name="action.configure" data-acorn-button-icon="start" />Manage tenant icons
                </button>
              </AcornButton>
            </AcornStack>
          </div>
        </AcornCombobox>
        <AcornPopover v-if="colorable" controlled :open="palette" placement="bottom-end" @popover-open-change="palette = $event.detail.open">
          <AcornButton variant="secondary" size="md">
            <button type="button" data-acorn-popover-trigger :aria-label="'Icon color, ' + color.label" :disabled="disabled">
              <AppIcon name="chart.marker.circle" data-acorn-button-icon="start" :style="{ color: color.value, fill: 'currentColor' }" />{{ color.label }}
            </button>
          </AcornButton>
          <div data-acorn-popover-content aria-label="Icon color" hidden>
            <AcornColorPicker v-if="palette" mode="defined" :colors="colors" :value="color.value" controlled size="sm"
              @color-picker-change-request="pickColor($event.detail.value)">
              <label :for="id + '-color'"><AcornText size="sm"><span>Icon color</span></AcornText></label>
              <input :id="id + '-color'" data-acorn-color-picker-control :disabled="disabled">
            </AcornColorPicker>
          </div>
        </AcornPopover>
      </div>
      <AcornText v-if="error" size="sm" role="alert"><p>{{ error }}</p></AcornText>
      <AcornText v-if="libraryError" size="sm" role="alert"><p>{{ libraryError }}</p></AcornText>
      <TenantIconManager v-if="managing && service && library?.can_manage" :return-focus="trigger" :service="service"
        :library="library" :thumbnails="thumbnails" :selected-id="value.icon" :disabled="disabled"
        @changed="changed" @busy="setBusy" @reload="refresh++" @close="managing = false" />
    </AcornStack>
  </div>
</template>

<style scoped>
.agent-icon { min-inline-size: 0; display: grid; grid-template-columns: minmax(0, 1fr); align-items: start; gap: var(--acorn-space-xs); }
@container (min-width: 30rem) {
  .agent-icon:not(.agent-icon-vertical) {
    grid-template-columns: minmax(0, 1fr) minmax(0, min(var(--acorn-form-field-standard-inline-size), 64%));
    column-gap: var(--acorn-space-md);
  }
  .agent-icon:not(.agent-icon-vertical) > acorn-text > p { padding-block-start: var(--acorn-space-sm); }
}
.icon-fields { min-inline-size: 0; inline-size: min(100%, var(--acorn-form-field-standard-inline-size)); }
.agent-icon-vertical .icon-fields { inline-size: 100%; }
.icon-controls { display: flex; gap: var(--acorn-space-sm); align-items: center; min-inline-size: 0; }
.icon-controls > acorn-combobox { min-inline-size: 0; flex: 1; }
.icon-footer { --acorn-stack-gap: var(--acorn-space-xs); }
.icon-name { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
</style>
