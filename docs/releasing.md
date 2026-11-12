# Packaging and releases

## Package consumption

The `agentflow-backend` wheel includes the ASGI application, runtime content, Jinja skill templates, logging and
search configuration, core/catalog/extension migration modules, operational Python scripts, and the Deno runner
source and SDK. `agentflow-serve` starts the installed API with its packaged logging configuration.
`agentflow-migrate-tenants` runs the existing tenant migration orchestrator, including configured extension lineages.
Configure database, Redis, authentication, service credentials and a Deno 2.8.3 binary separately, as for the source
image. Database migrations are explicit operations, not an installation side effect.

```bash
# In a consumer environment, after installing an exact private wheel version:
export AGENTFLOW_EXTENSION_MODULES=your_extension.module
agentflow-serve --host 0.0.0.0 --port 8000
```

The Package runtime workflow builds candidate distributions and installs the wheel into a clean environment
outside the checkout. It verifies startup/discovery, migration planning, templated skills, logging, sandbox assets
and the server command. It uploads private CI artifacts, and does not publish a registry release or deploy a service.
Version 0.2.0 remains the existing project version until the release workflow assigns a new immutable version.
Candidate artifacts are identified by their CI commit and file hash and are not stable-release evidence.

Extensions can consume the package through their own package environment. Source-based consumption remains
supported: the same workflow separately verifies startup/discovery from the checkout, the `main:app` Uvicorn entry
point and the `alembic.ini` migration lineage. Registry access is not required by the source path.

## Tagged alpha packages

The alpha publisher uses private GitHub Release assets for the MVP. Consumers download a wheel and its dependency
snapshot with GitHub authentication, then install the wheel with uv. This is package distribution, with a download
step instead of a Python registry. No core fork or source checkout is needed in a consumer build.

Before activation, a repository administrator must enable **immutable releases** and set the repository variable
`CORE_ALPHA_RELEASES_ENABLED=true`. No token with administration permissions is required by the workflow. A consumer
needs read access to this private repository's contents/releases through a GitHub App token or fine-grained token.
Keep that token in CI secrets or the developer's credential store. Nothing in a running container needs it.

From a feature or bug-fix branch containing the package/release baseline:

```bash
# Example only: choose a new, repository-wide alpha number for every candidate.
git tag v0.3.0a1 <feature-commit>
git push origin v0.3.0a1
```

The tag triggers a clean build of that commit with package version `0.3.0a1`, without modifying the branch's version
or merging it into main. CI verifies the installed runtime before publishing a prerelease containing the wheel,
`core-requirements.txt`, and `core-release.json` (version, source commit, artifact hashes). Published assets and the tag
are locked by GitHub. Existing releases are never overwritten; failed drafts are left for inspection, and retries
use a new tag. Consumers reject mutable releases. Never move or reuse an alpha tag.

Follow-up commits can use `v0.3.0a2`. Different branches must choose different alpha numbers; a timestamp-sized alpha
number is valid. Publishing does not change a consumer's selected version or deploy an application. Each consumer's package image
path selects the version to build. Beta/stable promotion and database-drift handling are deferred.

Pull requests run the same build/install smoke with an **unpublished** sample version. To reproduce a build locally:

```bash
python scripts/build_alpha.py --tag v0.3.0a1 --commit HEAD --output /tmp/core-alpha-candidate
```

The output must be an empty directory. These local files are QA candidates, not a published release.
