export interface ToolResult {
  tool: string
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
} 