<script setup lang="ts">
import { computed, nextTick, ref, useId, watch } from 'vue';
import { AcornBadge, AcornBox, AcornButton, AcornConfirmationDialog, AcornHeading, AcornInformationList, AcornStack, AcornText, AcornTooltip } from '@esconsulting-io/acorn-ui-vue';
import AppIcon from '../../src/components/AppIcon.vue';
import DrawerRegion from '../../src/components/DrawerRegion.vue';
import CollectionDetailDrawer from '../../src/components/CollectionDetailDrawer.vue';
import { toolsActiveElement } from '../../src/lib/tools-focus';
import ToolEditForm from './ToolEditForm.vue';
import ToolParameterBreakdown from './ToolParameterBreakdown.vue';
import ToolTestCompanion from './ToolTestCompanion.vue';
import { prepareToolTest } from './tool-test-examples';
import { argumentLabel, toolIcon, toolSourceLabels } from './tool-edit-settings';
import type { PreviewTool } from './tool-edit-settings';

const props = defineProps<{ tool: PreviewTool; otherApiNames: readonly string[]; returnFocus: HTMLElement | null }>();
const emit = defineEmits<{ close: []; save: [tool: PreviewTool] }>();
const heading = ref<HTMLHeadingElement | null>(null);
const testPanelId = useId();
const testButton = ref<HTMLButtonElement | null>(null);
const testPanel = ref<InstanceType<typeof ToolTestCompanion> | null>(null);
const testing = ref(false);
const editing = ref(false);
const editButton = ref<HTMLButtonElement | null>(null);
const editor = ref<InstanceType<typeof ToolEditForm> | null>(null);
const pendingClose = ref<'overview' | 'drawer'>();
const discardReturn = ref<HTMLElement | null>(null);
let closeFromHeader = false;
const test = computed(() => prepareToolTest(props.tool));



async function openTest() {
  if (testing.value || !test.value.target) return;
  testing.value = true;
  await nextTick();
  await new Promise<void>(resolve => requestAnimationFrame(() => resolve()));
  if (testing.value) testPanel.value?.focusHeading();
}

async function closeTest() {
  if (!testing.value) return;
  testing.value = false;
  await nextTick();
  if (!testing.value) testButton.value?.focus({ preventScroll: true });
}

async function openEdit() {
  editing.value = true;
  await nextTick();
  focusHeading();
}

function focusHeading() {
  heading.value?.focus({ preventScroll: true });
}

async function closeEdit(destination: 'overview' | 'drawer') {
  if (destination === 'drawer') {
    emit('close');
    return;
  }
  editing.value = false;
  await nextTick();
  editButton.value?.focus({ preventScroll: true });
}

function requestEditClose(destination: 'overview' | 'drawer', origin = toolsActiveElement()) {
  if (pendingClose.value) return;
  if (!editor.value?.hasChanges()) {
    void closeEdit(destination);
    return;
  }
  discardReturn.value = origin ?? heading.value;
  pendingClose.value = destination;
}

async function decideDiscard(discard: boolean) {
  const destination = pendingClose.value;
  pendingClose.value = undefined;
  await nextTick();
  if (discard && destination) void closeEdit(destination);
}

function saveEdit(updated: PreviewTool) {
  emit('save', updated);
  void closeEdit('overview');
}

function trackHeaderClose(event: MouseEvent) {
  closeFromHeader = event.target instanceof Element && Boolean(event.target.closest('[data-acorn-drawer-close]'));
}

function requestDrawerClose(origin?: HTMLElement) {
  const fromHeader = closeFromHeader;
  closeFromHeader = false;
  if (editing.value) requestEditClose(fromHeader ? 'drawer' : 'overview', origin);
  else if (testing.value && !fromHeader) void closeTest();
  else emit('close');
}

const information = computed(() => [
  { label: 'Source', value: props.tool.toolInfo && toolSourceLabels[props.tool.toolInfo.source] },
  { label: 'MCP server', value: props.tool.mcpServer },
  { label: 'Group', value: props.tool.group },
  { label: 'Tags', value: props.tool.tags?.join(', ') },
  { label: 'API name', value: props.tool.toolInfo?.name },
  { label: 'Version', value: props.tool.toolInfo && 'v' + props.tool.toolInfo.revision },
  { label: 'Approval', value: props.tool.requiresApproval ? 'Required' : 'Not required' },
  ...(props.tool.lockableArguments ?? []).flatMap(argument => Object.hasOwn(props.tool.lockedArguments ?? {}, argument.name)
    ? [{ label: 'Fixed ' + argument.label.toLowerCase(), value: argumentLabel(argument, props.tool.lockedArguments?.[argument.name] ?? null) }]
    : []),
].filter(field => field.value));
</script>

