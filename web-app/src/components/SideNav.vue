<script setup lang="ts">
import { computed } from 'vue'
import { useRoute } from 'vue-router'
import {
  ChatBubbleLeftRightIcon,
  WrenchScrewdriverIcon,
  BookOpenIcon,
  ClockIcon,
  Cog6ToothIcon,
  PlusIcon
} from '@heroicons/vue/24/outline'

defineProps<{
  isCollapsed: boolean
}>()

const emit = defineEmits<{
  (e: 'toggle-collapse'): void
}>()

const route = useRoute()

const navItems = [
  { icon: ChatBubbleLeftRightIcon, label: 'Chats', path: '/' },
  { icon: WrenchScrewdriverIcon, label: 'Tools', path: '/tools' },
  { icon: BookOpenIcon, label: 'Knowledge', path: '/knowledge-bases' },
  { icon: ClockIcon, label: 'History', path: '/history' },
  { icon: Cog6ToothIcon, label: 'Settings', path: '/settings' }
]

const currentPath = computed(() => route.path)
</script>

<template>
  <!-- Modern, elegant sidebar with sophisticated hierarchy -->
  <nav
    class="bg-white flex flex-col transition-all duration-300 min-h-screen border-r border-gray-100 shadow-sm"
    :class="{ 'w-64': !isCollapsed, 'w-16': isCollapsed }"
  >
    <!-- Clean brand header - PROPERLY ALIGNED WITH MAIN HEADER -->
    <div class="flex items-center justify-between px-6 py-2.5 bg-white border-b border-gray-100" v-if="!isCollapsed">
      <div class="flex items-center">
        <img src="/images/syncly.svg" alt="Success Agents" class="h-8 w-8" />
      </div>
    </div>
    
    <div class="flex items-center justify-center px-2 py-2.5 bg-white border-b border-gray-100" v-else>
      <img src="/images/syncly.svg" alt="Success Agents" class="h-8 w-8 flex-shrink-0" />
    </div>

    <!-- Main navigation with elegant spacing -->
    <div class="flex-1 px-3 py-4">
      <nav class="space-y-1">
        <router-link
          v-for="(item, index) in navItems" 
          :key="index"
          :to="item.path"
          class="group flex items-center px-3 py-2.5 text-sm font-medium rounded-xl transition-all duration-200 relative"
          :class="currentPath === item.path 
            ? 'bg-blue-50 text-blue-700 shadow-sm' 
            : 'text-gray-600 hover:text-gray-900 hover:bg-gray-50'"
        >
          <!-- Active indicator -->
          <div 
            v-if="currentPath === item.path" 
            class="absolute left-0 top-1/2 -translate-y-1/2 w-0.5 h-6 bg-blue-600 rounded-full"
          ></div>
          
          <component 
            :is="item.icon" 
            class="h-5 w-5 flex-shrink-0 transition-colors duration-200"
            :class="currentPath === item.path ? 'text-blue-600' : 'text-gray-400 group-hover:text-gray-600'"
          />
          <span v-if="!isCollapsed" class="ml-3 truncate">
            {{ item.label }}
          </span>
        </router-link>
      </nav>
    </div>

    <!-- New Chat Button - Subtle, muted styling -->
    <div class="border-t border-gray-100 p-4 space-y-4">
      <button 
        v-if="!isCollapsed"
        class="w-full flex items-center justify-center px-4 py-3 bg-gray-100 hover:bg-gray-200 text-gray-700 hover:text-gray-900 rounded-xl font-medium text-sm border border-gray-200 transition-all duration-200"
      >
        <PlusIcon class="h-4 w-4 mr-2" />
        <span>New Chat</span>
      </button>
      
      <button 
        v-else
        class="w-full flex items-center justify-center p-3 bg-gray-100 hover:bg-gray-200 text-gray-700 hover:text-gray-900 rounded-xl border border-gray-200 transition-all duration-200"
      >
        <PlusIcon class="h-4 w-4" />
      </button>

      <!-- Recent conversations with elegant typography -->
      <div v-if="!isCollapsed" class="space-y-3">
        <div class="flex items-center justify-between">
          <h3 class="text-xs font-semibold text-gray-900 uppercase tracking-wider">Recent</h3>
        </div>
        <div class="space-y-1">
          <button class="w-full text-left px-3 py-2 text-sm text-gray-600 hover:text-gray-900 hover:bg-gray-50 rounded-lg transition-colors duration-200 truncate group">
            <span class="block truncate">Calculator usage example</span>
            <span class="text-xs text-gray-400 group-hover:text-gray-500">2 hours ago</span>
          </button>
        </div>
      </div>

      <!-- Elegant collapse toggle -->
      <button
        @click="emit('toggle-collapse')"
        class="w-full flex items-center justify-center p-2 text-gray-400 hover:text-gray-600 hover:bg-gray-50 rounded-lg transition-all duration-200"
        :title="isCollapsed ? 'Expand sidebar' : 'Collapse sidebar'"
      >
        <svg 
          class="w-4 h-4 transition-transform duration-200" 
          :class="{ 'rotate-180': isCollapsed }"
          fill="none" 
          stroke="currentColor" 
          viewBox="0 0 24 24"
        >
          <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M15 19l-7-7 7-7" />
        </svg>
      </button>
    </div>
  </nav>
</template> 