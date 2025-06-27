<script setup lang="ts">
import { ref, onMounted } from 'vue'
import { 
  XMarkIcon, 
  ExclamationTriangleIcon,
  CheckCircleIcon,
  Cog6ToothIcon
} from '@heroicons/vue/24/outline'
import { 
  getKnowledgeBase, 
  updateKnowledgeBase 
} from '@/services/api'
import type { UpdateKnowledgeBaseRequest, SearchType, KnowledgeBaseDetailResponse } from '@/types/knowledgeBases'
import { hasFormChanges } from '@/utils/formHelpers'

const props = defineProps<{
  knowledgeBaseId: string
}>()

const emit = defineEmits<{
  (e: 'close'): void
  (e: 'updated'): void
}>()

// State
const isLoading = ref(true)
const isUpdating = ref(false)
const updateError = ref<string | null>(null)
const updateSuccess = ref(false)
const originalKB = ref<KnowledgeBaseDetailResponse | null>(null)

// Form state
const formData = ref({
  name: '',
  description: '',
  search_type: 'semantic' as SearchType,
  top_k: 5,
  similarity_threshold: 0.7,
  group: '',
  icon: '',
  enable_query_rewrite: false,
  enable_query_expansion: false,
  enable_hyde: false,
  enable_surrounding_chunks: false
})

const showAdvanced = ref(false)

// Load knowledge base data
const loadKnowledgeBase = async () => {
  try {
    isLoading.value = true
    updateError.value = null
    
    const kb = await getKnowledgeBase(props.knowledgeBaseId)
    if (!kb) {
      throw new Error(`Knowledge base '${props.knowledgeBaseId}' not found`)
    }
    
    originalKB.value = kb
    
    // Populate form with current values
    formData.value = {
      name: kb.name,
      description: kb.description || '',
      search_type: kb.search_type,
      top_k: kb.top_k,
      similarity_threshold: kb.similarity_threshold,
      group: kb.group || '',
      icon: kb.icon || '',
      enable_query_rewrite: kb.enable_query_rewrite || false,
      enable_query_expansion: kb.enable_query_expansion || false,
      enable_hyde: kb.enable_hyde || false,
      enable_surrounding_chunks: kb.enable_surrounding_chunks || false
    }
    
  } catch (error: any) {
    console.error('Failed to load knowledge base:', error)
    updateError.value = error.message || 'Failed to load knowledge base details'
  } finally {
    isLoading.value = false
  }
}

// Check if form has changes using centralized utility
const hasChanges = () => {
  if (!originalKB.value) return false
  
  // Create normalized comparison objects
  const current = {
    name: formData.value.name,
    description: formData.value.description,
    search_type: formData.value.search_type,
    top_k: formData.value.top_k,
    similarity_threshold: formData.value.similarity_threshold,
    group: formData.value.group,
    icon: formData.value.icon,
    enable_query_rewrite: formData.value.enable_query_rewrite,
    enable_query_expansion: formData.value.enable_query_expansion,
    enable_hyde: formData.value.enable_hyde,
    enable_surrounding_chunks: formData.value.enable_surrounding_chunks
  }
  
  const original = {
    name: originalKB.value.name,
    description: originalKB.value.description || '',
    search_type: originalKB.value.search_type,
    top_k: originalKB.value.top_k,
    similarity_threshold: originalKB.value.similarity_threshold,
    group: originalKB.value.group || '',
    icon: originalKB.value.icon || '',
    enable_query_rewrite: originalKB.value.enable_query_rewrite || false,
    enable_query_expansion: originalKB.value.enable_query_expansion || false,
    enable_hyde: originalKB.value.enable_hyde || false,
    enable_surrounding_chunks: originalKB.value.enable_surrounding_chunks || false
  }
  
  return hasFormChanges(current, original)
}

// Form submission
const handleSubmit = async () => {
  if (!hasChanges()) {
    handleClose()
    return
  }
  
  try {
    isUpdating.value = true
    updateError.value = null
    
    const request: UpdateKnowledgeBaseRequest = {
      name: formData.value.name.trim(),
      description: formData.value.description.trim() || undefined,
      search_type: formData.value.search_type,
      top_k: formData.value.top_k,
      similarity_threshold: formData.value.similarity_threshold,
      group: formData.value.group.trim() || undefined,
      icon: formData.value.icon.trim() || undefined,
      enable_query_rewrite: formData.value.enable_query_rewrite,
      enable_query_expansion: formData.value.enable_query_expansion,
      enable_hyde: formData.value.enable_hyde,
      enable_surrounding_chunks: formData.value.enable_surrounding_chunks
    }
    
    await updateKnowledgeBase(props.knowledgeBaseId, request)
    
    updateSuccess.value = true
    setTimeout(() => {
      emit('updated')
      emit('close')
    }, 1500)
    
  } catch (error: any) {
    console.error('Failed to update knowledge base:', error)
    updateError.value = error.message || 'Failed to update knowledge base'
  } finally {
    isUpdating.value = false
  }
}

