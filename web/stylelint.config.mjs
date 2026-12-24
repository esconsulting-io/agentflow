// Stylelint: Acorn product-design rules for app CSS (src/**/*.css and .vue <style> blocks).
// Only design rules are enabled; formatting presets are out of scope for the design gate.
import recommended from '@es-agentflow/acorn-ui-lint/stylelint/recommended';

const cite = id => ` [${id}]`;

export default {
  ...recommended,
  ignoreFiles: ['dist/**', 'node_modules/**', 'prototypes/**', 'public/**', ],
  overrides: [
    { files: ['**/*.vue'], customSyntax: 'postcss-html' },
  ],
  reportNeedlessDisables: true,
  rules: {
    ...recommended.rules,
    'property-disallowed-list': [
      [
        'color', 'opacity', 'filter', 'backdrop-filter', 'mix-blend-mode', 'box-shadow', 'text-shadow',
        '/^background/', '/^border-(?!collapse$|spacing$)/', '/^outline/', '/^font/',
        'letter-spacing', 'line-height', 'text-transform', '/^text-decoration/', 'accent-color', 'caret-color',
        'appearance', '/^scrollbar-color$/', 'fill', 'stroke',
      ],
      {
        message: (property) =>
          `"${property}" is presentation, and app CSS is limited to geometry (region widths, scrolling, wrapping, responsive visibility, arrangement). ` +
          `Remove it and use the Acorn component's variant/size or a semantic token owned by Acorn; if no variant fits, raise a design-system request.` +
          cite('visual-design/app-css-layout-only'),
      },
    ],
    'declaration-property-value-allowed-list': [
      {
        border: ['0', 'none'],
      },
      {
        message: (property, value) =>
          `border: ${value} draws a border, which is presentation; app CSS may only reset a native box with border: 0. Use the Acorn component that owns the surface (Panel, Table, ContentSection) or its separator.` +
          cite('visual-design/app-css-layout-only'),
      },
    ],
    'selector-pseudo-class-disallowed-list': [
      // :focus-within stays allowed: it reveals skip links/regions (accessibility positioning).
      ['hover', 'focus', 'focus-visible', 'active', 'checked'],
      {
        message: (pseudo) =>
          `App CSS styles the ${pseudo} state. Acorn owns hover, focus outlines and selected states for its components, so app overrides drift from the shared treatment. ` +
          `Delete the rule; if the state is missing, the component (not the app) needs the fix.` +
          cite('visual-design/no-app-interaction-states'),
      },
    ],
    'selector-disallowed-list': [
      // data-acorn-* hooks are NOT listed: geometry on them (dialog width, active tab panel as a
      // flex column) is supported; presentation on them is caught by property-disallowed-list.
      [/(^|[\s>+~(])(button|input|select|textarea)(?![\w-])/, /::part\(/, /\[aria-(selected|current|pressed|checked)/],
      {
        splitList: true,
        message: (selector) =>
          `"${selector}" targets a native control, a shadow part or ARIA state. Acorn owns control sizing and state styling. ` +
          `Size the surrounding region (a wrapper class or the acorn-* host element) instead, and leave the control's own box to Acorn.` +
          cite('visual-design/no-component-internal-overrides'),
      },
    ],
  },
};
