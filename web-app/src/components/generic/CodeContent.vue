<template>
  <div class="code-content">
    <div class="bg-white rounded-xl border border-gray-200 overflow-hidden">
      <!-- Header -->
      <div v-if="shouldShowHeader" class="px-4 py-2 border-b bg-gradient-to-r from-gray-50 to-slate-50 border-gray-200">
        <div class="flex items-center justify-between">
          <div class="flex items-center space-x-2">
            <CodeBracketIcon class="w-4 h-4 flex-shrink-0 text-gray-500" />
            <span class="text-xs font-semibold uppercase tracking-wide text-gray-700">
              {{ title }}
            </span>
            <span v-if="detectedLanguage" class="inline-flex items-center px-2 py-0.5 rounded text-xs font-medium bg-gray-100 text-gray-800">
              {{ detectedLanguage }}
            </span>
          </div>
          
          <!-- Copy Button -->
          <button 
            @click="copyCode"
            class="flex items-center gap-1 px-2 py-1 text-xs text-gray-500 hover:text-gray-700 hover:bg-gray-100 rounded transition-colors"
            :title="copyButtonText"
          >
            <component :is="copyIcon" class="w-3 h-3" />
            {{ copyButtonText }}
          </button>
        </div>
      </div>
      
      <!-- Code Content -->
      <div class="code-display">
        <div v-if="hasValidCodeData" class="relative">
          <!-- Code Block -->
          <div class="code-container">
            <pre class="code-pre"><code class="code-block" :class="languageClass">{{ codeData }}</code></pre>
          </div>
        </div>
        
        <!-- Empty State -->
        <div v-else class="p-8 text-center">
          <CodeBracketIcon class="w-8 h-8 mx-auto text-gray-400 mb-2" />
          <p class="text-sm text-gray-500">No code content available</p>
        </div>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, ref } from 'vue';
import type { UnifiedTimelineEvent } from '@/types/unifiedEvents';
import { CodeBracketIcon, ClipboardIcon, CheckIcon } from '@heroicons/vue/24/outline';

const props = defineProps<{
  event: UnifiedTimelineEvent;
}>();

const copied = ref(false);

const codeData = computed(() => {
  let content = props.event?.content;
  
  // Handle result field from tool responses
  if (content?.result) {
    try {
      content = typeof content.result === 'string' 
        ? JSON.parse(content.result) 
        : content.result;
    } catch (e) {
      // If parsing fails, treat result as raw string (likely code)
      content = content.result;
    }
  }
  
  // Handle string content (direct code)
  if (typeof content === 'string') {
    return content;
  }
  
  // Handle object content with code field
  if (typeof content === 'object' && content !== null) {
    return content.code || content.content || content.text || '';
  }
  
  return '';
});

const title = computed(() => props.event?.display_config?.title || 'Code');
const shouldShowHeader = computed(() => props.event?.display_config?.show_header !== false);

const hasValidCodeData = computed(() => {
  return codeData.value && codeData.value.trim().length > 0;
});

// Simple language detection based on common patterns
const detectedLanguage = computed(() => {
  const code = codeData.value;
  if (!code) return null;
  
  // Python
  if (/\b(def|import|from|class|if __name__|print\()\b/.test(code)) {
    return 'Python';
  }
  
  // JavaScript/TypeScript
  if (/\b(function|const|let|var|=>|console\.log)\b/.test(code)) {
    return code.includes('interface') || code.includes(': string') ? 'TypeScript' : 'JavaScript';
  }
  
  // SQL
  if (/\b(SELECT|FROM|WHERE|INSERT|UPDATE|DELETE)\b/i.test(code)) {
    return 'SQL';
  }
  
  // Shell/Bash
  if (/^#!/.test(code) || /\$\s/.test(code) || /\b(echo|grep|awk|sed)\b/.test(code)) {
    return 'Shell';
  }
  
  // JSON
  if (/^\s*[{\[]/.test(code.trim()) && /[}\]]\s*$/.test(code.trim())) {
    try {
      JSON.parse(code);
      return 'JSON';
    } catch {
      // Not valid JSON
    }
  }
  
  return null;
});

const languageClass = computed(() => {
  const lang = detectedLanguage.value?.toLowerCase();
  return lang ? `language-${lang}` : '';
});

const copyIcon = computed(() => copied.value ? CheckIcon : ClipboardIcon);
const copyButtonText = computed(() => copied.value ? 'Copied!' : 'Copy');

const copyCode = async () => {
  try {
    await navigator.clipboard.writeText(codeData.value);
    copied.value = true;
    setTimeout(() => {
      copied.value = false;
    }, 2000);
  } catch (err) {
    console.error('Failed to copy code:', err);
  }
};
</script>

<style scoped>
.code-content {
  @apply w-full;
}

.code-display {
  @apply w-full;
}

.code-container {
  background-color: var(--code-bg);
  border-radius: 0 0 var(--radius-lg) var(--radius-lg);
}

.code-pre {
  font-family: ui-monospace, SFMono-Regular, "SF Mono", Consolas, "Liberation Mono", Menlo, monospace;
  font-size: var(--text-sm);
  line-height: var(--leading-relaxed);
  margin: 0;
  padding: var(--space-4);
  overflow-x: auto;
  background: transparent;
  
  /* Custom scrollbar */
  scrollbar-width: thin;
  scrollbar-color: var(--text-muted) var(--bg-secondary);
}

.code-pre::-webkit-scrollbar {
  height: 6px;
}

.code-pre::-webkit-scrollbar-track {
  background: var(--bg-secondary);
  border-radius: var(--radius-sm);
}

.code-pre::-webkit-scrollbar-thumb {
  background: var(--text-muted);
  border-radius: var(--radius-sm);
}

.code-pre::-webkit-scrollbar-thumb:hover {
  background: var(--text-tertiary);
}

.code-block {
  color: var(--text-primary);
  background: transparent;
  font-family: inherit;
  font-size: inherit;
  white-space: pre;
  word-break: normal;
  word-wrap: normal;
  tab-size: 2;
}

/* Language-specific highlighting hints */
.language-python {
  color: #3776ab;
}

.language-javascript {
  color: #f7df1e;
}

.language-typescript {
  color: #3178c6;
}

.language-sql {
  color: #336791;
}

.language-shell {
  color: #4eaa25;
}

.language-json {
  color: #292929;
}
</style> 