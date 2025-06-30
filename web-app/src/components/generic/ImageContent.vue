<template>
  <div class="image-content">
    <div class="bg-white rounded-xl border border-gray-200 overflow-hidden">
      <!-- Header -->
      <div v-if="shouldShowHeader" class="px-4 py-2 border-b bg-gradient-to-r from-green-50 to-teal-50 border-green-200">
        <div class="flex items-center space-x-2">
          <PhotoIcon class="w-4 h-4 flex-shrink-0 text-green-500" />
          <span class="text-xs font-semibold uppercase tracking-wide text-green-700">
            {{ title }}
          </span>
        </div>
      </div>
      
      <!-- Image Content -->
      <div class="p-4">
        <div v-if="hasValidImageData" class="image-display">
          <!-- Image Title -->
          <h3 v-if="imageData.title" class="text-lg font-semibold text-gray-900 mb-4">
            {{ imageData.title }}
          </h3>
          
          <!-- Image Display -->
          <div class="mb-4">
            <img 
              v-if="imageUrl"
              :src="imageUrl"
              :alt="imageData.alt_text || imageData.title || 'Image'"
              class="max-w-full h-auto rounded-lg shadow-sm border border-gray-200"
              @error="onImageError"
              @load="onImageLoad"
            />
            
            <!-- Loading/Error State -->
            <div v-else class="bg-gray-100 rounded-lg p-8 text-center">
              <PhotoIcon class="w-12 h-12 mx-auto text-gray-400 mb-2" />
              <p class="text-sm text-gray-500">{{ imageErrorMessage || 'Loading image...' }}</p>
            </div>
          </div>
          
          <!-- Image Metadata -->
          <div v-if="hasMetadata" class="bg-gray-50 rounded-lg p-3 space-y-2">
            <div class="text-xs font-medium text-gray-700 uppercase tracking-wide mb-2">Image Details</div>
            
            <div v-if="imageData.description" class="text-sm text-gray-600">
              {{ imageData.description }}
            </div>
            
            <div class="grid grid-cols-2 gap-4 text-xs text-gray-500">
              <div v-if="imageData.width && imageData.height">
                <span class="font-medium">Dimensions:</span> {{ imageData.width }} × {{ imageData.height }}
              </div>
              <div v-if="imageData.format">
                <span class="font-medium">Format:</span> {{ imageData.format }}
              </div>
              <div v-if="imageData.file_size">
                <span class="font-medium">Size:</span> {{ formatFileSize(imageData.file_size) }}
              </div>
              <div v-if="imageUrl && !imageData.image_data">
                <span class="font-medium">Source:</span> 
                <a :href="imageUrl" target="_blank" class="text-blue-500 hover:underline">External</a>
              </div>
            </div>
          </div>
        </div>
        
        <!-- Empty State -->
        <div v-else class="p-8 text-center">
          <PhotoIcon class="w-8 h-8 mx-auto text-gray-400 mb-2" />
          <p class="text-sm text-gray-500">No image data available</p>
        </div>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, ref } from 'vue';
import type { UnifiedTimelineEvent } from '@/types/unifiedEvents';
import { PhotoIcon } from '@heroicons/vue/24/outline';

const props = defineProps<{
  event: UnifiedTimelineEvent;
}>();

const imageErrorMessage = ref<string>('');

const imageData = computed(() => {
  let content = props.event?.content;
  
  // Handle result field from tool responses
  if (content?.result) {
    try {
      content = typeof content.result === 'string' 
        ? JSON.parse(content.result) 
        : content.result;
    } catch (e) {
      console.warn('Failed to parse image result data:', e);
      content = content.result;
    }
  }
  
  if (typeof content === 'object' && content !== null) {
    return content;
  }
  return {};
});

const title = computed(() => props.event?.display_config?.title || 'Image');
const shouldShowHeader = computed(() => props.event?.display_config?.show_header !== false);

const hasValidImageData = computed(() => {
  const data = imageData.value;
  return data && (data.image_url || data.image_data || data.base64_image);
});

const imageUrl = computed(() => {
  const data = imageData.value;
  
  // Direct URL
  if (data.image_url) {
    return data.image_url;
  }
  
  // Base64 data
  if (data.base64_image) {
    return `data:image/jpeg;base64,${data.base64_image}`;
  }
  
  // Raw image data (assume base64)
  if (data.image_data) {
    return `data:image/jpeg;base64,${data.image_data}`;
  }
  
  return null;
});

const hasMetadata = computed(() => {
  const data = imageData.value;
  return data.description || data.width || data.height || data.format || data.file_size;
});

const onImageError = () => {
  imageErrorMessage.value = 'Failed to load image';
};

const onImageLoad = () => {
  imageErrorMessage.value = '';
};

const formatFileSize = (bytes: number): string => {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
};
</script>

<style scoped>
.image-content {
  @apply w-full;
}

.image-display {
  @apply w-full;
}
</style> 