<template>
  <!-- Master Agent: Show content directly without container wrapper -->
  <div v-if="isMasterAgent" class="master-agent-content">
    <!-- Nested Containers (Tools, Sub-agents) -->
    <TimelineContainer 
      v-for="child in container.children" 
      :key="child.id"
      :container="child"
      class="nested-container"
    />
    
    <!-- Block-Based Content Rendering -->
    <template v-for="block in blocks" :key="block.stage">
      <div v-if="block.chunks.length > 0" class="content-block">
        <div class="block-section">
          <div v-if="block.stage === 'input'" class="input-block">
            <div v-if="shouldShowBlockHeader(block)" class="block-header">
              <DocumentTextIcon class="block-icon" />
              <span class="block-title">Input</span>
            </div>
            <div class="block-content" :class="{ 'no-header': !shouldShowBlockHeader(block) }">
              <pre class="json-content">{{ formatBlockContent(block) }}</pre>
            </div>
          </div>
          
          <div v-else-if="block.stage === 'progress'" class="progress-block">
            <div v-if="shouldShowBlockHeader(block)" class="block-header">
              <ClockIcon class="block-icon" />
              <span class="block-title">Progress</span>
            </div>
            <div class="block-content" :class="{ 'no-header': !shouldShowBlockHeader(block) }">
              <div v-for="chunk in block.chunks" :key="chunk.timestamp" class="progress-item">
                {{ formatChunkContent(chunk) }}
              </div>
            </div>
          </div>
          
          <div v-else-if="block.stage === 'result'" class="result-block">
            <div v-if="shouldShowBlockHeader(block)" class="block-header">
              <CheckCircleIcon class="block-icon" />
              <span class="block-title">Results</span>
            </div>
            <div class="block-content" :class="{ 'no-header': !shouldShowBlockHeader(block) }">
              <div v-if="block.isTextContent" class="text-result">{{ block.aggregatedContent }}</div>
              <div v-else class="structured-results">
                <div v-for="chunk in block.chunks" :key="chunk.timestamp" class="result-item">
                  <pre v-if="chunk.display_config?.type === 'json'" class="json-content">{{ formatChunkContent(chunk) }}</pre>
                  <div v-else class="text-content">{{ formatChunkContent(chunk) }}</div>
                </div>
              </div>
            </div>
          </div>
        </div>
      </div>
    </template>
  </div>

  <!-- Regular Containers: Show with wrapper -->
  <div v-else class="timeline-container" :class="containerClasses">
    <!-- Container Header -->
    <div 
      class="container-header"
      :class="headerClasses"
      @click="toggleExpanded"
    >
      <div class="header-left">
        <!-- Status Icon -->
        <div class="status-icon" :class="statusIconClasses">
          <component :is="statusIconComponent" class="w-4 h-4" />
        </div>
        
        <!-- Title -->
        <span class="container-title">{{ container.title }}</span>
        
        <!-- Duration Badge -->
        <span v-if="serverDuration" class="duration-badge">{{ serverDuration }}</span>
      </div>
      
      <!-- Expand/Collapse Arrow -->
      <div v-if="container.expandable" class="expand-arrow" :class="{ 'rotated': isExpanded }">
        <component :is="expandIconComponent" class="w-3.5 h-3.5" />
      </div>
    </div>
    
    <!-- Container Content (Expandable) -->
    <div v-if="shouldShowContent" class="container-content">
      <!-- Nested Containers -->
      <TimelineContainer 
        v-for="child in container.children" 
        :key="child.id"
        :container="child"
        class="nested-container"
      />
      
      <!-- Block-Based Content Rendering (Same as Master Agent) -->
      <template v-for="block in blocks" :key="block.stage">
        <div v-if="block.chunks.length > 0" class="content-block">
          <div class="block-section">
            <div v-if="block.stage === 'input'" class="input-block">
              <div v-if="shouldShowBlockHeader(block)" class="block-header">
                <DocumentTextIcon class="block-icon" />
                <span class="block-title">Input</span>
              </div>
              <div class="block-content" :class="{ 'no-header': !shouldShowBlockHeader(block) }">
                <pre class="json-content">{{ formatBlockContent(block) }}</pre>
              </div>
            </div>
            
            <div v-else-if="block.stage === 'progress'" class="progress-block">
              <div v-if="shouldShowBlockHeader(block)" class="block-header">
                <ClockIcon class="block-icon" />
                <span class="block-title">Progress</span>
              </div>
              <div class="block-content" :class="{ 'no-header': !shouldShowBlockHeader(block) }">
                <div v-for="chunk in block.chunks" :key="chunk.timestamp" class="progress-item">
                  {{ formatChunkContent(chunk) }}
                </div>
              </div>
            </div>
            
            <div v-else-if="block.stage === 'result'" class="result-block">
              <div v-if="shouldShowBlockHeader(block)" class="block-header">
                <CheckCircleIcon class="block-icon" />
                <span class="block-title">Results</span>
              </div>
              <div class="block-content" :class="{ 'no-header': !shouldShowBlockHeader(block) }">
                <div v-if="block.isTextContent" class="text-result">{{ block.aggregatedContent }}</div>
                <div v-else class="structured-results">
                  <div v-for="chunk in block.chunks" :key="chunk.timestamp" class="result-item">
                    <pre v-if="chunk.display_config?.type === 'json'" class="json-content">{{ formatChunkContent(chunk) }}</pre>
                    <div v-else class="text-content">{{ formatChunkContent(chunk) }}</div>
                  </div>
                </div>
              </div>
            </div>
          </div>
        </div>
      </template>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, ref } from 'vue'
