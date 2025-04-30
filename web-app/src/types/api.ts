export interface Tool {
  name: string
  description: string
  inputSchema: Record<string, any>
}

export interface ToolResponse {
  name: string
  call_id: string
  result: any
  error?: string
  error_type?: string
}

export interface ToolCall {
  id: string
  function: {
    name: string
    arguments: string
  }
}

export interface AgentResponse {
  content: string
  tool_results?: ToolResponse[]
  error?: string
  error_type?: string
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
  type: 'content' | 'tool_start' | 'tool_end' | 'error' | 'stream_end'
  content?: string
  tool?: string
  tool_call_id?: string
  result?: any
  role?: 'assistant' | 'tool'
  name?: string
  tool_calls?: ToolCall[]
  error?: {
    message: string
  }
} 