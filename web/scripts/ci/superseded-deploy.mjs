import { appendFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { githubApi } from './github-api.mjs';

export function supersedingRun(runs, runNumber) {
  const newest = runs.reduce((latest, run) => !latest || run.run_number > latest.run_number ? run : latest, null);
  if (!Number.isInteger(runNumber) || !newest || newest.run_number < runNumber) {
    throw Error('Cannot tell whether this deployment is current: GitHub did not list this run.');
  }
  return newest.run_number > runNumber ? newest : null;
}

async function main() {
  const env = process.env;
  const { workflow_runs: runs } = await githubApi('actions/workflows/web-deploy-dev.yml/runs?branch=main&event=push&per_page=10');
  const newer = supersedingRun(runs, Number(env.GITHUB_RUN_NUMBER));
  if (newer) {
    console.log(`::notice::Skipping superseded deployment ${env.GITHUB_SHA}; ${newer.html_url} deploys ${newer.head_sha}.`);
    appendFileSync(env.GITHUB_STEP_SUMMARY, `Skipped deployment for stale commit \`${env.GITHUB_SHA}\`; ${newer.html_url} deploys \`${newer.head_sha}\`.\n`);
  }
  appendFileSync(env.GITHUB_OUTPUT, `current=${!newer}\n`);
}

if (process.argv[1] && resolve(process.argv[1]) === fileURLToPath(import.meta.url)) await main();
