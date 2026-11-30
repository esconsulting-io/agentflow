# Repeated Lab evaluation trials

Run settings offer one to five trials per question, defaulting to one. Selecting a count never starts work.
The explicit comparison or validation action queues each trial as a fresh question and candidate/judge attempt
in the existing evaluation job. All calls, including retries, share the positive run budget. Repeated runs are
limited to 1,000 question/model samples, including the paired baseline. Larger requests fail before work is queued.

Trials retain configuration positions, frozen questions and held-out validation rules. Request replay does not add
samples. A retry replaces the latest evidence for its existing sample; it does not increase the statistical sample
count. Run Again copies the already-expanded question snapshots without multiplying them again. Promoting a
configuration retains every exact sample receipt and its trial count. The saved-agent check replays those same
samples and explicitly distinguishes sample counts from distinct question counts.

The report requires complete, versioned latest judgments, consistent paired judge contracts and the exact repeated
question layout. Missing or failed evidence cannot be silently dropped. Duplicate question groups cannot establish
independent question evidence. Incomplete or incomparable runs show no significance claim.

The displayed mean pass rate and 95% Wilson range summarize sample outcomes. The range is descriptive: repetitions
and heterogeneous questions do not establish independent, identically distributed trials. The paired sign test
compares each distinct question's mean pass outcome against its baseline, excludes ties and uses the exact two-sided
binomial probability. Its p-value is Bonferroni-adjusted for the compared configurations. Repeating one question does
not increase the number of independent questions. A positive result below 0.05 is labeled significant improvement;
otherwise the UI says not significant. This is exploratory evidence under question-independence assumptions, not
proof of hosted product quality. It does not replace the existing held-out, configuration and paired-improvement
promotion gates, or require users to select the automated conclusion.

Statistical definitions follow the [NIST sign test](https://www.itl.nist.gov/div898/software/dataplot/refman1/auxillar/signtest.htm)
and [NIST Wilson interval](https://www.itl.nist.gov/div898/handbook/prc/section2/prc241.htm) references.

Local qualification uses persisted PostgreSQL jobs and synthetic provider-result receipts, plus the actual comparison
component in Chromium. No paid models, hosted dataset updates or production runs are needed for these regressions.
