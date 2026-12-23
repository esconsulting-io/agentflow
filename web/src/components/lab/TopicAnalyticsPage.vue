<script setup lang="ts">
import { tableColumns, vResponsiveColumns } from '../tables/responsive-columns';
import { holdStartupWhile } from "../../composables/startup-readiness";
import { computed, inject, nextTick, onBeforeUnmount, onMounted, ref, shallowRef, useId, watch } from "vue";
import { createReportDateFormatter } from "../../lib/report-formatting";
import {
  AcornButton, AcornChart, AcornForm, AcornFormField,
  AcornMenu, AcornMenuItem, AcornPageContent, AcornReportCard,
  AcornSelect, AcornStack, AcornTable, AcornViewResult,
} from "@es-agentflow/acorn-ui-vue";
import type { AcornPageContentRef, ViewResultValue, ChartConfig, ChartValue, MenuSelectDetail, SelectChangeRequestDetail, SelectElement } from "@es-agentflow/acorn-ui-vue";
import { sessionSignInKey } from "../../lib/auth";
import { AcornHeading, AcornText } from "../AcornTypography";
import AppIcon from "../AppIcon.vue";
import AgentLabLayout from "./AgentLabLayout.vue";
import AnalyticsEmptyResult from "./AnalyticsEmptyResult.vue";
import FeedbackQualityReport from "./FeedbackQualityReport.vue";
import MetricCard from "../reports/MetricCard.vue";
import ReportEmptyState from "../reports/ReportEmptyState.vue";
import {
  analyticsBounds, analyticsExplorerPath, analyticsRanges, analyticsSum, analyticsTopicLabel,
  TopicAnalyticsError, topicShare,
} from "../../lib/topic-analytics";
import type {
  AnalyticsBounds, AnalyticsFeedback, AnalyticsRange, AnalyticsTopic, TopicAnalytics, TopicAnalyticsRepository,
} from "../../lib/topic-analytics";

const props = defineProps<{
  repository?: TopicAnalyticsRepository;
  contextKey: string;
  contextSearch: string;
  menuOpen: boolean;
  link: (path: string) => string;
}>();
const emit = defineEmits<{ navigate: [path: string]; "open-navigation": [button: HTMLButtonElement] }>();

type Measure = "count" | "share";
type State = "loading" | "ready" | TopicAnalyticsError["kind"];
const tabs = [{ id: "topics", label: "Topics" }, { id: "feedback", label: "Feedback" }];
const activeTab = computed(() => new URLSearchParams(props.contextSearch).get("tab") === "feedback" ? "feedback" : "topics");

function changeTab(value: string | null) {
  if ((value !== "topics" && value !== "feedback") || value === activeTab.value) return;
  const search = new URLSearchParams(props.contextSearch);
  if (value === "feedback") search.set("tab", value);
  else search.delete("tab");
  emit("navigate", search.size ? `/lab/analytics?${search}` : "/lab/analytics");
}

const range = ref<AnalyticsRange>(84);
const trendMeasure = ref<Measure>("count"), feedbackMeasure = ref<Measure>("count");
const weekChoice = ref("");
const state = ref<State>("loading");
const accepted = shallowRef<{ data: TopicAnalytics; bounds: AnalyticsBounds; range: AnalyticsRange }>();
const page = ref<AcornPageContentRef | null>(null);
const signIn = inject(sessionSignInKey, null);
const pageContent = { title: "Analytics", headingId: "agents-page-heading" } as const;
const rangeId = useId();
const scopeId = useId();
const rangeField = ref<HTMLSelectElement | null>(null);
let request: AbortController | undefined;

