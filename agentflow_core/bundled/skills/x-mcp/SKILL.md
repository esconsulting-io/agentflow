---
name: x-mcp
description: Search public X posts and news or count matching posts through assigned X MCP tools. Load before calling X MCP tools, especially for field selections, recent date windows, pagination, and invalid-request recovery.
agents:
  - MainAgent
tags:
  - research
  - social
---

# X MCP public research

Use the X MCP tools exposed to this agent. Tool names below are remote operation names; call the exact exposed name
(for example `mcp_x_api_search_news`). A skill does not install, assign, or authorize additional tools.
The hosted API server is `https://api.x.com/mcp`; `https://docs.x.com/mcp` searches documentation, not posts.

## Build the smallest useful request

- Send required arguments and only optional values needed for the user's question. Omit unused fields entirely;
  never fill dates, IDs, pagination tokens, or field selectors with empty strings, nulls, or guessed values.
- X's MCP schemas can describe a field selector as only `string`, without listing the API's allowed fields.
  That is not permission to invent fields. Prefer the default response; add fields only when verified for that
  specific endpoint. News, posts, users, and counts have different field vocabularies.
- Use the exact advertised wire type. The hosted MCP currently accepts comma-separated strings for field selectors;
  do not substitute the arrays shown in some HTTP API documentation. Use no spaces between selected field names.
- Copy IDs and pagination tokens from actual results. On the first page omit both `next_token` and
  `pagination_token`; on later pages supply only the one accepted by the selected operation, never both.
- Preserve the user's topic and time window. Do not broaden the query or silently replace a failed call with
  another source and present it as X evidence.

## Recent post counts

Use `get_posts_counts_recent` for matching post volumes within the last seven days. Start with:

```json
{"query":"(\"Brazil election\" OR \"Brazilian election\" OR eleição OR eleições)","granularity":"day"}
```

Omit `search_count.fields`. On 2026-10-21, X advertised this parameter but rejected
`start,end,tweet_count`; omitting it returned daily counts successfully. Do not try alternate spellings by guesswork.
Read the count keys actually returned rather than assuming `tweet_count` or `post_count`.

When an explicit interval is needed, supply UTC RFC 3339 `start_time` and `end_time` with `start_time < end_time`.
For “past N days”, subtract exactly N × 24 hours from the selected end time; do not round to midnight unless the user
asks for calendar days. Counts alone do not explain a spike; require separate evidence for causal explanations.
Calculate the interval at execution time, keep the start within the rolling seven-day window, and allow for indexing
delay at the end. Omit dates for the provider's default recent window. Never reuse dates copied from an example.
Granularity is exactly `minute`, `hour`, or `day`. The endpoint counts posts; it does not return post text or establish
sentiment, unique authors, unique voters, or election outcomes. Mark incomplete current-day buckets as partial.

## News search

Use `search_news` for X news stories, rather than individual public posts. Start with:

```json
{"query":"wildfire Brazil OR wildfires Brazil OR incêndio florestal Brasil OR queimadas Brasil","max_age_hours":168,"max_results":10}
```

Omit `news.fields` unless extra fields are needed. Supported selections documented on 2026-10-21 are
`id,name,summary,category,hook,keywords,disclaimer,updated_at,cluster_posts_results,contexts`.
For a compact explicit selection, use `"news.fields":"id,name,summary,updated_at"`.
Do not request post/article fields such as `text`, `created_at`, `content`, `url`, `author_id`, `media_keys`,
`entities`, or `article` in `news.fields`. A returned `url` can be used without requesting it as a field.
Use integer `max_results` from 1 to 100 and integer `max_age_hours` from 1 to 720; defaults are 10 and 168.
An empty story list is a successful search with no matching stories, not proof that no related posts exist.

## Public post search and lookups

For actual posts, choose an exposed `search_posts_recent` or `search_posts_all` according to the requested period.
Use a focused `query`, such as `from:XDevelopers -is:retweet`, and the operation's documented result limit.
On 2026-10-21, live requests confirmed `get_users_posts.max_results` has a minimum of 5 and
`search_posts_all.max_results` accepts 10 to 500, despite the MCP schema exposing only an integer.
When the user requests fewer posts, fetch the endpoint minimum and present only the requested number.
Keep first-page pagination arguments omitted. Use account lookup tools to resolve usernames before operations
requiring numeric user IDs. Do not borrow `news.fields` for posts or `post.fields` for news.
App-only credentials support public reads; account writes and private/user-context operations need separate access
and any required approvals. Do not use those operations to troubleshoot a public search.

## Recover from a rejected call

An invalid-request response means the call failed, not that X has no results. Read the named parameter and any
allowed-value list. Correct only that parameter: omit an optional rejected selector to use defaults, or use verified
allowed values when the question needs them. Remove empty optional IDs/tokens. Make one corrected call; if it still
fails, report the exact unresolved limitation rather than repeating guesses. Never fabricate a successful result.
Authentication/permission failures, depleted credits, and rate limits need their own remedy; changing the query
cannot resolve them. Do not ask the user to paste credentials into chat.

Summarize returned evidence with its actual time range and direct returned links. Distinguish news stories from posts
and provider errors from empty results. Approval is handled by the app: a successful tool result does not establish
that approval was skipped. Report a denial honestly without suggesting that the approval policy be disabled.

## Sources and verification

- [X MCP setup](https://docs.x.com/tools/mcp)
- [Recent counts contract](https://docs.x.com/x-api/posts/get-count-of-recent-posts)
- [News search contract and supported fields](https://docs.x.com/x-api/news/search-news)

Verified 2026-10-21 against the official hosted MCP: recent Brazil-election counts and Brazil-wildfire news both
returned `isError=false` with the minimal argument shapes above. Recheck current schemas/documentation when an
endpoint changes; never treat an example's dates or a historical field list as authority over current provider errors.
