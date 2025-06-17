<script setup lang="ts">
import type { UnifiedTimelineEvent } from '@/types/unifiedEvents';
import ContentDisplay from './ContentDisplay.vue';
import { getMarkedContent } from '@/utils/markdown';
import { DocumentTextIcon } from '@heroicons/vue/24/outline';

// --- Props ---
const props = defineProps<{
  event: UnifiedTimelineEvent;
}>();

interface KnowledgeDocument {
  content: string;
  metadata: {
    source_file?: string;
    source_url?: string;
    chunk_number?: number;
    [key: string]: any;
  };
}

interface KnowledgeResult {
  documents?: KnowledgeDocument[];
}

const getKnowledgeContent = (data: any, isStreaming: boolean) => {
  if (isStreaming) {
    // During streaming, data might be accumulated text
    return {
      streamingText: data || '',
      documents: []
    };
  }
  
  // Final result - expect an array of documents like planning/thinking results
  if (Array.isArray(data)) {
    return {
      streamingText: '',
      documents: data as KnowledgeDocument[]
    };
  } else if (data && typeof data === 'object' && data.documents) {
    return {
      streamingText: '',
      documents: data.documents as KnowledgeDocument[]
    };
  }
  
  return {
    streamingText: '',
    documents: []
  };
};

const getSourceDisplayName = (doc: KnowledgeDocument) => {
  const metadata = doc.metadata;
  if (metadata.source_file) {
    const fileName = metadata.source_file.split('/').pop() || metadata.source_file;
    return `${fileName}${metadata.chunk_number ? ` (chunk ${metadata.chunk_number})` : ''}`;
  } else if (metadata.source_url) {
    return metadata.source_url;
  }
  return 'Unknown Source';
};
</script>

<template>
  <ContentDisplay
    class="knowledge-content"
    :event="event"
    error-message="Error retrieving knowledge"
    empty-message="No knowledge retrieved."
  >
    <template #content="{ data, isStreaming }">
      <div v-if="isStreaming && getKnowledgeContent(data, isStreaming).streamingText" class="mb-3">
        <div class="text-sm text-gray-600 mb-2">Searching knowledge base...</div>
        <div v-html="getMarkedContent(getKnowledgeContent(data, isStreaming).streamingText || '')"></div>
      </div>
      
      <div v-else-if="!isStreaming">
        <!-- Display documents if available -->
        <div v-if="getKnowledgeContent(data, isStreaming).documents.length > 0" class="space-y-4">
          <div class="text-sm font-medium text-gray-700 mb-3">
            Retrieved {{ getKnowledgeContent(data, isStreaming).documents.length }} relevant document(s):
          </div>
          
          <div v-for="(doc, index) in getKnowledgeContent(data, isStreaming).documents" 
               :key="index" 
               class="border border-gray-200 rounded-lg p-4 bg-gray-50">
            <div class="flex items-center gap-2 mb-2">
              <DocumentTextIcon class="h-4 w-4 text-gray-500" />
              <span class="text-xs font-medium text-gray-600 uppercase tracking-wide">
                {{ getSourceDisplayName(doc) }}
              </span>
            </div>
            
            <div class="prose prose-sm max-w-none" 
                 v-html="getMarkedContent(doc.content || '')">
            </div>
          </div>
        </div>
        
        <!-- Empty state -->
        <div v-else class="text-sm text-gray-500 italic">
          No knowledge documents found.
        </div>
      </div>
    </template>
  </ContentDisplay>
</template>

<style scoped>
.knowledge-content .prose {
  color: rgb(55 65 81);
}

.knowledge-content .prose h1,
.knowledge-content .prose h2,
.knowledge-content .prose h3,
.knowledge-content .prose h4,
.knowledge-content .prose h5,
.knowledge-content .prose h6 {
  color: rgb(31 41 55);
}
</style> 