<script setup lang="ts">
import { PaperAirplaneIcon } from '@heroicons/vue/24/solid';

// Props to receive loading state from parent
const props = defineProps<{
  isLoading: boolean;
}>();

// Define v-model for the input field's value
const newMessage = defineModel<string>('newMessage', { required: true });

// Emit an event when the user wants to send the message
const emit = defineEmits(['submitMessage']);

// Handler to emit the submit event
const handleSubmit = () => {
  // Basic validation: don't submit if loading or message is empty/whitespace
  if (props.isLoading || !newMessage.value?.trim()) {
    return;
  }
  emit('submitMessage');
};
</script>

<template>
  <div class="border-t p-4">
    <div class="flex space-x-4">
      <input
        v-model="newMessage"
        @keyup.enter="handleSubmit"
        type="text"
        placeholder="Type your message..."
        :disabled="isLoading"
        class="flex-1 rounded-lg border border-gray-300 px-4 py-2 focus:outline-none focus:ring-2 focus:ring-blue-500 disabled:bg-gray-100"
      />
      <button
        @click="handleSubmit"
        :disabled="isLoading || !newMessage?.trim()"
        class="bg-blue-600 text-white rounded-lg px-4 py-2 hover:bg-blue-700 disabled:opacity-50 disabled:cursor-not-allowed"
      >
        <PaperAirplaneIcon class="h-5 w-5" />
      </button>
    </div>
  </div>
</template>

<style scoped>
/* Add component-specific styles here if needed */
</style>
