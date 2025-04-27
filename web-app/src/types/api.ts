export interface ToolResult {
  tool: string
  tool_call_id: string
  result: any
}

export interface Tool {
  name: string
  description: string
  inputSchema: Record<string, any>
}

export interface AgentResponse {
  response: string
  tool_results?: ToolResult[]
}

export interface AgentRequest {
  message: string
  enabled_tools?: string[]
  history?: Array<{
    role: 'user' | 'assistant'
    content: string
  }>
  stream?: boolean
}

export interface StreamChunk {
  type: 'content' | 'tool_start' | 'tool_end'
  content?: string
  tool?: string
  tool_call_id?: string
  result?: any
} 