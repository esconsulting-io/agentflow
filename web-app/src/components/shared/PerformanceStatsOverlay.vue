<script setup lang="ts">
// Props
defineProps<{
  virtualStats: {
    visibleItemsCount: number;
    totalItemsCount: number;
    scrollPosition: number;
  };
  lazyStats: {
    loadedItemsCount: number;
    pendingItemsCount: number;
  };
  memoStats: {
    cacheHits: number;
    cacheMisses: number;
    cacheSize: number;
  };
}>();
</script>

<template>
  <div class="bg-black/80 text-white text-xs p-3 rounded-lg font-mono backdrop-blur-sm">
    <div class="space-y-1">
      <div class="text-green-400 font-semibold">Performance Stats</div>
      
      <div class="border-t border-gray-600 pt-1">
        <div class="text-blue-300">Virtual Scrolling</div>
        <div>Visible: {{ virtualStats.visibleItemsCount }}/{{ virtualStats.totalItemsCount }}</div>
        <div>Scroll: {{ Math.round(virtualStats.scrollPosition) }}px</div>
      </div>
      
      <div class="border-t border-gray-600 pt-1">
        <div class="text-yellow-300">Lazy Loading</div>
        <div>Loaded: {{ lazyStats.loadedItemsCount }}</div>
        <div>Pending: {{ lazyStats.pendingItemsCount }}</div>
      </div>
      
      <div class="border-t border-gray-600 pt-1">
        <div class="text-purple-300">Memoization</div>
        <div>Hits: {{ memoStats.cacheHits }}</div>
        <div>Misses: {{ memoStats.cacheMisses }}</div>
        <div>Size: {{ memoStats.cacheSize }}</div>
      </div>
    </div>
  </div>
</template>

<style scoped>
.backdrop-blur-sm {
  backdrop-filter: blur(4px);
  -webkit-backdrop-filter: blur(4px);
}
</style> 