import type { ConfigurationField, ConfigurationValue, ConfigurationValues } from '@esconsulting-io/acorn-ui-vue';
import { toolParameters } from '../../src/lib/tool-execution';

type ArgumentValue = string | number | boolean | object;

interface TestField {
  control: ConfigurationField;
  initial: ConfigurationValue;
  required: boolean;
  schema: Record<string, unknown>;
  write: (value: unknown) => ConfigurationValue;
  read: (value: ConfigurationValue | undefined) => ArgumentValue | undefined;
}

function record(value: unknown): Record<string, unknown> | undefined {
  return value && typeof value === 'object' && !Array.isArray(value) ? value as Record<string, unknown> : undefined;
}

function concreteDefinition(value: Record<string, unknown>): Record<string, unknown> {
  const branches = Array.isArray(value.anyOf) ? value.anyOf : Array.isArray(value.oneOf) ? value.oneOf : undefined;
  const concrete = branches?.find(branch => record(branch)?.type !== 'null' && record(branch));
  return record(concrete) ? concreteDefinition(record(concrete)!) : value;
}

function permitsNull(schema: Record<string, unknown>): boolean {
  const types = Array.isArray(schema.type) ? schema.type : [schema.type];
  if (types.includes('null')) return true;
  const branches = Array.isArray(schema.anyOf) || Array.isArray(schema.oneOf)
    ? (schema.anyOf ?? schema.oneOf) as unknown[] : [];
  return branches.some(branch => record(branch)?.type === 'null');
}

function schemaTypeMatches(value: unknown, expected: unknown): boolean {
  if (expected === 'null') return value === null;
  if (expected === 'object') return Boolean(record(value));
  if (expected === 'array') return Array.isArray(value);
  if (expected === 'integer') return typeof value === 'number' && Number.isInteger(value);
  if (expected === 'number') return typeof value === 'number' && Number.isFinite(value);
  if (expected === 'string' || expected === 'boolean') return typeof value === expected;
  return true;
}

function matchesSchemaPattern(value: string, pattern: string): boolean {
  try {
    return new RegExp(pattern).test(value);
  } catch {
    return true;
  }
}

function validateSchemaValue(value: unknown, schema: Record<string, unknown>, path: string): string | undefined {
  const alternatives = Array.isArray(schema.anyOf) ? schema.anyOf : Array.isArray(schema.oneOf) ? schema.oneOf : undefined;
  if (alternatives) {
    const matching = alternatives.filter(branch => record(branch) && !validateSchemaValue(value, record(branch)!, path));
    const valid = Array.isArray(schema.anyOf) ? matching.length > 0 : matching.length === 1;
    if (!valid) return `${path} does not match the allowed schema.`;
  }
  if (Array.isArray(schema.allOf)) {
    for (const branch of schema.allOf) {
      const error = record(branch) ? validateSchemaValue(value, record(branch)!, path) : undefined;
      if (error) return error;
    }
  }

  const types = Array.isArray(schema.type) ? schema.type : typeof schema.type === 'string' ? [schema.type] : [];
  if (types.length && !types.some(type => schemaTypeMatches(value, type))) {
    const expected = types.map(type => type === 'string' ? 'text' : type === 'integer' ? 'a whole number' : type === 'number' ? 'a number' : type === 'boolean' ? 'true or false' : type === 'object' ? 'an object' : type === 'array' ? 'an array' : type).join(' or ');
    return `Enter ${expected} for ${path}.`;
  }
  if (Array.isArray(schema.enum) && !schema.enum.some(option => Object.is(option, value))) {
    return `${path} must be one of the allowed values.`;
  }
  if (Object.hasOwn(schema, 'const') && !Object.is(schema.const, value)) return `${path} must match the required value.`;

  if (typeof value === 'string') {
    if (typeof schema.minLength === 'number' && value.length < schema.minLength) return `${path} must contain at least ${schema.minLength} characters.`;
    if (typeof schema.maxLength === 'number' && value.length > schema.maxLength) return `${path} must contain no more than ${schema.maxLength} characters.`;
    if (typeof schema.pattern === 'string' && !matchesSchemaPattern(value, schema.pattern)) return `${path} has an invalid format.`;
  }
  if (typeof value === 'number') {
    if (typeof schema.minimum === 'number' && value < schema.minimum) return `${path} must be at least ${schema.minimum}.`;
    if (typeof schema.maximum === 'number' && value > schema.maximum) return `${path} must be no more than ${schema.maximum}.`;
    if (typeof schema.exclusiveMinimum === 'number' && value <= schema.exclusiveMinimum) return `${path} must be greater than ${schema.exclusiveMinimum}.`;
    if (typeof schema.exclusiveMaximum === 'number' && value >= schema.exclusiveMaximum) return `${path} must be less than ${schema.exclusiveMaximum}.`;
  }
  if (Array.isArray(value)) {
    if (typeof schema.minItems === 'number' && value.length < schema.minItems) return `${path} must contain at least ${schema.minItems} items.`;
    if (typeof schema.maxItems === 'number' && value.length > schema.maxItems) return `${path} must contain no more than ${schema.maxItems} items.`;
    const itemSchema = record(schema.items);
    if (itemSchema) {
      for (const [index, item] of value.entries()) {
        const error = validateSchemaValue(item, itemSchema, `${path}.${index}`);
        if (error) return error;
      }
    }
  }
  const properties = record(schema.properties);
  const objectValue = record(value);
  if (objectValue) {
    const required = Array.isArray(schema.required) ? schema.required.filter((key): key is string => typeof key === 'string') : [];
    for (const key of required) {
      if (!Object.hasOwn(objectValue, key)) return `${path}.${key} is required.`;
    }
    for (const [key, nested] of Object.entries(objectValue)) {
      const nestedSchema = record(properties?.[key]);
      if (!nestedSchema) {
        if (schema.additionalProperties === false) return `${path}.${key} is not allowed.`;
        if (record(schema.additionalProperties)) {
          const error = validateSchemaValue(nested, record(schema.additionalProperties)!, `${path}.${key}`);
          if (error) return error;
        }
        continue;
      }
      const error = validateSchemaValue(nested, nestedSchema, `${path}.${key}`);
      if (error) return error;
    }
  }
  return undefined;
}