const ratings = [
  { id: "positive", label: "Thumbs up", color: "var(--acorn-chart-category-green)" },
  { id: "negative", label: "Thumbs down", color: "var(--acorn-chart-category-coral)" },
] as const;
const topicTrendColors = [
  "var(--acorn-chart-series-1)",
  "var(--acorn-chart-category-violet)",
  "var(--acorn-chart-category-green)",
  "var(--acorn-chart-category-orange)",
  "var(--acorn-chart-category-berry)",
];
const measures = [
  { value: "count", label: "Count", icon: "field.count" },
  { value: "share", label: "Share (%)", icon: "page.analytics" },
] as const;

function selectedMeasure(event: CustomEvent<MenuSelectDetail>) {
  return measures.find(option => option.value === event.detail.value)?.value;
}
const countFormat = { maximumFractionDigits: 0 };
const shareFormat = { style: "percent", maximumFractionDigits: 1 } as const;
const number = new Intl.NumberFormat("en-US", countFormat).format;
const signedCount = new Intl.NumberFormat("en-US", { ...countFormat, signDisplay: "exceptZero" }).format;
const signedPercent = new Intl.NumberFormat("en-US", { ...shareFormat, minimumFractionDigits: 1, signDisplay: "exceptZero" }).format;
const percent = new Intl.NumberFormat("en-US", shareFormat).format;
const trendTitle = "Weekly trends for the top 5 topics";
const trendOptionsLabel = `${trendTitle} chart options`;
const trendShareLabel = "Share of classified conversations";
const trendSummary = computed(() => {
  const summary = "Up to five topics, ranked by conversation count across the selected date range. Weeks are based on conversation creation in UTC.";
  return trendMeasure.value === "share" ? `${summary} Share is based on classified conversations in each week.` : summary;
});
const feedbackShareLabel = "Share of rated responses";
const chartBase = { axes: "both", grid: "horizontal", dataTable: "accessible", toolbar: "none" } as const;
const barConfig = {
  ...chartBase, horizontal: true, grid: "vertical", tooltip: { intersect: true },
  responsive: [{ maxWidth: 400, config: { axes: "y" } }],
} satisfies ChartConfig;
const totalsConfig = computed<ChartConfig>(() => ({
  ...barConfig, tooltip: { ...barConfig.tooltip, indicator: "none" },
  valueDomain: countDomain(totals.value.map(item => item.count)),
}));
const trendConfig = computed<ChartConfig>(() => ({
  ...chartBase, legend: topTopics.value.length > 1 ? "plain" : "none", points: true, curve: "linear",
  tooltip: { snap: "x", indicator: "dot", cursor: false },
  valueDomain: trendMeasure.value === "share" ? [0, 1] : countDomain(topTopics.value.flatMap(topic => topic.counts)),
}));
const feedbackConfig = computed<ChartConfig>(() => ({
  ...barConfig, legend: "plain",
  ...(feedbackMeasure.value === "share" ? { responsive: [], axisTitles: { x: feedbackShareLabel } } : {}),
  valueDomain: feedbackMeasure.value === "share" ? [0, 1] : countDomain(feedbackRows.value.flatMap(row => Object.values(row.feedback))),
}));

