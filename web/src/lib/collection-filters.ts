import type { FilterField, FilterOption, FilterSetChangeDetail, FilterSetElement, FilterSetValue } from '@esconsulting-io/acorn-ui-vue';

export const emptyFilters: FilterSetValue = { join: 'and', items: [] };

export function choiceFilter(id: string, label: string, options: readonly FilterOption[], settings: { search?: 'none' | 'local'; multiple?: boolean; searchLabel?: string; icon?: FilterField['icon']; selectionSummary?: string } = {}): FilterField {
  const { search = 'none', multiple = false, ...field } = settings;
  return { id, label, ...field, operators: [{ id: 'is', label: multiple ? 'is any of' : 'is', editor: multiple ? 'multi-select' : 'single-select', options, search }] };
}

export function filterChoices(value: FilterSetValue, fieldId: string): readonly string[] {
  const condition = value.items.find(item => item.kind === 'condition' && item.fieldId === fieldId);
  return condition?.kind === 'condition' && Array.isArray(condition.input) ? condition.input : [];
}

export function choicesValue(fieldId: string, choices: readonly string[]): FilterSetValue {
  return choices.length ? { join: 'and', items: [{ kind: 'condition', id: fieldId, fieldId, operatorId: 'is', input: choices }] } : emptyFilters;
}

export function acceptFilters(event: CustomEvent<FilterSetChangeDetail>): FilterSetValue | null {
  if (!event.detail.validation.valid) {
    event.preventDefault();
    return null;
  }
  (event.currentTarget as FilterSetElement).value = event.detail.value;
  return event.detail.value;
}

export const availabilityFilter = choiceFilter('availability', 'Availability', [
  { id: 'available', label: 'Available' }, { id: 'unavailable', label: 'Unavailable' },
], { multiple: true });

export function matchesAvailability(available: boolean, choices: readonly string[]): boolean {
  return !choices.length || choices.includes(available ? 'available' : 'unavailable');
}
