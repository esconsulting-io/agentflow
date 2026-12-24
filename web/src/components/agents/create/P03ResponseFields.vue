<script setup lang="ts">
// P03 · The response-format field builder: one object's fields, recursive for nested objects and
// lists of objects. Owner: P03.
// `fields` is the editor's own local state (see lib/agents/response-format.ts) and is changed in
// place; nothing here touches the Config draft. Each change is reported with `edited`.
// A field is one Disclosure: closed it is a one-line row (position, name, type, required) so a long
// schema can be scanned; open it shows the field's controls. `collapsed` is the editor's set of
// closed field ids, and `problems` is what the last Apply found, shown on the control it is about.
import { nextTick } from "vue";
import { AcornBadge, AcornBox, AcornButton, AcornCheckbox, AcornDisclosure, AcornFormField, AcornInput, AcornList, AcornListItem, AcornSelect, AcornStack } from "@es-agentflow/acorn-ui-vue";
import type { SelectChangeRequestDetail, SelectElement } from "@es-agentflow/acorn-ui-vue";
import { AcornText } from "../../AcornTypography";
import AppIcon from "../../AppIcon.vue";
import { fieldTypes, hasChildren, hasChoices, itemTypes, newAllowedValue, newSchemaField } from "../../../lib/agents/response-format";
import type { FieldProblem, FieldType, ItemType, SchemaField } from "../../../lib/agents/response-format";

const props = withDefaults(defineProps<{ fields: SchemaField[]; collapsed: Set<string>; problems: readonly FieldProblem[]; /** Path of the object these fields belong to: "" at the top, "2" inside field 2. */ parent?: string }>(), { parent: "" });
const emit = defineEmits<{ edited: [] }>();
const path = (index: number) => `${props.parent ? `${props.parent}.` : ""}${index + 1}`;
const text = (event: Event) => (event.target as HTMLInputElement).value;
const edited = () => emit("edited");
/** Focus moves to what was just added, so typing continues there. */
const focus = (id: string) => void nextTick(() => document.getElementById(id)?.focus());
const typeLabel = (field: SchemaField) => {
  const label = fieldTypes.find(type => type.value === field.type)!.label;
  return field.type === "array" ? `${label} of ${itemTypes.find(type => type.value === field.itemType)!.label.toLowerCase()}` : label;
};
/** The closed row: what this field is, without opening it. */
const rowSummary = (field: SchemaField) => `${typeLabel(field)} · ${field.required ? "Required" : "Optional"}`;
const problem = (field: SchemaField, part: FieldProblem["part"], valueId?: string) => props.problems.find(item => item.fieldId === field.id && item.part === part && item.valueId === valueId)?.message ?? "";
/** Problems inside a closed field, counted on its row so they are not hidden. */
const hiddenProblems = (field: SchemaField) => props.collapsed.has(field.id) ? props.problems.filter(item => item.fieldId === field.id || item.ancestors.includes(field.id)).length : 0;

/** Names the field, so a nested field's Remove is not mistaken for its parent's: "Remove details". */
const removeText = (field: SchemaField, index: number) => `Remove ${field.name.trim() || `field ${path(index)}`}`;
/** The same text, then the position when the text does not already say it. */
const removeLabel = (field: SchemaField, index: number) => field.name.trim() ? `${removeText(field, index)}, field ${path(index)}` : removeText(field, index);

function add() { const field = newSchemaField();props.fields.push(field);edited();focus(`p03-name-${field.id}`); }
function remove(index: number) { props.fields.splice(index, 1);edited(); }
function toggled(event: Event, field: SchemaField) {
  const target = event.target as HTMLElement & { open?: boolean };
  // Nested fields are Disclosures too; only this field's own toggle counts.
  if (target !== event.currentTarget) return;
  if (target.open) props.collapsed.delete(field.id);else props.collapsed.add(field.id);
}
function choose<T extends string>(event: CustomEvent<SelectChangeRequestDetail>, accept: (value: T) => void) {
  const value = event.detail.value;
  if (!value) return;
  (event.currentTarget as SelectElement).value = value;accept(value as T);edited();
}
function addValue(field: SchemaField) { const entry = newAllowedValue();field.allowedValues.push(entry);edited();focus(`p03-value-${entry.id}`); }
function removeValue(field: SchemaField, index: number) { field.allowedValues.splice(index, 1);edited(); }
</script>

