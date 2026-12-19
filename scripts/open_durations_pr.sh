#!/usr/bin/env bash
# Open a pull request with the duration files in $DURATIONS, for .github/workflows/test-durations.yml.
# It changes those two files only, and does nothing while an earlier one is open.
set -euo pipefail

branch=automation/test-durations
files=(scripts/ci_serial_durations.json scripts/ci_unit_durations.json)

open="$(gh pr list --head "$branch" --state open --json url --jq '.[].url')"
if [ -n "$open" ]; then
  echo "Already open: $open" | tee -a "$GITHUB_STEP_SUMMARY"
  exit 0
fi

base="$(git rev-parse HEAD)"
git config user.name 'github-actions[bot]'
git config user.email '41898282+github-actions[bot]@users.noreply.github.com'
git switch -C "$branch"
for file in "${files[@]}"; do cp "$DURATIONS/$(basename "$file")" "$file"; done
git add --all
# New durations replace the lines of the last refresh, which scripts/check_stale_base_revert.py takes for an accidental
# revert unless the commit names it. That check looks back 50 commits.
declared="$(git log --first-parent --format='Revert-ok: %H its recorded durations were measured again' "$base~50..$base" -- "${files[@]}")"
git commit -m "ci: refresh recorded test durations" -m "$declared"
changed="$(git diff --name-only "$base" HEAD)"
if other="$(grep -vxF "$(printf '%s\n' "${files[@]}")" <<< "$changed")"; then
  echo "::error::Refusing to open a pull request that changes other files: $other"
  exit 1
fi

gh auth setup-git
# An earlier, closed pull request may have left the branch behind.
git push --force origin "$branch"
{
  echo "Refreshes the recorded test durations that CI plans its integration shards with. No test changes."
  echo
  echo "**Close and reopen this pull request to start the checks.** GitHub does not start them for a pull request that"
  echo "a workflow opened. Whoever does that can also turn on auto-merge."
  echo
  cat "$DURATIONS/summary.md"
  echo
  echo "Opened by Test durations: $GITHUB_SERVER_URL/$GITHUB_REPOSITORY/actions/runs/$GITHUB_RUN_ID"
} > "$DURATIONS/body.md"
url="$(gh pr create --base main --head "$branch" --title "ci: refresh recorded test durations" --body-file "$DURATIONS/body.md")"
echo "Opened $url" | tee -a "$GITHUB_STEP_SUMMARY"
