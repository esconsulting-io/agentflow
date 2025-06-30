<script setup lang="ts">
import { ref, computed } from 'vue';
import { useIconSystem } from '@/composables/useIconSystem';
import type { UnifiedTimelineEvent } from '@/types/unifiedEvents';
import DocumentViewerModal from '@/components/modals/DocumentViewerModal.vue';

interface KnowledgeDocument {
  content: string;
  source: string;
  filename: string;
  score?: number;
  file_type: {
    extension: string;
    icon: string;
    type_name: string;
  };
  chunk_info?: {
    chunk_number?: number;
    total_chunks?: number;
    last_modified?: number;
  };
}

interface KnowledgeResults {
  documents: KnowledgeDocument[];
  doc_count: number;
  source_count: number;
  sources: string[];
  total_found: number;
  knowledge_bases_searched: string[];
  search_metadata?: Record<string, {
    search_type: string;
    similarity_threshold: number;
    context_window: number;
  }>;
}

const props = defineProps<{
  event: UnifiedTimelineEvent;
}>();

const { getIconComponent } = useIconSystem();

// Track expanded state for each document
const expandedStates = ref<Set<number>>(new Set());

// Document viewer state
const documentViewerVisible = ref(false);
const selectedDocument = ref<KnowledgeDocument | null>(null);

const toggleExpanded = (index: number) => {
  if (expandedStates.value.has(index)) {
    expandedStates.value.delete(index);
  } else {
    expandedStates.value.add(index);
  }
  // Trigger reactivity
  expandedStates.value = new Set(expandedStates.value);
};

const isExpanded = (index: number) => expandedStates.value.has(index);

const knowledgeData = computed((): KnowledgeResults => {
  const content = props.event?.content;
  
  // Handle tool response structure (most common case)
  if (content?.result) {
    try {
      const parsed = typeof content.result === 'string' 
        ? JSON.parse(content.result) 
        : content.result;
      
      // Check if it's our enhanced format with content_type
      if (parsed?.content_type === 'knowledge_results' && parsed?.data) {
        return parsed.data as KnowledgeResults;
      }
      
      // Handle legacy format (direct results)
      if (parsed?.documents) {
        return parsed as KnowledgeResults;
      }
    } catch (e) {
      console.warn('Failed to parse knowledge results:', e);
    }
  }
  
  // Handle direct custom structure (if passed directly)
  if (content?.data) {
    return content.data as KnowledgeResults;
  }
  
  // Default empty state
  return {
    documents: [],
    doc_count: 0,
    source_count: 0,
    sources: [],
    total_found: 0,
    knowledge_bases_searched: []
  };
});

const truncateContent = (content: string, maxLength: number = 200): string => {
  if (content.length <= maxLength) return content;
  return content.substring(0, maxLength) + '...';
};

const formatScore = (score?: number): string => {
  if (score === null || score === undefined) return '';
  return `${Math.round(score * 100)}%`;
};

const getFileTypeColor = (extension: string): string => {
  const colorMap: Record<string, string> = {
    '.pdf': 'text-red-600',
    '.doc': 'text-blue-600',
    '.docx': 'text-blue-600',
    '.txt': 'text-gray-600',
    '.md': 'text-purple-600',
    '.html': 'text-orange-600',
    '.json': 'text-green-600',
    '.csv': 'text-emerald-600',
    '.xlsx': 'text-emerald-600',
  };
  return colorMap[extension] || 'text-gray-600';
};

const getSearchTypeBadge = (searchType: string): { color: string; label: string } => {
  switch (searchType) {
    case 'hybrid':
      return { color: 'bg-purple-100 text-purple-700', label: 'Hybrid' };
    case 'semantic':
      return { color: 'bg-blue-100 text-blue-700', label: 'Semantic' };
    case 'keyword':
      return { color: 'bg-orange-100 text-orange-700', label: 'Keyword' };
    default:
      return { color: 'bg-gray-100 text-gray-700', label: searchType };
  }
};

const getChunkInfo = (doc: KnowledgeDocument): string => {
  const chunk = doc.chunk_info;
  if (chunk?.chunk_number && chunk?.total_chunks) {
    return `Chunk ${chunk.chunk_number}/${chunk.total_chunks}`;
  }
  return '';
};

const viewDocument = (doc: KnowledgeDocument) => {
  selectedDocument.value = doc;
  documentViewerVisible.value = true;
};

const closeDocumentViewer = () => {
  documentViewerVisible.value = false;
  selectedDocument.value = null;
};
</script>

