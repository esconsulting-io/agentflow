# MCP security ownership after the integration migration

Stable IDs follow the security behavior rather than the removed implementation seam.
The protected-test checker must report exactly one owner for every retained ID.

| ID | Original seam | Current owner / disposition |
| --- | --- | --- |
| 0342 | Synthetic connect tool rechecked server availability and emitted auth details | Member Connect admission rejects a disabled server; 0346 separately proves the owned auth-action payload. |
| 0343 | Synthetic connect tool was hidden from unattended runs | Generic integration offers reject noninteractive, automated and goal-unattended runs without persisting another card. |
| 0344 | Synthetic connect dispatch rechecked the original assignment | Member Connect admission rereads effective assignment, refuses revocation and rejects a forged action ID for an unassigned OAuth server. |
| 0346 | Disconnected tools offered one schema-free connect capability | Actual MCP auth failure produces one owned generic action with the correct entry/state and no provider tool/schema; unattended execution produces attention only. |
| 0384 | Changes to allowed/default credential-scope policy invalidated tools | Retired: S2 removed these server fields and per-tool policy. Authentication-method ownership, exact grants and definition review remain enforced. |
| 0385 | Inconsistent allowed/default server scopes were rejected on creation | Retired: that inconsistent configuration is no longer representable. Removed fields are rejected by strict API/config contracts; OAuth credentials remain user-owned. |
| 0388 | A non-string per-tool credential-scope policy was rejected | Retired: S2 removed the parameter, rather than accepting or converting it. |
| 0389 | Per-tool policy outside the server's allowed scopes was rejected | Retired: both policy and allowed-scopes fields were removed. OAuth/tenant static credential ownership remains covered by the ownership migration and runtime tests. |
| 0410 | SQL-string assertions inspected the projection query key | Real PostgreSQL turn-snapshot test rejects wrong server, grant, remote name, digest and user, with constant query cost. |
| 0427 | Redis refresh waiter did not wait for impossible nonrefreshable refresh | Existing token-refresh expiry test rejects early reauthorization and performs no token/metadata HTTP request for a nonrefreshable grant. The polling waiter was removed. |
| 0435 | Missing Redis used a tenant-scoped local lock and removed idle locks | Real database single-flight succeeds while any Redis lookup raises. PostgreSQL database scope replaces tenant-prefixed Redis keys; the local lock registry no longer exists. |
| 0436 | Redis lock was released after refresh | The database single-flight test observes the waiting second transaction complete after the first refresh; both receive the persisted rotated token. |
| 0437 | A held Redis lock reused the winning refresh | The same real database test observes an actual advisory-lock waiter and exactly one provider refresh request. |
| 0443 | Two concurrent local callers refreshed once | The real database test preserves this promise across independent transactions. |

IDs 0345, 0347 and 0430 already retained their owners and were not missing.
Hosted MCP prompts are a separate existing capability: the dual-protocol HTTP dispatch
regression still calls `prompts/get` and asserts the exact system-prompt text for both
2025-11-25 and 2026-07-28. Retiring synthetic `connect_mcp_*` tools does not retire prompts.

No new test functions were added. Expanding the existing unattended test from one combined
mode to three independent modes adds two serial cases; unit case count is unchanged.
