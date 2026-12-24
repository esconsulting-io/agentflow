import { readFileSync } from 'node:fs';
import { AGENT_DETAIL_KEYS, AGENT_SUMMARY_KEYS } from '../../src/lib/responses/agents.ts';

const core = JSON.parse(readFileSync(new URL('../../../contracts/openapi/agentflow.openapi.json', import.meta.url), 'utf8'));

export function checkWebDevApi(api) {
  for (const path of ['/api/v1/standalone/access/tenants', '/api/v1/standalone/access/scope-grants',
    '/api/v1/standalone/products', '/api/v1/standalone/scopes']) {
    if (!api.paths[path]) throw Error(`Missing web-dev route ${path}`);
  }

  function checkAgent(path, name, allowed) {
    const response = api.paths[path]?.get?.responses?.[200]?.content?.['application/json']?.schema;
    const ref = name === 'AgentSummary' ? response?.items?.$ref : response?.$ref;
    if ((name === 'AgentSummary' && response?.type !== 'array') || ref !== `#/components/schemas/${name}`) throw Error(`Unexpected GET ${path} response schema`);
    const live = api.components.schemas[name];
    const extra = Object.keys(live.properties).filter(key => !allowed.includes(key));
    const missing = core.components.schemas[name].required.filter(key =>
      !Object.hasOwn(live.properties, key) || !live.required.includes(key));
    if (extra.length || missing.length) {
      throw Error(`Incompatible web-dev ${name}: unsupported [${extra}], missing required [${missing}]. Align the API and web release before publishing.`);
    }
  }

  checkAgent('/api/v1/agents', 'AgentSummary', AGENT_SUMMARY_KEYS);
  checkAgent('/api/v1/agents/{agent_id}', 'AgentDetail', AGENT_DETAIL_KEYS);
}

if (import.meta.main) checkWebDevApi(JSON.parse(readFileSync(0, 'utf8')));
