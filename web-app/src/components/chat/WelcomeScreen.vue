<script setup lang="ts">
import { SparklesIcon as SparklesIconSolid } from '@heroicons/vue/24/solid';

// --- Props ---
const props = defineProps<{
  suggestions: string[];
}>();

// --- Emits ---
const emit = defineEmits<{
  (e: 'suggestion-click', suggestion: string): void;
}>();
</script>

<template>
  <!-- EXACT welcome screen extraction from ChatMessageDisplay.vue -->
  <div class="flex items-center justify-center min-h-[60vh] px-6">
    <div class="text-center max-w-md">
      <div class="w-12 h-12 mx-auto mb-8 bg-black rounded-full flex items-center justify-center">
        <SparklesIconSolid class="h-6 w-6 text-white" />
      </div>
      <h1 class="text-2xl font-normal text-gray-900 mb-8">How can I help you today?</h1>
      <div class="flex flex-wrap gap-2 justify-center">
        <button 
          v-for="suggestionItem in suggestions" 
          :key="suggestionItem"
          @click="$emit('suggestion-click', suggestionItem)"
          class="px-4 py-2 bg-gray-100 hover:bg-gray-200 rounded-2xl text-sm text-gray-700 transition-colors"
        >
          {{ suggestionItem }}
        </button>
      </div>
    </div>
  </div>
</template>

<style scoped>
/* EXACT styling preservation - suggestion pills from original */
.px-4.py-2.bg-gray-100 {
  font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', 'Roboto', 'Oxygen', 'Ubuntu', 'Cantarell', sans-serif;
  font-size: 0.875rem;
  font-weight: 400;
  background-color: #f3f4f6;
  color: #374151;
  border: 1px solid #e5e7eb;
  transition: all 0.15s ease;
}

.px-4.py-2.bg-gray-100:hover {
  background-color: #e5e7eb;
  border-color: #d1d5db;
  transform: translateY(-1px);
}

/* Welcome screen typography */
.text-2xl {
  font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', 'Roboto', 'Oxygen', 'Ubuntu', 'Cantarell', sans-serif;
  font-weight: 500;
  color: #111827;
  letter-spacing: -0.01em;
}

/* Interactive button improvements */
button {
  transition: all 0.2s ease-out;
}

button:active {
  transform: scale(0.98);
}

/* Remove focus states */
button:focus-visible {
  outline: none;
}
</style> 