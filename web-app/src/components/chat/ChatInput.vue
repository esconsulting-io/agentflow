<script setup lang="ts">
import { ref, onMounted, computed } from 'vue'
import { 
  PaperAirplaneIcon,
  PlusIcon,
  MicrophoneIcon,
  StopIcon,
  MagnifyingGlassIcon
} from '@heroicons/vue/24/solid'
import { WrenchScrewdriverIcon } from '@heroicons/vue/24/outline'

// Props to receive loading state from parent
const props = defineProps<{
  isLoading: boolean;
}>();

// Define v-model for the input field's value
const newMessage = defineModel<string>('newMessage', { required: true });

// Emit an event when the user wants to send the message
const emit = defineEmits(['submitMessage', 'submitStart']);

const showToolsDropdown = ref(false)
const toolSearchQuery = ref('')
const allTools = ref<Array<{name: string, description: string, agent_name?: string}>>([])

// Fetch available tools
const fetchTools = async () => {
  try {
    // Get agents first
    const agentsResponse = await fetch('http://localhost:8000/agents')
    if (!agentsResponse.ok) return
    
    const agents = await agentsResponse.json()
    const allToolsArray = []
    
    // Get tools for each agent
    for (const agent of agents) {
      try {
        const toolsResponse = await fetch(`http://localhost:8000/agents/${agent.name}/tools`)
        if (toolsResponse.ok) {
          const tools = await toolsResponse.json()
          allToolsArray.push(...tools)
        }
      } catch (e) {
        console.warn(`Failed to fetch tools for agent ${agent.name}`)
      }
    }
    
    allTools.value = allToolsArray
  } catch (error) {
    console.error('Failed to fetch tools:', error)
  }
}

// Filter tools based on search
const filteredTools = computed(() => {
  if (!toolSearchQuery.value) return allTools.value.slice(0, 10) // Show first 10 if no search
  
  const query = toolSearchQuery.value.toLowerCase()
  return allTools.value.filter(tool => 
    tool.name.toLowerCase().includes(query) ||
    tool.description.toLowerCase().includes(query) ||
    (tool.agent_name && tool.agent_name.toLowerCase().includes(query))
  ).slice(0, 10)
})

onMounted(() => {
  fetchTools()
})

// Handler to emit the submit event
const handleSubmit = () => {
  // Basic validation: don't submit if loading or message is empty/whitespace
  if (props.isLoading || !newMessage.value?.trim()) {
    return;
  }
  
  // Signal immediate submission start (before debounce)
  emit('submitStart');
  
  // Then emit the actual submit message (which may be debounced)
  emit('submitMessage');
};
</script>

<template>
  <!-- ChatGPT-inspired input area -->
  <div class="p-4 border-t border-gray-200">
    <!-- Input container -->
    <div class="max-w-4xl mx-auto">
      <div class="relative flex items-center space-x-3">
        <!-- Main input area -->
        <div class="flex-1 relative">
          <div class="flex items-center bg-white border border-gray-300 rounded-3xl shadow-sm focus-within:shadow-md transition-shadow min-h-[52px]">
            <!-- Attachment/Plus button -->
            <button 
              class="p-3 text-gray-400 hover:text-gray-600 transition-colors flex items-center justify-center"
              @click="showToolsDropdown = !showToolsDropdown"
            >
              <PlusIcon class="h-5 w-5" />
            </button>
            
            <!-- Input field -->
            <textarea
              v-model="newMessage"
              @keydown.enter.exact.prevent="handleSubmit"
              placeholder="Ask anything"
              :disabled="isLoading"
              rows="1"
              class="flex-1 resize-none border-0 bg-transparent px-2 py-3 placeholder-gray-500 focus:outline-none focus:ring-0 text-gray-900 max-h-32 min-h-0"
              style="field-sizing: content;"
            />
            
            <!-- Tools indicator -->
            <div class="flex items-center px-2">
              <button 
                class="flex items-center space-x-1 px-2 py-1 text-sm text-gray-500 hover:text-gray-700 transition-colors"
                @click="showToolsDropdown = !showToolsDropdown"
              >
                <WrenchScrewdriverIcon class="h-4 w-4" />
                <span>Tools</span>
              </button>
            </div>
            
            <!-- Voice button -->
            <button class="p-3 text-gray-400 hover:text-gray-600 transition-colors flex items-center justify-center">
              <MicrophoneIcon class="h-5 w-5" />
            </button>
          </div>
          
          <!-- Enhanced Tools dropdown -->
          <div 
            v-if="showToolsDropdown"
            class="absolute bottom-full mb-2 left-0 right-0 bg-white border border-gray-200 rounded-2xl shadow-lg z-10 max-h-80 overflow-hidden"
          >
            <!-- Search bar -->
            <div class="p-3 border-b border-gray-200">
              <div class="relative">
                <MagnifyingGlassIcon class="absolute left-3 top-3 h-4 w-4 text-gray-400" />
                <input
                  v-model="toolSearchQuery"
                  type="text"
                  placeholder="Search tools..."
                  class="w-full pl-10 pr-4 py-2 border border-gray-200 rounded-lg focus:outline-none focus:ring-2 focus:ring-blue-500 text-sm"
                />
              </div>
            </div>
            
            <!-- Tools list -->
            <div class="max-h-60 overflow-y-auto">
              <div v-if="filteredTools.length === 0" class="p-4 text-center text-gray-500 text-sm">
                No tools found
              </div>
              <div v-else class="space-y-1 p-2">
                <button 
                  v-for="tool in filteredTools" 
                  :key="`${tool.agent_name}-${tool.name}`"
                  class="w-full flex items-start px-3 py-2 text-left text-gray-700 hover:bg-gray-100 rounded-lg transition-colors"
                >
                  <WrenchScrewdriverIcon class="h-4 w-4 mr-3 mt-0.5 flex-shrink-0" />
                  <div class="flex-1 min-w-0">
                    <div class="text-sm font-medium text-gray-900">{{ tool.name }}</div>
                    <div class="text-xs text-gray-500 truncate">{{ tool.description }}</div>
                    <div v-if="tool.agent_name" class="text-xs text-blue-600 mt-1">{{ tool.agent_name }}</div>
                  </div>
                </button>
              </div>
            </div>
          </div>
        </div>

        <!-- Send button - properly aligned at same height -->
        <button
          @click="handleSubmit"
          :disabled="isLoading || !newMessage?.trim()"
          class="p-3 bg-black text-white rounded-full hover:bg-gray-800 disabled:opacity-50 disabled:cursor-not-allowed transition-colors flex items-center justify-center w-12 h-12"
        >
          <component 
            :is="isLoading ? StopIcon : PaperAirplaneIcon" 
            class="h-5 w-5" 
          />
        </button>
      </div>
      
      <!-- Disclaimer text -->
      <p class="text-xs text-gray-500 text-center mt-2">
        Success Agents can make mistakes. Check important info.
      </p>
    </div>
  </div>
</template>

<style scoped>
/* Auto-resize textarea */
textarea {
  field-sizing: content;
  max-height: 120px;
  min-height: 20px;
}

/* Ensure consistent alignment */
.flex-container {
  display: flex;
  align-items: center;
}
</style>
