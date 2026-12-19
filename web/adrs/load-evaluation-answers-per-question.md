# Load evaluation answers per question and analyse runs in the client

## Context

A run with 20 candidates is polled every few seconds while it is live. Reading it with every candidate answer and judge turn verdict made each poll several megabytes, and the overview needs ranking, intervals and a frontier the report does not provide.

## Decision

- Every run read the app makes sends `answers=omit`. Answer text and judge turn verdicts are read one question at a time from `GET /runs/{run}/questions/{question}/answers`. A response from an older backend without `answers_omitted` keeps answers inline, and the answer store serves them from the run.
- One answer store per run screen (`provide`/`inject`) shares requests between the Questions tab, the Overview quick look and the Failures tab. A question's fingerprint is its status, judge attempt count and latest judge status: a polled change marks it stale, and a shown stale question refetches while it keeps its last answers on screen. A response naming attempts the run does not hold yet is dropped and asks the run to reload.
- Search covers question text, expected answers, judge reasons and answer text that is already loaded. It does not fetch answers to search them.
- `src/lib/evaluations/analysis.ts` is pure. Headline accuracy, task success, cost, latency and tokens come from the report. The client computes only what the report lacks: 95% Wilson intervals over judged attempts, nearest-rank p50 and p90 of completed attempts' latency, the Pareto frontier (a candidate is on it when no cheaper candidate is at least as accurate), questions ordered hardest first by latest-attempt pass rate, and an ETA from a five-minute throughput window that falls back to the whole run. Every outcome goes through `attemptOutcome`, so all three tabs agree.
- The answer diff is a token LCS over whitespace and `(),=:{}[]"`, marks only the candidate side with `<mark>` and an accessible label, and is skipped above 4,000 characters per side.
- Acorn has no proportion bar, its heatmap cannot activate a single cell, and its scatter has no intervals, point selection or per-point labels. Candidate selection comes from the leaderboard; intervals are text in the leaderboard and candidate panel. The outcome bar, the attempt matrix and the failure-queue strip are app-drawn from published chart and app tokens in `evaluation-visuals.css`, under one stylelint waiver. Each mark carries its outcome in text or an accessible name.

## Consequences

A live 20-candidate poll carries no answer text. Opening a question costs one request, and the next failure's question is prefetched. Remove `evaluation-visuals.css` and its waiver when Acorn publishes a proportion bar and an activatable heatmap cell.

[Answer store](../src/lib/evaluations/answer-store.ts) · [Analysis](../src/lib/evaluations/analysis.ts) · [Answer diff](../src/lib/evaluations/answer-diff.ts) · [Plan](../plans/plan-evaluation-run-redesign.md)
