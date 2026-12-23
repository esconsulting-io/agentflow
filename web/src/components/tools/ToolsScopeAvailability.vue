<script setup lang="ts">
import { tableColumns, vResponsiveColumns } from '../tables/responsive-columns';
import {AcornButton,AcornEmptyState,AcornLoadingIndicator,AcornStack,AcornTable} from '@es-agentflow/acorn-ui-vue';
import {AcornText} from '../AcornTypography';
import type {useToolsScopeAvailability} from '../../composables/useToolsScopeAvailability';
import SettingsSection from '../settings/SettingsSection.vue';
import TableRecordIdentity from '../tables/TableRecordIdentity.vue';
import ResourceAvailability from "../tables/ResourceAvailability.vue";
defineProps<{scope:ReturnType<typeof useToolsScopeAvailability>;targetLabel:string}>();
</script>
<template>
 <SettingsSection v-if="scope.active.value" :title="`Availability at ${targetLabel}`"><section role="region" aria-label="Scope availability"><AcornStack>
  <AcornText v-if="scope.state.value==='loading'" size="sm" role="status"><p>Loading effective scope policy…</p></AcornText><AcornLoadingIndicator v-if="scope.state.value==='loading'" aria-hidden="true"/>
  <AcornText v-if="scope.error.value" size="sm" role="alert"><p>{{scope.error.value}}</p></AcornText><AcornText v-if="scope.message.value" size="sm" role="status"><p>{{scope.message.value}}</p></AcornText>
  <AcornButton v-if="scope.state.value==='error'||scope.operation.value" variant="secondary" size="sm"><button type="button" :disabled="scope.busy.value||scope.state.value==='loading'" @click="scope.refresh">{{scope.operation.value?'Check availability outcome':'Retry scope policy'}}</button></AcornButton>
  <AcornTable identity-size="compact" v-if="scope.resources.value.length"><table v-responsive-columns="tableColumns.scopedResources" class="tools-scope-table" aria-label="Scoped resources"><thead><tr><th scope="col">Resource</th><th scope="col">Availability</th><th scope="col">Created in</th></tr></thead><tbody><tr v-for="resource in scope.resources.value" :key="resource.type+resource.id"><th scope="row"><TableRecordIdentity :name="resource.name" icon="page.tools" /><AcornText tone="secondary"><span>{{resource.type==='tool'?'Tool':resource.type==='mcp_server'?'MCP':'Integration'}}</span></AcornText></th><td>
    <ResourceAvailability :name="resource.name" :unverified="!scope.policy.value || scope.state.value === 'error'" :enabled="scope.status(resource).enabled" :source="scope.status(resource).source"
      :disabled="!scope.editable.value" @save="scope.change(resource,$event)" />
  </td><td>{{scope.policy.value ? scope.status(resource).source.createdIn : 'Unverified'}}</td></tr></tbody></table></AcornTable>
  <AcornEmptyState v-else-if="scope.state.value==='ready'&&!scope.error.value" :value="{ heading: 'No resources available at this scope', headingLevel: 3 }" />
 </AcornStack></section></SettingsSection>
</template>
