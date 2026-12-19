export class GitHubError extends Error {
  constructor(path, status) { super(`GitHub HTTP ${status} for ${path}.`); this.status = status; }
}

export async function githubApi(path, env = process.env) {
  const response = await fetch(`${env.GITHUB_API_URL}/repos/${env.GITHUB_REPOSITORY}/${path}`, {
    headers: { authorization: `Bearer ${env.GH_TOKEN}`, accept: 'application/vnd.github+json' },
  });
  if (!response.ok) throw new GitHubError(path, response.status);
  return response.json();
}
