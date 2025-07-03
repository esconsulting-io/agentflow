<template>
  <div class="rich-asset-display">
    <!-- Document Assets -->
    <div v-if="documentAssets.length > 0" class="document-assets">
      <h4 v-if="showHeaders" class="asset-section-header">Documents</h4>
      <div class="document-grid">
        <div 
          v-for="(asset, index) in documentAssets" 
          :key="index"
          class="document-card group"
        >
          <!-- Document Header -->
          <div class="document-header">
            <div class="document-icon-container">
              <DocumentIcon class="w-5 h-5 text-blue-500" />
            </div>
            <div class="document-meta">
              <div class="document-title">{{ asset.title || asset.filename }}</div>
              <div class="document-type">{{ asset.file_type || 'Document' }}</div>
            </div>
            <div v-if="asset.confidence" class="confidence-badge">
              {{ Math.round(asset.confidence * 100) }}%
            </div>
          </div>
          
          <!-- Document Description -->
          <div v-if="asset.description" class="document-description">
            {{ asset.description }}
          </div>
          
          <!-- Document Source -->
          <div v-if="asset.source" class="document-source">
            Source: {{ asset.source }}
          </div>
        </div>
      </div>
    </div>

    <!-- Website Assets - ChatGPT Style -->
    <div v-if="websiteAssets.length > 0" class="website-assets">
      <h4 v-if="showHeaders" class="asset-section-header">Sources</h4>
      <div class="website-grid">
        <div 
          v-for="(asset, index) in websiteAssets" 
          :key="index"
          class="website-card group"
          @click="openUrl(asset.url)"
        >
          <!-- Favicon and Header -->
          <div class="website-header">
            <div class="favicon-container">
              <img 
                v-if="asset.favicon" 
                :src="asset.favicon" 
                :alt="`${asset.domain} favicon`"
                class="favicon"
                @error="onFaviconError"
              />
              <div v-else class="favicon-fallback">
                <GlobeAltIcon class="w-4 h-4 text-gray-400" />
              </div>
            </div>
            <div class="website-meta">
              <div class="website-title">{{ asset.title }}</div>
              <div class="website-domain">{{ asset.domain || extractDomain(asset.url) }}</div>
            </div>
            <ExternalLinkIcon class="w-4 h-4 text-gray-400 opacity-0 group-hover:opacity-100 transition-opacity" />
          </div>
          
          <!-- Description -->
          <div v-if="asset.description" class="website-description">
            {{ asset.description }}
          </div>
          
          <!-- Preview Image -->
          <div v-if="asset.preview_image" class="website-preview">
            <img 
              :src="asset.preview_image" 
              :alt="asset.title"
              class="preview-image"
              @error="onImageError"
            />
          </div>
        </div>
      </div>
    </div>

    <!-- Strategy Lists -->
    <div v-if="strategyAssets.length > 0" class="strategy-assets">
      <h4 v-if="showHeaders" class="asset-section-header">Strategies</h4>
      <div class="strategy-list">
        <div 
          v-for="(asset, index) in strategyAssets" 
          :key="index"
          class="strategy-card"
        >
          <div class="strategy-header">
            <ListBulletIcon class="w-5 h-5 text-blue-500" />
            <span class="strategy-title">{{ asset.title }}</span>
          </div>
          <ul class="strategy-items">
            <li 
              v-for="(item, itemIndex) in asset.items" 
              :key="itemIndex"
              class="strategy-item"
            >
              <div class="strategy-item-bullet"></div>
              <span>{{ item }}</span>
            </li>
          </ul>
        </div>
      </div>
    </div>

    <!-- Citations -->
    <div v-if="citationAssets.length > 0" class="citation-assets">
      <h4 v-if="showHeaders" class="asset-section-header">Citations</h4>
      <div class="citation-list">
        <div 
          v-for="(asset, index) in citationAssets" 
          :key="index"
          class="citation-card"
        >
          <div class="citation-header">
            <div class="citation-number">[{{ asset.id }}]</div>
            <div class="citation-meta">
              <div class="citation-title">{{ asset.title }}</div>
              <div class="citation-authors">
                {{ Array.isArray(asset.authors) ? asset.authors.join(', ') : asset.authors }}
                <span v-if="asset.year" class="citation-year">({{ asset.year }})</span>
              </div>
            </div>
          </div>
          <div v-if="asset.publication" class="citation-publication">
            {{ asset.publication }}
          </div>
          <a 
            v-if="asset.url" 
            :href="asset.url" 
            target="_blank" 
            rel="noopener noreferrer"
            class="citation-url"
          >
            {{ asset.url }}
            <ExternalLinkIcon class="w-3 h-3 ml-1" />
          </a>
        </div>
      </div>
    </div>

    <!-- Insights Summary -->
    <div v-if="insightAssets.length > 0" class="insight-assets">
      <h4 v-if="showHeaders" class="asset-section-header">Key Insights</h4>
      <div class="insight-list">
        <div 
          v-for="(asset, index) in insightAssets" 
          :key="index"
          class="insight-card"
        >
          <div class="insight-header">
            <LightBulbIcon class="w-5 h-5 text-yellow-500" />
            <span class="insight-title">{{ asset.title }}</span>
            <div v-if="asset.confidence" class="confidence-badge">
              {{ Math.round(asset.confidence * 100) }}%
            </div>
          </div>
          <div class="insight-content">{{ asset.content }}</div>
          <div v-if="asset.source" class="insight-source">
            Source: {{ asset.source }}
          </div>
        </div>
      </div>
    </div>

    <!-- Charts and Visualizations -->
    <div v-if="chartAssets.length > 0" class="chart-assets">
      <h4 v-if="showHeaders" class="asset-section-header">Charts & Data</h4>
      <div class="chart-list">
        <div 
          v-for="(asset, index) in chartAssets" 
          :key="index"
          class="chart-card"
        >
          <div class="chart-header">
            <ChartBarIcon class="w-5 h-5 text-purple-500" />
            <span class="chart-title">{{ asset.title }}</span>
          </div>
          <div v-if="asset.description" class="chart-description">
            {{ asset.description }}
          </div>
          <!-- Chart data would be rendered here with a charting library -->
          <div class="chart-placeholder">
            <div class="chart-placeholder-text">Chart: {{ asset.chart_type || 'Visualization' }}</div>
          </div>
        </div>
      </div>
    </div>

    <!-- Error Details -->
    <div v-if="errorAssets.length > 0" class="error-assets">
      <h4 v-if="showHeaders" class="asset-section-header">Error Details</h4>
      <div class="error-list">
        <div 
          v-for="(asset, index) in errorAssets" 
          :key="index"
          class="error-card"
        >
          <div class="error-header">
            <ExclamationTriangleIcon class="w-5 h-5 text-red-500" />
            <span class="error-title">{{ asset.title || 'Error' }}</span>
            <div v-if="asset.severity" class="severity-badge" :class="getSeverityClass(asset.severity)">
              {{ asset.severity }}
            </div>
          </div>
          <div v-if="asset.message" class="error-message">{{ asset.message }}</div>
          <div v-if="asset.details" class="error-details">
            <pre class="error-details-text">{{ asset.details }}</pre>
          </div>
        </div>
      </div>
    </div>

    <!-- Generic Assets Fallback -->
    <div v-if="otherAssets.length > 0" class="other-assets">
      <h4 v-if="showHeaders" class="asset-section-header">Additional Information</h4>
      <div class="other-list">
        <div 
          v-for="(asset, index) in otherAssets" 
          :key="index"
          class="other-card"
        >
          <div class="other-header">
            <DocumentIcon class="w-5 h-5 text-gray-500" />
            <span class="other-title">{{ asset.title || asset.type || 'Asset' }}</span>
          </div>
          <div class="other-content">
            <pre class="other-content-text">{{ JSON.stringify(asset, null, 2) }}</pre>
          </div>
        </div>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import { 
  GlobeAltIcon, 
  ArrowTopRightOnSquareIcon as ExternalLinkIcon, 
  ListBulletIcon,
  LightBulbIcon,
  ChartBarIcon,
  ExclamationTriangleIcon,
  DocumentIcon
} from '@heroicons/vue/24/outline'

