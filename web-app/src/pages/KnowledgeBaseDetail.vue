<script setup lang="ts">
import { ref, onMounted, computed } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { 
  BookOpenIcon,
  DocumentTextIcon,
  MagnifyingGlassIcon,
  ArrowLeftIcon,
  PencilIcon,
  TrashIcon,
  ArrowPathIcon,
  FolderIcon,
  EyeIcon
} from '@heroicons/vue/24/outline'
import { 
  getKnowledgeBase,
  getKnowledgeBaseFiles,
  getKnowledgeBaseContent,
  searchKnowledgeBase,
  deleteKnowledgeBase,
  refreshKnowledgeBase
} from '@/services/api'
import type { 
  KnowledgeBaseDetailResponse, 
  FileMetadata, 
  DocumentChunk,
  ContentBrowseResponse,
  KnowledgeBaseSearchResponse
} from '@/types/knowledgeBases'
import { SearchType } from '@/types/knowledgeBases'
import EditKnowledgeBaseModal from '@/components/modals/EditKnowledgeBaseModal.vue'

const route = useRoute()
const router = useRouter()

// State
const kb = ref<KnowledgeBaseDetailResponse | null>(null)
const files = ref<FileMetadata[]>([])
const content = ref<DocumentChunk[]>([])
const searchResults = ref<KnowledgeBaseSearchResponse | null>(null)
const isLoading = ref(true)
const isLoadingFiles = ref(false)
const isLoadingContent = ref(false)
const isSearching = ref(false)
const error = ref<string | null>(null)
const activeTab = ref<'overview' | 'files' | 'content' | 'search'>('overview')
const showEditModal = ref(false)

// Search state
const searchQuery = ref('')
const searchType = ref<SearchType>(SearchType.SEMANTIC)
const searchTopK = ref(10)
const searchSimilarityThreshold = ref(0.7)
const showAdvancedSearch = ref(false)

// Content pagination
const contentPage = ref(1)
const contentPageSize = ref(20)
const totalContent = ref(0)

const kbId = computed(() => route.params.id as string)

// Load knowledge base details
const loadKnowledgeBase = async () => {
  try {
    isLoading.value = true
    error.value = null
    kb.value = await getKnowledgeBase(kbId.value)
    if (kb.value) {
      searchType.value = kb.value.search_type // Set default search type
    }
  } catch (err: any) {
    console.error('Failed to load knowledge base:', err)
    error.value = err.message || 'Failed to load knowledge base'
  } finally {
    isLoading.value = false
  }
}

// Load files
const loadFiles = async () => {
  try {
    isLoadingFiles.value = true
    files.value = await getKnowledgeBaseFiles(kbId.value)
  } catch (err: any) {
    console.error('Failed to load files:', err)
  } finally {
    isLoadingFiles.value = false
  }
}

// Load content with pagination
const loadContent = async (page = 1) => {
  try {
    isLoadingContent.value = true
    const response: ContentBrowseResponse = await getKnowledgeBaseContent(kbId.value, {
      page,
      page_size: contentPageSize.value
    })
    content.value = response.chunks
    totalContent.value = response.total_chunks
    contentPage.value = page
  } catch (err: any) {
    console.error('Failed to load content:', err)
  } finally {
    isLoadingContent.value = false
  }
}

// Search functionality
const handleSearch = async () => {
  if (!searchQuery.value.trim()) return
  
  try {
    isSearching.value = true
    searchResults.value = await searchKnowledgeBase(kbId.value, {
      query: searchQuery.value.trim(),
      search_type: searchType.value,
      top_k: searchTopK.value,
      similarity_threshold: searchSimilarityThreshold.value
    })
  } catch (err: any) {
    console.error('Search failed:', err)
  } finally {
    isSearching.value = false
  }
}

// CRUD Operations
const handleEdit = () => {
  showEditModal.value = true
}

const handleEditComplete = () => {
  showEditModal.value = false
  loadKnowledgeBase() // Refresh KB details
}

