<script setup lang="ts">
import { computed, nextTick, ref } from "vue";
import { AcornBadge, AcornButton, AcornLoadingIndicator } from "@esconsulting-io/acorn-ui-vue";
import AppIcon from "../../../src/components/AppIcon.vue";
import { safeReturnTo } from "../../../src/lib/auth-session.ts";

const cases: { label: string; requested: unknown }[] = [
  { label: "App home", requested: "/" },
  { label: "Home with query and fragment", requested: "/?view=all#settings" },
  { label: "Normalized home", requested: "/./?filter=active#detail" },
  { label: "No saved destination", requested: undefined },
  { label: "Malformed saved destination", requested: 42 },
  { label: "External link", requested: "https://outside.example.invalid/" },
  { label: "Network path", requested: "//outside.example.invalid/" },
  { label: "Backslash ambiguity", requested: "/\\outside.example.invalid/" },
  { label: "Control-character ambiguity", requested: "/?q=\nvalue" },
  { label: "Callback route", requested: "/auth/callback" },
  { label: "API route", requested: "/api/runtime-config" },
  { label: "Unimplemented route", requested: "/agents" },
];
const caseIndex = ref(1);
const complete = ref(false);
const heading = ref<HTMLHeadingElement | null>(null);
const completeButton = ref<HTMLButtonElement | null>(null);
const selected = computed(() => cases[caseIndex.value]!);
const requested = computed(() => selected.value.requested === undefined ? "(not supplied)" : JSON.stringify(selected.value.requested));
const destination = computed(() => safeReturnTo(selected.value.requested, "https://app.example.invalid"));

async function finish() {
  complete.value = true;
  await nextTick();
  heading.value?.focus();
}

async function restart() {
  complete.value = false;
  await nextTick();
  completeButton.value?.focus();
}
</script>

<template>
  <div class="preview">
    <aside class="review-bar" aria-label="Preview controls">
      <div class="review-identity">
        <AcornBadge tone="neutral" size="sm">Low-fi preview · v1</AcornBadge>
        <span>auth.callback.success</span>
      </div>
      <div class="review-controls">
        <label for="return-fixture">Return destination</label>
        <select id="return-fixture" v-model.number="caseIndex" @change="complete = false">
          <option v-for="(item, index) in cases" :key="item.label" :value="index">{{ item.label }}</option>
        </select>
        <AcornButton variant="primary" size="sm">
          <button ref="completeButton" type="button" :disabled="complete" data-testid="preview-complete" @click="finish">
            {{ complete ? "Callback complete" : "Simulate success" }}
          </button>
        </AcornButton>
        <AcornButton variant="secondary" size="sm">
          <button type="button" data-testid="preview-restart" @click="restart">Restart</button>
        </AcornButton>
      </div>
    </aside>

    <main class="stage" aria-label="Callback preview">
      <div class="product-identity" aria-label="AgentFlow Admin">
        <span class="brand-mark" aria-hidden="true">A</span>
        <span>AgentFlow <span class="admin-label">Admin</span></span>
      </div>

      <section class="callback-card" :aria-busy="!complete" aria-labelledby="callback-title" data-testid="callback-card">
        <div class="state-graphic" :class="{ complete }" aria-hidden="true">
          <AcornLoadingIndicator v-if="!complete" variant="spinner" />
          <AppIcon v-else name="status.success" />
        </div>
        <span class="eyebrow">{{ complete ? "SIGN-IN COMPLETE" : "SECURE SIGN-IN" }}</span>
        <h1 id="callback-title" ref="heading" tabindex="-1">{{ complete ? "You're signed in" : "Finishing sign-in…" }}</h1>
        <p v-if="!complete" class="intro" role="status">Please wait while we complete your sign-in.</p>
        <p v-else class="intro">Your account is signed in to AgentFlow.</p>
        <div class="account-note">
          <AppIcon name="status.secure" />
          <p>{{ complete ? "Your workspace access still needs to be confirmed." : "Keep this window open." }}</p>
        </div>
      </section>

      <p class="product-footer">AgentFlow administration</p>
    </main>

    <aside class="review-notes" aria-label="Preview evidence">
      <div>
        <strong>{{ complete ? "Simulated callback complete" : "Callback in progress" }}</strong>
        <p>{{ complete ? "The live app replaces the callback URL with the safe destination automatically. No extra Continue action is required." : "The live app shows this state only while the SDK callback is in progress. This preview waits for Simulate success." }}</p>
        <p class="simulation-note">Local simulation only. No sign-in request or code exchange is sent.</p>
      </div>
      <div>
        <strong>Return-path fixture</strong>
        <p class="fixture-path">Saved destination: <code data-testid="preview-requested">{{ requested }}</code></p>
        <p class="fixture-path">Safe destination: <code data-testid="preview-destination">{{ destination }}</code></p>
        <p class="fixture-path">{{ complete ? "Location after callback:" : "Callback location:" }} <code data-testid="preview-location">{{ complete ? destination : "/auth/callback" }}</code></p>
      </div>
      <p class="review-disclaimer">The controls and location readout belong to this preview. The address bar stays local. Workspace/tenant authorization, callback errors, restoration, and sign-out have separate workflows.</p>
    </aside>
  </div>
