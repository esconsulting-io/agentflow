<template>
  <div 
    :style="stageBlockStyles"
    class="tokenized-stage-block"
  >
    <!-- EXACT header styling using design tokens -->
    <button 
      :style="stageHeaderStyles"
      @click="toggleExpansion"
      class="flex items-center w-full text-left transition-colors"
      :class="{ 'hover:text-secondary': true }"
    >
      <component 
        :is="expanded ? ChevronDownIcon : ChevronRightIcon" 
        :style="chevronStyles"
        class="transition-transform"
        :class="{ 'rotate-90': expanded }"
      />
      <component 
        :is="stageIcon" 
        :style="stageIconStyles"
      />
      <span :style="stageTitleStyles">
        {{ stageTitle }}
      </span>
      <span v-if="isStreaming" class="animate-ellipsis" :style="ellipsisStyles"></span>
    </button>
    
    <!-- EXACT content styling using design tokens -->
    <div 
      v-if="expanded" 
      :style="stageContentStyles"
    >
      <slot name="content" />
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, ref } from 'vue'
import { 
  ChevronDownIcon, 
  ChevronRightIcon,
  DocumentTextIcon,    // Planning
  LightBulbIcon,       // Thinking  
  MagnifyingGlassIcon  // Reflection
} from '@heroicons/vue/24/outline'
import { useDesignTokens } from '@/composables/useDesignTokens'

// Props
const props = defineProps<{
  stageType: string     // 'planning' | 'thinking' | 'reflection'
  stageTitle: string    // Display text
  isStreaming?: boolean // Show ellipsis animation
  defaultExpanded?: boolean
}>()

// Get design tokens
const { semanticColors, spacing, typography, animations, components } = useDesignTokens()

// Expansion state
const expanded = ref(props.defaultExpanded || false)

const toggleExpansion = () => {
  expanded.value = !expanded.value
}

// PRESERVE EXACT ICON MAPPING
const stageIcon = computed(() => {
  switch (props.stageType) {
    case 'planning': return DocumentTextIcon
    case 'thinking': return LightBulbIcon  
    case 'reflection': return MagnifyingGlassIcon
    default: return DocumentTextIcon
  }
})

// Stage block styles using design tokens
const stageBlockStyles = computed(() => ({
  background: components.value.stageBackground,
  border: components.value.stageBorder,
  borderRadius: components.value.stageBorderRadius,
  padding: components.value.stagePadding,
  marginBottom: components.value.stageMarginBottom
}))

// Stage header styles using design tokens
const stageHeaderStyles = computed(() => ({
  color: components.value.stageHeaderTextColor,
  fontSize: typography.value.textSm,
  fontWeight: typography.value.fontMedium,
  marginBottom: components.value.stageHeaderMarginBottom,
  transition: components.value.stageHeaderTransition
}))

// Chevron icon styles using design tokens
const chevronStyles = computed(() => ({
  height: components.value.chevronSize,
  width: components.value.chevronSize,
  marginRight: components.value.chevronMarginRight,
  color: components.value.chevronColor,
  transition: components.value.chevronTransition
}))

// Stage icon styles using design tokens
const stageIconStyles = computed(() => ({
  height: components.value.chevronSize, // Same size as chevron
  width: components.value.chevronSize,
  color: semanticColors.value.textMuted,
  marginRight: spacing.value.space2
}))

// Stage title styles using design tokens
const stageTitleStyles = computed(() => ({
  fontSize: typography.value.textXs,
  fontWeight: typography.value.fontMedium,
  color: components.value.stageTitleColor,
  textTransform: 'uppercase' as const,
  letterSpacing: components.value.stageTitleLetterSpacing
}))

// Ellipsis styles using design tokens
const ellipsisStyles = computed(() => ({
  marginLeft: spacing.value.space1,
  color: semanticColors.value.textMuted
}))

// Stage content styles using design tokens
const stageContentStyles = computed(() => ({
  marginTop: spacing.value.space2,
  paddingTop: spacing.value.space2,
  borderTop: `1px solid ${semanticColors.value.borderSecondary}`,
  gap: spacing.value.space2,
  display: 'flex',
  flexDirection: 'column' as const
}))
</script>

<style scoped>
.tokenized-stage-block {
  /* CSS custom properties are applied via :style bindings */
  /* This preserves the exact visual appearance while using tokens */
}

/* Hover state using CSS since :style can't handle pseudo-selectors easily */
.tokenized-stage-block button:hover {
  color: var(--stage-header-text-color-hover);
}

/* Rotation for chevron using class since transforms work better with classes */
.rotate-90 {
  transform: rotate(90deg);
}

/* Ensure ellipsis animation works with tokens */
.animate-ellipsis::after {
  animation: ellipsis var(--duration-ellipsis) infinite;
}
</style> 