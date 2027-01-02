import vue from '@vitejs/plugin-vue';

const dom = 'integration/tests/{chat-query-artifact,chat-spreadsheet-artifact,conversation-header,chat-sparkline,chat-document-reader,chat-quiz,vue-artifact-renderers,chat-timeline}.test.ts';
export default {
  plugins: [vue()],
  test: {
    projects: [
      { extends: true, test: { name: 'browser-dom', include: [dom], environment: 'jsdom' } },
      { extends: true, test: { name: 'runtime', include: ['integration/tests/**/*.test.{ts,tsx}'], exclude: [dom] } },
    ],
  },
};
