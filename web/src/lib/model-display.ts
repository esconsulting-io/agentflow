import type { ModelPickerOption } from '@es-agentflow/acorn-ui-elements';

import { modelProviderStyle } from './model-chart-colors.ts';

export { formatModelName, withModelLabels } from '@es-agentflow/acorn-ui-elements';

export type ModelChoice = Omit<ModelPickerOption, 'model' | 'optionLabel'> & { model?: string };

export function withSavedModel(value: string | null | undefined, choices: ModelChoice[]): ModelChoice[] {
  return value && !choices.some(choice => choice.value === value)
    ? [{ value, model: value, label: value, disabled: true, disabledReason: 'Unavailable' }, ...choices]
    : choices;
}

export function modelOptionLabel({name, provider}: {name: string; provider: string}) {
  const suffix = ' (' + modelProviderStyle({provider}).label + ')';
  return name.toLowerCase().endsWith(suffix.toLowerCase()) ? name : name + suffix;
}
