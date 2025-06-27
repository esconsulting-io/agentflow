<script setup lang="ts">
import { ref, computed } from 'vue'
import { 
  XMarkIcon, 
  CloudArrowUpIcon, 
  DocumentTextIcon,
  ExclamationTriangleIcon,
  CheckCircleIcon,
  TrashIcon
} from '@heroicons/vue/24/outline'
import { createKnowledgeBase } from '@/services/api'
import type { CreateKnowledgeBaseRequest, SearchType } from '@/types/knowledgeBases'

const emit = defineEmits<{
  (e: 'close'): void
  (e: 'created'): void
}>()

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

const selectedFiles = ref<File[]>([])
const isUploading = ref(false)
const uploadError = ref<string | null>(null)
const uploadSuccess = ref(false)
const showAdvanced = ref(false)

// File upload handling
const fileInput = ref<HTMLInputElement | null>(null)

const handleFileSelect = (event: Event) => {
  const input = event.target as HTMLInputElement
  if (input.files) {
    const files = Array.from(input.files)
    selectedFiles.value = [...selectedFiles.value, ...files]
  }
  // Reset input to allow selecting the same file again
  if (input) input.value = ''
}

const removeFile = (index: number) => {
  selectedFiles.value.splice(index, 1)
}

const triggerFileSelect = () => {
  fileInput.value?.click()
}

// File validation
const allowedTypes = ['.txt', '.md', '.pdf', '.docx', '.doc', '.html', '.htm', '.rtf', '.csv', '.json']
const maxFileSize = 100 * 1024 * 1024 // 100MB
const maxTotalSize = 500 * 1024 * 1024 // 500MB

const validateFiles = computed(() => {
  const errors: string[] = []
  
  if (selectedFiles.value.length === 0) {
    errors.push('At least one file is required')
  }
  
  // Check individual file sizes and types
  for (const file of selectedFiles.value) {
    if (file.size > maxFileSize) {
      errors.push(`File "${file.name}" is too large (max 100MB)`)
    }
    
    const extension = '.' + file.name.split('.').pop()?.toLowerCase()
    if (!allowedTypes.includes(extension)) {
      errors.push(`File "${file.name}" has unsupported type. Allowed: ${allowedTypes.join(', ')}`)
    }
  }
  
  // Check total size
  const totalSize = selectedFiles.value.reduce((sum, file) => sum + file.size, 0)
  if (totalSize > maxTotalSize) {
    errors.push(`Total file size too large (max 500MB). Current: ${formatFileSize(totalSize)}`)
  }
  
  return errors
})

const canSubmit = computed(() => {
  return formData.value.name.trim() && 
         selectedFiles.value.length > 0 && 
         validateFiles.value.length === 0 && 
         !isUploading.value
})

// Utility functions
const formatFileSize = (bytes: number): string => {
  if (bytes === 0) return '0 Bytes'
  const k = 1024
  const sizes = ['Bytes', 'KB', 'MB', 'GB']
  const i = Math.floor(Math.log(bytes) / Math.log(k))
  return parseFloat((bytes / Math.pow(k, i)).toFixed(2)) + ' ' + sizes[i]
}

const getFileIcon = (_filename: string) => {
  // All files use the same document icon for simplicity
  return DocumentTextIcon
}

// Form submission
const handleSubmit = async () => {
  if (!canSubmit.value) return
  
  try {
    isUploading.value = true
    uploadError.value = null
    
    const request: CreateKnowledgeBaseRequest = {
      name: formData.value.name.trim(),
      description: formData.value.description.trim() || undefined,
      search_type: formData.value.search_type,
      top_k: formData.value.top_k,
      similarity_threshold: formData.value.similarity_threshold,
      group: formData.value.group.trim() || undefined,
      icon: formData.value.icon.trim() || undefined,
      files: selectedFiles.value,
      enable_query_rewrite: formData.value.enable_query_rewrite,
      enable_query_expansion: formData.value.enable_query_expansion,
      enable_hyde: formData.value.enable_hyde,
      enable_surrounding_chunks: formData.value.enable_surrounding_chunks
    }
    
    await createKnowledgeBase(request)
    
    uploadSuccess.value = true
    setTimeout(() => {
      emit('created')
      emit('close')
    }, 1500)
    
  } catch (error: any) {
    console.error('Failed to create knowledge base:', error)
    uploadError.value = error.message || 'Failed to create knowledge base'
  } finally {
    isUploading.value = false
  }
}