<template>
  <div class="knowledge-results-container">
    <!-- Header Summary -->
    <div v-if="knowledgeData.doc_count > 0" class="mb-4 p-3 bg-blue-50 rounded-lg border border-blue-200">
      <div class="flex items-center justify-between">
        <div class="flex items-center gap-2">
          <span class="font-medium text-blue-900">
            Found {{ knowledgeData.doc_count }} relevant chunks
          </span>
        </div>
        <div class="text-sm text-blue-700">
          {{ knowledgeData.source_count }} source{{ knowledgeData.source_count !== 1 ? 's' : '' }}
        </div>
      </div>
      
      <!-- Knowledge bases searched with search type badges -->
      <div v-if="knowledgeData.knowledge_bases_searched.length > 0" class="mt-2 flex items-center gap-2 text-xs">
        <span class="text-blue-600">Searched:</span>
        <div class="flex gap-1">
          <template v-for="kb in knowledgeData.knowledge_bases_searched" :key="kb">
            <span v-if="knowledgeData.search_metadata?.[kb]" 
                  :class="['px-2 py-1 rounded-full text-xs font-medium', getSearchTypeBadge(knowledgeData.search_metadata[kb].search_type).color]">
              {{ kb }} ({{ getSearchTypeBadge(knowledgeData.search_metadata[kb].search_type).label }})
            </span>
            <span v-else class="text-blue-600">{{ kb }}</span>
          </template>
        </div>
      </div>
    </div>

    <!-- Document List -->
    <div v-if="knowledgeData.documents.length > 0" class="space-y-3">
      <div 
        v-for="(doc, index) in knowledgeData.documents" 
        :key="index"
        class="group border border-gray-200 rounded-lg bg-white hover:border-gray-300 hover:shadow-sm transition-all duration-150"
      >
        <!-- Document Header -->
        <div class="p-4 cursor-pointer" @click="toggleExpanded(index)">
          <div class="flex items-start gap-3">
            <!-- File Type Icon -->
            <div class="flex-shrink-0 mt-0.5">
              <component 
                :is="getIconComponent(doc.file_type.icon)" 
                :class="['h-5 w-5', getFileTypeColor(doc.file_type.extension)]"
              />
            </div>
            
            <!-- Document Info -->
            <div class="flex-grow min-w-0">
              <div class="flex items-center justify-between gap-2 mb-1">
                <div class="font-medium text-sm text-gray-900 truncate">
                  {{ doc.filename }}
                </div>
                <div class="flex items-center gap-2 flex-shrink-0">
                  <!-- Relevance Score -->
                  <span v-if="doc.score" class="text-xs bg-green-100 text-green-700 px-2 py-1 rounded-full">
                    {{ formatScore(doc.score) }}
                  </span>
                  <!-- Chunk Info Badge -->
                  <span v-if="getChunkInfo(doc)" class="text-xs bg-gray-100 text-gray-600 px-2 py-1 rounded-full">
                    {{ getChunkInfo(doc) }}
                  </span>
                  <!-- File Type Badge -->
                  <span :class="['text-xs px-2 py-1 rounded-full', getFileTypeColor(doc.file_type.extension), 'bg-gray-100']">
                    {{ doc.file_type.type_name }}
                  </span>
                </div>
              </div>
              
              <!-- Content Preview -->
              <div class="text-sm text-gray-600 leading-relaxed">
                {{ isExpanded(index) ? doc.content : truncateContent(doc.content) }}
              </div>
              
              <!-- Action Buttons -->
              <div class="mt-2 flex items-center gap-3 text-xs">
                <!-- Expand/Collapse -->
                <div v-if="doc.content.length > 200" class="text-blue-600 hover:text-blue-700 cursor-pointer">
                  <span>{{ isExpanded(index) ? 'Show less' : 'Show more' }}</span>
                </div>
                <!-- View Document Button -->
                <button 
                  @click.stop="viewDocument(doc)"
                  class="text-indigo-600 hover:text-indigo-700 font-medium transition-colors"
                >
                  View Document
                </button>
              </div>
            </div>
          </div>
        </div>
      </div>
    </div>
    
    <!-- Empty State -->
    <div v-else class="text-center py-8 text-gray-500">
      <component :is="getIconComponent('circle-stack')" class="h-12 w-12 mx-auto mb-3 text-gray-300" />
      <p class="text-sm">No knowledge chunks found.</p>
    </div>
    
    <!-- Document Viewer Modal -->
    <DocumentViewerModal
      :is-visible="documentViewerVisible"
      :document="selectedDocument ? {
        source: selectedDocument.source,
        filename: selectedDocument.filename,
        content: selectedDocument.content,
        chunk_info: selectedDocument.chunk_info
      } : undefined"
      @close="closeDocumentViewer"
    />
  </div>
</template>

<style scoped>
.knowledge-results-container {
  @apply w-full;
}

/* Smooth transitions for expand/collapse */
.group:hover .chevron-icon {
  @apply transform translate-x-1;
}
</style> 