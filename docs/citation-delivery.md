# Citation delivery

The agent produces AgentFlow's canonical citation markup. Citation handle expansion and authorization happen
before delivery. Saved conversation content and web-chat responses retain that markup; a destination adapter
renders a separate copy for its client. Rendering does not instruct the model to respond for a particular channel.

For example, `<cite type="web" url="https://example.com/report" title="Report"></cite>` becomes
`[Report](https://example.com/report)` in Slack's Markdown text, `<https://example.com/report|Report>` in a Block Kit
`mrkdwn` field, and `Report` in a `plain_text` field or notification fallback. Citations in Markdown code literals
remain literal; backticks have no special meaning in a plain-text field. File, KB and Wiki citations without a safe
HTTP(S) URL display their source label. Rendering creates no public source URLs and grants no additional access.

## Shared parser and destination formatters

`agentflow_core/citations/rendering.py` owns incremental recognition, code-literal state, source labels and HTTP(S)
link eligibility. `CitationTextRenderer` accepts a formatter from `CitationDisplay(label, url)` to destination text.
The URL is `None` for private locators, non-HTTP(S) URLs and URLs with credentials or whitespace. Labels use citation
body text, then title/file/name/source name, then an eligible URL, then `Source`.

`agentflow_core/slack/citations.py` owns Slack link syntax, escaping and the choice to preserve code literals. Another
destination, such as Teams, can supply its own formatter without copying the parser. This does not change Teams
transport, native cards, or its current delivery behavior.

Each text field is rendered once using its declared format. `SlackStreamSink.append` receives canonical deltas;
`render_slack_response` constructs a completed `SlackRenderedResponse` that `finish_rendered` sends without parsing
again. `markdown_text_block` wraps already-rendered Markdown. Saved-file delivery renders its prose and plain-text
fallback separately. Stream fallback sends only the rendered suffix that Slack has not acknowledged.

## Streaming and malformed markup

One renderer belongs to one text stream. Call `feed(delta)` for successive deltas and `feed("", final=True)` at
completion. A completed response uses the same parser with `final=True`.

Waiting for an incomplete opener is bounded by `MAX_CITE_OPENER_CHARS` (8192 characters); waiting for citation bodies by `MAX_CITE_BODY_CHARS` (8192),
plus at most six characters that may begin `</cite>`. The body is accumulated once and only that possible closing-tag
prefix is rescanned. Overlong markup is released literally with angle brackets escaped, allowing the following
answer to continue before generation finishes. At completion, unfinished markup is also released literally; the
remainder of an answer is never turned into a citation label because its closing tag is missing.

## Regression coverage

- Shared parser tests protect non-Slack formatting, exact body-limit boundaries, unfinished-tag recovery and
  equivalence between completed and chunked input.
- Slack sink tests protect readable links across split boundaries and SDK/HTTP/fallback paths, code literals,
  mentions, rejected locators, declared Block Kit text formats and plain-text notification fallback.
- The bridge's terminal-only response test protects canonical return content while checking Slack delivery;
  saved-file retry coverage checks rendered prose and plain-text fallback on the actual delivery worker.
- Mutations prove that the tests detect citation bypass, rejected-URL disclosure, unbounded body waiting,
  Markdown handling in plain-text fields and fallback derived from already-formatted blocks.
