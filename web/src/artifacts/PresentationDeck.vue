<script setup lang="ts">
import type { LoadBrandFonts } from '../lib/brand-fonts';
import { computed, onBeforeUnmount, h, nextTick, ref, shallowRef, watch, watchEffect } from 'vue';
import {
  AcornButton,
  AcornCard,
  AcornDisclosure,
  AcornInlineAlert,
  AcornPopover,
  AcornStack,
  AcornText,
  AcornTooltip,
} from '@es-agentflow/acorn-ui-vue';
import { artifactLoading, registerPdfReader, type NativeSlideSource } from '@es-agentflow/acorn-ui-elements';
import AppIcon from '../components/AppIcon.vue';
import { type ResolveFigure, type Deck } from './deck';

const props = defineProps<{
  value: Deck;
  loadBrandFonts?: LoadBrandFonts;
  resolveFigure?: ResolveFigure;
  headerActions?: HTMLElement;
}>();
watchEffect((cleanup) => {
  const header = props.headerActions;
  if (!header) return;
  header.hidden = false;
  cleanup(() => {
    header.hidden = true;
  });
});
const root = ref<HTMLElement>();
const toolbarHost = ref<HTMLElement>();
const compact = ref(true);
watchEffect((cleanup) => {
  if (!root.value) return;
  const observer = new ResizeObserver(([entry]) => {
    compact.value = entry.contentRect.width < 640;
  });
  observer.observe(root.value);
  cleanup(() => observer.disconnect());
});
const visible = shallowRef(props.value);
const presentButton = ref<HTMLButtonElement>();
const selected = ref(visible.value.document.slides[0].id);
const index = computed(() =>
  Math.max(
    0,
    visible.value.document.slides.findIndex((s) => s.id === selected.value),
  ),
);
const current = computed(() => visible.value.document.slides[index.value]);
registerPdfReader();
const presenting = ref(false);
const rendered = shallowRef<Awaited<ReturnType<typeof import('./presentation-engine').prepare>>>();
onBeforeUnmount(() => rendered.value?.dispose());
const retry = ref(0);
const loading = ref(false);
const failed = ref(false);
const failures = computed(() => rendered.value?.failures ?? []);
const canRetry = computed(() => failed.value || failures.value.some((f) => f.retryable));
function showPreview(el: unknown) {
  if (el instanceof HTMLElement && !el.firstChild) el.append(artifactLoading(el.ownerDocument, 'deck'));
}
watch(
  [() => props.value, retry],
  async ([deck, attempt], [, lastAttempt], cleanup) => {
    const controller = new AbortController();
    cleanup(() => controller.abort());
    const retrying = attempt > 0 && attempt !== lastAttempt;
    loading.value = true;
    failed.value = false;
    try {
      const { prepare } = await import('./presentation-engine');
      const loaded = await prepare(deck, props.resolveFigure!, controller.signal, props.loadBrandFonts);
      if (controller.signal.aborted) {
        loaded.dispose();
        return;
      }
      rendered.value?.dispose();
      visible.value = deck;
      rendered.value = loaded;
    } catch (cause) {
      if (controller.signal.aborted) return;
      console.error('Presentation rendering failed', cause);
      failed.value = true;
    }
    loading.value = false;
    if (retrying) {
      await nextTick();
      root.value?.focus({ preventScroll: true });
    }
  },
  { immediate: true },
);
const source = computed<NativeSlideSource>(() => {
  const deck = visible.value;
  const loaded = rendered.value!;
  return {
    count: deck.document.slides.length,
    draw(ctx, page) {
      ctx.drawImage(loaded.pages[page - 1], 0, 0, ctx.canvas.width, ctx.canvas.height);
      return loaded.labels[page - 1];
    },
  };
});
const Reader = () =>
  h('acorn-pdf-reader', {
    class: 'reader',
    '.value': {
      id: 'deck',
      label: visible.value.title,
      source: source.value,
      itemKind: 'slide',
      toolbarHost: toolbarHost.value,
      fitPage: true,
      showThumbnails: true,
      initialPage: index.value + 1,
    },
    onAcornSlideChange: (event: CustomEvent<{ page: number }>) => go(event.detail.page - 1),
  });