import type { TimelineContainer } from '@/types/unifiedEvents'
import { ChunkState, ChunkStatus } from '@/types/enums'

import { useIconSystem } from '@/composables/useIconSystem'
import { DocumentTextIcon, ClockIcon, CheckCircleIcon } from '@heroicons/vue/24/outline'

interface Props {
  container: TimelineContainer
}

const props = defineProps<Props>()

// Use the icon system
const { getIconComponent } = useIconSystem()

// Check if this is the Master Agent container
const isMasterAgent = computed(() => {
  return props.container.title === 'MasterAgent' ||
         props.container.chunks.some(chunk => chunk.call_name === 'MasterAgent')
})

// Group chunks into blocks by stage
const blocks = computed(() => {
  const chunks = props.container.chunks || []
  const contentChunks = chunks
    .filter(chunk => chunk.content && chunk.content !== null && chunk.stage !== 'start' && chunk.stage !== 'end')
    .sort((a, b) => new Date(a.timestamp).getTime() - new Date(b.timestamp).getTime())

  // Group by stage
  const blockMap = new Map()
  
  contentChunks.forEach((chunk: any) => {
    const stage = chunk.stage
    if (!blockMap.has(stage)) {
      blockMap.set(stage, {
        stage,
        chunks: [],
        isTextContent: false,
        aggregatedContent: ''
      })
    }
    blockMap.get(stage).chunks.push(chunk)
  })

  // Process result blocks for text aggregation
  if (blockMap.has('result')) {
    const resultBlock = blockMap.get('result')
    const textResults = resultBlock.chunks.filter((chunk: any) => chunk.display_config?.type === 'text')
    
    if (textResults.length > 0) {
      resultBlock.isTextContent = true
      const contentParts = textResults.map((chunk: any) => {
        // Handle nested content structure like {"content": "token"}
        if (typeof chunk.content === 'object' && chunk.content.content) {
          return chunk.content.content
        }
        // Handle direct content
        return typeof chunk.content === 'string' ? chunk.content : String(chunk.content)
      }).filter((content: any) => content !== null && content !== undefined && content !== '')
      
      resultBlock.aggregatedContent = contentParts.join('')
    }
  }

  return Array.from(blockMap.values())
})

// Format block content (for input blocks)
const formatBlockContent = (block: any): string => {
  if (block.chunks.length === 0) return ''
  const chunk = block.chunks[0]
  return formatChunkContent(chunk)
}

