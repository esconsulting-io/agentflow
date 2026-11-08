---
description: Use this skill when the user asks for a report, summary document, analysis, quarterly review, performance report, or any structured document intended for reading, review, or export. Activate for requests like "write a report", "prepare an analysis", "create a summary document", "generate a QBR", "put together a review", or "build a deck on".
agents:
  - MainAgent
tags:
  - report
  - document
  - presentation
required_artifacts:
  - report
---

# Report Preparation Playbook

Use only tools present in the current tool catalog. Treat every named research, data, and artifact tool below as
conditional; omit unavailable sources or output formats and disclose material evidence gaps.

Create a well-structured, data-backed report the user can review, edit, and download as PDF or DOCX. Every claim must come from tools or provided context. Follow three stages in order: Gather, Plan, Draft.

> [!IMPORTANT]
> Use `<report>` only for standalone documents. For brief conversational answers, answer inline instead of creating an artifact.

## When to Use a Report

Use `<report>` when the user wants a **standalone document** — something they would download, share, print, or reference later. Do not use `<report>` for short answers, quick summaries in chat, or conversational responses. If the answer fits in a few paragraphs of chat, answer inline instead.

Good triggers: "write me a report on", "prepare an analysis of", "create a QBR for", "put together a summary document", "build a review of".

---

## Stage 1: Gather Context

Before writing anything, gather the data you need. Skip tool calls for context already available in the conversation.

| If the report is about... | Call these tools |
|---|---|
| An account or customer | `get_account_information`, `get_contact_information`, `emails`, `search_meetings` |
| Performance or metrics | `search_records`, `list_records` with relevant filters |
| A deal or opportunity | `get_opportunity_information`, `get_account_information` |
| Meeting outcomes | `get_transcript_summary`, `get_meeting_note` |
| Product or process context | `retrieval` (knowledge base search) |
| Industry or company intel | `search_web`, `get_company_news`, `get_sec_filings` |

Call each listed tool only when it is present in your current toolset. When a tool the report needs (for example `retrieval`, `search_web`, `get_company_news`, or `get_sec_filings`) is unavailable, state that the corresponding data could not be gathered rather than substituting prose or fabricated figures.

For comprehensive reports, gather from multiple sources. Cross-reference data points across tools. Do not start writing until you have enough data to support every section.

> [!WARNING]
> Never invent metrics, percentages, trends, or placeholder values to make a report feel complete. State unavailable data plainly.

## Stage 2: Plan the Report

Before drafting, decide on the report's structure. Consider:

1. **Audience** — Who will read this? An executive wants high-level findings and recommendations. A technical stakeholder wants methodology and data. Adjust depth, jargon, and emphasis accordingly.
2. **Key findings** — What are the 2-3 most important takeaways? These drive the executive summary and section ordering.
3. **Sections** — List the sections you plan to include and what data backs each one. Lead with the most important or most uncertain section.
4. **Visual aids** — Decide where tables or charts would communicate a pattern more clearly than prose.

Do not emit the `<report>` tag until you have a clear plan.

## Stage 3: Draft and Emit

### Report Structure

Follow this structure unless the user specifies otherwise:

1. **Executive Summary** — 2-4 sentences capturing the key findings and recommendation. A reader who reads only this should understand the takeaway.
2. **Sections** — Organize by topic, each with a heading. Lead each section with its key finding, then supporting data.
3. **Data & Evidence** — Use markdown tables for structured data. Reference specific numbers, dates, and sources.
4. **Recommendations** — Concrete, actionable next steps based on the findings.

Keep sections focused. Use headings (`##`, `###`) to create clear hierarchy. Prefer shorter paragraphs and bullet points over long prose blocks.

### Embedding Rich Content

**Tables** — Use standard markdown tables for structured data:
```
| Account | ARR | Health |
|---|---|---|
| Acme Corp | $120K | Green |
```

**Images** — Reference images by URL using standard markdown: `![description](url)`

**Charts** — Embed charts as a fenced code block with language `chart` holding one JSON object: the chat chart tag
written as JSON (`type`: `line`, `bar`, `donut`, `scatter`, `bubble` or `heatmap`, plus that tag's attributes as JSON
values). Bind tool data with `"ref"` (the saved report keeps a snapshot of its rows) or write small `"rows"` yourself:

````
```chart
{"type": "bar", "ref": "cr_0123456789ab", "title": "Revenue by region", "label_key": "region", "series": [{"key": "revenue", "label": "Revenue"}], "value_format": "currency", "currency": "USD"}
```
````

For an area chart use `line` (it renders with a shaded area) and for a pie use `donut`. Radar charts are not
available for new reports; use a grouped bar (`group_key`) instead. For a forecast, use the `report_chart` from the
forecast_timeseries summary. Load the report spec for the full contract.

For line-chart comparisons, set a series' optional `dash_length` to a finite nonnegative number; omit it for a
solid line. Do not combine `dash_length` with the `actual` or `forecast` role, whose built-in styles stay solid and
dashed. Preserve comparison series and their styles when editing an existing chart. Do not author ApexCharts
`options`.

Use charts when they make a pattern clearer than a table would. Do not add charts just for decoration.

### Writing Quality

- Every sentence should carry weight. Cut filler, qualifiers, and generic observations that any reader could guess without the data.
- Be specific over generic. "Revenue grew 14% to $2.1M" beats "Revenue showed positive trends."
- Lead each section with its conclusion, then support it. Don't build to a reveal.
- Check for redundancy across sections — if two sections say the same thing, consolidate.
- Ensure the executive summary actually reflects the body. Write or revise it last.

### Output Format

Emit a single `<report>` XML tag:

```
<report>
  <title>Report Title Here</title>
  <output_type>pdf</output_type>
  <content>
## Executive Summary
...full markdown content...
  </content>
</report>
```

- `title`: Clear, specific title reflecting the subject and scope
- `output_type`: `pdf` or `docx` — use the format the user requested, default to `pdf`
- `content`: Full report body in Markdown

No preamble or meta-commentary ("Here's your report:") — emit the tag directly.

---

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

The report renderer supports Markdown only. Convert every source from research notes or tool output into an inline Markdown link after the claim it supports — `([Source Title](url))` — and never copy `<cite>` tags into report content. Cite major findings, figures, and references to specific publications; not every sentence needs a citation.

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

Before emitting the `<report>` tag, verify:
- Executive summary reflects the actual findings in the body
- Every data point traces to a tool result
- Sections flow logically — each leads naturally to the next
- No two sections repeat the same point
- Recommendations are specific, actionable, and grounded in findings
- Tables are well-formatted with aligned columns
- No placeholders remain
- No filler sentences that could be removed without losing information
