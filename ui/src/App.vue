<script setup lang="ts">
</script>

<template>
  <div class="app">
    <nav class="nav-header">
      <div class="nav-brand">
        <h2>AgentFlow</h2>
      </div>
      <div class="nav-links">
        <router-link to="/agent-flow" class="nav-link">Agent Flow</router-link>
        <router-link to="/preview" class="nav-link">Preview KB</router-link>
        <router-link to="/explore" class="nav-link">Explore KB</router-link>
      </div>
    </nav>
    <main class="main-content">
      <router-view />
    </main>
  </div>
</template>

<style scoped>
.app {
  display: flex;
  flex-direction: column;
  height: 100vh;
}

.nav-header {
  display: flex;
  justify-content: space-between;
  align-items: center;
  padding: 0 2rem;
  background: white;
  border-bottom: 1px solid #e9ecef;
  box-shadow: 0 2px 4px rgba(0,0,0,0.1);
  height: 60px;
}

.nav-brand h2 {
  margin: 0;
  color: #2c3e50;
  font-weight: 600;
}

.nav-links {
  display: flex;
  gap: 2rem;
}

.nav-link {
  text-decoration: none;
  color: #6c757d;
  font-weight: 500;
  padding: 0.5rem 1rem;
  border-radius: 0.25rem;
  transition: all 0.2s;
}

.nav-link:hover {
  color: #007bff;
  background: #f8f9fa;
}

.nav-link.router-link-active {
  color: #007bff;
  background: #e3f2fd;
}

.main-content {
  flex: 1;
  overflow: hidden;
}
</style>