const handleClose = () => {
  if (!isUploading.value) {
    emit('close')
  }
}
</script>

<template>
  <!-- Modal backdrop -->
  <div class="fixed inset-0 bg-black bg-opacity-50 flex items-center justify-center z-50" @click="handleClose">
    <!-- Modal content -->
    <div class="bg-white rounded-lg shadow-xl max-w-2xl w-full mx-4 max-h-[90vh] flex flex-col" @click.stop>
      <!-- Sticky Header -->
      <div class="sticky top-0 z-10 bg-white rounded-t-lg border-b border-gray-200">
        <div class="flex items-center justify-between p-6">
          <h2 class="text-xl font-semibold text-gray-900">Create Knowledge Base</h2>
          <button
            @click="handleClose"
            :disabled="isUploading"
            class="p-2 text-gray-400 hover:text-gray-600 rounded-lg transition-colors disabled:opacity-50"
          >
            <XMarkIcon class="h-5 w-5" />
          </button>
        </div>
      </div>
      
      <!-- Scrollable Content -->
      <div class="flex-1 overflow-y-auto">
        <!-- Success state -->
        <div v-if="uploadSuccess" class="p-6 text-center">
          <CheckCircleIcon class="mx-auto h-12 w-12 text-green-500 mb-4" />
          <h3 class="text-lg font-medium text-gray-900 mb-2">Knowledge Base Created!</h3>
          <p class="text-gray-600">Your knowledge base is being processed and will be available shortly.</p>
        </div>
        
        <!-- Form -->
        <form v-else @submit.prevent="handleSubmit" class="p-6 space-y-6">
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
                :disabled="isUploading"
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
                :disabled="isUploading"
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
                :disabled="isUploading"
                class="w-full px-3 py-2 border border-gray-300 rounded-lg focus:outline-none focus:ring-2 focus:ring-blue-500 focus:border-transparent disabled:bg-gray-50"
                placeholder="e.g., Documentation, Research (default: General)"
              />
            </div>
          </div>
          
          <!-- Configuration -->
          <div class="space-y-4">
            <h3 class="text-lg font-medium text-gray-900">Configuration</h3>
            
            <!-- Search Type -->
            <div>
              <label for="search_type" class="block text-sm font-medium text-gray-700 mb-1">
                Search Type
              </label>
              <select
                id="search_type"
                v-model="formData.search_type"
                :disabled="isUploading"
                class="w-full px-3 py-2 border border-gray-300 rounded-lg focus:outline-none focus:ring-2 focus:ring-blue-500 focus:border-transparent disabled:bg-gray-50"
              >
                <option value="semantic">Semantic (Best for meaning-based search)</option>
                <option value="keyword">Keyword (Best for exact term matching)</option>
                <option value="hybrid">Hybrid (Combines semantic and keyword)</option>
              </select>
            </div>
            
            <!-- Basic Settings Grid -->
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
                  :disabled="isUploading"
                  class="w-full px-3 py-2 border border-gray-300 rounded-lg focus:outline-none focus:ring-2 focus:ring-blue-500 focus:border-transparent disabled:bg-gray-50"
                />
                <p class="text-xs text-gray-500 mt-1">Maximum number of results to return</p>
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
                  :disabled="isUploading"
                  class="w-full px-3 py-2 border border-gray-300 rounded-lg focus:outline-none focus:ring-2 focus:ring-blue-500 focus:border-transparent disabled:bg-gray-50"
                />
                <p class="text-xs text-gray-500 mt-1">Minimum similarity score (0.0 = any, 1.0 = exact)</p>
              </div>
            </div>
            
            <!-- Advanced Settings Collapsible -->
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
                      :disabled="isUploading"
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
                      :disabled="isUploading"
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
                      :disabled="isUploading"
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
                      :disabled="isUploading"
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
          
          <!-- File Upload -->
          <div class="space-y-4">
            <h3 class="text-lg font-medium text-gray-900">Files <span class="text-red-500">*</span></h3>
            
            <!-- File Upload Area -->
            <div class="border-2 border-dashed border-gray-300 rounded-lg p-6">
              <div class="text-center">
                <CloudArrowUpIcon class="mx-auto h-12 w-12 text-gray-400 mb-4" />
                <div class="space-y-2">
                  <button
                    type="button"
                    @click="triggerFileSelect"
                    :disabled="isUploading"
                    class="inline-flex items-center px-4 py-2 bg-blue-600 text-white rounded-lg hover:bg-blue-700 transition-colors disabled:opacity-50"
                  >
                    <CloudArrowUpIcon class="h-4 w-4 mr-2" />
                    Choose Files
                  </button>
                  <p class="text-sm text-gray-600">
                    or drag and drop files here
                  </p>
                  <p class="text-xs text-gray-500">
                    Supported: {{ allowedTypes.join(', ') }}
                  </p>
                  <p class="text-xs text-gray-500">
                    Max file size: 100MB, Total: 500MB
                  </p>
                </div>
              </div>
            </div>
            
            <!-- Hidden file input -->
            <input
              ref="fileInput"
              type="file"
              multiple
              :accept="allowedTypes.join(',')"
              @change="handleFileSelect"
              class="hidden"
            />
            
            <!-- Selected Files -->
            <div v-if="selectedFiles.length > 0" class="space-y-2">
              <h4 class="text-sm font-medium text-gray-700">Selected Files ({{ selectedFiles.length }})</h4>
              <div class="space-y-2 max-h-40 overflow-y-auto">
                <div
                  v-for="(file, index) in selectedFiles"
                  :key="`${file.name}-${index}`"
                  class="flex items-center justify-between p-3 bg-gray-50 rounded-lg"
                >
                  <div class="flex items-center space-x-3">
                    <component :is="getFileIcon(file.name)" class="h-5 w-5 text-gray-600" />
                    <div>
                      <p class="text-sm font-medium text-gray-900">{{ file.name }}</p>
                      <p class="text-xs text-gray-500">{{ formatFileSize(file.size) }}</p>
                    </div>
                  </div>
                  <button
                    type="button"
                    @click="removeFile(index)"
                    :disabled="isUploading"
                    class="p-1 text-gray-400 hover:text-red-600 transition-colors disabled:opacity-50"
                  >
                    <TrashIcon class="h-4 w-4" />
                  </button>
                </div>
              </div>
            </div>
            
            <!-- File Validation Errors -->
            <div v-if="validateFiles.length > 0" class="space-y-2">
              <div
                v-for="error in validateFiles"
                :key="error"
                class="flex items-center space-x-2 p-3 bg-red-50 border border-red-200 rounded-lg"
              >
                <ExclamationTriangleIcon class="h-5 w-5 text-red-500 flex-shrink-0" />
                <p class="text-sm text-red-700">{{ error }}</p>
              </div>
            </div>
          </div>
          
          <!-- Error message -->
          <div v-if="uploadError" class="p-4 bg-red-50 border border-red-200 rounded-lg">
            <div class="flex">
              <ExclamationTriangleIcon class="h-5 w-5 text-red-500 flex-shrink-0" />
              <div class="ml-3">
                <p class="text-sm text-red-700">{{ uploadError }}</p>
              </div>
            </div>
          </div>
          
          <!-- Footer -->
          <div class="flex items-center justify-end space-x-3 pt-6 border-t border-gray-200">
            <button
              type="button"
              @click="handleClose"
              :disabled="isUploading"
              class="px-4 py-2 text-gray-700 bg-gray-100 rounded-lg hover:bg-gray-200 transition-colors disabled:opacity-50"
            >
              Cancel
            </button>
            <button
              type="submit"
              :disabled="!canSubmit"
              class="flex items-center px-4 py-2 bg-blue-600 text-white rounded-lg hover:bg-blue-700 transition-colors disabled:opacity-50 disabled:cursor-not-allowed"
            >
              <CloudArrowUpIcon v-if="isUploading" class="animate-spin h-4 w-4 mr-2" />
              {{ isUploading ? 'Creating...' : 'Create Knowledge Base' }}
            </button>
          </div>
        </form>
      </div>
    </div>
  </div>
</template>

<style scoped>
/* Custom scrollbar for file list */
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