<script setup lang="ts">
import type { UnifiedTimelineEvent } from '@/types/unifiedEvents';

interface Link {
  url: string;
  title?: string;
  description?: string;
  domain?: string;
  favicon?: string;
}

const props = defineProps<{
  event: UnifiedTimelineEvent;
}>();

const links = (() => {
  const content = props.event?.content;
  
  // Handle direct links array
  if (Array.isArray(content?.links)) {
    return content.links as Link[];
  }
  
  // Handle result field (from tool responses)
  if (content?.result) {
    try {
      // If result is a string, try to parse it as JSON
      const parsed = typeof content.result === 'string' 
        ? JSON.parse(content.result) 
        : content.result;
      
      // If parsed result is an array, use it
      if (Array.isArray(parsed)) {
        return parsed as Link[];
      }
    } catch (e) {
      console.warn('Failed to parse URL result data:', e);
    }
  }
  
  // Handle direct content array
  if (Array.isArray(content)) {
    return content as Link[];
  }
  
  return [];
})();

const getFaviconUrl = (link: Link) => {
  if (link.favicon) {
    return link.favicon;
  }
  return `https://www.google.com/s2/favicons?sz=32&domain_url=${encodeURIComponent(link.url)}`;
};
</script>

<template>
  <div class="url-progress-container">
    <ul class="space-y-2">
      <li v-for="link in links" :key="link.url">
        <a 
          :href="link.url" 
          target="_blank" 
          rel="noopener noreferrer" 
          class="block p-3 rounded-lg bg-gray-50 hover:bg-gray-100 border border-gray-200 transition-all duration-150"
        >
          <div class="flex items-start gap-3">
            <img 
              :src="getFaviconUrl(link)" 
              @error.once="($event.target as HTMLImageElement).src='https://www.google.com/s2/favicons?sz=32&domain_url=google.com'" 
              class="h-5 w-5 mt-0.5 rounded-sm flex-shrink-0" 
              alt="favicon"
            />
            <div class="flex-grow">
              <div class="font-medium text-sm text-gray-800 truncate">
                {{ link.title || link.url }}
              </div>
              <div v-if="link.domain" class="text-xs text-gray-500">
                {{ link.domain }}
              </div>
              <div v-if="link.description" class="mt-1 text-xs text-gray-600 leading-snug">
                {{ link.description }}
              </div>
            </div>
          </div>
        </a>
      </li>
    </ul>
  </div>
</template> 