// Format individual chunk content
const formatChunkContent = (chunk: any): string => {
  if (!chunk.content) return ''
  
  if (chunk.display_config?.type === 'json') {
    try {
      const content: any = typeof chunk.content === 'string' ? JSON.parse(chunk.content) : chunk.content
      return JSON.stringify(content, null, 2)
    } catch {
      return JSON.stringify(chunk.content, null, 2)
    }
  }
  
  return typeof chunk.content === 'string' ? chunk.content : JSON.stringify(chunk.content, null, 2)
}

// Check if block header should be shown based on display_config
const shouldShowBlockHeader = (block: any): boolean => {
  // Check if any chunk in the block has show_header set to false
  const hasShowHeaderFalse = block.chunks.some((chunk: any) => 
    chunk.display_config?.show_header === false
  )
  
  // For master agent result blocks, hide header if show_header is false
  if (isMasterAgent.value && block.stage === 'result' && hasShowHeaderFalse) {
    return false
  }
  
  // Default to showing headers for all other cases
  return true
}

// Reactive state for expansion - use local ref that syncs with container
const isExpanded = ref(props.container.expanded)

// Should show content (always show if not expandable, or when expanded)
const shouldShowContent = computed(() => {
  return !props.container.expandable || isExpanded.value;
})

// Container styling classes - Backend-driven status styling
const containerClasses = computed(() => {
  // Get the latest chunk to determine current state
  const latestChunk = props.container.chunks[props.container.chunks.length - 1]
  const currentState = latestChunk?.state
  const currentStatus = latestChunk?.status
  
  return {
    // Legacy classes for compatibility
    'has-error': props.container.hasError,
    'is-complete': props.container.isComplete,
    'is-expandable': props.container.expandable,
    'is-expanded': isExpanded.value,
    
    // Backend-driven state styling (ChatGPT-inspired subtle backgrounds)
    'state-active': currentState === ChunkState.ACTIVE,
    'state-complete': currentState === ChunkState.COMPLETE,
    'state-cancelled': currentState === ChunkState.CANCELLED,
    'state-timeout': currentState === ChunkState.TIMEOUT,
    
    // Backend-driven status styling
    'status-success': currentStatus === ChunkStatus.SUCCESS,
    'status-error': currentStatus === ChunkStatus.ERROR,
    'status-warning': currentStatus === ChunkStatus.WARNING
  }
})

// Header styling classes
const headerClasses = computed(() => ({
  'clickable': props.container.expandable,
  'has-error': props.container.hasError
}))

// Toggle expansion
function toggleExpanded() {
  if (props.container.expandable) {
    isExpanded.value = !isExpanded.value;
    props.container.expanded = isExpanded.value;
  }
}

// Status icon component - Backend-driven with state/status awareness
const statusIconComponent = computed(() => {
  // Get the latest chunk to determine current state/status
  const latestChunk = props.container.chunks[props.container.chunks.length - 1]
  const currentState = latestChunk?.state
  const currentStatus = latestChunk?.status
  
  // Priority 1: Use backend-provided icon from latest chunk
  if (latestChunk?.display_config?.icon) {
    return getIconComponent(latestChunk.display_config.icon)
  }
  
  // Priority 2: Status-based icons
  if (currentStatus === ChunkStatus.SUCCESS) return getIconComponent('check_circle')
  if (currentStatus === ChunkStatus.ERROR) return getIconComponent('x_circle')
  if (currentStatus === ChunkStatus.WARNING) return getIconComponent('exclamation_triangle')
  
  // Priority 3: State-based icons  
  if (currentState === ChunkState.ACTIVE) return getIconComponent('clock')
  if (currentState === ChunkState.COMPLETE) return getIconComponent('check_circle')
  if (currentState === ChunkState.CANCELLED) return getIconComponent('x_mark')
  if (currentState === ChunkState.TIMEOUT) return getIconComponent('clock')
  
  // Priority 4: Container icon from START chunk
  const startChunk = props.container.chunks.find(c => c.stage === 'start')
  if (startChunk?.display_config?.icon) {
    return getIconComponent(startChunk.display_config.icon)
  }
  
  // Priority 5: Legacy fallback
  if (props.container.hasError) return getIconComponent('x_circle')
  if (props.container.isComplete) return getIconComponent('check_circle')
  return getIconComponent(props.container.icon || 'circle')
})

