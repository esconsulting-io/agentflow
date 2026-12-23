<script setup lang="ts">
import { computed, ref, useSlots } from "vue";
import { AcornButton, AcornChart, AcornMenu, AcornMenuItem, AcornReportCard } from "@es-agentflow/acorn-ui-vue";
import type { ChartConfig, ChartElement, ChartValue, MenuSelectDetail, ReportCardChartHeight, ReportCardDrilldownMode } from "@es-agentflow/acorn-ui-vue";
import type { AppIconName } from "../../lib/icons";
import { AcornHeading, AcornText } from "../AcornTypography";
import AppIcon from "../AppIcon.vue";
import ChartDrilldown from "./ChartDrilldown.vue";
import ReportEmptyState from "./ReportEmptyState.vue";

type DisplayMode = Exclude<ReportCardDrilldownMode, 'tabs'> | 'representations';
const formats = ['chart', 'table'] as const;

const props = withDefaults(defineProps<{
  title: string;
  description?: string;
  summary?: string;
  emptyHeading: string;
  emptyStatus?: boolean;
  value?: ChartValue;
  kind: ChartElement["kind"];
  config?: ChartConfig;
  numberFormat?: Intl.NumberFormatOptions;
  height?: ReportCardChartHeight;
  mode?: DisplayMode;
  configurable?: boolean;
  rowHeading?: string;
  paginated?: boolean;
  pageSize?: number;
}>(), { height: "250", mode: "none", rowHeading: "Date", paginated: true, pageSize: 5 });

const slots = useSlots();
const heightChoice = ref<ReportCardChartHeight>();
const modeChoice = ref<DisplayMode>();
const paginationChoice = ref<boolean>();
const pageSizeChoice = ref<number>();
const height = computed(() => heightChoice.value ?? props.height);
const mode = computed(() => modeChoice.value ?? props.mode);
const paginated = computed(() => paginationChoice.value ?? props.paginated);
const defaultPageSize = computed(() => Number.isSafeInteger(props.pageSize) && props.pageSize > 0 ? props.pageSize : 5);
const pageSize = computed(() => pageSizeChoice.value ?? defaultPageSize.value);
const drilldown = computed(() => mode.value !== "none" && Boolean(slots.drilldown || props.value?.data.length));
const config = computed<ChartConfig>(() => ({
  legend: "plain",
  ...props.config,
  ...(props.kind === "line" && props.config?.xAxis !== "time"
    ? { tooltip: { snap: "x", ...props.config?.tooltip } } : {}),
}));
const heights = ["250", "400"] as const;
const modes = [
  { value: "disclosure", label: "Collapsed disclosure", icon: "action.dropdown" },
  { value: "expanded", label: "Always visible", icon: "field.display-mode" },
  { value: "representations", label: "Switch between chart and table", icon: "page.analytics" },
] as const satisfies ReadonlyArray<{ value: DisplayMode; label: string; icon: AppIconName }>;
const pageSizes = computed(() => [...new Set([3, 5, 10, defaultPageSize.value])].sort((a, b) => a - b));

function selectAction(event: CustomEvent<MenuSelectDetail>) {
  const { value } = event.detail;
  if (value === "250" || value === "400") {
    heightChoice.value = value;
    return;
  }
  const selectedMode = modes.find(item => item.value === value);
  if (selectedMode) {
    modeChoice.value = selectedMode.value;
    return;
  }
  if (value === "toggle-pagination") paginationChoice.value = !paginated.value;
  const selectedSize = pageSizes.value.find(size => `rows-${size}` === value);
  if (selectedSize) pageSizeChoice.value = selectedSize;
}
</script>

<template>
  <AcornReportCard variant="chart" view-switch-size="compact" :chart-height="height"
    :representations="drilldown && mode === 'representations' ? formats : undefined"
    :drilldown-mode="drilldown && mode !== 'representations' ? mode : 'none'">
    <template #heading><AcornHeading size="md"><h2>{{ title }}</h2></AcornHeading></template>
    <template v-if="description" #description><AcornText size="sm" tone="secondary"><p>{{ description }}</p></AcornText></template>
    <template v-if="(configurable && value) || $slots.actions" #actions>
      <slot name="actions" />
      <AcornMenu v-if="configurable && value" :label="`${title} actions`" placement="bottom-end" @menu-select="selectAction">
        <AcornButton variant="secondary" size="icon-sm">
          <button type="button" data-acorn-menu-trigger :aria-label="`Actions for ${title}`"><AppIcon name="action.more" data-acorn-button-icon="start" /></button>
        </AcornButton>
        <div data-acorn-menu-content>
          <div data-acorn-row-group-label>Chart height</div>
          <AcornMenuItem v-for="size in heights" :key="size" role="menuitemradio" :value="size" :aria-checked="size === height">
            <AppIcon name="page.analytics" />{{ size }} px
          </AcornMenuItem>
          <hr>
          <div data-acorn-row-group-label>Drilldown display</div>
          <AcornMenuItem v-for="item in modes" :key="item.value" role="menuitemradio" :value="item.value" :aria-checked="item.value === mode">
            <AppIcon :name="item.icon" />{{ item.label }}
          </AcornMenuItem>
          <hr>
          <AcornMenuItem value="pagination"><AppIcon name="field.display-mode" />Table pagination</AcornMenuItem>
          <AcornMenu submenu-for="pagination" label="Table pagination">
            <div data-acorn-menu-content>
              <AcornMenuItem value="toggle-pagination"><AppIcon name="field.display-mode" />{{ paginated ? "Hide pagination" : "Show pagination" }}</AcornMenuItem>
              <AcornMenuItem v-for="size in pageSizes" :key="size" role="menuitemradio" :value="`rows-${size}`" :aria-checked="size === pageSize">
                <AppIcon name="field.display-mode" />{{ size }} rows per page
              </AcornMenuItem>
            </div>
          </AcornMenu>
        </div>
      </AcornMenu>
    </template>
    <slot name="before-chart" />
    <AcornChart v-if="value" :value="value" :kind="kind" :label="title" :summary="summary" :config="config" :number-format="numberFormat" locale="en-US" />
    <ReportEmptyState v-else variant="panel" :role="emptyStatus ? 'status' : undefined"
      :value="{ heading: emptyHeading, headingLevel: 3 }" />
    <template v-if="drilldown" #drilldown>
      <slot name="drilldown">
        <ChartDrilldown v-if="value" :value="value" :label="`${title} breakdown`" :row-heading="rowHeading" :number-format="numberFormat" :page-size="pageSize" :paginated="paginated" />
      </slot>
    </template>
  </AcornReportCard>
</template>
