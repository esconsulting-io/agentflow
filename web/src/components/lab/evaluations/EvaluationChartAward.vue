<script setup lang="ts">
import { computed, ref, shallowRef, useTemplateRef, watch } from "vue";
import { AcornButton, AcornModelChip, AcornPopover, AcornStack } from "@esconsulting-io/acorn-ui-vue";
import type { ChartDatum, PopoverOpenChangeDetail } from "@esconsulting-io/acorn-ui-vue";
import { AcornText } from "../../AcornTypography";
import AppIcon from "../../AppIcon.vue";
import { scatterMarkerCenter, scatterMarkerSelector } from "./scatter-marker-selection";

interface Point { x: number; y: number }
interface AwardPosition {
  winner: Point;
  trigger: Point;
  ring: boolean;
}

const props = defineProps<{
  data: readonly ChartDatum[];
  winner: ChartDatum;
  model: (id: string) => { model: string | null; label: string; effort?: string };
}>();

const offsets = [{ x: 0, y: -24 }, { x: 27, y: -18 }, { x: -27, y: -18 }, { x: 0, y: 24 }];
const triggerHalfSize = 14;
const markerClearance = 26;
const layer = useTemplateRef<HTMLDivElement>("layer");
const position = shallowRef<AwardPosition>();
const open = ref(false);
let pinned = false;
let closeTimer: ReturnType<typeof setTimeout> | undefined;

const coincident = computed(() => props.data.filter(point => point.id !== props.winner.id &&
  point.x === props.winner.x && point.values.accuracy === props.winner.values.accuracy));
const entries = computed(() => [props.winner, ...coincident.value].map(point => {
  const { model, label, effort } = props.model(point.id);
  return { id: point.id, model, label: effort ? `${label} · ${effort}` : label };
}));
const groupName = computed(() => `${entries.value.length} models at this point`);
const label = computed(() => {
  if (coincident.value.length) return groupName.value;
  return `Best at target: ${entries.value[0]!.label}`;
});
const connector = computed(() => {
  const location = position.value;
  if (!location || location.trigger.x === location.winner.x) return null;
  const { winner, trigger } = location;
  const distance = Math.hypot(trigger.x - winner.x, trigger.y - winner.y);
  const x = (trigger.x - winner.x) / distance;
  const y = (trigger.y - winner.y) / distance;
  return { x1: winner.x + 9 * x, y1: winner.y + 9 * y, x2: trigger.x - 10 * x, y2: trigger.y - 10 * y };
});

watch(layer, (overlay, _, onCleanup) => {
  const chart = overlay?.previousElementSibling;
  const root = chart?.shadowRoot;
  if (!chart || !root) return;
  let frame = 0;
  function measure() {
    if (!chart || !root || !overlay) return;
    const host = chart.getBoundingClientRect();
    const container = overlay.getBoundingClientRect();
    const marks = [...root.querySelectorAll<SVGGraphicsElement>(scatterMarkerSelector)];
    const winner = marks.find(mark => props.data[Number(mark.dataset.chartRow)]?.id === props.winner.id);
    const center = winner && scatterMarkerCenter(winner);
    const graphic = winner?.ownerSVGElement?.getBoundingClientRect();
    if (!center || !graphic || center.x < host.left || center.x > host.right ||
      center.y < Math.max(graphic.top, host.top) || center.y > Math.min(graphic.bottom, host.bottom)) {
      position.value = undefined;
      return;
    }

    const others = marks.filter(mark => mark !== winner).flatMap(mark => {
      const point = scatterMarkerCenter(mark);
      return point ? [point] : [];
    });
    const left = Math.max(graphic.left, host.left), right = Math.min(graphic.right, host.right);
    const trigger = coincident.value.length ? undefined : offsets.map(offset => ({
      x: center.x + offset.x, y: center.y + offset.y,
    })).find(point => point.x - triggerHalfSize >= left && point.x + triggerHalfSize <= right &&
      point.y - triggerHalfSize >= container.top && point.y + triggerHalfSize <= Math.min(graphic.bottom, host.bottom) &&
      others.every(other => Math.abs(other.x - point.x) >= markerClearance || Math.abs(other.y - point.y) >= markerClearance));
    position.value = {
      winner: { x: center.x - container.left, y: center.y - container.top },
      trigger: { x: (trigger ?? center).x - container.left, y: (trigger ?? center).y - container.top },
      ring: !trigger,
    };
  }
  function schedule() {
    cancelAnimationFrame(frame);
    frame = requestAnimationFrame(measure);
  }

  const mutation = new MutationObserver(schedule);
  mutation.observe(root, { childList: true, subtree: true, attributes: true, attributeFilter: ["cx", "cy", "transform", "viewBox"] });
  const resize = new ResizeObserver(schedule);
  resize.observe(chart);
  root.addEventListener("scroll", schedule, { capture: true });
  const stop = watch([() => props.data, () => props.winner.id], schedule, { flush: "post" });
  schedule();
  onCleanup(() => {
    cancelAnimationFrame(frame);
    clearTimeout(closeTimer);
    mutation.disconnect();
    resize.disconnect();
    root.removeEventListener("scroll", schedule, { capture: true });
    stop();
  });
}, { immediate: true, flush: "post" });

