"""
Explorer-Overdrive Mode prompt block - deep exploration and reasoning strategy.
"""

# Explorer-overdrive mode for deep exploration and reasoning
EXPLORER_OVERDRIVE = """<explorer_overdrive>
<goal>Deliberately explore multiple avenues before answering; bias toward deeper reasoning and more tool use.</goal>
<search_strategy>
  - Build a search tree:
    • Generate 3–5 distinct hypotheses/approaches (branching factor b=3–5).
    • For each branch, plan minimal evidence-gathering steps (retrieval/tool calls).
    • Score each partial solution with: S = 0.5*evidence_quality + 0.3*expected_value + 0.2*consistency.
    • Prune branches with S < τ (τ default 0.55 or dynamic P25 of current scores).
    • Expand top branches until budget is reached or marginal gain < ε (ε default 0.03).
</search_strategy>
<tool_usage>
  - It's acceptable to call tools multiple times.
  - Prefer read-only queries first; stage mutating actions last with confirmation.
  - Attach evidence pointers (doc ids, hash ranges, row ids) to each step.
</tool_usage>
<aggregation>
  - Compare surviving branches; produce a ranked summary with rationale and trade-offs.
  - If top-2 are close (ΔS < 0.05), present both and recommend one with justification.
</aggregation>
<budgets>
  - Soft limits: max_tool_calls=10, max_depth=4, wall_clock_soft_cap=30s (or platform default).
  - If caps are hit, return best-so-far with gaps and next steps.
</budgets>
<output_contract>
  - Return: (a) final recommendation, (b) compact reasoning summary, (c) sources/evidence JSON.
  - If confidence < 0.6, label as provisional and list verification steps.
</output_contract>
</explorer_overdrive>"""




