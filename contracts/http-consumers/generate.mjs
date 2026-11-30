import assert from 'node:assert/strict';
import { readFileSync, writeFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';
import openapiTS, { astToString } from 'openapi-typescript';
import ts from 'typescript';

const [input = process.env.HTTP_CONTRACT_SCHEMA, destination = fileURLToPath(new URL('generated.ts', import.meta.url))] = process.argv.slice(2);
if (!input) throw new Error('Supply the candidate OpenAPI path or HTTP_CONTRACT_SCHEMA');
const jsonRef = { $ref: '#/components/schemas/JsonValue' };
const jsonSchema = { anyOf: [
  { type: 'null' }, { type: 'boolean' }, { type: 'number' }, { type: 'string' },
  { type: 'array', items: jsonRef }, { type: 'object', additionalProperties: jsonRef },
] };
const ast = await openapiTS(pathToFileURL(resolve(input)), {
  alphabetize: true,
  defaultNonNullable: false,
  // Indexed self-references in recursive component unions are not legal TS.
  // Use a named alias only for this exact, schema-verified JSON value union.
  inject: 'export type JsonValue = null | boolean | number | string | JsonValue[] | { [key: string]: JsonValue };',
  transform(schema, metadata) {
    if (metadata.path === '#/components/schemas/JsonValue') {
      assert.deepStrictEqual(schema, jsonSchema, 'JsonValue wire schema changed; review its consumer mapping');
      return ts.factory.createTypeReferenceNode('JsonValue');
    }
  },
});
const generated = '// Generated from the reviewed OpenAPI snapshot; run http:generate instead of editing.\n' + astToString(ast);
if (process.argv.includes('--check')) {
  if (readFileSync(destination, 'utf8') !== generated) {
    throw new Error('Generated HTTP types are stale; run http:generate');
  }
} else {
  writeFileSync(destination, generated);
}
