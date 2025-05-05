<script setup lang="ts">
import { ref, onMounted, computed } from 'vue'
import { ChevronDownIcon, ChevronRightIcon, MagnifyingGlassIcon } from '@heroicons/vue/24/solid'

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


const allTools = ref<Tool[]>([]) // Renamed from 'tools' to avoid confusion
const selectedTools = ref<Set<string>>(new Set())
const isLoading = ref(true)
const expandedTools = ref<Set<string>>(new Set())
const searchQuery = ref('')
const agents = ref<AgentInfo[]>([]) // Store fetched agent info
const fetchError = ref<string | null>(null) // Store potential fetch errors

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
    allTools.value = results.flat() // Flatten the array of arrays into one list

    // 4. Select all tools by default (consider if this is desired with many tools)
    selectedTools.value = new Set(allTools.value.map(tool => tool.name)) // Use tool name as key

  } catch (error: any) {
    console.error('Error fetching agents or tools:', error)
    fetchError.value = error.message || 'An unknown error occurred while fetching data.'
  } finally {
    isLoading.value = false
  }
}

const filteredAndGroupedData = computed(() => {
  // 1. Filter all tools based on search query
  const filteredTools = allTools.value.filter(tool => {
    const searchLower = searchQuery.value.toLowerCase()
    return (
      tool.name.toLowerCase().includes(searchLower) ||
      tool.description.toLowerCase().includes(searchLower) ||
      (tool.group?.toLowerCase().includes(searchLower) ?? false) ||
      (tool.agent_name?.toLowerCase().includes(searchLower) ?? false)
    )
  })

  // 2. Group filtered tools by Agent Name
  const groupedByAgent = filteredTools.reduce((acc, tool) => {
    const agentName = tool.agent_name || 'Unknown Agent' // Use agent name as primary key
    if (!acc[agentName]) {
      // Find agent info to potentially display later (optional)
      const agentInfo = agents.value.find(a => a.name === agentName);
      acc[agentName] = { agentInfo: agentInfo, groups: {} }; // Initialize agent entry
    }

    // 3. Group tools within the agent by Tool Group
    const groupName = tool.group || 'Uncategorized' // Use tool group as secondary key
    if (!acc[agentName].groups[groupName]) {
      acc[agentName].groups[groupName] = []; // Initialize group array within agent
    }
    acc[agentName].groups[groupName].push(tool); // Add tool to the correct agent/group

    return acc;
  }, {} as Record<string, { agentInfo?: AgentInfo, groups: Record<string, Tool[]> }>)


  // 4. Optional: Sort agents (e.g., MasterAgent first)
  const sortedAgentNames = Object.keys(groupedByAgent).sort((a, b) => {
      if (a === 'MasterAgent') return -1;
      if (b === 'MasterAgent') return 1;
      return a.localeCompare(b);
  });

  // 5. Optional: Sort groups within each agent
  const finalGroupedData: Record<string, { agentInfo?: AgentInfo, groups: Record<string, Tool[]> }> = {};
  sortedAgentNames.forEach(agentName => {
      const agentData = groupedByAgent[agentName];
      const sortedGroupNames = Object.keys(agentData.groups).sort((a, b) => {
         // Example sorting: SubAgents first, Uncategorized last
         if (a === 'SubAgents') return -1;
         if (b === 'SubAgents') return 1;
         if (a === 'Uncategorized') return 1;
         if (b === 'Uncategorized') return -1;
         return a.localeCompare(b);
       });

       const sortedGroups: Record<string, Tool[]> = {};
       sortedGroupNames.forEach(groupName => {
           sortedGroups[groupName] = agentData.groups[groupName];
       });
       finalGroupedData[agentName] = { agentInfo: agentData.agentInfo, groups: sortedGroups };
   });


  return finalGroupedData; // Return the nested structure
})

onMounted(() => {
  fetchTools()
})
</script>

