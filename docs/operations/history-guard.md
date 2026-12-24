# History guard

AgentFlow Core's history was rewritten twice: first to remove committed credentials, then on 2026-12-23 to remove
customer data. Old copies still exist in `esconsulting-io/agentflow-legacy`, `esconsulting-io/agentflow-interim`,
copies in other organisations, clones made while the repo was public on 2026-12-22, and local clones
and worktrees. Pushing any old branch, or opening a pull request from one, puts those objects back. GitHub keeps a
pull request's `refs/pull/N/head` for good, and only GitHub Support can remove it. That is how the first move failed:
PR #1 was opened on the pre-rewrite `main` an hour before the rewrite was force-pushed.

## What it checks

`scripts/ci/history_guard.sh <base> <head>` runs in the `history guard` job (`.github/workflows/history-guard.yml`) on
every pull request, every push to any branch or tag, and every merge-group run. The `scripts/git-hooks/pre-push` hook
runs it too. The job has no path filter and no Bugspray receipt skip. In CI the script, its lists and `.gitleaks.toml`
come from `main`, so a pull request cannot weaken its own check through them.

1. **Lineage.** `<head>` has exactly one root, `0972ad7c05`, and descends from `d72d8070`, the first commit after the
   16 commits shared with the old history. Every commit `<head>` reaches must be `d72d8070`, one of its 16 ancestors,
   or one of its descendants. The pre-scrub history has a different root (`aacac319`). Legacy `main` shares the root
   but never descends from `d72d8070`. So an old branch fails, and so does a clean branch that merges one, whether or
   not the old commits are on a denylist.
2. **Denied commits** (`.github/history-guard/denied-commits.txt`): the two points where the old histories leave the
   shared prefix, plus the five old SHAs pushed to repo 1508321288. Every commit of `agentflow-legacy` that is not on
   clean `main` descends from one of the first two. Check 1 already rejects them; this check names the lineage in the
   error. It matches against the commits `<head>` reaches and never looks a denied ID up, so it cannot make a partial
   clone fetch an old object.
3. **Range size.** At most 300 commits (`HISTORY_GUARD_MAX_COMMITS`).
4. **Denied blobs** (`.github/history-guard/denied-blobs.txt`): every blob ever stored at a path the rewrites removed,
   minus blobs clean `main` also holds. This catches the same content re-committed on a clean branch. It must never list
   a blob that is on clean `main`: those, including the history-only values the 2026-12-24 secret-scanner audit found,
   stay in history by decision.
5. **Secrets in every commit** of the range: `gitleaks git --log-opts="-m <base>..<head>"`. A secret added in one
   commit and deleted in the next still fails. `-m` diffs merge commits too; plain `git log -p` shows no diff for a
   merge, so a secret added while resolving one would pass.

The `security` job in `ci.yml` (a required check) runs the same commit-range secret scan with the pull request's own
`.gitleaks.toml`, for every change: docs-only and `web/`-only changes and Bugspray-receipt-covered changes included.
Its other steps still skip those.

### Limits

- It is an alarm, not a block. By the time any workflow runs, GitHub already stores the pushed objects and the pull
  request's `refs/pull/N/head`. The push ruleset below is what stops them arriving.
- A pull request runs its own copy of the workflow file, so editing `.github/workflows/history-guard.yml` can still
  disable it. Review workflow changes as security changes.
- Because the gitleaks config comes from `main`, a pull request that needs a new allowlist entry for its own false
  positive fails the guard until that entry lands. Land the `.gitleaks.toml` change in its own pull request first.
- A range of zero commits (a tag on `main`, a branch at a `main` commit) runs only the lineage checks.

## Run it by hand

Before seeding a new repository from `main`, check the whole graph. A zero-commit range runs checks 1 and 2 over
everything `main` reaches, and skips the size, blob and secret checks, which would scan all of history:

```bash
HISTORY_GUARD_LOCAL=1 scripts/ci/history_guard.sh main main
```

To check a branch the way CI does, pass the merge base:

```bash
scripts/ci/history_guard.sh "$(git merge-base origin/main HEAD)" HEAD
```

## Install the hook

Copy it into the clone's shared hooks directory once. Every worktree of the clone then uses it, including worktrees
whose checked-out branch predates the hook, and the `pre-commit` hook keeps working:

```bash
install -m 0755 scripts/git-hooks/pre-push "$(git rev-parse --git-common-dir)/hooks/pre-push"
```

Do not use `git config core.hooksPath scripts/git-hooks`. Git resolves that path inside each worktree, so a worktree on
an old branch, which has no `scripts/git-hooks/`, would run no hook at all. It would also stop `pre-commit`'s hook
running. If `core.hooksPath` is set globally, install the hook there instead.

The hook reads the guard and its lists from `origin/main`, so `git fetch origin` keeps them current. It skips the secret
scan when gitleaks is not installed; CI still runs it.

## Regenerate the blob list

Build it from a blob-less mirror of the legacy repo. `remove-paths.txt` is the filter-repo path list from the rewrite,
plus `.env.backup`, `.env.dev-next` and `credentials/service_account.json`:

```bash
git clone --mirror --filter=blob:none https://github.com/esconsulting-io/agentflow-legacy.git legacy.git
mapfile -t P < remove-paths.txt
git -C legacy.git log --all --format= --raw --no-abbrev --no-renames -- "${P[@]}" | awk '$4 !~ /^0+$/ {print $4}' | sort -u > raw
git rev-list --objects origin/main | cut -c1-40 | sort -u > clean
comm -23 raw clean
```

## Repository settings that go with it

- **Required checks:** `history guard` and `security` in the `main` ruleset's required status checks.
- **Push ruleset** (blocks the push server-side, before any object is stored): restrict file paths
  `Contatct Titles.csv`, `.env`, `.env.backup`, `.env.dev*`, `.env.local`, `.env.prod`, `credentials/**`,
  `**/*service_account*.json`, `clients/**`, `demos/**`, `toolkits/**`, `evaluation_results/**`,
  `multi_kb_evaluation_results/**`, `end_to_end_results/**`, `simple_test_results/**`, `test_results_complete.log`,
  `temp.ipynb`. Clean `main` has never held any of these. Every pre-rewrite lineage touches at least one, so any
  attempt to push it is refused.
- **Secret scanning and push protection:** on.
