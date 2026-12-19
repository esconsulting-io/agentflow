<script setup lang="ts">
import { AcornText } from "../AcornTypography";

defineProps<{ message: string; loading: boolean }>();
</script>

<template>
  <AcornText role="status" class="sr-only"><p>{{ loading ? message : '' }}</p></AcornText>
</template>
