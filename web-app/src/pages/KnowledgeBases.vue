<script setup lang="ts">
import { ref, onMounted, computed } from 'vue'
import { 
  ChevronDownIcon, 
  ChevronRightIcon, 
  MagnifyingGlassIcon, 
  BookOpenIcon,
  PlusIcon,
  FolderIcon,
  EyeIcon,
  PencilIcon,
  TrashIcon,
  ArrowPathIcon
} from '@heroicons/vue/24/outline'
import { 
  getKnowledgeBases, 
  deleteKnowledgeBase, 
  refreshKnowledgeBase 
} from '@/services/api'
import type { KnowledgeBaseMetadata, SearchType } from '@/types/knowledgeBases'
import CreateKnowledgeBaseModal from '@/components/modals/CreateKnowledgeBaseModal.vue'
import EditKnowledgeBaseModal from '@/components/modals/EditKnowledgeBaseModal.vue'

const knowledgeBases = ref<KnowledgeBaseMetadata[]>([])
const isLoading = ref(true)
const expandedKBs = ref<Set<string>>(new Set())
const searchQuery = ref('')
const fetchError = ref<string | null>(null)
const showCreateModal = ref(false)
const showEditModal = ref(false)
const editingKnowledgeBaseId = ref<string | null>(null)

const toggleKB = (kbId: string) => {
  if (expandedKBs.value.has(kbId)) {
    expandedKBs.value.delete(kbId)
  } else {
    expandedKBs.value.add(kbId)
  }
}

const fetchKnowledgeBases = async () => {
  try {
    isLoading.value = true
    fetchError.value = null
    knowledgeBases.value = await getKnowledgeBases()
  } catch (error: any) {
    console.error('Error fetching knowledge bases:', error)
    fetchError.value = error.message || 'An unknown error occurred while fetching knowledge bases.'
  } finally {
    isLoading.value = false
  }
}

const filteredKnowledgeBases = computed(() => {
  if (!searchQuery.value) return knowledgeBases.value
  
  const searchLower = searchQuery.value.toLowerCase()
  return knowledgeBases.value.filter(kb => {
    return (
      kb.name.toLowerCase().includes(searchLower) ||
      kb.description?.toLowerCase().includes(searchLower) ||
      kb.group?.toLowerCase().includes(searchLower)
    )
  })
})

const groupedByGroup = computed(() => {
  return filteredKnowledgeBases.value.reduce((acc, kb) => {
    const groupName = kb.group || 'General'
    if (!acc[groupName]) acc[groupName] = []
    acc[groupName].push(kb)
    return acc
  }, {} as Record<string, KnowledgeBaseMetadata[]>)
})

// Helper to get search type badge color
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

// Helper to format file count
const formatFileCount = (count: number) => {
  return `${count} ${count === 1 ? 'file' : 'files'}`
}

// Helper to format chunk count
const formatChunkCount = (count: number) => {
  return `${count} ${count === 1 ? 'chunk' : 'chunks'}`
}

// Helper to format date
const formatDate = (dateString: string) => {
  return new Date(dateString).toLocaleDateString()
}

// CRUD Operations
const handleDelete = async (kb: KnowledgeBaseMetadata) => {
  if (!confirm(`Are you sure you want to delete "${kb.name}"? This action cannot be undone.`)) {
    return
  }
  
  try {
    await deleteKnowledgeBase(kb.id)
    await fetchKnowledgeBases() // Refresh list
  } catch (error: any) {
    alert(`Failed to delete knowledge base: ${error.message}`)
  }
}

const handleRefresh = async (kb: KnowledgeBaseMetadata) => {
  try {
    await refreshKnowledgeBase(kb.id)
    await fetchKnowledgeBases() // Refresh list
  } catch (error: any) {
    alert(`Failed to refresh knowledge base: ${error.message}`)
  }
}

const handleEdit = (kb: KnowledgeBaseMetadata) => {
  editingKnowledgeBaseId.value = kb.id
  showEditModal.value = true
}

const handleEditComplete = () => {
  showEditModal.value = false
  editingKnowledgeBaseId.value = null
  fetchKnowledgeBases() // Refresh list to show updated data
}

onMounted(() => {
  fetchKnowledgeBases()
})
</script>

