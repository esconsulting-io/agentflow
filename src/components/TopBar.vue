<script setup lang="ts">
import { Bars3Icon } from '@heroicons/vue/24/outline'
</script>

<template>
  <header class="bg-white border-b px-4 py-2 flex items-center justify-between">
    <!-- Left section -->
    <div class="flex items-center space-x-4">
      <button class="text-gray-500 hover:text-gray-700">
        <Bars3Icon class="h-6 w-6" />
      </button>
      <h1 class="text-xl font-semibold text-gray-900">Success Agents</h1>
    </div>

    <!-- Right section -->
    <div class="flex items-center space-x-4">
      <button class="px-4 py-2 text-sm font-medium text-gray-700 hover:text-gray-900">
        Help
      </button>
      <button class="px-4 py-2 text-sm font-medium text-gray-700 hover:text-gray-900">
        Settings
      </button>
    </div>
  </header>
</template> 