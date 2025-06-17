<script setup lang="ts">
import { computed } from 'vue';
import type { UnifiedTimelineEvent } from '@/types/unifiedEvents';
import type { DisplayConfig } from '@/types/api/universal-types';
import { getMarkedContent } from '../../utils/markdown';
import ContentDisplay from '../shared/content/ContentDisplay.vue';
import {
  DocumentIcon,
  ArrowDownTrayIcon,
  EyeIcon,
  DocumentTextIcon
} from '@heroicons/vue/24/outline';

// --- Props ---
const props = defineProps<{
  event: UnifiedTimelineEvent;
}>();

// --- DisplayConfig Processing ---
const displayConfig = computed((): DisplayConfig | null => {
  return (props.event?.display_config as DisplayConfig) || null;
});

const content = computed(() => {
  const rawContent = props.event?.content;
  if (typeof rawContent === 'string') {
    return rawContent;
  }
  if (typeof rawContent === 'object' && rawContent !== null) {
    return JSON.stringify(rawContent, null, 2);
  }
  return '';
});

const documentMetadata = computed(() => {
  return displayConfig.value?.metadata || {};
});

const enhancedClasses = computed(() => {
  const classes = ['generic-document'];
  
  if (displayConfig.value?.priority === 'high') {
    classes.push('high-priority');
  }
  
  return classes.join(' ');
});

// Document-specific computed properties
const documentTitle = computed(() => {
  return displayConfig.value?.title || 'Document';
});

const documentType = computed(() => {
  return documentMetadata.value.document_type || 'text';
});

const downloadAvailable = computed(() => {
  return documentMetadata.value.download_available || false;
});

const previewAvailable = computed(() => {
  return documentMetadata.value.preview_available !== false; // Default true
});

const fileSize = computed(() => {
  return documentMetadata.value.file_size;
});

const pageCount = computed(() => {
  return documentMetadata.value.page_count;
});

const downloadUrl = computed(() => {
  return documentMetadata.value.download_url;
});

// Icon selection based on document type
const documentIcon = computed(() => {
  const type = documentType.value.toLowerCase();
  if (type.includes('pdf')) return DocumentIcon;
  if (type.includes('text') || type.includes('txt')) return DocumentTextIcon;
  return DocumentIcon;
});

// Handle download action
const handleDownload = () => {
  if (downloadUrl.value) {
    window.open(downloadUrl.value, '_blank');
  }
};

// Handle preview action
const handlePreview = () => {
  // This could be enhanced to open a modal or navigate to a preview page
  console.log('Preview document:', documentTitle.value);
};
</script>

<template>
  <ContentDisplay
    :class="enhancedClasses"
    :event="event"
    :error-message="`Error loading ${documentTitle.toLowerCase()}`"
    :empty-message="`Document not available.`"
  >
    <template #content="{ displayConfig: displayConfigProp }">
      <!-- Document Header -->
      <div class="document-header bg-gradient-to-r from-purple-50 to-purple-100 p-4 rounded-lg border border-purple-200 mb-4">
        <div class="flex items-start space-x-3">
          <!-- Document Icon -->
          <div class="flex-shrink-0">
            <component :is="documentIcon" class="h-8 w-8 text-purple-600" />
          </div>
          
          <!-- Document Info -->
          <div class="flex-1 min-w-0">
            <h3 class="text-lg font-semibold text-purple-900 truncate">
              {{ documentTitle }}
            </h3>
            
            <div class="mt-1 flex flex-wrap gap-3 text-sm text-purple-700">
              <span class="inline-flex items-center">
                <span class="font-medium">Type:</span>
                <span class="ml-1 capitalize">{{ documentType }}</span>
              </span>
              
              <span v-if="fileSize" class="inline-flex items-center">
                <span class="font-medium">Size:</span>
                <span class="ml-1">{{ fileSize }}</span>
              </span>
              
              <span v-if="pageCount" class="inline-flex items-center">
                <span class="font-medium">Pages:</span>
                <span class="ml-1">{{ pageCount }}</span>
              </span>
            </div>
            
            <!-- Description -->
            <p v-if="displayConfigProp?.description" 
               class="mt-2 text-sm text-purple-600">
              {{ displayConfigProp.description }}
            </p>
          </div>
          
          <!-- Action Buttons -->
          <div class="flex-shrink-0 flex space-x-2">
            <button v-if="previewAvailable"
                    @click="handlePreview"
                    class="inline-flex items-center px-3 py-1.5 border border-purple-300 text-sm font-medium rounded-md text-purple-700 bg-white hover:bg-purple-50 transition-colors">
              <EyeIcon class="h-4 w-4 mr-1" />
              Preview
            </button>
            
            <button v-if="downloadAvailable"
                    @click="handleDownload"
                    class="inline-flex items-center px-3 py-1.5 border border-transparent text-sm font-medium rounded-md text-white bg-purple-600 hover:bg-purple-700 transition-colors">
              <ArrowDownTrayIcon class="h-4 w-4 mr-1" />
              Download
            </button>
          </div>
        </div>
      </div>

      <!-- Document Content/Preview -->
      <div v-if="content" class="document-content">
        <div class="bg-white border border-gray-200 rounded-lg p-4">
          <div class="prose prose-sm max-w-none">
            <div v-html="getMarkedContent(content)"></div>
          </div>
        </div>
      </div>

      <!-- Document Sections (if provided by backend) -->
      <div v-if="displayConfigProp?.metadata?.sections" class="document-sections mt-4 space-y-4">
        <div v-for="(section, index) in displayConfigProp.metadata.sections" 
             :key="index"
             class="section bg-gray-50 border border-gray-200 rounded-lg p-4">
          <h4 v-if="section.title" class="text-base font-semibold text-gray-900 mb-3">
            {{ section.title }}
          </h4>
          <div class="prose prose-sm max-w-none">
            <div v-html="getMarkedContent(section.content)"></div>
          </div>
        </div>
      </div>

      <!-- Additional Metadata -->
      <div v-if="displayConfigProp?.metadata?.tags" class="document-tags mt-4">
        <div class="flex flex-wrap gap-2">
          <span v-for="tag in displayConfigProp.metadata.tags" 
                :key="tag"
                class="inline-flex items-center px-2.5 py-0.5 rounded-full text-xs font-medium bg-purple-100 text-purple-800">
            {{ tag }}
          </span>
        </div>
      </div>
    </template>
  </ContentDisplay>
</template>

<style scoped>
.generic-document {
  @apply transition-all duration-200;
}

.generic-document.high-priority {
  @apply ring-2 ring-purple-300;
}

.document-header {
  transition: all 0.2s ease;
}

.document-header:hover {
  @apply shadow-md;
}

.document-content {
  max-height: 400px;
  overflow-y: auto;
}

.document-content::-webkit-scrollbar {
  width: 6px;
}

.document-content::-webkit-scrollbar-track {
  @apply bg-gray-100 rounded;
}

.document-content::-webkit-scrollbar-thumb {
  @apply bg-gray-300 rounded;
}

.document-content::-webkit-scrollbar-thumb:hover {
  @apply bg-gray-400;
}

.section {
  transition: all 0.2s ease;
}

.section:hover {
  @apply border-purple-300 shadow-sm;
}
</style> 