<script setup lang="ts">
import { AcornNavigation } from "@esconsulting-io/acorn-ui-vue";
import AppIcon from "../../../src/components/AppIcon.vue";
import { areas, pagePath, type ShellArea, type ShellPage } from "./navigation";

defineProps<{
  region: "primary" | "section";
  currentArea: ShellArea | null;
  currentPage: ShellPage | null;
  administrator: boolean;
  collapsed?: boolean;
  mobile?: boolean;
}>();
const emit = defineEmits<{ navigate: [event: MouseEvent, path: string] }>();
</script>

<template>
  <AcornNavigation :collapsed="collapsed" :class="['shell-navigation', region]">
    <nav :aria-label="mobile ? (region === 'primary' ? 'Mobile product areas' : 'Mobile area pages') : (region === 'primary' ? 'Product areas' : 'Area pages')">
      <div v-if="$slots.heading" data-acorn-navigation-header><slot name="heading" /></div>
      <div data-acorn-navigation-primary>
        <ul v-if="region === 'primary'">
          <li v-for="area in areas" :key="area.id">
            <a :href="pagePath(area, area.pages[0]!)" :aria-current="currentArea?.id === area.id ? 'page' : undefined" @click="emit('navigate', $event, pagePath(area, area.pages[0]!))">
              <span data-acorn-navigation-icon><AppIcon :name="area.icon" /></span>
              <span data-acorn-navigation-label>{{ area.label }}</span>
            </a>
          </li>
        </ul>
        <ul v-else-if="currentArea">
          <li v-for="page in currentArea.pages.filter((candidate) => administrator || !candidate.adminOnly)" :key="page.id">
            <a :href="pagePath(currentArea, page)" :aria-current="currentPage?.id === page.id ? 'page' : undefined" @click="emit('navigate', $event, pagePath(currentArea!, page))">
              <span data-acorn-navigation-icon><AppIcon :name="page.icon" /></span>
              <span data-acorn-navigation-label>{{ page.label }}</span>
            </a>
          </li>
        </ul>
      </div>
      <div v-if="$slots.custom && !collapsed" data-acorn-navigation-custom><slot name="custom" /></div>
      <div v-if="$slots.bottom" data-acorn-navigation-footer><slot name="bottom" /></div>
    </nav>
  </AcornNavigation>
</template>