const data = computed(() => accepted.value?.data);
const canWidenRange = computed(() => analyticsRanges.some(item => item.days > (accepted.value?.range ?? range.value)));
const classified = computed(() => analyticsSum(data.value?.classified ?? []));
const conversations = computed(() => analyticsSum(data.value?.conversations ?? []));
const classificationTrend = computed<ChartValue | undefined>(() => {
  if (!data.value?.weeks.length) return undefined;
  return { series: [{ id: "classified", label: "Classified conversations" }], data: data.value.weeks.map((week, index) => ({ id: week, label: formatWeek(week), values: { classified: data.value!.classified[index] } })) };
});
const classificationDelta = computed(() => {
  const values = data.value?.classified ?? [];
  if (values.length < 2) return null;
  const previous = values.at(-2)!, current = values.at(-1)!;
  const amount = current - previous;
  const relativeChange = previous ? ` (${signedPercent(amount / previous)})` : "";
  return { text: `${signedCount(amount)}${relativeChange}`, tone: amount === 0 ? "neutral" : "info" } as const;
});
const totals = computed(() => data.value?.topics.map(topic => ({ topic, count: analyticsSum(topic.counts) })) ?? []);
const topTopics = computed(() => data.value?.topics.slice(0, 5) ?? []);
const feedbackRows = computed(() => {
  const topics = data.value?.topics ?? [];
  const rows = topics.filter(topic => rated(topic.feedback) > 0).map(topic => ({
    id: `topic:${topic.id}`, topic, label: analyticsTopicLabel(topic), feedback: topic.feedback,
  }));
  const unclassified = data.value?.unclassified_feedback;
  if (!unclassified || rated(unclassified) === 0) return rows;
  return [...rows, { id: "no-topic", topic: null, label: "No topic", feedback: unclassified }];
});
const weekIndex = computed(() => {
  const weeks = data.value?.weeks ?? [];
  const selected = weeks.indexOf(weekChoice.value);
  return selected >= 0 ? selected : weeks.length - 1;
});
const selectedWeek = computed(() => data.value?.weeks[weekIndex.value] ?? "");
const weekDate = computed(() => {
  const weeks = data.value?.weeks ?? [];
  return createReportDateFormatter("en-US", {
    timeZone: "UTC",
    includeYear: weeks[0]?.slice(0, 4) !== weeks.at(-1)?.slice(0, 4),
  });
});

// Acorn uses four equal intervals for an explicit domain.
function countDomain(values: number[]): readonly [number, number] {
  const peak = values.reduce((max, value) => Math.max(max, value), 0);
  return [0, 4 * Math.max(1, Math.ceil(peak / 4))];
}

function formatWeek(week: string) {
  return weekDate.value.format(new Date(week));
}

function rated(feedback: AnalyticsTopic["feedback"]) {
  return feedback.positive + feedback.negative;
}

function trendValue(topic: AnalyticsTopic, index: number) {
  const count = topic.counts[index];
  return trendMeasure.value === "share" ? topicShare(count, data.value!.classified[index]) : count;
}

function feedbackValue(feedback: AnalyticsTopic["feedback"], category: AnalyticsFeedback) {
  const count = feedback[category];
  return feedbackMeasure.value === "share" ? count / rated(feedback) : count;
}

function format(value: number, measure: Measure) {
  return measure === "share" ? percent(value) : number(value);
}

const totalsChart = computed<ChartValue>(() => ({
  series: [{ id: "conversations", label: "Conversations" }],
  data: totals.value.map(({ topic, count }) => ({
    id: topic.id, label: analyticsTopicLabel(topic), axisLabel: topic.name, values: { conversations: count },
  })),
}));
const trendChart = computed<ChartValue>(() => ({
  series: topTopics.value.map((topic, index) => ({
    id: `topic-${index}`, label: analyticsTopicLabel(topic), color: topicTrendColors[index],
  })),
  data: (data.value?.weeks ?? []).map((week, index) => ({
    id: week, label: formatWeek(week),
    values: Object.fromEntries(topTopics.value.map((topic, series) => [`topic-${series}`, trendValue(topic, index)])),
  })),
}));
const feedbackChart = computed<ChartValue>(() => ({
  series: ratings.map(({ id, label, color }) => ({ id, label, color })),
  data: feedbackRows.value.map(({ id, topic, label, feedback }) => ({
    id, label, axisLabel: topic?.name ?? label,
    values: { positive: feedbackValue(feedback, "positive"), negative: feedbackValue(feedback, "negative") },
  })),
}));

