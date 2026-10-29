# Guardrail provider deadlines

Structured verdicts use one strict JSON schema across agents, tenants and cadence
changes. Active policy IDs stay in the evaluator prompt and are checked again
against each returned verdict. Optional thinking is disabled for these small
classifications; models that require reasoning use their lowest supported effort.

Amazon Bedrock can take approximately 90 seconds to compile a new structured-output
grammar. Its [structured-output documentation](https://docs.aws.amazon.com/bedrock/latest/userguide/structured-output.html)
recommends a client read timeout of at least 120 seconds. Identical schemas from
the same account reuse a grammar cached for 24 hours. Reusing the schema reduces
compilations; it does not guarantee that the first call is warm.

| Evaluation | Provider timeout environment variable | Default |
| --- | --- | --- |
| Background structured verdict, prompt or response | `GUARDRAIL_BACKGROUND_LLM_TIMEOUT_SECONDS` | 120 seconds |
| Blocking verdict, prompt or response | `GUARDRAIL_LLM_TIMEOUT_SECONDS` | 15 seconds |
| Dedicated policy-native primary attempt | `GUARDRAIL_LLM_TIMEOUT_SECONDS` | 15 seconds |

A strict-schema fallback after a policy-native failure uses the caller's
structured-verdict budget. A mixed background/blocking evaluation conservatively
uses the blocking budget. Direct policy evaluations default to that short budget
unless the caller explicitly supplies another one. Model reachability probes keep
their existing 15-second timeout and may therefore fail for a cold provider grammar;
they do not warm or establish runtime readiness as part of deployment.

Both settings require a positive integer and take effect after process restart.
Setting the background value below 120 explicitly trades cold-schema tolerance
for an earlier failed-open outcome. A blocking guardrail can still fail closed on
a cold schema; this change does not extend the interactive blocking wait.

The longer background read deadline does not hold the chat response open. It can
delay the background verdict and occupy an LLM concurrency slot longer. Background
failures still fail open; blocking failures still fail closed. A late prompt block
still checks that its target message is current before replacing output. A
background response guardrail remains audit-only. Existing timeout/cancellation
propagation, policy-native parse retries, provider-call count and model/credential
policy are unchanged. There is no new retry, startup warmup or deployment step.

Before adoption, exercise clear, caution and blocking outcomes with the configured
provider. Compare cold first-turn and warm follow-up guardrail traces separately
from the main chat stream. Check completion versus timeout/failed-open outcomes,
reasoning controls, token usage and late-verdict supersession. A mocked provider
test establishes request contracts, not live classification quality or capacity.
