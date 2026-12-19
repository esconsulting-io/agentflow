<script setup lang="ts">
import { computed, nextTick, ref } from "vue";
import { AcornBadge, AcornButton } from "@esconsulting-io/acorn-ui-vue";
import AppIcon from "../../../src/components/AppIcon.vue";

const cases = [
  { label: "App home", requested: "/", destination: "/" },
  { label: "App link with query and fragment", requested: "/agents?view=all#settings", destination: "/agents?view=all#settings" },
  { label: "External return link", requested: "https://outside.invalid/", destination: "/" },
  { label: "Auth route return link", requested: "/auth/callback", destination: "/" },
] as const;
const caseIndex = ref(0);
const handoff = ref(false);
const selectedCase = computed(() => cases[caseIndex.value]!);
const title = ref<HTMLHeadingElement | null>(null);
const signInButton = ref<HTMLButtonElement | null>(null);

async function startSignIn() {
  handoff.value = true;
  await nextTick();
  title.value?.focus();
}

async function reset() {
  handoff.value = false;
  await nextTick();
  signInButton.value?.focus();
}
</script>

<template>
  <div class="preview">
    <aside class="review-bar" aria-label="Preview controls">
      <div class="review-identity">
        <AcornBadge tone="neutral" size="sm">Low-fi preview · v1</AcornBadge>
        <span>auth.signin.start</span>
      </div>
      <div class="review-controls">
        <label for="preview-case">Return-path fixture</label>
        <select id="preview-case" v-model.number="caseIndex" @change="handoff = false">
          <option v-for="(item, index) in cases" :key="item.label" :value="index">{{ item.label }}</option>
        </select>
        <AcornButton variant="secondary" size="sm">
          <button type="button" @click="reset">Reset preview</button>
        </AcornButton>
      </div>
    </aside>

    <main class="stage" aria-label="Sign-in preview">
      <div class="product-identity" aria-label="AgentFlow Admin">
        <span class="brand-mark" aria-hidden="true">A</span>
        <span>AgentFlow <span class="admin-label">Admin</span></span>
      </div>

      <section v-if="!handoff" class="signin-card" aria-labelledby="signin-title" data-testid="signin-entry">
        <span class="eyebrow">YOUR WORKSPACE</span>
        <h1 id="signin-title">Sign in to AgentFlow</h1>
        <p class="intro">Manage your agents and the context they work with.</p>
        <AcornButton variant="primary" size="lg" class="signin-action">
          <button ref="signInButton" type="button" data-testid="signin-start" @click="startSignIn">
            Sign in
            <AppIcon name="action.continue" data-acorn-button-icon="end" />
          </button>
        </AcornButton>
        <p class="account-hint">Continue with your work account.</p>
        <div class="workspace-note">
          <AppIcon name="status.secure" />
          <p>Your account determines the workspace you can access.</p>
        </div>
      </section>

      <section v-else class="signin-card handoff-card" aria-labelledby="handoff-title" data-testid="signin-handoff">
        <AcornBadge tone="neutral" size="sm">Preview boundary</AcornBadge>
        <h1 id="handoff-title" ref="title" tabindex="-1">Continue to secure sign-in</h1>
        <p class="intro">In the live app, this action opens Auth0’s hosted sign-in page.</p>
        <p class="handoff-note" role="status">This preview stays local. No sign-in request was sent.</p>
        <AcornButton variant="secondary" size="lg" class="signin-action">
          <button type="button" data-testid="preview-back" @click="reset">Back to sign-in preview</button>
        </AcornButton>
      </section>

      <p class="product-footer">AgentFlow administration</p>
    </main>

    <aside class="review-notes" aria-label="Preview evidence">
      <div>
        <strong>Shared customer deployment</strong>
        <p>One sign-in entry for every customer. Customer identity is resolved after authentication; this screen has no tenant picker.</p>
      </div>
      <div>
        <strong>Return-path fixture</strong>
        <p class="fixture-path">Requested: <code>{{ selectedCase.requested }}</code></p>
        <p class="fixture-path">Preserved destination: <code data-testid="preview-destination">{{ selectedCase.destination }}</code></p>
      </div>
      <p class="review-disclaimer">Review controls and the handoff card belong to this prototype. Callback, workspace access, and recovery have separate Behavior IDs.</p>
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
.review-identity > span { color: var(--acorn-app-secondary-foreground); }
.review-controls label { color: var(--acorn-app-secondary-foreground); }
.review-controls select { max-width: 100%; min-height: 34px; padding: 5px 28px 5px 9px; border: 1px solid var(--acorn-app-control-border-color); border-radius: 6px; color: var(--acorn-app-foreground); background: var(--acorn-app-surface-background); }
.review-controls select:focus-visible { outline: 2px solid var(--acorn-app-accent-color); outline-offset: 3px; }
.stage { display: flex; flex: 1; flex-direction: column; align-items: center; justify-content: center; padding: 64px 24px 40px; }
.product-identity { display: flex; align-items: center; gap: 12px; margin-bottom: 32px; font-size: 20px; font-weight: 600; letter-spacing: -.6px; }
.brand-mark { display: grid; width: 36px; height: 36px; place-items: center; border-radius: 10px; background: var(--acorn-button-primary-background); color: var(--acorn-button-primary-foreground); font-size: 20px; }
.admin-label { margin-left: 5px; color: var(--acorn-app-secondary-foreground); font-weight: 400; }
.signin-card { width: 100%; max-width: 420px; padding: 38px 34px 0; border: 1px solid var(--acorn-app-border-color); border-radius: 12px; background: var(--acorn-app-surface-background); text-align: center; }
.eyebrow { color: var(--acorn-app-secondary-foreground); font-size: 10px; font-weight: 600; letter-spacing: 1.4px; }
h1 { margin: 13px 0 10px; font-size: 27px; line-height: 1.2; font-weight: 600; letter-spacing: -.8px; }
.intro { margin: 0; color: var(--acorn-app-secondary-foreground); font-size: 14px; line-height: 1.65; }
.signin-action { display: block; margin-top: 28px; }
.signin-action > button { width: 100%; }
.signin-action .app-icon { font-size: 18px; }
.account-hint { margin: 13px 0 30px; color: var(--acorn-app-secondary-foreground); font-size: 12px; }
.workspace-note { display: flex; align-items: flex-start; gap: 9px; margin: 0 -34px; padding: 19px 30px; border-top: 1px solid var(--acorn-app-border-color); text-align: left; }
.workspace-note .app-icon { font-size: 16px; color: var(--acorn-app-secondary-foreground); }
.workspace-note p { margin: 0; color: var(--acorn-app-secondary-foreground); font-size: 12px; line-height: 1.5; }
.product-footer { margin: 24px 0 0; color: var(--acorn-app-secondary-foreground); font-size: 11px; }
.handoff-card { padding-bottom: 34px; }
.handoff-note { padding: 12px; margin: 20px 0 0; border-radius: 6px; background: var(--acorn-app-subtle-background); color: var(--acorn-app-secondary-foreground); font-size: 12px; line-height: 1.6; }
.handoff-card h1:focus { outline: none; }
.review-notes { display: grid; grid-template-columns: 1fr 1fr; gap: 14px 40px; padding: 22px max(24px, calc((100vw - 1000px) / 2)); border-top: 1px solid var(--acorn-app-border-color); background: var(--acorn-app-surface-background); color: var(--acorn-app-secondary-foreground); font-size: 12px; line-height: 1.55; }
.review-notes strong { color: var(--acorn-app-foreground); font-weight: 600; }
.review-notes p { margin: 5px 0 0; }
.review-disclaimer { grid-column: 1 / -1; font-size: 11px; color: var(--acorn-app-secondary-foreground); }
.fixture-path { overflow-wrap: anywhere; }
code { font-size: 11px; }
@media (max-width: 600px) { .review-bar { padding: 14px 16px; } .review-controls { width: 100%; gap: 8px; } .review-controls label { width: 100%; } .review-controls select { flex: 1; min-width: 0; } .stage { padding: 40px 18px; } .signin-card { padding: 30px 24px 0; } .workspace-note { margin: 0 -24px; padding: 18px 24px; } .handoff-card { padding-bottom: 24px; } .review-notes { grid-template-columns: 1fr; padding: 20px; gap: 16px; } h1 { font-size: 25px; } }
</style>
