<script setup lang="ts">
import synclyMarkUrl from "../../../src/assets/syncly-mark.svg";
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from "vue";
import {
  AcornAppLayout, AcornBox, AcornButton, AcornDrawer,
  AcornEmptyState, AcornMainWorkArea, AcornStack, AcornSurfaceHeader,
} from "@esconsulting-io/acorn-ui-vue";
import type { DrawerOpenChangeDetail } from "@esconsulting-io/acorn-ui-vue";
import ShellNavigation from "./ShellNavigation.vue";
import AppIcon from "../../../src/components/AppIcon.vue";
import ScopeSwitcher from "./ScopeSwitcher.vue";
import { homePath, resolvePath } from "./navigation";
import { initialContext } from "./scope-fixtures";

if (window.location.pathname === "/") window.history.replaceState(null, "", homePath);
const pathname = ref(window.location.pathname);
const administrator = ref(true);
const activeContext = ref(initialContext());
const collapsed = ref(true);
const menuOpen = ref(false);
const title = ref<HTMLHeadingElement | null>(null);
const menuButton = ref<HTMLButtonElement | null>(null);
const drawerReturnFocus = ref<HTMLElement | null>(null);
const route = computed(() => resolvePath(pathname.value, administrator.value));
const currentArea = computed(() => route.value?.area ?? null);
const currentPage = computed(() => route.value?.page ?? null);
const pageTitle = computed(() => !route.value ? "Page not found" : route.value.denied ? "Access unavailable" : route.value.page.label);
const isNarrow = window.matchMedia("(max-width: 960px)");
const narrow = ref(isNarrow.matches);

async function showRoute(focus = true) {
  pathname.value = window.location.pathname;
  document.title = `${pageTitle.value} · AgentFlow preview`;
  await nextTick();
  if (focus) title.value?.focus({ preventScroll: true });
}