export function toolTestFields(schema: Record<string, unknown>): TestField[] {
  const properties = record(schema.properties);
  return toolParameters(schema).map(({ name, required, type, description }): TestField => {
    const rawDefinition = record(properties?.[name]) ?? {};
    const definition = concreteDefinition(rawDefinition);
    const title = typeof definition?.title === 'string' ? definition.title : name.charAt(0).toUpperCase() + name.slice(1).replaceAll('_', ' ');
    const label = required ? title + ' *' : title;
    const field = { key: name, label, fieldLayout: 'vertical' as const, required, helpText: description };
    const defaultValue = definition?.default;
    const options = Array.isArray(definition?.enum)
      ? definition.enum.filter((item): item is string | number | boolean => ['string', 'number', 'boolean'].includes(typeof item))
      : [];
    if (options.length) {
      return {
        control: { ...field, kind: 'select', options: options.map(value => ({ value: JSON.stringify(value), label: String(value) })) },
        initial: options.some(value => value === defaultValue) ? JSON.stringify(defaultValue) : '',
        required,
        schema: rawDefinition,
        write(value) {
          if (!options.some(option => option === value)) throw new Error('Choose a value from the schema.');
          return JSON.stringify(value);
        },
        read: value => options.find(option => JSON.stringify(option) === value),
      };
    }
    if (type === 'boolean') {
      return {
        control: { ...field, kind: 'boolean' }, initial: defaultValue === true, required, schema: rawDefinition,
        write(value) {
          if (typeof value !== 'boolean') throw new Error('Use true or false.');
          return value;
        },
        read: value => value === true,
      };
    }
    if (type === 'integer' || type === 'number') {
      const min = typeof definition?.minimum === 'number' ? definition.minimum : undefined;
      const max = typeof definition?.maximum === 'number' ? definition.maximum : undefined;
      return {
        control: type === 'integer' ? { ...field, kind: 'integer', min, max } : { ...field, kind: 'text' },
        initial: typeof defaultValue === 'number' ? String(defaultValue) : '',
        required, schema: rawDefinition,
        write(value) {
          if (typeof value !== 'number' || !Number.isFinite(value) || (type === 'integer' && !Number.isInteger(value))) {
            throw new Error(type === 'integer' ? 'Use a whole number.' : 'Use a number.');
          }
          return String(value);
        },
        read(value) {
          if (typeof value !== 'string' || !value.trim()) return undefined;
          const number = Number(value);
          if (!Number.isFinite(number) || (type === 'integer' && !Number.isInteger(number))) {
            throw new Error(type === 'integer' ? 'Enter a whole number.' : 'Enter a number.');
          }
          if (min !== undefined && number < min) throw new Error(`Enter ${min} or higher.`);
          if (max !== undefined && number > max) throw new Error(`Enter ${max} or lower.`);
          return number;
        },
      };
    }
    if (type === 'string[]') {
      return {
        control: { ...field, kind: 'text', helpText: [description, 'Separate values with commas.'].filter(Boolean).join(' ') },
        initial: Array.isArray(defaultValue) ? defaultValue.join(', ') : '',
        required, schema: rawDefinition,
        write(value) {
          if (!Array.isArray(value) || value.some(item => typeof item !== 'string')) throw new Error('Use a JSON array of strings.');
          return value.join(', ');
        },
        read(value) {
          if (typeof value !== 'string') return undefined;
          const items = value.split(',').map(item => item.trim()).filter(Boolean);
          return items.length ? items : undefined;
        },
      };
    }
    if (type === 'object' || type === 'array' || type.endsWith('[]')) {
      const object = type === 'object';
      const format = object ? 'a JSON object' : 'a JSON array';
      return {
        control: { ...field, kind: 'multiline', helpText: [description, `Enter ${format}.`].filter(Boolean).join(' ') },
        initial: record(defaultValue) || Array.isArray(defaultValue) ? JSON.stringify(defaultValue, null, 2) : '',
        required, schema: rawDefinition,
        write(value) {
          if (object ? !record(value) : !Array.isArray(value)) throw new Error(`Use ${format}.`);
          return JSON.stringify(value, null, 2);
        },
        read(value) {
          if (typeof value !== 'string' || !value.trim()) return undefined;
          try {
            const parsed: unknown = JSON.parse(value);
            if (object ? record(parsed) : Array.isArray(parsed)) return parsed as object;
          } catch {
            throw new Error(`Enter valid JSON for this ${object ? 'object' : 'array'}.`);
          }
          throw new Error(`Enter ${format}.`);
        },
      };
    }
    return {
      control: { ...field, kind: 'text' },
      initial: typeof defaultValue === 'string' ? defaultValue : '',
      required, schema: rawDefinition,
      write(value) {
        if (typeof value !== 'string') throw new Error('Use a JSON string.');
        return value;
      },
      read: value => typeof value === 'string' && value.trim() ? value : undefined,
    };
  });
}

