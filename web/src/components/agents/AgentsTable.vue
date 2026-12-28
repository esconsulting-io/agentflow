<script setup lang="ts">
import { legacyHierarchy, legacyCopy } from "../../lib/standalone-access";
import CollectionLoadingState from "../tables/CollectionLoadingState.vue";
import { computed, ref, useId, watch } from "vue";
import { AcornHeading, AcornText } from "../AcornTypography";
import { AcornBadge, AcornButton, AcornCollection, AcornDataTable, AcornInlineAlert, AcornLoadingIndicator, AcornStack, AcornEmptyState, AcornSwitch } from "@es-agentflow/acorn-ui-vue";
import type { AcornDataTableInstance, CollectionQueryRequestDetail, CollectionValue, DataTableColumn, DataTableSort, DataTableValue } from "@es-agentflow/acorn-ui-vue";
import AppIcon from "../AppIcon.vue";
import TableRecordIdentity from "../tables/TableRecordIdentity.vue";
import { useAgentScene } from "./scene-context";
import { useP14Availability } from "./edit/P14Availability";
import { useP17DeleteState } from "./edit/P17Delete";
import { accessMessages, accessOf } from "../../lib/agents/access";
import { AGENT_PAGE_SIZE, agentPath } from "../../lib/agents";
import type { AgentSummary, AgentsRoute } from "../../lib/agents";

const props = defineProps<{ agents: AgentSummary[]; total: number; page: number; pageCount: number; route: AgentsRoute; loading: boolean; error: boolean; scope: string; canSetAvailability: boolean; singleTenant?: boolean }>();
// `availability` is still declared because the shell listens for it; P14 saves from here and no longer emits it.
const emit = defineEmits<{ query: [value: string]; sort: [key: "name" | "description"]; page: [value: number]; navigate: [event: MouseEvent, path: string]; retry: []; availability: [agent: AgentSummary, available: boolean] }>();
const AgentsDataTable = AcornDataTable as new () => AcornDataTableInstance<AgentSummary>;
const tableElement = ref<AcornDataTableInstance<AgentSummary> | null>(null);
const firstAgent = computed(() => props.total === 0 ? 0 : (props.page - 1) * AGENT_PAGE_SIZE + 1);
const lastAgent = computed(() => Math.min(props.page * AGENT_PAGE_SIZE, props.total));
// New agent follows the catalog's create permission; P01 handles the action request from its list wrapper.
const scene = useAgentScene(), catalog = scene.workspace.catalog;
const deletion = useP17DeleteState();
const viewer = computed(() => scene.repository.value.mode === "live" && !accessOf(scene.repository.value).manage);
/** Why New agent is disabled, once the catalog has answered. The reason is associated with the action itself. */
const createReason = computed(() => props.loading || props.error || catalog.value?.permissions.create === true ? "" : scene.repository.value.mode === "live" ? "You can’t create agents in this scope." : "Agents can’t be created in this workspace.");
const collectionValue = computed<CollectionValue>(() => ({
  title: "Agents",
  headingLevel: 2,
  search: { query: props.route.query, label: "Search agents" },
  ...(viewer.value ? {} : { primaryAction: { id: "create", label: "New agent", disabled: props.loading || props.error || catalog.value?.permissions.create !== true, ...(createReason.value ? { disabledReason: createReason.value } : {}) } }),
  ...(props.pageCount > 1 && !props.loading && !props.error ? { pagination: { page: props.page, pageCount: props.pageCount } } : {}),
}));
const columns: DataTableColumn<AgentSummary>[] = [
  { id: "name", label: "Name", value: agent => agent.name, identity: true, sortable: true, minWidth: "10rem", responsivePriority: "primary" },
  { id: "description", label: "Description", value: agent => agent.description || "—", sortable: true, minWidth: "16rem", responsivePriority: "tertiary" },
  { id: "available", label: "Available", value: agent => agent.available, width: "1%", minWidth: "8.5rem", responsivePriority: "primary" },
  { id: "availabilitySetAt", label: "Availability scope", value: agent => agent.kind === "main" ? "—" : agent.availabilitySetAt, width: "1%", minWidth: "9rem", responsivePriority: "secondary" },
  { id: "createdAt", label: "Created in", value: agent => agent.createdAt, width: "1%", minWidth: "7rem", responsivePriority: "secondary" },
];
const tableValue = computed<DataTableValue<AgentSummary>>(() => ({
  label: "Agents", rows: props.agents, rowKey: agent => agent.id,
  columns: props.singleTenant ? columns.filter(column => column.id !== "availabilitySetAt" && column.id !== "createdAt") : columns,
  sort: { columnId: props.route.sort, direction: props.route.direction },
  result: props.loading ? { status: "loading", message: "Loading agents…" } : props.error ? { status: "error", message: "Couldn’t load agents" } : { status: "ready" },
  emptyMessage: props.route.query.trim() ? "No matching agents found" : "No agents available",
  responsive: "priority", priorityOverflow: "scroll", identitySize: "compact",
  rowActivation: true, rowDividers: "header-only", captionVisibility: "visually-hidden",
}));
function queryRequest(event: CustomEvent<CollectionQueryRequestDetail>) { emit("query", event.detail.query); }
function pageRequest(event: CustomEvent<{ readonly page: number }>) { emit("page", event.detail.page); }
function sortRequest(event: CustomEvent<DataTableSort | null>) {
  const key = event.detail?.columnId;
  if (!props.loading && !props.error && (key === "name" || key === "description")) emit("sort", key);
}
function retry() {
  tableElement.value?.element?.querySelector<HTMLTableElement>("table")?.focus({ preventScroll: true });
  emit("retry");
}
const availabilityState = useP14Availability(), alertId = useId();
function availability(event: Event, agent: AgentSummary) {
  const control = event.target as HTMLInputElement;
  if (props.canSetAvailability && !fixedAvailability(agent)) void availabilityState.change(agent, control.checked, control);
  control.checked = availabilityState.displayed(agent);
}
// A fresh read of the list replaces what an earlier message was about.
watch(() => props.loading, loading => { if (loading) availabilityState.reset(); });
/**
 * Why an agent's availability is a value here and not a switch, in a few words under the value. Null when it can be
 * switched. A system agent's availability is AgentFlow's to set; an agent whose delete is not confirmed may no
 * longer exist, so nothing is written for it until that is settled (P17).
 */