async function load({ keepFocus = false, retainContent = false, force = false } = {}) {
  request?.abort();
  const controller = request = new AbortController();
  if (!retainContent || !props.repository) accepted.value = undefined;
  const repository = props.repository;
  if (!repository) {
    state.value = "unavailable";
    return;
  }
  state.value = "loading";
  if (keepFocus) void nextTick(() => rangeField.value?.focus({ preventScroll: true }));
  const requestedRange = range.value;
  const bounds = analyticsBounds(requestedRange);
  try {
    const result = await repository.read(bounds, controller.signal, force ? { force: true } : undefined);
    if (request !== controller || controller.signal.aborted) return;
    accepted.value = { data: result, bounds, range: requestedRange };
    state.value = "ready";
  } catch (error) {
    if (request !== controller || controller.signal.aborted) return;
    accepted.value = undefined;
    state.value = error instanceof TopicAnalyticsError ? error.kind : "error";
    if ((state.value === "denied" || state.value === "session" || state.value === "unavailable") && rangeField.value?.parentElement?.contains(document.activeElement)) {
      page.value?.element?.focusHeading({ preventScroll: true });
    }
  }
}

function changeRange(event: CustomEvent<SelectChangeRequestDetail>) {
  const next = analyticsRanges.find(item => String(item.days) === event.detail.value);
  if (next) {
    (event.currentTarget as SelectElement).value = event.detail.value;
    weekChoice.value = "";
    range.value = next.days;
  }
}

function changeWeek(event: CustomEvent<SelectChangeRequestDetail>) {
  const value = event.detail.value;
  if (value && data.value?.weeks.includes(value)) {
    (event.currentTarget as SelectElement).value = value;
    weekChoice.value = value;
  }
}

function href(topic: AnalyticsTopic, week?: string, feedback?: AnalyticsFeedback) {
  return analyticsExplorerPath(accepted.value!.bounds, topic.id, props.contextSearch, week, feedback);
}

