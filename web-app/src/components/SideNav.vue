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
  <!-- ChatGPT-inspired light gray sidebar (not dark) -->
  <nav
    class="bg-gray-100 flex flex-col transition-all duration-300 min-h-screen border-r border-gray-200"
    :class="{ 'w-64': !isCollapsed, 'w-16': isCollapsed }"
  >
    <!-- Syncly Logo at top -->
    <div class="p-4 border-b border-gray-200" v-if="!isCollapsed">
      <div class="flex items-center">
        <img src="/images/syncly.svg" alt="Success Agents" class="h-8 w-8" />
      </div>
    </div>
    
    <div class="p-4 border-b border-gray-200" v-else>
      <div class="flex items-center justify-center">
        <img src="/images/syncly.svg" alt="Success Agents" class="h-8 w-8" />
      </div>
    </div>

    <!-- Navigation Items -->
    <div class="flex-1 px-3 py-3">
      <ul class="space-y-1">
        <li v-for="(item, index) in navItems" :key="index">
          <router-link
            :to="item.path"
            class="w-full flex items-center px-3 py-2 text-gray-600 hover:text-gray-900 hover:bg-gray-200 rounded-lg transition-colors text-sm"
            :class="{ 'bg-gray-200 text-gray-900': currentPath === item.path }"
          >
            <component :is="item.icon" class="h-4 w-4 flex-shrink-0" />
            <span v-if="!isCollapsed" class="ml-3 font-medium">
              {{ item.label }}
            </span>
          </router-link>
        </li>
      </ul>
    </div>

    <!-- New Chat Button - moved below divider -->
    <div class="border-t border-gray-200 p-3">
      <div v-if="!isCollapsed" class="mb-3">
        <button class="w-full flex items-center justify-center px-3 py-2.5 text-gray-700 bg-white hover:bg-gray-50 rounded-lg transition-colors border border-gray-200">
          <PlusIcon class="h-4 w-4 mr-2" />
          <span class="text-sm font-medium">New chat</span>
        </button>
      </div>
      
      <div v-else class="mb-3">
        <button class="w-full flex items-center justify-center px-2 py-2.5 text-gray-700 bg-white hover:bg-gray-50 rounded-lg transition-colors border border-gray-200">
          <PlusIcon class="h-4 w-4" />
        </button>
      </div>

      <!-- Recent Conversations - ChatGPT style -->
      <div v-if="!isCollapsed">
        <div class="text-xs text-gray-500 uppercase tracking-wide font-medium mb-2">
          Today
        </div>
        <div class="space-y-1">
          <!-- Example conversation - would be dynamic -->
          <button class="w-full text-left px-3 py-2 text-gray-600 hover:text-gray-900 hover:bg-gray-200 rounded-lg transition-colors text-sm truncate">
            Calculator usage example
          </button>
        </div>
      </div>

      <!-- Bottom collapse button -->
      <button
        @click="emit('toggle-collapse')"
        class="w-full flex items-center justify-center px-3 py-2 text-gray-500 hover:text-gray-700 hover:bg-gray-200 rounded-lg transition-colors mt-3"
      >
        <component
          :is="isCollapsed ? 'div' : 'div'"
          class="text-xs"
        >
          {{ isCollapsed ? '→' : '←' }}
        </component>
      </button>
    </div>
  </nav>
</template> 