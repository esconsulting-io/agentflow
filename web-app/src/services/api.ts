import axios from 'axios'
import type { AgentRequest, AgentResponse, Tool } from '@/types/api/request-response'
import type { 
  KnowledgeBaseMetadata, 
  KnowledgeBaseDetailResponse,
  FileMetadata,
  KnowledgeBaseSearchRequest,
  KnowledgeBaseSearchResponse,
  CreateKnowledgeBaseRequest,
  UpdateKnowledgeBaseRequest,
  ContentBrowseRequest,
  ContentBrowseResponse
} from '@/types/knowledgeBases'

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

// Knowledge Base API Functions
export async function getKnowledgeBases(): Promise<KnowledgeBaseMetadata[]> {
  const response = await api.get<KnowledgeBaseMetadata[]>('/knowledge-bases')
  return response.data
}

export async function getKnowledgeBase(id: string): Promise<KnowledgeBaseDetailResponse | null> {
  try {
    const response = await api.get<KnowledgeBaseDetailResponse>(`/knowledge-bases/${id}`)
    return response.data
  } catch (error) {
    if (axios.isAxiosError(error) && error.response?.status === 404) {
      return null
    }
    throw error
  }
}

export async function createKnowledgeBase(request: CreateKnowledgeBaseRequest): Promise<KnowledgeBaseMetadata> {
  const formData = new FormData()
  
  // Add form fields
  formData.append('name', request.name)
  formData.append('description', request.description || '')
  // Note: CreateKnowledgeBaseRequest doesn't have tags in the current interface
  formData.append('group', request.group || 'Knowledge Bases')
  formData.append('search_type', request.search_type || 'semantic')
  formData.append('top_k', (request.top_k || 5).toString())
  formData.append('similarity_threshold', (request.similarity_threshold || 0.7).toString())
  
  // Add files
  request.files.forEach(file => {
    formData.append('files', file)
  })
  
  const response = await api.post<KnowledgeBaseMetadata>('/knowledge-bases', formData, {
    headers: {
      'Content-Type': 'multipart/form-data',
    },
  })
  
  return response.data
}

export async function updateKnowledgeBase(id: string, request: UpdateKnowledgeBaseRequest): Promise<KnowledgeBaseMetadata> {
  const response = await api.put<KnowledgeBaseMetadata>(`/knowledge-bases/${id}`, request)
  return response.data
}

export async function deleteKnowledgeBase(id: string): Promise<void> {
  await api.delete(`/knowledge-bases/${id}`)
}

export async function refreshKnowledgeBase(id: string): Promise<void> {
  await api.post(`/knowledge-bases/${id}/refresh`)
}

export async function getKnowledgeBaseFiles(id: string): Promise<FileMetadata[]> {
  const response = await api.get<FileMetadata[]>(`/knowledge-bases/${id}/files`)
  return response.data
}

export async function getKnowledgeBaseContent(id: string, request: ContentBrowseRequest): Promise<ContentBrowseResponse> {
  const params = new URLSearchParams()
  if (request.page) params.append('page', request.page.toString())
  if (request.page_size) params.append('page_size', request.page_size.toString())
  if (request.search) params.append('search', request.search)
  if (request.source_file) params.append('source_file', request.source_file)
  
  const response = await api.get<ContentBrowseResponse>(`/knowledge-bases/${id}/content?${params}`)
  return response.data
}

export async function searchKnowledgeBase(id: string, request: KnowledgeBaseSearchRequest): Promise<KnowledgeBaseSearchResponse> {
  const response = await api.post<KnowledgeBaseSearchResponse>(`/knowledge-bases/${id}/search`, request)
  return response.data
} 