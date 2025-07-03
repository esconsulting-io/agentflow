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
                  <!-- Use GenericComponentRegistry for rich display types -->
                  <!-- DEBUG: Check chunk -->
                  {{ console.log('TimelineContainer chunk type:', chunk.display_config?.type, 'Assets:', chunk.display_config?.assets?.length) }}
                  <GenericComponentRegistry 
                    v-if="chunk.display_config?.type === 'knowledge_results' || chunk.display_config?.type === 'web_search_results'"
                    :event="chunk"
                  />
                  <!-- Fallback to simple display for other types -->
                  <pre v-else-if="chunk.display_config?.type === 'json'" class="json-content">{{ formatChunkContent(chunk) }}</pre>
                  <div v-else class="text-content">{{ formatChunkContent(chunk) }}</div>
                </div>
              </div>
            </div>
          </div>
        </div>
      </div>
    </template>
  </div>

  <!-- Timeline Cards -->
  <div v-else class="timeline-item-wrapper">
    <!-- Timeline card -->
    <div class="timeline-card" :class="containerClasses">
      <!-- Clean timeline card header -->
      <div 
        class="tl-card-header"
        :class="{ 'clickable': container.expandable }"
        @click="toggleExpansion"
      >
        <!-- Left content -->
        <div class="tl-header-content">
          <!-- Icon from chunk display_config -->
          <div v-if="chunkIcon" class="status-icon w-4 h-4 flex-shrink-0 overflow-hidden">
            <component :is="chunkIcon" class="w-4 h-4" />
          </div>
          
          <!-- Title -->
          <span class="tl-card-title">{{ container.title }}</span>
        </div>
        
        <!-- Right content -->
        <div class="tl-header-actions">
          <!-- Duration badge -->
          <Badge 
            v-if="durationMs" 
            :text="formatDuration(durationMs)"
            variant="neutral"
            size="small"
          />
          
          <!-- Status badge -->
          <Badge 
            v-if="statusPill.show"
            :text="statusPill.text"
            :variant="statusBadgeVariant"
            size="small"
          />
          
          <!-- Expand arrow -->
          <div v-if="container.expandable" class="expand-icon">
            <component :is="expandIcon" class="w-3 h-3" />
          </div>
        </div>
      </div>

      <!-- Expanded content -->
      <div v-if="shouldShowContent" class="card-content">
      <!-- Block-Based Content Rendering with Nested Containers Interleaved -->
      <template v-for="item in orderedItems" :key="itemKey(item)">
        <!-- If item is a stage block -->
        <div v-if="isStageBlock(item)" class="content-section">
          <div v-if="item.stage === 'input'" class="input-section">
            <div v-if="shouldShowBlockHeader(item)" class="section-header">
              <DocumentTextIcon class="section-icon" />
              <span class="section-title">Input</span>
            </div>
            <div class="section-content" :class="{ 'no-header': !shouldShowBlockHeader(item) }">
              <pre class="code-block">{{ formatBlockContent(item) }}</pre>
            </div>
          </div>
          
          <div v-else-if="item.stage === 'progress'" class="progress-section">
            <div v-if="shouldShowBlockHeader(item)" class="section-header">
              <ClockIcon class="section-icon" />
              <span class="section-title">Progress</span>
            </div>
            <div class="section-content" :class="{ 'no-header': !shouldShowBlockHeader(item) }">
              <div v-for="chunk in item.chunks" :key="chunk.timestamp" class="progress-line">
                • {{ formatChunkContent(chunk) }}
              </div>
            </div>
          </div>

          <div v-else-if="item.stage === 'result' && !isMasterAgent" class="result-section">
            <div v-if="shouldShowBlockHeader(item)" class="section-header">
              <CheckCircleIcon class="section-icon" />
              <span class="section-title">Results</span>
            </div>
            <div class="section-content" :class="{ 'no-header': !shouldShowBlockHeader(item) }">
              <div v-if="item.isTextContent" class="text-result">{{ item.aggregatedContent }}</div>
              <div v-else class="structured-results">
                <div v-for="chunk in item.chunks" :key="chunk.timestamp" class="result-item">
                  <!-- Use GenericComponentRegistry for rich display types -->
                  <!-- DEBUG: Check chunk -->
                  {{ console.log('TimelineContainer chunk type (card):', chunk.display_config?.type, 'Assets:', chunk.display_config?.assets?.length) }}
                  <GenericComponentRegistry 
                    v-if="chunk.display_config?.type === 'knowledge_results' || chunk.display_config?.type === 'web_search_results'"
                    :event="chunk"
                  />
                  <!-- Fallback to simple display for other types -->
                  <pre v-else-if="chunk.display_config?.type === 'json'" class="code-block">{{ formatChunkContent(chunk) }}</pre>
                  <div v-else class="text-content">{{ formatChunkContent(chunk) }}</div>
                </div>
              </div>
            </div>
          </div>
        </div>
        <!-- If item is a nested container -->
        <TimelineContainer v-else :container="item" class="nested-card" />
      </template>
      </div>
    </div> <!-- Close timeline-card -->
  </div> <!-- Close timeline-item-wrapper -->
