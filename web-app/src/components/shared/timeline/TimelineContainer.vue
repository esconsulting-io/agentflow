<template>
  <!-- Master Agent: Show content directly without container wrapper -->
  <div v-if="isMasterAgent" class="master-agent-content">
    <!-- Nested Containers -->
    <div 
      v-for="child in container.children" 
      :key="child.id"
      class="nested-container"
    >
      <TimelineContainer :container="child" />
    </div>

    <!-- Block-Based Content Rendering -->
    <template v-for="block in blocks" :key="block.stage">
      <div class="content-block">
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
          
          <div v-else-if="block.stage === 'result' && !isMasterAgent" class="result-block">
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
      <div v-else :class="containerClasses" class="timeline-container">
    <!-- Container Header -->
    <div 
      class="container-header"
      :class="{ 'clickable': container.expandable }"
      @click="toggleExpansion"
    >
      <div class="header-left">
        <!-- Status Icon (hidden for completed static states) -->
        <div v-if="shouldShowStatusIcon" class="status-icon" :class="headerIconClasses">
          <component :is="containerIcon" class="w-4 h-4" />
        </div>
        
        <!-- Title -->
        <span class="container-title">{{ container.title }}</span>
      </div>
      
      <div class="header-right">
        <!-- Status Pill -->
        <span v-if="statusPill.show" :style="statusPill.style" class="status-pill">
          {{ statusPill.text }}
        </span>
        
        <!-- Expand/Collapse Arrow -->
        <div v-if="container.expandable" class="expand-arrow">
          <component :is="expandIcon" class="w-3.5 h-3.5" />
        </div>
      </div>
    </div>

    <!-- Container Content -->
    <div v-if="shouldShowContent" class="container-content">
      <!-- Block-Based Content Rendering with Nested Containers Interleaved -->
      <template v-for="block in blocks" :key="block.stage">
        <div class="content-block">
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
            
            <div v-else-if="block.stage === 'result' && !isMasterAgent" class="result-block">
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
        
        <!-- Render Nested Containers after INPUT block -->
        <template v-if="block.stage === 'input'">
          <div 
            v-for="child in container.children" 
            :key="child.id"
            class="nested-container"
          >
            <TimelineContainer :container="child" />
          </div>
        </template>
      </template>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, ref } from 'vue'
import type { TimelineContainer } from '@/types/unifiedEvents'
import { ChunkState, ChunkStatus } from '@/types/enums'

import { useIconSystem } from '@/composables/useIconSystem'
import { DocumentTextIcon, ClockIcon, CheckCircleIcon, ChevronDownIcon, ChevronRightIcon } from '@heroicons/vue/24/outline'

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

// Content display logic
const formatChunkContent = (chunk: any): string => {
  const content = chunk.content
  
  if (!content) return ''
  
  // Handle nested content structure like {"content": "actual content"}
  if (typeof content === 'object' && content.content) {
    return String(content.content)
  }
  
  // Handle direct content
  if (typeof content === 'string') {
    return content
  }
  
  // Handle other object types
  if (typeof content === 'object') {
    return JSON.stringify(content, null, 2)
  }
  
  return String(content)
}

const formatBlockContent = (block: any): string => {
  if (block.chunks.length === 1) {
    return formatChunkContent(block.chunks[0])
  }
  
  // Multiple chunks - combine them
  return block.chunks.map((chunk: any) => formatChunkContent(chunk)).join('\n')
}