<template>
  <CollectionDetailDrawer id="tool-details-panel" :label="tool.name" dismiss-label="Close tool details" size="lg" :companion-open="testing" companion-label="Tool test"
    :body-scroll="editing ? 'content' : 'drawer'" @close-companion="closeTest" :initial-focus="heading" :return-focus="returnFocus"
    @click.capture="trackHeaderClose" @close="requestDrawerClose">
    <template #heading>
      <AcornHeading size="sm">
        <h2 ref="heading" data-acorn-drawer-title tabindex="-1">
          <AppIcon :name="editor?.previewIcon ?? toolIcon(tool)" data-acorn-heading-icon /><span>{{ editing ? 'Edit ' + tool.name : tool.name }}</span>
        </h2>
      </AcornHeading>
    </template>
    <template #actions>
      <AcornButton v-if="editing" variant="secondary" size="sm">
        <button type="button" @click="requestEditClose('overview')">Done editing</button>
      </AcornButton>
      <AcornButton v-if="tool.toolInfo && !editing && !testing" variant="secondary" size="sm">
        <button ref="editButton" type="button" @click="openEdit">
          <AppIcon name="action.edit" data-acorn-button-icon="start" />Edit
        </button>
      </AcornButton>
      <AcornTooltip v-if="!editing">
        <AcornButton variant="secondary" size="sm">
          <button ref="testButton" type="button" :aria-disabled="!test.target || testing || undefined"
            :aria-expanded="testing" :aria-controls="testing ? testPanelId : undefined" @click="openTest">
            <AppIcon name="area.lab" data-acorn-button-icon="start" />Test tool
          </button>
        </AcornButton>
        <template #content><span>{{ test.reason }}</span></template>
      </AcornTooltip>
    </template>

    <ToolEditForm v-if="editing" ref="editor" :tool="tool" :other-api-names="otherApiNames" :return-focus="focusHeading" @save="saveEdit" />
    <DrawerRegion v-else rail-label="Tool details">
      <AcornStack gap="--acorn-space-lg">
                  <AcornText v-if="tool.description" size="md"><p>{{ tool.description }}</p></AcornText>
                  <ToolParameterBreakdown :schema="tool.toolInfo?.inputSchema" />
                </AcornStack>
      <template #rail><AcornStack gap="--acorn-space-md">
                    <AcornHeading size="sm"><h3>Tool details</h3></AcornHeading>
                    <AcornInformationList layout="stacked" separators="none" value-width="full">
                      <dl>
                        <div v-if="tool.enabled">
                          <dt><AcornText size="sm" tone="secondary"><span>Availability</span></AcornText></dt>
                          <dd><AcornBadge size="sm" :tone="tool.enabled === 'Enabled' ? 'success' : 'neutral'">{{ tool.enabled }}</AcornBadge></dd>
                        </div>
                        <div v-for="field in information" :key="field.label">
                          <dt><AcornText size="sm" tone="secondary"><span>{{ field.label }}</span></AcornText></dt>
                          <dd><AcornText size="md"><span>{{ field.value }}</span></AcornText></dd>
                        </div>
                      </dl>
                    </AcornInformationList>
                  </AcornStack></template>
    </DrawerRegion>
    <template #companion>
          <ToolTestCompanion v-if="testing && test.target" :id="testPanelId" ref="testPanel"
            :target="test.target" :tool-name="tool.name" @close="closeTest" />
    </template>
  </CollectionDetailDrawer>
  <Teleport to="body">
    <AcornConfirmationDialog :open="Boolean(pendingClose)" :final-focus-element="discardReturn"
      @confirmation-action="decideDiscard($event.detail.action === 'confirm')">
      <section data-acorn-confirmation-dialog-content>
        <header>
          <AcornHeading size="sm"><h2 data-acorn-confirmation-dialog-title>Discard tool changes?</h2></AcornHeading>
        </header>
        <div data-acorn-confirmation-dialog-body>
          <AcornBox>
            <AcornText size="sm"><p data-acorn-confirmation-dialog-message>Unsaved changes to {{ tool.name }} will be lost.</p></AcornText>
          </AcornBox>
        </div>
        <footer>
          <AcornStack direction="inline">
            <AcornButton variant="secondary" size="sm"><button type="button" data-acorn-confirmation-dialog-cancel>Keep editing</button></AcornButton>
            <AcornButton variant="destructive" size="sm"><button type="button" data-acorn-confirmation-dialog-confirm>Discard changes</button></AcornButton>
          </AcornStack>
        </footer>
      </section>
    </AcornConfirmationDialog>
  </Teleport>
</template>