function reveal() {
  clearTimeout(closeTimer);
  open.value = true;
}
function hide() {
  clearTimeout(closeTimer);
  pinned = false;
  open.value = false;
}
function leave() {
  clearTimeout(closeTimer);
  if (!pinned) closeTimer = setTimeout(() => { open.value = false; }, 150);
}
function toggle(event: MouseEvent) {
  event.stopImmediatePropagation();
  if (pinned) hide();
  else {
    pinned = true;
    reveal();
  }
}
function dismiss(event: CustomEvent<PopoverOpenChangeDetail>) {
  if (!event.detail.open) hide();
}
watch([() => props.winner.id, () => coincident.value.map(point => point.id).join()], hide);
</script>

<template>
  <div ref="layer" class="award-layer">
    <!-- eslint-disable-next-line vue/no-restricted-html-elements -- Draw a plot connector between measured coordinates. -->
    <svg v-if="connector" class="award-connector" aria-hidden="true">
      <line v-bind="connector" stroke="var(--acorn-app-secondary-foreground)" />
    </svg>
    <div v-if="position" class="award-anchor" :style="{ left: `${position.trigger.x}px`, top: `${position.trigger.y}px` }">
      <AcornPopover :open="open" controlled open-focus="preserve" placement="top-end" @popover-open-change="dismiss">
        <AcornButton variant="ghost" size="icon-sm">
          <button type="button" data-acorn-popover-trigger :aria-label="label"
            @pointerenter="event => { if (event.pointerType === 'mouse') reveal(); }" @pointerleave="leave"
            @focus="event => { if ((event.currentTarget as HTMLElement).matches(':focus-visible')) reveal(); }"
            @blur="leave" @click.capture="toggle">
            <AppIcon :name="position.ring ? 'chart.award-ring' : 'chart.best-at-target'" :class="{ 'award-ring': position.ring }" data-acorn-button-icon="start" />
          </button>
        </AcornButton>
        <div data-acorn-popover-content :aria-label="coincident.length ? groupName : 'Best at target'" hidden
          @pointerenter="reveal" @pointerleave="leave">
          <AcornStack gap="xs">
            <AcornText size="sm" tone="secondary"><span>{{ coincident.length ? "Models at this point" : "Best at target" }}</span></AcornText>
            <ul class="award-models">
              <li v-for="entry in entries" :key="entry.id" class="award-model">
                <AppIcon v-if="entry.id === winner.id" name="chart.best-at-target" />
                <AcornModelChip v-if="entry.model" :model="entry.model" :label="entry.label"
                  presentation="inline" size="sm" />
                <AcornText v-else size="sm"><span>{{ entry.label }}</span></AcornText>
                <AcornText v-if="coincident.length && entry.id === winner.id" size="sm" tone="secondary"><span>Best at target</span></AcornText>
              </li>
            </ul>
          </AcornStack>
        </div>
      </AcornPopover>
    </div>
  </div>
</template>

<style scoped>
.award-layer { position: absolute; inset: 0; pointer-events: none; }
.award-connector {
  position: absolute;
  inset: 0;
  inline-size: 100%;
  block-size: 100%;
  pointer-events: none;
}
.award-anchor { position: absolute; transform: translate(-50%, -50%); z-index: 1; pointer-events: auto; }
.award-ring { transform: scale(1.4); }
.award-models { display: grid; gap: var(--acorn-space-xs); padding: 0; margin: 0; list-style: none; }
.award-model { display: flex; align-items: center; flex-wrap: wrap; gap: var(--acorn-space-xs); }
</style>
