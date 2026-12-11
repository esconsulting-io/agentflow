# AgentFlow CLI

Install the CLI built from Core with `npm install --global @useagentflow/cli@core` from public npm after the first release. Run `agentflow --version` to see the installed CLI version. Earlier releases of the npm and Python SDKs also install an executable named `agentflow`. To use the standalone CLI alongside them, install it in an empty project and run `npm exec -- agentflow --version` there.

If you previously installed from GitHub Packages, check your project and user `.npmrc` for an `@useagentflow:registry` override. Once all scoped dependencies in that project are available on npm, remove the override, reinstall the packages, and commit the updated lockfile.

## Change and try a command

Use Node 24.22.3. From the repo root:

```sh
make cli-setup
make cli-run ARGS="--help"
make cli-run ARGS="login --method dev --endpoint http://localhost:8000 --profile local"
make cli-run ARGS="agents list --profile local"
```

Start local Core with your usual development setup for the last command. The root workspace links the local SDK, so an API change, SDK regeneration, and CLI command can all be tested on one branch. The command definitions live in `cli/src/cli.ts`. Edit a command there and run `make cli-test`. The tests use disposable credentials and their own HTTP server.

Run `make cli-pack-test` to exercise the same workflow after installing both npm archives into a clean project. This catches broken imports, missing files, and bin registration failures. PR builds attach the tested archives.

## Ship a change

Run `npm exec changeset` from the root and select the CLI. Describe the change in terms of what the person running the command will see. Select the SDK too if its public interface changed. Changesets records the release notes and intended version bumps. The Client packages workflow stamps the prerelease versions, tests the archives, and publishes eligible builds under the `core` npm tag when the registry owner enables publishing. See [package releases](../docs/sdk-generation.md).
