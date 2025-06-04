<script setup lang="ts">
import { ref } from 'vue'
import SideNav from './components/SideNav.vue'
import TopBar from './components/TopBar.vue'

const isSideNavCollapsed = ref(false)
</script>

<template>
  <!-- ChatGPT-inspired ultra-clean layout -->
  <div class="h-screen flex bg-white">
    <!-- Side Navigation - minimal styling -->
    <SideNav 
      :is-collapsed="isSideNavCollapsed"
      @toggle-collapse="isSideNavCollapsed = !isSideNavCollapsed"
    />
    
    <div class="flex-1 flex flex-col">
      <!-- Top Bar - minimal -->
      <TopBar />
      
      <!-- Main Content Area - no shadows, minimal styling -->
      <main class="flex-1 overflow-auto">
        <router-view></router-view>
      </main>
    </div>
  </div>
</template>

<style>
@import '@/assets/main.css';
</style> 