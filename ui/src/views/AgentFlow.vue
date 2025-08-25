<template>
  <div class="agent-flow-container">
    <div class="header">
      <h1>Agent Flow</h1>
      <div class="controls">
        <button @click="startExecution" :disabled="isRunning" class="btn-primary">
          {{ isRunning ? 'Running...' : 'Start Agent' }}
        </button>
        <button @click="clearExecution" :disabled="isRunning" class="btn-secondary">
          Clear
        </button>
      </div>
    </div>

    <div class="main-content">
      <!-- Execution Graph -->
      <div class="graph-container">
        <div class="graph-canvas" ref="graphCanvas">
          <div 
            v-for="node in nodes" 
            :key="node.id"
            :class="['node', `node-${node.type}`, { 
              'active': node.status === 'running',
              'completed': node.status === 'completed',
              'error': node.status === 'error'
            }]"
            :style="{ left: node.x + 'px', top: node.y + 'px' }"
            @click="selectNode(node)"
          >
            <div class="node-icon">
              <i :class="getNodeIcon(node.type)"></i>
            </div>
            <div class="node-label">{{ node.name }}</div>
            <div v-if="node.status === 'running'" class="node-spinner"></div>
          </div>

          <!-- Connections between nodes -->
          <svg class="connections" :width="canvasWidth" :height="canvasHeight">
            <line 
              v-for="connection in connections"
              :key="`${connection.from}-${connection.to}`"
              :x1="connection.x1" :y1="connection.y1"
              :x2="connection.x2" :y2="connection.y2"
              class="connection-line"
            />
          </svg>
        </div>
      </div>

      <!-- Node Sidebar -->
      <div v-if="selectedNode" class="sidebar">
        <div class="sidebar-header">
          <h3>{{ selectedNode.name }}</h3>
          <button @click="selectedNode = null" class="close-btn">&times;</button>
        </div>

        <div class="sidebar-content">
          <!-- Status Section -->
          <div class="section">
            <h4>Status</h4>
            <div :class="['status-badge', selectedNode.status]">
              {{ selectedNode.status }}
            </div>
          </div>

          <!-- Token Metrics Section -->
          <div v-if="selectedNode.metrics" class="section">
            <h4>Token Metrics</h4>
            <div class="metrics-grid">
              <div class="metric">
                <label>Total Tokens:</label>
                <span>{{ selectedNode.metrics.primary_total_tokens || 'N/A' }}</span>
              </div>
              <div class="metric">
                <label>Input Tokens:</label>
                <span>{{ selectedNode.metrics.primary_input_tokens || 'N/A' }}</span>
              </div>
              <div class="metric">
                <label>Output Tokens:</label>
                <span>{{ selectedNode.metrics.primary_output_tokens || 'N/A' }}</span>
              </div>
              <div class="metric">
                <label>Context Window:</label>
                <span>{{ selectedNode.metrics.primary_context_window_size || 'N/A' }}</span>
              </div>
              <div class="metric">
                <label>Context Usage:</label>
                <span>{{ selectedNode.metrics.primary_context_usage_percentage ? selectedNode.metrics.primary_context_usage_percentage + '%' : 'N/A' }}</span>
              </div>
              <div class="metric">
                <label>Estimated Tokens:</label>
                <span>{{ selectedNode.metrics.prompt_tokens_estimated || 'N/A' }}</span>
              </div>
            </div>
          </div>

          <!-- Advanced Prompt Builder Section -->
          <div v-if="selectedNode.promptBlocks" class="section">
            <h4>Advanced Prompt Builder</h4>
            <div class="prompt-blocks">
              <div 
                v-for="blockId in selectedNode.promptBlocks"
                :key="blockId"
                class="prompt-block"
                @click="loadBlockContent(blockId)"
              >
                <div class="block-header">
                  <span class="block-id">{{ blockId }}</span>
                  <i v-if="loadingBlocks[blockId]" class="loading-spinner"></i>
                </div>
                <div v-if="blockContents[blockId]" class="block-content">
                  <pre>{{ blockContents[blockId] }}</pre>
                </div>
                <div v-else-if="!loadingBlocks[blockId]" class="block-placeholder">
                  Click to load content...
                </div>
                <div v-else class="block-loading">
                  Loading block content...
                </div>
              </div>
            </div>
          </div>

          <!-- Input/Output Section -->
          <div v-if="selectedNode.input || selectedNode.output" class="section">
            <h4>Input/Output</h4>
            <div v-if="selectedNode.input" class="io-section">
              <h5>Input:</h5>
              <pre class="io-content">{{ JSON.stringify(selectedNode.input, null, 2) }}</pre>
            </div>
            <div v-if="selectedNode.output" class="io-section">
              <h5>Output:</h5>
              <pre class="io-content">{{ selectedNode.output }}</pre>
            </div>
          </div>
        </div>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { ref, reactive, onMounted, onUnmounted, computed } from 'vue'

