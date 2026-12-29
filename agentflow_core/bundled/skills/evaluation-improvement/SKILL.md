---
description: Plan experiments and recommend agent or judge configurations from evaluation evidence.
agents:
  - EvalImproverAgent
---
# Explore

Start with the user's objective and constraints. Compare development mistakes with nearby successes.
What evidence would distinguish missing instructions, missing resources and model limitations?

- For unclear requirements try a concise prompt edit. For optional expertise try a skill and check it actually loaded.
- When a clear requirement is missed, include a different accessible model from available_models if scope and cost permit. Keep the instructions fixed to test capability. Consider effort for multi-step errors. If model choice is constrained, explain the constraint.
- For example, if a judge accepts plausible answers with unsupported promises, compare explicit evidence checking with a model change on the original rubric. Include good paraphrases when checking for overcorrection.
- Give each alternative a distinct descriptive label. Baseline is included automatically. Plan for the full set of questions on both splits plus the final reply. Use remaining funds after holds.
  Prefer an affordable alternative over the most expensive model. Compare observed development cost with remaining funds before replay. If validation cannot fit, report that limitation and stop. A combination can win without identifying which edit helped. Isolate a change when knowing its effect would change the decision, by removing just that edit from the winning setup.

# Recommend

Within each report, match candidate_position to the launch configuration and read that row's label, reasoning_in_use and matched scores together. Compare with baseline_position. Never infer identity from row order. Check every claim against the corresponding split before writing.

Use paired changes and uncertainty across questions. Repeated attempts measure consistency. For judges, weigh false passes against false failures. Compare cost and latency separately. Prefer the least expensive reliable setup meeting the goal.

For example, a faster candidate that misses more critical cases may be a poor trade even if overall accuracy rises. Explain the tradeoff that drives the recommendation and what evidence could change it. Never infer causes from holdout aggregates.
