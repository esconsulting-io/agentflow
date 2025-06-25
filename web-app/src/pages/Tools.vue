<script setup lang="ts">
import { ref, onMounted, computed } from 'vue'
import { ChevronDownIcon, ChevronRightIcon, MagnifyingGlassIcon, WrenchScrewdriverIcon } from '@heroicons/vue/24/outline'
import { useUniversalDisplay } from '@/composables/useUniversalDisplay'

// Interface for Tool (matches backend ToolAPIResponse now, includes agent_name)
interface Tool {
  name: string
  description: string
  input_schema_openai: Record<string, any> | null // Schema can be null
  tags?: string[]
  group?: string
  icon?: string | null
  agent_name?: string | null // Added agent name
}

// Interface for Agent Info (matches backend AgentInfoResponse)
interface AgentInfo {
  name: string
  description?: string | null
  icon?: string | null
  tool_count: number
}


const allTools = ref<Tool[]>([])
const isLoading = ref(true)
const expandedTools = ref<Set<string>>(new Set())
const searchQuery = ref('')
const agents = ref<AgentInfo[]>([])
const fetchError = ref<string | null>(null)

const toggleTool = (toolName: string) => {
  // Use tool name directly as key, assuming names are unique across agents for selection/expansion
  // If names can collide, a composite key like `${agent_name}-${tool_name}` would be needed
  if (expandedTools.value.has(toolName)) {
    expandedTools.value.delete(toolName)
  } else {
    expandedTools.value.add(toolName)
  }
}

const fetchTools = async () => {
  try {
    isLoading.value = true
    fetchError.value = null
    allTools.value = [] // Clear previous tools
    agents.value = [] // Clear previous agents

    // 1. Fetch agent list
    const agentsResponse = await fetch('http://localhost:8000/agents')
    if (!agentsResponse.ok) {
      throw new Error(`Failed to fetch agents list (status: ${agentsResponse.status})`)
    }
    agents.value = await agentsResponse.json()

    if (agents.value.length === 0) {
        console.warn("No agents returned from /agents endpoint.")
        return; // Nothing more to fetch
    }

    // 2. Create fetch promises for each agent's tools
    const toolFetchPromises = agents.value.map(agent =>
      fetch(`http://localhost:8000/agents/${agent.name}/tools`)
        .then(async (response) => {
          if (!response.ok) {
            // Log error but don't fail all if one agent's tools fail
            console.error(`Failed to fetch tools for agent ${agent.name} (status: ${response.status})`)
            return [] // Return empty array for this agent on failure
          }
          try {
            const agentTools: Tool[] = await response.json();
            // Ensure agent_name is set (backend should do it, but belt-and-suspenders)
            // return agentTools.map(tool => ({ ...tool, agent_name: agent.name }));
            return agentTools; // Backend now adds agent_name
          } catch (jsonError) {
             console.error(`Failed to parse JSON for agent ${agent.name} tools:`, jsonError);
             return []; // Return empty on parse error
          }
        })
        .catch(networkError => {
            console.error(`Network error fetching tools for agent ${agent.name}:`, networkError);
            return []; // Return empty on network error
        })
    )

    // 3. Execute all fetches concurrently and combine results
    const results = await Promise.all(toolFetchPromises)
    allTools.value = results.flat()

  } catch (error: any) {
    console.error('Error fetching agents or tools:', error)
    fetchError.value = error.message || 'An unknown error occurred while fetching data.'
  } finally {
    isLoading.value = false
  }
}

const filteredTools = computed(() => {
  if (!searchQuery.value) return allTools.value
  
  const searchLower = searchQuery.value.toLowerCase()
  return allTools.value.filter(tool => {
    return (
      tool.name.toLowerCase().includes(searchLower) ||
      tool.description.toLowerCase().includes(searchLower) ||
      (tool.agent_name?.toLowerCase().includes(searchLower) ?? false)
    )
  })
})

const groupedByAgent = computed(() => {
  return filteredTools.value.reduce((acc, tool) => {
    const agentName = tool.agent_name || 'Unknown'
    if (!acc[agentName]) acc[agentName] = []
    acc[agentName].push(tool)
    return acc
  }, {} as Record<string, Tool[]>)
})

// Helper to get agent icon - UNIFIED SYSTEM
const { getAgentDisplayConfig } = useUniversalDisplay();

const getAgentIcon = (agentName: string) => {
  const config = getAgentDisplayConfig({
    name: agentName,
    icon: agentName.toLowerCase() // Backend should eventually provide icon metadata
  });
  return config.iconComponent;
};

// Helper to get agent description
const getAgentDescription = (agentName: string, toolCount: number) => {
  switch (agentName.toLowerCase()) {
    case 'masteragent':
      return `Core reasoning and coordination agent with ${toolCount} tools`;
    case 'salesforceagent':
      return `Salesforce integration and data management with ${toolCount} tools`;
    default:
      return `${toolCount} tools available`;
  }
};

onMounted(() => {
  fetchTools()
})
</script>

