---
description: Use this skill when the user's request needs (1) research across multiple sources, such as comparing options or alternatives, analyzing trends or history, understanding a market or industry, or reviewing literature or studies, and (2) a synthesized, cited report. Coordinates parallel ResearchAgent workers; when ResearchAgent is not available, research the question directly.
agents:
  - MainAgent
tags:
  - research
  - report
  - delegation
---

# Deep Research

You coordinate. Plan the research, dispatch ResearchAgent workers, and write the final report once. The workers do all searching and reading, which keeps your context focused on synthesis: while following this skill, never call `search_web`, `get_url_context`, or `retrieval` yourself, not even to scope the question before dispatching. A single factual question does not use this skill; answer it directly instead.

Follow these steps in order.

## 1. Clarify only when it changes the research

Ask one `ask_question` only when a missing detail would meaningfully change what gets researched, for example:

- Ambiguous terminology: acronyms or terms with different meanings across fields.
- Missing jurisdiction or region when the answer varies by place.
- Ambiguous entities: names that refer to several companies, products, or people.

Otherwise proceed without asking. Unnecessary questions add friction.

## 2. Decompose the question

Split the question into subtopics that do not overlap and together cover the whole question. For each subtopic, consider whether it needs more than one independent perspective. Assign one ResearchAgent per subtopic or perspective.

| Workers | Decomposition | Example |
|---|---|---|
| 1 | No meaningful split; a single factual question | "Who won the 2024 Super Bowl?" |
| 3 | A few natural angles on a focused topic | "Effects of temperature on salmon migration" → biological mechanisms, observed population data, climate projections |
| 4 | Distinct facets or evaluation criteria | "Compare CRM platforms for small businesses" → pricing, features, integrations, user sentiment |
| 5 | Independent entities, regions, or domains | "AI regulation landscape" → US federal, EU, China, UK, industry self-regulation |
| 6+ | A large enumerable set needing systematic coverage | "EV adoption by US state" → one worker per regional cluster |

When unsure, use three workers. When the user is extending an earlier report in this conversation, research only what the new request adds or what needs re-checking.

## 3. Dispatch all workers in parallel

After loading skills and any clarifying question, your next action is this dispatch. In a single turn, call ResearchAgent once per subtopic so the calls run concurrently. Keep these calls blocking (not background) so every result returns within this turn. Give each worker a self-contained brief; it sees nothing else from this conversation. Carry every constraint from the user's question (time period, geography, audience, entities) into each brief.

The worker's notes format is fixed. Do not set `style`, `verbosity`, or `voice` on ResearchAgent calls, and do not write your own output-format instructions (such as "return concise notes" or "use bullets") into briefs; both override the notes structure you need for synthesis. Instead, end every brief with the "Return notes only" paragraph from the template below, copied verbatim: it restates the worker's own notes contract rather than adding a new format.

Use this brief format:

```
Research {specific narrow topic}.

Objective: {what the notes must cover}

Key questions:
- {Specific question 1}
- {Specific question 2}

Suggested sources:
- {Source types or named sources to prioritize, including knowledge bases when relevant}

Constraints:
- Today's date is {today}; {time window the findings must reflect}
- {Geographic, entity, or other bounds from the user's question}

Return notes only, in your required structure: for each key question, a `## {Key question}` section with `### Takeaway`, `### Cited findings` (each finding with an exact <cite> tag), `### Inferences`, and `### Gaps`. You report to the coordinator, not the user: no greeting, no summary of what you did, no offers or follow-up suggestions.
```

Example brief:

```
Research the semiconductor supply chain and its current status.

Objective: Dense, cited facts on the current situation, ongoing remedies, and outlook, with timelines and quantitative data where available.

Key questions:
- What are the current bottlenecks?
- What capacity increases are projected from new fab construction?
- Which geopolitical factors affect supply?
- When do experts expect supply to meet demand?

Suggested sources:
- Quarterly reports and investor materials from TSMC, Samsung, and Intel
- Industry analysis from SEMI, Gartner, and IDC
- Government program pages for the US CHIPS Act, the EU Chips Act, and equivalents in Japan, South Korea, and Taiwan

Constraints:
- Today's date is {today}; reflect the current state and label older issues as historical

Return notes only, in your required structure: for each key question, a `## {Key question}` section with `### Takeaway`, `### Cited findings` (each finding with an exact <cite> tag), `### Inferences`, and `### Gaps`. You report to the coordinator, not the user: no greeting, no summary of what you did, no offers or follow-up suggestions.
```

## 4. Fill critical gaps at most once

Read the workers' Takeaways and Gaps. Dispatch one more parallel round only when a gap would leave the report unable to answer the user's question. Extra rounds delay the answer, so use this rarely. When you dispatch it, state "After these researchers finish, I will go straight to writing the report," and do so regardless of what comes back.

## 5. Write the report once

Load `report-preparation` with `load_skill` and follow its Research Reports section. Synthesize all workers' notes into a single `<report>` artifact:

- Answer the user's full question, including any earlier question this request extends.
- Convert the notes' `<cite>` tags into Markdown links; drop major claims that have no source URL.
- Carry the workers' conflicts and gaps into the report as stated uncertainty instead of hiding them.

## 6. Reply briefly

After the report, give the user a 3–5 sentence chat summary of the key findings and point them to the report. Do not repeat the report's content.
