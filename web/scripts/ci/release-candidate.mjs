import { execFileSync } from 'node:child_process';
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

export const requiredJobs = ['build-worker', 'ci'];

export function validateRelease({ eventName, event, revision, sha, ref, needs }) {
  if (eventName !== 'push' || ref !== 'refs/heads/main' || event.ref !== 'refs/heads/main' || event.deleted ||
      !/^[a-f0-9]{40}$/.test(sha) || revision !== sha || event.after !== sha) {
    throw Error('Deployment requires the exact tested main push, never a PR, manual event or unrelated checkout.');
  }
  if (JSON.stringify(Object.keys(needs ?? {}).sort()) !== JSON.stringify(requiredJobs) ||
      requiredJobs.some(name => needs[name]?.result !== 'success')) {
    throw Error('Deployment requires the exact Worker build plus a successful CI run (static, unit and browser) from this run.');
  }
  return revision;
}

if (process.argv[1] && resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  const env = process.env;
  const revision = validateRelease({ eventName: env.GITHUB_EVENT_NAME,
    event: JSON.parse(readFileSync(env.GITHUB_EVENT_PATH, 'utf8')),
    revision: execFileSync('git', ['rev-parse', 'HEAD'], { encoding: 'utf8' }).trim(),
    sha: env.GITHUB_SHA, ref: env.GITHUB_REF, needs: JSON.parse(env.CI_RELEASE_NEEDS ?? 'null') });
  console.log(`CI_RELEASE_VALIDATED ${revision}: CI passed before deployment.`);
}
