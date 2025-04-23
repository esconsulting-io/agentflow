export interface ToolResult {
  tool: string
  result: any
}

export interface HistoryMessage {
  role: 'user' | 'assistant' | 'system'
  content: string
  tool_results?: ToolResult[]
  tool_calls?: any[]
  tool_call_id?: string
} 