interface Props {
  assets: Array<any>
  showHeaders?: boolean
}

const props = withDefaults(defineProps<Props>(), {
  showHeaders: true
})

// Debug logging
console.log('RichAssetDisplay - Received assets:', props.assets.length)
props.assets.forEach((asset, i) => {
  console.log(`Asset ${i}:`, asset.type, asset.title || asset.filename)
})

// Categorize assets by type
const documentAssets = computed(() => 
  props.assets.filter(asset => asset.type === 'document')
)

const websiteAssets = computed(() => 
  props.assets.filter(asset => asset.type === 'website')
)

const strategyAssets = computed(() =>
  props.assets.filter(asset => asset.type === 'strategy_list' || asset.type === 'list')
)

const citationAssets = computed(() =>
  props.assets.filter(asset => asset.type === 'citation')
)

const insightAssets = computed(() =>
  props.assets.filter(asset => asset.type === 'insight' || asset.type === 'insights_summary')
    .flatMap(asset => asset.insights || [asset])
)

const chartAssets = computed(() =>
  props.assets.filter(asset => asset.type === 'chart' || asset.type === 'visualization')
)

const errorAssets = computed(() =>
  props.assets.filter(asset => asset.type === 'error' || asset.type === 'error_details')
)

const otherAssets = computed(() =>
  props.assets.filter(asset => 
    !['document', 'website', 'strategy_list', 'list', 'citation', 'insight', 'insights_summary', 'chart', 'visualization', 'error', 'error_details'].includes(asset.type)
  )
)

