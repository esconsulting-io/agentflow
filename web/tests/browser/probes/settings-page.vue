<script setup lang="ts">
import { ref } from 'vue';
import SettingsPage from '../../../src/components/settings/SettingsPage.vue';

const mode = ref('controlled');
const activeTab = ref<string | null>('general');
const tabs = [{ id: 'general', label: 'General' }, { id: 'instructions', label: 'Instructions' }];
function changeTab(value: string | null) {
  if (mode.value !== 'reject') activeTab.value = value;
}
</script>

<template>
  <fieldset>
    <legend>Tab ownership</legend>
    <label v-for="option in ['controlled', 'uncontrolled', 'reject']" :key="option">
      <input v-model="mode" type="radio" name="ownership" :value="option">{{ option }}
    </label>
  </fieldset>
  <form @submit.prevent>
    <SettingsPage title="Agent settings" :heading-level="1" :tabs="tabs"
      :active-tab="mode === 'uncontrolled' ? undefined : activeTab" @update:active-tab="changeTab">
      <template #general><label>Agent name <input name="name" value="Scheduling agent"></label></template>
      <template #instructions><label>Required instructions <input name="instructions" required></label></template>
    </SettingsPage>
    <button type="submit">Validate settings</button>
  </form>
</template>
