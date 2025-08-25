import { createRouter, createWebHistory } from 'vue-router';
import KbPreview from '@/views/KbPreview.vue';
import KbExplore from '@/views/KbExplore.vue';
import AgentFlow from '@/views/AgentFlow.vue';

const router = createRouter({
  history: createWebHistory(),
  routes: [
    { path: '/', redirect: '/agent-flow' },
    { path: '/agent-flow', component: AgentFlow },
    { path: '/preview', component: KbPreview },
    { path: '/explore', component: KbExplore },
  ],
});

export default router;
