<template>
  <div class="table-content">
    <div class="bg-white rounded-xl border border-gray-200 overflow-hidden">
      <!-- Header -->
      <div v-if="shouldShowHeader" class="px-4 py-2 border-b bg-gradient-to-r from-blue-50 to-indigo-50 border-blue-200">
        <div class="flex items-center space-x-2">
          <TableCellsIcon class="w-4 h-4 flex-shrink-0 text-blue-500" />
          <span class="text-xs font-semibold uppercase tracking-wide text-blue-700">
            {{ title }}
          </span>
        </div>
      </div>
      
      <!-- Table -->
      <div class="overflow-x-auto">
        <table class="w-full">
          <!-- Table Header -->
          <thead v-if="headers.length > 0" class="bg-gray-50">
            <tr>
              <th 
                v-for="header in headers" 
                :key="header"
                class="px-4 py-2 text-left text-xs font-medium text-gray-700 uppercase tracking-wider"
              >
                {{ header }}
              </th>
            </tr>
          </thead>
          
          <!-- Table Body -->
          <tbody class="bg-white divide-y divide-gray-200">
            <tr v-for="(row, index) in rows" :key="index" class="hover:bg-gray-50">
              <td 
                v-for="(cell, cellIndex) in row" 
                :key="cellIndex"
                class="px-4 py-2 text-sm text-gray-900"
              >
                {{ cell }}
              </td>
            </tr>
          </tbody>
        </table>
      </div>
      
      <!-- Empty State -->
      <div v-if="rows.length === 0" class="p-8 text-center">
        <TableCellsIcon class="w-8 h-8 mx-auto text-gray-400 mb-2" />
        <p class="text-sm text-gray-500">No data available</p>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed } from 'vue';
import type { UnifiedTimelineEvent } from '@/types/unifiedEvents';
import { TableCellsIcon } from '@heroicons/vue/24/outline';

// --- Props ---
const props = defineProps<{
  event: UnifiedTimelineEvent;
}>();

// --- Table Data Processing ---
const tableData = computed(() => {
  let content = props.event?.content;
  
  // Handle result field from tool responses
  if (content?.result) {
    try {
      // If result is a string, try to parse it as JSON
      content = typeof content.result === 'string' 
        ? JSON.parse(content.result) 
        : content.result;
    } catch (e) {
      console.warn('Failed to parse table result data:', e);
      content = content.result;
    }
  }
  
  // Handle different table data formats
  if (Array.isArray(content)) {
    // Array of objects: [{ name: "John", age: 30 }, { name: "Jane", age: 25 }]
    if (content.length > 0 && typeof content[0] === 'object') {
      const headers = Object.keys(content[0]);
      const rows = content.map(item => headers.map(header => item[header] || ''));
      return { headers, rows };
    }
    
    // Array of arrays: [["Name", "Age"], ["John", "30"], ["Jane", "25"]]
    if (content.length > 0 && Array.isArray(content[0])) {
      const headers = content[0] || [];
      const rows = content.slice(1);
      return { headers, rows };
    }
  }
  
  // Object with headers and rows: { headers: [...], rows: [...] }
  if (content && typeof content === 'object') {
    if (content.headers && content.rows) {
      return {
        headers: content.headers || [],
        rows: content.rows || []
      };
    }
    
    // Single object: { name: "John", age: 30 }
    const headers = Object.keys(content);
    const rows = [headers.map(header => content[header] || '')];
    return { headers, rows };
  }
  
  return { headers: [], rows: [] };
});

const headers = computed(() => tableData.value.headers);
const rows = computed(() => tableData.value.rows);

// --- Display Configuration ---
const title = computed(() => {
  return props.event?.display_config?.title || 'Table Data';
});

const shouldShowHeader = computed(() => {
  return props.event?.display_config?.show_header !== false;
});
</script>

<style scoped>
.table-content {
  @apply w-full;
}

/* Custom scrollbar for table overflow */
.overflow-x-auto::-webkit-scrollbar {
  height: 6px;
}

.overflow-x-auto::-webkit-scrollbar-track {
  background: var(--bg-secondary);
  border-radius: var(--radius-sm);
}

.overflow-x-auto::-webkit-scrollbar-thumb {
  background: var(--text-muted);
  border-radius: var(--radius-sm);
}

.overflow-x-auto::-webkit-scrollbar-thumb:hover {
  background: var(--text-tertiary);
}
</style> 