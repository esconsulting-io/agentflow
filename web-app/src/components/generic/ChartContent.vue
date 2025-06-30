<template>
  <div class="chart-content">
    <div class="chart-header">
      <h3 class="chart-title">{{ chartTitle }}</h3>
      <div class="chart-type-badge">
        <Badge variant="neutral" :text="chartType" />
        <span class="chart-library">Apex Charts</span>
      </div>
    </div>

    <!-- Real Apex Chart -->
    <div v-if="isValidApexConfig" class="chart-container">
      <apexchart
        :options="apexOptions"
        :series="apexSeries"
        :type="chartType"
        :height="chartHeight"
      />
    </div>

    <!-- Configuration Details -->
    <div class="chart-details">
      <div class="chart-section">
        <h4>Series Data:</h4>
        <div v-for="(series, index) in seriesData" :key="index" class="series-item">
          <span class="series-name">{{ series.name }}:</span>
          <span class="series-count">{{ series.dataCount }} data points</span>
        </div>
      </div>

      <div v-if="categories.length > 0" class="chart-section">
        <h4>X-Axis Categories:</h4>
        <div class="categories">{{ categories.join(', ') }}</div>
      </div>

      <div v-if="colors.length > 0" class="chart-section">
        <h4>Colors:</h4>
        <div class="color-palette">
          <div 
            v-for="(color, index) in colors" 
            :key="index" 
            class="color-swatch"
            :style="{ backgroundColor: color }"
            :title="color"
          >
            <span class="color-label">{{ color }}</span>
          </div>
        </div>
      </div>
    </div>

    <!-- Chart placeholder if not valid config -->
    <div v-if="!isValidApexConfig" class="chart-placeholder">
      <div class="placeholder-icon">📊</div>
      <div class="placeholder-text">
        <div class="placeholder-title">Apex Chart would render here</div>
        <div class="placeholder-subtitle">Ready for ApexCharts.js integration</div>
        <div class="placeholder-info">Type: {{ chartType }} | Height: {{ chartHeight }}</div>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import Badge from '../shared/Badge.vue'
import type { UnifiedTimelineEvent } from '@/types/unifiedEvents'

const props = defineProps<{
  event: UnifiedTimelineEvent
}>()

// Parse the chart data from event.content.result
const chartData = computed(() => {
  try {
    // Handle the event structure: event.content.result contains the JSON string
    const result = props.event?.content?.result
    if (!result) {
      console.error('No result found in event.content')
      return {}
    }
    
    const parsed = JSON.parse(result)
    // Handle nested chart_config structure
    if (parsed.chart_config) {
      return parsed.chart_config
    }
    return parsed
  } catch (e) {
    console.error('Failed to parse chart data:', e)
    return {}
  }
})

// Extract chart configuration
const chartTitle = computed(() => {
  return chartData.value.title?.text || 
         chartData.value.title || 
         'Chart'
})

const chartType = computed(() => {
  return chartData.value.chart?.type || chartData.value.type || 'bar'
})

const chartHeight = computed(() => {
  return chartData.value.chart?.height || chartData.value.height || 350
})

// Check if this is a valid Apex Charts configuration
const isValidApexConfig = computed(() => {
  const data = chartData.value
  return data.series && Array.isArray(data.series) && data.series.length > 0
})

// Apex Charts configuration
const apexOptions = computed(() => {
  const data = chartData.value
  return {
    chart: {
      type: chartType.value,
      height: chartHeight.value,
      toolbar: {
        show: true
      }
    },
    title: {
      text: chartTitle.value,
      align: data.title?.align || 'left'
    },
    xaxis: data.xaxis || {
      categories: data.categories || []
    },
    colors: data.colors || ['#3B82F6', '#10B981', '#F59E0B', '#EF4444', '#8B5CF6'],
    dataLabels: data.dataLabels || {
      enabled: false
    },
    plotOptions: data.plotOptions || {},
    stroke: {
      curve: 'smooth'
    }
  }
})

const apexSeries = computed(() => {
  return chartData.value.series || []
})

// Extract display data
const seriesData = computed(() => {
  const series = chartData.value.series || []
  return series.map((s: any) => ({
    name: s.name || 'Series',
    dataCount: Array.isArray(s.data) ? s.data.length : 0
  }))
})

const categories = computed(() => {
  return chartData.value.categories || 
         chartData.value.xaxis?.categories || 
         []
})

const colors = computed(() => {
  return chartData.value.colors || []
})
</script>

<style scoped>
.chart-content {
  @apply bg-white rounded-lg border border-gray-200 p-6;
}

.chart-header {
  @apply flex items-center justify-between mb-6;
}

.chart-title {
  @apply text-xl font-semibold text-gray-900;
}

.chart-type-badge {
  @apply flex items-center gap-2;
}

.chart-library {
  @apply text-sm text-gray-500;
}

.chart-container {
  @apply mb-6;
}

.chart-details {
  @apply space-y-4 border-t border-gray-100 pt-4;
}

.chart-section h4 {
  @apply text-sm font-medium text-gray-700 mb-2;
}

.series-item {
  @apply flex items-center gap-2 text-sm;
}

.series-name {
  @apply font-medium text-gray-900;
}

.series-count {
  @apply text-gray-600;
}

.categories {
  @apply text-sm text-gray-600;
}

.color-palette {
  @apply flex flex-wrap gap-2;
}

.color-swatch {
  @apply w-8 h-8 rounded border border-gray-300 flex items-center justify-center relative cursor-pointer;
}

.color-swatch:hover .color-label {
  opacity: 1;
}

.color-label {
  @apply absolute -bottom-6 left-1/2 transform -translate-x-1/2 text-xs text-gray-600 whitespace-nowrap;
  opacity: 0;
  transition: opacity 0.2s ease-in-out;
}

.chart-placeholder {
  @apply flex items-center justify-center p-12 bg-purple-50 rounded-lg border-2 border-dashed border-purple-200;
}

.placeholder-icon {
  @apply text-4xl mr-6;
}

.placeholder-title {
  @apply text-lg font-medium text-purple-700 mb-1;
}

.placeholder-subtitle {
  @apply text-purple-600 mb-2;
}

.placeholder-info {
  @apply text-sm text-purple-500;
}
</style> 