<template>
  <!-- ChatGPT-inspired minimal knowledge bases page -->
  <div class="max-w-4xl mx-auto py-8 px-6">
    <!-- Header with Create button -->
    <div class="mb-8 flex items-center justify-between">
      <div>
        <h1 class="text-2xl font-normal text-gray-900 mb-2">Knowledge Bases</h1>
        <p class="text-gray-600">{{ knowledgeBases.length }} knowledge bases available</p>
      </div>
      <button
        @click="showCreateModal = true"
        class="flex items-center px-4 py-2 bg-blue-600 text-white rounded-lg hover:bg-blue-700 transition-colors"
      >
        <PlusIcon class="h-4 w-4 mr-2" />
        Create Knowledge Base
      </button>
    </div>

    <!-- Error state -->
    <div v-if="fetchError" class="mb-6 p-4 bg-red-50 border border-red-200 text-red-700 rounded-lg">
      {{ fetchError }}
    </div>

    <!-- Search -->
    <div class="mb-8">
      <div class="relative">
        <MagnifyingGlassIcon class="absolute left-3 top-3 h-5 w-5 text-gray-400" />
        <input
          type="text"
          v-model="searchQuery"
          placeholder="Search knowledge bases..."
          class="w-full pl-10 pr-4 py-3 bg-white border border-gray-300 rounded-xl focus:outline-none focus:ring-2 focus:ring-blue-500 focus:border-transparent"
        />
      </div>
    </div>

    <!-- Loading state -->
    <div v-if="isLoading" class="text-center py-12">
      <div class="text-gray-500">Loading knowledge bases...</div>
    </div>

    <!-- Knowledge bases list - Grouped by group -->
    <div v-else class="space-y-8">
      <template v-for="(kbs, groupName) in groupedByGroup" :key="groupName">
        <div class="border border-gray-200 rounded-xl overflow-hidden">
          <!-- Group header -->
          <div class="bg-gradient-to-r from-gray-50 to-gray-100 px-6 py-6 border-b border-gray-200">
            <div class="flex items-center space-x-4">
              <!-- Group icon -->
              <div class="w-12 h-12 bg-white rounded-xl flex items-center justify-center shadow-sm border border-gray-200">
                <FolderIcon class="h-6 w-6 text-gray-700" />
              </div>
              
              <!-- Group info -->
              <div class="flex-1">
                <h2 class="text-xl font-semibold text-gray-900">{{ groupName }}</h2>
                <p class="text-sm text-gray-600 mt-1">{{ kbs.length }} {{ kbs.length === 1 ? 'knowledge base' : 'knowledge bases' }}</p>
              </div>
              
              <!-- Knowledge base count badge -->
              <div class="bg-indigo-100 text-indigo-800 px-3 py-1 rounded-full text-sm font-medium">
                {{ kbs.length }} {{ kbs.length === 1 ? 'KB' : 'KBs' }}
              </div>
            </div>
          </div>
          
          <!-- Knowledge bases grid -->
          <div class="p-6">
            <div class="grid gap-4">
              <div v-for="kb in kbs" :key="kb.id" class="border border-gray-200 rounded-lg p-4 hover:bg-gray-50 transition-colors">
                <!-- KB Header -->
                <div class="flex items-center justify-between mb-4">
                  <button
                    @click="toggleKB(kb.id)"
                    class="flex items-center space-x-3 flex-1 text-left"
                  >
                    <component :is="BookOpenIcon" class="h-5 w-5 text-gray-600 flex-shrink-0" />
                    <div class="flex-1 min-w-0">
                      <h3 class="font-medium text-gray-900">{{ kb.name }}</h3>
                      <p class="text-sm text-gray-600 mt-1 line-clamp-2">{{ kb.description || 'No description provided' }}</p>
                    </div>
                    <component 
                      :is="expandedKBs.has(kb.id) ? ChevronDownIcon : ChevronRightIcon" 
                      class="h-4 w-4 text-gray-400 flex-shrink-0" 
                    />
                  </button>
                  
                  <!-- Action buttons -->
                  <div class="flex items-center space-x-2 ml-4">
                    <button
                      @click="$router.push(`/knowledge-bases/${kb.id}`)"
                      class="p-2 text-gray-400 hover:text-blue-600 hover:bg-blue-50 rounded-lg transition-colors"
                      title="View Details"
                    >
                      <EyeIcon class="h-4 w-4" />
                    </button>
                    <button
                      @click="handleEdit(kb)"
                      class="p-2 text-gray-400 hover:text-green-600 hover:bg-green-50 rounded-lg transition-colors"
                      title="Edit"
                    >
                      <PencilIcon class="h-4 w-4" />
                    </button>
                    <button
                      @click="handleRefresh(kb)"
                      class="p-2 text-gray-400 hover:text-orange-600 hover:bg-orange-50 rounded-lg transition-colors"
                      title="Refresh"
                    >
                      <ArrowPathIcon class="h-4 w-4" />
                    </button>
                    <button
                      @click="handleDelete(kb)"
                      class="p-2 text-gray-400 hover:text-red-600 hover:bg-red-50 rounded-lg transition-colors"
                      title="Delete"
                    >
                      <TrashIcon class="h-4 w-4" />
                    </button>
                  </div>
                </div>
                
                <!-- KB Quick Info -->
                <div class="flex flex-wrap gap-2 mb-3">
                  <!-- Search type badge -->
                  <span :class="`px-2 py-1 text-xs rounded-full font-medium ${getSearchTypeBadge(kb.search_type)}`">
                    {{ kb.search_type }}
                  </span>
                  
                  <!-- File count -->
                  <span class="px-2 py-1 bg-gray-100 text-gray-700 text-xs rounded-full font-medium">
                    {{ formatFileCount(kb.file_count) }}
                  </span>
                  
                  <!-- Chunk count -->
                  <span class="px-2 py-1 bg-gray-100 text-gray-700 text-xs rounded-full font-medium">
                    {{ formatChunkCount(kb.chunk_count) }}
                  </span>
                </div>
                
                <!-- Expanded details -->
                <div v-if="expandedKBs.has(kb.id)" class="mt-4 space-y-3 border-t border-gray-100 pt-4">
                  <!-- Configuration -->
                  <div>
                    <h4 class="text-sm font-medium text-gray-700 mb-2">Configuration</h4>
                    <div class="bg-gray-50 rounded-lg p-3 border border-gray-200">
                      <div class="grid grid-cols-2 gap-4 text-xs">
                        <div>
                          <span class="text-gray-500">Top K:</span>
                          <span class="ml-2 font-medium">{{ kb.top_k }}</span>
                        </div>
                        <div>
                          <span class="text-gray-500">Similarity:</span>
                          <span class="ml-2 font-medium">{{ kb.similarity_threshold }}</span>
                        </div>
                        <div>
                          <span class="text-gray-500">Created:</span>
                          <span class="ml-2 font-medium">{{ formatDate(kb.created_at) }}</span>
                        </div>
                        <div>
                          <span class="text-gray-500">Updated:</span>
                          <span class="ml-2 font-medium">{{ formatDate(kb.updated_at) }}</span>
                        </div>
                      </div>
                    </div>
                  </div>
                  
                  <!-- Agent Access -->
                  <div v-if="kb.agent_access.length > 0">
                    <h4 class="text-sm font-medium text-gray-700 mb-2">Agent Access</h4>
                    <div class="flex flex-wrap gap-1">
                      <span 
                        v-for="agent in kb.agent_access" 
                        :key="agent"
                        class="px-2 py-1 bg-blue-100 text-blue-700 text-xs rounded-full font-medium"
                      >
                        {{ agent }}
                      </span>
                    </div>
                  </div>
                </div>
              </div>
            </div>
          </div>
        </div>
      </template>
    </div>

    <!-- Empty state -->
    <div v-if="!isLoading && filteredKnowledgeBases.length === 0" class="text-center py-12">
      <BookOpenIcon class="mx-auto h-12 w-12 text-gray-400 mb-4" />
      <p class="text-gray-500">No knowledge bases found</p>
      <p class="text-sm text-gray-400 mt-1">Create your first knowledge base to get started</p>
      <button
        @click="showCreateModal = true"
        class="mt-4 inline-flex items-center px-4 py-2 bg-blue-600 text-white rounded-lg hover:bg-blue-700 transition-colors"
      >
        <PlusIcon class="h-4 w-4 mr-2" />
        Create Knowledge Base
      </button>
    </div>
  </div>

  <!-- Create Knowledge Base Modal -->
  <CreateKnowledgeBaseModal 
    v-if="showCreateModal" 
    @close="showCreateModal = false" 
    @created="fetchKnowledgeBases" 
  />
  
  <!-- Edit Knowledge Base Modal -->
  <EditKnowledgeBaseModal 
    v-if="showEditModal && editingKnowledgeBaseId" 
    :knowledge-base-id="editingKnowledgeBaseId"
    @close="showEditModal = false" 
    @updated="handleEditComplete" 
  />
</template>

<style scoped>
.line-clamp-2 {
  display: -webkit-box;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
  overflow: hidden;
}
</style> 