# Packaging and releases

## Package consumption

The `agentflow-backend` wheel includes the ASGI application, runtime content, Jinja skill templates, logging and
search configuration, core/catalog/extension migration modules, operational Python scripts, and the Deno runner
source and SDK. `agentflow-serve` starts the installed API with its packaged logging configuration.
`agentflow-migrate-tenants` runs the existing tenant migration orchestrator, including configured extension lineages.
Configure database, Redis, authentication, service credentials and a Deno 2.8.3 binary separately, as for the source
image. Database migrations are explicit operations, not an installation side effect.

```bash
# In a consumer environment, after installing an exact wheel version:
export AGENTFLOW_EXTENSION_MODULES=your_extension.module
agentflow-serve --host 0.0.0.0 --port 8000
```

The Package runtime workflow builds candidate distributions and installs the wheel into a clean environment
outside the checkout. It verifies startup/discovery, migration planning, templated skills, logging, sandbox assets
and the server command. It uploads CI artifacts, and does not publish a registry release or deploy a service.
Version 0.2.0 remains the existing project version until the release workflow assigns a new immutable version.
Candidate artifacts are identified by their CI commit and file hash and are not stable-release evidence.

Extensions can consume the package through their own package environment. Source-based consumption remains
supported: the same workflow separately verifies startup/discovery from the checkout, the `main:app` Uvicorn entry
point and the `alembic.ini` migration lineage. Registry access is not required by the source path.

## Tagged alpha packages

The alpha publisher uses GitHub Release assets. Consumers download a wheel and its dependency
snapshot with GitHub authentication, then install the wheel with uv. This is package distribution, with a download
step instead of a Python registry. No core fork or source checkout is needed in a consumer build.

Before activation, a repository administrator must enable **immutable releases** and set the repository variable
`CORE_ALPHA_RELEASES_ENABLED=true`. No token with administration permissions is required by the workflow. While the
repository is private, a consumer needs read access to its contents/releases through a GitHub App token or
fine-grained token. Keep that token in CI secrets or the developer's credential store. Nothing in a running container needs it.

The release source is the exact verified merged head of `alpha/shared` in
`esconsulting-io/agentflow`. Follow the [shared Core release process](../AGENTS.md#shared-core-alpha-pr-and-delivery-process)
for lineage, consumer qualification, release authorization and tag selection.
After an authorized tag, the workflow checks the current shared head during
build and again at publication. The prerelease contains the installed-runtime
wheel, `core-requirements.txt` and `core-release.json`, including source
provenance and asset hashes. Published assets and the tag
are locked by GitHub. Existing releases are never overwritten; failed drafts are left for inspection, and retries
use a new tag. Consumers reject mutable releases. Never move or reuse an alpha tag.

Select an unused alpha version after refreshing the shared head and immutable release inventory. Each
consumer adopts the published package through its own pin PR and deployment workflow.

## Retiring the shared alpha branch

A transition to publication from `main` requires a reviewed release-policy change. Record the exact shared
wheel and hashes adopted by both Honeycomb and Syncly, the two adoption commits, and the migration heads
actually reached in their supported installations. Use those revisions as the candidate's upgrade baselines.
A shared alpha version number alone cannot establish compatibility.

Before switching the publisher, reconcile both adopted trees and any newer shared work into the candidate
on `main`. Run populated upgrades from both baselines, preserve historical revision bytes, and qualify the
installed candidate wheel in both consumer compositions. Record the accepted head, compatibility receipts
and rollback pins in the transition PR. If any installation still depends on a legacy path, retain its
upgrade coverage until the owner qualifies that installation.

Switch the publisher's allowed source, branch protections and release instructions together after approval.
Subsequent releases can use a reviewed Core PR into `main`, an immutable tag on the verified merged head,
and a separate exact pin PR per consumer. Keep package installation, migration and composition checks on
that path. The existing shared-alpha publishing workflow remains authoritative until the transition lands.

Pull requests run the same build/install smoke with an **unpublished** sample version. To reproduce a build locally:

```bash
python scripts/build_alpha.py --tag v0.3.0a1 --commit HEAD --output /tmp/core-alpha-candidate
```

The output must be an empty directory. These local files are QA candidates, not a published release.