const shouldShowBlockHeader = (block: any): boolean => {
  // Check if any chunk in the block has show_header set to false
  const hasShowHeaderFalse = block.chunks.some((chunk: any) => 
    chunk.display_config?.show_header === false
  )
  
  // Hide header if show_header is false
  if (hasShowHeaderFalse) {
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

// Should show status icon (hide for completed static states)
const shouldShowStatusIcon = computed(() => {
  const latestChunk = props.container.chunks[props.container.chunks.length - 1]
  const currentState = latestChunk?.state
  
  // Hide icon for completed static states (success, error, warning)
  return currentState === ChunkState.ACTIVE || !currentState
})

// Container styling classes - Backend-driven status styling
const containerClasses = computed(() => {
  // Get the latest chunk to determine current state
  const latestChunk = props.container.chunks[props.container.chunks.length - 1]
  const currentState = latestChunk?.state
  const currentStatus = latestChunk?.status
  
  return {
    // Container state classes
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
const headerIconClasses = computed(() => {
  const latestChunk = props.container.chunks[props.container.chunks.length - 1]
  return {
    'icon-active': latestChunk?.state === ChunkState.ACTIVE,
    'icon-complete': latestChunk?.state === ChunkState.COMPLETE,
    'icon-error': latestChunk?.status === ChunkStatus.ERROR
  }
})

// Dynamic container icon - resolves the icon name from the container prop
const containerIcon = computed(() => {
  return getIconComponent(props.container.icon);
})

// Dynamic expand icon based on expansion state
const expandIcon = computed(() => {
  return isExpanded.value ? ChevronDownIcon : ChevronRightIcon
})

// Status pill configuration based on actual backend data structure
const statusPill = computed(() => {
  const latestChunk = props.container.chunks[props.container.chunks.length - 1]
  const currentStatus = latestChunk?.status
  const currentState = latestChunk?.state
  
  if (!currentState) {
    return { show: false, text: '', style: {} }
  }
  
  // Helper to generate style object from tokens
  const getPillStyle = (type: 'success' | 'error' | 'warning' | 'processing' | 'neutral') => {
    switch (type) {
      case 'success':
        return {
          backgroundColor: 'var(--status-success-bg)',
          color: 'var(--status-success-text)',
          border: '1px solid var(--status-success-border)'
        }
      case 'error':
        return {
          backgroundColor: 'var(--status-error-bg)',
          color: 'var(--status-error-text)',
          border: '1px solid var(--status-error-border)'
        }
      case 'warning':
        return {
          backgroundColor: 'var(--status-warning-bg)',
          color: 'var(--status-warning-text)',
          border: '1px solid var(--status-warning-border)'
        }
      case 'processing':
         return {
          backgroundColor: 'var(--status-processing-bg)',
          color: 'var(--status-processing-text)',
          border: '1px solid var(--status-processing-border)'
        }
      default: // Neutral / Complete
        return {
          backgroundColor: 'var(--gray-100)',
          color: 'var(--gray-800)',
          border: '1px solid var(--gray-200)'
        }
    }
  }

  // Priority 1: Show status-specific pills
  if (currentStatus) {
    switch (currentStatus) {
      case ChunkStatus.SUCCESS:
        return { show: true, text: 'Complete', style: getPillStyle('success') }
      case ChunkStatus.ERROR:
        return { show: true, text: 'Error', style: getPillStyle('error') }
      case ChunkStatus.WARNING:
        return { show: true, text: 'Warning', style: getPillStyle('warning') }
      case ChunkStatus.PARTIAL: // Treat partial as a warning for now
        return { show: true, text: 'Partial', style: getPillStyle('warning') }
    }
  }
  
  // Priority 2: Show state-based pills
  switch (currentState) {
    case ChunkState.ACTIVE:
      return { show: true, text: 'Running', style: getPillStyle('processing') }
    case ChunkState.COMPLETE:
      return { show: true, text: 'Complete', style: getPillStyle('neutral') }
    case ChunkState.CANCELLED:
      return { show: true, text: 'Cancelled', style: getPillStyle('neutral') }
    case ChunkState.TIMEOUT:
      return { show: true, text: 'Timeout', style: getPillStyle('warning') }
  }

  return { show: false, text: '', style: {} }
})

// Toggle expansion
const toggleExpansion = () => {
  if (props.container.expandable) {
    isExpanded.value = !isExpanded.value
  }
}

// Duration formatting
const formatDuration = (durationMs: number): string => {
  if (durationMs < 1000) {
    return `${durationMs}ms`
  } else if (durationMs < 60000) {
    return `${(durationMs / 1000).toFixed(1)}s`
  } else {
    const minutes = Math.floor(durationMs / 60000)
    const seconds = Math.floor((durationMs % 60000) / 1000)
    return `${minutes}m ${seconds}s`
  }
}
</script>

<style scoped>
/* Clean, professional styling that matches ChatGPT design principles - Design Token Enhanced */
.timeline-container {
  border: 1px solid var(--border-primary);
  border-radius: var(--radius-lg);
  box-shadow: var(--shadow-card);
  transition: var(--transition-all);
  overflow: hidden;
  margin-bottom: var(--space-4);
}

.timeline-container:hover {
  box-shadow: var(--shadow-card-hover);
}

/* Legacy classes removed - using new status system */

/* Backend-driven state styling (ChatGPT-inspired) */
.timeline-container.state-active {
  border-color: rgb(191 219 254);
  background-color: rgb(219 234 254 / 0.3);
  animation: subtle-pulse 2s ease-in-out infinite;
}

.timeline-container.state-complete {
  /* Clean completion - no border highlighting, just return to default */
}

.timeline-container.state-cancelled {
  border-color: rgb(209 213 219);
  background-color: rgb(249 250 251 / 0.5);
}

.timeline-container.state-timeout {
  border-color: rgb(254 215 170);
  background-color: rgb(255 237 213 / 0.3);
}

/* Backend-driven status styling */
.timeline-container.status-success {
  /* Clean success - no border highlighting */
}

.timeline-container.status-error {
  border-color: rgb(252 165 165);
  background-color: rgb(254 226 226 / 0.3);
}

.timeline-container.status-warning {
  border-color: rgb(253 224 71);
  background-color: rgb(254 249 195 / 0.3);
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

/* Container Header - Design Token Enhanced */
.container-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: var(--padding-card);
  background-color: var(--bg-secondary);
  border-bottom: 1px solid var(--border-primary);
}

.timeline-container.is-expanded .container-header {
  border-bottom: 1px solid var(--border-primary);
}

.timeline-container:not(.is-expanded) .container-header {
  border-bottom: 0;
}

.container-header.clickable {
  cursor: pointer;
  transition: var(--transition-colors);
}

.container-header.clickable:hover {
  background-color: var(--interactive-hover);
}

/* Legacy header error styling removed */

.header-left {
  display: flex;
  align-items: center;
  gap: 0.75rem;
}

.header-right {
  display: flex;
  align-items: center;
  gap: 0.75rem;
}

/* Status Icon */
.status-icon {
  display: flex;
  align-items: center;
  justify-content: center;
  width: 1.25rem;
  height: 1.25rem;
  border-radius: 9999px;
}

/* Title */
.container-title {
  font-weight: 500;
  color: rgb(17 24 39);
  font-size: 0.875rem;
}

/* Status Pill - Matches knowledge base search type pill styling */
.status-pill {
  padding: 0.25rem 0.5rem;
  font-size: 0.75rem;
  border-radius: 9999px;
  font-weight: 500;
}

/* Duration Badge */
.duration-badge {
  padding: 0.25rem 0.5rem;
  font-size: 0.75rem;
  font-weight: 500;
  background-color: rgb(243 244 246);
  color: rgb(75 85 99);
  border-radius: 0.375rem;
}

/* Expand Arrow */
.expand-arrow {
  color: rgb(156 163 175);
}

/* Container Content */
.container-content {
  padding: var(--padding-card);
  background-color: var(--bg-primary);
  space-y: var(--space-4);
}

/* Block Sections */
.content-block > * + * {
  margin-top: 1rem;
}

.block-section > * + * {
  margin-top: 0.75rem;
}

/* Block Headers */
.block-header {
  display: flex;
  align-items: center;
  gap: 0.5rem;
  margin-bottom: 0.5rem;
  font-size: 0.875rem;
  font-weight: 500;
  color: rgb(55 65 81);
}

.block-icon {
  width: 1rem;
  height: 1rem;
  color: rgb(107 114 128);
}

.block-title {
  color: rgb(55 65 81);
}

/* Block Content */
.block-content {
  padding-left: 1.5rem;
}

.block-content.no-header {
  padding-left: 0;
}

/* Input Blocks - Design Token Enhanced */
.input-block .json-content {
  background-color: var(--code-bg);
  color: var(--code-text);
  padding: var(--code-padding);
  border-radius: var(--code-radius);
  font-size: var(--code-font-size);
  font-family: ui-monospace, SFMono-Regular, "SF Mono", Consolas, "Liberation Mono", Menlo, monospace;
  border: 1px solid var(--code-border);
  line-height: var(--code-line-height);
  white-space: pre-wrap;
  word-break: break-word;
  overflow-wrap: break-word;
  max-width: 100%;
  overflow: hidden;
}

/* Progress Blocks */
.progress-item {
  font-size: 0.875rem;
  color: rgb(156 163 175); /* Changed from gray-600 to gray-400 for fainter text */
  margin-bottom: 0.25rem;
}

/* Result Blocks */
.text-result {
  font-size: var(--text-base); /* Increased from text-sm (14px) to text-base (16px) */
  color: var(--text-primary);
  line-height: var(--leading-relaxed);
  white-space: pre-wrap;
  word-break: break-word;
  margin-top: var(--space-6); /* Added spacing above final response */
}

.structured-results > * + * {
  margin-top: 0.5rem;
}

.result-item .json-content {
  background-color: var(--code-bg);
  color: var(--code-text);
  padding: var(--code-padding);
  border-radius: var(--code-radius);
  font-size: var(--code-font-size);
  font-family: ui-monospace, SFMono-Regular, "SF Mono", Consolas, "Liberation Mono", Menlo, monospace;
  border: 1px solid var(--code-border);
  line-height: var(--code-line-height);
  white-space: pre-wrap;
  word-break: break-word;
  overflow-wrap: break-word;
  max-width: 100%;
  overflow: hidden;
}

.result-item .text-content {
  font-size: 0.875rem;
  color: rgb(55 65 81);
  white-space: pre-wrap;
  word-break: break-word;
}

/* Master Agent Content (no container wrapper) */
.master-agent-content > * + * {
  margin-top: 1rem;
}

.master-agent-content .nested-container {
  margin-left: 0;
  border-left: 0;
  padding-left: 0;
}

/* Nested Containers - Now properly wrapped */
.nested-container {
  margin-left: 1rem;
  padding-left: 1rem;
  border-left: 2px solid var(--border-primary);
  position: relative;
  margin-top: 1rem; /* Add spacing between nested containers and surrounding blocks */
  margin-bottom: 1rem;
}

/* Mobile-First Touch Targets - 44px minimum as per design requirements */
@media (max-width: 640px) {
  .container-header {
    padding: var(--space-3);
    min-height: 44px; /* iOS touch target minimum */
  }
  
  .container-header.clickable {
    min-height: 44px;
    display: flex;
    align-items: center;
  }
  
  .container-content {
    padding: var(--space-3);
    padding-top: 0;
  }
  
  .container-title {
    font-size: var(--text-xs);
  }
  
  .duration-badge {
    font-size: var(--text-xs);
    padding: calc(var(--space-1) * 0.5) var(--space-2);
  }
  
  /* Expand arrow touch target */
  .expand-arrow {
    min-width: 44px;
    min-height: 44px;
    display: flex;
    align-items: center;
    justify-content: center;
  }
}
</style> 