interface AgentNode {
  id: string
  name: string
  type: 'agent' | 'sub_agent' | 'tool'
  status: 'pending' | 'running' | 'completed' | 'error'
  x: number
  y: number
  input?: any
  output?: string
  metrics?: {
    primary_total_tokens?: number
    primary_input_tokens?: number
    primary_output_tokens?: number
    primary_context_window_size?: number
    primary_context_usage_percentage?: number
    prompt_tokens_estimated?: number
  }
  promptBlocks?: string[]
}

interface Connection {
  from: string
  to: string
  x1: number
  y1: number
  x2: number
  y2: number
}

const BASE_URL = import.meta.env.VITE_API_BASE as string

const nodes = ref<AgentNode[]>([])
const connections = ref<Connection[]>([])
const selectedNode = ref<AgentNode | null>(null)
const isRunning = ref(false)
const canvasWidth = ref(800)
const canvasHeight = ref(600)
const graphCanvas = ref<HTMLElement>()

const blockContents = reactive<Record<string, string>>({})
const loadingBlocks = reactive<Record<string, boolean>>({})

const getNodeIcon = (type: string) => {
  switch (type) {
    case 'agent': return 'fas fa-robot'
    case 'sub_agent': return 'fas fa-cogs'
    case 'tool': return 'fas fa-wrench'
    default: return 'fas fa-circle'
  }
}

const selectNode = (node: AgentNode) => {
  selectedNode.value = node
}

const addNode = (id: string, name: string, type: 'agent' | 'sub_agent' | 'tool') => {
  const existingNode = nodes.value.find(n => n.id === id)
  if (existingNode) return existingNode

  const x = 100 + (nodes.value.length % 4) * 150
  const y = 100 + Math.floor(nodes.value.length / 4) * 120
  
  const node: AgentNode = {
    id,
    name,
    type,
    status: 'pending',
    x,
    y
  }
  
  nodes.value.push(node)
  updateConnections()
  return node
}

const updateNode = (id: string, updates: Partial<AgentNode>) => {
  const node = nodes.value.find(n => n.id === id)
  if (node) {
    Object.assign(node, updates)
  }
}

const updateConnections = () => {
  // Simple linear connection for now - can be enhanced for complex flows
  const newConnections: Connection[] = []
  
  for (let i = 0; i < nodes.value.length - 1; i++) {
    const from = nodes.value[i]
    const to = nodes.value[i + 1]
    
    newConnections.push({
      from: from.id,
      to: to.id,
      x1: from.x + 60,
      y1: from.y + 30,
      x2: to.x,
      y2: to.y + 30
    })
  }
  
  connections.value = newConnections
}

const loadBlockContent = async (blockId: string) => {
  if (blockContents[blockId] || loadingBlocks[blockId]) return
  
  loadingBlocks[blockId] = true
  
  try {
    // Get the first available agent ID
    const agentsResponse = await fetch(`${BASE_URL}/agents`)
    const agents = await agentsResponse.json()
    const agentId = agents[0]?.id
    
    if (!agentId) {
      console.error('No agents available')
      return
    }
    
    const response = await fetch(`${BASE_URL}/agent/${agentId}/prompts/blocks/${blockId}`)
    const blockData = await response.json()
    blockContents[blockId] = blockData.content || 'No content available'
  } catch (error) {
    console.error('Failed to load block content:', error)
    blockContents[blockId] = 'Error loading content'
  } finally {
    loadingBlocks[blockId] = false
  }
}

