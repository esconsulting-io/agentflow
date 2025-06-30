<script setup lang="ts">
import { ref, computed, onMounted, watch } from 'vue';
import { useIconSystem } from '@/composables/useIconSystem';
import { XMarkIcon } from '@heroicons/vue/24/outline';

interface DocumentData {
  filename: string;
  file_path: string;
  content: string;
  size: number;
  last_modified: number;
  file_type: string;
  encoding: string;
}

interface Props {
  isVisible: boolean;
  document?: {
    source: string;
    filename: string;
    content: string;
    chunk_info?: {
      chunk_number?: number;
      total_chunks?: number;
    };
  };
}

const props = defineProps<Props>();
const emit = defineEmits<{
  close: [];
}>();

const { getIconComponent } = useIconSystem();

// Document state
const documentData = ref<DocumentData | null>(null);
const loading = ref(false);
const error = ref<string | null>(null);
const highlightedContent = ref('');

// Fetch document content
const fetchDocument = async () => {
  if (!props.document?.source) return;
  
  loading.value = true;
  error.value = null;
  
  try {
    const response = await fetch(`/api/knowledge/document?file_path=${encodeURIComponent(props.document.source)}`);
    
    if (!response.ok) {
      throw new Error(`Failed to fetch document: ${response.statusText}`);
    }
    
    const data = await response.json();
    documentData.value = data;
    
    // Create highlighted version with the chunk content highlighted
    if (props.document.content && data.content) {
      highlightedContent.value = highlightChunkInDocument(data.content, props.document.content);
    } else {
      highlightedContent.value = data.content;
    }
    
  } catch (err) {
    error.value = err instanceof Error ? err.message : 'Failed to load document';
    console.error('Error fetching document:', err);
  } finally {
    loading.value = false;
  }
};

// Highlight the specific chunk within the full document
const highlightChunkInDocument = (fullContent: string, chunkContent: string): string => {
  if (!chunkContent || !fullContent) return fullContent;
  
  // Clean up the chunk content for better matching
  const cleanChunk = chunkContent.trim();
  const chunkIndex = fullContent.indexOf(cleanChunk);
  
  if (chunkIndex !== -1) {
    // Split the content and wrap the chunk in a highlight span
    const before = fullContent.substring(0, chunkIndex);
    const highlighted = fullContent.substring(chunkIndex, chunkIndex + cleanChunk.length);
    const after = fullContent.substring(chunkIndex + cleanChunk.length);
    
    return `${before}<mark class="bg-yellow-200 px-1 rounded">${highlighted}</mark>${after}`;
  }
  
  return fullContent;
};

// Format file size
const formatFileSize = (bytes: number): string => {
  if (bytes === 0) return '0 Bytes';
  const k = 1024;
  const sizes = ['Bytes', 'KB', 'MB', 'GB'];
  const i = Math.floor(Math.log(bytes) / Math.log(k));
  return parseFloat((bytes / Math.pow(k, i)).toFixed(2)) + ' ' + sizes[i];
};

// Format last modified date
const formatDate = (timestamp: number): string => {
  return new Date(timestamp * 1000).toLocaleDateString();
};

// Watch for document changes
watch(() => props.document, () => {
  if (props.isVisible && props.document) {
    fetchDocument();
  }
}, { immediate: true });

// Handle escape key
const handleEscape = (event: KeyboardEvent) => {
  if (event.key === 'Escape' && props.isVisible) {
    emit('close');
  }
};

onMounted(() => {
  document.addEventListener('keydown', handleEscape);
});
</script>

