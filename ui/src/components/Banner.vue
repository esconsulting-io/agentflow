<template>
  <div v-if="visible" :class="['af-banner', `af-banner--${variant}`]">
    <div class="af-banner__content">
      <slot />
    </div>
    <button v-if="dismissible" class="af-banner__close" @click="onClose">×</button>
  </div>
</template>

<script setup lang="ts">
import { ref, watchEffect } from 'vue'

interface Props {
  variant?: 'info' | 'success' | 'warning' | 'error'
  dismissible?: boolean
  modelValue?: boolean
}

const props = withDefaults(defineProps<Props>(), {
  variant: 'info',
  dismissible: true,
  modelValue: true
})

const emit = defineEmits<{(e:'update:modelValue', v:boolean):void}>()
const visible = ref<boolean>(props.modelValue)

watchEffect(() => { visible.value = props.modelValue })

function onClose() {
  emit('update:modelValue', false)
}
</script>

<style scoped>
.af-banner {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 12px 16px;
  border-radius: 8px;
  border: 1px solid var(--af-border, #e5e7eb);
  font-size: 14px;
  line-height: 1.4;
  margin: 8px 0;
}
.af-banner__content { margin-right: 8px; }
.af-banner__close {
  border: none;
  background: transparent;
  cursor: pointer;
  font-size: 18px;
  line-height: 1;
  color: inherit;
}
.af-banner--info { background: #f0f7ff; color: #0b6bcb; border-color: #cfe3ff; }
.af-banner--success { background: #edf9f0; color: #1b7f45; border-color: #c9f0d6; }
.af-banner--warning { background: #fff8e6; color: #965e00; border-color: #ffe3a3; }
.af-banner--error { background: #fff0f0; color: #b42318; border-color: #ffd1cf; }
</style>
