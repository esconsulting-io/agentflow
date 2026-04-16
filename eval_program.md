# AgentFlow Eval Program

Autonomous evaluation loop for optimizing agent latency without sacrificing response quality. Inspired by Karpathy's autoresearch.

## Objective

**Minimize latency conditional on quality >= threshold.**

A change is **kept** only if quality is maintained AND latency improves. Improvements auto-open a draft PR for async review.

## Setup

Before starting experiments:

1. Verify **agentflow server is running** on port 8000
2. Prefer **M2M eval auth** with `EVAL_AUTH_MODE=m2m` and `EVAL_M2M_*` credentials. Use `DEV_AUTH_BYPASS=true` only for explicit local debugging.
3. Verify **core API is running** / reachable for GraphQL tool calls
4. If using M2M replay, verify **INTERNAL_API_TOKEN** is set for GraphQL internal proxy auth. If using user-token replay, verify `GRAPHQL_DEFAULT_BEARER_TOKEN` is not expired.
5. Create a fresh experiment branch: `git checkout -b autoresearch/<tag>`
6. Capture the baseline:
   ```bash
   ./scripts/eval/eval_baseline.sh
   ```

## Files you CAN modify

| File | What to try |
|------|-------------|
| `framework/prompts/blocks/capabilities/tool_guidance.py` | Wording changes, reordering rules, adding/removing guidance |
| `framework/prompts/blocks/capabilities/*.py` | Any prompt block content |
| `framework/prompts/registry.py` | Block ordering per agent, adding/removing blocks |
| `framework/prompts/templates.py` | Planning, reflection, refinement prompt templates |
| `config/settings.py` | Default model, temperature, max_turns, timeouts |
| `agents/*.py` | Sub-agent decorator configs (model, temperature, reasoning_effort) |

## Files you CANNOT modify

| File | Why |
|------|-----|
| `framework/agents/agent.py` | Core orchestration — structural changes break everything |
| `framework/agents/tool_executor.py` | Tool execution — same |
| `framework/streaming/artifact_middleware.py` | Stream processing — same |
| `framework/tools/result_cache.py` | Caching layer — same |
| `scripts/eval/*.py` | Evaluation tooling — modifying eval invalidates results |
| `scripts/eval/*.sh` | Eval scripts — same |
| Hosted CF eval datasets/scenarios | Benchmark source of truth — changing the test changes the metric |
| `tools/**/*.py` | Tool implementations — we're optimizing prompts, not tools |

## The experiment loop

LOOP FOREVER:

1. **Pick an experiment**: Choose one change to try (see Strategy below).

2. **Make the change**: Edit the file(s). Keep changes small — one idea per experiment.

3. **Commit**: `git commit -am "experiment: <short description>"`

4. **Evaluate**:
   ```bash
   ./scripts/eval/eval_loop.sh experiment
   ```
   This runs the full pipeline (run -> judge -> report) and returns:
   - Exit 0 = **KEEP** (also pushes to origin and opens/updates a draft PR)
   - Exit 1 = **DISCARD**

5. **If DISCARD**: `git reset --hard HEAD~1` to revert. Try something else.

6. **If KEEP**: The branch advances. Continue to the next experiment.

7. **Repeat** from step 1.

## Strategy guidance

**High-leverage experiments (try first):**
- Shorten verbose prompt blocks — fewer input tokens = faster
- Lower `reasoning_effort` on sub-agents that do simple lookups
- Try a faster/cheaper model variant for sub-agents
- Remove prompt blocks that don't contribute to the eval dataset tasks

**Lower-leverage (try after exhausting the above):**
- Reorder prompt blocks for better provider-side prompt caching
- Tune temperature (lower = more deterministic = sometimes fewer retries)
- Reduce max_turns if the agent converges before the limit

**Avoid:**
- Removing safety-critical blocks (error_handling, tool_guidance core rules)
- Changing tool implementations (out of scope)
- Making multiple changes at once (can't attribute cause)

## Interpreting results

The report prints a comparison table:

```
## experiment vs baseline  (4 turns, quality gate >= 0.6)

| Metric     | Baseline   | Experiment | Delta       |
|------------|------------|------------|-------------|
| Quality    | 0.750      | 0.740      |       -1.3% |
| Pass rate  | 100%       | 100%       |       +0.0% |
| Latency    | 30000ms    | 22000ms    |      -26.7% |
| Cost       | $0.0700  | $0.0520  |      -25.7% |

**Verdict:** KEEP — faster without quality loss
```

Decision rules:
- Quality drop > 5% = DISCARD (regardless of speed)
- Pass rate drop > 5% = DISCARD
- Quality held + faster = KEEP
- Quality held + same or slower = DISCARD

Experiment history accumulates in `tmp/evals/history.tsv`.

## NEVER STOP

Once the loop begins, do NOT pause to ask the human. The human might be asleep. Keep experimenting until manually stopped. If you run out of ideas, re-read the prompt blocks for new angles, try combining near-misses, or try more radical model/config changes. Each experiment takes ~3-5 minutes. You can run ~12-20 experiments per hour.
