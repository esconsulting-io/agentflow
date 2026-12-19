# Agent Lab Topic Analytics execution plan

Standalone baseline `72e00daa44a814eea4d0e6f4eb568330482d4cbd`. Worktree branch `andy-codex/admin-surfaces-analytics-20261120`. Local Playwright port 5813. The Skills task plan, behavior catalog, prototype map and execution report establish the order used here.

## Mounted source and authority

- SNC-SPA `2eab41f560c91c0deb939aebdd2ff452f3422e11`, `src/router/routes.ts:119–138,1609–1665`, uses the loaded Syncly user's admin role for Analytics and Explorer. `src/features/agentflow/pages/AgentLabView.vue:12–60,74–103` puts Analytics in the Lab navigation and mounts the selected child.
- `TopicAnalyticsPage.vue:21–109,139–245` defaults to 12 weeks and offers 4 weeks and a 364-day year. It reads from tomorrow's UTC midnight exclusive, subtracting the selected duration for the inclusive start. It cancels superseded reads and shows coverage, all-topic totals, top-five weekly trends, archived names, classified-conversation share, an empty state and a retry on failure.
- `TopicFeedbackChart.vue:20–80,84–131` counts rated responses per topic, switches independently between counts and each rating's share of the topic's ratings, and allows positive or negative drilldowns with a nonzero count. It shows optional unclassified feedback and explains when classified conversations have no ratings. Zero classified conversations still surface unclassified feedback when present.
- `TopicAnalyticsPage.vue:111–136` sends the topic and accepted range to Explorer. A selected week intersects that range with the UTC week. `useAdminConversations.ts:167–180,260–279` maps `topicId`, `createdFrom`, `createdBefore` and optional `feedback` to the tenant-wide list request. Explorer owns interpretation and enforcement at the destination. Analytics preserves existing trusted workspace URL parameters on its links.
- `api.conversation-topics.ts:73–102` and `api-client.ts:20–34,194–208` use authenticated `GET /api/v1/conversation-topics/analytics?start=…&end=…`. Core's published source snapshot `00aca4de2cd255f48378777df569e7f8c48c6906` includes the route and tenant-admin dependency introduced in `b84cb56b0`. `app/endpoints/conversation_topics.py:18–22,71–76` accepts 1–366 days. `framework/conversation_topics/analytics.py:33–103` aggregates active conversations by UTC creation week in the authenticated tenant and excludes Agent Lab and system chat origins. Multiple topics can describe one conversation. Feedback counts visible root agent responses. The snapshot lacks the optional unclassified totals handled by the pinned SNC-SPA client.
- Core's `app/endpoints/principal_guards.py:150–180` requires the signed `agentflow:admin` grant or a covered wildcard. The standalone SDK `2.2.41-alpha.43356182732.1` has no typed topic resource. Use the documented server route through the existing same-origin Core proxy with the current bearer, no automatic retries or redirects, and the already verified tenant header when the host uses tenant selection. Require the Core grant for token-mode access. A standalone tenant picker must additionally verify the admin role for the selected tenant. Recheck the bearer before dispatch, and leave authorization of the request to Core. The app's permissive legacy agent-management state is insufficient for this report. A missing endpoint gets an unavailable state. Keep demo fixture reads exclusive to preview.
- The standalone callback has separate return-path and workspace-mount allowlists. Register the exact Analytics route in both so a signed-out deep link returns to Analytics and reaches the workspace access gate.
- The active product or nested scope does not constrain this report. Name tenant coverage next to the range. Request only `start` and `end`, with no hierarchy headers. Fence late results across reloads, context changes and departure. Invalid deep-link context stays within the existing workspace access gate.

## Behavior and local browser mapping

Use the same identifier in the registry and in the local Playwright title prefixed by `local/`. Add the corresponding `e2e/` mapping and keep connected status unverified. Capture an intended baseline failure per row before implementation, then run the same browser test against the app. Use unit tests for UTC math, response validation, share calculations and transport/authorization boundaries.

| Behavior ID | Observable workflow |
| --- | --- |
| `lab.analytics.report.range` | Open Analytics from Lab, read default tenant coverage and totals, change to 4 weeks and a year and check the exact UTC requests. |
| `lab.analytics.trends.measure` | Switch weekly top-five trends between counts and classified-conversation share. Confirm archived topics and week labels. |
| `lab.analytics.feedback.measure` | Read optional unclassified ratings and switch topic feedback between counts and shares independently of trends. |
| `lab.analytics.drilldown.topic` | Open a topic total in Explorer with the loaded range and topic. |
| `lab.analytics.drilldown.week` | Open a topic/week using a UTC week clipped to the selected report bounds. |
| `lab.analytics.drilldown.feedback` | Open a rated topic with the whole range and selected positive or negative feedback. |
| `lab.analytics.report.empty` | Read coverage and classification guidance when no conversations have topics. See unclassified feedback when available. |
| `lab.analytics.report.loading` | While a report is pending, see loading and wait for charts and drilldowns. |
| `lab.analytics.report.error` | See an error and Retry when the response cannot be used. |
| `lab.analytics.report.retry` | Retry the same range after a transient failure and see the recovered report. |
| `lab.analytics.report.unavailable` | See an explicit unavailable state when the endpoint is absent. |
| `lab.analytics.access.denied` | Open the route directly with a non-admin and verify that it sends no report request. Handle server refusal without results or a demo fallback. |
| `lab.analytics.access.hierarchy` | Apply a nested workspace as an independently authorized tenant admin. Keep the tenant coverage and request contract. Reject an invalid direct-link workspace before a report read. |
| `lab.analytics.report.preview` | Open the synthetic report from the Lab navigation in preview mode and verify that it sends no live request. |
| `lab.analytics.report.superseded` | Change range with a pending report. Show the new response and keep late data out of the chart and drilldowns. |

## Composition and handoff

Use the shell's Lab navigation, Acorn MainContent, headings, form controls, status and AcornChart, with accessible point drilldowns that preserve standard link behavior. Acorn's published chart binding exposes no point activation. Provide explicit links alongside the charts so users can select the same topic, week and rating destinations with pointer or keyboard. Use server ranking, and preserve the accepted bounds with the result. Verify wide and narrow layouts, keyboard use, chart data, denied and error copy, plus repository Bugspray review on synthetic fixtures. The authorization scope is local only. Hosted design-review reads may inform local checks. Hosted review submission requires a write, which this task excludes.

Record red and green tests, SDK/HTTP fixture boundaries, connected verification prerequisites and the committed worktree state in the execution record. Run the Lab and relevant workspace regressions, unit suite, lint and build before committing.