const handleDelete = async () => {
  if (!kb.value) return
  
  if (!confirm(`Are you sure you want to delete "${kb.value.name}"? This action cannot be undone.`)) {
    return
  }
  
  try {
    await deleteKnowledgeBase(kbId.value)
    router.push('/knowledge-bases')
  } catch (err: any) {
    alert(`Failed to delete knowledge base: ${err.message}`)
  }
}

const handleRefresh = async () => {
  try {
    await refreshKnowledgeBase(kbId.value)
    await loadKnowledgeBase() // Refresh details
    if (activeTab.value === 'files') await loadFiles()
    if (activeTab.value === 'content') await loadContent()
  } catch (err: any) {
    alert(`Failed to refresh knowledge base: ${err.message}`)
  }
}

// Tab handling
const handleTabChange = (tab: typeof activeTab.value) => {
  activeTab.value = tab
  
  // Load data for specific tabs
  if (tab === 'files' && files.value.length === 0) {
    loadFiles()
  }
  if (tab === 'content' && content.value.length === 0) {
    loadContent()
  }
}

// Utility functions
const formatDate = (dateString: string) => {
  return new Date(dateString).toLocaleDateString()
}

const getSearchTypeBadge = (searchType: SearchType) => {
  switch (searchType) {
    case 'semantic':
      return 'bg-blue-100 text-blue-800'
    case 'keyword':
      return 'bg-green-100 text-green-800'
    case 'hybrid':
      return 'bg-purple-100 text-purple-800'
    default:
      return 'bg-gray-100 text-gray-800'
  }
}

onMounted(() => {
  loadKnowledgeBase()
})
</script>