// Expand arrow icon component
const expandIconComponent = computed(() => getIconComponent('chevron_right'))

const statusIconClasses = computed(() => {
  // Get the latest chunk to determine current state/status
  const latestChunk = props.container.chunks[props.container.chunks.length - 1]
  const currentState = latestChunk?.state
  const currentStatus = latestChunk?.status
  
  // Determine color based on priority: status > state > legacy
  let colorClass = 'text-gray-500' // default
  if (currentStatus === ChunkStatus.SUCCESS) colorClass = 'text-emerald-500'
  else if (currentStatus === ChunkStatus.ERROR) colorClass = 'text-red-500'
  else if (currentStatus === ChunkStatus.WARNING) colorClass = 'text-yellow-500'
  else if (currentState === ChunkState.ACTIVE) colorClass = 'text-blue-500'
  else if (currentState === ChunkState.COMPLETE) colorClass = 'text-emerald-500'
  else if (currentState === ChunkState.CANCELLED) colorClass = 'text-gray-400'
  else if (currentState === ChunkState.TIMEOUT) colorClass = 'text-orange-500'
  else if (props.container.hasError) colorClass = 'text-red-500'
  else if (props.container.isComplete) colorClass = 'text-emerald-500'
  else if (!props.container.isComplete) colorClass = 'text-blue-500'
  
  return {
    [colorClass]: true,
    'animate-pulse': currentState === ChunkState.ACTIVE || (!currentState && !props.container.isComplete)
  }
})

// Completion detection based on END chunk
const isCompleted = computed(() => {
  const endChunk = props.container.chunks.find(chunk => chunk.stage === 'end')
  return endChunk && endChunk.state === 'complete'
})

// Server-provided duration from END chunk
const serverDuration = computed(() => {
  if (!isCompleted.value) return null
  
  const endChunk = props.container.chunks.find(chunk => chunk.stage === 'end')
  const durationMs = endChunk?.display_config?.duration_ms
  
  if (!durationMs) return null
  
  // Format duration consistently
  if (durationMs < 1000) return `${durationMs}ms`
  if (durationMs < 60000) return `${(durationMs / 1000).toFixed(1)}s`
  return `${(durationMs / 60000).toFixed(1)}m`
})

// Legacy duration calculation (kept for fallback)
const duration = computed(() => {
  const chunks = props.container.chunks
  if (chunks.length < 2) return null
  
  const start = new Date(chunks[0].timestamp)
  const end = new Date(chunks[chunks.length - 1].timestamp)
  const ms = end.getTime() - start.getTime()
  
  if (ms < 1000) return `${ms}ms`
  if (ms < 60000) return `${(ms / 1000).toFixed(1)}s`
  return `${(ms / 60000).toFixed(1)}m`
})
</script>

<style scoped>
/* Clean, professional styling that matches ChatGPT design principles */
.timeline-container {
  @apply bg-white rounded-lg shadow-sm border border-gray-200;
  @apply transition-all duration-200;
  @apply max-w-full overflow-hidden;
  @apply mb-4;
}

.timeline-container:hover {
  @apply shadow-md;
}

/* Legacy error styling for compatibility */
.timeline-container.has-error {
  @apply border-red-200 bg-red-50;
}

.timeline-container.is-complete {
  /* Remove legacy green border - let backend state/status handle styling */
}

/* Backend-driven state styling (ChatGPT-inspired) */
.timeline-container.state-active {
  @apply border-blue-200 bg-blue-50/30;
  animation: subtle-pulse 2s ease-in-out infinite;
}

.timeline-container.state-complete {
  /* Clean completion - no border highlighting, just return to default */
}

.timeline-container.state-cancelled {
  @apply border-gray-300 bg-gray-50/50;
}

