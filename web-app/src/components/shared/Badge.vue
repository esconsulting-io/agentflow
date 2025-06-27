<script setup lang="ts">
import { computed } from 'vue'

export interface BadgeProps {
  variant?: 'primary' | 'success' | 'warning' | 'error' | 'neutral' | 'purple' | 'green'
  size?: 'small' | 'medium' | 'large'
  text: string
}

const props = withDefaults(defineProps<BadgeProps>(), {
  variant: 'neutral',
  size: 'medium'
})

// Badge component ready

// Compute badge classes based on variant and size
const badgeClasses = computed(() => {
  const variants = {
    primary: 'bg-blue-100 text-blue-800',
    success: 'bg-green-100 text-green-800', 
    warning: 'bg-yellow-100 text-yellow-800',
    error: 'bg-red-100 text-red-800',
    neutral: 'bg-gray-100 text-gray-800',
    purple: 'bg-purple-100 text-purple-800',
    green: 'bg-emerald-100 text-emerald-800'
  }
  
  const sizes = {
    small: 'px-2 py-1 text-xs',
    medium: 'px-3 py-1 text-sm', 
    large: 'px-4 py-2 text-base'
  }
  
  return `${variants[props.variant]} ${sizes[props.size]} rounded-full font-medium`
})
</script>

<template>
  <span :class="badgeClasses" class="badge-component">
    {{ text }}
  </span>
</template>

<style scoped>
/* Clean badge styling */
.badge-component {
  display: inline-flex;
  align-items: center;
  white-space: nowrap;
  font-weight: 500;
  border-radius: 9999px;
  line-height: 1;
}
</style> 