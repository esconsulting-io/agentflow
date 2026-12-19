<script setup lang="ts">
import {computed} from 'vue';
import {AcornCodeViewer,AcornContentSection,AcornStack} from '@esconsulting-io/acorn-ui-vue';
import type { Integration } from "../../lib/responses/integrations.ts";
import {AcornHeading,AcornText} from '../AcornTypography';
import {integrationExample} from '../../lib/integration-testing';
const props=defineProps<{record:Integration}>();
const code=computed(()=>integrationExample(props.record));
</script>
<template>
 <AcornContentSection v-if="record.kind==='custom_api'" role="region" aria-label="Tool example"><AcornHeading slot="heading" size="sm"><h3>Tool example</h3></AcornHeading><AcornStack><AcornText size="sm"><p>Replace /endpoint with your API path. The tool uses the integration’s saved credentials.</p></AcornText><AcornCodeViewer :content="code" language="javascript" label="Integration example JavaScript" wrap/></AcornStack></AcornContentSection>
</template>