const handleClose = () => {
  if (!isUpdating.value) {
    emit('close')
  }
}

onMounted(() => {
  loadKnowledgeBase()
})
</script>

<template>
  <!-- Modal backdrop -->
  <div class="fixed inset-0 bg-black bg-opacity-50 flex items-center justify-center z-50" @click="handleClose">
    <!-- Modal content -->
    <div class="bg-white rounded-lg shadow-xl max-w-2xl w-full mx-4 max-h-[90vh] flex flex-col" @click.stop>
      <!-- Sticky Header -->
      <div class="sticky top-0 z-10 bg-white rounded-t-lg border-b border-gray-200">
        <div class="flex items-center justify-between p-6">
          <div class="flex items-center space-x-3">
            <Cog6ToothIcon class="h-6 w-6 text-gray-600" />
            <h2 class="text-xl font-semibold text-gray-900">Edit Knowledge Base</h2>
          </div>
          <button
            @click="handleClose"
            :disabled="isUpdating"
            class="p-2 text-gray-400 hover:text-gray-600 rounded-lg transition-colors disabled:opacity-50"
          >
            <XMarkIcon class="h-5 w-5" />
          </button>
        </div>
      </div>
      
      <!-- Scrollable Content -->
      <div class="flex-1 overflow-y-auto">
        <!-- Loading state -->
        <div v-if="isLoading" class="p-6 text-center">
          <div class="text-gray-500">Loading knowledge base details...</div>
        </div>
        
        <!-- Success state -->
        <div v-else-if="updateSuccess" class="p-6 text-center">
          <CheckCircleIcon class="mx-auto h-12 w-12 text-green-500 mb-4" />
          <h3 class="text-lg font-medium text-gray-900 mb-2">Knowledge Base Updated!</h3>
          <p class="text-gray-600">Your changes have been saved successfully.</p>
        </div>
        
        <!-- Form -->
        <form v-else @submit.prevent="handleSubmit" class="p-6 space-y-6">
          <!-- Knowledge Base Info -->
          <div v-if="originalKB" class="bg-gray-50 rounded-lg p-4 border border-gray-200">
            <div class="flex items-center justify-between">
              <div>
                <h3 class="text-sm font-medium text-gray-700">Current Knowledge Base</h3>
                <p class="text-lg font-semibold text-gray-900 mt-1">{{ originalKB.name }}</p>
              </div>
              <div class="text-right">
                <p class="text-sm text-gray-500">{{ originalKB.file_count }} files, {{ originalKB.chunk_count }} chunks</p>
                <p class="text-xs text-gray-400">Created {{ new Date(originalKB.created_at).toLocaleDateString() }}</p>
              </div>
            </div>
          </div>
          
          <!-- Basic Information -->
          <div class="space-y-4">
            <h3 class="text-lg font-medium text-gray-900">Basic Information</h3>
            
            <!-- Name (Required) -->
            <div>
              <label for="name" class="block text-sm font-medium text-gray-700 mb-1">
                Name <span class="text-red-500">*</span>
              </label>
              <input
                id="name"
                v-model="formData.name"
                type="text"
                required
                :disabled="isUpdating"
                class="w-full px-3 py-2 border border-gray-300 rounded-lg focus:outline-none focus:ring-2 focus:ring-blue-500 focus:border-transparent disabled:bg-gray-50"
                placeholder="Enter knowledge base name"
              />
            </div>
            
            <!-- Description -->
            <div>
              <label for="description" class="block text-sm font-medium text-gray-700 mb-1">
                Description
              </label>
              <textarea
                id="description"
                v-model="formData.description"
                rows="3"
                :disabled="isUpdating"
                class="w-full px-3 py-2 border border-gray-300 rounded-lg focus:outline-none focus:ring-2 focus:ring-blue-500 focus:border-transparent disabled:bg-gray-50"
                placeholder="Optional description of the knowledge base"
              />
            </div>
            
            <!-- Group -->
            <div>
              <label for="group" class="block text-sm font-medium text-gray-700 mb-1">
                Group
              </label>
              <input
                id="group"
                v-model="formData.group"
                type="text"
                :disabled="isUpdating"
                class="w-full px-3 py-2 border border-gray-300 rounded-lg focus:outline-none focus:ring-2 focus:ring-blue-500 focus:border-transparent disabled:bg-gray-50"
                placeholder="e.g., Documentation, Research (default: General)"
              />
            </div>
          </div>
          
          <!-- Configuration -->
          <div class="space-y-4">
            <h3 class="text-lg font-medium text-gray-900">Search Configuration</h3>
            
            <!-- Search Type -->
            <div>
              <label for="search_type" class="block text-sm font-medium text-gray-700 mb-1">
                Search Type
              </label>
              <select
                id="search_type"
                v-model="formData.search_type"
                :disabled="isUpdating"
                class="w-full px-3 py-2 border border-gray-300 rounded-lg focus:outline-none focus:ring-2 focus:ring-blue-500 focus:border-transparent disabled:bg-gray-50"
              >
                <option value="semantic">Semantic (Best for meaning-based search)</option>
                <option value="keyword">Keyword (Best for exact term matching)</option>
                <option value="hybrid">Hybrid (Combines semantic and keyword)</option>
              </select>
              <p class="text-xs text-gray-500 mt-1">
                Changing search type may affect search results for existing queries
              </p>
            </div>
            
            <!-- Advanced Settings -->
            <div class="grid grid-cols-2 gap-4">
              <!-- Top K -->
              <div>
                <label for="top_k" class="block text-sm font-medium text-gray-700 mb-1">
                  Max Results (Top K)
                </label>
                <input
                  id="top_k"
                  v-model.number="formData.top_k"
                  type="number"
                  min="1"
                  max="50"
                  :disabled="isUpdating"
                  class="w-full px-3 py-2 border border-gray-300 rounded-lg focus:outline-none focus:ring-2 focus:ring-blue-500 focus:border-transparent disabled:bg-gray-50"
                />
                <p class="text-xs text-gray-500 mt-1">Maximum number of search results to return</p>
              </div>
              
              <!-- Similarity Threshold -->
              <div>
                <label for="similarity_threshold" class="block text-sm font-medium text-gray-700 mb-1">
                  Similarity Threshold
                </label>
                <input
                  id="similarity_threshold"
                  v-model.number="formData.similarity_threshold"
                  type="number"
                  min="0"
                  max="1"
                  step="0.1"
                  :disabled="isUpdating"
                  class="w-full px-3 py-2 border border-gray-300 rounded-lg focus:outline-none focus:ring-2 focus:ring-blue-500 focus:border-transparent disabled:bg-gray-50"
                />
                <p class="text-xs text-gray-500 mt-1">Minimum similarity score (0.0 to 1.0)</p>
              </div>
            </div>
            
            <!-- Advanced Query Processing Collapsible -->
            <div class="border border-gray-200 rounded-lg">
              <button
                type="button"
                @click="showAdvanced = !showAdvanced"
                class="w-full px-4 py-3 text-left bg-gray-50 hover:bg-gray-100 transition-colors rounded-t-lg"
              >
                <div class="flex items-center justify-between">
                  <span class="text-sm font-medium text-gray-700">Advanced Query Processing</span>
                  <svg 
                    :class="{ 'transform rotate-180': showAdvanced }"
                    class="h-4 w-4 text-gray-500 transition-transform"
                    fill="none" viewBox="0 0 24 24" stroke="currentColor"
                  >
                    <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M19 9l-7 7-7-7" />
                  </svg>
                </div>
              </button>
              
              <div v-if="showAdvanced" class="p-4 space-y-4 border-t border-gray-200">
                <p class="text-sm text-gray-600 mb-4">
                  Enable advanced AI-powered query enhancement features. These can improve search quality but may increase response time.
                </p>
                
                <!-- Advanced Options -->
                <div class="space-y-3">
                  <!-- Query Rewrite -->
                  <label class="flex items-start space-x-3">
                    <input
                      v-model="formData.enable_query_rewrite"
                      type="checkbox"
                      :disabled="isUpdating"
                      class="mt-0.5 h-4 w-4 text-blue-600 border-gray-300 rounded focus:ring-blue-500"
                    />
                    <div>
                      <span class="text-sm font-medium text-gray-700">Query Rewriting</span>
                      <p class="text-xs text-gray-500">Automatically rewrite queries based on conversation context for better results</p>
                    </div>
                  </label>
                  
                  <!-- Query Expansion -->
                  <label class="flex items-start space-x-3">
                    <input
                      v-model="formData.enable_query_expansion"
                      type="checkbox"
                      :disabled="isUpdating"
                      class="mt-0.5 h-4 w-4 text-blue-600 border-gray-300 rounded focus:ring-blue-500"
                    />
                    <div>
                      <span class="text-sm font-medium text-gray-700">Query Expansion</span>
                      <p class="text-xs text-gray-500">Expand queries with synonyms and related terms to find more relevant content</p>
                    </div>
                  </label>
                  
                  <!-- HyDE -->
                  <label class="flex items-start space-x-3">
                    <input
                      v-model="formData.enable_hyde"
                      type="checkbox"
                      :disabled="isUpdating"
                      class="mt-0.5 h-4 w-4 text-blue-600 border-gray-300 rounded focus:ring-blue-500"
                    />
                    <div>
                      <span class="text-sm font-medium text-gray-700">HyDE Enhancement</span>
                      <p class="text-xs text-gray-500">Generate hypothetical document embeddings to improve semantic search accuracy</p>
                    </div>
                  </label>
                  
                  <!-- Surrounding Chunks -->
                  <label class="flex items-start space-x-3">
                    <input
                      v-model="formData.enable_surrounding_chunks"
                      type="checkbox"
                      :disabled="isUpdating"
                      class="mt-0.5 h-4 w-4 text-blue-600 border-gray-300 rounded focus:ring-blue-500"
                    />
                    <div>
                      <span class="text-sm font-medium text-gray-700">Include Surrounding Context</span>
                      <p class="text-xs text-gray-500">Include chunks before and after matches to provide better context</p>
                    </div>
                  </label>
                </div>
              </div>
            </div>
          </div>
          
          <!-- Agent Usage Info -->
          <div v-if="originalKB && originalKB.agents_using.length > 0" class="bg-blue-50 rounded-lg p-4 border border-blue-200">
            <h4 class="text-sm font-medium text-blue-900 mb-2">Agent Usage</h4>
            <p class="text-sm text-blue-700 mb-2">
              This knowledge base is currently used by {{ originalKB.agents_using.length }} agent(s):
            </p>
            <div class="flex flex-wrap gap-1">
              <span 
                v-for="agent in originalKB.agents_using" 
                :key="agent"
                class="px-2 py-1 bg-blue-100 text-blue-800 text-xs rounded-full font-medium"
              >
                {{ agent }}
              </span>
            </div>
            <p class="text-xs text-blue-600 mt-2">
              Configuration changes will affect all agents using this knowledge base.
            </p>
          </div>
          
          <!-- Error message -->
          <div v-if="updateError" class="p-4 bg-red-50 border border-red-200 rounded-lg">
            <div class="flex">
              <ExclamationTriangleIcon class="h-5 w-5 text-red-500 flex-shrink-0" />
              <div class="ml-3">
                <p class="text-sm text-red-700">{{ updateError }}</p>
              </div>
            </div>
          </div>
          
          <!-- Footer -->
          <div class="flex items-center justify-between pt-6 border-t border-gray-200">
            <!-- Change indicator -->
            <div class="text-sm text-gray-600">
              <span v-if="hasChanges()" class="text-orange-600 font-medium">● Unsaved changes</span>
              <span v-else class="text-gray-500">No changes made</span>
            </div>
            
            <!-- Action buttons -->
            <div class="flex items-center space-x-3">
              <button
                type="button"
                @click="handleClose"
                :disabled="isUpdating"
                class="px-4 py-2 text-gray-700 bg-gray-100 rounded-lg hover:bg-gray-200 transition-colors disabled:opacity-50"
              >
                Cancel
              </button>
              <button
                type="submit"
                :disabled="!hasChanges() || isUpdating"
                class="flex items-center px-4 py-2 bg-blue-600 text-white rounded-lg hover:bg-blue-700 transition-colors disabled:opacity-50 disabled:cursor-not-allowed"
              >
                <Cog6ToothIcon v-if="isUpdating" class="animate-spin h-4 w-4 mr-2" />
                {{ isUpdating ? 'Updating...' : 'Save Changes' }}
              </button>
            </div>
          </div>
        </form>
      </div>
    </div>
  </div>
</template>

<style scoped>
/* Custom scrollbar */
.overflow-y-auto::-webkit-scrollbar {
  width: var(--space-1.5);
}

.overflow-y-auto::-webkit-scrollbar-track {
  background: var(--gray-100);
  border-radius: var(--radius-sm);
}

.overflow-y-auto::-webkit-scrollbar-thumb {
  background: var(--gray-400);
  border-radius: var(--radius-sm);
}

.overflow-y-auto::-webkit-scrollbar-thumb:hover {
  background: var(--gray-500);
}
</style> 