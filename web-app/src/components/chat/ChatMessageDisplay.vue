<script setup lang="ts">
import { ref, watch, nextTick, computed } from 'vue';
import type { Message } from '@/composables/useChatState';
import WelcomeScreen from './WelcomeScreen.vue';
import MessageContainer from './MessageContainer.vue';
import { SparklesIcon as SparklesIconSolid } from '@heroicons/vue/24/solid';
import StatusIndicator from './StatusIndicator.vue';

// --- Props ---
const props = defineProps<{
  messages: Message[];
  isLoading: boolean;
  activeToolCallInfo: { name: string; } | null;
  prettyPrintFn: (data: any) => string;
  suggestions: string[];
}>();

// --- Local State ---
const messageContainer = ref<HTMLDivElement | null>(null);
const autoScroll = ref(true);

// --- Methods ---
const scrollToBottom = async () => {
  if (!autoScroll.value || !messageContainer.value) return;
  await nextTick();
  if (messageContainer.value) {
    messageContainer.value.scrollTop = messageContainer.value.scrollHeight;
  }
};

// Status context for loading indicator - Backend-driven approach
const lastMessageStatusContext = computed(() => {
  if (props.activeToolCallInfo?.name) {
    const indicatorName = props.activeToolCallInfo.name;
    // Use backend-provided text as-is, no hardcoded fallbacks
    return { text: indicatorName, type: 'backend_provided' };
  }
  
  // Default loading state
  if (props.isLoading) return { text: "", type: 'processing' };
  return { text: "", type: 'empty' };
});

// Check if there are any assistant messages
const hasAssistantMessages = computed(() => {
  return props.messages.some(m => m.role === 'assistant');
});

// --- Watchers ---
watch(() => props.messages.length, () => scrollToBottom(), { flush: 'post' });
watch(() => props.messages[props.messages.length - 1]?.content, () => scrollToBottom(), { flush: 'post' });
</script>

<template>
  <div ref="messageContainer" class="flex-1 overflow-y-auto">
    <!-- Welcome Screen -->
    <WelcomeScreen 
      v-if="messages.length === 0"
      :suggestions="suggestions"
      @suggestion-click="$emit('suggestion-click', $event)"
    />
    
    <!-- Messages -->
    <div v-else class="py-8">
      <MessageContainer
        v-for="(message, messageIndex) in messages" 
        :key="message.id"
        :message="message"
        :messageIndex="messageIndex"
        :isLastMessage="messageIndex === messages.length - 1"
        :activeToolCallInfo="activeToolCallInfo"
        :prettyPrintFn="prettyPrintFn"
      />
    </div>
    
    <!-- Initial Loading Status (only when actually loading before first assistant message) -->
    <div v-if="isLoading && !hasAssistantMessages" class="px-6 mb-6">
      <div class="flex items-start space-x-4">
        <div class="w-8 h-8 bg-black rounded-full flex items-center justify-center flex-shrink-0">
          <SparklesIconSolid class="h-4 w-4 text-white" />
        </div>
        <div class="flex-1">
          <StatusIndicator 
            :activeToolCallInfo="activeToolCallInfo"
            :isVisible="true"
            :isLoading="isLoading"
            :hasAssistantMessages="hasAssistantMessages"
          />
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
/* ONLY essential scrolling behavior - everything else moved to components */
.flex-1.overflow-y-auto {
  scroll-behavior: smooth;
}
</style>
