import { appendFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { githubApi } from './github-api.mjs';

const isBrowserGate = ({ name }) => /^(ci \/ )?web browser tests$/.test(name);

export function browserVerdict(jobs) {
  const gates = jobs.filter(isBrowserGate);
  if (!gates.length || gates.some(job => !['success', 'failure', 'timed_out'].includes(job.conclusion))) return null;
  return gates.every(job => job.conclusion === 'success') ? 'green' : 'red';
}

export async function mainBrowserState(runs, jobsFor) {
  for (const run of runs) {
    const verdict = browserVerdict(await jobsFor(run.id));
    if (verdict) return { verdict, run };
  }
  return { verdict: 'unknown', run: null };
}

async function main() {
  const env = process.env;
  const { workflow_runs: runs } = await githubApi('actions/workflows/web-deploy-dev.yml/runs?branch=main&event=push&status=completed&per_page=10')
    .catch(error => {
      const workflowNotOnMainYet = error.status === 404;
      if (workflowNotOnMainYet) return { workflow_runs: [] };
      throw error;
    });
  const { verdict, run } = await mainBrowserState(runs, async id => (await githubApi(`actions/runs/${id}/jobs?filter=latest&per_page=100`)).jobs);
  const runBrowser = verdict !== 'green';
  const message = verdict === 'green'
    ? `Main's browser suite passed at ${run.head_sha.slice(0, 8)} (${run.html_url}). Browser tests run after merge.`
    : verdict === 'red'
      ? `Main's browser suite failed at ${run.head_sha.slice(0, 8)} (${run.html_url}). Every PR runs the browser suite until main is green again.`
      : 'No finished browser run on main was found, so this PR runs the browser suite.';
  console.log(message);
  if (env.GITHUB_STEP_SUMMARY) appendFileSync(env.GITHUB_STEP_SUMMARY, message + '\n');
  if (env.GITHUB_OUTPUT) appendFileSync(env.GITHUB_OUTPUT, `run-browser=${runBrowser}\n`);
}

if (process.argv[1] && resolve(process.argv[1]) === fileURLToPath(import.meta.url)) await main();
