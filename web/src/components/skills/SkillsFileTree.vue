<script setup lang="ts">
import { computed, nextTick, ref, useId, watch } from 'vue';
import { AcornButton, AcornList } from '@esconsulting-io/acorn-ui-vue';
import AppIcon from '../AppIcon.vue';
import SkillFilename from './SkillFilename.vue';
import { skillsFileNodes, visibleSkillsFiles } from '../../lib/skills-preview';
import type { SkillsFileNode } from '../../lib/skills-preview';
const props = withDefaults(defineProps<{ paths: readonly string[]; selected: string | null; primaryPath?: string; label?: string }>(),
  { label: 'Support files' });
const emit = defineEmits<{ select: [path: string] }>();
defineSlots<{ 'file-actions'?: (props: { path: string }) => unknown }>();
const tree = ref<HTMLElement | null>(null), prefix = useId();
const nodes = computed(() => skillsFileNodes(props.paths, props.primaryPath));
const expanded = ref(new Set<string>()), active = ref('');
watch(nodes, list => { expanded.value = new Set(list.filter(n => n.folder).map(n => n.id));active.value = list.find(node => node.id === `file:${props.selected}`)?.id ?? list[0]?.id ?? ''; }, { immediate: true });
const visible = computed(() => visibleSkillsFiles(nodes.value, expanded.value));
const activeNode = computed(() => visible.value.find(n => n.id === active.value) ?? visible.value[0]);
const itemId = (path: string) => `${prefix}-${encodeURIComponent(path)}`;
function treeItem(node: SkillsFileNode) {
  return {
    id: itemId(node.id),
    role: 'treeitem',
    tabindex: activeNode.value?.id === node.id ? 0 : -1,
    'aria-label': node.label,
    'aria-level': node.depth + 1,
    'aria-expanded': node.folder ? expanded.value.has(node.id) : undefined,
    'aria-selected': node.folder ? undefined : props.selected === node.path,
  };
}
function focusActive() {
  const root = tree.value, node = activeNode.value;
  if (!root || !node) return;
  const button = root.ownerDocument.getElementById(itemId(node.id));
  if (button && root.contains(button)) button.focus({ preventScroll: true });
}
function focusTree(event: FocusEvent) { if (event.target === tree.value) focusActive(); }
function toggle(path: string) { const next = new Set(expanded.value);next.has(path) ? next.delete(path) : next.add(path);expanded.value = next; }
function activate(node: SkillsFileNode) {
  active.value = node.id;
  if (node.folder) toggle(node.id);else emit('select', node.path);
  void nextTick(focusActive);
}
async function key(event: KeyboardEvent) {
  if (!(event.target instanceof HTMLElement) || event.target.getAttribute('role') !== 'treeitem') return;
  const list = visible.value, current = activeNode.value;
  if (!current || !['ArrowDown', 'ArrowUp', 'ArrowLeft', 'ArrowRight', 'Home', 'End', 'Enter', ' '].includes(event.key)) return;
  event.preventDefault();
  const index = list.indexOf(current), move = (to: number) => active.value = list[Math.min(list.length - 1, Math.max(0, to))].id;
  if (event.key === 'ArrowDown') move(index + 1);
  else if (event.key === 'ArrowUp') move(index - 1);
  else if (event.key === 'Home') move(0);
  else if (event.key === 'End') move(list.length - 1);
  else if (event.key === 'ArrowRight' && current.folder) expanded.value.has(current.id) ? move(index + 1) : toggle(current.id);
  else if (event.key === 'ArrowLeft') {
    if (current.folder && expanded.value.has(current.id)) toggle(current.id);
    else if (current.parent) active.value = current.parent;
  } else if (event.key === 'Enter' || event.key === ' ') activate(current);
  await nextTick();focusActive();
}
</script>
<template>
  <div ref="tree" role="tree" :aria-label="label" tabindex="-1" @focus="focusTree" @keydown="key">
    <AcornList><ul role="presentation">
      <li v-for="node in visible" :key="node.id" data-acorn-file-tree-item v-bind="$slots['file-actions'] ? treeItem(node) : { role: 'presentation' }"
        :data-acorn-file-tree-item-actions="!node.folder && $slots['file-actions'] ? '' : undefined">
        <AcornButton class="file-row" data-acorn-file-tree-trigger :variant="!node.folder && selected === node.path ? 'secondary' : 'ghost'" size="sm">
          <button type="button" v-bind="$slots['file-actions'] ? { tabindex: -1, 'aria-label': node.label } : treeItem(node)" @click="activate(node)">
            <AppIcon :name="node.folder ? expanded.has(node.id) ? 'action.dropdown' : 'navigation.expand' : 'page.files'"
              data-acorn-button-icon="start" :style="{ marginInlineStart: `min(50%, calc(var(--acorn-space-md) * ${node.depth}))` }" />
            <SkillFilename class="file-row-label" :name="node.label" :folder="node.folder" />
          </button>
        </AcornButton>
        <slot v-if="!node.folder" name="file-actions" :path="node.path" />
      </li>
    </ul></AcornList>
  </div>
</template>

<style scoped>
.file-row { display: grid; }
.file-row-label { margin-inline-end: auto; text-align: start; }
</style>
