import type { ModelPickerOption } from '@esconsulting-io/acorn-ui-elements';

export { formatModelName, withModelLabels } from '@esconsulting-io/acorn-ui-elements';

export type ModelChoice = Omit<ModelPickerOption, 'model' | 'optionLabel'> & { model?: string };