<template>
  <div class="p-6">
    <h1 class="text-2xl font-semibold text-gray-900 mb-6">Available Tools</h1>

    <div v-if="fetchError" class="mb-4 p-4 bg-red-100 text-red-700 border border-red-300 rounded-md">
        <strong>Error:</strong> {{ fetchError }}
    </div>

    <div class="bg-white rounded-lg shadow">
      <div class="p-4 border-b">
        <div class="flex items-center justify-between mb-4">
          <span class="text-sm font-medium text-gray-700">{{ allTools.length }} tools available across {{ agents.length }} agents</span>
          <span class="text-sm text-gray-500">{{ selectedTools.size }} selected</span>
        </div>

        <!-- Search Input -->
        <div class="relative">
          <div class="absolute inset-y-0 left-0 pl-3 flex items-center pointer-events-none">
            <MagnifyingGlassIcon class="h-5 w-5 text-gray-400" />
          </div>
          <input
            type="text"
            v-model="searchQuery"
            placeholder="Search tools by name, description, group, or agent..."
            class="block w-full pl-10 pr-3 py-2 border border-gray-300 rounded-md leading-5 bg-white placeholder-gray-500 focus:outline-none focus:placeholder-gray-400 focus:ring-1 focus:ring-blue-500 focus:border-blue-500 sm:text-sm"
          />
        </div>
      </div>

      <div >
        <div v-if="isLoading" class="p-4 text-center text-gray-500">
          Loading agents and tools...
        </div>

        <template v-else-if="!isLoading && allTools.length === 0 && !fetchError">
             <div class="p-4 text-center text-gray-500">
                 No tools found for any registered agents.
             </div>
        </template>

        <template v-else-if="!isLoading && Object.keys(filteredAndGroupedData).length === 0 && !fetchError">
             <div class="p-4 text-center text-gray-500">
                 No tools match your search criteria.
             </div>
        </template>

        <template v-else>
          <!-- ***** START AGENT LOOP ***** -->
          <div v-for="(agentData, agentName) in filteredAndGroupedData" :key="agentName" class="p-4 border-b last:border-b-0">
             <!-- Agent Header (Optional) -->
             <h2 class="text-xl font-semibold text-gray-800 mb-4 sticky top-0 bg-white py-2 z-10">
                 Agent: {{ agentName }}
                 <span v-if="agentData.agentInfo?.icon" class="ml-2">{{ agentData.agentInfo.icon }}</span> <!-- Example icon display -->
             </h2>

              <!-- ***** START GROUP LOOP (within Agent) ***** -->
              <div v-for="(groupTools, groupName) in agentData.groups" :key="groupName" class="mb-6 last:mb-0">
                <h3 class="text-lg font-medium text-gray-700 mb-3 ml-2">{{ groupName }}</h3>
                <div class="space-y-4 pl-4"> <!-- Indent tools within group -->
                  <!-- ***** START TOOL LOOP (within Group) ***** -->
                  <div v-for="tool in groupTools" :key="tool.name" class="bg-gray-50 rounded-lg p-3">
                    <div class="flex items-start space-x-3">
                      <input
                        type="checkbox"
                        :id="agentName + '-' + tool.name"
                        :value="tool.name"
                        v-model="selectedTools"
                        class="mt-1 rounded text-blue-600"
                      />
                      <div class="flex-1">
                        <div
                          @click="toggleTool(tool.name)"
                          class="flex items-center justify-between space-x-2 cursor-pointer hover:bg-gray-100 p-2 rounded-lg transition-colors duration-150"
                        >
                         <div class="flex items-center space-x-2">
                             <component
                                :is="expandedTools.has(tool.name) ? ChevronDownIcon : ChevronRightIcon"
                                class="h-4 w-4 text-gray-500 flex-shrink-0"
                              />
                              <div>
                                <div class="font-medium text-gray-900">{{ tool.name }}</div>
                                <div class="text-sm text-gray-500">{{ tool.description }}</div>
                             </div>
                          </div>
                          <!-- Agent name display is less critical now due to agent header -->
                          <!-- <span v-if="agentName !== 'MasterAgent'" ...> -->
                        </div>

                        <!-- Expanded Content -->
                        <div v-if="expandedTools.has(tool.name)" class="mt-3 pl-6">
                          <div class="text-sm text-gray-700 mb-2">Input Schema:</div>
                           <!-- Schema Display - FIX: Use correct key name -->
                           <template v-if="tool.input_schema_openai && Object.keys(tool.input_schema_openai.properties || {}).length > 0">
                               <pre class="text-xs bg-white p-3 rounded-lg overflow-x-auto border border-gray-200">{{ JSON.stringify(tool.input_schema_openai, null, 2) }}</pre>
                           </template>
                           <template v-else>
                                <div class="text-xs text-gray-500 italic">No input schema defined.</div>
                           </template>
                           <!-- End Schema Display -->
                          <!-- Display Tags -->
                           <div v-if="tool.tags && tool.tags.length" class="mt-2">
                                <span class="text-sm text-gray-700 mr-2">Tags:</span>
                                <span v-for="tag in tool.tags" :key="tag" class="inline-block bg-blue-100 text-blue-800 text-xs font-medium mr-2 px-2.5 py-0.5 rounded">
                                    {{ tag }}
                                </span>
                           </div>
                        </div>
                      </div>
                    </div>
                  </div>
                  <!-- ***** END TOOL LOOP ***** -->
                </div>
              </div>
              <!-- ***** END GROUP LOOP ***** -->
          </div>
           <!-- ***** END AGENT LOOP ***** -->
        </template>
      </div>
    </div>
  </div>
</template>

<style scoped>
pre {
  white-space: pre-wrap;
  word-wrap: break-word;
}
</style> 