<script setup lang="ts">
import { ref } from 'vue'
import SideNav from './components/SideNav.vue'
import TopBar from './components/TopBar.vue'

const isSideNavCollapsed = ref(false)
</script>

<template>
  <div class="h-screen flex flex-col bg-gray-50">
    <!-- Top Navigation Bar -->
    <TopBar />
    
    <div class="flex-1 flex overflow-hidden">
      <!-- Side Navigation -->
      <SideNav 
        :is-collapsed="isSideNavCollapsed"
        @toggle-collapse="isSideNavCollapsed = !isSideNavCollapsed"
      />
      
      <!-- Main Content Area -->
      <main class="flex-1 overflow-auto bg-white rounded-tl-lg shadow-lg">
        <router-view></router-view>
      </main>
    </div>
  </div>
</template>

<style>
@import '@/assets/main.css';
</style> 