<template>
  <AcornStack>
    <!-- Adding comes before the list, so it stays in reach however many fields there are. -->
    <div><AcornButton variant="secondary" size="sm"><button type="button" :aria-label="parent ? `Add nested field to field ${parent}` : undefined" @click="add"><AppIcon name="action.add" data-acorn-button-icon="start" />{{ parent ? 'Add nested field' : 'Add field' }}</button></AcornButton></div>
    <AcornText v-if="!fields.length" size="sm" tone="secondary"><p>{{ parent ? 'Add the fields of this object.' : 'Add the fields the agent should return.' }}</p></AcornText>
    <AcornDisclosure v-for="(field, index) in fields" :key="field.id" :label="`${path(index)}. ${field.name.trim() || 'Unnamed field'}`" size="sm" summary-width="full" content-gap="--acorn-space-md" :open="!collapsed.has(field.id)" @disclosure-toggle="toggled($event, field)">
      <AcornStack slot="trailing" direction="inline" align="start">
        <AcornText size="sm" tone="secondary"><span>{{ rowSummary(field) }}</span></AcornText>
        <AcornBadge v-if="hiddenProblems(field)" tone="danger" size="xs">{{ hiddenProblems(field) === 1 ? '1 problem' : `${hiddenProblems(field)} problems` }}</AcornBadge>
      </AcornStack>
      <AcornStack>
        <div role="group" :aria-label="`Field ${path(index)}`">
          <AcornStack>
            <AcornInput><AcornFormField label="Name (required)" :error-message="problem(field, 'name')">
              <input :id="`p03-name-${field.id}`" type="text" autocomplete="off" spellcheck="false" aria-required="true" :aria-invalid="problem(field, 'name') ? 'true' : undefined" :value="field.name" @input="field.name = text($event);edited()">
            </AcornFormField></AcornInput>
            <AcornFormField label="Type" :error-message="problem(field, 'type')">
              <AcornSelect :value="field.type" controlled @select-change-request="choose<FieldType>($event, value => { field.type = value; })">
                <select :id="`p03-type-${field.id}`" data-acorn-select-control :aria-invalid="problem(field, 'type') ? 'true' : undefined">
                  <option v-for="type in fieldTypes" :key="type.value" :value="type.value">{{ type.label }}</option>
                </select>
              </AcornSelect>
            </AcornFormField>
            <AcornFormField v-if="field.type === 'array'" label="List item type">
              <AcornSelect :value="field.itemType" controlled @select-change-request="choose<ItemType>($event, value => { field.itemType = value; })">
                <select :id="`p03-item-${field.id}`" data-acorn-select-control>
                  <option v-for="type in itemTypes" :key="type.value" :value="type.value">{{ type.label }}</option>
                </select>
              </AcornSelect>
            </AcornFormField>
            <template v-if="hasChoices(field)">
              <!-- One Stack child, so the label sits as close to its first value as a field's label does to its input. -->
              <div>
              <AcornText size="sm"><p :id="`p03-values-${field.id}`">Allowed values</p></AcornText>
              <AcornList v-if="field.allowedValues.length">
                <ul :aria-labelledby="`p03-values-${field.id}`">
                  <li v-for="(entry, valueIndex) in field.allowedValues" :key="entry.id">
                    <AcornListItem>
                      <div><AcornInput><AcornFormField :label="`Allowed value ${valueIndex + 1} (required)`" label-visibility="visually-hidden" :error-message="problem(field, 'value', entry.id)">
                        <input :id="`p03-value-${entry.id}`" type="text" autocomplete="off" :placeholder="`Allowed value ${valueIndex + 1}`" aria-required="true" :aria-invalid="problem(field, 'value', entry.id) ? 'true' : undefined" :value="entry.value" @input="entry.value = text($event);edited()">
                      </AcornFormField></AcornInput></div>
                      <AcornButton slot="actions" variant="ghost" size="sm"><button type="button" :aria-label="`Remove allowed value ${valueIndex + 1} from field ${path(index)}`" @click="removeValue(field, valueIndex)"><AppIcon name="action.close" data-acorn-button-icon="start" /></button></AcornButton>
                    </AcornListItem>
                  </li>
                </ul>
              </AcornList>
              </div>
              <div><AcornButton variant="secondary" size="sm"><button type="button" :aria-label="`Add allowed value to field ${path(index)}`" @click="addValue(field)"><AppIcon name="action.add" data-acorn-button-icon="start" />Add allowed value</button></AcornButton></div>
            </template>
            <AcornInput><AcornFormField label="Description" help-text="Optional. Tells the agent what belongs here.">
              <input :id="`p03-description-${field.id}`" type="text" autocomplete="off" :value="field.description" @input="field.description = text($event);edited()">
            </AcornFormField></AcornInput>
            <AcornCheckbox>
              <label><input :id="`p03-required-${field.id}`" type="checkbox" :aria-describedby="`p03-required-help-${field.id}`" :checked="field.required" @change="field.required = ($event.target as HTMLInputElement).checked;edited()"><span>Require this property</span></label>
            </AcornCheckbox>
            <AcornText size="sm" tone="secondary"><p :id="`p03-required-help-${field.id}`">{{ field.required ? 'The agent must return a value.' : 'The agent can return null.' }}</p></AcornText>
          </AcornStack>
        </div>
        <div v-if="hasChildren(field)" role="group" :aria-label="`Fields in field ${path(index)}`">
          <AcornBox><P03ResponseFields :fields="field.children" :collapsed="collapsed" :problems="problems" :parent="path(index)" @edited="edited" /></AcornBox>
        </div>
        <div><AcornButton variant="secondary" size="sm"><button type="button" :aria-label="removeLabel(field, index)" @click="remove(index)">{{ removeText(field, index) }}</button></AcornButton></div>
      </AcornStack>
    </AcornDisclosure>
  </AcornStack>
</template>