.timeline-container.state-timeout {
  @apply border-orange-200 bg-orange-50/30;
}

/* Backend-driven status styling */
.timeline-container.status-success {
  /* Clean success - no border highlighting */
}

.timeline-container.status-error {
  @apply border-red-300 bg-red-50/30;
}

.timeline-container.status-warning {
  @apply border-yellow-300 bg-yellow-50/30;
}

/* Subtle pulse animation for active states */
@keyframes subtle-pulse {
  0%, 100% {
    box-shadow: 0 1px 3px 0 rgba(0, 0, 0, 0.1), 0 1px 2px 0 rgba(0, 0, 0, 0.06);
  }
  50% {
    box-shadow: 0 1px 3px 0 rgba(59, 130, 246, 0.15), 0 1px 2px 0 rgba(59, 130, 246, 0.1);
  }
}

/* Container Header */
.container-header {
  @apply flex items-center justify-between p-4;
  @apply bg-gray-50 rounded-t-lg;
}

.container-header.clickable {
  @apply cursor-pointer;
  @apply hover:bg-gray-50 transition-colors;
}

.container-header.has-error {
  @apply border-red-100;
}

.header-left {
  @apply flex items-center gap-3;
}

/* Status Icon */
.status-icon {
  @apply flex items-center justify-center;
  @apply w-5 h-5 rounded-full;
}

/* Title */
.container-title {
  @apply font-medium text-gray-900;
  @apply text-sm;
}

/* Duration Badge */
.duration-badge {
  @apply px-2 py-1 text-xs font-medium;
  @apply bg-gray-100 text-gray-600 rounded-md;
}

/* Expand Arrow */
.expand-arrow {
  @apply text-gray-400 transition-transform duration-200;
}

.expand-arrow.rotated {
  @apply rotate-90;
}

/* Container Content */
.container-content {
  @apply p-4;
  @apply space-y-4;
}

/* Block Sections */
.content-block {
  @apply space-y-4;
}

.block-section {
  @apply space-y-3;
}

/* Block Headers */
.block-header {
  @apply flex items-center gap-2 mb-2;
  @apply text-sm font-medium text-gray-700;
}

.block-icon {
  @apply w-4 h-4 text-gray-500;
}

.block-title {
  @apply text-gray-700;
}

/* Block Content */
.block-content {
  @apply pl-6;
}

.block-content.no-header {
  @apply pl-0;
}

/* Input Blocks */
.input-block .json-content {
  @apply bg-gray-50 text-gray-800 p-3 rounded text-xs;
  @apply font-mono border;
  @apply whitespace-pre-wrap break-words;
  @apply max-w-full overflow-hidden;
  word-break: break-word;
  overflow-wrap: break-word;
}

/* Progress Blocks */
.progress-item {
  @apply text-sm text-gray-600 mb-1;
}

/* Result Blocks */
.text-result {
  @apply text-sm text-gray-900 leading-relaxed;
  @apply whitespace-pre-wrap break-words;
}

.structured-results {
  @apply space-y-2;
}

.result-item .json-content {
  @apply bg-gray-50 text-gray-800 p-3 rounded text-xs;
  @apply font-mono border;
  @apply whitespace-pre-wrap break-words;
  @apply max-w-full overflow-hidden;
  word-break: break-word;
  overflow-wrap: break-word;
}

.result-item .text-content {
  @apply text-sm text-gray-700;
  @apply whitespace-pre-wrap break-words;
}

/* Master Agent Content (no container wrapper) */
.master-agent-content {
  @apply space-y-4;
}

.master-agent-content .nested-container {
  @apply ml-0 border-l-0 pl-0;
}

/* Nested Containers */
.nested-container {
  @apply ml-4 border-l-2 border-gray-200 pl-4;
}

/* Responsive adjustments */
@media (max-width: 640px) {
  .container-header {
    @apply p-3;
  }
  
  .container-content {
    @apply p-3 pt-0;
  }
  
  .container-title {
    @apply text-xs;
  }
  
  .duration-badge {
    @apply text-xs px-1.5 py-0.5;
  }
}
</style> 