// Stylelint: Acorn product-design rules for app CSS (src/**/*.css and .vue <style> blocks).
// Only design rules are enabled; formatting presets are out of scope for the design gate.
// Shared recommended rules come from the pinned package. App policies cite the local rule manifest.
import recommended from '@esconsulting-io/acorn-ui-lint/stylelint/recommended';

const SKILL = '.agents/skills/acorn-ui-product-design-extension/SKILL.md';
const PALETTE = 'agentflow-ui-neutral/context/product-design/visual-design.md#use-only-the-approved-palette';
const cite = (id, source = `${SKILL}#native-acorn-styling`) => ` [${id} · ${source}]`;

export default {
  ...recommended,
  ignoreFiles: ['dist/**', 'node_modules/**', 'prototypes/**', 'public/**', ],
  overrides: [
    { files: ['**/*.vue'], customSyntax: 'postcss-html' },
    {
      files: ['src/components/chat/sent-attachments.css'],
      rules: {
        'property-disallowed-list': null,
        'declaration-property-value-allowed-list': null,
        'selector-disallowed-list': null,
        'selector-pseudo-class-disallowed-list': null,
        'color-no-hex': null,
        'function-disallowed-list': null,
        'acorn/no-raw-color': null,
        'acorn/no-component-internal-selectors': null,
      },
    },
  ],
  reportNeedlessDisables: true,
  rules: {
    ...recommended.rules,
    // standalone/app-css-geometry-only — presentation properties belong to Acorn components.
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
          cite('standalone/app-css-geometry-only'),
      },
    ],
    // standalone/app-css-geometry-only — the `border` shorthand may only RESET a native box
    // (fieldset, .sr-only); drawing a border is presentation.
    'declaration-property-value-allowed-list': [
      {
        border: ['0', 'none'],
        // One or two values (row and column gap), each a scale token or 0. Fallbacks are known-tokens' concern.
        '/^(gap|row-gap|column-gap)$/': [/^calc\(var\(--acorn-space-(?:xs|sm|md|lg|xl)\) \* 2\)$/, /^(?:0|var\(--acorn-space-[a-z0-9-]+(?:\s*,[^)]*)?\))(?:\s+(?:0|var\(--acorn-space-[a-z0-9-]+(?:\s*,[^)]*)?\)))?$/],
      },
      {
        message: (property, value) =>
          property === 'border'
            ? `border: ${value} draws a border, which is presentation; app CSS may only reset a native box with border: 0. Use the Acorn component that owns the surface (Panel, Table, ContentSection) or its separator.` +
              cite('standalone/app-css-geometry-only')
            : `${property}: ${value} is not on the shared spacing scale. Use var(--acorn-space-xs|sm|md|lg|xl|2xl) for composition gaps; Box and Stack already provide their native gaps.` +
              cite('standalone/spacing-scale-only'),
      },
    ],
    // standalone/no-app-interaction-states — hover/focus/selected treatment is owned by Acorn.
    'selector-pseudo-class-disallowed-list': [
      // :focus-within stays allowed: it reveals skip links/regions (accessibility positioning).
      ['hover', 'focus', 'focus-visible', 'active', 'checked'],
      {
        message: (pseudo) =>
          `App CSS styles the ${pseudo} state. Acorn owns hover, focus outlines and selected states for its components, so app overrides drift from the shared treatment. ` +
          `Delete the rule; if the state is missing, the component (not the app) needs the fix.` +
          cite('standalone/no-app-interaction-states'),
      },
    ],
    // standalone/no-control-restyling — selectors that reach into Acorn-enhanced controls/internals.
    'selector-disallowed-list': [
      // data-acorn-* hooks are NOT listed: geometry on them (dialog width, active tab panel as a
      // flex column) is supported; presentation on them is caught by property-disallowed-list.
      [/(^|[\s>+~(])(button|input|select|textarea)(?![\w-])/, /::part\(/, /\[aria-(selected|current|pressed|checked)/],
      {
        splitList: true,
        message: (selector) =>
          `"${selector}" targets a native control, a shadow part or ARIA state. Acorn owns control sizing and state styling. ` +
          `Size the surrounding region (a wrapper class or the acorn-* host element) instead, and leave the control's own box to Acorn.` +
          cite('standalone/no-control-restyling'),
      },
    ],
    // standalone/approved-palette-only — no raw colors; palette only via Acorn semantic tokens.
    'color-no-hex': [true, {
      message: (hex) => `Raw color ${hex} bypasses the approved palette. Remove it; color comes from Acorn component variants and semantic tokens, never a local shade.` + cite('standalone/approved-palette-only', PALETTE),
    }],
    'color-named': ['never', {
      message: (name) => `Named color "${name}" bypasses the approved palette. Remove it; color comes from Acorn component variants and semantic tokens.` + cite('standalone/approved-palette-only', PALETTE),
    }],
    'function-disallowed-list': [
      ['rgb', 'rgba', 'hsl', 'hsla', 'hwb', 'lab', 'lch', 'oklab', 'oklch', 'color', 'color-mix'],
      {
        message: (fn) => `${fn}() builds a local color or blend, which the approved-palette policy forbids for one-off adjustments. Use an existing semantic token through the component that owns the surface.` + cite('standalone/approved-palette-only', PALETTE),
      },
    ],
    // standalone/spacing-scale-only is the gap entry of declaration-property-value-allowed-list above.
    // visual-design/only-published-acorn-tokens (shared) — only tokens the pinned Acorn packages define; no raw fallback.
    'acorn/known-tokens': true,
  },
};
