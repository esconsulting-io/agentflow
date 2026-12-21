# AgentFlow CLI

Install the CLI built from Core with `npm install --global @es-agentflow/cli@core` from public npm after the first release. Run `agentflow --version` to see the installed CLI version. Earlier releases of the npm and Python SDKs also install an executable named `agentflow`. To use the standalone CLI alongside them, install it in an empty project and run `npm exec -- agentflow --version` there.

Existing projects can keep their `@useagentflow:registry` mapping for legacy GitHub Packages while installing `@es-agentflow/cli` from public npm.

## Log in

`agentflow login` saves a profile to `~/.agentflow/credentials.toml`. Choose a method with `--method`:

| Method | Use it for | Identity provider flags |
|---|---|---|
| `device` (default) | People, through the OAuth device flow | `--issuer <url>` discovers the device and token endpoints. Without discovery, pass `--device-auth-url <url>` and `--token-url <url>`. |
| `m2m` | Services, through the client-credentials grant. Prompts for the secret, tenant and acting user. | `--issuer <url>` or `--token-url <url>` |
| `bearer` | A token you already have, such as a locally signed JWT. `--token-env <name>` reads it from that variable at run time; otherwise the CLI prompts for it. | none |
| `dev` | A local server running with `DEV_AUTH_BYPASS=true` | none |

`--client-id` defaults to `AGENTFLOW_CLI_CLIENT_ID`. `--audience` is sent only when given. `--auth0-domain <domain>` is deprecated; use `--issuer https://<domain>/`. Profiles saved with `auth0_domain` keep working and print a deprecation notice.

```sh
agentflow login --endpoint https://agentflow.example.com --issuer https://idp.example.com/realms/acme --client-id agentflow-cli
agentflow login --endpoint http://localhost:8000 --method dev --profile local
```

## Change and try a command

Use Node 24.22.3. From the repo root:

```sh
make cli-setup
make cli-run ARGS="--help"
make cli-run ARGS="login --method dev --endpoint http://localhost:8000 --profile local"
make cli-run ARGS="agents list --profile local"
```

Start local Core with your usual development setup for the last command. The npm workspace in `packages/` links the local SDK, so an API change, SDK regeneration, and CLI command can all be tested on one branch. The command definitions live in `packages/cli/src/cli.ts`. Edit a command there and run `make cli-test`. The tests use disposable credentials and their own HTTP server.

Run `make cli-pack-test` to exercise the same workflow after installing both npm archives into a clean project. This catches broken imports, missing files, and bin registration failures. PR builds attach the tested archives.

## Ship a change

Run `npm exec changeset` in `packages/` and select the CLI. Describe the change in terms of what the person running the command will see. Select the SDK too if its public interface changed. Changesets records the release notes and intended version bumps. After the change merges to `main`, run `make release-npm` from the repository root. [Release workflow](../../docs/sdk-generation.md#publish-the-sdk-and-cli)
