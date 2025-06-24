<script setup lang="ts">
import { ref, watch, nextTick, computed } from 'vue';
import type { Message } from '@/composables/useChatState';
import WelcomeScreen from './WelcomeScreen.vue';
import MessageContainer from './MessageContainer.vue';
// import { SparklesIcon as SparklesIconSolid } from '@heroicons/vue/24/solid';
// import StatusIndicator from './StatusIndicator.vue';

// --- Props ---
const props = defineProps<{
  messages: Message[];
  isLoading: boolean;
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

// Check if there are any assistant messages
const hasAssistantMessages = computed(() => {
  return props.messages.some(m => m.role === 'assistant');
});

// Get current streaming message for status indicator
const currentStreamingMessage = computed(() => {
  // Find the last assistant message that might still be streaming
  const assistantMessages = props.messages.filter(m => m.role === 'assistant');
  return assistantMessages[assistantMessages.length - 1] || null;
});

// Determine if message is complete
const isMessageComplete = computed(() => {
  if (!currentStreamingMessage.value) return false;
  
  // A message is complete if it has content and the conversation is not loading
  return !props.isLoading && currentStreamingMessage.value.content !== '';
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
        :prettyPrintFn="prettyPrintFn"
        :events="message.unifiedEvents || []"
        :isInitialLoading="isLoading && !hasAssistantMessages && messageIndex === messages.length - 1"
      />
    </div>
  </div>
</template>

<style scoped>
/* ONLY essential scrolling behavior - everything else moved to components */
.flex-1.overflow-y-auto {
  scroll-behavior: smooth;
}
</style>
