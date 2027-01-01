import recommended from '@es-agentflow/acorn-ui-lint/stylelint/recommended';

export default {
  ...recommended,
  overrides: [{ files: ['**/*.vue'], customSyntax: 'postcss-html' }],
  reportNeedlessDisables: true,
};