// Helper functions
function openUrl(url: string) {
  window.open(url, '_blank', 'noopener,noreferrer')
}

function extractDomain(url: string): string {
  try {
    return new URL(url).hostname.replace('www.', '')
  } catch {
    return 'Unknown'
  }
}

function onFaviconError(event: Event) {
  const img = event.target as HTMLImageElement
  img.style.display = 'none'
}

function onImageError(event: Event) {
  const img = event.target as HTMLImageElement
  img.style.display = 'none'
}

function getSeverityClass(severity: string): string {
  switch (severity?.toLowerCase()) {
    case 'high':
    case 'critical':
      return 'bg-red-100 text-red-700 border-red-200'
    case 'medium':
    case 'warning':
      return 'bg-yellow-100 text-yellow-700 border-yellow-200'
    case 'low':
    case 'info':
      return 'bg-blue-100 text-blue-700 border-blue-200'
    default:
      return 'bg-gray-100 text-gray-700 border-gray-200'
  }
}
</script>

<style scoped>
.rich-asset-display {
  @apply space-y-6 w-full overflow-hidden;
}

.asset-section-header {
  @apply text-sm font-semibold text-gray-700 mb-3 uppercase tracking-wide;
}

/* Website Assets - ChatGPT Style */
.website-grid {
  @apply grid gap-3;
  grid-template-columns: repeat(auto-fit, minmax(300px, 1fr));
}

.website-card {
  @apply bg-white border border-gray-200 rounded-lg p-4 hover:border-gray-300 hover:shadow-sm transition-all duration-200 cursor-pointer;
}

.website-header {
  @apply flex items-start gap-3 mb-2;
}

.favicon-container {
  @apply flex-shrink-0 w-6 h-6 flex items-center justify-center;
}

.favicon {
  @apply w-4 h-4 rounded;
}

.favicon-fallback {
  @apply w-4 h-4 flex items-center justify-center bg-gray-100 rounded;
}

.website-meta {
  @apply flex-1 min-w-0;
}

.website-title {
  @apply font-medium text-gray-900 text-sm line-clamp-1;
}

.website-domain {
  @apply text-xs text-gray-500;
}

.website-description {
  @apply text-sm text-gray-600 mb-3 line-clamp-2;
}

.website-preview {
  @apply rounded overflow-hidden bg-gray-100;
}

.preview-image {
  @apply w-full h-32 object-cover;
}