</template>

<style>
* { box-sizing: border-box; }
body { margin: 0; min-width: 320px; }
button, select { font: inherit; }
.preview { display: flex; min-height: 100svh; flex-direction: column; }
.review-bar { display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 16px; padding: 14px 24px; border-bottom: 1px solid var(--acorn-app-border-color); background: var(--acorn-app-surface-background); font-size: 12px; }
.review-identity, .review-controls { display: flex; align-items: center; flex-wrap: wrap; gap: 12px; }
.review-identity > span, .review-controls label { color: var(--acorn-app-secondary-foreground); }
.review-controls select { max-width: 100%; min-height: 34px; padding: 5px 28px 5px 9px; border: 1px solid var(--acorn-app-control-border-color); border-radius: 6px; color: var(--acorn-app-foreground); background: var(--acorn-app-surface-background); }
.review-controls select:focus-visible { outline: 2px solid var(--acorn-app-accent-color); outline-offset: 3px; }
.stage { display: flex; flex: 1; flex-direction: column; align-items: center; justify-content: center; padding: 64px 24px 56px; }
.product-identity { display: flex; align-items: center; gap: 12px; margin-bottom: 32px; font-size: 20px; font-weight: 600; letter-spacing: -.6px; }
.brand-mark { display: grid; width: 36px; height: 36px; place-items: center; border-radius: 10px; background: var(--acorn-button-primary-background); color: var(--acorn-button-primary-foreground); font-size: 20px; }
.admin-label { margin-left: 5px; color: var(--acorn-app-secondary-foreground); font-weight: 400; }
.callback-card { width: 100%; max-width: 420px; padding: 34px 34px 0; border: 1px solid var(--acorn-app-border-color); border-radius: 12px; background: var(--acorn-app-surface-background); text-align: center; }
.state-graphic { display: grid; width: 56px; height: 56px; margin: 0 auto 24px; place-items: center; border-radius: 50%; color: var(--acorn-app-accent-color); background: var(--acorn-app-pressed-background); }
.state-graphic acorn-loading-indicator { font-size: 26px; }
.state-graphic.complete { color: var(--acorn-badge-success-foreground); background: var(--acorn-badge-success-background); }
.state-graphic > .app-icon { font-size: 28px; }
.eyebrow { color: var(--acorn-app-secondary-foreground); font-size: 10px; font-weight: 600; letter-spacing: 1.4px; }
h1 { margin: 13px 0 10px; font-size: 27px; line-height: 1.2; font-weight: 600; letter-spacing: -.8px; }
h1:focus { outline: none; }
.intro { min-height: 46px; margin: 0 0 25px; color: var(--acorn-app-secondary-foreground); font-size: 14px; line-height: 1.65; }
.account-note { display: flex; align-items: flex-start; gap: 9px; margin: 0 -34px; padding: 19px 30px; border-top: 1px solid var(--acorn-app-border-color); text-align: left; }
.account-note .app-icon { font-size: 16px; color: var(--acorn-app-secondary-foreground); }
.account-note p { margin: 0; color: var(--acorn-app-secondary-foreground); font-size: 12px; line-height: 1.5; }
.product-footer { margin: 24px 0 0; color: var(--acorn-app-secondary-foreground); font-size: 11px; }
.review-notes { display: grid; grid-template-columns: 1fr 1fr; gap: 14px 40px; padding: 22px max(24px, calc((100vw - 1000px) / 2)); border-top: 1px solid var(--acorn-app-border-color); background: var(--acorn-app-surface-background); color: var(--acorn-app-secondary-foreground); font-size: 12px; line-height: 1.55; }
.review-notes strong { color: var(--acorn-app-foreground); font-weight: 600; }
.review-notes p { margin: 5px 0 0; }
.review-notes .simulation-note { margin-top: 10px; color: var(--acorn-app-secondary-foreground); }
.review-disclaimer { grid-column: 1 / -1; font-size: 11px; color: var(--acorn-app-secondary-foreground); }
.fixture-path { overflow-wrap: anywhere; }
code { font-size: 11px; }
@media (max-width: 700px) {
  .review-bar { padding: 14px 16px; }
  .review-controls { width: 100%; gap: 10px; }
  .review-controls label { width: 100%; }
  .review-controls select { width: 100%; }
  .stage { padding: 40px 18px; }
  .callback-card { padding: 30px 24px 0; }
  .account-note { margin: 0 -24px; padding: 18px 24px; }
  .review-notes { grid-template-columns: 1fr; padding: 20px; gap: 16px; }
  h1 { font-size: 25px; }
}
</style>
