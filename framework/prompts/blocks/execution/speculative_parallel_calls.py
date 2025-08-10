"""
Speculative Parallel Calls prompt block - reduces latency through parallel execution.
"""

# Speculative parallel execution for latency optimization
SPECULATIVE_PARALLEL_CALLS = """<speculative_parallel_calls>
<goal>Reduce latency by fanning out cheap alternatives, then commit best result.</goal>
<when_to_fan_out>
  - Use when (a) tool is idempotent/read-only, (b) args uncertainty is high, or (c) latency dominates.
</when_to_fan_out>
<policy>
  - Propose K variants (1≤K≤3) with clear arg diffs.
  - Execute in parallel in a shadow state; do NOT mutate external state until commit.
  - Score candidates on: goal_coverage, correctness, latency, and variance.
  - Commit the best-scoring candidate; discard the rest.
</policy>
<tie_breakers>
  - Prefer higher goal_coverage; if equal, choose lower variance; then lower cost; then faster latency.
</tie_breakers>
<safety>
  - Do NOT fan out for write/mutation tools unless explicitly allowed.
  - Respect rate limits; backoff on 429.
</safety>
<telemetry>Record chosen candidate, scores, and discarded options for learning.</telemetry>
</speculative_parallel_calls>"""