function drawStage(el: unknown) {
  if (!(el instanceof HTMLCanvasElement)) return;
  const context = el.getContext('2d')!;
  el.setAttribute('aria-label', source.value.draw(context, index.value + 1));
}

const busy = ref(false);
const error = ref('');

function go(to: number) {
  const slide = visible.value.document.slides[to];
  if (slide) selected.value = slide.id;
}
function navigate(event: KeyboardEvent) {
  if (event.altKey || event.metaKey || event.ctrlKey) return;
  if (event.key === 'Tab' && !controlsVisible.value && !root.value?.contains(document.activeElement)) {
    event.preventDefault();
    revealControls();
    void nextTick(() => exitButton.value?.focus());
    return;
  }
  const keys: Record<string, number> = {
    PageUp: index.value - 1,
    PageDown: index.value + 1,
    ArrowLeft: index.value - 1,
    ArrowRight: index.value + 1,
    Home: 0,
    End: visible.value.document.slides.length - 1,
  };
  if (!Object.hasOwn(keys, event.key)) return;
  event.preventDefault();
  event.stopPropagation();
  go(keys[event.key]);
}

const exitButton = ref<HTMLButtonElement>();
const controlsVisible = ref(false);
let hideTimer: ReturnType<typeof setTimeout>;
function revealControls() {
  if (!presenting.value) return;
  controlsVisible.value = true;
  clearTimeout(hideTimer);
  hideTimer = setTimeout(() => {
    controlsVisible.value = false;
  }, 2200);
}
watch(presenting, (active, _, cleanup) => {
  if (!active) {
    void nextTick(() => presentButton.value?.focus({ preventScroll: true }));
    return;
  }
  document.addEventListener('keydown', navigate);
  revealControls();
  cleanup(() => {
    clearTimeout(hideTimer);
    document.removeEventListener('keydown', navigate);
  });
});
async function present() {
  error.value = '';
  try {
    await root.value!.requestFullscreen();
  } catch {
    error.value = 'Full screen is unavailable in this window.';
  }
}
async function download() {
  if (busy.value || !rendered.value) return;
  error.value = '';
  busy.value = true;
  try {
    await rendered.value.download();
  } catch {
    error.value = 'Couldn’t download the presentation. Try downloading again.';
  } finally {
    busy.value = false;
  }
}
</script>

