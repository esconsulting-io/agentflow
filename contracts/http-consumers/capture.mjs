import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { readFileSync, writeFileSync } from 'node:fs';
import { resolve } from 'node:path';
import ts from 'typescript';

const [sdkRoot, spaRoot] = process.argv.slice(2);
if (!sdkRoot || !spaRoot) throw new Error('Usage: npm run capture -- <SDK root> <SPA root>');
const groups = [
  ['Sdk', sdkRoot, ['src/resources/skills.ts', 'src/resources/tools.ts', 'src/resources/artifacts.ts',
    'src/resources/conversations.ts', 'src/resources/prompt_blocks.ts', 'src/resources/approvals.ts', 'src/types.ts', 'src/models.ts'],
   ['FailedTurnRetryBody', 'SkillCreateOptions', 'SkillUpdateOptions', 'ToolCreateOptions', 'ToolUpdateOptions',
    'ArtifactTypeCreateOptions', 'ArtifactTypeUpdateOptions', 'PromptBlockUpdateOptions', 'ApprovalResponseBody', 'BulkApprovalBody', 'ConversationRun', 'RunCancellationResult']],
  ['Spa', spaRoot, ['src/features/agentflow/services/api.chat.ts', 'src/features/agentflow/services/api.skills.ts', 'src/features/agentflow/services/api.tools.ts',
    'src/features/agentflow/services/api.artifact-types.ts', 'src/features/agentflow/services/api.prompts.ts', 'src/features/agentflow/services/api.approvals.ts'],
   ['FailedTurnRetryBody', 'SkillCreatePayload', 'SkillUpdatePayload', 'SkillDetail', 'ToolCreatePayload', 'ToolUpdatePayload',
    'ArtifactTypeUpdatePayload', 'PromptBlockPatch', 'AgentPromptBlocksUpdateRequest', 'AgentPromptBlocksResponse', 'ApprovalResponseRequest', 'ApprovalDecisionReceipt', 'ApprovalCancellationReceipt']],
];
const sdkWire = readFileSync(resolve(sdkRoot, 'src/generated/http.ts'), 'utf8');
const spaWire = readFileSync(resolve(spaRoot, 'src/features/agentflow/services/generated/http.ts'), 'utf8');
assert.ok(sdkWire === spaWire, 'Consumers must generate from the same reviewed wire snapshot');
writeFileSync(new URL('consumer-wire-snapshot.ts', import.meta.url), sdkWire);
const sources = [];
let output = '// Generated declaration snapshot from actual first-party HTTP consumers.\n' +
  "import type { paths } from './consumer-wire-snapshot.js';\n";
for (const [namespace, root, files, roots] of groups) {
  const declarations = new Map();
  for (const file of files) {
    const text = readFileSync(resolve(root, file), 'utf8');
    sources.push({ consumer: namespace, path: file, sha256: createHash('sha256').update(text).digest('hex') });
    const parsed = ts.createSourceFile(file, text, ts.ScriptTarget.Latest, true);
    for (const statement of parsed.statements) {
      if (ts.isInterfaceDeclaration(statement) || ts.isTypeAliasDeclaration(statement)) {
        declarations.set(statement.name.text, statement);
      } else if (ts.isVariableStatement(statement)) {
        for (const declaration of statement.declarationList.declarations) {
          if (ts.isIdentifier(declaration.name)) declarations.set(declaration.name.text, statement);
        }
      }
    }
  }
  const selected = new Set();
  function include(name) {
    if (selected.has(name) || !declarations.has(name)) return;
    selected.add(name);
    function visit(node) {
      if (ts.isTypeQueryNode(node) && ts.isIdentifier(node.exprName)) include(node.exprName.text);
      if (ts.isTypeReferenceNode(node) && ts.isIdentifier(node.typeName)) include(node.typeName.text);
      if (ts.isExpressionWithTypeArguments(node) && ts.isIdentifier(node.expression)) include(node.expression.text);
      ts.forEachChild(node, visit);
    }
    visit(declarations.get(name));
  }
  for (const name of roots) {
    assert.ok(declarations.has(name), `Missing consumer declaration: ${namespace}.${name}`);
    include(name);
  }
  output += `\nexport namespace ${namespace} {\n`;
  for (const name of [...selected].sort()) {
    const declaration = declarations.get(name);
    const exported = declaration.modifiers?.some((modifier) => modifier.kind === ts.SyntaxKind.ExportKeyword);
    output += (roots.includes(name) && !exported ? 'export ' : '') + declaration.getText() + '\n';
  }
  output += '}\n';
}
writeFileSync(new URL('consumer-snapshot.ts', import.meta.url), output);
writeFileSync(new URL('consumer-sources.json', import.meta.url), JSON.stringify({ schema_version: 1, wire_sha256: createHash('sha256').update(sdkWire).digest('hex'), sources }, null, 2) + '\n');
