import { createApp } from 'vue'
import { createPinia } from 'pinia'
import App from './App.vue'
import router from './router'
import './assets/design-tokens.css'
import './assets/main.css'
import './assets/timeline.css'
import 'highlight.js/styles/github.css'

const app = createApp(App)
app.use(createPinia())
app.use(router)
app.mount('#app') 