<template>
  <!-- Backdrop -->
  <div 
    v-if="isVisible"
    class="fixed inset-0 bg-black bg-opacity-50 z-40 transition-opacity duration-300"
    @click="emit('close')"
  ></div>

  <!-- Sidebar -->
  <div 
    :class="[
      'fixed top-0 right-0 h-full w-1/2 max-w-4xl bg-white shadow-2xl z-50 transition-transform duration-300 ease-out flex flex-col',
      isVisible ? 'translate-x-0' : 'translate-x-full'
    ]"
  >
    <!-- Header -->
    <div class="flex items-center justify-between px-6 py-4 border-b border-gray-200 bg-white flex-shrink-0">
      <div class="flex items-center gap-3 min-w-0">
        <component :is="getIconComponent('document')" class="h-5 w-5 text-gray-500 flex-shrink-0" />
        <div class="min-w-0">
          <h2 class="text-base font-medium text-gray-900 truncate">{{ document?.filename || 'Document' }}</h2>
          <p v-if="document?.chunk_info?.chunk_number" class="text-xs text-gray-500">
            Viewing chunk {{ document.chunk_info.chunk_number }}{{ document.chunk_info.total_chunks ? ` of ${document.chunk_info.total_chunks}` : '' }}
          </p>
        </div>
      </div>
      
      <button 
        @click="emit('close')"
        class="ml-4 p-1.5 hover:bg-gray-100 rounded-md transition-colors flex-shrink-0"
        title="Close (Esc)"
      >
        <XMarkIcon class="h-4 w-4 text-gray-400" />
      </button>
    </div>

    <!-- Document Info -->
    <div v-if="documentData" class="px-6 py-3 bg-gray-50 border-b border-gray-200 flex-shrink-0">
      <div class="flex items-center gap-6 text-xs text-gray-600">
        <div>
          <span class="font-medium">Size:</span>
          <span class="ml-1">{{ formatFileSize(documentData.size) }}</span>
        </div>
        <div>
          <span class="font-medium">Type:</span>
          <span class="ml-1">{{ documentData.file_type.toUpperCase() }}</span>
        </div>
        <div>
          <span class="font-medium">Modified:</span>
          <span class="ml-1">{{ formatDate(documentData.last_modified) }}</span>
        </div>
      </div>
    </div>

    <!-- Content Area -->
    <div class="flex-1 overflow-hidden flex flex-col min-h-0">
      <!-- Loading State -->
      <div v-if="loading" class="flex-1 flex items-center justify-center">
        <div class="text-center">
          <component :is="getIconComponent('arrow_path')" class="h-6 w-6 text-gray-400 animate-spin mx-auto mb-3" />
          <p class="text-sm text-gray-600">Loading document...</p>
        </div>
      </div>

      <!-- Error State -->
      <div v-else-if="error" class="flex-1 flex items-center justify-center">
        <div class="text-center max-w-md mx-auto p-6">
          <component :is="getIconComponent('exclamation_triangle')" class="h-8 w-8 text-red-400 mx-auto mb-3" />
          <h3 class="text-sm font-medium text-gray-900 mb-2">Unable to Load Document</h3>
          <p class="text-xs text-gray-600 mb-4">{{ error }}</p>
          <button 
            @click="fetchDocument" 
            class="px-3 py-1.5 bg-blue-600 text-white rounded-md hover:bg-blue-700 transition-colors text-xs"
          >
            Try Again
          </button>
        </div>
      </div>

      <!-- Document Content -->
      <div v-else-if="documentData" class="flex-1 overflow-auto">
        <div class="p-6">
          <!-- Highlighted content with chunk highlighted -->
          <div 
            class="text-gray-700 leading-relaxed whitespace-pre-wrap text-sm"
            style="font-family: ui-sans-serif, system-ui, -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, 'Helvetica Neue', Arial, sans-serif; line-height: 1.6;"
            v-html="highlightedContent"
          ></div>
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
/* Custom scrollbar for content area */
.overflow-auto::-webkit-scrollbar {
  width: 6px;
}

.overflow-auto::-webkit-scrollbar-track {
  background: #f8fafc;
}

.overflow-auto::-webkit-scrollbar-thumb {
  background: #e2e8f0;
  border-radius: 3px;
}

.overflow-auto::-webkit-scrollbar-thumb:hover {
  background: #cbd5e1;
}

/* Highlight styles for chunk highlighting */
:deep(mark) {
  background-color: #fef3c7;
  border-radius: 0.25rem;
  padding: 0.125rem 0.25rem;
  box-decoration-break: clone;
}
</style> 