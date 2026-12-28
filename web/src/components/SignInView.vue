<script setup lang="ts">
import { AcornBox, AcornButton, AcornCard, AcornInlineAlert, AcornStack } from "@es-agentflow/acorn-ui-vue";
import markLight from "../assets/acorn-ai-mark.svg";
import markDark from "../assets/acorn-ai-mark-dark.svg";
import { AcornHeading, AcornText } from "./AcornTypography";
import AppIcon from "./AppIcon.vue";

const props = defineProps<{
  loading: boolean;
  pending: boolean;
  available: boolean;
  canRetry: boolean;
  error: string | null;
  product?: string;
}>();
const emit = defineEmits<{ signIn: []; retry: [] }>();

function activate() {
  if (props.loading || props.pending) return;
  if (props.canRetry) emit("retry");
  else if (props.available) emit("signIn");
}
</script>

<template>
  <main class="signin-page" aria-labelledby="signin-title">
    <div class="signin-content">
      <div class="product-identity">
        <img class="signin-mark-light" :src="markLight" width="40" height="40" alt="Acorn" />
        <img class="signin-mark-dark" :src="markDark" width="40" height="40" alt="Acorn" />
        <AcornText><span><strong>{{ product ?? 'AgentFlow Admin' }}</strong></span></AcornText>
      </div>
      <AcornCard body-inset="flush" data-testid="signin-entry">
        <AcornBox inset="xl">
          <div class="signin-panel">
            <AcornHeading class="signin-heading" size="2xl"><h1 id="signin-title">Sign in to AgentFlow</h1></AcornHeading>
            <AcornStack data-testid="signin-actions">
              <AcornInlineAlert v-if="error" tone="critical" announcement="assertive">
                <div data-acorn-inline-alert-message>{{ error }}</div>
              </AcornInlineAlert>
              <AcornButton v-if="available || canRetry || loading" class="signin-action" variant="primary" size="lg" :loading="loading || pending">
                <button type="button" data-testid="signin-start" @click="activate">
                  {{ loading ? "Preparing sign-in…" : pending ? "Opening sign-in…" : canRetry ? "Try again" : "Sign in" }}
                  <AppIcon v-if="available && !pending && !loading" name="action.continue" data-acorn-button-icon="end" />
                </button>
              </AcornButton>
            </AcornStack>
          </div>
        </AcornBox>
      </AcornCard>
    </div>
  </main>
</template>

<style scoped>
.signin-page {
  display: grid;
  box-sizing: border-box;
  block-size: 100%;
  overflow: auto;
  place-items: safe center;
  padding: var(--acorn-space-xl) var(--acorn-space-md);
  /* stylelint-disable-next-line property-disallowed-list, acorn/app-css-layout-only -- The page canvas uses Acorn's subtle surface behind the Card. */
  background: var(--acorn-app-subtle-background);
}

.signin-content {
  display: grid;
  gap: var(--acorn-space-lg);
  inline-size: min(100%, 26rem);
}

.product-identity {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: var(--acorn-space-sm);
}

.signin-mark-dark,
:global(.acorn-neutral-theme[data-theme="dark"] .signin-mark-light) { display: none; }
:global(.acorn-neutral-theme[data-theme="dark"] .signin-mark-dark) { display: block; }

.signin-panel {
  display: grid;
  gap: var(--acorn-space-lg);
}

.signin-heading { text-align: center; }

.signin-action { display: grid; }
</style>