const startExecution = async () => {
  if (isRunning.value) return
  
  isRunning.value = true
  nodes.value = []
  connections.value = []
  
  try {
    // Get available agents
    const agentsResponse = await fetch(`${BASE_URL}/agents`)
    const agents = await agentsResponse.json()
    const masterAgent = agents.find((a: any) => a.name === 'MasterAgent')
    
    if (!masterAgent) {
      throw new Error('MasterAgent not found')
    }
    
    // Send a test message and get SSE stream
    const response = await fetch(`${BASE_URL}/agent/${masterAgent.id}/chat`, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json'
      },
      body: JSON.stringify({
        message: 'Hello, can you help me analyze some data?',
        stream: true
      })
    })
    
    if (!response.ok) {
      throw new Error('Failed to start agent execution')
    }
    
    // Handle SSE response
    const reader = response.body?.getReader()
    const decoder = new TextDecoder()
    
    if (reader) {
      while (true) {
        const { done, value } = await reader.read()
        if (done) break
        
        const chunk = decoder.decode(value)
        const lines = chunk.split('\n')
        
        for (const line of lines) {
          if (line.startsWith('data: ')) {
            try {
              const data = JSON.parse(line.slice(6))
              handleSSEEvent(data)
            } catch (error) {
              console.error('Failed to parse SSE event:', error)
            }
          }
        }
      }
    }
    
    isRunning.value = false
    
  } catch (error) {
    console.error('Failed to start execution:', error)
    isRunning.value = false
  }
}

const handleSSEEvent = (event: any) => {
  console.log('SSE Event:', event)
  
  switch (event.type) {
    case 'start':
      const node = addNode(event.call_id, event.name, event.role || 'agent')
      updateNode(event.call_id, { 
        status: 'running',
        input: event.input 
      })
      break
      
    case 'end':
      updateNode(event.call_id, { 
        status: 'completed',
        output: event.content?.text || 'Completed',
        metrics: {
          primary_total_tokens: event.metadata?.primary_total_tokens,
          primary_input_tokens: event.metadata?.primary_input_tokens,
          primary_output_tokens: event.metadata?.primary_output_tokens,
          primary_context_window_size: event.metadata?.primary_context_window_size,
          primary_context_usage_percentage: event.metadata?.primary_context_usage_percentage,
          prompt_tokens_estimated: event.content?.custom_metrics?.prompt_tokens_estimated
        },
        promptBlocks: event.content?.custom_metrics?.prompt_blocks_used
      })
      break
      
    case 'error':
      updateNode(event.call_id, { 
        status: 'error',
        output: event.content?.error || 'Error occurred'
      })
      break
      
    case 'delta':
      // Handle streaming content updates
      const deltaNode = nodes.value.find(n => n.id === event.call_id)
      if (deltaNode) {
        deltaNode.output = (deltaNode.output || '') + (event.content?.delta || '')
      }
      break
  }
}

const clearExecution = () => {
  nodes.value = []
  connections.value = []
  selectedNode.value = null
  isRunning.value = false
}

onMounted(() => {
  if (graphCanvas.value) {
    canvasWidth.value = graphCanvas.value.clientWidth
    canvasHeight.value = graphCanvas.value.clientHeight
  }
})

onUnmounted(() => {
  // Cleanup any running operations
  isRunning.value = false
})
</script>

<style scoped>
.agent-flow-container {
  height: 100%;
  display: flex;
  flex-direction: column;
  background: #f8f9fa;
}

.header {
  display: flex;
  justify-content: space-between;
  align-items: center;
  padding: 1rem 2rem;
  background: white;
  border-bottom: 1px solid #e9ecef;
  box-shadow: 0 2px 4px rgba(0,0,0,0.1);
}

.header h1 {
  margin: 0;
  color: #2c3e50;
}

.controls {
  display: flex;
  gap: 1rem;
}

.btn-primary, .btn-secondary {
  padding: 0.5rem 1rem;
  border: none;
  border-radius: 0.25rem;
  cursor: pointer;
  font-weight: 500;
  transition: all 0.2s;
}

.btn-primary {
  background: #007bff;
  color: white;
}

.btn-primary:hover:not(:disabled) {
  background: #0056b3;
}

.btn-primary:disabled {
  background: #6c757d;
  cursor: not-allowed;
}

.btn-secondary {
  background: #6c757d;
  color: white;
}

.btn-secondary:hover:not(:disabled) {
  background: #545b62;
}

.main-content {
  flex: 1;
  display: flex;
  overflow: hidden;
}

.graph-container {
  flex: 1;
  position: relative;
  overflow: auto;
}

.graph-canvas {
  position: relative;
  min-width: 100%;
  min-height: 100%;
  padding: 2rem;
}

.connections {
  position: absolute;
  top: 0;
  left: 0;
  pointer-events: none;
  z-index: 1;
}

.connection-line {
  stroke: #6c757d;
  stroke-width: 2;
  fill: none;
}

.node {
  position: absolute;
  width: 120px;
  height: 80px;
  background: white;
  border: 2px solid #e9ecef;
  border-radius: 0.5rem;
  cursor: pointer;
  transition: all 0.2s;
  z-index: 2;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  text-align: center;
  box-shadow: 0 2px 4px rgba(0,0,0,0.1);
}

