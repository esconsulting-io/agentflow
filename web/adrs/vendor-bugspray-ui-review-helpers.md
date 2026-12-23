# Vendor Bugspray's UI review helpers as an unedited release

## Context

The browser checks run Bugspray's canonical probes, and `describe-ui-review` and the app map test use Bugspray's change description. These helpers were a hand-copied directory of Bugspray's review skill in `.agents/skills/review-ui-before-push`. That copy drifted from Bugspray and was patched here, so the app tested against rules Bugspray no longer applied. Bugspray publishes the helpers as `@esconsulting-io/bugspray-ui-review` on GitHub Packages only. Installing it as a dependency would bring back the `GH_PACKAGES_TOKEN` that installs, CI, image builds and deploys no longer need.

## Decision

Keep the helpers in `vendor/bugspray-ui-review` as the exact files of one published release, with `release.json` recording the version, the package's sha512 integrity and each file's sha256. `pnpm bugspray-ui-review:sync <version>` downloads the release with a token, checks its integrity and replaces the folder. Only someone updating the release needs the token. A unit test fails when a vendored file is edited, missing or extra, so fixes go to Bugspray and arrive through a release. Comment linting skips the folder because its comments are Bugspray's.

Agents get the review skill itself from the Bugspray plugin. The repository keeps no copy of the skill.

## Consequences

Updating the helpers is a deliberate commit of a new release.

[Sync and check](../scripts/bugspray-ui-review.mjs) · [Check test](../tests/bugspray-ui-review.test.ts) · [Review regions](declare-review-regions-in-the-route-registry.md)
