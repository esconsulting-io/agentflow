# Building and releasing the AgentFlow clients

| Package | Start here | Local verification |
| --- | --- | --- |
| TypeScript SDK | [SDK README](../packages/sdk-ts/README.md) | `make sdk-ts-test` |
| Python SDK | [SDK README](../packages/sdk-python/README.md) | `make sdk-python-test sdk-python-build` |
| CLI | [CLI README](../packages/cli/README.md) | `make cli-setup cli-pack-test` |

Use Python 3.11, uv 0.13.4, and Node 24.22.3. Run `make cli-setup` once for JavaScript work. Both SDKs have their original consumer package names. The npm workspace resolves the CLI's SDK dependency to the local source. The Python SDK and its generator have separate uv locks.

## Change an endpoint

Describe the endpoint in its FastAPI handler and type its requests and responses. `GET /api/v1/models` is an example. FastAPI includes its docstring in Swagger UI at `/docs` on deployments where API documentation is enabled.

Run `make sdk-gen`. Core's exporter loads the bare application, selects public v1 routes and their reachable schemas, and writes `contracts/openapi/agentflow.openapi.json`. Both generators live in `scripts/sdk/generator/` and read that file. Commit the spec and the generated sources in `packages/sdk-ts/src/generated/` and `packages/sdk-python/src/agentflow/generated/`. To work on one language, run `make sdk-gen-ts` or `make sdk-gen-python`.

`make sdk-schema-check` compares the committed spec with a fresh export. `make sdk-generated-check` regenerates from the committed spec and checks tracked and new files against HEAD. API Contract Impact saves the base-to-candidate spec diff as `openapi.patch`, checks for breaking changes, compiles consumer contracts, and requires descriptions for newly added or changed operations. Editing the spec, generated files, or generator inputs also triggers the client drift check.

## Migrating consumers

The opt-in Core SDKs expose generated operations directly. TypeScript imports operations from `@es-agentflow/sdk`. Python imports `Client` or `AsyncClient` from `agentflow`. For the command-line executable install `@es-agentflow/cli`. The previous packages remain available during migration. Applications moving to Core must update their imports and method calls. See each SDK README for streaming and credential examples.

Run `make sdk-core-test` after `make sync cli-setup` to build and install the npm tarball and Python wheel in a clean directory. Both SDKs call the same loopback Core model catalog and submit a shared multipart file preview with JSON, streaming, and validation-error cases. This uses Core’s development identity and requires no model provider or database. The CLI fixture suite also exercises a streamed turn, interrupt, existing bearer profile, and logout.

## Release cadence

A CLI change can ship independently of Core or Python. Use `npm exec changeset` for user-facing changes to either npm package. The release plan calculates independent npm versions; a CLI build pins the exact SDK version it was tested with. Python candidates use the next major version after the base version in its manifest. Core's own release-cut workflow keeps ownership of top-level `v*` tags.

**Client packages** runs on relevant pull requests and main changes. It builds and exercises the generated SDKs, packs the standalone CLI with the local SDK, and installs and tests the npm archives and Python wheel. Builds include a wheel, sdist, two npm archives, and `release.json` with the Core commit and OpenAPI SHA-256. Package revisions use the first-parent history for the relevant source files. Install npm packages built from Core using the `core` tag. During migration, npm versions end in `-rc.N` and Python versions in `rcN`. The repository keeps its base versions; release stamping happens in a disposable CI checkout.

### Publish the SDK and CLI

After merging your change and its changeset to `main`, run this from the repository root with the GitHub CLI signed in to an account with Actions write access.

```sh
make release-npm
```

Set the repository variable `NPM_PACKAGES_PUBLISH=true` to enable this manual release. The workflow builds and tests the packages, then publishes missing versions to public npm under the `core` tag. Pull requests and pushes build artifacts. The command prints a link to the workflow. A successful dispatch means the release has started. The `publish-npm` job confirms publication. For the optional deployed CLI checks, select both **compatibility** and **publish_npm** when starting the workflow in GitHub Actions.

### Set up public npm

1. Verify that a maintainer with two-factor authentication can publish under the **es-agentflow** organization on npmjs.com. The GitHub organization and npm scope are managed independently.
2. When ready for the first public release, check each package in the npm organization. For a new package, an authorized maintainer can publish its tested tarball from the main workflow artifact using `npm publish ./<archive>.tgz --registry=https://registry.npmjs.org --access public --tag core`. Publish the SDK first, then the CLI from the same artifact. If the package already exists, use its settings to configure the publisher directly.
3. In each package's **Settings → Trusted publishing**, choose **GitHub Actions**. Enter owner `esconsulting-io`, repository `agentflow`, workflow filename `client-packages.yml`, and environment `client-packages`. Allow direct `npm publish`. Create the trust configuration close to the following CI release. npm requires its first successful trusted publish within two days. [npm trusted publishing](https://docs.npmjs.com/trusted-publishers/)

The hosted runner uses GitHub's short-lived OIDC credentials. Users can install either public package anonymously with the `core` tag. Existing consumers with a GitHub Packages scope override should follow the migration note in the SDK or CLI README.

Python publishing uses its existing repository variable `CLIENT_PACKAGES_PUBLISH` and the `publish` dispatch input or an eligible push to main. Before enabling Python publishing, configure `PYTHON_PACKAGE_UPLOAD_URL` and `PYTHON_PACKAGE_SIMPLE_URL` for the intended Python registry and configure its trusted publisher or supply `PYTHON_PACKAGE_TOKEN`.

For stable cutover, first qualify an agreed minimum Core version and the current candidate with the pilot applications, including real sign-in, token refresh, chat streaming, and cancellation. Transfer stable registry ownership for one package at a time. During migration, the workflow publishes release candidates.

For the deployed CLI check, configure two GitHub environments, `sdk-compat-minimum` and `sdk-compat-candidate`, with dedicated QA endpoints. Each needs `SDK_TEST_ENDPOINT`, a fixture agent name in `SDK_TEST_AGENT`, its deterministic reply in `SDK_TEST_REPLY`, and a user bearer secret in `SDK_TEST_TOKEN`. Dispatch **Client packages** on main with **compatibility** selected. It installs the tested archives, lists agents and creates a streamed turn using an isolated CLI profile on each deployment. If publication is selected in the same run, both deployed checks must pass first.
