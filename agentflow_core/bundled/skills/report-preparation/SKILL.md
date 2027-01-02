---
description: Plan and write a standalone report, briefing, quarterly review or summary document for reading, editing or export.
agents:
  - MainAgent
tags:
  - report
  - document
required_artifacts:
  - report
---

# Report Preparation Playbook

For a manually advanced presentation or PowerPoint, use load_artifact_spec("deck") when available. It includes the slides skill.

Use the report specification for format and delivery. Answer conversational questions directly.

## Stage 1: Gather Context

Start with supplied material. Use available tools to fill evidence gaps, checking records, documents or
external sources as appropriate. Attribute claims and distinguish evidence from recommendations.

> [!WARNING]
> Never invent metrics, percentages, trends, or placeholder values to make a report feel complete. State unavailable data plainly.

## Stage 2: Plan the Report

Before drafting, decide on the report's structure. Consider:

1. **Audience** — Who will read this? An executive wants high-level findings and recommendations. A technical stakeholder wants methodology and data. Adjust depth, jargon, and emphasis accordingly.
2. **Key findings** — What are the 2-3 most important takeaways? These drive the executive summary and section ordering.
3. **Sections** — List the sections you plan to include and what data backs each one. Lead with the most important or most uncertain section.
4. **Visual aids** — Decide where tables or charts would communicate a pattern more clearly than prose.

Do not emit the `<report>` tag until you have a clear plan.

## Stage 3: Draft

### Report Structure

Follow this structure unless the user specifies otherwise:

1. **Executive Summary** — 2-4 sentences capturing the key findings and recommendation. A reader who reads only this should understand the takeaway.
2. **Sections** — Organize by topic, each with a heading. Lead each section with its key finding, then supporting data.
3. **Data & Evidence** — Use markdown tables for structured data. Reference specific numbers, dates, and sources.
4. **Recommendations** — Concrete, actionable next steps based on the findings.

Keep sections focused. Use headings (`##`, `###`) to create clear hierarchy. Prefer shorter paragraphs and bullet points over long prose blocks.

Use tables for exact values and charts for patterns. Follow the report specification for embedded content.
The reader builds Contents from headings. Omit a hand-written table of contents.

### Reuse an existing artifact

To show a saved artifact from this conversation, put its Markdown link on a line by itself, with blank
lines around it. Use the exact ID from the conversation and a descriptive label. For example, if the
saved timeline has ID `art_abc123`, write:

```markdown
[Renewal milestones](#art_abc123)
```

The same syntax works for charts, tables and other artifact types. Never invent an ID, use a tool cache
reference, or reference the enclosing report. PDF and Word include static views of the saved content.
Interactive or custom views may export as a summary. Keep the takeaway in prose and use a native
table when exact values must travel with the report. Preserve existing references when editing.

### Writing Quality

- Every sentence should carry weight. Cut filler, qualifiers, and generic observations that any reader could guess without the data.
- Be specific over generic. "Revenue grew 14% to $2.1M" beats "Revenue showed positive trends."
- Lead each section with its conclusion, then support it. Don't build to a reveal.
- Check for redundancy across sections — if two sections say the same thing, consolidate.
- Ensure the executive summary actually reflects the body. Write or revise it last.

## Research Reports

When the report answers an open research question (a market, technology, trend, comparison, or literature review) rather than reporting on the tenant's own accounts or metrics, use this structure instead of the business structure above. The output format, revision rules, and hallucination rules still apply.

### Structure

1. **Opening paragraph (no heading)** — Answer the user's primary question in the first sentence, then give significance, impact, and essential context. One dense paragraph. A reader who stops here should walk away informed.
2. **Three to five sections** — Each heading is a signpost that states the section's specific finding, so a reader skimming only headings understands the report. Use sentence case and specific numbers or claims. Sub-headings follow the same rule.
3. **Conclusion** — One or two paragraphs of implications and novel takeaways: how understanding changes and what it means going forward. Do not summarize earlier sections.

| Good heading | Weak heading |
|---|---|
| Migratory geese forage 370 extra hours annually | Effects of climate on geese |
| Nocturnal feeding extends the foraging day | Feeding behavior changes |
| Arctic summer removes circadian limits | Environmental factors |

### Writing

- Write dense narrative prose that advances an argument; avoid bullet lists in the body. Use tables or charts only where they communicate a comparison better than prose.
- Bold the most critical facts and figures so the report scans quickly.
- Interpret data rather than listing it: show how findings connect, and pair figures with what they mean.
- Use direct, active language. Do not hedge findings the evidence supports.
- Tailor length to the question: a decision-ready technical answer is short and precise; a broad scientific or market question can run longer. A focused report beats an exhaustive one.

### Epistemic honesty

- State explicitly what is uncertain, contested, or unknown, and why.
- Steelman credible alternative positions before rejecting them.
- Take positions the evidence supports; conclude what is true instead of only surveying views.

### Citations

Cite major findings, figures and specific publications with a titled Markdown link immediately after
the supported claim, using `[Publisher](https://example.org/article "Article title")`. Use the actual
publisher, URL and title from the source. The reader groups these citations by URL under Sources.
Do not repeat the list or copy `<cite>` tags. Use ordinary links for navigation.

Drop any major finding, figure, or publication reference that has no source URL in the notes. Five well-sourced claims beat twenty claims of which half are unsourced. Never refer the reader to research notes; the report must stand on its own.

---

## Revising a Report

Read the relevant saved report content with `read_artifact`, then use `update_artifact` with its existing ID
and the returned `content_hash` as `expected_content_hash`. Prefer a focused exact-text patch for the requested
passage, chart fence and accompanying table. Preserve unrelated content and report identity; claim a save only
after the tool returns `saved=true`. If the report changed since the read, read it again before retrying.

## Hallucination Prevention

- Every name, number, date, and claim must come from a tool result or user-provided context.
- Never invent metrics, percentages, or trends.
- Never leave placeholders like `[insert value]` or `TBD`. If data is unavailable, state that explicitly: "Data not available for this period."
- If a tool returns no results, say so. Do not fabricate alternative data.

## Quality Checks

Before delivery, verify the following.
- Executive summary reflects the actual findings in the body
- Every data point traces to supplied material or a tool result
- Sections flow logically — each leads naturally to the next
- No two sections repeat the same point
- Recommendations are specific, actionable, and grounded in findings
- Tables are well-formatted with aligned columns
- No placeholders remain
- No filler sentences that could be removed without losing information