.node:hover {
  transform: translateY(-2px);
  box-shadow: 0 4px 8px rgba(0,0,0,0.15);
}

.node.active {
  border-color: #007bff;
  background: #e3f2fd;
}

.node.completed {
  border-color: #28a745;
  background: #e8f5e8;
}

.node.error {
  border-color: #dc3545;
  background: #f8e8e8;
}

.node-icon {
  font-size: 1.5rem;
  margin-bottom: 0.5rem;
  color: #6c757d;
}

.node.active .node-icon {
  color: #007bff;
}

.node.completed .node-icon {
  color: #28a745;
}

.node.error .node-icon {
  color: #dc3545;
}

.node-label {
  font-size: 0.875rem;
  font-weight: 500;
  color: #495057;
}

.node-spinner {
  position: absolute;
  top: -5px;
  right: -5px;
  width: 20px;
  height: 20px;
  border: 2px solid #f3f3f3;
  border-top: 2px solid #007bff;
  border-radius: 50%;
  animation: spin 1s linear infinite;
}

@keyframes spin {
  0% { transform: rotate(0deg); }
  100% { transform: rotate(360deg); }
}

.sidebar {
  width: 400px;
  background: white;
  border-left: 1px solid #e9ecef;
  display: flex;
  flex-direction: column;
  max-height: 100%;
}

.sidebar-header {
  display: flex;
  justify-content: space-between;
  align-items: center;
  padding: 1rem;
  border-bottom: 1px solid #e9ecef;
  background: #f8f9fa;
}

.sidebar-header h3 {
  margin: 0;
  color: #2c3e50;
}

.close-btn {
  background: none;
  border: none;
  font-size: 1.5rem;
  cursor: pointer;
  color: #6c757d;
  padding: 0;
  width: 30px;
  height: 30px;
  border-radius: 50%;
  display: flex;
  align-items: center;
  justify-content: center;
}

.close-btn:hover {
  background: #e9ecef;
}

.sidebar-content {
  flex: 1;
  overflow-y: auto;
  padding: 1rem;
}

.section {
  margin-bottom: 2rem;
}

.section h4 {
  margin: 0 0 1rem 0;
  color: #495057;
  font-size: 1rem;
  font-weight: 600;
}

.status-badge {
  display: inline-block;
  padding: 0.25rem 0.75rem;
  border-radius: 1rem;
  font-size: 0.875rem;
  font-weight: 500;
  text-transform: capitalize;
}

.status-badge.pending {
  background: #fff3cd;
  color: #856404;
}

.status-badge.running {
  background: #cce5ff;
  color: #004085;
}

.status-badge.completed {
  background: #d4edda;
  color: #155724;
}

.status-badge.error {
  background: #f8d7da;
  color: #721c24;
}

.metrics-grid {
  display: grid;
  grid-template-columns: 1fr;
  gap: 0.75rem;
}

.metric {
  display: flex;
  justify-content: space-between;
  align-items: center;
  padding: 0.5rem;
  background: #f8f9fa;
  border-radius: 0.25rem;
}

.metric label {
  font-weight: 500;
  color: #495057;
}

.metric span {
  font-family: monospace;
  color: #007bff;
}

.prompt-blocks {
  display: flex;
  flex-direction: column;
  gap: 1rem;
}

.prompt-block {
  border: 1px solid #e9ecef;
  border-radius: 0.25rem;
  cursor: pointer;
  transition: border-color 0.2s;
}

.prompt-block:hover {
  border-color: #007bff;
}

.block-header {
  display: flex;
  justify-content: space-between;
  align-items: center;
  padding: 0.75rem;
  background: #f8f9fa;
  border-bottom: 1px solid #e9ecef;
}

.block-id {
  font-weight: 500;
  color: #495057;
}

.loading-spinner {
  animation: spin 1s linear infinite;
}

.block-content, .block-placeholder, .block-loading {
  padding: 0.75rem;
}

.block-content pre {
  margin: 0;
  font-size: 0.875rem;
  white-space: pre-wrap;
  color: #495057;
}

.block-placeholder {
  color: #6c757d;
  font-style: italic;
}

.block-loading {
  color: #007bff;
}

.io-section {
  margin-bottom: 1rem;
}

.io-section h5 {
  margin: 0 0 0.5rem 0;
  color: #495057;
}

.io-content {
  background: #f8f9fa;
  padding: 0.75rem;
  border-radius: 0.25rem;
  font-size: 0.875rem;
  white-space: pre-wrap;
  max-height: 200px;
  overflow-y: auto;
}
</style>
