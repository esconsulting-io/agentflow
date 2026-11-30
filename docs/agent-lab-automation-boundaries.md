# Agent Lab automation boundaries

The LAB-20 review combined several distinct workflows. Dataset copying and human annotation are implemented.
Production online sampling/evaluation, iterative automatic prompt search, and a dedicated dataset-wide pairwise
preference experiment remain unimplemented. Retain these as explicit product workflow boundaries rather than
reporting all requested capabilities complete or introducing another paid evaluation engine.

## Existing owners and consumers

| Workflow                   | Actual owner and consumer                                                                                     | Supported contract                                                                                                                                                                               |
| -------------------------- | ------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| Reviewed source to dataset | `agent_lab_datasets.py`, `evaluation_dataset_sources.py`, normal question-set writer; SPA message menu/drawer | Explicit copy of visible prompt with source identity/hash, current grants, revision fence and independent dataset retention. Hidden accepted input is not exported as a faithful replay.         |
| Human annotation           | Product judge review/label/agreement API and product CLI                                                      | Exact retained judge-attempt identity, reviewer revisions and calibration; no additional model calls.                                                                                            |
| Advisory answer comparison | `agent_lab_comparisons.py` route/service and SPA `AgentLabComparisonPanel.vue`                                | User consent to two blinded answer orders, retained inputs/rubric/model/reasoning and idempotent receipts. Two to six completed answers to one Lab prompt; disagreement makes no recommendation. |
| Configuration evaluation   | `agent_lab_evaluations.py`, `EvaluationRunService`, SPA `AgentLabEvaluationLoop.vue`                          | Frozen multi-turn questions, reference/fixture/tool policy, explicit positive run cap, current admission and retained candidate/judge attempts.                                                  |
| Repeated paired validation | Same product run owner and Lab validation/promotion contracts                                                 | One to five trials per question, bounded total samples, paired baseline and held-out validation. Statistical contrasts use retained per-answer verdicts.                                         |
| Suggested changes          | `agent_lab_recommendations.py`, durable recommendation jobs and SPA `AgentLabRecommendationPanel.vue`         | At most two proposals with retained evidence/provenance; reviewed edits, approval and candidate execution remain explicit actions. Auto mode is session recommendation behavior.                 |
| Saved-agent check          | `agent_lab_post_promotion.py`, SPA `AgentLabPostPromotionCheck.vue`                                           | Explicit fingerprint-bound request with a positive cap against retained validation samples; no production subscription.                                                                          |
| Programmatic experiment    | `scripts.eval.experiment` and product CLI                                                                     | Explicit consent, positive capped preflight and stable request key; retained existing-run comparison never starts paid work.                                                                     |

The advisory answer comparison does not verify source documents or execution evidence and cannot authorize
promotion. A two-answer use of that comparator is supported, but it is not a dataset-wide pairwise study. Repeated
paired pass/fail validation is also supported, but it is not a direct preference judgment between two answers.

## Reviewed retained features

**Online production sampling and evaluation.** No audited route, production completion consumer or SPA Lab request
defines an online sampling policy. A source answer's existence does not grant permission to retain another copy,
spend on a judge, or replay its tools. The existing dataset copy requires current source access and an explicit
destination. Its visible prompt intentionally omits hidden turn input. Automatically treating it as complete replay
evidence would change that contract. An online workflow needs an explicit sampling window/count, destination and
retention policy, current worker authority and tool-effects policy, evaluation objective/reference provenance,
consent and a shared positive cost cap before dispatch. None can be inferred from the current source receipt.

**Iterative automatic prompt search.** The analyst recommends changes; it does not own repeated paid search or
automatic deployment. Existing evaluation consumers require reviewed candidate configuration, frozen source and
judge identity, an explicit cap, and independent validation before promotion. A search loop additionally needs an
objective and allowed edit scope, training/held-out split, bounded iterations/candidates, stopping rule and retained
proposal-to-result lineage. Reusing source validation as the search objective would spend held-out evidence during
optimization. Automatically approving proposals would bypass the existing review and source-change boundaries.
The current manual proposal/evaluation sequence remains the supported consumer.

**Dedicated pairwise preference experiments.** The product run owner stores per-candidate answers and pointwise
judge attempts. Its regression and promotion consumers require those exact versioned verdicts. They have no
retained question-level pairwise judgment object, preference rubric/scoring contract, tie/abstention policy, paired
answer/configuration identity, or study-wide positional-bias aggregation. The current advisory comparator cannot
be relabelled as such evidence. A bounded implementation should use the existing run admission, budgeting,
question snapshots and durable jobs, while adding an explicit retained paired-judgment contract and consumer.
It must require consent and cap all extra judge calls, preserve both answer orders and tie/disagreement, and define
whether results are advisory or can influence promotion. No existing consumer supplies that decision.

## Verification scope

This assessment traces the current Lab request models, normal route/service/job paths, product experiment client,
and SPA comparison/recommendation/evaluation/post-promotion consumers. The bounded search for pairwise experiments,
prompt-search and online-evaluation policy found no corresponding contract in those owners. It does not infer a
feature from a label or claim exhaustive absence across unrelated integrations.

No runtime code, dataset, evaluation result, production enrollment, model call, budget policy or promotion behavior
was changed for this assessment. Runtime tests were not added: documentation of an intentionally unsupported
workflow has no new execution behavior to verify. Existing dataset, annotation, blinded comparison, proposals and
product evaluation contracts remain the implemented capabilities.