<template>
  <div class="max-w-6xl mx-auto py-8 px-6">
    <!-- Loading state -->
    <div v-if="isLoading" class="text-center py-12">
      <div class="text-gray-500">Loading knowledge base...</div>
    </div>
    
    <!-- Error state -->
    <div v-else-if="error" class="text-center py-12">
      <div class="text-red-600 mb-4">{{ error }}</div>
      <button 
        @click="router.push('/knowledge-bases')"
        class="text-blue-600 hover:text-blue-800"
      >
        ← Back to Knowledge Bases
      </button>
    </div>
    
    <!-- Knowledge Base Detail -->
    <div v-else-if="kb" class="flex flex-col min-h-screen">
      <!-- Sticky Header Section -->
      <div class="sticky top-0 z-10 bg-white border-b border-gray-200 -mx-6 px-6 pb-4">
        <!-- Header -->
        <div class="pt-4 mb-8">
          <!-- Breadcrumb -->
          <div class="flex items-center space-x-2 text-sm text-gray-500 mb-4">
            <button 
              @click="router.push('/knowledge-bases')"
              class="hover:text-gray-700 flex items-center space-x-1"
            >
              <ArrowLeftIcon class="h-4 w-4" />
              <span>Knowledge Bases</span>
            </button>
            <span>/</span>
            <span class="text-gray-900">{{ kb.name }}</span>
          </div>
          
          <!-- Title and Actions -->
          <div class="flex items-start justify-between">
            <div class="flex items-start space-x-4">
              <div class="w-16 h-16 bg-blue-100 rounded-xl flex items-center justify-center">
                <BookOpenIcon class="h-8 w-8 text-blue-600" />
              </div>
              <div>
                <h1 class="text-3xl font-bold text-gray-900 mb-2">{{ kb.name }}</h1>
                <p v-if="kb.description" class="text-gray-600 mb-3">{{ kb.description }}</p>
                <div class="flex items-center space-x-3">
                  <span :class="`px-3 py-1 text-sm rounded-full font-medium ${getSearchTypeBadge(kb.search_type)}`">
                    {{ kb.search_type }}
                  </span>
                  <span class="text-sm text-gray-500">{{ kb.file_count }} files</span>
                  <span class="text-sm text-gray-500">{{ kb.chunk_count }} chunks</span>
                  <span class="text-sm text-gray-500">Created {{ formatDate(kb.created_at) }}</span>
                </div>
              </div>
            </div>
            
            <!-- Action buttons -->
            <div class="flex items-center space-x-2">
              <button
                @click="handleEdit"
                class="flex items-center px-3 py-2 text-gray-600 hover:text-green-600 hover:bg-green-50 rounded-lg transition-colors"
              >
                <PencilIcon class="h-4 w-4 mr-2" />
                Edit
              </button>
              <button
                @click="handleRefresh"
                class="flex items-center px-3 py-2 text-gray-600 hover:text-orange-600 hover:bg-orange-50 rounded-lg transition-colors"
              >
                <ArrowPathIcon class="h-4 w-4 mr-2" />
                Refresh
              </button>
              <button
                @click="handleDelete"
                class="flex items-center px-3 py-2 text-gray-600 hover:text-red-600 hover:bg-red-50 rounded-lg transition-colors"
              >
                <TrashIcon class="h-4 w-4 mr-2" />
                Delete
              </button>
            </div>
          </div>
        </div>
        
        <!-- Tabs -->
        <div class="mb-0">
          <nav class="flex space-x-8 border-b border-gray-200">
            <button
              @click="handleTabChange('overview')"
              :class="`py-2 px-1 border-b-2 font-medium text-sm ${
                activeTab === 'overview' 
                  ? 'border-blue-500 text-blue-600' 
                  : 'border-transparent text-gray-500 hover:text-gray-700 hover:border-gray-300'
              }`"
            >
              Overview
            </button>
            <button
              @click="handleTabChange('files')"
              :class="`py-2 px-1 border-b-2 font-medium text-sm ${
                activeTab === 'files' 
                  ? 'border-blue-500 text-blue-600' 
                  : 'border-transparent text-gray-500 hover:text-gray-700 hover:border-gray-300'
              }`"
            >
              Files ({{ kb.file_count }})
            </button>
            <button
              @click="handleTabChange('content')"
              :class="`py-2 px-1 border-b-2 font-medium text-sm ${
                activeTab === 'content' 
                  ? 'border-blue-500 text-blue-600' 
                  : 'border-transparent text-gray-500 hover:text-gray-700 hover:border-gray-300'
              }`"
            >
              Content ({{ kb.chunk_count }})
            </button>
            <button
              @click="handleTabChange('search')"
              :class="`py-2 px-1 border-b-2 font-medium text-sm ${
                activeTab === 'search' 
                  ? 'border-blue-500 text-blue-600' 
                  : 'border-transparent text-gray-500 hover:text-gray-700 hover:border-gray-300'
              }`"
            >
              Search Preview
            </button>
          </nav>
        </div>
      </div>
      
      <!-- Scrollable Tab Content -->
      <div class="flex-1 pt-8">
        <!-- Tab Content -->
        
        <!-- Overview Tab -->
        <div v-if="activeTab === 'overview'" class="space-y-6">
          <!-- Statistics Cards -->
          <div class="grid grid-cols-1 md:grid-cols-3 gap-6">
            <div class="bg-white rounded-lg border border-gray-200 p-6">
              <div class="flex items-center">
                <div class="flex-shrink-0">
                  <FolderIcon class="h-8 w-8 text-blue-600" />
                </div>
                <div class="ml-4">
                  <p class="text-sm font-medium text-gray-500">Source Files</p>
                  <p class="text-2xl font-semibold text-gray-900">{{ kb.processing_stats.total_files }}</p>
                </div>
              </div>
            </div>
            
            <div class="bg-white rounded-lg border border-gray-200 p-6">
              <div class="flex items-center">
                <div class="flex-shrink-0">
                  <DocumentTextIcon class="h-8 w-8 text-green-600" />
                </div>
                <div class="ml-4">
                  <p class="text-sm font-medium text-gray-500">Document Chunks</p>
                  <p class="text-2xl font-semibold text-gray-900">{{ kb.processing_stats.total_chunks }}</p>
                </div>
              </div>
            </div>
            
            <div class="bg-white rounded-lg border border-gray-200 p-6">
              <div class="flex items-center">
                <div class="flex-shrink-0">
                  <EyeIcon class="h-8 w-8 text-purple-600" />
                </div>
                <div class="ml-4">
                  <p class="text-sm font-medium text-gray-500">Avg Chunk Size</p>
                  <p class="text-2xl font-semibold text-gray-900">{{ Math.round(kb.processing_stats.avg_chunk_size) }}</p>
                </div>
              </div>
            </div>
          </div>
          
          <!-- Configuration -->
          <div class="bg-white rounded-lg border border-gray-200 p-6">
            <h3 class="text-lg font-medium text-gray-900 mb-4">Configuration</h3>
            <div class="grid grid-cols-2 md:grid-cols-4 gap-4">
              <div>
                <p class="text-sm text-gray-500">Search Type</p>
                <p class="font-medium">{{ kb.search_type }}</p>
              </div>
              <div>
                <p class="text-sm text-gray-500">Max Results</p>
                <p class="font-medium">{{ kb.top_k }}</p>
              </div>
              <div>
                <p class="text-sm text-gray-500">Similarity Threshold</p>
                <p class="font-medium">{{ kb.similarity_threshold }}</p>
              </div>
              <div>
                <p class="text-sm text-gray-500">Group</p>
                <p class="font-medium">{{ kb.group || 'General' }}</p>
              </div>
            </div>
          </div>
          
          <!-- Agent Usage -->
          <div v-if="kb.agents_using.length > 0" class="bg-white rounded-lg border border-gray-200 p-6">
            <h3 class="text-lg font-medium text-gray-900 mb-4">Agent Usage</h3>
            <div class="flex flex-wrap gap-2">
              <span 
                v-for="agent in kb.agents_using" 
                :key="agent"
                class="px-3 py-1 bg-blue-100 text-blue-800 text-sm rounded-full font-medium"
              >
                {{ agent }}
              </span>
            </div>
          </div>
        </div>
        
        <!-- Files Tab -->
        <div v-else-if="activeTab === 'files'">
          <div v-if="isLoadingFiles" class="text-center py-12">
            <div class="text-gray-500">Loading files...</div>
          </div>
          <div v-else class="space-y-4">
            <div
              v-for="file in files"
              :key="file.filename"
              class="bg-white rounded-lg border border-gray-200 p-6"
            >
              <div class="flex items-start justify-between">
                <div class="flex items-start space-x-4">
                  <DocumentTextIcon class="h-8 w-8 text-gray-600 mt-1" />
                  <div>
                    <h4 class="text-lg font-medium text-gray-900">{{ file.filename }}</h4>
                    <div class="flex items-center space-x-4 text-sm text-gray-500 mt-1">
                      <span>{{ file.size_mb }} MB</span>
                      <span>{{ file.file_type.toUpperCase() }}</span>
                      <span>{{ file.chunk_count }} chunks</span>
                      <span>Uploaded {{ formatDate(file.last_modified) }}</span>
                    </div>
                    <div class="mt-2">
                      <span 
                        :class="`px-2 py-1 text-xs rounded-full font-medium ${
                          file.processing_status === 'processed' ? 'bg-green-100 text-green-800' :
                          file.processing_status === 'processing' ? 'bg-yellow-100 text-yellow-800' :
                          file.processing_status === 'failed' ? 'bg-red-100 text-red-800' :
                          'bg-gray-100 text-gray-800'
                        }`"
                      >
                        {{ file.processing_status }}
                      </span>
                    </div>
                  </div>
                </div>
              </div>
            </div>
          </div>
        </div>
        
        <!-- Content Tab -->
        <div v-else-if="activeTab === 'content'">
          <div v-if="isLoadingContent" class="text-center py-12">
            <div class="text-gray-500">Loading content...</div>
          </div>
          <div v-else class="space-y-4">
            <div
              v-for="chunk in content"
              :key="chunk.id"
              class="bg-white rounded-lg border border-gray-200 p-6"
            >
              <div class="flex items-start justify-between mb-3">
                <div>
                  <p class="text-sm text-gray-500">
                    {{ chunk.source_file }} • Chunk {{ chunk.chunk_index + 1 }} • 
                    {{ chunk.word_count }} words
                  </p>
                </div>
              </div>
              <div class="prose prose-sm max-w-none">
                <p class="text-gray-700 leading-relaxed">{{ chunk.content }}</p>
              </div>
            </div>
            
            <!-- Pagination -->
            <div v-if="totalContent > contentPageSize" class="flex items-center justify-center space-x-2 pt-4">
              <button
                @click="loadContent(contentPage - 1)"
                :disabled="contentPage <= 1"
                class="px-3 py-2 text-sm text-gray-600 bg-white border border-gray-300 rounded-lg hover:bg-gray-50 disabled:opacity-50 disabled:cursor-not-allowed"
              >
                Previous
              </button>
              <span class="px-3 py-2 text-sm text-gray-600">
                Page {{ contentPage }} of {{ Math.ceil(totalContent / contentPageSize) }}
              </span>
              <button
                @click="loadContent(contentPage + 1)"
                :disabled="contentPage >= Math.ceil(totalContent / contentPageSize)"
                class="px-3 py-2 text-sm text-gray-600 bg-white border border-gray-300 rounded-lg hover:bg-gray-50 disabled:opacity-50 disabled:cursor-not-allowed"
              >
                Next
              </button>
            </div>
          </div>
        </div>
        
        <!-- Search Tab -->
        <div v-else-if="activeTab === 'search'" class="space-y-6">
          <!-- Search Form -->
          <div class="bg-white rounded-lg border border-gray-200 p-6">
            <h3 class="text-lg font-medium text-gray-900 mb-4">Test Search</h3>
            
            <!-- Basic Search -->
            <div class="space-y-4">
              <div class="grid grid-cols-1 md:grid-cols-3 gap-4">
                <div class="md:col-span-2">
                  <label class="block text-sm font-medium text-gray-700 mb-1">Query</label>
                  <input
                    v-model="searchQuery"
                    type="text"
                    @keyup.enter="handleSearch"
                    class="w-full px-3 py-2 border border-gray-300 rounded-lg focus:outline-none focus:ring-2 focus:ring-blue-500 focus:border-transparent"
                    placeholder="Enter your search query..."
                  />
                </div>
                <div>
                  <label class="block text-sm font-medium text-gray-700 mb-1">Search Type</label>
                  <select
                    v-model="searchType"
                    class="w-full px-3 py-2 border border-gray-300 rounded-lg focus:outline-none focus:ring-2 focus:ring-blue-500 focus:border-transparent"
                  >
                    <option value="semantic">Semantic</option>
                    <option value="keyword">Keyword</option>
                    <option value="hybrid">Hybrid</option>
                  </select>
                </div>
              </div>
              
              <!-- Advanced Options Toggle -->
              <div class="border border-gray-200 rounded-lg">
                <button
                  type="button"
                  @click="showAdvancedSearch = !showAdvancedSearch"
                  class="w-full px-4 py-3 text-left bg-gray-50 hover:bg-gray-100 transition-colors rounded-t-lg"
                >
                  <div class="flex items-center justify-between">
                    <span class="text-sm font-medium text-gray-700">Advanced Search Options</span>
                    <svg 
                      :class="{ 'transform rotate-180': showAdvancedSearch }"
                      class="h-4 w-4 text-gray-500 transition-transform"
                      fill="none" viewBox="0 0 24 24" stroke="currentColor"
                    >
                      <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M19 9l-7 7-7-7" />
                    </svg>
                  </div>
                </button>
                
                <!-- Advanced Options -->
                <div v-if="showAdvancedSearch" class="p-4 space-y-4 border-t border-gray-200">
                  <div class="grid grid-cols-2 gap-4">
                    <!-- Top K -->
                    <div>
                      <label class="block text-sm font-medium text-gray-700 mb-1">Max Results</label>
                      <input
                        v-model.number="searchTopK"
                        type="number"
                        min="1"
                        max="50"
                        class="w-full px-3 py-2 border border-gray-300 rounded-lg focus:outline-none focus:ring-2 focus:ring-blue-500 focus:border-transparent"
                      />
                      <p class="text-xs text-gray-500 mt-1">Number of results to return (1-50)</p>
                    </div>
                    
                    <!-- Similarity Threshold -->
                    <div>
                      <label class="block text-sm font-medium text-gray-700 mb-1">Similarity Threshold</label>
                      <input
                        v-model.number="searchSimilarityThreshold"
                        type="number"
                        min="0"
                        max="1"
                        step="0.1"
                        class="w-full px-3 py-2 border border-gray-300 rounded-lg focus:outline-none focus:ring-2 focus:ring-blue-500 focus:border-transparent"
                      />
                      <p class="text-xs text-gray-500 mt-1">Minimum similarity score (0.0-1.0)</p>
                    </div>
                  </div>
                  
                  <div class="text-sm text-gray-600 bg-blue-50 p-3 rounded-lg border border-blue-200">
                    <p class="font-medium text-blue-900 mb-1">Search Tips:</p>
                    <ul class="text-blue-700 space-y-1">
                      <li>• <strong>Semantic:</strong> Best for meaning-based queries ("How to install packages")</li>
                      <li>• <strong>Keyword:</strong> Best for exact terms ("npm install")</li>
                      <li>• <strong>Hybrid:</strong> Combines both approaches for comprehensive results</li>
                      <li>• <strong>Lower threshold:</strong> More results, potentially less relevant</li>
                      <li>• <strong>Higher threshold:</strong> Fewer results, more precise matches</li>
                    </ul>
                  </div>
                </div>
              </div>
              
              <!-- Search Button -->
              <div class="flex items-center justify-end">
                <button
                  @click="handleSearch"
                  :disabled="!searchQuery.trim() || isSearching"
                  class="flex items-center justify-center px-6 py-2 bg-blue-600 text-white rounded-lg hover:bg-blue-700 transition-colors disabled:opacity-50 disabled:cursor-not-allowed"
                >
                  <MagnifyingGlassIcon v-if="!isSearching" class="h-4 w-4 mr-2" />
                  <div v-else class="animate-spin h-4 w-4 mr-2 border-2 border-white border-t-transparent rounded-full"></div>
                  {{ isSearching ? 'Searching...' : 'Search' }}
                </button>
              </div>
            </div>
          </div>
          
          <!-- Search Results -->
          <div v-if="searchResults" class="space-y-4">
            <div class="flex items-center justify-between">
              <h3 class="text-lg font-medium text-gray-900">
                Search Results ({{ searchResults?.total_results || 0 }})
              </h3>
              <div v-if="searchResults?.search_metadata" class="text-sm text-gray-500">
                Processed in {{ searchResults.search_metadata.processing_time_ms }}ms
              </div>
            </div>
            
            <div class="space-y-4">
              <div
                v-for="(result, index) in (searchResults?.results || [])"
                :key="(result as any).chunk_id || result.chunk?.id || index"
                class="bg-white rounded-lg border border-gray-200 p-6"
              >
                <div class="flex items-start justify-between mb-3">
                  <div>
                    <p class="text-sm text-gray-500">
                      Result {{ index + 1 }} • Score: {{ ((result as any).similarity_score || result.score || 0).toFixed(3) }} • 
                      {{ (result as any).metadata?.source_file || (result as any).source_file || result.chunk?.source_file || 'Unknown' }} • 
                      Chunk {{ ((result as any).metadata?.chunk_number || (result as any).chunk_index || result.chunk?.chunk_index || 0) }}
                    </p>
                  </div>
                </div>
                <div class="prose prose-sm max-w-none">
                  <p class="text-gray-700 leading-relaxed">{{ (result as any).content || result.chunk?.content }}</p>
                </div>
                <div v-if="result.explanation" class="mt-3 p-3 bg-blue-50 border border-blue-200 rounded-lg">
                  <p class="text-sm text-blue-700">{{ result.explanation }}</p>
                </div>
              </div>
            </div>
          </div>
        </div>
      </div>
    </div>
    
    <!-- Edit Modal -->
    <EditKnowledgeBaseModal 
      v-if="showEditModal && kb" 
      :knowledge-base-id="kb.id"
      @close="showEditModal = false" 
      @updated="handleEditComplete" 
    />
  </div>
</template>

<style scoped>
.prose {
  max-width: none;
}
</style> 