<script setup lang="ts">
import { computed, ref } from 'vue';
import AppIcon from './AppIcon.vue';
import type { AppIconName } from '../lib/icons';
import { recordIconColor, resolveRecordIcon, type RecordIconFields } from '../lib/record-icons';
import { useTenantIconImages } from '../composables/tenant-icons';
import { isTenantIcon } from '../lib/tenant-icons';

const props = defineProps<{ record?: RecordIconFields | null; fallback?: AppIconName }>();
const failedImage = ref<string | null>(null);
const asset = computed(() => [props.record?.iconDisplay, props.record?.icon].find(isTenantIcon));
const images = useTenantIconImages(() => asset.value ? [asset.value] : []);
const graphic = computed(() => {
  const url = asset.value && images.value[asset.value];
  if (url && failedImage.value !== url) return { kind: 'image' as const, url };
  return resolveRecordIcon(props.record ?? {}, props.fallback, failedImage.value);
});
const color = computed(() => recordIconColor(props.record?.iconColor));
</script>

<template>
  <span class="record-icon" aria-hidden="true" :style="{ color }" :data-record-icon="graphic.kind === 'outline' ? graphic.name : graphic.kind">
    <img v-if="graphic.kind === 'image'" :src="graphic.url" alt="" draggable="false" referrerpolicy="no-referrer" @error="failedImage = graphic.kind === 'image' ? graphic.url : null" />
    <span v-else-if="graphic.kind === 'emoji'">{{ graphic.text }}</span>
    <AppIcon v-else :name="fallback ?? 'page.agents'" :icon="graphic.name" />
  </span>
</template>

<style scoped>
.record-icon { display: inline-flex; flex: 0 0 auto; align-items: center; justify-content: center; inline-size: 1em; block-size: 1em; }
.record-icon > * { display: block; inline-size: 100%; block-size: 100%; }
.record-icon > img { object-fit: contain; }
</style>