/* Strategy Assets */
.strategy-card {
  @apply bg-white border border-gray-200 rounded-lg p-4;
}

.strategy-header {
  @apply flex items-center gap-2 mb-3;
}

.strategy-title {
  @apply font-medium text-gray-900;
}

.strategy-items {
  @apply space-y-2;
}

.strategy-item {
  @apply flex items-start gap-2 text-sm text-gray-700;
}

.strategy-item-bullet {
  @apply w-1.5 h-1.5 bg-blue-500 rounded-full mt-2 flex-shrink-0;
}

/* Citation Assets */
.citation-card {
  @apply bg-white border border-gray-200 rounded-lg p-4 space-y-2;
}

.citation-header {
  @apply flex gap-3;
}

.citation-number {
  @apply text-xs font-mono font-medium text-blue-600 bg-blue-50 px-2 py-1 rounded flex-shrink-0;
}

.citation-title {
  @apply font-medium text-gray-900 text-sm;
}

.citation-authors {
  @apply text-sm text-gray-600;
}

.citation-year {
  @apply font-medium;
}

.citation-publication {
  @apply text-sm text-gray-500 italic;
}

.citation-url {
  @apply text-xs text-blue-600 hover:text-blue-700 hover:underline flex items-center;
}

/* Insight Assets */
.insight-card {
  @apply bg-gradient-to-r from-yellow-50 to-orange-50 border border-yellow-200 rounded-lg p-4 space-y-2;
}

.insight-header {
  @apply flex items-center gap-2;
}

.insight-title {
  @apply font-medium text-gray-900 flex-1;
}

.confidence-badge {
  @apply text-xs font-medium px-2 py-1 bg-green-100 text-green-700 rounded-full;
}

.insight-content {
  @apply text-sm text-gray-700;
}

.insight-source {
  @apply text-xs text-gray-500;
}

/* Chart Assets */
.chart-card {
  @apply bg-white border border-gray-200 rounded-lg p-4 space-y-3;
}

.chart-header {
  @apply flex items-center gap-2;
}

.chart-title {
  @apply font-medium text-gray-900;
}

.chart-description {
  @apply text-sm text-gray-600;
}

.chart-placeholder {
  @apply bg-gray-50 border-2 border-dashed border-gray-300 rounded-lg p-8 text-center;
}

.chart-placeholder-text {
  @apply text-sm text-gray-500;
}

/* Error Assets */
.error-card {
  @apply bg-red-50 border border-red-200 rounded-lg p-4 space-y-2;
}

.error-header {
  @apply flex items-center gap-2;
}

.error-title {
  @apply font-medium text-red-900 flex-1;
}

.severity-badge {
  @apply text-xs font-medium px-2 py-1 rounded-full border;
}

.error-message {
  @apply text-sm text-red-700;
}

.error-details {
  @apply bg-red-100 border border-red-200 rounded p-2;
}

.error-details-text {
  @apply text-xs text-red-800 font-mono whitespace-pre-wrap break-words;
}

/* Other Assets */
.other-card {
  @apply bg-white border border-gray-200 rounded-lg p-4 space-y-2;
}

.other-header {
  @apply flex items-center gap-2;
}

.other-title {
  @apply font-medium text-gray-900;
}

.other-content {
  @apply bg-gray-50 border border-gray-200 rounded p-2;
}

.other-content-text {
  @apply text-xs text-gray-700 font-mono whitespace-pre-wrap break-words;
}

/* Responsive Design */
@media (max-width: 640px) {
  .website-grid {
    grid-template-columns: 1fr;
  }
  
  .website-card {
    @apply p-3;
  }
  
  .citation-header {
    @apply flex-col gap-2;
  }
}

/* CSS Helper Classes */
.line-clamp-1 {
  overflow: hidden;
  display: -webkit-box;
  -webkit-box-orient: vertical;
  -webkit-line-clamp: 1;
}

.line-clamp-2 {
  overflow: hidden;
  display: -webkit-box;
  -webkit-box-orient: vertical;
  -webkit-line-clamp: 2;
}
</style> 