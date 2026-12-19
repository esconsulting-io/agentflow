import { appendFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

export function browserVerdict(jobs) {
  const browser = jobs.filter(job => /browser/i.test(job.name));
  if (!browser.length || browser.some(job => !['success', 'failure', 'timed_out'].includes(job.conclusion))) return null;
  return browser.every(job => job.conclusion === 'success') ? 'green' : 'red';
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
  const api = async path => {
    const response = await fetch(`${env.GITHUB_API_URL}/repos/${env.GITHUB_REPOSITORY}/${path}`, {
      headers: { authorization: `Bearer ${env.GH_TOKEN}`, accept: 'application/vnd.github+json' },
    });
    if (!response.ok) throw Error(`Cannot read main's browser results: GitHub HTTP ${response.status}.`);
    return response.json();
  };
  const { workflow_runs: runs } = await api('actions/workflows/deploy-es-dev.yml/runs?branch=main&event=push&status=completed&per_page=10');
  const { verdict, run } = await mainBrowserState(runs, async id => (await api(`actions/runs/${id}/jobs?filter=latest&per_page=100`)).jobs);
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
