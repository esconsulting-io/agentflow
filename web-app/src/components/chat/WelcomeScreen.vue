<script setup lang="ts">
import { SparklesIcon as SparklesIconSolid } from '@heroicons/vue/24/solid';

// --- Props ---
defineProps<{
  suggestions: string[];
}>();

// --- Emits ---
defineEmits<{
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
  font-family: var(--font-system);
  font-size: var(--text-sm);
  font-weight: var(--font-normal);
  background-color: var(--gray-100);
  color: var(--gray-700);
  border: 1px solid var(--gray-200);
  transition: var(--transition-all);
}

.px-4.py-2.bg-gray-100:hover {
  background-color: var(--gray-200);
  border-color: var(--gray-300);
  transform: translateY(-1px);
}

/* Welcome screen typography */
.text-2xl {
  font-family: var(--font-system);
  font-weight: var(--font-medium);
  color: var(--gray-900);
  letter-spacing: var(--tracking-tight);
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