function navigate(event: MouseEvent, path: string) {
  if (event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
  event.preventDefault();
  if (window.location.pathname !== path || window.location.search || window.location.hash) {
    window.history.pushState(null, "", path);
  }
  drawerReturnFocus.value = title.value;
  menuOpen.value = false;
  void showRoute();
}

function onDrawerChange(event: CustomEvent<DrawerOpenChangeDetail>) {
  menuOpen.value = event.detail.open;
}

function openMenu() {
  drawerReturnFocus.value = menuButton.value;
  menuOpen.value = true;
}

const onPopState = () => { menuOpen.value = false; void showRoute(); };
const onResize = () => {
  narrow.value = isNarrow.matches;
  if (!isNarrow.matches && menuOpen.value) {
    drawerReturnFocus.value = title.value;
    menuOpen.value = false;
    void nextTick(() => title.value?.focus({ preventScroll: true }));
  }
};
watch(administrator, () => { document.title = `${pageTitle.value} · AgentFlow preview`; });
onMounted(() => {
  window.addEventListener("popstate", onPopState);
  isNarrow.addEventListener("change", onResize);
  void showRoute(false);
});
onBeforeUnmount(() => {
  window.removeEventListener("popstate", onPopState);
  isNarrow.removeEventListener("change", onResize);
});
</script>

<template>
  <div class="preview-frame">
    <aside class="preview-toolbar" aria-label="Preview controls">
      <span><strong>App shell</strong><span class="toolbar-detail"> · Navigation preview</span></span>
      <label class="role-control">Preview role
        <select v-model="administrator" aria-label="Preview role">
          <option :value="true">Administrator</option>
          <option :value="false">Member</option>
        </select>
      </label>
    </aside>

    <a href="#page-title" class="skip-link" @click.prevent="title?.focus()">Skip to content</a>

    <AcornAppLayout class="shell-layout">
      <ShellNavigation slot="application-navigation" class="application-navigation" region="primary" :current-area="currentArea" :current-page="currentPage" :administrator="administrator" :collapsed="collapsed" @navigate="navigate">
        <template #heading>
            <a :href="homePath" class="brand" aria-label="AgentFlow home" @click="navigate($event, homePath)">
              <img data-acorn-navigation-logo :src="synclyMarkUrl" width="28" height="28" alt="" />
              <span data-acorn-navigation-label class="brand-name">AgentFlow<span>Admin</span></span>
            </a>
        </template>
        <template #custom>
          <div v-if="!collapsed" class="workspace-context">
            <strong>Demo workspace</strong>
            <ScopeSwitcher v-if="!narrow" v-model="activeContext" />
          </div>
        </template>
        <template #bottom>
            <div data-acorn-navigation-utilities>
              <ScopeSwitcher v-if="collapsed && !narrow" v-model="activeContext" compact />
              <span data-acorn-navigation-utility role="img" aria-label="Local preview" title="Local preview"><span data-acorn-navigation-icon><AppIcon name="status.info" /></span></span>
            </div>
            <button type="button" data-acorn-navigation-toggle :aria-label="collapsed ? 'Expand navigation' : 'Collapse navigation'" :title="collapsed ? 'Expand navigation' : 'Collapse navigation'" :aria-expanded="!collapsed" @click="collapsed = !collapsed"></button>
        </template>
      </ShellNavigation>

      <AcornMainWorkArea class="work-area" landmark="embedded">
        <aside v-if="currentArea" slot="section-navigation" class="section-navigation">
          <AcornSurfaceHeader>
            <h2 slot="heading"><AppIcon :name="currentArea.icon" /><span>{{ currentArea.label }}</span></h2>
          </AcornSurfaceHeader>
          <ShellNavigation region="section" :current-area="currentArea" :current-page="currentPage" :administrator="administrator" @navigate="navigate" />
        </aside>

        <main class="page" aria-labelledby="page-title">
          <AcornSurfaceHeader class="page-header">
            <div slot="actions" class="mobile-menu">
              <AcornButton variant="ghost" size="sm">
                <button ref="menuButton" type="button" aria-label="Open navigation" aria-controls="mobile-navigation" :aria-expanded="menuOpen" @click="openMenu">
                  <AppIcon name="navigation.menu" data-acorn-button-icon="start" />
                </button>
              </AcornButton>
            </div>
            <h1 id="page-title" ref="title" slot="heading" tabindex="-1">
              <AppIcon :name="!route ? 'action.search' : route.denied ? 'status.secure' : currentPage!.icon" />
              <span>{{ pageTitle }}</span>
            </h1>
          </AcornSurfaceHeader>

          <div class="page-body">
            <AcornBox class="page-inset">
              <AcornStack class="page-content">
                <p v-if="route && !route.denied" class="page-description">{{ currentPage?.description }}</p>
                <div class="placeholder-surface">
                  <div class="placeholder-content">
                    <span class="placeholder-symbol" aria-hidden="true"><AppIcon :name="!route ? 'action.search' : route.denied ? 'status.secure' : currentPage!.icon" /></span>
                    <AcornEmptyState>
                      <template #heading><h2>{{ !route ? "We couldn't find this page" : route.denied ? 'This page is for administrators' : `${currentPage?.label} is coming next` }}</h2></template>
                      <template #description><p>{{ !route ? 'Choose an area from the navigation, or return to Agent Lab.' : route.denied ? 'Choose another page from the navigation to continue.' : 'This is a placeholder for the product area. Use the navigation to explore the app shell.' }}</p></template>
                    </AcornEmptyState>
                    <AcornButton v-if="!route" variant="secondary" size="md">
                      <a :href="homePath" @click="navigate($event, homePath)">Go to Agent Lab<AppIcon name="action.continue" data-acorn-button-icon="end" /></a>
                    </AcornButton>
                    <span v-else-if="!route.denied" class="placeholder-note">Navigation preview</span>
                  </div>
                </div>
              </AcornStack>
            </AcornBox>
          </div>
        </main>
      </AcornMainWorkArea>
    </AcornAppLayout>

    <AcornDrawer class="app-navigation-drawer" :open="menuOpen" controlled size="sm" :final-focus-element="drawerReturnFocus" @drawer-open-change="onDrawerChange">
      <section id="mobile-navigation" data-acorn-drawer-content>
        <header><AcornSurfaceHeader>
          <h2 slot="heading" id="mobile-navigation-title" data-acorn-drawer-title>AgentFlow</h2>
          <div slot="dismiss"><AcornButton variant="ghost" size="sm">
            <button type="button" aria-label="Close navigation" data-acorn-drawer-close @click="menuOpen = false"><AppIcon name="action.close" data-acorn-button-icon="start" /></button>
          </AcornButton></div>
        </AcornSurfaceHeader></header>
        <div data-acorn-drawer-body>
        <AcornBox class="drawer-inset">
          <AcornStack class="drawer-stack">
            <div class="workspace-context"><strong>Demo workspace</strong><ScopeSwitcher v-if="narrow" v-model="activeContext" /></div>
            <div><p class="nav-eyebrow">WORKSPACE</p><ShellNavigation region="primary" :current-area="currentArea" :current-page="currentPage" :administrator="administrator" mobile @navigate="navigate" /></div>
            <div v-if="currentArea"><h3 class="drawer-area-heading">{{ currentArea.label }}</h3><ShellNavigation region="section" :current-area="currentArea" :current-page="currentPage" :administrator="administrator" mobile @navigate="navigate" /></div>
          </AcornStack>
        </AcornBox>
        </div>
      </section>
    </AcornDrawer>
  </div>
</template>
