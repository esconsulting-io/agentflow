import type { ConfigurationFormConfiguration } from '@es-agentflow/acorn-ui-vue';

export const requiredLabel = (label: string, required = true) => required ? `${label} (required)` : label;

export function withRequiredLabels(configuration: ConfigurationFormConfiguration, required: readonly string[] = []): ConfigurationFormConfiguration {
  return {
    ...configuration,
    fields: configuration.fields.map(field => field.kind !== 'boolean' && (('required' in field && field.required === true) || required.includes(field.key))
      ? { ...field, label: requiredLabel(field.label) }
      : field),
  };
}