function fixedAvailability(agent: AgentSummary): string | null {
  if (agent.kind === "system") return "Managed by AgentFlow";
  if (deletion.value.notices[agent.id]?.kind === "unconfirmed") return "Delete not confirmed";
  return null;
}
/** Live, with no product or scope selected: there is nowhere to save availability to. */
const noTarget = computed(() => scene.repository.value.mode === "live" && !props.singleTenant && !props.loading && !props.error && !scene.activeContext.value.path);
/** Why a switch that is shown cannot be used, in a few words under it. Empty while a change is being saved: the row shows that itself. */
function switchReason(agent: AgentSummary) {
  if (noTarget.value) return legacyHierarchy(scene.activeContext.value.provider) ? legacyCopy.select : "Select a scope.";
  if (!catalog.value?.permissions.availability && !availabilityState.pending(agent.id)) return "View-only access.";
  return "";
}
/** What describes a row's switch: the message about its last change, or why it is disabled. */
function describedBy(agent: AgentSummary) {
  return availabilityState.problem(agent.id) ? `${alertId}-${agent.id}` : switchReason(agent) ? `${alertId}-reason-${agent.id}` : undefined;
}
</script>
<template>
  <section class="agents-table-surface" aria-label="Agent catalog"><AcornStack>
    <!-- P14: a failed availability change is told above the table, naming its agent, with its way out. -->
    <div v-for="problem in availabilityState.problems.value" :key="problem.agentId" :data-p14-problem="problem.agentId">
      <AcornInlineAlert :tone="problem.kind === 'unconfirmed' ? 'warning' : 'critical'" announcement="assertive">
        <div data-acorn-inline-alert-message><p :id="`${alertId}-${problem.agentId}`">{{ availabilityState.message(problem) }}</p></div>
        <div data-acorn-inline-alert-actions><AcornButton variant="secondary" size="sm">
          <button v-if="problem.kind === 'unconfirmed'" type="button" :disabled="problem.checking" :aria-describedby="`${alertId}-${problem.agentId}`" @click="availabilityState.check(problem.agentId)">Check availability</button>
          <button v-else type="button" :disabled="availabilityState.pending(problem.agentId)" :aria-describedby="`${alertId}-${problem.agentId}`" @click="availabilityState.retry(problem.agentId)">Try again</button>
        </AcornButton></div>
      </AcornInlineAlert>
    </div>
    <AcornInlineAlert v-if="deletion.done" tone="success" announcement="off">
      <div data-acorn-inline-alert-message><p>{{ deletion.done }}</p></div>
    </AcornInlineAlert>
    <AcornInlineAlert v-if="viewer && !loading && !error" tone="info" announcement="off">
      <div data-acorn-inline-alert-message><p>{{ accessMessages.viewerList }}</p></div>
    </AcornInlineAlert>
    <AcornCollection :max-lines="0" :value="collectionValue" @collection-query-request="queryRequest" @collection-clear-request="$emit('query', '')" @pagination-page-request="pageRequest">
      <AgentsDataTable ref="tableElement" class="agents-table" :value="tableValue" @data-table-sort-request="sortRequest" @data-table-retry-request="retry">
        <template #header="{ column, sort: activeSort, requestSort }">
          <button v-if="column.sortable" type="button" data-acorn-table-header-action :disabled="loading || error" @click="requestSort(activeSort?.columnId === column.id && activeSort.direction === 'asc' ? 'desc' : 'asc')">{{ column.label }}<AppIcon :name="activeSort?.columnId === column.id ? activeSort.direction === 'asc' ? 'action.sort-asc' : 'action.sort-desc' : 'action.sort'" /></button>
          <span v-else>{{ column.label }}</span>
        </template>
        <template #cell="{ row: agent, columnId, value }">
          <TableRecordIdentity v-if="columnId === 'name'" class="agent-table-identity" :name="agent.name" icon="page.agents" :record-icon="agent"
            :href="agentPath(agent.id, 'config', route.search)"
            :data-acorn-table-row-highlight="agent.kind === 'main' || viewer || fixedAvailability(agent) ? '' : undefined"
            @activate="$emit('navigate', $event, agentPath(agent.id, 'config', route.search))" />
          <AcornText v-else-if="columnId === 'description'" class="agent-table-description-text" :max-lines="2" expandable expansion="tooltip"><span data-acorn-table-description>{{ value }}</span></AcornText>
          <template v-else-if="columnId === 'available'">
            <AcornBadge v-if="agent.kind === 'main'" size="sm">Always on</AcornBadge>
            <span v-else-if="viewer">{{ agent.available ? 'On' : 'Off' }}</span>
            <div v-else-if="fixedAvailability(agent)" class="agent-table-availability"><span>{{ agent.available ? 'On' : 'Off' }}</span><AcornText v-if="agent.kind !== 'system'" tone="secondary"><span data-availability-reason>{{ fixedAvailability(agent) }}</span></AcornText></div>
            <div v-else class="agent-table-availability">
              <span class="agent-availability" @click.stop><AcornSwitch size="sm"><input type="checkbox" role="switch" :aria-label="`Available: ${agent.name}`" :checked="availabilityState.displayed(agent)" :disabled="!canSetAvailability || availabilityState.locked(agent.id)" :aria-describedby="describedBy(agent)" @change="availability($event, agent)"></AcornSwitch><span v-if="availabilityState.pending(agent.id)"><AcornLoadingIndicator variant="spinner" /><span class="sr-only">Saving…</span></span></span>
              <AcornText v-if="switchReason(agent)" tone="secondary"><span :id="`${alertId}-reason-${agent.id}`">{{ switchReason(agent) }}</span></AcornText>
            </div>
          </template>
          <template v-else-if="columnId === 'availabilitySetAt'"><span>{{ value }}</span><AcornText v-if="agent.kind !== 'main'" tone="secondary"><span>{{ agent.availabilitySetAt === scope ? 'Set here' : 'Inherited' }}</span></AcornText></template>
          <template v-else-if="columnId === 'createdAt'"><span>{{ value }}</span><AcornText tone="secondary"><span>{{ agent.createdAt === scope ? 'Created here' : 'Inherited' }}</span></AcornText></template>
          <span v-else>{{ value }}</span>
        </template>
        <template #state="{ kind, message, requestRetry }">
          <div class="agent-feedback-state">
            <CollectionLoadingState v-if="kind === 'loading'" :message="message" />
            <template v-else-if="kind === 'error'"><AcornHeading size="sm"><h3>{{ message }}</h3></AcornHeading><AcornButton variant="secondary" size="sm"><button type="button" @click="requestRetry">Retry</button></AcornButton></template>
            <AcornEmptyState v-else :value="{
              heading: message,
              headingLevel: 3,
              description: route.query.trim() ? 'Adjust your search to broaden the results.' : 'Agents will appear here once configured.',
            }" />
          </div>
        </template>
      </AgentsDataTable>
    </AcornCollection>
    <AcornText v-if="!loading && !error && pageCount > 1" size="sm" tone="secondary"><p>{{ firstAgent }}–{{ lastAgent }} of {{ total }} agents</p></AcornText>
  </AcornStack></section>
</template>
