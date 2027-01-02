<script setup lang="ts">
import { computed, inject, ref, watch } from "vue";
import { AcornBreadcrumb, AcornButton, AcornMainWorkArea, AcornSurfaceHeader } from "@es-agentflow/acorn-ui-vue";
import type { AcornMainWorkAreaRef } from "@es-agentflow/acorn-ui-vue";
import type { AppIconName } from "../lib/icons";
import { sectionWidthKey, type WorkspacePage, type WorkspaceSectionShell } from "../lib/workspace-navigation";
import { AcornHeading, AcornText } from "./AcornTypography";
import AppIcon from "./AppIcon.vue";
import WorkspaceSectionLinks from "./WorkspaceSectionLinks.vue";

const props = withDefaults(defineProps<{
  shell: WorkspaceSectionShell;
  view: { label: string; icon: AppIconName };
  activePage: string;
  link: (path: string) => string;
  navigationPages?: readonly WorkspacePage[];
  navigationLabel?: string;
  menuOpen: boolean;
  compact?: boolean;
  headingId?: string;
  breadcrumb?: { label: string; href: string; titleInPage?: boolean };
  mainContentScroll?: "auto" | "none";
}>(), { compact: undefined, mainContentScroll: "auto", navigationLabel: "Area pages" });
defineEmits<{
  navigate: [event: MouseEvent, path: string];
  prefetch: [path: string];
  "prefetch-cancel": [path: string];
  "open-navigation": [button: HTMLButtonElement];
  "navigate-parent": [event: MouseEvent];
}>();

const layout = ref<AcornMainWorkAreaRef | null>(null);
const heading = ref<HTMLElement | null>(null);
const sectionWidth = inject(sectionWidthKey, null);
const measuredWidth = ref(Infinity);
const width = computed(() => sectionWidth?.value ?? measuredWidth.value);
const compactNavigation = computed(() => props.compact ?? width.value < 960);
const backOnly = computed(() => props.breadcrumb?.titleInPage && width.value < 480);

watch([() => layout.value?.element, () => props.compact], ([element, compact], _, onCleanup) => {
  if (!element || compact !== undefined) return;
  const measure = (width: number) => { if (width) measuredWidth.value = width; };
  measure(element.getBoundingClientRect().width);
  const observer = new ResizeObserver(([entry]) => measure(entry.contentRect.width));
  observer.observe(element);
  onCleanup(() => observer.disconnect());
}, { flush: "post" });

defineExpose({ headingElement: () => heading.value });
</script>

<template>
  <AcornMainWorkArea width="full" inset="none" :id="shell.id" ref="layout" :variant="shell.type" :data-composition-type="shell.type"
    :section-navigation-hidden="compactNavigation" landmark="embedded" :main-content-scroll="mainContentScroll">
    <template #navigation-header>
      <AcornSurfaceHeader class="agents-section-header"><AcornHeading size="sm" slot="heading"><h2>{{ shell.label }}</h2></AcornHeading></AcornSurfaceHeader>
    </template>
    <template #section-navigation>
      <slot name="section-navigation">
        <aside class="agents-section-navigation">
          <div class="agents-section-navigation-content">
            <WorkspaceSectionLinks class="agents-section-links" :pages="navigationPages ?? shell.pages"
              :active-page="activePage" :label="navigationLabel" :link="link"
              @navigate="(event, path) => $emit('navigate', event, path)"
              @prefetch="path => $emit('prefetch', path)"
              @prefetch-cancel="path => $emit('prefetch-cancel', path)" />
          </div>
        </aside>
      </slot>
    </template>
    <template #surface-header>
      <AcornSurfaceHeader class="agents-page-header" :breadcrumbs="Boolean(breadcrumb)" :action-layout="breadcrumb?.titleInPage ? 'responsive' : 'inline'">
        <div :slot="breadcrumb ? 'breadcrumbs' : 'heading'" class="agents-header-identity">
          <AcornButton v-if="compactNavigation" variant="ghost" size="sm">
            <button type="button" aria-label="Open navigation" :aria-expanded="menuOpen" aria-controls="agents-mobile-navigation"
              @click="$emit('open-navigation', $event.currentTarget as HTMLButtonElement)">
              <AppIcon name="navigation.menu" data-acorn-button-icon="start" />
            </button>
          </AcornButton>
          <AcornBreadcrumb v-if="breadcrumb" :variant="backOnly ? 'back' : 'path'">
            <nav aria-label="Breadcrumb">
              <ol role="list">
                <li v-if="backOnly">
                  <AcornButton variant="ghost" size="icon-sm">
                    <a :href="breadcrumb.href" :aria-label="breadcrumb.label" @click="$emit('navigate-parent', $event)">
                      <AppIcon name="action.back" data-acorn-button-icon="start" />
                    </a>
                  </AcornButton>
                </li>
                <li v-else><a :href="breadcrumb.href" @click="$emit('navigate-parent', $event)"><AcornText size="md"><span>{{ breadcrumb.label }}</span></AcornText></a></li>
                <li aria-current="page">
                  <AcornHeading size="sm">
                    <component :is="headingId ? 'h1' : 'h2'" :id="headingId" ref="heading"
                      :role="breadcrumb.titleInPage ? 'presentation' : undefined" :tabindex="headingId ? -1 : undefined">
                      <AppIcon :name="view.icon" data-acorn-heading-icon /><span>{{ view.label }}</span>
                    </component>
                  </AcornHeading>
                </li>
              </ol>
            </nav>
          </AcornBreadcrumb>
          <AcornHeading v-else size="sm">
            <component :is="headingId ? 'h1' : 'h2'" :id="headingId" ref="heading" :tabindex="headingId ? -1 : undefined">
              <AppIcon :name="view.icon" data-acorn-heading-icon /><span>{{ view.label }}</span>
            </component>
          </AcornHeading>
        </div>
        <template v-if="$slots['view-actions']" #actions><slot name="view-actions" /></template>
      </AcornSurfaceHeader>
    </template>
    <template #main-content><slot name="main-content" /></template>
  </AcornMainWorkArea>
</template>
