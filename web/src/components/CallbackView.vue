<script setup lang="ts">
import { AcornHeading, AcornText } from "./AcornTypography";
import { nextTick, ref, watch } from "vue";
import { AcornAvatar, AcornBox, AcornLoadingIndicator, AcornStack } from "@esconsulting-io/acorn-ui-vue";
import AppIcon from "./AppIcon.vue";

const props = defineProps<{ pending: boolean }>();
const heading = ref<HTMLHeadingElement | null>(null);
watch(() => props.pending, async (pending) => {
  if (!pending) {
    await nextTick();
    heading.value?.focus();
  }
}, { immediate: true });
</script>

<template>
  <main class="callback-page" aria-labelledby="callback-title">
    <AcornBox class="callback-content">
      <AcornStack>
        <div class="product-identity" aria-label="AgentFlow Admin">
          <AcornAvatar name="AgentFlow" initials="A" aria-hidden="true" />
          <AcornText><span>AgentFlow Admin</span></AcornText>
        </div>
        <section :aria-busy="pending" aria-labelledby="callback-title" data-testid="callback-card">
          <AcornStack align="start">
            <span aria-hidden="true"><AcornLoadingIndicator v-if="pending" variant="spinner" /><AppIcon v-else name="status.success" /></span>
            <AcornText size="sm" tone="secondary"><span>{{ pending ? "SECURE SIGN-IN" : "SIGN-IN COMPLETE" }}</span></AcornText>
            <AcornHeading><h1 id="callback-title" ref="heading" tabindex="-1">{{ pending ? "Finishing sign-in…" : "You're signed in" }}</h1></AcornHeading>
            <AcornText :role="pending ? 'status' : undefined"><p>{{ pending ? "Please wait while we complete your sign-in." : "Your account is signed in to AgentFlow." }}</p></AcornText>
            <AcornText size="sm" tone="secondary"><p><AppIcon name="status.secure" /> {{ pending ? "Keep this window open." : "Your workspace access still needs to be confirmed." }}</p></AcornText>
          </AcornStack>
        </section>
        <AcornText size="sm" tone="secondary"><p>AgentFlow administration</p></AcornText>
      </AcornStack>
    </AcornBox>
  </main>
</template>

<style scoped>
.callback-page { display: grid; inline-size: 100%; block-size: 100%; overflow: auto; place-items: center; }
.callback-content { box-sizing: border-box; inline-size: 100%; max-inline-size: 420px; }
.product-identity { display: flex; align-items: center; gap: var(--acorn-space-sm); }
</style>