<template>
  <!-- ChatGPT-inspired minimal tools page -->
  <div class="max-w-4xl mx-auto py-8 px-6">
    <!-- Simple header -->
    <div class="mb-8">
      <h1 class="text-2xl font-normal text-gray-900 mb-2">Available Tools</h1>
      <p class="text-gray-600">{{ allTools.length }} tools across {{ agents.length }} agents</p>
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
          placeholder="Search tools and agents..."
          class="w-full pl-10 pr-4 py-3 bg-white border border-gray-300 rounded-xl focus:outline-none focus:ring-2 focus:ring-blue-500 focus:border-transparent"
        />
      </div>
    </div>

    <!-- Loading state -->
    <div v-if="isLoading" class="text-center py-12">
      <div class="text-gray-500">Loading tools...</div>
    </div>

    <!-- Tools list - Enhanced grouping by agent -->
    <div v-else class="space-y-8">
      <template v-for="(tools, agentName) in groupedByAgent" :key="agentName">
        <div class="border border-gray-200 rounded-xl overflow-hidden">
          <!-- Enhanced Agent header with icon and description -->
          <div class="bg-gradient-to-r from-gray-50 to-gray-100 px-6 py-6 border-b border-gray-200">
            <div class="flex items-center space-x-4">
              <!-- Agent icon -->
              <div class="w-12 h-12 bg-white rounded-xl flex items-center justify-center shadow-sm border border-gray-200">
                <component :is="getAgentIcon(agentName)" class="h-6 w-6 text-gray-700" />
              </div>
              
              <!-- Agent info -->
              <div class="flex-1">
                <h2 class="text-xl font-semibold text-gray-900">{{ agentName }}</h2>
                <p class="text-sm text-gray-600 mt-1">{{ getAgentDescription(agentName, tools.length) }}</p>
              </div>
              
              <!-- Tool count badge -->
              <div class="bg-blue-100 text-blue-800 px-3 py-1 rounded-full text-sm font-medium">
                {{ tools.length }} {{ tools.length === 1 ? 'tool' : 'tools' }}
              </div>
            </div>
          </div>
          
          <!-- Tools grid -->
          <div class="p-6">
            <div class="grid gap-4">
              <div v-for="tool in tools" :key="tool.name" class="border border-gray-200 rounded-lg p-4 hover:bg-gray-50 transition-colors">
                <button
                  @click="toggleTool(tool.name)"
                  class="w-full flex items-center justify-between text-left"
                >
                  <div class="flex items-center space-x-3 flex-1">
                    <WrenchScrewdriverIcon class="h-5 w-5 text-gray-600 flex-shrink-0" />
                    <div class="flex-1 min-w-0">
                      <h3 class="font-medium text-gray-900">{{ tool.name }}</h3>
                      <p class="text-sm text-gray-600 mt-1 line-clamp-2">{{ tool.description }}</p>
                      
                      <!-- Tags/Groups -->
                      <div v-if="tool.tags && tool.tags.length > 0" class="flex flex-wrap gap-1 mt-2">
                        <span 
                          v-for="tag in tool.tags" 
                          :key="tag"
                          class="px-2 py-1 bg-blue-100 text-blue-700 text-xs rounded-full font-medium"
                        >
                          {{ tag }}
                        </span>
                      </div>
                      
                      <!-- Group indicator if no tags -->
                      <div v-else-if="tool.group" class="mt-2">
                        <span class="px-2 py-1 bg-gray-100 text-gray-700 text-xs rounded-full font-medium">
                          {{ tool.group }}
                        </span>
                      </div>
                    </div>
                  </div>
                  <component 
                    :is="expandedTools.has(tool.name) ? ChevronDownIcon : ChevronRightIcon" 
                    class="h-4 w-4 text-gray-400 flex-shrink-0 ml-2" 
                  />
                </button>
                
                <!-- Tool details -->
                <div v-if="expandedTools.has(tool.name)" class="mt-4 pl-8 space-y-3 border-t border-gray-100 pt-4">
                  <div v-if="tool.input_schema_openai?.properties">
                    <h4 class="text-sm font-medium text-gray-700 mb-2">Parameters</h4>
                    <div class="bg-gray-50 rounded-lg p-3 border border-gray-200">
                      <pre style="font-size: var(--code-font-size); color: var(--code-text);" class="overflow-x-auto">{{ JSON.stringify(tool.input_schema_openai.properties, null, 2) }}</pre>
                    </div>
                  </div>
                  
                  <!-- Required parameters -->
                  <div v-if="tool.input_schema_openai?.required && tool.input_schema_openai.required.length > 0">
                    <h4 class="text-sm font-medium text-gray-700 mb-2">Required Parameters</h4>
                    <div class="flex flex-wrap gap-1">
                      <span 
                        v-for="param in tool.input_schema_openai.required" 
                        :key="param"
                        class="px-2 py-1 bg-red-100 text-red-700 text-xs rounded-full font-medium"
                      >
                        {{ param }}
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
    <div v-if="!isLoading && filteredTools.length === 0" class="text-center py-12">
      <WrenchScrewdriverIcon class="mx-auto h-12 w-12 text-gray-400 mb-4" />
      <p class="text-gray-500">No tools found</p>
      <p class="text-sm text-gray-400 mt-1">Try adjusting your search terms</p>
    </div>
  </div>
</template>

<style scoped>
pre {
  white-space: pre-wrap;
  word-wrap: break-word;
}

.line-clamp-2 {
  display: -webkit-box;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
  overflow: hidden;
}
</style> 