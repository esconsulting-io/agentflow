# Calls from A2MDX buttons

A button can call an authenticated application operation and bind its result to existing artifact data:

```xml
<Button id="latest-news" label="Latest news"
  call="/artifact-search/{artifact_id}"
  input="{{/point.news_input}}"
  result="{{/point.news}}" />
<Markdown id="news-result">{{/point.news}}</Markdown>
```

For the search operation, the selected item's saved data contains:

```json
{"news_input": {"source": "news", "query": "Latest news about Manaus, Brazil"}, "news": ""}
```

An agent call uses the same attributes with `call="/artifacts/{artifact_id}/call-agent"`; its input object can
contain a task and subject, and its result can bind a separate `analysis` string. Published operations retain
their own input schema; the button does not add a tool registry or a research-specific component.

`call` is a versioned API-relative POST path, with `{artifact_id}` replaced by the current artifact ID.
`input` binds an object. `result` binds existing saved data and may be any supported JSON type, including an object
or array for a table/chart. Existing copy buttons retain `action="copy" value="..."`.

The operation receives `ArtifactComponentCall`: component ID, context path, definition hash, opaque artifact
revision, event ID, and optional form values. It resolves the **saved** button with `body.resolve(source, content,
call=CALL_PATH)`; clients cannot replace its operation, inputs, or result destination. The context identifies one
instance of a repeated detail layout. A call at the root uses an empty context path.

Operations retain their own authorization, credentials, validation, and execution policy. An existing tool's
implementation can be called by an approved backend operation; this does not grant arbitrary tool execution or
bypass approval. External APIs requiring credentials run on the server. Buttons do not embed credentials or fetch
arbitrary remote URLs. No new execution registry is needed.

The operation writes its JSON result to the resolved binding using `content_with_call_result` and
`ArtifactService.update_artifact_content_for_user` with the reviewed revision. This preserves schema validation,
editor access, asset checks, optimistic concurrency, and artifact updates. The UI reloads the **same artifact**.
A conflict must be returned as 409, without overwriting unrelated edits.

## Agent calls

Use `call="/artifacts/{artifact_id}/call-agent"`. The input object describes the task and subject. Place the button
inside an ordinary Form when it needs user inputs; Input validation and controls are reused. A Form containing
explicit call buttons does not also show an implicit submit button.

Agent calls use the existing durable artifact action, outbox, and follow-up lifecycle. The event includes the saved
input, validated form values, artifact identity, and canonical result path. The agent uses existing artifact editing
tools to update that result in place. It can fail or ask for clarification; acceptance of the event is not proof that
analysis was saved. Repeated delivery of the same accepted event returns its receipt rather than starting another run.

## Loading, errors, and caching

Shared buttons show pending state while a direct request runs and follow accepted agent runs through the existing
conversation follow-up tracking. Existing content stays visible. Request failures appear next to the button.

Caching is an operation policy. For example, a search operation can cache successful responses for 15 minutes and
accept `refresh: true` in its input. A separate ordinary Refresh button calls that same operation with the refresh
input. Cache identity includes tenant, user, source, and exact query. Failures do not replace good saved results.

Local development acceptance must distinguish real-provider success from deterministic provider-failure tests.
Missing credentials are an unavailable integration, not an empty successful result.
