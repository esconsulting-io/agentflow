import axios from 'axios'
import type { AgentRequest, AgentResponse, Tool } from '@/types/api/request-response'

const api = axios.create({
  baseURL: '/api',
  headers: {
    'Content-Type': 'application/json',
  },
})

export async function getTools(): Promise<Tool[]> {
  const response = await api.get<Tool[]>('/tools')
  return response.data
}

export async function sendMessage(request: AgentRequest): Promise<AgentResponse> {
  try {
    const response = await api.post<AgentResponse>('/chat', request)
    return response.data
  } catch (error) {
    if (axios.isAxiosError(error)) {
      throw new Error(error.response?.data?.detail || 'Failed to send message')
    }
    throw error
  }
} 