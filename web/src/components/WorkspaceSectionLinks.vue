<script setup lang="ts">
import { AcornNavigation } from "@esconsulting-io/acorn-ui-vue";
import type { WorkspacePage } from "../lib/workspace-navigation";
import AppIcon from "./AppIcon.vue";

defineProps<{
  pages: readonly WorkspacePage[];
  activePage?: string;
  label: string;
  link: (path: string) => string;
}>();
defineEmits<{
  navigate: [event: MouseEvent, path: string];
  prefetch: [path: string];
  "prefetch-cancel": [path: string];
}>();
</script>

<template>
  <AcornNavigation>
    <nav :aria-label="label">
      <div data-acorn-navigation-primary>
        <ul>
          <li v-for="page in pages" :key="page.id">
            <a :href="link(page.path)" :aria-current="activePage === page.id ? 'page' : undefined"
              @pointerenter="activePage !== page.id && $emit('prefetch', page.path)"
              @focusin="activePage !== page.id && $emit('prefetch', page.path)"
              @pointerleave="$emit('prefetch-cancel', page.path)"
              @focusout="$emit('prefetch-cancel', page.path)"
              @click="$emit('prefetch-cancel', page.path); $emit('navigate', $event, page.path)">
              <span data-acorn-navigation-icon><AppIcon :name="page.icon" /></span>
              <span data-acorn-navigation-label>{{ page.label }}</span>
            </a>
          </li>
        </ul>
      </div>
    </nav>
  </AcornNavigation>
</template>