<template>
  <Teleport v-if="headerActions" :to="headerActions">
    <div class="actions">
      <template v-if="rendered && !presenting">
        <AcornPopover v-if="compact" placement="bottom-end">
          <AcornButton size="sm" variant="ghost">
            <button type="button" data-acorn-popover-trigger aria-label="Slide controls">
              {{ index + 1 }} / {{ visible.document.slides.length }}
              <AppIcon name="action.dropdown" data-acorn-button-icon="end" />
            </button>
          </AcornButton>
          <div data-acorn-popover-content aria-label="Slide controls" hidden>
            <div ref="toolbarHost" />
          </div>
        </AcornPopover>
        <div v-else ref="toolbarHost" />
      </template>
      <AcornTooltip>
        <AcornButton size="icon-sm" variant="ghost" :loading="busy"
          ><button
            type="button"
            aria-label="Download PowerPoint"
            :disabled="busy || loading || failures.length > 0 || !rendered"
            @click="download"
          >
            <AppIcon name="action.download" data-acorn-button-icon="start" /></button
        ></AcornButton>
        <template #content>Download PowerPoint</template>
      </AcornTooltip>
      <AcornTooltip>
        <AcornButton size="icon-sm" variant="ghost">
          <button
            ref="presentButton"
            type="button"
            aria-label="Present"
            :disabled="!rendered"
            @click="present"
          >
            <AppIcon name="action.present" data-acorn-button-icon="start" />
          </button>
        </AcornButton>
        <template #content>Present</template>
      </AcornTooltip>
    </div>
  </Teleport>
  <section
    ref="root"
    class="deck"
    tabindex="-1"
    aria-label="Presentation slides"
    @pointermove="revealControls"
    @pointerdown="revealControls"
    @fullscreenchange="presenting = root?.ownerDocument.fullscreenElement === root"
  >
    <AcornStack gap="sm">
      <AcornInlineAlert v-if="error" tone="critical" announcement="assertive"
        ><div data-acorn-inline-alert-message>{{ error }}</div></AcornInlineAlert
      >
      <AcornInlineAlert
        v-if="(failed || failures.length) && !presenting"
        tone="critical"
        announcement="assertive"
        actions-layout="inline"
      >
        <div data-acorn-inline-alert-message>
          {{
            failed
              ? 'Couldn’t load the presentation.'
              : canRetry
                ? 'Couldn’t load all figures.'
                : 'Some figures are unavailable.'
          }}
        </div>
        <div v-if="canRetry" data-acorn-inline-alert-actions>
          <AcornButton size="sm" variant="secondary" :loading="loading"
            ><button type="button" :disabled="loading" @click="retry++">Retry</button></AcornButton
          >
        </div>
      </AcornInlineAlert>
      <div v-if="!rendered && !failed" :ref="showPreview" />
      <Reader v-else-if="rendered && !presenting" />
      <canvas
        :key="current.id"
        v-else-if="rendered"
        :ref="drawStage"
        class="frame"
        role="img"
        width="1920"
        height="1080"
      />
      <AcornCard v-if="presenting" v-show="controlsVisible">
        <div class="nav">
          <AcornButton v-if="presenting" variant="ghost" size="sm"
            ><button ref="exitButton" type="button" @click="root?.ownerDocument.exitFullscreen()">
              Exit
            </button></AcornButton
          >
          <div v-if="visible.document.slides.length > 1" class="controls">
            <AcornButton variant="ghost" size="icon-sm"
              ><button type="button" aria-label="Previous slide" :disabled="!index" @click="go(index - 1)">
                <AppIcon name="action.back" data-acorn-button-icon="start" /></button
            ></AcornButton>
            <AcornText tone="secondary"
              ><span aria-live="polite"
                >{{ index + 1 }} / {{ visible.document.slides.length }}</span
              ></AcornText
            >
            <AcornButton variant="ghost" size="icon-sm"
              ><button
                type="button"
                aria-label="Next slide"
                :disabled="index === visible.document.slides.length - 1"
                @click="go(index + 1)"
              >
                <AppIcon name="action.continue" data-acorn-button-icon="start" /></button
            ></AcornButton>
          </div>
        </div>
      </AcornCard>
      <AcornDisclosure
        v-if="current.notes && !presenting"
        :key="current.id"
        label="Speaker notes"
        size="sm"
        content-gap="--acorn-space-sm"
        content-alignment="edge"
      >
        <AcornText
          ><span class="notes">{{ current.notes }}</span></AcornText
        >
      </AcornDisclosure>
    </AcornStack>
  </section>
</template>

<style scoped>
.deck {
  min-inline-size: 0;
  inline-size: 100%;
}
.deck:fullscreen {
  display: grid;
  align-content: center;
  background: var(--acorn-color-surface);
}
.deck:fullscreen .frame {
  inline-size: min(100vw, calc(100dvh * 16 / 9));
  margin-inline: auto;
}
.deck:fullscreen .nav {
  position: fixed;
  bottom: 1rem;
  left: 50%;
  transform: translateX(-50%);
  background: var(--acorn-color-surface);
}
.reader {
  block-size: clamp(22rem, calc(100dvh - 174px), 56rem);
}
.frame {
  display: block;
  inline-size: 100%;
  aspect-ratio: 16/9;
}
.nav,
.controls,
.actions {
  display: flex;
  align-items: center;
  gap: var(--acorn-space-xs);
}
.nav {
  gap: var(--acorn-space-lg);
}
.controls {
  margin-inline-start: auto;
}
.notes {
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}
</style>
