# Repeated evaluations

`POST /api/v1/evals/runs` and its preflight accept `trials_per_question`, a strict integer from 1 to 5 (default 1). More than one requires a positive shared USD run cap. The 1,000 question/configuration sample limit includes repetitions. Preflight includes repetitions in both candidate and judge slots.

Each saved case is frozen once. Its repetitions occupy adjacent positions with fresh question, candidate-attempt, conversation and environment-attempt identities. Position is `question_index * trials_per_question + repetition_index`. The count is durable on the run; migration 0456 backfills older Agent Lab repeated runs from their saved count. Copying a run snapshots its base cases once, then applies the requested repetition count.

For repeated runs, the response's `repetition_summary` is authoritative and performs no additional database or provider calls. Single-execution runs return null and retain the existing report path. It includes per-question/configuration pass frequency, first-attempt scoring coverage, recovered slots, and measured cost/time distributions. Configuration accuracy is the mean of complete suite-repetition accuracies; its sample SD uses `n - 1`. Cost/time spreads use complete suite-repetition means. A missing measure is excluded with its sample count retained. One observation has no sample SD; equal observations have a genuine zero SD.

Retries and re-judges never add observations or replace initial observations. Recovery is shown separately from first-attempt variability. The ordinary report continues to show current/recovered outcomes and all execution spend. Turning on variability switches the comparison to the first-attempt summaries.

The 95% accuracy interval uses Hoeffding's bound across question means, with independent questions as its denominator. It is distinct from run-to-run SD and is unavailable until every planned first attempt is scored. No cost/time confidence interval is claimed. SD chart whiskers are clipped at valid accuracy and nonnegative cost/time boundaries; zero-width whiskers remain valid. Small repetition counts are descriptive and do not establish reliability.

Regression coverage protects suite-level versus pooled binary SD, one-sample versus zero spread, missing measurements, retry/re-judge recovery, independent-question confidence, strict count/cap validation, fresh durable execution slots, and copying repeated runs without multiplying repetitions twice.

The database rejects a Lab link whose repetition count disagrees with the run. This migration is marked incompatible with old repeated-run writers: pause repeated Lab creation until all application writers are upgraded. Ordinary old writers retain the default count of one.

Migration downgrade refuses to remove the count while repeated runs exist, because that would destroy sample identity. Release Core, SDK contracts and host interval-field readers together; publication, consumer pinning and deployment are separate delivery steps.
