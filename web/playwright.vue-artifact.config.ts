import { defineConfig } from '@playwright/test';
import base from './playwright.local.config';

export default defineConfig({ ...base, testMatch: '**/vue-artifact.spec.ts', outputDir: 'test-results-vue-artifact', preserveOutput: 'always' });
