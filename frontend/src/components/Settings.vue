<template>
  <div class="settings-container">
    <h1>Settings</h1>
    <div class="settings-content">
      <router-link to="/" class="back-button">Back to Chat</router-link>
      <!-- Add settings content here -->
    </div>
  </div>
</template>

<script setup lang="ts">
// Settings component logic here
</script>

<style scoped>
.settings-container {
  padding: 20px;
}

.back-button {
  display: inline-block;
  padding: 8px 16px;
  background-color: #4CAF50;
  color: white;
  text-decoration: none;
  border-radius: 4px;
  margin-bottom: 20px;
}

.back-button:hover {
  background-color: #45a049;
}

.settings-content {
  max-width: 800px;
  margin: 0 auto;
}
</style> 