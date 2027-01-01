<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue';
import {
  AcornButton,
  AcornConfirmationDialog,
  AcornBox,
  AcornFileUpload,
  AcornInlineAlert,
  AcornStack,
} from '@es-agentflow/acorn-ui-vue';
import type { MediaChange } from '../../lib/brand-profile';
import { AcornHeading, AcornText } from '../AcornTypography';
import BrandRemoveAction from './BrandRemoveAction.vue';
import SettingsSection from '../settings/SettingsSection.vue';
import LoadingStatus from '../LoadingStatus.vue';

const props = defineProps<{
  load: (signal: AbortSignal, change?: MediaChange) => Promise<string[]>;
  disabled: boolean;
}>();
const groups = {
  logos: 'Logos',
  photography: 'Photography',
  illustrations: 'Illustrations',
  backgrounds: 'Backgrounds',
  fonts: 'Fonts',
  presentations: 'Reference presentations',
  templates: 'Reusable templates',
};
const formats = ['image/png', 'image/jpeg', 'image/webp', 'image/svg+xml'];
const files = ref<string[]>([]);
const busy = ref(false);
const error = ref('');
const pendingUpload = ref<{ kind: 'fonts' | 'presentations' | 'templates'; file: File } | null>(null);
const removal = ref<{ file: string; source: HTMLButtonElement } | null>(null);
const removeLabel = computed(() =>
  removal.value?.file.endsWith('.pptx')
    ? 'Remove presentation'
    : removal.value?.file.startsWith('fonts/')
      ? 'Remove font'
      : 'Remove image',
);
function decide(confirmed: boolean) {
  if (pendingUpload.value) {
    const file = pendingUpload.value;
    pendingUpload.value = null;
    if (confirmed && !props.disabled) void refresh(file);
    return;
  }
  const target = removal.value;
  removal.value = null;
  if (target && confirmed && !props.disabled) void refresh({ remove: target.file });
}
const lifetime = new AbortController();
onBeforeUnmount(() => lifetime.abort());
onMounted(() => refresh());
function label(path: string) {
  return path.split('/')[1]!.slice(65);
}
async function refresh(change?: MediaChange) {
  if (busy.value) return;
  error.value = '';
  busy.value = true;
  try {
    files.value = await props.load(lifetime.signal, change);
  } catch {
    error.value = change
      ? 'file' in change && ['presentations', 'templates'].includes(change.kind)
        ? 'Couldn’t save reference. Use a self-contained PPTX up to 16 MB with 1–60 visible slides.'
        : 'file' in change && change.kind === 'fonts'
          ? 'Couldn’t upload font. Use a static TrueType font that permits editable embedding.'
          : 'Couldn’t confirm the change. Reload the library to check.'
      : 'Couldn’t load brand assets.';
  } finally {
    busy.value = false;
  }
}
function attach(kind: string, files: readonly File[]) {
  const file = files[0];
  if (!file) return;
  if (kind === 'presentations' || kind === 'templates') {
    if (!/\.pptx$/i.test(file.name) || file.size > 16000000) {
      error.value = 'Choose a PowerPoint (.pptx) up to 16 MB.';
      return;
    }
    pendingUpload.value = { kind, file };
    return;
  }
  if (kind === 'fonts') {
    if (!/\.(ttf|otf)$/i.test(file.name) || file.size > 2097152) {
      error.value = 'Choose a static TrueType font up to 2 MB.';
      return;
    }
    pendingUpload.value = { kind, file };
    return;
  }
  if (file.size > 4000000 || !formats.includes(file.type)) {
    error.value = 'Choose a PNG, JPEG, WebP or SVG up to 4 MB.';
    return;
  }
  void refresh({ kind, file });
}
</script>
<template>
  <SettingsSection variant="card" title="Brand library" :heading-level="4">
    <AcornStack>
      <LoadingStatus v-if="busy" message="Updating brand library…" />
      <AcornInlineAlert v-if="error" tone="critical"
        ><div data-acorn-inline-alert-message>{{ error }}</div>
        <AcornButton variant="secondary" size="sm"
          ><button type="button" @click="refresh()">Reload library</button></AcornButton
        >
      </AcornInlineAlert>
      <div data-acorn-settings-rows>
        <div v-for="(name, kind) in groups" :key="kind">
          <div class="media-row">
            <AcornHeading size="sm"
              ><h5>{{ name }}</h5></AcornHeading
            >
            <div class="upload">
              <AcornFileUpload
                variant="button"
                label="Upload"
                @file-upload-select-request="attach(kind, $event.detail.files)"
              >
                <input
                  type="file"
                  data-acorn-file-upload-input
                  data-acorn-control-size="sm"
                  :accept="
                    kind === 'presentations' || kind === 'templates'
                      ? '.pptx'
                      : kind === 'fonts'
                        ? '.ttf,.otf'
                        : formats.join(',')
                  "
                  :aria-label="'Upload ' + name"
                  :disabled="busy || disabled"
                />
              </AcornFileUpload>
            </div>
          </div>
          <div v-for="file in files.filter((f) => f.startsWith(kind + '/'))" :key="file" class="media-row">
            <AcornText size="sm"
              ><span>{{ label(file) }}</span></AcornText
            >
            <BrandRemoveAction
              :label="'Remove ' + label(file)"
              :disabled="busy || disabled"
              @remove="removal = { file, source: $event }"
            />
          </div>
        </div>
      </div>
    </AcornStack>
  </SettingsSection>
  <Teleport to="body">
    <AcornConfirmationDialog
      :open="!!removal || !!pendingUpload"
      :final-focus-element="removal?.source"
      @confirmation-action="decide($event.detail.action === 'confirm')"
    >
      <section data-acorn-confirmation-dialog-content>
        <header>
          <AcornHeading size="sm"
            ><h2 data-acorn-confirmation-dialog-title>
              {{
                pendingUpload
                  ? 'Upload ' + (pendingUpload.kind === 'fonts' ? 'font' : 'presentation')
                  : removeLabel
              }}?
            </h2></AcornHeading
          >
        </header>
        <div data-acorn-confirmation-dialog-body>
          <AcornBox>
            <AcornText size="sm"
              ><p data-acorn-confirmation-dialog-message>
                <template v-if="pendingUpload"
                  >Confirm you have permission to share “{{ pendingUpload.file.name }}” with this workspace
                  and use it in presentations.
                  <template v-if="pendingUpload.kind === 'templates'"
                    >Agents can reuse slide content and embedded artwork. Only upload templates cleared for
                    reuse.</template
                  ></template
                ><template v-else
                  >Remove “{{ removal && label(removal.file) }}” from the brand library?</template
                >
              </p></AcornText
            >
          </AcornBox>
        </div>
        <footer>
          <AcornStack direction="inline">
            <AcornButton variant="secondary" size="sm"
              ><button type="button" data-acorn-confirmation-dialog-cancel>Cancel</button></AcornButton
            >
            <AcornButton :variant="pendingUpload ? 'primary' : 'destructive'" size="sm"
              ><button type="button" data-acorn-confirmation-dialog-confirm>
                {{ pendingUpload ? 'Upload' : 'Remove' }}
              </button></AcornButton
            >
          </AcornStack>
        </footer>
      </section>
    </AcornConfirmationDialog>
  </Teleport>
</template>
<style scoped>
.media-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 0.5rem;
  overflow-wrap: anywhere;
}
.upload {
  flex: none;
}
/* This button has no file list. Let its label set the intrinsic width. */
.upload :deep([data-acorn-file-upload-owned]) {
  container-type: normal;
}
</style>