function navigate(event: MouseEvent, path?: string) {
  if (event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
  const target = event.currentTarget as HTMLAnchorElement;
  event.preventDefault();
  emit("navigate", path ?? target.pathname + target.search);
}

const viewResult = computed<ViewResultValue>(() => {
  switch (state.value) {
    case "loading": {
      if (!accepted.value) return { state: "loading", heading: "Loading analytics…" };
      const applied = analyticsRanges.find(item => item.days === accepted.value?.range)?.label;
      const pending = analyticsRanges.find(item => item.days === range.value)?.label;
      return {
        state: "refreshing", heading: "Updating analytics. Showing previous results.",
        ...(applied && pending ? { description: `Showing results for ${applied} while ${pending} loads.` } : {}),
      };
    }
    case "denied": return { state: "unavailable", heading: "Only tenant administrators can view topic analytics." };
    case "session": return {
      state: "unavailable", heading: "Sign in again to view topic analytics.",
      ...(signIn ? { action: { label: "Sign in", disabled: signIn.pending.value } } : {}),
    };
    case "unavailable": return { state: "unavailable", heading: "Topic analytics is unavailable in this workspace." };
    case "error": return {
      state: "error", heading: "Topic analytics could not load",
      description: "Unable to retrieve topic analytics for the selected period.",
      action: { label: "Reload topic analytics" },
    };
    case "ready": {
      if (classified.value) return { state: "ready" };
      const hasConversations = conversations.value > 0;
      const guidance = hasConversations
        ? "Topics are assigned after 24 hours of inactivity."
        : "Check back after conversations have taken place.";
      return {
        state: hasConversations ? "no-results" : "empty",
        heading: hasConversations ? "Waiting for topics" : "No conversation activity",
        description: canWidenRange.value ? `${guidance} You can also choose a wider date range.` : guidance,
      };
    }
  }
});
const feedbackResult = computed<ViewResultValue>(() => {
  if (!data.value) return viewResult.value;
  const quality = data.value.feedback_quality;
  if (feedbackRows.value.length || (quality && rated(quality) > 0)) return { state: "ready" };
  if (!quality) return { state: "unavailable", heading: "Feedback data is unavailable" };
  return {
    state: "empty",
    heading: "No feedback in this period",
    description: canWidenRange.value
      ? "Choose a wider date range to look for feedback."
      : "Feedback appears here after someone rates an assistant response.",
  };
});
function recoverResult() {
  if (state.value === "session") void signIn?.start();
  else if (state.value === "error") void load({ keepFocus: true, force: true });
}

watch([() => props.repository, () => props.contextKey, range], ([repository, context], [previousRepository, previousContext]) => {
  const retainContent = repository === previousRepository && context === previousContext;
  const force = previousContext !== undefined && context !== previousContext;
  void load({ retainContent, force });
}, { immediate: true });
onMounted(() => page.value?.element?.focusHeading({ preventScroll: true }));
onBeforeUnmount(() => request?.abort());
holdStartupWhile(() => state.value === "loading");
</script>

<template>
  <main class="lab-main" aria-labelledby="agents-page-heading">
    <AgentLabLayout active-page="analytics" :menu-open="menuOpen" :link="link"
      @navigate="navigate" @open-navigation="$emit('open-navigation', $event)">
      <AcornPageContent ref="page" :value="pageContent" :tabs="tabs" :active-tab="activeTab"
        tabs-label="Analytics sections" @tabs-change-request="changeTab($event.detail.value)">
        <template v-if="state !== 'denied' && state !== 'session' && state !== 'unavailable'" #tab-controls>
          <AcornForm layout="horizontal" control-size="sm">
            <form @submit.prevent>
              <label :for="rangeId" class="sr-only">Analytics date range</label>
              <span :id="scopeId" hidden>Tenant-wide</span>
              <AcornSelect :value="String(range)" controlled @select-change-request="changeRange">
                <select :id="rangeId" ref="rangeField" :aria-describedby="scopeId" data-acorn-select-control>
                  <option v-for="item in analyticsRanges" :key="item.days" :value="String(item.days)">{{ item.label }}</option>
                </select>
              </AcornSelect>
            </form>
          </AcornForm>
        </template>
        <template #default="{ tab }">
          <AcornStack v-if="tab === activeTab && tab === 'topics'" data-composition-type="report">
            <MetricCard
              v-if="conversations" tile class="analytics-classification-metric"
              :label="classified ? 'Classified conversations' : 'Conversations'"
              :value="classified ? `${number(classified)} of ${number(conversations)}` : number(conversations)"
              :info="classified ? 'Conversations assigned a topic out of all conversations in the selected date range.' : 'Total conversations in the selected date range.'"
              :chart="classificationTrend" chart-summary="Classified conversations per week"
              :delta-badge="classificationDelta" :delta-description="classified ? 'vs. prior week' : 'classified vs. prior week'"
            />
            <AnalyticsEmptyResult v-if="viewResult.state === 'empty' || viewResult.state === 'no-results'" :value="viewResult" />
            <AcornViewResult v-else-if="state !== 'ready'" :value="viewResult" @view-result-action-request="recoverResult" />
            <template v-if="accepted && data && classified">
                <AcornReportCard variant="chart" :representations="['chart', 'table']" view-switch-size="compact" role="region" aria-labelledby="analytics-totals">
                  <AcornHeading slot="heading" size="md"><h2 id="analytics-totals">Conversations by topic</h2></AcornHeading>
                  <AcornChart :value="totalsChart" :config="totalsConfig" :number-format="countFormat" kind="bar" label="Conversation totals by topic" locale="en-US" />
                  <AcornTable slot="drilldown" variant="summary">
                    <table v-responsive-columns="tableColumns.topicTotals" aria-label="Topic totals">
                      <thead><tr><th scope="col">Topic</th><th scope="col" data-acorn-table-numeric>Conversations</th></tr></thead>
                      <tbody>
                        <tr v-for="{ topic, count } in totals" :key="topic.id">
                          <th scope="row"><AcornButton variant="link" size="xs"><a data-acorn-table-row-highlight :href="href(topic)" @click="navigate">{{ analyticsTopicLabel(topic) }}</a></AcornButton></th>
                          <td data-acorn-table-numeric>{{ number(count) }}</td>
                        </tr>
                      </tbody>
                    </table>
                  </AcornTable>
                </AcornReportCard>
                <AcornReportCard variant="chart" chart-height="400" :representations="['chart', 'table']" view-switch-size="compact" role="region" aria-labelledby="analytics-trends">
                  <AcornHeading slot="heading" size="md"><h2 id="analytics-trends">{{ trendTitle }}</h2></AcornHeading>
                  <AcornMenu slot="actions" data-report-chart-control="measure" :label="trendOptionsLabel" placement="bottom-end"
                    @menu-select="trendMeasure = selectedMeasure($event) ?? trendMeasure">
                    <AcornButton variant="secondary" size="icon-sm">
                      <button type="button" :aria-label="trendOptionsLabel" data-acorn-menu-trigger>
                        <AppIcon name="action.more" data-acorn-button-icon="start" />
                      </button>
                    </AcornButton>
                    <div data-acorn-menu-content hidden>
                      <AcornMenuItem v-for="measure in measures" :key="measure.value" :value="measure.value"
                        role="menuitemradio" :aria-checked="trendMeasure === measure.value">
                        <AppIcon :name="measure.icon" />
                        <span data-acorn-row-copy>{{ measure.label }}</span>
                        <AppIcon name="status.success" data-acorn-row-check />
                      </AcornMenuItem>
                    </div>
                  </AcornMenu>
                  <AcornChart :value="trendChart" :config="trendConfig" :number-format="trendMeasure === 'share' ? shareFormat : countFormat"
                    kind="line" label="Weekly topic trends" :summary="trendSummary" locale="en-US" />
                  <AcornStack slot="drilldown">
                    <AcornForm layout="horizontal" control-size="sm">
                      <form @submit.prevent>
                        <AcornFormField label="Conversation creation week" layout="horizontal">
                          <AcornSelect :value="selectedWeek" controlled @select-change-request="changeWeek">
                            <select data-acorn-select-control>
                              <option v-for="week in data.weeks" :key="week" :value="week">{{ formatWeek(week) }}</option>
                            </select>
                          </AcornSelect>
                        </AcornFormField>
                      </form>
                    </AcornForm>
                    <AcornTable variant="summary">
                      <table v-responsive-columns="tableColumns.topicWeek" :aria-label="trendMeasure === 'count' ? 'Topics in the selected week' : undefined">
                        <caption v-if="trendMeasure === 'share'">
                          <AcornText size="sm" tone="secondary"><span>{{ trendShareLabel }} in the selected week</span></AcornText>
                        </caption>
                        <thead><tr><th scope="col">Topic</th><th scope="col" data-acorn-table-numeric>{{ trendMeasure === 'share' ? 'Share' : 'Conversations' }}</th></tr></thead>
                        <tbody>
                          <tr v-for="topic in topTopics" :key="topic.id">
                            <th scope="row"><AcornButton variant="link" size="xs"><a data-acorn-table-row-highlight :href="href(topic, selectedWeek)" @click="navigate">{{ analyticsTopicLabel(topic) }}</a></AcornButton></th>
                            <td data-acorn-table-numeric>{{ format(trendValue(topic, weekIndex), trendMeasure) }}</td>
                          </tr>
                        </tbody>
                      </table>
                    </AcornTable>
                  </AcornStack>
                </AcornReportCard>
            </template>
          </AcornStack>
          <AcornStack v-else-if="tab === activeTab && tab === 'feedback'" data-composition-type="report" role="region" aria-label="Feedback report">
            <AcornViewResult v-if="state === 'loading' && accepted" :value="viewResult" />
            <FeedbackQualityReport v-if="feedbackResult.state === 'ready'" :quality="data?.feedback_quality" />
            <AcornReportCard v-if="feedbackResult.state === 'ready'" variant="chart" :representations="['chart', 'table']" view-switch-size="compact" role="region" aria-labelledby="analytics-feedback">
              <AcornHeading slot="heading" size="md"><h2 id="analytics-feedback">Feedback by topic</h2></AcornHeading>
              <AcornMenu v-if="feedbackRows.length" slot="actions" data-report-chart-control="measure"
                label="Feedback by topic chart options" placement="bottom-end"
                @menu-select="feedbackMeasure = selectedMeasure($event) ?? feedbackMeasure">
                <AcornButton variant="secondary" size="icon-sm">
                  <button type="button" aria-label="Feedback by topic chart options" data-acorn-menu-trigger>
                    <AppIcon name="action.more" data-acorn-button-icon="start" />
                  </button>
                </AcornButton>
                <div data-acorn-menu-content hidden>
                  <AcornMenuItem v-for="measure in measures" :key="measure.value" :value="measure.value"
                    role="menuitemradio" :aria-checked="feedbackMeasure === measure.value">
                    <AppIcon :name="measure.icon" />
                    <span data-acorn-row-copy>{{ measure.label }}</span>
                    <AppIcon name="status.success" data-acorn-row-check />
                  </AcornMenuItem>
                </div>
              </AcornMenu>
              <AcornChart v-if="feedbackRows.length" :value="feedbackChart" :config="feedbackConfig" :number-format="feedbackMeasure === 'share' ? shareFormat : countFormat" kind="bar" label="Rated responses by topic" locale="en-US" />
              <ReportEmptyState v-else role="status" icon="concept.feedback" :value="{ heading: 'No ratings available by topic', headingLevel: 3 }" />
              <AcornTable v-if="feedbackRows.length" slot="drilldown" variant="summary">
                <table v-responsive-columns="tableColumns.topicFeedback" :aria-label="feedbackMeasure === 'count' ? 'Feedback totals' : undefined" class="analytics-feedback-table">
                  <caption v-if="feedbackMeasure === 'share'">
                    <AcornText size="sm" tone="secondary"><span>{{ feedbackShareLabel }} by topic</span></AcornText>
                  </caption>
                  <thead><tr><th scope="col">Topic</th><th v-for="rating in ratings" :key="rating.id" scope="col" data-acorn-table-numeric>{{ rating.label }}</th></tr></thead>
                  <tbody>
                    <tr v-for="row in feedbackRows" :key="row.id">
                      <th scope="row">{{ row.label }}</th>
                      <td v-for="rating in ratings" :key="rating.id" data-acorn-table-numeric>
                        <AcornButton v-if="row.topic && row.feedback[rating.id]" variant="link" size="xs"><a
                          :href="href(row.topic, undefined, rating.id)"
                          :data-acorn-table-row-highlight="ratings.every(other => other.id === rating.id || !row.feedback[other.id]) ? '' : undefined"
                          :aria-label="`${row.label}: ${rating.label}, ${format(feedbackValue(row.feedback, rating.id), feedbackMeasure)}`"
                          @click="navigate"
                        >{{ format(feedbackValue(row.feedback, rating.id), feedbackMeasure) }}</a></AcornButton>
                        <template v-else>{{ format(feedbackValue(row.feedback, rating.id), feedbackMeasure) }}</template>
                      </td>
                    </tr>
                  </tbody>
                </table>
              </AcornTable>
            </AcornReportCard>
            <AnalyticsEmptyResult v-else-if="accepted" :value="feedbackResult" icon="concept.feedback" />
            <AcornViewResult v-else :value="feedbackResult" @view-result-action-request="recoverResult" />
          </AcornStack>
        </template>
      </AcornPageContent>
    </AgentLabLayout>
  </main>
</template>

<style scoped>
.analytics-classification-metric {
  inline-size: min(100%, 22rem);
}

.analytics-feedback-table th {
  white-space: normal;
  overflow-wrap: anywhere;
}
</style>