</template>

<script setup lang="ts">
import { computed, ref } from 'vue'
import type { TimelineContainer } from '@/types/unifiedEvents'
import { ChunkState, ChunkStatus } from '@/types/enums'

import { useIconSystem } from '@/composables/useIconSystem'
import { DocumentTextIcon, ClockIcon, CheckCircleIcon, ChevronDownIcon, ChevronRightIcon } from '@heroicons/vue/24/outline'
import { formatChunkContent, formatBlockContent, aggregateTextContent } from '@/utils/contentFormatters'
import Badge from '@/components/shared/Badge.vue'
import GenericComponentRegistry from '@/components/generic/GenericComponentRegistry.vue'

interface Props {
  container: TimelineContainer
}

const props = defineProps<Props>()

// Timeline Container - Renders both master agent content and timeline cards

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
      resultBlock.aggregatedContent = aggregateTextContent(textResults)
    }
  }

  return Array.from(blockMap.values())
})

// Content display logic using centralized formatters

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

// Get icon from START chunk display_config
const chunkIcon = computed(() => {
  const startChunk = props.container.chunks.find(chunk => chunk.stage === 'start')
  if (startChunk?.display_config?.icon) {
    return getIconComponent(startChunk.display_config.icon)
  }
  return null
})

// Get duration from END chunk
const durationMs = computed(() => {
  const endChunk = props.container.chunks.find(chunk => chunk.stage === 'end')
  const duration = endChunk?.display_config?.duration_ms || null
  
  // Duration extraction from END chunk
  
  return duration
})

// Format duration for display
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

// Convert status to badge variant
const statusBadgeVariant = computed(() => {
  const latestChunk = props.container.chunks[props.container.chunks.length - 1]
  const currentStatus = latestChunk?.status
  const currentState = latestChunk?.state
  
  // Badge variant logic
  
  if (currentStatus === ChunkStatus.ERROR) return 'error'
  if (currentStatus === ChunkStatus.SUCCESS) return 'success'
  if (currentStatus === ChunkStatus.WARNING) return 'warning'
  if (currentState === ChunkState.ACTIVE) return 'primary'
  
  return 'neutral'
})

// New computed property to determine if an item is a stage block
const isStageBlock = (item: any): boolean => {
  return item.stage === 'input' || item.stage === 'progress' || item.stage === 'result'
}

// New computed property to generate a unique key for each item
const itemKey = (item: any): string => {
  return isStageBlock(item) ? `block-${item.stage}` : `container-${item.id}`
}

// New computed property to generate an orderedItems list
const getItemTime = (itm: any): number => {
  if (isStageBlock(itm)) {
    if (itm.stage === 'result') {
      const last = itm.chunks[itm.chunks.length - 1]
      return new Date(last?.timestamp ?? 0).getTime()
    }
    return new Date(itm.chunks[0]?.timestamp ?? 0).getTime()
  }
  // child container timing based on its START chunk
  const startChunk = itm.chunks.find((c: any) => c.stage === 'start') || itm.chunks[0]
  return new Date(startChunk.timestamp).getTime()
}

const orderedItems = computed(() => {
  const items = [...props.container.children, ...blocks.value]
  return items.sort((a, b) => {
    const diff = getItemTime(a) - getItemTime(b)
    if (diff !== 0) return diff
    // Tie-breaker: stage blocks (have .stage) come before nested containers
    if (a.stage && !b.stage) return -1
    if (!a.stage && b.stage) return 1
    return 0
  })
})
</script>