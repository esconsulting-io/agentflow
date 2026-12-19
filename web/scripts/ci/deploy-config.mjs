import { readFileSync, writeFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { isTenantAdminScope } from '../../src/lib/agents/grant.ts';
import { isNotice, isOidcSettings } from '../../src/lib/runtime-config.ts';

const origin = value => /^https:\/\/[a-z0-9-]+(?:\.[a-z0-9-]+){2,}$/.test(value);
const apiUrl = value => /^https:\/\/[a-z0-9-]+(?:\.[a-z0-9-]+)+$/.test(value);
const auth0 = {
  AUTH0_DOMAIN: value => /^[a-z0-9-]+(?:\.[a-z0-9-]+)+$/.test(value),
  AUTH0_AUDIENCE: value => /^\S+$/.test(value),
  AUTH0_CLIENT_ID: value => /^[A-Za-z0-9_-]{1,128}$/.test(value),
};

function siteConfig(built, env, { environment, worker, originVariable, rules, vars }) {
  const invalid = Object.keys(rules).filter(name => !rules[name](env[name] ?? ''));
  if (invalid.length) throw Error(`Set valid values for these variables on the ${environment} GitHub environment: ${invalid.join(', ')}.`);
  return {
    ...built,
    name: worker,
    workers_dev: false,
    preview_urls: false,
    routes: [{ pattern: new URL(env[originVariable]).hostname, custom_domain: true }],
    vars: {
      ...built.vars,
      APP_PREVIEW_MODE: 'false',
      AUTH_PROVIDER: 'auth0',
      AUTH_REQUIRED: 'true',
      AUTH_CALLBACK_PATH: '/auth/callback',
      AUTH_LOGOUT_PATH: '/auth/logout',
      ...vars,
    },
  };
}

export function webDevConfig(built, env) {
  return siteConfig(built, env, {
    environment: 'web-dev',
    worker: 'agentflow-web-dev',
    originVariable: 'WEB_DEV_WORKER_ORIGIN',
    rules: { WEB_DEV_WORKER_ORIGIN: origin, AGENTFLOW_API_URL: apiUrl, ...auth0, AUTH_CLAIM_NAMESPACE: value => /^https:\/\/\S+\/$/.test(value) },
    vars: {
      AUTH_CLAIM_NAMESPACE: env.AUTH_CLAIM_NAMESPACE,
      AUTH0_DOMAIN: env.AUTH0_DOMAIN,
      AUTH0_AUDIENCE: env.AUTH0_AUDIENCE,
      AUTH0_CLIENT_ID: env.AUTH0_CLIENT_ID,
      AGENTFLOW_API_URL: env.AGENTFLOW_API_URL,
      AGENTFLOW_SCOPES: 'agentflow:admin',
      AGENTFLOW_TENANT_SWITCHING: 'true',
    },
  });
}

const chatSignIn = {
  auth0: { AUTH0_DOMAIN: auth0.AUTH0_DOMAIN, AUTH0_AUDIENCE: auth0.AUTH0_AUDIENCE, AUTH0_CLIENT_ID: auth0.AUTH0_CLIENT_ID },
  oidc: {
    OIDC_ISSUER: value => value.startsWith('https://') && isOidcSettings({ issuer: value, clientId: 'client', audience: null, provider: 'provider' }),
    OIDC_CLIENT_ID: value => /^\S+$/.test(value),
    OIDC_PROVIDER: value => isOidcSettings({ issuer: 'https://issuer.example', clientId: 'client', audience: null, provider: value }),
    OIDC_AUDIENCE: value => /^\S*$/.test(value),
  },
};

function chatScopes(value) {
  const scopes = value.split(/[\s,]+/).filter(Boolean);
  return scopes.length > 0 && !isTenantAdminScope(scopes);
}

export function webChatConfig(built, env) {
  const provider = Object.hasOwn(chatSignIn, env.AUTH_PROVIDER ?? '') ? env.AUTH_PROVIDER : null;
  const signIn = provider ? chatSignIn[provider] : {};
  return siteConfig(built, env, {
    environment: 'web-chat',
    worker: 'agentflow-web-chat',
    originVariable: 'WEB_CHAT_WORKER_ORIGIN',
    rules: {
      WEB_CHAT_WORKER_ORIGIN: origin, WEB_CHAT_NOTICE: isNotice, AGENTFLOW_API_URL: apiUrl, AGENTFLOW_SCOPES: chatScopes,
      AUTH_PROVIDER: () => provider !== null, ...signIn,
    },
    vars: {
      APP_NOTICE: env.WEB_CHAT_NOTICE,
      AUTH_PROVIDER: provider,
      ...Object.fromEntries(Object.keys(signIn).filter(name => env[name]).map(name => [name, env[name]])),
      AGENTFLOW_API_URL: env.AGENTFLOW_API_URL,
      AGENTFLOW_SCOPES: env.AGENTFLOW_SCOPES,
      AGENTFLOW_TENANT_SWITCHING: 'false',
      AGENTFLOW_WORKSPACE: 'chat',
    },
  });
}

const targets = { 'web-dev': webDevConfig, 'web-chat': webChatConfig };

if (process.argv[1] && resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  const [path, target = 'web-dev'] = process.argv.slice(2);
  try {
    if (!Object.hasOwn(targets, target)) throw Error(`Unknown deployment target: ${target}.`);
    const config = targets[target](JSON.parse(readFileSync(path, 'utf8')), process.env);
    writeFileSync(path, `${JSON.stringify(config)}\n`);
  } catch (error) {
    console.error(`::error::${error.message}`);
    process.exitCode = 1;
  }
}
