import { createRouter, createWebHistory } from 'vue-router'
import ChatInterface from './components/ChatInterface.vue'
import Tools from './pages/Tools.vue'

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
    }
  ]
})

export default router 