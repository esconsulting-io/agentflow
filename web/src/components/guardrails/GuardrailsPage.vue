<script setup lang="ts">
import LoadingStatus from "../LoadingStatus.vue";
import { holdStartupWhile } from "../../composables/startup-readiness";
import {AcornBox,AcornButton,AcornConfirmationDialog,AcornStack} from '@esconsulting-io/acorn-ui-vue';
import {AcornHeading,AcornText} from '../AcornTypography';
import GuardrailsCatalog from './GuardrailsCatalog.vue';
import {useGuardrailsWorkspace} from '../../composables/useGuardrailsWorkspace';
import type {GuardrailsRepository} from '../../lib/guardrails';
import type {WorkspaceContext} from '../../lib/workspace-scope';
const props=defineProps<{repository:GuardrailsRepository;context:WorkspaceContext}>();
const controller=useGuardrailsWorkspace(()=>props.repository,()=>props.context);
defineExpose({controller});
holdStartupWhile(() => (!controller.host && !controller.hostError) || (controller.host?.state === "ready" && controller.state === "loading"));
</script>
<template><section aria-label="Guardrails workspace"><AcornStack>
 <AcornHeading v-if="!controller.host || controller.hostError || controller.host?.state==='verification-error' || controller.host && (controller.host.state!=='ready' || !controller.host.list&&!controller.readOnly)" size="xl"><h2>Guardrails</h2></AcornHeading>
 <template v-if="controller.hostError"><AcornText size="sm" role="alert"><p>Couldn’t load guardrail access.</p></AcornText><AcornButton variant="secondary" size="sm"><button type="button" @click="controller.load">Retry guardrails</button></AcornButton></template>
 <template v-else-if="controller.host?.state==='verification-error'"><AcornText size="sm" role="alert"><p>Guardrail access could not be verified. Check your session and retry.</p></AcornText><AcornButton variant="secondary" size="sm"><button type="button" @click="controller.load">Retry guardrails</button></AcornButton></template>
 <LoadingStatus view v-else-if="!controller.host" message="Checking guardrail access…" />
 <AcornText v-else-if="controller.host&&controller.host.state!=='ready'" size="sm" role="status"><p>Choose a complete workspace before loading guardrails.</p></AcornText>
 <AcornText v-else-if="controller.host&&!controller.host.list&&!controller.readOnly" size="sm"><p>Guardrail settings are unavailable.</p></AcornText>
 <template v-else><AcornText v-if="controller.leaveError&&controller.contextBlocked" size="sm" role="alert"><p>{{ controller.leaveError }}</p></AcornText><template v-if="controller.scopeError&&controller.state!=='error'"><AcornText size="sm" role="alert"><p>{{ controller.scopeError }}</p></AcornText><AcornButton variant="secondary" size="sm"><button type="button" @click="controller.load">Retry guardrails</button></AcornButton></template><AcornText v-if="controller.host?.canManageTenant===false" size="sm"><p>Tenant admin permission required to edit.</p></AcornText><GuardrailsCatalog :key="controller.viewKey" :host="controller.host" :records="controller.records" :models="controller.models" :state="!controller.readOnly&&controller.host?.canManageTenant===null?'loading':controller.state" :scope="controller.readOnly" :operations="controller.entries" :statuses="controller.scopeStatuses" :scope-error="controller.scopeError" mutations-ready :selected-id="controller.selectedId" @retry="controller.load" @select="controller.open" @create="controller.openCreate" @toggle="controller.toggle" @check="controller.check" @reset-scope="controller.resetScope" /></template>
 </AcornStack></section><Teleport to="body"><AcornConfirmationDialog :open="controller.leaveOpen" :final-focus-element="controller.leaveReturn" @confirmation-action="controller.decideLeave($event.detail.action==='confirm')"><section data-acorn-confirmation-dialog-content><header><AcornHeading size="sm"><h2 data-acorn-confirmation-dialog-title>Unsaved guardrail changes</h2></AcornHeading></header><div data-acorn-confirmation-dialog-body><AcornBox><AcornText size="sm"><p data-acorn-confirmation-dialog-message>Discard unsaved guardrail configuration changes?</p></AcornText></AcornBox></div><footer class="guardrail-leave-actions"><AcornButton variant="secondary" size="sm"><button type="button" data-acorn-confirmation-dialog-cancel>Keep editing</button></AcornButton><AcornButton variant="destructive" size="sm"><button type="button" data-acorn-confirmation-dialog-confirm>Discard changes</button></AcornButton></footer></section></AcornConfirmationDialog></Teleport></template>
<style scoped>.guardrail-leave-actions{display:flex;justify-content:flex-end;gap:var(--acorn-space-sm)}</style>
