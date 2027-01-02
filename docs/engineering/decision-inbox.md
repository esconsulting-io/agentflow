# Personal decision inbox

Accepted 2 January 2027. The inbox collects questions that need a person's answer. Answering a question
never grants a tool approval. The separate decision model API remains responsible for machine evaluation.

## Ownership and sign-in

A tenant database owns its inbox. Every operation uses the effective human identity on the authenticated
principal and checks it against the bound tenant. A scheduled caller needs a signed delegation for that
person. There is no administrator override. An inaccessible decision and a missing one both return 404.

REST and MCP use the same service. MCP authenticates each call against its active grant, supplies the grant
and client IDs in the request context and binds the signed-in principal, including the trusted budget needed
to continue a chat. The resource determines which grants are valid. An agent grant has both an agent and
a public exposure ID. An inbox grant has neither. Existing writers get the agent default and the agent
foreign key still cascades. The inbox requires its own audience and consent. Only the card receives the
capability to answer, bound to the tenant, person, connection and decision.

## Data and ordering

External clients create one choice with a typed alternative. Their source and link are display data.
Render text literally, allow only HTTP(S) links, and keep decision content, credentials and answers out
of diagnostics. A user-scoped key and content digest make retries return the original decision. A different
payload with the same key conflicts. Serialize admissions per person in PostgreSQL to enforce a cap of 500
pending external requests and a rolling creation rate across API instances. Retries consume no capacity.

A pending request has no outcome. Closing records the owner, channel and time in the same conditional
update. An answer has a nonempty map, a skip has an empty map, and a withdrawal has no answer. Reap closed
external requests after 180 days, including their idempotency keys. Waiting requests never expire.

Chat questions live only in `nonblocking_questions`. Read them with their live conversation and the
caller's access grant. A stored answer with an empty map is a skip. Only `answer_nonblocking_question`
may resolve them. It owns the single transition, event and follow-up in one transaction. A chat question
has no external withdrawal or separate retention clock.

Each page merges the two sources in one query. Order by creation time and ID with a source tie-breaker,
oldest first for pending, newest first for closed or all. Use the last returned key as the exclusive
cursor. Ordering stays stable across equal timestamps and removing a prior item cannot shift the next
page. The pending indexes keep the default read independent of the amount of closed history.

## Rollout and rollback

`DECISION_INBOX_ENABLED` defaults to false. The foundation has no reachable routes and the service
signatures fail closed. Deploy the schema, service with retention, and both authenticated transports before
enabling the feature. To roll back, disable the flag on all instances. Keep the expanded schema and rows.
Downgrading could delete answers and live grants. Concurrent index builds precede transactional changes so
an interrupted migration can retry.
