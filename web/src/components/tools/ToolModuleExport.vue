<script setup lang="ts">
import { computed, shallowRef, watch } from 'vue';
import { AcornBadge, AcornConfigurationForm, AcornInformationList, AcornStack } from '@esconsulting-io/acorn-ui-vue';
import type { ConfigurationChangeDetail, ConfigurationFormConfiguration } from '@esconsulting-io/acorn-ui-vue';
import { AcornHeading, AcornText } from '../AcornTypography';
import type { ToolModulePreview } from '../../lib/tool-module-import';
import { toolParameters } from '../../lib/tool-execution';
const props = defineProps<{ tool: ToolModulePreview['tools'][number]; nameValue: string; busy: boolean }>();
const emit = defineEmits<{ name: [value: string] }>();
const name = shallowRef<ConfigurationFormConfiguration>({ fields: [], values: {}, defaults: {} });
const facts = shallowRef<ConfigurationFormConfiguration>({ fields: [], values: {}, defaults: {} });
watch(() => props.tool, tool => {
  name.value = { fields: [{ key: 'name', kind: 'text', label: 'Tool name', maxLength: 128 }], values: { name: props.nameValue }, defaults: { name: tool.name } };
  facts.value = { fields: [{ key: 'slug', kind: 'text', label: 'Exported function' }, { key: 'description', kind: 'multiline', label: 'Description' }], values: { slug: tool.export_name, description: tool.description }, defaults: { slug: tool.export_name, description: tool.description } };
}, { immediate: true });
const parameters = computed(() => toolParameters(props.tool.args_schema));
function change(event: ConfigurationChangeDetail) { if (!props.busy) emit('name', String(event.values.name)); }
</script>
<template>
  <AcornStack>
    <AcornConfigurationForm :configuration="facts" mode="display" />
    <AcornConfigurationForm :configuration="name" mode="edit" @configuration-change="change" />
    <section><AcornStack><AcornHeading size="sm"><h4>Arguments</h4></AcornHeading>
      <AcornInformationList v-if="parameters.length"><dl><div v-for="parameter in parameters" :key="parameter.name"><dt>{{ parameter.name }}</dt><dd><AcornBadge size="sm">{{ parameter.type }}</AcornBadge> {{ parameter.required ? 'Required' : 'Optional' }}<AcornText v-if="parameter.description" size="sm"><p>{{ parameter.description }}</p></AcornText></dd></div></dl></AcornInformationList>
      <AcornText v-else size="sm"><p>No arguments.</p></AcornText>
    </AcornStack></section>
    <section v-if="tool.integration_dependencies.length"><AcornStack><AcornHeading size="sm"><h4>Integrations</h4></AcornHeading><div><AcornBadge v-for="dependency in tool.integration_dependencies" :key="dependency.integration_id" size="sm">Needs {{ dependency.integration_id }}</AcornBadge></div></AcornStack></section>
  </AcornStack>
</template>
