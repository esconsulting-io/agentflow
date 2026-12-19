<script setup lang="ts">
import { computed } from 'vue';

const props = defineProps<{ name: string; folder?: boolean }>();
const extension = computed(() => {
  const separator = Math.max(props.name.lastIndexOf('/'), props.name.lastIndexOf('\\'));
  const dot = props.name.lastIndexOf('.');
  const suffix = props.name.slice(dot);
  return !props.folder && dot > separator + 1 && suffix.length > 1 && !/\s/u.test(suffix) ? suffix : '';
});
const stem = computed(() => props.name.slice(0, props.name.length - extension.value.length));
</script>

<template>
  <span class="skill-filename" :dir="extension ? 'ltr' : undefined" :title="name">
    <bdi class="skill-filename-stem">{{ stem }}</bdi><bdi v-if="extension">{{ extension }}</bdi>
  </span>
</template>

<style scoped>
.skill-filename {
  display: inline-grid;
  grid-template-columns: minmax(1ch, auto) max-content;
  min-inline-size: 0;
  max-inline-size: 100%;
  overflow: hidden;
  vertical-align: top;
  white-space: nowrap;
}

.skill-filename-stem {
  overflow: hidden;
  text-overflow: ellipsis;
}
</style>
