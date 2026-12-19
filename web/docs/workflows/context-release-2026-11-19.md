# Combined standalone context release

This candidate delivers the six reviewed context slices together on the current Chat and shared Acorn source. It preserves each bounded implementation and its review evidence while testing the combined application before a normal main merge.

| Slice | Review PR | Recorded feature head |
| --- | --- | --- |
| About You | #93 | `cb6dd62e703585ffa00dd3a569ff7f1b77b70245` |
| Personal Wiki pages | #96 | `b5d37358d5f5e421605bde207e258feff39e160c` |
| Files catalog, preview and verified downloads | #97 | `00b1065b48eddea265fc59ad34893b5c64458fdf` |
| File upload queues and confirmed deletion | #100 | `afcabc107c5b495ce884fe623fe1377a586ab6a4` |
| Canonical tenant Brand assets | #101 | `68693e19d552a76a89a482ca26bcebb3a3554799` |
| Structured canonical Brand profile, regeneration and reset | #103 | `6d96aba2ccdca5ec903edf69578804bb6f5d7772` |

The integration merge is `ca32f107c562dbe8e7689b614e8d95495de77b0c`: profile #103 plus Chat #102 candidate `3b97469f2abc305a73adb4e474d9d585c6595d37`. It includes actual main `7749d4ca3f8602b79436478f11ca86cdd7a992f9`, including Skills #99 and the shared heading-focus patch from #98. Its package/lock bytes match that Chat candidate; all five recorded unpublished Acorn archives were SHA-verified before frozen installation. No package was published.

## Combined verification

- All 903 unit/runtime tests pass. Build/Vue typecheck, ESLint, Stylelint/Acorn lint and both shared lint-rule tests pass on Node 22.23.4 / pnpm 10.32.1.
- All 404 browser tests pass in 5.3 minutes. Coverage includes all 306 context-stack cases plus the changed Chat streaming, Skills, Artifacts/catalog and table/focus suites. The before/after digest of `src`, `tests`, `patches`, package and lockfile is unchanged: `5425cb2a5f5d744f087d6fe7540fd490eda9628f8e0acccd1c599dfba10a33e0`. Subsequent additions are this report and synthetic captures only.
- Required descriptors ran for `/context/about-you`, `/context/wiki`, `/context/files` and `/context/brand`. Each retains its explicit warning that only built-in Acorn components/surfaces were detected without project settings. Hosted Bugspray is user-skipped; no configured rule selection, dismissal, trace or hosted verdict is claimed. These are same-agent checks, not independent approval.
- The final combined browser run regenerated the inspected captures: [About You](context-release-2026-11-19/about-you.png), [Wiki](context-release-2026-11-19/wiki.png), [Files preview](context-release-2026-11-19/files.png), [confirmed upload](context-release-2026-11-19/upload.png), [Brand assets](context-release-2026-11-19/brand-assets.png) and [structured Brand profile](context-release-2026-11-19/brand-profile.png). The bounded slice reports retain native fictitious-component reviews, contract evidence and their exact limitations; their earlier source receipts remain historical evidence for those heads.
- The [initial combined Files capture](context-release-2026-11-19/files-initial-capture.png) showed clipped glyphs in the preview title and Search label. One focused repetition of the unchanged case passed. Immediate and animation-settled captures both show the complete title/label; text and ancestor geometry were identical, without horizontal scrolling or structural clipping. The inspected Files capture above is that focused settled image. The initial capture anomaly's cause was not reproduced; no application change or assertion relaxation was made. Temporary geometry diagnostics were removed and the final source digest reverified.

The first Brand assets hosted failure reproduced a Cost disclosure-helper race. Its final-open-state fix changes only the helper and retains the application/assertions; every Cost browser suite passes in this combined run. A later existing Skills filechooser timeout was not reproduced in eight unchanged local repetitions; the case also passes in this combined run. Its failed hosted shard was retried once after the other seven passed. Fresh combined-head hosted CI remains required.

## Merge and acceptance

The destination is `esconsulting-io/agentflow-standalone-app:main`. This candidate must wait for Chat #102's own normal merge, dev deployment and hosted acceptance lease to finish. Verify the actual final main and proposed merge tree against this tested source. Any additional application/dependency change requires integration and relevant checks before release. Use current-head hosted checks/review and normal expected-head merge, followed by the existing ES dev deployment and read-only route/asset verification. The feature review PRs remain separate evidence; this is one combined release, not a merge of children into temporary feature parents.

ES-961/ES-962 and the broader behavior approvals remain open. Memory SDK/Python alignment, the five parked Knowledge Base outcomes, ingestion/retrieval and other outstanding non-infrastructure work are not completed by this release. Real provider acceptance remains deferred. The browser HTTP/Auth0 services and capture data are synthetic; there was no real personal/tenant data mutation, upload/deletion, website fetch, regeneration/provider/model invocation, credential entry, original uncertain-creation replay, SDK publication, infrastructure or shared environment change.
