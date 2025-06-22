import { createRouter, createWebHistory } from 'vue-router'
import ChatInterface from './components/chat/ChatInterface.vue'
import Tools from './pages/Tools.vue'
import KnowledgeBases from './pages/KnowledgeBases.vue'
import KnowledgeBaseDetail from './pages/KnowledgeBaseDetail.vue'
import Settings from './components/Settings.vue'

const router = createRouter({
  history: createWebHistory(),
  routes: [
    {
      path: '/',
      component: ChatInterface
    },
    {
      path: '/tools',
      component: Tools
    },
    {
      path: '/knowledge-bases',
      component: KnowledgeBases
    },
    {
      path: '/knowledge-bases/:id',
      component: KnowledgeBaseDetail
    },
    {
      path: '/settings',
      component: Settings
    }
  ]
})

export default router 