import { readFileSync, writeFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

const rules = {
  WEB_DEV_WORKER_ORIGIN: /^https:\/\/[a-z0-9-]+(?:\.[a-z0-9-]+){2,}$/,
  AGENTFLOW_API_URL: /^https:\/\/[a-z0-9-]+(?:\.[a-z0-9-]+)+$/,
  AUTH0_DOMAIN: /^[a-z0-9-]+(?:\.[a-z0-9-]+)+$/,
  AUTH0_AUDIENCE: /^\S+$/,
  AUTH0_CLIENT_ID: /^[A-Za-z0-9_-]{1,128}$/,
  AUTH_CLAIM_NAMESPACE: /^https:\/\/\S+\/$/,
};

export function webDevConfig(built, env) {
  const invalid = Object.keys(rules).filter(name => !rules[name].test(env[name] ?? ''));
  if (invalid.length) throw Error(`Set valid values for these variables on the web-dev GitHub environment: ${invalid.join(', ')}.`);
  return {
    ...built,
    name: 'agentflow-web-dev',
    workers_dev: false,
    preview_urls: false,
    routes: [{ pattern: new URL(env.WEB_DEV_WORKER_ORIGIN).hostname, custom_domain: true }],
    vars: {
      ...built.vars,
      APP_PREVIEW_MODE: 'false',
      AUTH_PROVIDER: 'auth0',
      AUTH_REQUIRED: 'true',
      AUTH_CALLBACK_PATH: '/auth/callback',
      AUTH_LOGOUT_PATH: '/auth/logout',
      AUTH_CLAIM_NAMESPACE: env.AUTH_CLAIM_NAMESPACE,
      AUTH0_DOMAIN: env.AUTH0_DOMAIN,
      AUTH0_AUDIENCE: env.AUTH0_AUDIENCE,
      AUTH0_CLIENT_ID: env.AUTH0_CLIENT_ID,
      AGENTFLOW_API_URL: env.AGENTFLOW_API_URL,
      AGENTFLOW_SCOPES: 'agentflow:admin',
      AGENTFLOW_TENANT_SWITCHING: 'true',
    },
  };
}

if (process.argv[1] && resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  const path = process.argv[2];
  try {
    const config = webDevConfig(JSON.parse(readFileSync(path, 'utf8')), process.env);
    writeFileSync(path, `${JSON.stringify(config)}\n`);
  } catch (error) {
    console.error(`::error::${error.message}`);
    process.exitCode = 1;
  }
}
