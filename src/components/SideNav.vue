<script setup lang="ts">
import { ref, computed } from 'vue'
import { useRoute } from 'vue-router'
import {
  ChatBubbleLeftRightIcon,
  WrenchScrewdriverIcon,
  ClockIcon,
  Cog6ToothIcon,
  ChevronLeftIcon,
  ChevronRightIcon
} from '@heroicons/vue/24/outline'

const props = defineProps<{
  isCollapsed: boolean
}>()

const emit = defineEmits<{
  (e: 'toggle-collapse'): void
}>()

const route = useRoute()

const navItems = [
  { icon: ChatBubbleLeftRightIcon, label: 'Chats', path: '/' },
  { icon: WrenchScrewdriverIcon, label: 'Tools', path: '/tools' },
  { icon: ClockIcon, label: 'History', path: '/history' },
  { icon: Cog6ToothIcon, label: 'Settings', path: '/settings' }
]

const currentPath = computed(() => route.path)
</script>

<template>
  <nav
    class="bg-white border-r flex flex-col transition-all duration-300"
    :class="{ 'w-64': !isCollapsed, 'w-16': isCollapsed }"
  >
    <!-- Navigation Items -->
    <div class="flex-1 py-4">
      <ul class="space-y-2">
        <li v-for="(item, index) in navItems" :key="index">
          <router-link
            :to="item.path"
            class="w-full flex items-center px-4 py-2 text-gray-700 hover:bg-gray-100 transition-colors"
            :class="{ 'bg-gray-100': currentPath === item.path }"
          >
            <component :is="item.icon" class="h-5 w-5" />
            <span v-if="!isCollapsed" class="ml-3 text-sm font-medium">
              {{ item.label }}
            </span>
          </router-link>
        </li>
      </ul>
    </div>

    <!-- Collapse Toggle -->
    <button
      @click="emit('toggle-collapse')"
      class="border-t p-4 text-gray-500 hover:text-gray-700 flex items-center justify-center"
    >
      <component
        :is="isCollapsed ? ChevronRightIcon : ChevronLeftIcon"
        class="h-5 w-5"
      />
      <span v-if="!isCollapsed" class="ml-2 text-sm">
        Collapse
      </span>
    </button>
  </nav>
</template> 