export function toolTestArguments(fields: TestField[], values: ConfigurationValues) {
  const args: [string, ArgumentValue][] = [];
  const errors: [string, string][] = [];
  for (const { control, read, required, schema } of fields) {
    try {
      const value = read(values[control.key]);
      if (value !== undefined) {
        const error = validateSchemaValue(value, schema, control.key);
        if (error) errors.push([control.key, error]);
        else args.push([control.key, value]);
      }
      else if (required) errors.push([control.key, 'Enter a value.']);
    } catch (error) {
      errors.push([control.key, error instanceof Error ? error.message : 'Enter a valid value.']);
    }
  }
  return { args: Object.fromEntries(args), errors: Object.fromEntries(errors) };
}

export function formatToolTestJson(fields: TestField[], values: ConfigurationValues) {
  const { args, errors } = toolTestArguments(fields, values);
  const draft = fields.flatMap(({ control: { key } }) => {
    if (Object.hasOwn(args, key)) return [[key, args[key]]];
    return Object.hasOwn(errors, key) && values[key] ? [[key, values[key]]] : [];
  });
  return JSON.stringify(Object.fromEntries(draft), null, 2);
}

export function parseToolTestJson(fields: TestField[], source: string): {
  args?: Record<string, unknown>;
  fieldValues?: ConfigurationValues;
  error?: string;
} {
  let input: Record<string, unknown> | undefined;
  try {
    input = record(JSON.parse(source));
  } catch {
    return { error: 'Enter valid JSON.' };
  }
  if (!input) return { error: 'Enter a JSON object with the tool arguments.' };
  const extra = Object.keys(input).find(key => !fields.some(field => field.control.key === key));
  if (extra !== undefined) return { error: `Unknown parameter “${extra}”.` };

  const values: [string, ConfigurationValue][] = [];
  let transferable = true;
  for (const { control, write, schema } of fields) {
    const key = control.key;
    try {
      const value = Object.hasOwn(input, key) && input[key] === null && permitsNull(schema)
        ? (transferable = false, control.kind === 'boolean' ? false : '')
        : Object.hasOwn(input, key) ? write(input[key]) : control.kind === 'boolean' ? false : '';
      values.push([key, value]);
    } catch (error) {
      return { error: `${key}: ${error instanceof Error ? error.message : 'Enter a valid value.'}` };
    }
  }
  const fieldValues = Object.fromEntries(values);
  for (const { control, schema } of fields) {
    if (!Object.hasOwn(input, control.key)) continue;
    const error = validateSchemaValue(input[control.key], schema, control.key);
    if (error) return { fieldValues, error };
  }
  const canTransfer = transferable && fields.every(({ control }) => {
    const original = input[control.key];
    return control.kind !== 'text' || !Array.isArray(original)
      || original.every(item => item && !item.includes(',') && item === item.trim());
  });
  const validation = toolTestArguments(fields, fieldValues);
  const missing = fields.find(({ control, required }) => required && !Object.hasOwn(input, control.key));
  const firstError = missing ? [missing.control.key, 'Enter a value.'] : Object.entries(validation.errors)[0];
  const transfer = canTransfer ? { fieldValues } : {};
  if (firstError) return { ...transfer, error: `${firstError[0]}: ${firstError[1]}` };
  return { ...transfer, args: input };
}
