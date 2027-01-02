# agentflow.generated.client

The `agentflow.generated.client` package is an HTTPX2 client of the API the OpenAPI document describes.
datamodel-code-generator generated it from the document, together with the `agentflow.generated.models` models of the `pydantic_v2.BaseModel` backend.
Generation overwrites every file of the package, as it does the models: keep your code outside the package and regenerate the package instead of editing it; see [Regenerating](#regenerating).

HTTPX2 client generation is experimental.
The [runtime reference](_generated_docs/runtime.md) describes the settings, defaults, ownership, cancellation, replay, redirects, and transport costs of the clients.

## Quick start

```python
from agentflow.generated.client import Client

with Client(base_url="http://localhost:8000", http_bearer="...") as client:
    result = client.admin.list_admin_audit_events_api_v1_admin_audit_events_get()
```

`AsyncClient` has the same resources and methods, and each method is a coroutine:

```python
from agentflow.generated.client import AsyncClient


async def main() -> None:
    async with AsyncClient(base_url="http://localhost:8000", http_bearer="...") as client:
        result = await client.admin.list_admin_audit_events_api_v1_admin_audit_events_get()
```

Replace each `...` with a value of the type its argument declares; [Operations](#operations) lists the arguments of each method.
A method returns the decoded body of a success response, of the type its signature declares.
Leaving the `with` or `async with` block closes the client, as `close()` or `aclose()` does; keep a streaming response only inside its own context.
Import options, bodies, errors, and response types from the public modules of the package.
`request_raw(method, url)` of a client sends a request outside the operations to an absolute URL and returns its raw response.

`Client` and `AsyncClient` take one keyword argument per security scheme an operation requires: `http_bearer` (bearer token). The example gives those of the first security alternative of `admin.list_admin_audit_events_api_v1_admin_audit_events_get`.
See [Authentication](_generated_docs/runtime.md#authentication) in the runtime reference.

## Base URL and servers

Without `base_url`, a call sends to the first server generation resolved for its operation, with the default of each server variable: `http://localhost:8000` for `admin.list_admin_audit_events_api_v1_admin_audit_events_get`.
An operation's servers are the OpenAPI `servers` of the operation, its path item, or the document; one without them takes the `--client-default-base-url` of the generation.
`server=ServerSelection(index=..., variables={...})`, with `ServerSelection` from `agentflow.generated.client.options`, picks another declared server by position and supplies its variables; `base_url=` replaces the servers with one URL.
`Client`, `AsyncClient`, `with_options`, and `RequestOptions` take both, and the nearest one given wins: a call's over its view's, and a view's over the client's.
Giving both on one of them raises `ConfigurationError`.

## Errors

```python
from agentflow.generated.client import Client
from agentflow.generated.client.errors import APIConnectionError, APIStatusError, NotFoundError

with Client(base_url="http://localhost:8000", http_bearer="...") as client:
    try:
        result = client.admin.list_admin_audit_events_api_v1_admin_audit_events_get()
    except NotFoundError as error:
        print("not found:", error.body)
    except APIStatusError as error:
        print(error.status_code, error.body)
    except APIConnectionError as error:
        print(error)
```

A final status the operation does not declare as a success raises `APIStatusError`, or its subclass for the status: `BadRequestError` (400), `AuthenticationError` (401), `PermissionDeniedError` (403), `NotFoundError` (404), `ConflictError` (409), `UnprocessableEntityError` (422), `RateLimitError` (429), or `InternalServerError` (500 and above).
Its `body` is the payload decoded with the error schema the operation declares for the status, such as that of a `default` response, or else the bounded raw bytes; `status_code` and `headers` give the rest of the response.
A failure to reach the server raises `APIConnectionError`, after the retries it allows, and a timeout its subclass `APITimeoutError`.
Every exception of `agentflow.generated.client.errors` derives from `SDKError`; the runtime reference describes the others.

## Operations

`Client` and `AsyncClient` hold the operations in resource attributes, as `client.<resource>.<method>`; an `AsyncClient` method takes the same arguments.
Each method declares its parameters, its body, and its options as keyword arguments.
A request body is given as `body=`, unless an operation's `body_arguments` is `both`.
An optional argument defaults to its schema's default, or to `UNSET`, which leaves it out of the request; `options=RequestOptions(...)` sets the settings of one call.
The signatures spell types as `resources/<resource>/_sync.py` imports them: from `agentflow.generated.client.options`, the result types from `agentflow.generated.client.types.<resource>`, `JSONValue`, the type of any JSON value, from `agentflow.generated.client.types`, the `agentflow.generated.models` models, and the other public modules.
`--client-operations` takes the operation reference of each as its key.
The `with_response`, `with_raw_response`, and `with_streaming_response` attributes of a resource hold the same methods, returning the result with its response metadata, the raw response, or a block that streams the response.

### `client.admin.list_admin_audit_events_api_v1_admin_audit_events_get`

`GET /api/v1/admin/audit-events`, operation reference `/paths/~1api~1v1~1admin~1audit-events/get`

```python
def list_admin_audit_events_api_v1_admin_audit_events_get(
    *,
    resource_type: str | None | UNSET = UNSET,
    action: str | None | UNSET = UNSET,
    since: AwareDatetime | None | UNSET = UNSET,
    limit: int = 50,
    offset: int = 0,
    cursor: str | None | UNSET = UNSET,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ListAdminAuditEventsApiV1AdminAuditEventsGetResponse: ...
```

### `client.admin_budget.get_budget_api_v1_admin_budget_get`

`GET /api/v1/admin/budget`, operation reference `/paths/~1api~1v1~1admin~1budget/get`

```python
def get_budget_api_v1_admin_budget_get(
    *,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetBudgetApiV1AdminBudgetGetResponse: ...
```

### `client.admin_budget.update_budget_api_v1_admin_budget_put`

`PUT /api/v1/admin/budget`, operation reference `/paths/~1api~1v1~1admin~1budget/put`, request body as `body=` only (`application/json`)

```python
def update_budget_api_v1_admin_budget_put(
    *,
    body: models.BudgetUpdateRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> UpdateBudgetApiV1AdminBudgetPutResponse: ...
```

### `client.admin_budget.prepare_budget_api_v1_admin_budget_prepare_post`

`POST /api/v1/admin/budget/prepare`, operation reference `/paths/~1api~1v1~1admin~1budget~1prepare/post`

```python
def prepare_budget_api_v1_admin_budget_prepare_post(
    *,
    x_agentflow_scope_provider: str | UNSET = UNSET,
    x_agentflow_scope_type: str | UNSET = UNSET,
    x_agentflow_scope_id: str | UNSET = UNSET,
    x_agentflow_scope_path: str | UNSET = UNSET,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> PrepareBudgetApiV1AdminBudgetPreparePostResponse: ...
```

### `client.admin_budget.get_budget_policy_template_api_v1_admin_budget_templates__policy_id__get`

`GET /api/v1/admin/budget/templates/{policy_id}`, operation reference `/paths/~1api~1v1~1admin~1budget~1templates~1{policy_id}/get`

```python
def get_budget_policy_template_api_v1_admin_budget_templates__policy_id__get(
    *,
    policy_id: str,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetBudgetPolicyTemplateApiV1AdminBudgetTemplatesPolicyIdGetResponse: ...
```

### `client.admin_budget.put_budget_policy_template_api_v1_admin_budget_templates__policy_id__put`

`PUT /api/v1/admin/budget/templates/{policy_id}`, operation reference `/paths/~1api~1v1~1admin~1budget~1templates~1{policy_id}/put`, request body as `body=` only (`application/json`)

```python
def put_budget_policy_template_api_v1_admin_budget_templates__policy_id__put(
    *,
    policy_id: str,
    body: models.BudgetPolicyTemplateUpdateRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> PutBudgetPolicyTemplateApiV1AdminBudgetTemplatesPolicyIdPutResponse: ...
```

### `client.admin_budget.get_budget_usage_api_v1_admin_budget_usage_get`

`GET /api/v1/admin/budget/usage`, operation reference `/paths/~1api~1v1~1admin~1budget~1usage/get`

```python
def get_budget_usage_api_v1_admin_budget_usage_get(
    *,
    days: int = 30,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetBudgetUsageApiV1AdminBudgetUsageGetResponse: ...
```

### `client.admin_budget.list_user_budgets_api_v1_admin_budget_users_get`

`GET /api/v1/admin/budget/users`, operation reference `/paths/~1api~1v1~1admin~1budget~1users/get`

```python
def list_user_budgets_api_v1_admin_budget_users_get(
    *,
    user_id: list[str] | None | UNSET = UNSET,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ListUserBudgetsApiV1AdminBudgetUsersGetResponse: ...
```

### `client.admin_budget.update_user_budget_api_v1_admin_budget_users_put`

`PUT /api/v1/admin/budget/users`, operation reference `/paths/~1api~1v1~1admin~1budget~1users/put`, request body as `body=` only (`application/json`)

```python
def update_user_budget_api_v1_admin_budget_users_put(
    *,
    body: models.UserBudgetUpdateRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> UpdateUserBudgetApiV1AdminBudgetUsersPutResponse: ...
```

### `client.admin_budget.query_user_budgets_api_v1_admin_budget_users_query_post`

`POST /api/v1/admin/budget/users/query`, operation reference `/paths/~1api~1v1~1admin~1budget~1users~1query/post`, request body as `body=` only (`application/json`)

```python
def query_user_budgets_api_v1_admin_budget_users_query_post(
    *,
    body: models.UserBudgetQueryRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> QueryUserBudgetsApiV1AdminBudgetUsersQueryPostResponse: ...
```

### `client.admin.list_admin_provider_batch_recoveries_api_v1_admin_provider_batch_recoveries_get`

`GET /api/v1/admin/provider-batch-recoveries`, operation reference `/paths/~1api~1v1~1admin~1provider-batch-recoveries/get`

```python
def list_admin_provider_batch_recoveries_api_v1_admin_provider_batch_recoveries_get(
    *,
    limit: int = 50,
    offset: int = 0,
    cursor: str | None | UNSET = UNSET,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ListAdminProviderBatchRecoveriesApiV1AdminProviderBatchRecoveriesGetResponse: ...
```

### `client.admin.attach_admin_provider_batch_recovery_api_v1_admin_provider_batch_recoveries__job_id__attach_post`

`POST /api/v1/admin/provider-batch-recoveries/{job_id}/attach`, operation reference `/paths/~1api~1v1~1admin~1provider-batch-recoveries~1{job_id}~1attach/post`, request body as `body=` only (`application/json`)

```python
def attach_admin_provider_batch_recovery_api_v1_admin_provider_batch_recoveries__job_id__attach_post(
    *,
    job_id: str,
    body: models.AttachProviderBatchRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> AttachAdminProviderBatchRecoveryApiV1AdminProviderBatchRecoveriesJobIdAttachPostResponse: ...
```

### `client.admin.get_queue_depths_api_v1_admin_queues_get`

`GET /api/v1/admin/queues`, operation reference `/paths/~1api~1v1~1admin~1queues/get`

```python
def get_queue_depths_api_v1_admin_queues_get(
    *,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetQueueDepthsApiV1AdminQueuesGetResponse: ...
```

### `client.admin.list_admin_runs_api_v1_admin_runs_get`

`GET /api/v1/admin/runs`, operation reference `/paths/~1api~1v1~1admin~1runs/get`

```python
def list_admin_runs_api_v1_admin_runs_get(
    *,
    status: models.ApiV1AdminRunsGetQueryStatusParameter1 | None | UNSET = UNSET,
    since: AwareDatetime | None | UNSET = UNSET,
    limit: int = 50,
    offset: int = 0,
    cursor: str | None | UNSET = UNSET,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ListAdminRunsApiV1AdminRunsGetResponse: ...
```

### `client.admin_scopes.get_effective_config_api_v1_admin_scopes_effective_config_get`

`GET /api/v1/admin/scopes/effective-config`, operation reference `/paths/~1api~1v1~1admin~1scopes~1effective-config/get`

```python
def get_effective_config_api_v1_admin_scopes_effective_config_get(
    *,
    provider_id: str,
    scope_type: str | None | UNSET = UNSET,
    scope_id: str | None | UNSET = UNSET,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetEffectiveConfigApiV1AdminScopesEffectiveConfigGetResponse: ...
```

### `client.admin_scopes.post_effective_config_api_v1_admin_scopes_effective_config_post`

`POST /api/v1/admin/scopes/effective-config`, operation reference `/paths/~1api~1v1~1admin~1scopes~1effective-config/post`, request body as `body=` only (`application/json`)

```python
def post_effective_config_api_v1_admin_scopes_effective_config_post(
    *,
    body: models.EffectiveConfigRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> PostEffectiveConfigApiV1AdminScopesEffectiveConfigPostResponse: ...
```

### `client.admin_scopes.get_scope_management_api_v1_admin_scopes_management_get`

`GET /api/v1/admin/scopes/management`, operation reference `/paths/~1api~1v1~1admin~1scopes~1management/get`

```python
def get_scope_management_api_v1_admin_scopes_management_get(
    *,
    provider_id: str,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetScopeManagementApiV1AdminScopesManagementGetResponse: ...
```

### `client.admin_scopes.create_scope_api_v1_admin_scopes_management_create_post`

`POST /api/v1/admin/scopes/management/create`, operation reference `/paths/~1api~1v1~1admin~1scopes~1management~1create/post`, request body as `body=` only (`application/json`)

```python
def create_scope_api_v1_admin_scopes_management_create_post(
    *,
    body: models.ScopeCreate,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> CreateScopeApiV1AdminScopesManagementCreatePostResponse: ...
```

### `client.admin_scopes.grant_scope_access_api_v1_admin_scopes_management_grants_grant_post`

`POST /api/v1/admin/scopes/management/grants/grant`, operation reference `/paths/~1api~1v1~1admin~1scopes~1management~1grants~1grant/post`, request body as `body=` only (`application/json`)

```python
def grant_scope_access_api_v1_admin_scopes_management_grants_grant_post(
    *,
    body: models.ScopeGrantTarget,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GrantScopeAccessApiV1AdminScopesManagementGrantsGrantPostResponse: ...
```

### `client.admin_scopes.list_scope_grants_api_v1_admin_scopes_management_grants_list_post`

`POST /api/v1/admin/scopes/management/grants/list`, operation reference `/paths/~1api~1v1~1admin~1scopes~1management~1grants~1list/post`, request body as `body=` only (`application/json`)

```python
def list_scope_grants_api_v1_admin_scopes_management_grants_list_post(
    *,
    body: models.ScopeGrantQuery,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ListScopeGrantsApiV1AdminScopesManagementGrantsListPostResponse: ...
```

### `client.admin_scopes.revoke_scope_access_api_v1_admin_scopes_management_grants_revoke_post`

`POST /api/v1/admin/scopes/management/grants/revoke`, operation reference `/paths/~1api~1v1~1admin~1scopes~1management~1grants~1revoke/post`, request body as `body=` only (`application/json`)

```python
def revoke_scope_access_api_v1_admin_scopes_management_grants_revoke_post(
    *,
    body: models.ScopeGrantTarget,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> RevokeScopeAccessApiV1AdminScopesManagementGrantsRevokePostResponse: ...
```

### `client.admin_scopes.rename_scope_api_v1_admin_scopes_management_rename_post`

`POST /api/v1/admin/scopes/management/rename`, operation reference `/paths/~1api~1v1~1admin~1scopes~1management~1rename/post`, request body as `body=` only (`application/json`)

```python
def rename_scope_api_v1_admin_scopes_management_rename_post(
    *,
    body: models.ScopeRename,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> RenameScopeApiV1AdminScopesManagementRenamePostResponse: ...
```

### `client.admin_scopes.list_scope_options_api_v1_admin_scopes_options_get`

`GET /api/v1/admin/scopes/options`, operation reference `/paths/~1api~1v1~1admin~1scopes~1options/get`

```python
def list_scope_options_api_v1_admin_scopes_options_get(
    *,
    provider_id: str,
    level_id: str | None | UNSET = UNSET,
    parent_level_id: str | None | UNSET = UNSET,
    parent_value: str | None | UNSET = UNSET,
    q: str | None | UNSET = UNSET,
    query: str | None | UNSET = UNSET,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ListScopeOptionsApiV1AdminScopesOptionsGetResponse: ...
```

### `client.admin_scopes.delete_scoped_config_override_api_v1_admin_scopes_overrides_delete`

`DELETE /api/v1/admin/scopes/overrides`, operation reference `/paths/~1api~1v1~1admin~1scopes~1overrides/delete`

```python
def delete_scoped_config_override_api_v1_admin_scopes_overrides_delete(
    *,
    provider_id: str,
    scope_type: str,
    scope_id: str,
    path: list[str] | UNSET = UNSET,
    reason: str = 'Administrative scoped configuration removal',
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> DeleteScopedConfigOverrideApiV1AdminScopesOverridesDeleteResponse: ...
```

### `client.admin_scopes.get_scoped_config_override_api_v1_admin_scopes_overrides_get`

`GET /api/v1/admin/scopes/overrides`, operation reference `/paths/~1api~1v1~1admin~1scopes~1overrides/get`

```python
def get_scoped_config_override_api_v1_admin_scopes_overrides_get(
    *,
    provider_id: str,
    scope_type: str,
    scope_id: str,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetScopedConfigOverrideApiV1AdminScopesOverridesGetResponse: ...
```

### `client.admin_scopes.put_scoped_config_override_api_v1_admin_scopes_overrides_put`

`PUT /api/v1/admin/scopes/overrides`, operation reference `/paths/~1api~1v1~1admin~1scopes~1overrides/put`, request body as `body=` only (`application/json`)

```python
def put_scoped_config_override_api_v1_admin_scopes_overrides_put(
    *,
    body: models.ScopedConfigOverrideRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> PutScopedConfigOverrideApiV1AdminScopesOverridesPutResponse: ...
```

### `client.admin_scopes.patch_scoped_budget_override_api_v1_admin_scopes_overrides_budget_patch`

`PATCH /api/v1/admin/scopes/overrides/budget`, operation reference `/paths/~1api~1v1~1admin~1scopes~1overrides~1budget/patch`, request body as `body=` only (`application/json`)

```python
def patch_scoped_budget_override_api_v1_admin_scopes_overrides_budget_patch(
    *,
    body: models.ScopedBudgetPatchRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> PatchScopedBudgetOverrideApiV1AdminScopesOverridesBudgetPatchResponse: ...
```

### `client.admin_scopes.get_scope_path_api_v1_admin_scopes_path_get`

`GET /api/v1/admin/scopes/path`, operation reference `/paths/~1api~1v1~1admin~1scopes~1path/get`

```python
def get_scope_path_api_v1_admin_scopes_path_get(
    *,
    provider_id: str,
    scope_type: str,
    scope_id: str,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetScopePathApiV1AdminScopesPathGetResponse: ...
```

### `client.admin_scopes.list_scope_providers_api_v1_admin_scopes_providers_get`

`GET /api/v1/admin/scopes/providers`, operation reference `/paths/~1api~1v1~1admin~1scopes~1providers/get`

```python
def list_scope_providers_api_v1_admin_scopes_providers_get(
    *,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ListScopeProvidersApiV1AdminScopesProvidersGetResponse: ...
```

### `client.admin_scopes.delete_scoped_resource_binding_api_v1_admin_scopes_resource_bindings_delete`

`DELETE /api/v1/admin/scopes/resource-bindings`, operation reference `/paths/~1api~1v1~1admin~1scopes~1resource-bindings/delete`

```python
def delete_scoped_resource_binding_api_v1_admin_scopes_resource_bindings_delete(
    *,
    provider_id: str,
    scope_type: str,
    scope_id: str,
    resource_type: str,
    resource_id: str,
    path: list[str] | UNSET = UNSET,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> DeleteScopedResourceBindingApiV1AdminScopesResourceBindingsDeleteResponse: ...
```

### `client.admin_scopes.list_scoped_resource_bindings_api_v1_admin_scopes_resource_bindings_get`

`GET /api/v1/admin/scopes/resource-bindings`, operation reference `/paths/~1api~1v1~1admin~1scopes~1resource-bindings/get`

```python
def list_scoped_resource_bindings_api_v1_admin_scopes_resource_bindings_get(
    *,
    provider_id: str,
    scope_type: str,
    scope_id: str,
    resource_type: str | None | UNSET = UNSET,
    resource_id: str | None | UNSET = UNSET,
    path: list[str] | UNSET = UNSET,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ListScopedResourceBindingsApiV1AdminScopesResourceBindingsGetResponse: ...
```

### `client.admin_scopes.put_scoped_resource_binding_api_v1_admin_scopes_resource_bindings_put`

`PUT /api/v1/admin/scopes/resource-bindings`, operation reference `/paths/~1api~1v1~1admin~1scopes~1resource-bindings/put`, request body as `body=` only (`application/json`)

```python
def put_scoped_resource_binding_api_v1_admin_scopes_resource_bindings_put(
    *,
    body: models.ScopedResourceBindingRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> PutScopedResourceBindingApiV1AdminScopesResourceBindingsPutResponse: ...
```

### `client.admin_scopes.delete_tenant_mapping_api_v1_admin_scopes_tenant_mappings_delete`

`DELETE /api/v1/admin/scopes/tenant-mappings`, operation reference `/paths/~1api~1v1~1admin~1scopes~1tenant-mappings/delete`

```python
def delete_tenant_mapping_api_v1_admin_scopes_tenant_mappings_delete(
    *,
    provider_id: str,
    external_scope_type: str,
    external_scope_id: str,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> DeleteTenantMappingApiV1AdminScopesTenantMappingsDeleteResponse: ...
```

### `client.admin_scopes.list_tenant_mappings_api_v1_admin_scopes_tenant_mappings_get`

`GET /api/v1/admin/scopes/tenant-mappings`, operation reference `/paths/~1api~1v1~1admin~1scopes~1tenant-mappings/get`

```python
def list_tenant_mappings_api_v1_admin_scopes_tenant_mappings_get(
    *,
    provider_id: str | None | UNSET = UNSET,
    external_scope_type: str | None | UNSET = UNSET,
    agentflow_tenant: str | None | UNSET = UNSET,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ListTenantMappingsApiV1AdminScopesTenantMappingsGetResponse: ...
```

### `client.admin_scopes.put_tenant_mapping_api_v1_admin_scopes_tenant_mappings_put`

`PUT /api/v1/admin/scopes/tenant-mappings`, operation reference `/paths/~1api~1v1~1admin~1scopes~1tenant-mappings/put`, request body as `body=` only (`application/json`)

```python
def put_tenant_mapping_api_v1_admin_scopes_tenant_mappings_put(
    *,
    body: models.TenantMappingRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> PutTenantMappingApiV1AdminScopesTenantMappingsPutResponse: ...
```

### `client.admin_scopes.provision_tenant_mapping_api_v1_admin_scopes_tenant_mappings_provision_post`

`POST /api/v1/admin/scopes/tenant-mappings/provision`, operation reference `/paths/~1api~1v1~1admin~1scopes~1tenant-mappings~1provision/post`, request body as `body=` only (`application/json`)

```python
def provision_tenant_mapping_api_v1_admin_scopes_tenant_mappings_provision_post(
    *,
    body: models.TenantMappingRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ProvisionTenantMappingApiV1AdminScopesTenantMappingsProvisionPostResponse: ...
```

### `client.admin_scopes.resolve_tenant_mapping_api_v1_admin_scopes_tenant_mappings_resolve_post`

`POST /api/v1/admin/scopes/tenant-mappings/resolve`, operation reference `/paths/~1api~1v1~1admin~1scopes~1tenant-mappings~1resolve/post`, request body as `body=` only (`application/json`)

```python
def resolve_tenant_mapping_api_v1_admin_scopes_tenant_mappings_resolve_post(
    *,
    body: models.TenantMappingResolveRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ResolveTenantMappingApiV1AdminScopesTenantMappingsResolvePostResponse: ...
```

### `client.admin_slack.list_slack_bots_api_v1_admin_slack_bots_get`

`GET /api/v1/admin/slack/bots`, operation reference `/paths/~1api~1v1~1admin~1slack~1bots/get`

```python
def list_slack_bots_api_v1_admin_slack_bots_get(
    *,
    limit: int = 100,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ListSlackBotsApiV1AdminSlackBotsGetResponse: ...
```

### `client.admin_slack.create_slack_bot_api_v1_admin_slack_bots_post`

`POST /api/v1/admin/slack/bots`, operation reference `/paths/~1api~1v1~1admin~1slack~1bots/post`, request body as `body=` only (`application/json`)

```python
def create_slack_bot_api_v1_admin_slack_bots_post(
    *,
    body: models.SlackBotRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> CreateSlackBotApiV1AdminSlackBotsPostResponse: ...
```

### `client.admin_slack.update_slack_bot_api_v1_admin_slack_bots__bot_id__put`

`PUT /api/v1/admin/slack/bots/{bot_id}`, operation reference `/paths/~1api~1v1~1admin~1slack~1bots~1{bot_id}/put`, request body as `body=` only (`application/json`)

```python
def update_slack_bot_api_v1_admin_slack_bots__bot_id__put(
    *,
    bot_id: UUID,
    body: models.SlackBotUpdateRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> UpdateSlackBotApiV1AdminSlackBotsBotIdPutResponse: ...
```

### `client.admin_slack.get_slack_bot_appearance_api_v1_admin_slack_bots__bot_id__appearance_get`

`GET /api/v1/admin/slack/bots/{bot_id}/appearance`, operation reference `/paths/~1api~1v1~1admin~1slack~1bots~1{bot_id}~1appearance/get`

```python
def get_slack_bot_appearance_api_v1_admin_slack_bots__bot_id__appearance_get(
    *,
    bot_id: UUID,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetSlackBotAppearanceApiV1AdminSlackBotsBotIdAppearanceGetResponse: ...
```

### `client.admin_slack.set_slack_bot_appearance_api_v1_admin_slack_bots__bot_id__appearance_put`

`PUT /api/v1/admin/slack/bots/{bot_id}/appearance`, operation reference `/paths/~1api~1v1~1admin~1slack~1bots~1{bot_id}~1appearance/put`, request body as `body=` only (`application/json`)

```python
def set_slack_bot_appearance_api_v1_admin_slack_bots__bot_id__appearance_put(
    *,
    bot_id: UUID,
    body: models.SlackBotAppearanceRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> SetSlackBotAppearanceApiV1AdminSlackBotsBotIdAppearancePutResponse: ...
```

### `client.admin_slack.set_slack_bot_icon_api_v1_admin_slack_bots__bot_id__icon_put`

`PUT /api/v1/admin/slack/bots/{bot_id}/icon`, operation reference `/paths/~1api~1v1~1admin~1slack~1bots~1{bot_id}~1icon/put`, request body as `body=` only (`multipart/form-data`)

```python
def set_slack_bot_icon_api_v1_admin_slack_bots__bot_id__icon_put(
    *,
    bot_id: UUID,
    body: MultipartBody[JSONValue],
    media_type: Literal['multipart/form-data'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> SetSlackBotIconApiV1AdminSlackBotsBotIdIconPutResponse: ...
```

### `client.admin_slack.provision_slack_bot_api_v1_admin_slack_bots__bot_id__provision_post`

`POST /api/v1/admin/slack/bots/{bot_id}/provision`, operation reference `/paths/~1api~1v1~1admin~1slack~1bots~1{bot_id}~1provision/post`, request body as `body=` only (`application/json`)

```python
def provision_slack_bot_api_v1_admin_slack_bots__bot_id__provision_post(
    *,
    bot_id: UUID,
    body: models.SlackBotProvisionRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ProvisionSlackBotApiV1AdminSlackBotsBotIdProvisionPostResponse: ...
```

### `client.admin_slack.get_slack_health_api_v1_admin_slack_health_get`

`GET /api/v1/admin/slack/health`, operation reference `/paths/~1api~1v1~1admin~1slack~1health/get`

```python
def get_slack_health_api_v1_admin_slack_health_get(
    *,
    bot_id: UUID | UNSET = UNSET,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetSlackHealthApiV1AdminSlackHealthGetResponse: ...
```

### `client.admin_slack.list_slack_installations_api_v1_admin_slack_installations_get`

`GET /api/v1/admin/slack/installations`, operation reference `/paths/~1api~1v1~1admin~1slack~1installations/get`

```python
def list_slack_installations_api_v1_admin_slack_installations_get(
    *,
    include_disabled: bool = False,
    bot_id: UUID | UNSET = UNSET,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ListSlackInstallationsApiV1AdminSlackInstallationsGetResponse: ...
```

### `client.admin_slack.revoke_slack_installation_api_v1_admin_slack_installations__slack_team_id__delete`

`DELETE /api/v1/admin/slack/installations/{slack_team_id}`, operation reference `/paths/~1api~1v1~1admin~1slack~1installations~1{slack_team_id}/delete`

```python
def revoke_slack_installation_api_v1_admin_slack_installations__slack_team_id__delete(
    *,
    slack_team_id: str,
    bot_id: UUID | UNSET = UNSET,
    options: RequestOptions | None = None,
) -> RevokeSlackInstallationApiV1AdminSlackInstallationsSlackTeamIdDeleteResponse: ...
```

### `client.admin_slack.get_slack_installation_api_v1_admin_slack_installations__slack_team_id__get`

`GET /api/v1/admin/slack/installations/{slack_team_id}`, operation reference `/paths/~1api~1v1~1admin~1slack~1installations~1{slack_team_id}/get`

```python
def get_slack_installation_api_v1_admin_slack_installations__slack_team_id__get(
    *,
    slack_team_id: str,
    include_disabled: bool = False,
    bot_id: UUID | UNSET = UNSET,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetSlackInstallationApiV1AdminSlackInstallationsSlackTeamIdGetResponse: ...
```

### `client.admin_slack.set_slack_installation_status_api_v1_admin_slack_installations__slack_team_id__patch`

`PATCH /api/v1/admin/slack/installations/{slack_team_id}`, operation reference `/paths/~1api~1v1~1admin~1slack~1installations~1{slack_team_id}/patch`, request body as `body=` only (`application/json`)

```python
def set_slack_installation_status_api_v1_admin_slack_installations__slack_team_id__patch(
    *,
    slack_team_id: str,
    bot_id: UUID | UNSET = UNSET,
    body: models.SlackInstallationStatusRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> SetSlackInstallationStatusApiV1AdminSlackInstallationsSlackTeamIdPatchResponse: ...
```

### `client.admin_slack.save_slack_installation_api_v1_admin_slack_installations__slack_team_id__put`

`PUT /api/v1/admin/slack/installations/{slack_team_id}`, operation reference `/paths/~1api~1v1~1admin~1slack~1installations~1{slack_team_id}/put`, request body as `body=` only (`application/json`)

```python
def save_slack_installation_api_v1_admin_slack_installations__slack_team_id__put(
    *,
    slack_team_id: str,
    bot_id: UUID | UNSET = UNSET,
    body: models.SaveSlackInstallationRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> SaveSlackInstallationApiV1AdminSlackInstallationsSlackTeamIdPutResponse: ...
```

### `client.admin_slack.test_slack_installation_api_v1_admin_slack_installations__slack_team_id__test_post`

`POST /api/v1/admin/slack/installations/{slack_team_id}/test`, operation reference `/paths/~1api~1v1~1admin~1slack~1installations~1{slack_team_id}~1test/post`

```python
def test_slack_installation_api_v1_admin_slack_installations__slack_team_id__test_post(
    *,
    slack_team_id: str,
    bot_id: UUID | UNSET = UNSET,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> TestSlackInstallationApiV1AdminSlackInstallationsSlackTeamIdTestPostResponse: ...
```

### `client.admin_slack.exchange_slack_oauth_code_api_v1_admin_slack_oauth_exchange_post`

`POST /api/v1/admin/slack/oauth/exchange`, operation reference `/paths/~1api~1v1~1admin~1slack~1oauth~1exchange/post`, request body as `body=` only (`application/json`)

```python
def exchange_slack_oauth_code_api_v1_admin_slack_oauth_exchange_post(
    *,
    bot_id: UUID | UNSET = UNSET,
    body: models.SlackOAuthExchangeRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ExchangeSlackOauthCodeApiV1AdminSlackOauthExchangePostResponse: ...
```

### `client.admin_slack.get_slack_oauth_install_url_api_v1_admin_slack_oauth_install_url_get`

`GET /api/v1/admin/slack/oauth/install-url`, operation reference `/paths/~1api~1v1~1admin~1slack~1oauth~1install-url/get`

```python
def get_slack_oauth_install_url_api_v1_admin_slack_oauth_install_url_get(
    *,
    redirect_uri: str | None | UNSET = UNSET,
    bot_id: UUID | UNSET = UNSET,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetSlackOauthInstallUrlApiV1AdminSlackOauthInstallUrlGetResponse: ...
```

### `client.admin_slack.get_slack_provisioner_api_v1_admin_slack_provisioning_get`

`GET /api/v1/admin/slack/provisioning`, operation reference `/paths/~1api~1v1~1admin~1slack~1provisioning/get`

```python
def get_slack_provisioner_api_v1_admin_slack_provisioning_get(
    *,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetSlackProvisionerApiV1AdminSlackProvisioningGetResponse: ...
```

### `client.admin_slack.configure_slack_provisioner_api_v1_admin_slack_provisioning_put`

`PUT /api/v1/admin/slack/provisioning`, operation reference `/paths/~1api~1v1~1admin~1slack~1provisioning/put`, request body as `body=` only (`application/json`)

```python
def configure_slack_provisioner_api_v1_admin_slack_provisioning_put(
    *,
    body: models.SlackProvisionerRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ConfigureSlackProvisionerApiV1AdminSlackProvisioningPutResponse: ...
```

### `client.admin_slack.get_slack_settings_api_v1_admin_slack_settings_get`

`GET /api/v1/admin/slack/settings`, operation reference `/paths/~1api~1v1~1admin~1slack~1settings/get`

```python
def get_slack_settings_api_v1_admin_slack_settings_get(
    *,
    bot_id: UUID | UNSET = UNSET,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetSlackSettingsApiV1AdminSlackSettingsGetResponse: ...
```

### `client.admin_slack.save_slack_settings_api_v1_admin_slack_settings_put`

`PUT /api/v1/admin/slack/settings`, operation reference `/paths/~1api~1v1~1admin~1slack~1settings/put`, request body as `body=` only (`application/json`)

```python
def save_slack_settings_api_v1_admin_slack_settings_put(
    *,
    bot_id: UUID | UNSET = UNSET,
    body: models.SlackAppSettingsRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> SaveSlackSettingsApiV1AdminSlackSettingsPutResponse: ...
```

### `client.admin_slack.list_slack_user_links_api_v1_admin_slack_user_links_get`

`GET /api/v1/admin/slack/user-links`, operation reference `/paths/~1api~1v1~1admin~1slack~1user-links/get`

```python
def list_slack_user_links_api_v1_admin_slack_user_links_get(
    *,
    slack_team_id: str | None | UNSET = UNSET,
    bot_id: UUID | UNSET = UNSET,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ListSlackUserLinksApiV1AdminSlackUserLinksGetResponse: ...
```

### `client.admin_slack.upsert_slack_user_link_api_v1_admin_slack_user_links_post`

`POST /api/v1/admin/slack/user-links`, operation reference `/paths/~1api~1v1~1admin~1slack~1user-links/post`, request body as `body=` only (`application/json`)

```python
def upsert_slack_user_link_api_v1_admin_slack_user_links_post(
    *,
    bot_id: UUID | UNSET = UNSET,
    body: models.SlackUserLinkRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> UpsertSlackUserLinkApiV1AdminSlackUserLinksPostResponse: ...
```

### `client.admin_slack.link_current_slack_user_api_v1_admin_slack_user_links_me_post`

`POST /api/v1/admin/slack/user-links/me`, operation reference `/paths/~1api~1v1~1admin~1slack~1user-links~1me/post`, request body as `body=` only (`application/json`)

```python
def link_current_slack_user_api_v1_admin_slack_user_links_me_post(
    *,
    body: models.SlackCurrentUserLinkRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> LinkCurrentSlackUserApiV1AdminSlackUserLinksMePostResponse: ...
```

### `client.admin_slack.unlink_slack_user_api_v1_admin_slack_user_links__link_id__delete`

`DELETE /api/v1/admin/slack/user-links/{link_id}`, operation reference `/paths/~1api~1v1~1admin~1slack~1user-links~1{link_id}/delete`

```python
def unlink_slack_user_api_v1_admin_slack_user_links__link_id__delete(
    *,
    link_id: UUID,
    bot_id: UUID | UNSET = UNSET,
    options: RequestOptions | None = None,
) -> UnlinkSlackUserApiV1AdminSlackUserLinksLinkIdDeleteResponse: ...
```

### `client.admin_slack.get_workspace_access_api_v1_admin_slack_workspaces__slack_team_id__access_get`

`GET /api/v1/admin/slack/workspaces/{slack_team_id}/access`, operation reference `/paths/~1api~1v1~1admin~1slack~1workspaces~1{slack_team_id}~1access/get`

```python
def get_workspace_access_api_v1_admin_slack_workspaces__slack_team_id__access_get(
    *,
    slack_team_id: str,
    bot_id: UUID | UNSET = UNSET,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetWorkspaceAccessApiV1AdminSlackWorkspacesSlackTeamIdAccessGetResponse: ...
```

### `client.admin_slack.set_workspace_access_api_v1_admin_slack_workspaces__slack_team_id__access_put`

`PUT /api/v1/admin/slack/workspaces/{slack_team_id}/access`, operation reference `/paths/~1api~1v1~1admin~1slack~1workspaces~1{slack_team_id}~1access/put`, request body as `body=` only (`application/json`)

```python
def set_workspace_access_api_v1_admin_slack_workspaces__slack_team_id__access_put(
    *,
    slack_team_id: str,
    bot_id: UUID | UNSET = UNSET,
    body: models.SlackWorkspaceAccessRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> SetWorkspaceAccessApiV1AdminSlackWorkspacesSlackTeamIdAccessPutResponse: ...
```

### `client.admin_usage.get_scoped_cache_report_api_v1_admin_usage_cache_reports_get`

`GET /api/v1/admin/usage/cache-reports`, operation reference `/paths/~1api~1v1~1admin~1usage~1cache-reports/get`

```python
def get_scoped_cache_report_api_v1_admin_usage_cache_reports_get(
    *,
    range: models.ApiV1AdminUsageCacheReportsGetQueryRangeParameter | UNSET = UNSET,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetScopedCacheReportApiV1AdminUsageCacheReportsGetResponse: ...
```

### `client.admin_usage.get_usage_enforcement_reconciliation_api_v1_admin_usage_enforcement_reconciliation_get`

`GET /api/v1/admin/usage/enforcement-reconciliation`, operation reference `/paths/~1api~1v1~1admin~1usage~1enforcement-reconciliation/get`

```python
def get_usage_enforcement_reconciliation_api_v1_admin_usage_enforcement_reconciliation_get(
    *,
    limit: int = 500,
    cursor: str | None | UNSET = UNSET,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetUsageEnforcementReconciliationApiV1AdminUsageEnforcementReconciliationGetResponse: ...
```

### `client.admin_usage.query_usage_enforcement_reconciliation_api_v1_admin_usage_enforcement_reconciliation_query_post`

`POST /api/v1/admin/usage/enforcement-reconciliation/query`, operation reference `/paths/~1api~1v1~1admin~1usage~1enforcement-reconciliation~1query/post`, request body as `body=` only (`application/json`)

```python
def query_usage_enforcement_reconciliation_api_v1_admin_usage_enforcement_reconciliation_query_post(
    *,
    body: models.UsageEnforcementQuery,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> QueryUsageEnforcementReconciliationApiV1AdminUsageEnforcementReconciliationQueryPostResponse: ...
```

### `client.admin_usage.get_usage_events_api_v1_admin_usage_events_get`

`GET /api/v1/admin/usage/events`, operation reference `/paths/~1api~1v1~1admin~1usage~1events/get`

```python
def get_usage_events_api_v1_admin_usage_events_get(
    *,
    range: models.ApiV1AdminUsageEventsGetQueryRangeParameter | UNSET = UNSET,
    limit: int = 100,
    offset: int = 0,
    cursor: str | None | UNSET = UNSET,
    user_id: str | None | UNSET = UNSET,
    agent_id: str | None | UNSET = UNSET,
    provider: str | None | UNSET = UNSET,
    model: str | None | UNSET = UNSET,
    success: bool | None | UNSET = UNSET,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetUsageEventsApiV1AdminUsageEventsGetResponse: ...
```

### `client.admin_usage.export_usage_events_csv_api_v1_admin_usage_events_csv_get`

`GET /api/v1/admin/usage/events.csv`, operation reference `/paths/~1api~1v1~1admin~1usage~1events.csv/get`

```python
def export_usage_events_csv_api_v1_admin_usage_events_csv_get(
    *,
    range: models.ApiV1AdminUsageEventsCsvGetQueryRangeParameter | UNSET = UNSET,
    limit: int = 500,
    offset: int = 0,
    cursor: str | None | UNSET = UNSET,
    user_id: str | None | UNSET = UNSET,
    agent_id: str | None | UNSET = UNSET,
    provider: str | None | UNSET = UNSET,
    model: str | None | UNSET = UNSET,
    success: bool | None | UNSET = UNSET,
    response_media_type: Literal['text/csv'] | None = None,
    options: RequestOptions | None = None,
) -> ExportUsageEventsCsvApiV1AdminUsageEventsCsvGetResponse: ...
```

### `client.admin_usage.get_usage_latency_stages_api_v1_admin_usage_latency_stages_get`

`GET /api/v1/admin/usage/latency-stages`, operation reference `/paths/~1api~1v1~1admin~1usage~1latency-stages/get`

```python
def get_usage_latency_stages_api_v1_admin_usage_latency_stages_get(
    *,
    range: models.ApiV1AdminUsageLatencyStagesGetQueryRangeParameter | UNSET = UNSET,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetUsageLatencyStagesApiV1AdminUsageLatencyStagesGetResponse: ...
```

### `client.admin_usage.get_usage_metrics_api_v1_admin_usage_metrics_get`

`GET /api/v1/admin/usage/metrics`, operation reference `/paths/~1api~1v1~1admin~1usage~1metrics/get`

```python
def get_usage_metrics_api_v1_admin_usage_metrics_get(
    *,
    range: models.ApiV1AdminUsageMetricsGetQueryRangeParameter | UNSET = UNSET,
    top_limit: int = 100,
    include_comparison: bool = True,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetUsageMetricsApiV1AdminUsageMetricsGetResponse: ...
```

### `client.admin_usage.get_usage_metrics_comparison_api_v1_admin_usage_metrics_comparison_get`

`GET /api/v1/admin/usage/metrics/comparison`, operation reference `/paths/~1api~1v1~1admin~1usage~1metrics~1comparison/get`

```python
def get_usage_metrics_comparison_api_v1_admin_usage_metrics_comparison_get(
    *,
    since: AwareDatetime,
    range: models.ApiV1AdminUsageMetricsComparisonGetQueryRangeParameter | UNSET = UNSET,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetUsageMetricsComparisonApiV1AdminUsageMetricsComparisonGetResponse: ...
```

### `client.admin_usage.get_skill_usage_api_v1_admin_usage_metrics_skills_get`

`GET /api/v1/admin/usage/metrics/skills`, operation reference `/paths/~1api~1v1~1admin~1usage~1metrics~1skills/get`

```python
def get_skill_usage_api_v1_admin_usage_metrics_skills_get(
    *,
    range: models.ApiV1AdminUsageMetricsSkillsGetQueryRangeParameter | UNSET = UNSET,
    skill_name: str | None | UNSET = UNSET,
    limit: int = 25,
    offset: int = 0,
    cursor: str | None | UNSET = UNSET,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetSkillUsageApiV1AdminUsageMetricsSkillsGetResponse: ...
```

### `client.admin_usage.get_prompt_composition_api_v1_admin_usage_prompt_composition_get`

`GET /api/v1/admin/usage/prompt-composition`, operation reference `/paths/~1api~1v1~1admin~1usage~1prompt-composition/get`

```python
def get_prompt_composition_api_v1_admin_usage_prompt_composition_get(
    *,
    range: models.ApiV1AdminUsagePromptCompositionGetQueryRangeParameter | UNSET = UNSET,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetPromptCompositionApiV1AdminUsagePromptCompositionGetResponse: ...
```

### `client.admin_usage.get_usage_summary_api_v1_admin_usage_summary_get`

`GET /api/v1/admin/usage/summary`, operation reference `/paths/~1api~1v1~1admin~1usage~1summary/get`

```python
def get_usage_summary_api_v1_admin_usage_summary_get(
    *,
    range: models.ApiV1AdminUsageSummaryGetQueryRangeParameter | UNSET = UNSET,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetUsageSummaryApiV1AdminUsageSummaryGetResponse: ...
```

### `client.admin_usage.get_usage_user_breakdown_api_v1_admin_usage_user_breakdown_get`

`GET /api/v1/admin/usage/user-breakdown`, operation reference `/paths/~1api~1v1~1admin~1usage~1user-breakdown/get`

```python
def get_usage_user_breakdown_api_v1_admin_usage_user_breakdown_get(
    *,
    range: models.ApiV1AdminUsageUserBreakdownGetQueryRangeParameter | UNSET = UNSET,
    user_id: str,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetUsageUserBreakdownApiV1AdminUsageUserBreakdownGetResponse: ...
```

### `client.agent_lab.list_agent_lab_candidates_api_v1_agent_lab_candidates_get`

`GET /api/v1/agent-lab/candidates`, operation reference `/paths/~1api~1v1~1agent-lab~1candidates/get`

```python
def list_agent_lab_candidates_api_v1_agent_lab_candidates_get(
    *,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ListAgentLabCandidatesApiV1AgentLabCandidatesGetResponse: ...
```

### `client.agent_lab.get_agent_lab_seed_api_v1_agent_lab_seed_get`

`GET /api/v1/agent-lab/seed`, operation reference `/paths/~1api~1v1~1agent-lab~1seed/get`

```python
def get_agent_lab_seed_api_v1_agent_lab_seed_get(
    *,
    source_conversation_id: str,
    source_assistant_part_id: str,
    source_user_part_id: str,
    source_agent_id: str,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetAgentLabSeedApiV1AgentLabSeedGetResponse: ...
```

### `client.agent_lab.list_agent_lab_sessions_api_v1_agent_lab_sessions_get`

`GET /api/v1/agent-lab/sessions`, operation reference `/paths/~1api~1v1~1agent-lab~1sessions/get`

```python
def list_agent_lab_sessions_api_v1_agent_lab_sessions_get(
    *,
    limit: int = 25,
    offset: int = 0,
    cursor: str | None | UNSET = UNSET,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ListAgentLabSessionsApiV1AgentLabSessionsGetResponse: ...
```

### `client.agent_lab.create_agent_lab_session_api_v1_agent_lab_sessions_post`

`POST /api/v1/agent-lab/sessions`, operation reference `/paths/~1api~1v1~1agent-lab~1sessions/post`, request body as `body=` only (`application/json`)

```python
def create_agent_lab_session_api_v1_agent_lab_sessions_post(
    *,
    body: models.AgentLabCreateSessionRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> CreateAgentLabSessionApiV1AgentLabSessionsPostResponse: ...
```

### `client.agent_lab.page_agent_lab_sessions_api_v1_agent_lab_sessions_page_get`

`GET /api/v1/agent-lab/sessions/page`, operation reference `/paths/~1api~1v1~1agent-lab~1sessions~1page/get`

```python
def page_agent_lab_sessions_api_v1_agent_lab_sessions_page_get(
    *,
    limit: int = 25,
    cursor: str | None | UNSET = UNSET,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> PageAgentLabSessionsApiV1AgentLabSessionsPageGetResponse: ...
```

### `client.agent_lab.delete_agent_lab_session_api_v1_agent_lab_sessions__session_id__delete`

`DELETE /api/v1/agent-lab/sessions/{session_id}`, operation reference `/paths/~1api~1v1~1agent-lab~1sessions~1{session_id}/delete`

```python
def delete_agent_lab_session_api_v1_agent_lab_sessions__session_id__delete(
    *,
    session_id: str,
    options: RequestOptions | None = None,
) -> DeleteAgentLabSessionApiV1AgentLabSessionsSessionIdDeleteResponse: ...
```

### `client.agent_lab.get_agent_lab_session_api_v1_agent_lab_sessions__session_id__get`

`GET /api/v1/agent-lab/sessions/{session_id}`, operation reference `/paths/~1api~1v1~1agent-lab~1sessions~1{session_id}/get`

```python
def get_agent_lab_session_api_v1_agent_lab_sessions__session_id__get(
    *,
    session_id: str,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetAgentLabSessionApiV1AgentLabSessionsSessionIdGetResponse: ...
```

### `client.agent_lab.add_agent_lab_candidate_api_v1_agent_lab_sessions__session_id__candidates_post`

`POST /api/v1/agent-lab/sessions/{session_id}/candidates`, operation reference `/paths/~1api~1v1~1agent-lab~1sessions~1{session_id}~1candidates/post`, request body as `body=` only (`application/json`)

```python
def add_agent_lab_candidate_api_v1_agent_lab_sessions__session_id__candidates_post(
    *,
    session_id: str,
    body: models.AgentLabCandidateMutationRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> AddAgentLabCandidateApiV1AgentLabSessionsSessionIdCandidatesPostResponse: ...
```

### `client.agent_lab.remove_agent_lab_candidate_api_v1_agent_lab_sessions__session_id__candidates__candidate_id__delete`

`DELETE /api/v1/agent-lab/sessions/{session_id}/candidates/{candidate_id}`, operation reference `/paths/~1api~1v1~1agent-lab~1sessions~1{session_id}~1candidates~1{candidate_id}/delete`

```python
def remove_agent_lab_candidate_api_v1_agent_lab_sessions__session_id__candidates__candidate_id__delete(
    *,
    session_id: str,
    candidate_id: str,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> RemoveAgentLabCandidateApiV1AgentLabSessionsSessionIdCandidatesCandidateIdDeleteResponse: ...
```

### `client.agent_lab.replace_agent_lab_candidate_api_v1_agent_lab_sessions__session_id__candidates__candidate_id__patch`

`PATCH /api/v1/agent-lab/sessions/{session_id}/candidates/{candidate_id}`, operation reference `/paths/~1api~1v1~1agent-lab~1sessions~1{session_id}~1candidates~1{candidate_id}/patch`, request body as `body=` only (`application/json`)

```python
def replace_agent_lab_candidate_api_v1_agent_lab_sessions__session_id__candidates__candidate_id__patch(
    *,
    session_id: str,
    candidate_id: str,
    body: models.AgentLabCandidateMutationRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ReplaceAgentLabCandidateApiV1AgentLabSessionsSessionIdCandidatesCandidateIdPatchResponse: ...
```

### `client.agent_lab.update_agent_lab_candidate_overrides_api_v1_agent_lab_sessions__session_id__candidates__candidate_id__overrides_patch`

`PATCH /api/v1/agent-lab/sessions/{session_id}/candidates/{candidate_id}/overrides`, operation reference `/paths/~1api~1v1~1agent-lab~1sessions~1{session_id}~1candidates~1{candidate_id}~1overrides/patch`, request body as `body=` only (`application/json`)

```python
def update_agent_lab_candidate_overrides_api_v1_agent_lab_sessions__session_id__candidates__candidate_id__overrides_patch(
    *,
    session_id: str,
    candidate_id: str,
    body: models.AgentLabUpdateCandidateOverridesRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> UpdateAgentLabCandidateOverridesApiV1AgentLabSessionsSessionIdCandidatesCandidateIdOverridesPatchResponse: ...
```

### `client.agent_lab.list_comparisons_api_v1_agent_lab_sessions__session_id__comparisons_get`

`GET /api/v1/agent-lab/sessions/{session_id}/comparisons`, operation reference `/paths/~1api~1v1~1agent-lab~1sessions~1{session_id}~1comparisons/get`

```python
def list_comparisons_api_v1_agent_lab_sessions__session_id__comparisons_get(
    *,
    session_id: str,
    before_seq: int | None | UNSET = UNSET,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ListComparisonsApiV1AgentLabSessionsSessionIdComparisonsGetResponse: ...
```

### `client.agent_lab_evaluations.saved_agent_evaluation_api_v1_agent_lab_sessions__session_id__created_agents__agent_id__evaluation_get`

`GET /api/v1/agent-lab/sessions/{session_id}/created-agents/{agent_id}/evaluation`, operation reference `/paths/~1api~1v1~1agent-lab~1sessions~1{session_id}~1created-agents~1{agent_id}~1evaluation/get`

```python
def saved_agent_evaluation_api_v1_agent_lab_sessions__session_id__created_agents__agent_id__evaluation_get(
    *,
    session_id: str,
    agent_id: str,
    source_change_id: str | None | UNSET = UNSET,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> SavedAgentEvaluationApiV1AgentLabSessionsSessionIdCreatedAgentsAgentIdEvaluationGetResponse: ...
```

### `client.agent_lab_evaluations.evaluate_saved_agent_api_v1_agent_lab_sessions__session_id__created_agents__agent_id__evaluation_post`

`POST /api/v1/agent-lab/sessions/{session_id}/created-agents/{agent_id}/evaluation`, operation reference `/paths/~1api~1v1~1agent-lab~1sessions~1{session_id}~1created-agents~1{agent_id}~1evaluation/post`, request body as `body=` only (`application/json`)

```python
def evaluate_saved_agent_api_v1_agent_lab_sessions__session_id__created_agents__agent_id__evaluation_post(
    *,
    session_id: str,
    agent_id: str,
    source_change_id: str | None | UNSET = UNSET,
    Idempotency_Key: str,
    body: models.SavedAgentEvaluationRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> EvaluateSavedAgentApiV1AgentLabSessionsSessionIdCreatedAgentsAgentIdEvaluationPostResponse: ...
```

### `client.agent_lab_evaluations.evaluate_lab_configurations_api_v1_agent_lab_sessions__session_id__evaluations_post`

`POST /api/v1/agent-lab/sessions/{session_id}/evaluations`, operation reference `/paths/~1api~1v1~1agent-lab~1sessions~1{session_id}~1evaluations/post`, request body as `body=` only (`application/json`)

```python
def evaluate_lab_configurations_api_v1_agent_lab_sessions__session_id__evaluations_post(
    *,
    session_id: str,
    Idempotency_Key: str,
    body: models.LabEvaluationRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> EvaluateLabConfigurationsApiV1AgentLabSessionsSessionIdEvaluationsPostResponse: ...
```

### `client.agent_lab.list_agent_lab_messages_api_v1_agent_lab_sessions__session_id__messages_get`

`GET /api/v1/agent-lab/sessions/{session_id}/messages`, operation reference `/paths/~1api~1v1~1agent-lab~1sessions~1{session_id}~1messages/get`

```python
def list_agent_lab_messages_api_v1_agent_lab_sessions__session_id__messages_get(
    *,
    session_id: str,
    before_seq: int,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ListAgentLabMessagesApiV1AgentLabSessionsSessionIdMessagesGetResponse: ...
```

### `client.agent_lab.create_agent_lab_message_api_v1_agent_lab_sessions__session_id__messages_post`

`POST /api/v1/agent-lab/sessions/{session_id}/messages`, operation reference `/paths/~1api~1v1~1agent-lab~1sessions~1{session_id}~1messages/post`, request body as `body=` only (`application/json`)

```python
def create_agent_lab_message_api_v1_agent_lab_sessions__session_id__messages_post(
    *,
    session_id: str,
    body: models.AgentLabCreateMessageRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> CreateAgentLabMessageApiV1AgentLabSessionsSessionIdMessagesPostResponse: ...
```

### `client.agent_lab.create_comparison_api_v1_agent_lab_sessions__session_id__messages__message_id__comparisons_post`

`POST /api/v1/agent-lab/sessions/{session_id}/messages/{message_id}/comparisons`, operation reference `/paths/~1api~1v1~1agent-lab~1sessions~1{session_id}~1messages~1{message_id}~1comparisons/post`, request body as `body=` only (`application/json`)

```python
def create_comparison_api_v1_agent_lab_sessions__session_id__messages__message_id__comparisons_post(
    *,
    session_id: str,
    message_id: str,
    Idempotency_Key: UUID,
    body: models.AgentLabComparisonRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> CreateComparisonApiV1AgentLabSessionsSessionIdMessagesMessageIdComparisonsPostResponse: ...
```

### `client.agent_lab_datasets.prepare_lab_dataset_question_api_v1_agent_lab_sessions__session_id__messages__message_id__dataset_question_get`

`GET /api/v1/agent-lab/sessions/{session_id}/messages/{message_id}/dataset-question`, operation reference `/paths/~1api~1v1~1agent-lab~1sessions~1{session_id}~1messages~1{message_id}~1dataset-question/get`

```python
def prepare_lab_dataset_question_api_v1_agent_lab_sessions__session_id__messages__message_id__dataset_question_get(
    *,
    session_id: str,
    message_id: str,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> PrepareLabDatasetQuestionApiV1AgentLabSessionsSessionIdMessagesMessageIdDatasetQuestionGetResponse: ...
```

### `client.agent_lab.update_agent_lab_message_response_api_v1_agent_lab_sessions__session_id__messages__message_id__responses__candidate_id__patch`

`PATCH /api/v1/agent-lab/sessions/{session_id}/messages/{message_id}/responses/{candidate_id}`, operation reference `/paths/~1api~1v1~1agent-lab~1sessions~1{session_id}~1messages~1{message_id}~1responses~1{candidate_id}/patch`, request body as `body=` only (`application/json`)

```python
def update_agent_lab_message_response_api_v1_agent_lab_sessions__session_id__messages__message_id__responses__candidate_id__patch(
    *,
    session_id: str,
    message_id: str,
    candidate_id: str,
    body: models.AgentLabUpdateMessageResponseRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> UpdateAgentLabMessageResponseApiV1AgentLabSessionsSessionIdMessagesMessageIdResponsesCandidateIdPatchResponse: ...
```

### `client.agent_lab.promote_agent_lab_response_api_v1_agent_lab_sessions__session_id__messages__message_id__responses__candidate_id__promote_post`

`POST /api/v1/agent-lab/sessions/{session_id}/messages/{message_id}/responses/{candidate_id}/promote`, operation reference `/paths/~1api~1v1~1agent-lab~1sessions~1{session_id}~1messages~1{message_id}~1responses~1{candidate_id}~1promote/post`, request body as `body=` only (`application/json`)

```python
def promote_agent_lab_response_api_v1_agent_lab_sessions__session_id__messages__message_id__responses__candidate_id__promote_post(
    *,
    session_id: str,
    message_id: str,
    candidate_id: str,
    body: models.AgentLabPromotionRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> PromoteAgentLabResponseApiV1AgentLabSessionsSessionIdMessagesMessageIdResponsesCandidateIdPromotePostResponse: ...
```

### `client.agent_lab.retry_agent_lab_message_response_api_v1_agent_lab_sessions__session_id__messages__message_id__responses__candidate_id__retry_post`

`POST /api/v1/agent-lab/sessions/{session_id}/messages/{message_id}/responses/{candidate_id}/retry`, operation reference `/paths/~1api~1v1~1agent-lab~1sessions~1{session_id}~1messages~1{message_id}~1responses~1{candidate_id}~1retry/post`, request body as `body=` only (`application/json`)

```python
def retry_agent_lab_message_response_api_v1_agent_lab_sessions__session_id__messages__message_id__responses__candidate_id__retry_post(
    *,
    session_id: str,
    message_id: str,
    candidate_id: str,
    body: models.AgentLabRetryMessageResponseRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> RetryAgentLabMessageResponseApiV1AgentLabSessionsSessionIdMessagesMessageIdResponsesCandidateIdRetryPostResponse: ...
```

### `client.agent_lab.start_agent_lab_message_response_api_v1_agent_lab_sessions__session_id__messages__message_id__responses__candidate_id__start_post`

`POST /api/v1/agent-lab/sessions/{session_id}/messages/{message_id}/responses/{candidate_id}/start`, operation reference `/paths/~1api~1v1~1agent-lab~1sessions~1{session_id}~1messages~1{message_id}~1responses~1{candidate_id}~1start/post`, request body as `body=` only (`application/json`)

```python
def start_agent_lab_message_response_api_v1_agent_lab_sessions__session_id__messages__message_id__responses__candidate_id__start_post(
    *,
    session_id: str,
    message_id: str,
    candidate_id: str,
    body: models.AgentLabRetryMessageResponseRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> StartAgentLabMessageResponseApiV1AgentLabSessionsSessionIdMessagesMessageIdResponsesCandidateIdStartPostResponse: ...
```

### `client.agent_lab.get_recommendation_receipts_api_v1_agent_lab_sessions__session_id__recommendation_receipts_get`

`GET /api/v1/agent-lab/sessions/{session_id}/recommendation-receipts`, operation reference `/paths/~1api~1v1~1agent-lab~1sessions~1{session_id}~1recommendation-receipts/get`

```python
def get_recommendation_receipts_api_v1_agent_lab_sessions__session_id__recommendation_receipts_get(
    *,
    session_id: str,
    before_seq: int | None | UNSET = UNSET,
    limit: int = 20,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetRecommendationReceiptsApiV1AgentLabSessionsSessionIdRecommendationReceiptsGetResponse: ...
```

### `client.agent_lab.get_agent_lab_recommendation_state_api_v1_agent_lab_sessions__session_id__recommendations_get`

`GET /api/v1/agent-lab/sessions/{session_id}/recommendations`, operation reference `/paths/~1api~1v1~1agent-lab~1sessions~1{session_id}~1recommendations/get`

```python
def get_agent_lab_recommendation_state_api_v1_agent_lab_sessions__session_id__recommendations_get(
    *,
    session_id: str,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetAgentLabRecommendationStateApiV1AgentLabSessionsSessionIdRecommendationsGetResponse: ...
```

### `client.agent_lab.generate_agent_lab_recommendations_api_v1_agent_lab_sessions__session_id__recommendations_post`

`POST /api/v1/agent-lab/sessions/{session_id}/recommendations`, operation reference `/paths/~1api~1v1~1agent-lab~1sessions~1{session_id}~1recommendations/post`, request body as `body=` only (`application/json`)

```python
def generate_agent_lab_recommendations_api_v1_agent_lab_sessions__session_id__recommendations_post(
    *,
    session_id: str,
    body: models.AgentLabRecommendationRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GenerateAgentLabRecommendationsApiV1AgentLabSessionsSessionIdRecommendationsPostResponse: ...
```

### `client.agent_lab.update_agent_lab_recommendation_api_v1_agent_lab_sessions__session_id__recommendations_proposals__proposal_id__patch`

`PATCH /api/v1/agent-lab/sessions/{session_id}/recommendations/proposals/{proposal_id}`, operation reference `/paths/~1api~1v1~1agent-lab~1sessions~1{session_id}~1recommendations~1proposals~1{proposal_id}/patch`, request body as `body=` only (`application/json`)

```python
def update_agent_lab_recommendation_api_v1_agent_lab_sessions__session_id__recommendations_proposals__proposal_id__patch(
    *,
    session_id: str,
    proposal_id: str,
    body: models.AgentLabProposalUpdateRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> UpdateAgentLabRecommendationApiV1AgentLabSessionsSessionIdRecommendationsProposalsProposalIdPatchResponse: ...
```

### `client.agent_lab.approve_agent_lab_recommendation_api_v1_agent_lab_sessions__session_id__recommendations_proposals__proposal_id__approve_post`

`POST /api/v1/agent-lab/sessions/{session_id}/recommendations/proposals/{proposal_id}/approve`, operation reference `/paths/~1api~1v1~1agent-lab~1sessions~1{session_id}~1recommendations~1proposals~1{proposal_id}~1approve/post`, request body as `body=` only (`application/json`)

```python
def approve_agent_lab_recommendation_api_v1_agent_lab_sessions__session_id__recommendations_proposals__proposal_id__approve_post(
    *,
    session_id: str,
    proposal_id: str,
    body: models.ApiV1AgentLabSessionsSessionIdRecommendationsProposalsProposalIdApprovePostRequest | UNSET = UNSET,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ApproveAgentLabRecommendationApiV1AgentLabSessionsSessionIdRecommendationsProposalsProposalIdApprovePostResponse: ...
```

### `client.agent_lab.reject_agent_lab_recommendation_api_v1_agent_lab_sessions__session_id__recommendations_proposals__proposal_id__reject_post`

`POST /api/v1/agent-lab/sessions/{session_id}/recommendations/proposals/{proposal_id}/reject`, operation reference `/paths/~1api~1v1~1agent-lab~1sessions~1{session_id}~1recommendations~1proposals~1{proposal_id}~1reject/post`

```python
def reject_agent_lab_recommendation_api_v1_agent_lab_sessions__session_id__recommendations_proposals__proposal_id__reject_post(
    *,
    session_id: str,
    proposal_id: str,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> RejectAgentLabRecommendationApiV1AgentLabSessionsSessionIdRecommendationsProposalsProposalIdRejectPostResponse: ...
```

### `client.agent_lab.get_agent_lab_mock_tool_catalog_api_v1_agent_lab_tool_mock_catalog_get`

`GET /api/v1/agent-lab/tool-mock-catalog`, operation reference `/paths/~1api~1v1~1agent-lab~1tool-mock-catalog/get`

```python
def get_agent_lab_mock_tool_catalog_api_v1_agent_lab_tool_mock_catalog_get(
    *,
    limit: int = 100,
    offset: int = 0,
    cursor: str | None | UNSET = UNSET,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetAgentLabMockToolCatalogApiV1AgentLabToolMockCatalogGetResponse: ...
```

### `client.agent_lab.page_agent_lab_mock_tool_catalog_api_v1_agent_lab_tool_mock_catalog_page_get`

`GET /api/v1/agent-lab/tool-mock-catalog/page`, operation reference `/paths/~1api~1v1~1agent-lab~1tool-mock-catalog~1page/get`

```python
def page_agent_lab_mock_tool_catalog_api_v1_agent_lab_tool_mock_catalog_page_get(
    *,
    limit: int = 100,
    cursor: str | None | UNSET = UNSET,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> PageAgentLabMockToolCatalogApiV1AgentLabToolMockCatalogPageGetResponse: ...
```

### `client.agent_mcp_server.get_my_mcp_connections_api_v1_agent_mcp_connections_get`

`GET /api/v1/agent-mcp-connections`, operation reference `/paths/~1api~1v1~1agent-mcp-connections/get`

```python
def get_my_mcp_connections_api_v1_agent_mcp_connections_get(
    *,
    limit: int = 50,
    offset: int = 0,
    cursor: str | None | UNSET = UNSET,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetMyMcpConnectionsApiV1AgentMcpConnectionsGetResponse: ...
```

### `client.agent_mcp_server.delete_my_mcp_connection_api_v1_agent_mcp_connections__grant_id__delete`

`DELETE /api/v1/agent-mcp-connections/{grant_id}`, operation reference `/paths/~1api~1v1~1agent-mcp-connections~1{grant_id}/delete`

```python
def delete_my_mcp_connection_api_v1_agent_mcp_connections__grant_id__delete(
    *,
    grant_id: UUID,
    options: RequestOptions | None = None,
) -> DeleteMyMcpConnectionApiV1AgentMcpConnectionsGrantIdDeleteResponse: ...
```

### `client.agents.list_agents_api_v1_agents_get`

`GET /api/v1/agents`, operation reference `/paths/~1api~1v1~1agents/get`

```python
def list_agents_api_v1_agents_get(
    *,
    include_unavailable: bool = False,
    name: str | None | UNSET = UNSET,
    limit: int = 200,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ListAgentsApiV1AgentsGetResponse: ...
```

### `client.agents.create_agent_api_v1_agents_post`

`POST /api/v1/agents`, operation reference `/paths/~1api~1v1~1agents/post`, request body as `body=` only (`application/json`)

```python
def create_agent_api_v1_agents_post(
    *,
    body: models.AgentCreateRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> CreateAgentApiV1AgentsPostResponse: ...
```

### `client.resource_drafts.create_agent_from_draft_api_v1_agents_from_draft_post`

`POST /api/v1/agents/from-draft`, operation reference `/paths/~1api~1v1~1agents~1from-draft/post`, request body as `body=` only (`application/json`)

```python
def create_agent_from_draft_api_v1_agents_from_draft_post(
    *,
    body: models.ResourceFromDraftRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> CreateAgentFromDraftApiV1AgentsFromDraftPostResponse: ...
```

### `client.agents_1.import_agent_api_v1_agents_import_post`

`POST /api/v1/agents/import`, operation reference `/paths/~1api~1v1~1agents~1import/post`, request body as `body=` only (`application/json`)

```python
def import_agent_api_v1_agents_import_post(
    *,
    body: models.ImportAgentRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ImportAgentApiV1AgentsImportPostResponse: ...
```

### `client.agents.get_new_agent_template_api_v1_agents_new_agent_template_get`

`GET /api/v1/agents/new-agent-template`, operation reference `/paths/~1api~1v1~1agents~1new-agent-template/get`

```python
def get_new_agent_template_api_v1_agents_new_agent_template_get(
    *,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetNewAgentTemplateApiV1AgentsNewAgentTemplateGetResponse: ...
```

### `client.prompt_blocks.get_new_agent_prompt_block_catalog_api_v1_agents_new_agent_template_prompt_blocks_get`

`GET /api/v1/agents/new-agent-template/prompt-blocks`, operation reference `/paths/~1api~1v1~1agents~1new-agent-template~1prompt-blocks/get`

```python
def get_new_agent_prompt_block_catalog_api_v1_agents_new_agent_template_prompt_blocks_get(
    *,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetNewAgentPromptBlockCatalogApiV1AgentsNewAgentTemplatePromptBlocksGetResponse: ...
```

### `client.prompt_blocks.preview_prospective_agent_prompt_api_v1_agents_preview_post`

`POST /api/v1/agents/preview`, operation reference `/paths/~1api~1v1~1agents~1preview/post`, request body as `body=` only (`application/json`)

```python
def preview_prospective_agent_prompt_api_v1_agents_preview_post(
    *,
    body: models.ProspectiveSystemPromptPreviewRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> PreviewProspectiveAgentPromptApiV1AgentsPreviewPostResponse: ...
```

### `client.agents.delete_agent_api_v1_agents__agent_id__delete`

`DELETE /api/v1/agents/{agent_id}`, operation reference `/paths/~1api~1v1~1agents~1{agent_id}/delete`

```python
def delete_agent_api_v1_agents__agent_id__delete(
    *,
    agent_id: str,
    options: RequestOptions | None = None,
) -> DeleteAgentApiV1AgentsAgentIdDeleteResponse: ...
```

### `client.agents.get_agent_api_v1_agents__agent_id__get`

`GET /api/v1/agents/{agent_id}`, operation reference `/paths/~1api~1v1~1agents~1{agent_id}/get`

```python
def get_agent_api_v1_agents__agent_id__get(
    *,
    agent_id: str,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetAgentApiV1AgentsAgentIdGetResponse: ...
```

### `client.agents.update_agent_api_v1_agents__agent_id__patch`

`PATCH /api/v1/agents/{agent_id}`, operation reference `/paths/~1api~1v1~1agents~1{agent_id}/patch`, request body as `body=` only (`application/json`)

```python
def update_agent_api_v1_agents__agent_id__patch(
    *,
    agent_id: str,
    body: models.AgentUpdateRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> UpdateAgentApiV1AgentsAgentIdPatchResponse: ...
```

### `client.artifact_types.list_agent_artifact_types_api_v1_agents__agent_id__artifact_types_get`

`GET /api/v1/agents/{agent_id}/artifact-types`, operation reference `/paths/~1api~1v1~1agents~1{agent_id}~1artifact-types/get`

```python
def list_agent_artifact_types_api_v1_agents__agent_id__artifact_types_get(
    *,
    agent_id: str,
    include_unavailable: bool = False,
    limit: int = 200,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ListAgentArtifactTypesApiV1AgentsAgentIdArtifactTypesGetResponse: ...
```

### `client.artifact_types.unassign_agent_artifact_types_api_v1_agents__agent_id__artifact_types__artifact_type_id__delete`

`DELETE /api/v1/agents/{agent_id}/artifact-types/{artifact_type_id}`, operation reference `/paths/~1api~1v1~1agents~1{agent_id}~1artifact-types~1{artifact_type_id}/delete`

```python
def unassign_agent_artifact_types_api_v1_agents__agent_id__artifact_types__artifact_type_id__delete(
    *,
    agent_id: str,
    artifact_type_id: UUID,
    options: RequestOptions | None = None,
) -> UnassignAgentArtifactTypesApiV1AgentsAgentIdArtifactTypesArtifactTypeIdDeleteResponse: ...
```

### `client.artifact_types.assign_agent_artifact_types_api_v1_agents__agent_id__artifact_types__artifact_type_id__put`

`PUT /api/v1/agents/{agent_id}/artifact-types/{artifact_type_id}`, operation reference `/paths/~1api~1v1~1agents~1{agent_id}~1artifact-types~1{artifact_type_id}/put`

```python
def assign_agent_artifact_types_api_v1_agents__agent_id__artifact_types__artifact_type_id__put(
    *,
    agent_id: str,
    artifact_type_id: UUID,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> AssignAgentArtifactTypesApiV1AgentsAgentIdArtifactTypesArtifactTypeIdPutResponse: ...
```

### `client.attachments.list_attachments_api_v1_agents__agent_id__attachments_get`

`GET /api/v1/agents/{agent_id}/attachments`, operation reference `/paths/~1api~1v1~1agents~1{agent_id}~1attachments/get`

```python
def list_attachments_api_v1_agents__agent_id__attachments_get(
    *,
    agent_id: str,
    conversation_id: str | None | UNSET = UNSET,
    file_type: str | None | UNSET = UNSET,
    file_types: list[str] | None | UNSET = UNSET,
    query: str | None | UNSET = UNSET,
    size_category: str | None | UNSET = UNSET,
    limit: int = 20,
    offset: int = 0,
    cursor: str | None | UNSET = UNSET,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ListAttachmentsApiV1AgentsAgentIdAttachmentsGetResponse: ...
```

### `client.attachments.upload_attachment_api_v1_agents__agent_id__attachments_post`

`POST /api/v1/agents/{agent_id}/attachments`, operation reference `/paths/~1api~1v1~1agents~1{agent_id}~1attachments/post`, request body as `body=` only (`multipart/form-data`)

```python
def upload_attachment_api_v1_agents__agent_id__attachments_post(
    *,
    agent_id: str,
    body: MultipartBody[str | JSONValue],
    media_type: Literal['multipart/form-data'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> UploadAttachmentApiV1AgentsAgentIdAttachmentsPostResponse: ...
```

### `client.attachments.delete_attachment_endpoint_api_v1_agents__agent_id__attachments__file_id__delete`

`DELETE /api/v1/agents/{agent_id}/attachments/{file_id}`, operation reference `/paths/~1api~1v1~1agents~1{agent_id}~1attachments~1{file_id}/delete`

```python
def delete_attachment_endpoint_api_v1_agents__agent_id__attachments__file_id__delete(
    *,
    agent_id: str,
    file_id: str,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> DeleteAttachmentEndpointApiV1AgentsAgentIdAttachmentsFileIdDeleteResponse: ...
```

### `client.attachments.get_attachment_details_api_v1_agents__agent_id__attachments__file_id__get`

`GET /api/v1/agents/{agent_id}/attachments/{file_id}`, operation reference `/paths/~1api~1v1~1agents~1{agent_id}~1attachments~1{file_id}/get`

```python
def get_attachment_details_api_v1_agents__agent_id__attachments__file_id__get(
    *,
    agent_id: str,
    file_id: str,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetAttachmentDetailsApiV1AgentsAgentIdAttachmentsFileIdGetResponse: ...
```

### `client.attachments.get_attachment_content_endpoint_api_v1_agents__agent_id__attachments__file_id__content_get`

`GET /api/v1/agents/{agent_id}/attachments/{file_id}/content`, operation reference `/paths/~1api~1v1~1agents~1{agent_id}~1attachments~1{file_id}~1content/get`

```python
def get_attachment_content_endpoint_api_v1_agents__agent_id__attachments__file_id__content_get(
    *,
    agent_id: str,
    file_id: str,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetAttachmentContentEndpointApiV1AgentsAgentIdAttachmentsFileIdContentGetResponse: ...
```

### `client.attachments.download_attachment_api_v1_agents__agent_id__attachments__file_id__download_get`

`GET /api/v1/agents/{agent_id}/attachments/{file_id}/download`, operation reference `/paths/~1api~1v1~1agents~1{agent_id}~1attachments~1{file_id}~1download/get`

```python
def download_attachment_api_v1_agents__agent_id__attachments__file_id__download_get(
    *,
    agent_id: str,
    file_id: str,
    response_media_type: str | None = None,
    options: RequestOptions | None = None,
) -> DownloadAttachmentApiV1AgentsAgentIdAttachmentsFileIdDownloadGetResponse: ...
```

### `client.agent_execution.chat_with_agent_api_v1_agents__agent_id__chat_post`

`POST /api/v1/agents/{agent_id}/chat`, operation reference `/paths/~1api~1v1~1agents~1{agent_id}~1chat/post`, request body as `body=` only (`application/json`)

```python
def chat_with_agent_api_v1_agents__agent_id__chat_post(
    *,
    agent_id: str,
    body: models.BaseAgentRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json', 'text/event-stream'] | None = None,
    options: RequestOptions | None = None,
) -> ChatWithAgentApiV1AgentsAgentIdChatPostResponse: ...
```

`resources/agent_execution/_sync.py` also declares overloads of the method, which narrow its body or its result by the media types a call chooses.

### `client.agents.get_agent_context_api_v1_agents__agent_id__context_get`

`GET /api/v1/agents/{agent_id}/context`, operation reference `/paths/~1api~1v1~1agents~1{agent_id}~1context/get`

```python
def get_agent_context_api_v1_agents__agent_id__context_get(
    *,
    agent_id: str,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetAgentContextApiV1AgentsAgentIdContextGetResponse: ...
```

### `client.agent_execution.compress_conversation_history_api_v1_agents__agent_id__conversations__conversation_id__compress_post`

`POST /api/v1/agents/{agent_id}/conversations/{conversation_id}/compress`, operation reference `/paths/~1api~1v1~1agents~1{agent_id}~1conversations~1{conversation_id}~1compress/post`

```python
def compress_conversation_history_api_v1_agents__agent_id__conversations__conversation_id__compress_post(
    *,
    agent_id: str,
    conversation_id: str,
    response_media_type: Literal['text/event-stream'] | None = None,
    options: RequestOptions | None = None,
) -> CompressConversationHistoryApiV1AgentsAgentIdConversationsConversationIdCompressPostResponse: ...
```

### `client.agents_1.export_agent_api_v1_agents__agent_id__export_get`

`GET /api/v1/agents/{agent_id}/export`, operation reference `/paths/~1api~1v1~1agents~1{agent_id}~1export/get`

```python
def export_agent_api_v1_agents__agent_id__export_get(
    *,
    agent_id: str,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ExportAgentApiV1AgentsAgentIdExportGetResponse: ...
```

### `client.guardrails.list_agent_guardrails_api_v1_agents__agent_id__guardrails_get`

`GET /api/v1/agents/{agent_id}/guardrails`, operation reference `/paths/~1api~1v1~1agents~1{agent_id}~1guardrails/get`

```python
def list_agent_guardrails_api_v1_agents__agent_id__guardrails_get(
    *,
    agent_id: str,
    include_unavailable: bool = False,
    limit: int = 200,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ListAgentGuardrailsApiV1AgentsAgentIdGuardrailsGetResponse: ...
```

### `client.guardrails.unassign_agent_guardrails_api_v1_agents__agent_id__guardrails__guardrail_id__delete`

`DELETE /api/v1/agents/{agent_id}/guardrails/{guardrail_id}`, operation reference `/paths/~1api~1v1~1agents~1{agent_id}~1guardrails~1{guardrail_id}/delete`

```python
def unassign_agent_guardrails_api_v1_agents__agent_id__guardrails__guardrail_id__delete(
    *,
    agent_id: str,
    guardrail_id: str,
    options: RequestOptions | None = None,
) -> UnassignAgentGuardrailsApiV1AgentsAgentIdGuardrailsGuardrailIdDeleteResponse: ...
```

### `client.guardrails.assign_agent_guardrails_api_v1_agents__agent_id__guardrails__guardrail_id__put`

`PUT /api/v1/agents/{agent_id}/guardrails/{guardrail_id}`, operation reference `/paths/~1api~1v1~1agents~1{agent_id}~1guardrails~1{guardrail_id}/put`, request body as `body=` only (`application/json`)

```python
def assign_agent_guardrails_api_v1_agents__agent_id__guardrails__guardrail_id__put(
    *,
    agent_id: str,
    guardrail_id: str,
    body: models.ApiV1AgentsAgentIdGuardrailsGuardrailIdPutRequest | UNSET = UNSET,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> AssignAgentGuardrailsApiV1AgentsAgentIdGuardrailsGuardrailIdPutResponse: ...
```

### `client.integration_actions.integration_action_states_api_v1_agents__agent_id__integration_actions_states_post`

`POST /api/v1/agents/{agent_id}/integration-actions/states`, operation reference `/paths/~1api~1v1~1agents~1{agent_id}~1integration-actions~1states/post`, request body as `body=` only (`application/json`)

```python
def integration_action_states_api_v1_agents__agent_id__integration_actions_states_post(
    *,
    agent_id: str,
    body: models.IntegrationActionStatesRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> IntegrationActionStatesApiV1AgentsAgentIdIntegrationActionsStatesPostResponse: ...
```

### `client.integration_actions.integration_states_api_v1_agents__agent_id__integrations_states_get`

`GET /api/v1/agents/{agent_id}/integrations/states`, operation reference `/paths/~1api~1v1~1agents~1{agent_id}~1integrations~1states/get`

```python
def integration_states_api_v1_agents__agent_id__integrations_states_get(
    *,
    agent_id: str,
    entry_ids: list[str] | None | UNSET = UNSET,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> IntegrationStatesApiV1AgentsAgentIdIntegrationsStatesGetResponse: ...
```

### `client.integrations.add_integration_to_agent_api_v1_agents__agent_id__integrations__entry_id__add_post`

`POST /api/v1/agents/{agent_id}/integrations/{entry_id}:add`, operation reference `/paths/~1api~1v1~1agents~1{agent_id}~1integrations~1{entry_id}:add/post`, request body as `body=` only (`application/json`)

```python
def add_integration_to_agent_api_v1_agents__agent_id__integrations__entry_id__add_post(
    *,
    agent_id: str,
    entry_id: str,
    body: models.ApiV1AgentsAgentIdIntegrationsEntryIdAddPostRequest | UNSET = UNSET,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> AddIntegrationToAgentApiV1AgentsAgentIdIntegrationsEntryIdAddPostResponse: ...
```

### `client.integrations.retry_attention_action_api_v1_agents__agent_id__integrations__entry_id__retry_post`

`POST /api/v1/agents/{agent_id}/integrations/{entry_id}:retry`, operation reference `/paths/~1api~1v1~1agents~1{agent_id}~1integrations~1{entry_id}:retry/post`, request body as `body=` only (`application/json`)

```python
def retry_attention_action_api_v1_agents__agent_id__integrations__entry_id__retry_post(
    *,
    agent_id: str,
    entry_id: str,
    body: models.EmptyAction,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> RetryAttentionActionApiV1AgentsAgentIdIntegrationsEntryIdRetryPostResponse: ...
```

### `client.knowledge_bases.list_agent_knowledge_bases_api_v1_agents__agent_id__knowledge_bases_get`

`GET /api/v1/agents/{agent_id}/knowledge-bases`, operation reference `/paths/~1api~1v1~1agents~1{agent_id}~1knowledge-bases/get`

```python
def list_agent_knowledge_bases_api_v1_agents__agent_id__knowledge_bases_get(
    *,
    agent_id: str,
    include_unavailable: bool = False,
    limit: int = 200,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ListAgentKnowledgeBasesApiV1AgentsAgentIdKnowledgeBasesGetResponse: ...
```

### `client.knowledge_bases.unassign_agent_knowledge_bases_api_v1_agents__agent_id__knowledge_bases__knowledge_base_id__delete`

`DELETE /api/v1/agents/{agent_id}/knowledge-bases/{knowledge_base_id}`, operation reference `/paths/~1api~1v1~1agents~1{agent_id}~1knowledge-bases~1{knowledge_base_id}/delete`

```python
def unassign_agent_knowledge_bases_api_v1_agents__agent_id__knowledge_bases__knowledge_base_id__delete(
    *,
    agent_id: str,
    knowledge_base_id: UUID,
    options: RequestOptions | None = None,
) -> UnassignAgentKnowledgeBasesApiV1AgentsAgentIdKnowledgeBasesKnowledgeBaseIdDeleteResponse: ...
```

### `client.knowledge_bases.assign_agent_knowledge_bases_api_v1_agents__agent_id__knowledge_bases__knowledge_base_id__put`

`PUT /api/v1/agents/{agent_id}/knowledge-bases/{knowledge_base_id}`, operation reference `/paths/~1api~1v1~1agents~1{agent_id}~1knowledge-bases~1{knowledge_base_id}/put`

```python
def assign_agent_knowledge_bases_api_v1_agents__agent_id__knowledge_bases__knowledge_base_id__put(
    *,
    agent_id: str,
    knowledge_base_id: UUID,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> AssignAgentKnowledgeBasesApiV1AgentsAgentIdKnowledgeBasesKnowledgeBaseIdPutResponse: ...
```

### `client.agent_lab_source_changes.compare_source_change_api_v1_agents__agent_id__lab_source_changes__change_id__get`

`GET /api/v1/agents/{agent_id}/lab-source-changes/{change_id}`, operation reference `/paths/~1api~1v1~1agents~1{agent_id}~1lab-source-changes~1{change_id}/get`

```python
def compare_source_change_api_v1_agents__agent_id__lab_source_changes__change_id__get(
    *,
    agent_id: str,
    change_id: str,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> CompareSourceChangeApiV1AgentsAgentIdLabSourceChangesChangeIdGetResponse: ...
```

### `client.agent_lab_source_changes.rollback_source_change_endpoint_api_v1_agents__agent_id__lab_source_changes__change_id__rollback_post`

`POST /api/v1/agents/{agent_id}/lab-source-changes/{change_id}/rollback`, operation reference `/paths/~1api~1v1~1agents~1{agent_id}~1lab-source-changes~1{change_id}~1rollback/post`, request body as `body=` only (`application/json`)

```python
def rollback_source_change_endpoint_api_v1_agents__agent_id__lab_source_changes__change_id__rollback_post(
    *,
    agent_id: str,
    change_id: str,
    body: models.RollbackSourceChangeRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> RollbackSourceChangeEndpointApiV1AgentsAgentIdLabSourceChangesChangeIdRollbackPostResponse: ...
```

### `client.manifests.get_agent_manifest_api_v1_agents__agent_id__manifest_get`

`GET /api/v1/agents/{agent_id}/manifest`, operation reference `/paths/~1api~1v1~1agents~1{agent_id}~1manifest/get`

```python
def get_agent_manifest_api_v1_agents__agent_id__manifest_get(
    *,
    agent_id: str,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetAgentManifestApiV1AgentsAgentIdManifestGetResponse: ...
```

### `client.agent_mcp_server.delete_agent_mcp_server_api_v1_agents__agent_id__mcp_server_delete`

`DELETE /api/v1/agents/{agent_id}/mcp-server`, operation reference `/paths/~1api~1v1~1agents~1{agent_id}~1mcp-server/delete`

```python
def delete_agent_mcp_server_api_v1_agents__agent_id__mcp_server_delete(
    *,
    agent_id: str,
    options: RequestOptions | None = None,
) -> DeleteAgentMcpServerApiV1AgentsAgentIdMcpServerDeleteResponse: ...
```

### `client.agent_mcp_server.get_agent_mcp_server_api_v1_agents__agent_id__mcp_server_get`

`GET /api/v1/agents/{agent_id}/mcp-server`, operation reference `/paths/~1api~1v1~1agents~1{agent_id}~1mcp-server/get`

```python
def get_agent_mcp_server_api_v1_agents__agent_id__mcp_server_get(
    *,
    agent_id: str,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetAgentMcpServerApiV1AgentsAgentIdMcpServerGetResponse: ...
```

### `client.agent_mcp_server.put_agent_mcp_server_api_v1_agents__agent_id__mcp_server_put`

`PUT /api/v1/agents/{agent_id}/mcp-server`, operation reference `/paths/~1api~1v1~1agents~1{agent_id}~1mcp-server/put`, request body as `body=` only (`application/json`)

```python
def put_agent_mcp_server_api_v1_agents__agent_id__mcp_server_put(
    *,
    agent_id: str,
    body: models.AgentMcpExposureUpdate,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> PutAgentMcpServerApiV1AgentsAgentIdMcpServerPutResponse: ...
```

### `client.integrations.add_installed_mcp_server_to_agent_api_v1_agents__agent_id__mcp_servers__server_id__add_post`

`POST /api/v1/agents/{agent_id}/mcp-servers/{server_id}:add`, operation reference `/paths/~1api~1v1~1agents~1{agent_id}~1mcp-servers~1{server_id}:add/post`

```python
def add_installed_mcp_server_to_agent_api_v1_agents__agent_id__mcp_servers__server_id__add_post(
    *,
    agent_id: str,
    server_id: UUID,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> AddInstalledMcpServerToAgentApiV1AgentsAgentIdMcpServersServerIdAddPostResponse: ...
```

### `client.mention_types.list_agent_mention_types_api_v1_agents__agent_id__mention_types_get`

`GET /api/v1/agents/{agent_id}/mention-types`, operation reference `/paths/~1api~1v1~1agents~1{agent_id}~1mention-types/get`

```python
def list_agent_mention_types_api_v1_agents__agent_id__mention_types_get(
    *,
    agent_id: str,
    include_unavailable: bool = False,
    limit: int = 200,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ListAgentMentionTypesApiV1AgentsAgentIdMentionTypesGetResponse: ...
```

### `client.mention_types.unassign_agent_mention_types_api_v1_agents__agent_id__mention_types__mention_type_id__delete`

`DELETE /api/v1/agents/{agent_id}/mention-types/{mention_type_id}`, operation reference `/paths/~1api~1v1~1agents~1{agent_id}~1mention-types~1{mention_type_id}/delete`

```python
def unassign_agent_mention_types_api_v1_agents__agent_id__mention_types__mention_type_id__delete(
    *,
    agent_id: str,
    mention_type_id: str,
    options: RequestOptions | None = None,
) -> UnassignAgentMentionTypesApiV1AgentsAgentIdMentionTypesMentionTypeIdDeleteResponse: ...
```

### `client.mention_types.assign_agent_mention_types_api_v1_agents__agent_id__mention_types__mention_type_id__put`

`PUT /api/v1/agents/{agent_id}/mention-types/{mention_type_id}`, operation reference `/paths/~1api~1v1~1agents~1{agent_id}~1mention-types~1{mention_type_id}/put`

```python
def assign_agent_mention_types_api_v1_agents__agent_id__mention_types__mention_type_id__put(
    *,
    agent_id: str,
    mention_type_id: str,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> AssignAgentMentionTypesApiV1AgentsAgentIdMentionTypesMentionTypeIdPutResponse: ...
```

### `client.mention_types.search_agent_mention_type_options_api_v1_agents__agent_id__mention_types__mention_type_id__search_get`

`GET /api/v1/agents/{agent_id}/mention-types/{mention_type_id}/search`, operation reference `/paths/~1api~1v1~1agents~1{agent_id}~1mention-types~1{mention_type_id}~1search/get`

```python
def search_agent_mention_type_options_api_v1_agents__agent_id__mention_types__mention_type_id__search_get(
    *,
    agent_id: str,
    mention_type_id: str,
    q: str = '',
    limit: int = 10,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> SearchAgentMentionTypeOptionsApiV1AgentsAgentIdMentionTypesMentionTypeIdSearchGetResponse: ...
```

### `client.agent_execution.prewarm_agent_cache_api_v1_agents__agent_id__prewarm_post`

`POST /api/v1/agents/{agent_id}/prewarm`, operation reference `/paths/~1api~1v1~1agents~1{agent_id}~1prewarm/post`

```python
def prewarm_agent_cache_api_v1_agents__agent_id__prewarm_post(
    *,
    agent_id: str,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> PrewarmAgentCacheApiV1AgentsAgentIdPrewarmPostResponse: ...
```

### `client.prompt_blocks.get_agent_prompt_blocks_api_v1_agents__agent_id__prompt_blocks_get`

`GET /api/v1/agents/{agent_id}/prompt-blocks`, operation reference `/paths/~1api~1v1~1agents~1{agent_id}~1prompt-blocks/get`

```python
def get_agent_prompt_blocks_api_v1_agents__agent_id__prompt_blocks_get(
    *,
    agent_id: str,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetAgentPromptBlocksApiV1AgentsAgentIdPromptBlocksGetResponse: ...
```

### `client.prompt_blocks.put_agent_prompt_blocks_api_v1_agents__agent_id__prompt_blocks_put`

`PUT /api/v1/agents/{agent_id}/prompt-blocks`, operation reference `/paths/~1api~1v1~1agents~1{agent_id}~1prompt-blocks/put`, request body as `body=` only (`application/json`)

```python
def put_agent_prompt_blocks_api_v1_agents__agent_id__prompt_blocks_put(
    *,
    agent_id: str,
    body: models.AgentPromptBlocksUpdateRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> PutAgentPromptBlocksApiV1AgentsAgentIdPromptBlocksPutResponse: ...
```

### `client.prompt_blocks.preview_agent_prompt_api_v1_agents__agent_id__prompt_blocks_preview_post`

`POST /api/v1/agents/{agent_id}/prompt-blocks/preview`, operation reference `/paths/~1api~1v1~1agents~1{agent_id}~1prompt-blocks~1preview/post`, request body as `body=` only (`application/json`)

```python
def preview_agent_prompt_api_v1_agents__agent_id__prompt_blocks_preview_post(
    *,
    agent_id: str,
    body: models.SystemPromptPreviewRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> PreviewAgentPromptApiV1AgentsAgentIdPromptBlocksPreviewPostResponse: ...
```

### `client.skills.list_agent_skills_api_v1_agents__agent_id__skills_get`

`GET /api/v1/agents/{agent_id}/skills`, operation reference `/paths/~1api~1v1~1agents~1{agent_id}~1skills/get`

```python
def list_agent_skills_api_v1_agents__agent_id__skills_get(
    *,
    agent_id: str,
    include_unavailable: bool = False,
    limit: int = 200,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ListAgentSkillsApiV1AgentsAgentIdSkillsGetResponse: ...
```

### `client.skills.unassign_agent_skills_api_v1_agents__agent_id__skills__skill_id__delete`

`DELETE /api/v1/agents/{agent_id}/skills/{skill_id}`, operation reference `/paths/~1api~1v1~1agents~1{agent_id}~1skills~1{skill_id}/delete`

```python
def unassign_agent_skills_api_v1_agents__agent_id__skills__skill_id__delete(
    *,
    agent_id: str,
    skill_id: UUID,
    options: RequestOptions | None = None,
) -> UnassignAgentSkillsApiV1AgentsAgentIdSkillsSkillIdDeleteResponse: ...
```

### `client.skills.assign_agent_skills_api_v1_agents__agent_id__skills__skill_id__put`

`PUT /api/v1/agents/{agent_id}/skills/{skill_id}`, operation reference `/paths/~1api~1v1~1agents~1{agent_id}~1skills~1{skill_id}/put`

```python
def assign_agent_skills_api_v1_agents__agent_id__skills__skill_id__put(
    *,
    agent_id: str,
    skill_id: UUID,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> AssignAgentSkillsApiV1AgentsAgentIdSkillsSkillIdPutResponse: ...
```

### `client.agents.list_agent_sub_agents_api_v1_agents__agent_id__sub_agents_get`

`GET /api/v1/agents/{agent_id}/sub-agents`, operation reference `/paths/~1api~1v1~1agents~1{agent_id}~1sub-agents/get`

```python
def list_agent_sub_agents_api_v1_agents__agent_id__sub_agents_get(
    *,
    agent_id: str,
    include_unavailable: bool = False,
    limit: int = 200,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ListAgentSubAgentsApiV1AgentsAgentIdSubAgentsGetResponse: ...
```

### `client.agents.unassign_agent_sub_agents_api_v1_agents__agent_id__sub_agents__sub_agent_id__delete`

`DELETE /api/v1/agents/{agent_id}/sub-agents/{sub_agent_id}`, operation reference `/paths/~1api~1v1~1agents~1{agent_id}~1sub-agents~1{sub_agent_id}/delete`

```python
def unassign_agent_sub_agents_api_v1_agents__agent_id__sub_agents__sub_agent_id__delete(
    *,
    agent_id: str,
    sub_agent_id: str,
    options: RequestOptions | None = None,
) -> UnassignAgentSubAgentsApiV1AgentsAgentIdSubAgentsSubAgentIdDeleteResponse: ...
```

### `client.agents.assign_agent_sub_agents_api_v1_agents__agent_id__sub_agents__sub_agent_id__put`

`PUT /api/v1/agents/{agent_id}/sub-agents/{sub_agent_id}`, operation reference `/paths/~1api~1v1~1agents~1{agent_id}~1sub-agents~1{sub_agent_id}/put`, request body as `body=` only (`application/json`)

```python
def assign_agent_sub_agents_api_v1_agents__agent_id__sub_agents__sub_agent_id__put(
    *,
    agent_id: str,
    sub_agent_id: str,
    body: models.ApiV1AgentsAgentIdSubAgentsSubAgentIdPutRequest | UNSET = UNSET,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> AssignAgentSubAgentsApiV1AgentsAgentIdSubAgentsSubAgentIdPutResponse: ...
```

### `client.agent_execution.run_sub_agent_api_v1_agents__agent_id__sub_agents__sub_agent_id__run_post`

`POST /api/v1/agents/{agent_id}/sub-agents/{sub_agent_id}/run`, operation reference `/paths/~1api~1v1~1agents~1{agent_id}~1sub-agents~1{sub_agent_id}~1run/post`, request body as `body=` only (`application/json`)

```python
def run_sub_agent_api_v1_agents__agent_id__sub_agents__sub_agent_id__run_post(
    *,
    agent_id: str,
    sub_agent_id: str,
    body: models.SubAgentCallRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json', 'text/event-stream'] | None = None,
    options: RequestOptions | None = None,
) -> RunSubAgentApiV1AgentsAgentIdSubAgentsSubAgentIdRunPostResponse: ...
```

`resources/agent_execution/_sync.py` also declares overloads of the method, which narrow its body or its result by the media types a call chooses.

### `client.tools.list_agent_tools_api_v1_agents__agent_id__tools_get`

`GET /api/v1/agents/{agent_id}/tools`, operation reference `/paths/~1api~1v1~1agents~1{agent_id}~1tools/get`

```python
def list_agent_tools_api_v1_agents__agent_id__tools_get(
    *,
    agent_id: str,
    include_unavailable: bool = False,
    limit: int = 200,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ListAgentToolsApiV1AgentsAgentIdToolsGetResponse: ...
```

### `client.tools.unassign_agent_tools_api_v1_agents__agent_id__tools__tool_id__delete`

`DELETE /api/v1/agents/{agent_id}/tools/{tool_id}`, operation reference `/paths/~1api~1v1~1agents~1{agent_id}~1tools~1{tool_id}/delete`

```python
def unassign_agent_tools_api_v1_agents__agent_id__tools__tool_id__delete(
    *,
    agent_id: str,
    tool_id: UUID,
    options: RequestOptions | None = None,
) -> UnassignAgentToolsApiV1AgentsAgentIdToolsToolIdDeleteResponse: ...
```

### `client.tools.assign_agent_tools_api_v1_agents__agent_id__tools__tool_id__put`

`PUT /api/v1/agents/{agent_id}/tools/{tool_id}`, operation reference `/paths/~1api~1v1~1agents~1{agent_id}~1tools~1{tool_id}/put`, request body as `body=` only (`application/json`)

```python
def assign_agent_tools_api_v1_agents__agent_id__tools__tool_id__put(
    *,
    agent_id: str,
    tool_id: UUID,
    body: models.ApiV1AgentsAgentIdToolsToolIdPutRequest | UNSET = UNSET,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> AssignAgentToolsApiV1AgentsAgentIdToolsToolIdPutResponse: ...
```

### `client.agent_execution.run_tool_api_v1_agents__agent_id__tools__tool_id__run_post`

`POST /api/v1/agents/{agent_id}/tools/{tool_id}/run`, operation reference `/paths/~1api~1v1~1agents~1{agent_id}~1tools~1{tool_id}~1run/post`, request body as `body=` only (`application/json`)

```python
def run_tool_api_v1_agents__agent_id__tools__tool_id__run_post(
    *,
    agent_id: str,
    tool_id: str,
    Idempotency_Key: str | None | UNSET = UNSET,
    body: models.ToolCallRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json', 'text/event-stream'] | None = None,
    options: RequestOptions | None = None,
) -> RunToolApiV1AgentsAgentIdToolsToolIdRunPostResponse: ...
```

`resources/agent_execution/_sync.py` also declares overloads of the method, which narrow its body or its result by the media types a call chooses.

### `client.agents_1.list_agent_versions_api_v1_agents__agent_id__versions_get`

`GET /api/v1/agents/{agent_id}/versions`, operation reference `/paths/~1api~1v1~1agents~1{agent_id}~1versions/get`

```python
def list_agent_versions_api_v1_agents__agent_id__versions_get(
    *,
    agent_id: str,
    before_revision: int | None | UNSET = UNSET,
    limit: int = 25,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ListAgentVersionsApiV1AgentsAgentIdVersionsGetResponse: ...
```

### `client.agents_1.get_agent_version_api_v1_agents__agent_id__versions__revision__get`

`GET /api/v1/agents/{agent_id}/versions/{revision}`, operation reference `/paths/~1api~1v1~1agents~1{agent_id}~1versions~1{revision}/get`

```python
def get_agent_version_api_v1_agents__agent_id__versions__revision__get(
    *,
    agent_id: str,
    revision: int,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetAgentVersionApiV1AgentsAgentIdVersionsRevisionGetResponse: ...
```

### `client.agents_1.compare_agent_version_api_v1_agents__agent_id__versions__revision__comparison_get`

`GET /api/v1/agents/{agent_id}/versions/{revision}/comparison`, operation reference `/paths/~1api~1v1~1agents~1{agent_id}~1versions~1{revision}~1comparison/get`

```python
def compare_agent_version_api_v1_agents__agent_id__versions__revision__comparison_get(
    *,
    agent_id: str,
    revision: int,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> CompareAgentVersionApiV1AgentsAgentIdVersionsRevisionComparisonGetResponse: ...
```

### `client.agents_1.restore_agent_version_api_v1_agents__agent_id__versions__revision__restore_post`

`POST /api/v1/agents/{agent_id}/versions/{revision}/restore`, operation reference `/paths/~1api~1v1~1agents~1{agent_id}~1versions~1{revision}~1restore/post`, request body as `body=` only (`application/json`)

```python
def restore_agent_version_api_v1_agents__agent_id__versions__revision__restore_post(
    *,
    agent_id: str,
    revision: int,
    body: models.RestoreAgentVersionRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> RestoreAgentVersionApiV1AgentsAgentIdVersionsRevisionRestorePostResponse: ...
```

### `client.approvals.bulk_respond_to_approvals_api_v1_approvals_bulk_respond_post`

`POST /api/v1/approvals/bulk-respond`, operation reference `/paths/~1api~1v1~1approvals~1bulk-respond/post`, request body as `body=` only (`application/json`)

```python
def bulk_respond_to_approvals_api_v1_approvals_bulk_respond_post(
    *,
    body: models.BulkApprovalRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> BulkRespondToApprovalsApiV1ApprovalsBulkRespondPostResponse: ...
```

### `client.approvals.get_approval_dashboard_summary_api_v1_approvals_dashboard_summary_get`

`GET /api/v1/approvals/dashboard/summary`, operation reference `/paths/~1api~1v1~1approvals~1dashboard~1summary/get`

```python
def get_approval_dashboard_summary_api_v1_approvals_dashboard_summary_get(
    *,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetApprovalDashboardSummaryApiV1ApprovalsDashboardSummaryGetResponse: ...
```

### `client.approvals.get_pending_approvals_api_v1_approvals_pending_get`

`GET /api/v1/approvals/pending`, operation reference `/paths/~1api~1v1~1approvals~1pending/get`

```python
def get_pending_approvals_api_v1_approvals_pending_get(
    *,
    page: int = 1,
    page_size: int = 20,
    tool_name: str | None | UNSET = UNSET,
    include_expired: bool = False,
    cursor: str | None | UNSET = UNSET,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetPendingApprovalsApiV1ApprovalsPendingGetResponse: ...
```

### `client.approvals.get_tool_approval_contracts_api_v1_approvals_tool_contracts_post`

`POST /api/v1/approvals/tool-contracts`, operation reference `/paths/~1api~1v1~1approvals~1tool-contracts/post`, request body as `body=` only (`application/json`)

```python
def get_tool_approval_contracts_api_v1_approvals_tool_contracts_post(
    *,
    body: models.ToolApprovalContractsRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetToolApprovalContractsApiV1ApprovalsToolContractsPostResponse: ...
```

### `client.approvals.get_tool_approval_stats_api_v1_approvals_tools__tool_id__stats_get`

`GET /api/v1/approvals/tools/{tool_id}/stats`, operation reference `/paths/~1api~1v1~1approvals~1tools~1{tool_id}~1stats/get`

```python
def get_tool_approval_stats_api_v1_approvals_tools__tool_id__stats_get(
    *,
    tool_id: str,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetToolApprovalStatsApiV1ApprovalsToolsToolIdStatsGetResponse: ...
```

### `client.approvals.cancel_approval_api_v1_approvals__approval_id__delete`

`DELETE /api/v1/approvals/{approval_id}`, operation reference `/paths/~1api~1v1~1approvals~1{approval_id}/delete`

```python
def cancel_approval_api_v1_approvals__approval_id__delete(
    *,
    approval_id: str,
    reason: str = 'Cancelled by user',
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> CancelApprovalApiV1ApprovalsApprovalIdDeleteResponse: ...
```

### `client.approvals.get_approval_request_api_v1_approvals__approval_id__get`

`GET /api/v1/approvals/{approval_id}`, operation reference `/paths/~1api~1v1~1approvals~1{approval_id}/get`

```python
def get_approval_request_api_v1_approvals__approval_id__get(
    *,
    approval_id: str,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetApprovalRequestApiV1ApprovalsApprovalIdGetResponse: ...
```

### `client.approvals.respond_to_approval_api_v1_approvals__approval_id__respond_post`

`POST /api/v1/approvals/{approval_id}/respond`, operation reference `/paths/~1api~1v1~1approvals~1{approval_id}~1respond/post`, request body as `body=` only (`application/json`)

```python
def respond_to_approval_api_v1_approvals__approval_id__respond_post(
    *,
    approval_id: str,
    body: models.ApprovalResponseRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> RespondToApprovalApiV1ApprovalsApprovalIdRespondPostResponse: ...
```

### `client.artifact_types.list_artifact_types_api_v1_artifact_types_get`

`GET /api/v1/artifact-types`, operation reference `/paths/~1api~1v1~1artifact-types/get`

```python
def list_artifact_types_api_v1_artifact_types_get(
    *,
    include_unavailable: bool = False,
    include_archived: bool = False,
    name: str | None | UNSET = UNSET,
    limit: int = 200,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ListArtifactTypesApiV1ArtifactTypesGetResponse: ...
```

### `client.artifact_types.create_artifact_type_api_v1_artifact_types_post`

`POST /api/v1/artifact-types`, operation reference `/paths/~1api~1v1~1artifact-types/post`, request body as `body=` only (`application/json`)

```python
def create_artifact_type_api_v1_artifact_types_post(
    *,
    body: models.ArtifactTypeCreateRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> CreateArtifactTypeApiV1ArtifactTypesPostResponse: ...
```

### `client.artifact_types.create_artifact_type_from_draft_api_v1_artifact_types_from_draft_post`

`POST /api/v1/artifact-types/from-draft`, operation reference `/paths/~1api~1v1~1artifact-types~1from-draft/post`, request body as `body=` only (`application/json`)

```python
def create_artifact_type_from_draft_api_v1_artifact_types_from_draft_post(
    *,
    body: models.ArtifactTypeFromDraftRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> CreateArtifactTypeFromDraftApiV1ArtifactTypesFromDraftPostResponse: ...
```

### `client.artifact_types.delete_artifact_type_api_v1_artifact_types__artifact_type_id__delete`

`DELETE /api/v1/artifact-types/{artifact_type_id}`, operation reference `/paths/~1api~1v1~1artifact-types~1{artifact_type_id}/delete`

```python
def delete_artifact_type_api_v1_artifact_types__artifact_type_id__delete(
    *,
    artifact_type_id: UUID,
    options: RequestOptions | None = None,
) -> DeleteArtifactTypeApiV1ArtifactTypesArtifactTypeIdDeleteResponse: ...
```

### `client.artifact_types.get_artifact_type_api_v1_artifact_types__artifact_type_id__get`

`GET /api/v1/artifact-types/{artifact_type_id}`, operation reference `/paths/~1api~1v1~1artifact-types~1{artifact_type_id}/get`

```python
def get_artifact_type_api_v1_artifact_types__artifact_type_id__get(
    *,
    artifact_type_id: UUID,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetArtifactTypeApiV1ArtifactTypesArtifactTypeIdGetResponse: ...
```

### `client.artifact_types.update_artifact_type_api_v1_artifact_types__artifact_type_id__patch`

`PATCH /api/v1/artifact-types/{artifact_type_id}`, operation reference `/paths/~1api~1v1~1artifact-types~1{artifact_type_id}/patch`, request body as `body=` only (`application/json`)

```python
def update_artifact_type_api_v1_artifact_types__artifact_type_id__patch(
    *,
    artifact_type_id: UUID,
    body: models.ArtifactTypeUpdateRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> UpdateArtifactTypeApiV1ArtifactTypesArtifactTypeIdPatchResponse: ...
```

### `client.artifact_types.export_artifact_type_api_v1_artifact_types__artifact_type_id__export_get`

`GET /api/v1/artifact-types/{artifact_type_id}/export`, operation reference `/paths/~1api~1v1~1artifact-types~1{artifact_type_id}~1export/get`

```python
def export_artifact_type_api_v1_artifact_types__artifact_type_id__export_get(
    *,
    artifact_type_id: UUID,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ExportArtifactTypeApiV1ArtifactTypesArtifactTypeIdExportGetResponse: ...
```

### `client.artifact_types_1.list_artifact_versions_api_v1_artifact_types__artifact_type_id__versions_get`

`GET /api/v1/artifact-types/{artifact_type_id}/versions`, operation reference `/paths/~1api~1v1~1artifact-types~1{artifact_type_id}~1versions/get`

```python
def list_artifact_versions_api_v1_artifact_types__artifact_type_id__versions_get(
    *,
    artifact_type_id: UUID,
    before_revision: int | None | UNSET = UNSET,
    limit: int = 25,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ListArtifactVersionsApiV1ArtifactTypesArtifactTypeIdVersionsGetResponse: ...
```

### `client.artifact_types_1.get_artifact_version_api_v1_artifact_types__artifact_type_id__versions__revision__get`

`GET /api/v1/artifact-types/{artifact_type_id}/versions/{revision}`, operation reference `/paths/~1api~1v1~1artifact-types~1{artifact_type_id}~1versions~1{revision}/get`

```python
def get_artifact_version_api_v1_artifact_types__artifact_type_id__versions__revision__get(
    *,
    artifact_type_id: UUID,
    revision: int,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetArtifactVersionApiV1ArtifactTypesArtifactTypeIdVersionsRevisionGetResponse: ...
```

### `client.artifact_types_1.compare_artifact_version_api_v1_artifact_types__artifact_type_id__versions__revision__comparison_get`

`GET /api/v1/artifact-types/{artifact_type_id}/versions/{revision}/comparison`, operation reference `/paths/~1api~1v1~1artifact-types~1{artifact_type_id}~1versions~1{revision}~1comparison/get`

```python
def compare_artifact_version_api_v1_artifact_types__artifact_type_id__versions__revision__comparison_get(
    *,
    artifact_type_id: UUID,
    revision: int,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> CompareArtifactVersionApiV1ArtifactTypesArtifactTypeIdVersionsRevisionComparisonGetResponse: ...
```

### `client.artifact_types_1.restore_artifact_version_api_v1_artifact_types__artifact_type_id__versions__revision__restore_post`

`POST /api/v1/artifact-types/{artifact_type_id}/versions/{revision}/restore`, operation reference `/paths/~1api~1v1~1artifact-types~1{artifact_type_id}~1versions~1{revision}~1restore/post`, request body as `body=` only (`application/json`)

```python
def restore_artifact_version_api_v1_artifact_types__artifact_type_id__versions__revision__restore_post(
    *,
    artifact_type_id: UUID,
    revision: int,
    body: models.RestoreArtifactVersionRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> RestoreArtifactVersionApiV1ArtifactTypesArtifactTypeIdVersionsRevisionRestorePostResponse: ...
```

### `client.artifacts.refresh_artifact_viewer_api_v1_artifact_views_patch`

`PATCH /api/v1/artifact-views`, operation reference `/paths/~1api~1v1~1artifact-views/patch`, request body as `body=` only (`application/json`)

```python
def refresh_artifact_viewer_api_v1_artifact_views_patch(
    *,
    body: models.ViewRefresh,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> RefreshArtifactViewerApiV1ArtifactViewsPatchResponse: ...
```

### `client.artifacts.register_artifact_viewer_api_v1_artifact_views_post`

`POST /api/v1/artifact-views`, operation reference `/paths/~1api~1v1~1artifact-views/post`, request body as `body=` only (`application/json`)

```python
def register_artifact_viewer_api_v1_artifact_views_post(
    *,
    body: models.ViewRegistration,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> RegisterArtifactViewerApiV1ArtifactViewsPostResponse: ...
```

### `client.artifacts.respond_to_view_command_api_v1_artifact_views__command_id__respond_post`

`POST /api/v1/artifact-views/{command_id}/respond`, operation reference `/paths/~1api~1v1~1artifact-views~1{command_id}~1respond/post`, request body as `body=` only (`application/json`)

```python
def respond_to_view_command_api_v1_artifact_views__command_id__respond_post(
    *,
    command_id: UUID,
    body: models.ViewReceipt,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> RespondToViewCommandApiV1ArtifactViewsCommandIdRespondPostResponse: ...
```

### `client.artifacts.list_artifacts_api_v1_artifacts_get`

`GET /api/v1/artifacts`, operation reference `/paths/~1api~1v1~1artifacts/get`

```python
def list_artifacts_api_v1_artifacts_get(
    *,
    artifact_type: str | None | UNSET = UNSET,
    state: str | None | UNSET = UNSET,
    limit: int = 50,
    offset: int = 0,
    cursor: str | None | UNSET = UNSET,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ListArtifactsApiV1ArtifactsGetResponse: ...
```

### `client.artifacts.list_podcast_voices_route_api_v1_artifacts_podcast_episode_voices_get`

`GET /api/v1/artifacts/podcast-episode/voices`, operation reference `/paths/~1api~1v1~1artifacts~1podcast-episode~1voices/get`

```python
def list_podcast_voices_route_api_v1_artifacts_podcast_episode_voices_get(
    *,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ListPodcastVoicesRouteApiV1ArtifactsPodcastEpisodeVoicesGetResponse: ...
```

### `client.artifacts.preview_podcast_voice_route_api_v1_artifacts_podcast_episode_voices__voice_id__preview_get`

`GET /api/v1/artifacts/podcast-episode/voices/{voice_id}/preview`, operation reference `/paths/~1api~1v1~1artifacts~1podcast-episode~1voices~1{voice_id}~1preview/get`

```python
def preview_podcast_voice_route_api_v1_artifacts_podcast_episode_voices__voice_id__preview_get(
    *,
    voice_id: str,
    options: RequestOptions | None = None,
) -> PreviewPodcastVoiceRouteApiV1ArtifactsPodcastEpisodeVoicesVoiceIdPreviewGetResponse: ...
```

### `client.artifacts.delete_artifact_api_v1_artifacts__artifact_id__delete`

`DELETE /api/v1/artifacts/{artifact_id}`, operation reference `/paths/~1api~1v1~1artifacts~1{artifact_id}/delete`

```python
def delete_artifact_api_v1_artifacts__artifact_id__delete(
    *,
    artifact_id: str,
    options: RequestOptions | None = None,
) -> DeleteArtifactApiV1ArtifactsArtifactIdDeleteResponse: ...
```

### `client.artifacts.get_artifact_api_v1_artifacts__artifact_id__get`

`GET /api/v1/artifacts/{artifact_id}`, operation reference `/paths/~1api~1v1~1artifacts~1{artifact_id}/get`

```python
def get_artifact_api_v1_artifacts__artifact_id__get(
    *,
    artifact_id: str,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetArtifactApiV1ArtifactsArtifactIdGetResponse: ...
```

### `client.artifacts.record_artifact_action_api_v1_artifacts__artifact_id__action_post`

`POST /api/v1/artifacts/{artifact_id}/action`, operation reference `/paths/~1api~1v1~1artifacts~1{artifact_id}~1action/post`, request body as `body=` only (`application/json`)

```python
def record_artifact_action_api_v1_artifacts__artifact_id__action_post(
    *,
    artifact_id: str,
    body: models.ArtifactActionRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> RecordArtifactActionApiV1ArtifactsArtifactIdActionPostResponse: ...
```

### `client.artifacts.call_agent_from_artifact_api_v1_artifacts__artifact_id__call_agent_post`

`POST /api/v1/artifacts/{artifact_id}/call-agent`, operation reference `/paths/~1api~1v1~1artifacts~1{artifact_id}~1call-agent/post`, request body as `body=` only (`application/json`)

```python
def call_agent_from_artifact_api_v1_artifacts__artifact_id__call_agent_post(
    *,
    artifact_id: str,
    body: models.ArtifactComponentCall,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> CallAgentFromArtifactApiV1ArtifactsArtifactIdCallAgentPostResponse: ...
```

### `client.artifacts.update_artifact_content_api_v1_artifacts__artifact_id__content_patch`

`PATCH /api/v1/artifacts/{artifact_id}/content`, operation reference `/paths/~1api~1v1~1artifacts~1{artifact_id}~1content/patch`, request body as `body=` only (`application/json`)

```python
def update_artifact_content_api_v1_artifacts__artifact_id__content_patch(
    *,
    artifact_id: str,
    body: models.ArtifactContentUpdate,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> UpdateArtifactContentApiV1ArtifactsArtifactIdContentPatchResponse: ...
```

### `client.artifacts.download_artifact_api_v1_artifacts__artifact_id__download_get`

`GET /api/v1/artifacts/{artifact_id}/download`, operation reference `/paths/~1api~1v1~1artifacts~1{artifact_id}~1download/get`

```python
def download_artifact_api_v1_artifacts__artifact_id__download_get(
    *,
    artifact_id: str,
    format: models.ApiV1ArtifactsArtifactIdDownloadGetQueryFormatParameter | UNSET = UNSET,
    sheet_name: str | None | UNSET = UNSET,
    response_media_type: Literal['application/pdf', 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet', 'application/vnd.openxmlformats-officedocument.wordprocessingml.document', 'text/csv'] | None = None,
    options: RequestOptions | None = None,
) -> DownloadArtifactApiV1ArtifactsArtifactIdDownloadGetResponse: ...
```

### `client.artifacts.regenerate_podcast_episode_audio_from_artifact_api_v1_artifacts__artifact_id__podcast_episode_regenerate_post`

`POST /api/v1/artifacts/{artifact_id}/podcast-episode/regenerate`, operation reference `/paths/~1api~1v1~1artifacts~1{artifact_id}~1podcast-episode~1regenerate/post`, request body as `body=` only (`application/json`)

```python
def regenerate_podcast_episode_audio_from_artifact_api_v1_artifacts__artifact_id__podcast_episode_regenerate_post(
    *,
    artifact_id: str,
    body: models.RegeneratePodcastEpisodeAudioRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> RegeneratePodcastEpisodeAudioFromArtifactApiV1ArtifactsArtifactIdPodcastEpisodeRegeneratePostResponse: ...
```

### `client.artifacts.update_artifact_state_api_v1_artifacts__artifact_id__state_patch`

`PATCH /api/v1/artifacts/{artifact_id}/state`, operation reference `/paths/~1api~1v1~1artifacts~1{artifact_id}~1state/patch`, request body as `body=` only (`application/json`)

```python
def update_artifact_state_api_v1_artifacts__artifact_id__state_patch(
    *,
    artifact_id: str,
    body: models.ArtifactStateUpdate,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> UpdateArtifactStateApiV1ArtifactsArtifactIdStatePatchResponse: ...
```

### `client.universal_attachments.list_universal_attachments_api_v1_attachments_get`

`GET /api/v1/attachments`, operation reference `/paths/~1api~1v1~1attachments/get`

```python
def list_universal_attachments_api_v1_attachments_get(
    *,
    conversation_id: str | None | UNSET = UNSET,
    file_type: str | None | UNSET = UNSET,
    file_types: list[str] | None | UNSET = UNSET,
    query: str | None | UNSET = UNSET,
    size_category: str | None | UNSET = UNSET,
    limit: int = 20,
    offset: int = 0,
    cursor: str | None | UNSET = UNSET,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ListUniversalAttachmentsApiV1AttachmentsGetResponse: ...
```

### `client.universal_attachments.upload_universal_attachment_api_v1_attachments_post`

`POST /api/v1/attachments`, operation reference `/paths/~1api~1v1~1attachments/post`, request body as `body=` only (`multipart/form-data`)

```python
def upload_universal_attachment_api_v1_attachments_post(
    *,
    body: MultipartBody[str | JSONValue | None],
    media_type: Literal['multipart/form-data'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> UploadUniversalAttachmentApiV1AttachmentsPostResponse: ...
```

### `client.universal_attachments.get_universal_attachment_policy_api_v1_attachments_policy_get`

`GET /api/v1/attachments/policy`, operation reference `/paths/~1api~1v1~1attachments~1policy/get`

```python
def get_universal_attachment_policy_api_v1_attachments_policy_get(
    *,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetUniversalAttachmentPolicyApiV1AttachmentsPolicyGetResponse: ...
```

### `client.universal_attachments.delete_universal_attachment_api_v1_attachments__file_id__delete`

`DELETE /api/v1/attachments/{file_id}`, operation reference `/paths/~1api~1v1~1attachments~1{file_id}/delete`

```python
def delete_universal_attachment_api_v1_attachments__file_id__delete(
    *,
    file_id: str,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> DeleteUniversalAttachmentApiV1AttachmentsFileIdDeleteResponse: ...
```

### `client.universal_attachments.get_universal_attachment_details_api_v1_attachments__file_id__get`

`GET /api/v1/attachments/{file_id}`, operation reference `/paths/~1api~1v1~1attachments~1{file_id}/get`

```python
def get_universal_attachment_details_api_v1_attachments__file_id__get(
    *,
    file_id: str,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetUniversalAttachmentDetailsApiV1AttachmentsFileIdGetResponse: ...
```

### `client.universal_attachments.get_universal_attachment_content_api_v1_attachments__file_id__content_get`

`GET /api/v1/attachments/{file_id}/content`, operation reference `/paths/~1api~1v1~1attachments~1{file_id}~1content/get`

```python
def get_universal_attachment_content_api_v1_attachments__file_id__content_get(
    *,
    file_id: str,
    artifact_id: str | None | UNSET = UNSET,
    message_id: str | None | UNSET = UNSET,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetUniversalAttachmentContentApiV1AttachmentsFileIdContentGetResponse: ...
```

### `client.universal_attachments.download_universal_attachment_api_v1_attachments__file_id__download_get`

`GET /api/v1/attachments/{file_id}/download`, operation reference `/paths/~1api~1v1~1attachments~1{file_id}~1download/get`

```python
def download_universal_attachment_api_v1_attachments__file_id__download_get(
    *,
    file_id: str,
    artifact_id: str | None | UNSET = UNSET,
    message_id: str | None | UNSET = UNSET,
    response_media_type: str | None = None,
    options: RequestOptions | None = None,
) -> DownloadUniversalAttachmentApiV1AttachmentsFileIdDownloadGetResponse: ...
```

### `client.universal_attachments.get_universal_attachment_excerpt_api_v1_attachments__file_id__excerpt_get`

`GET /api/v1/attachments/{file_id}/excerpt`, operation reference `/paths/~1api~1v1~1attachments~1{file_id}~1excerpt/get`

```python
def get_universal_attachment_excerpt_api_v1_attachments__file_id__excerpt_get(
    *,
    file_id: str,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetUniversalAttachmentExcerptApiV1AttachmentsFileIdExcerptGetResponse: ...
```

### `client.universal_attachments.get_universal_attachment_file_metadata_api_v1_attachments__file_id__metadata_get`

`GET /api/v1/attachments/{file_id}/metadata`, operation reference `/paths/~1api~1v1~1attachments~1{file_id}~1metadata/get`

```python
def get_universal_attachment_file_metadata_api_v1_attachments__file_id__metadata_get(
    *,
    file_id: str,
    artifact_id: str | None | UNSET = UNSET,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetUniversalAttachmentFileMetadataApiV1AttachmentsFileIdMetadataGetResponse: ...
```

### `client.auth.exchange_runtime_auth_api_v1_auth_runtime_exchange_post`

`POST /api/v1/auth/runtime/exchange`, operation reference `/paths/~1api~1v1~1auth~1runtime~1exchange/post`, request body as `body=` only (`application/json`)

```python
def exchange_runtime_auth_api_v1_auth_runtime_exchange_post(
    *,
    body: models.RuntimeAuthExchangeRequest | UNSET = UNSET,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ExchangeRuntimeAuthApiV1AuthRuntimeExchangePostResponse: ...
```

### `client.auth.refresh_runtime_auth_api_v1_auth_runtime_refresh_post`

`POST /api/v1/auth/runtime/refresh`, operation reference `/paths/~1api~1v1~1auth~1runtime~1refresh/post`

```python
def refresh_runtime_auth_api_v1_auth_runtime_refresh_post(
    *,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> RefreshRuntimeAuthApiV1AuthRuntimeRefreshPostResponse: ...
```

### `client.batches.list_batches_api_v1_batches_get`

`GET /api/v1/batches`, operation reference `/paths/~1api~1v1~1batches/get`

```python
def list_batches_api_v1_batches_get(
    *,
    status: str | None | UNSET = UNSET,
    operation: str | None | UNSET = UNSET,
    offset: int = 0,
    cursor: str | None | UNSET = UNSET,
    limit: int = 100,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ListBatchesApiV1BatchesGetResponse: ...
```

### `client.batches.create_batch_api_v1_batches_post`

`POST /api/v1/batches`, operation reference `/paths/~1api~1v1~1batches/post`, request body as `body=` only (`application/json`)

```python
def create_batch_api_v1_batches_post(
    *,
    Idempotency_Key: str | None | UNSET = UNSET,
    body: models.CompletionRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> CreateBatchApiV1BatchesPostResponse: ...
```

### `client.batches.list_background_sub_agent_tasks_api_v1_batches_sub_agent_tasks_get`

`GET /api/v1/batches/sub-agent-tasks`, operation reference `/paths/~1api~1v1~1batches~1sub-agent-tasks/get`

```python
def list_background_sub_agent_tasks_api_v1_batches_sub_agent_tasks_get(
    *,
    conversation_id: str | None | UNSET = UNSET,
    offset: int = 0,
    cursor: str | None | UNSET = UNSET,
    limit: int = 100,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ListBackgroundSubAgentTasksApiV1BatchesSubAgentTasksGetResponse: ...
```

### `client.batches.upload_batch_file_api_v1_batches_upload_post`

`POST /api/v1/batches/upload`, operation reference `/paths/~1api~1v1~1batches~1upload/post`, request body as `body=` only (`multipart/form-data`)

```python
def upload_batch_file_api_v1_batches_upload_post(
    *,
    body: MultipartBody[str | bool | int | float | JSONValue | None],
    media_type: Literal['multipart/form-data'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> UploadBatchFileApiV1BatchesUploadPostResponse: ...
```

### `client.batches.delete_batch_api_v1_batches__batch_id__delete`

`DELETE /api/v1/batches/{batch_id}`, operation reference `/paths/~1api~1v1~1batches~1{batch_id}/delete`

```python
def delete_batch_api_v1_batches__batch_id__delete(
    *,
    batch_id: str,
    options: RequestOptions | None = None,
) -> DeleteBatchApiV1BatchesBatchIdDeleteResponse: ...
```

### `client.batches.get_batch_status_api_v1_batches__batch_id__get`

`GET /api/v1/batches/{batch_id}`, operation reference `/paths/~1api~1v1~1batches~1{batch_id}/get`

```python
def get_batch_status_api_v1_batches__batch_id__get(
    *,
    batch_id: str,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetBatchStatusApiV1BatchesBatchIdGetResponse: ...
```

### `client.batches.cancel_batch_api_v1_batches__batch_id__cancel_post`

`POST /api/v1/batches/{batch_id}/cancel`, operation reference `/paths/~1api~1v1~1batches~1{batch_id}~1cancel/post`

```python
def cancel_batch_api_v1_batches__batch_id__cancel_post(
    *,
    batch_id: str,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> CancelBatchApiV1BatchesBatchIdCancelPostResponse: ...
```

### `client.batches.get_batch_output_api_v1_batches__batch_id__output_get`

`GET /api/v1/batches/{batch_id}/output`, operation reference `/paths/~1api~1v1~1batches~1{batch_id}~1output/get`

```python
def get_batch_output_api_v1_batches__batch_id__output_get(
    *,
    batch_id: str,
    format: models.ApiV1BatchesBatchIdOutputGetQueryFormatParameter | UNSET = UNSET,
    offset: int = 0,
    cursor: str | None | UNSET = UNSET,
    limit: int = 1000,
    response_media_type: Literal['application/json', 'application/x-ndjson', 'text/csv'] | None = None,
    options: RequestOptions | None = None,
) -> GetBatchOutputApiV1BatchesBatchIdOutputGetResponse: ...
```

`resources/batches/_sync.py` also declares overloads of the method, which narrow its body or its result by the media types a call chooses.

### `client.batches.retry_failed_batch_items_api_v1_batches__batch_id__retry_failed_post`

`POST /api/v1/batches/{batch_id}/retry-failed`, operation reference `/paths/~1api~1v1~1batches~1{batch_id}~1retry-failed/post`

```python
def retry_failed_batch_items_api_v1_batches__batch_id__retry_failed_post(
    *,
    batch_id: str,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> RetryFailedBatchItemsApiV1BatchesBatchIdRetryFailedPostResponse: ...
```

### `client.batches.stream_batch_status_api_v1_batches__batch_id__stream_get`

`GET /api/v1/batches/{batch_id}/stream`, operation reference `/paths/~1api~1v1~1batches~1{batch_id}~1stream/get`

```python
def stream_batch_status_api_v1_batches__batch_id__stream_get(
    *,
    batch_id: str,
    poll_interval: float = 1.0,
    response_media_type: Literal['text/event-stream'] | None = None,
    options: RequestOptions | None = None,
) -> StreamBatchStatusApiV1BatchesBatchIdStreamGetResponse: ...
```

### `client.brand.presentation_fonts_api_v1_brand_fonts_get`

`GET /api/v1/brand-fonts`, operation reference `/paths/~1api~1v1~1brand-fonts/get`

```python
def presentation_fonts_api_v1_brand_fonts_get(
    *,
    family: list[str],
    limit: int = 8,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> PresentationFontsApiV1BrandFontsGetResponse: ...
```

### `client.brand.list_brand_media_api_v1_brand_media_get`

`GET /api/v1/brand-media`, operation reference `/paths/~1api~1v1~1brand-media/get`

```python
def list_brand_media_api_v1_brand_media_get(
    *,
    limit: int = 1000,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ListBrandMediaApiV1BrandMediaGetResponse: ...
```

### `client.brand.upload_brand_media_api_v1_brand_media__kind__post`

`POST /api/v1/brand-media/{kind}`, operation reference `/paths/~1api~1v1~1brand-media~1{kind}/post`, request body as `body=` only (`multipart/form-data`)

```python
def upload_brand_media_api_v1_brand_media__kind__post(
    *,
    kind: models.ApiV1BrandMediaKindPostPathKindParameter,
    body: MultipartBody[JSONValue],
    media_type: Literal['multipart/form-data'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> UploadBrandMediaApiV1BrandMediaKindPostResponse: ...
```

### `client.brand.delete_brand_media_api_v1_brand_media__kind___name__delete`

`DELETE /api/v1/brand-media/{kind}/{name}`, operation reference `/paths/~1api~1v1~1brand-media~1{kind}~1{name}/delete`

```python
def delete_brand_media_api_v1_brand_media__kind___name__delete(
    *,
    kind: models.ApiV1BrandMediaKindNameDeletePathKindParameter,
    name: str,
    options: RequestOptions | None = None,
) -> DeleteBrandMediaApiV1BrandMediaKindNameDeleteResponse: ...
```

### `client.brand.get_brand_profile_endpoint_api_v1_brand_profile_get`

`GET /api/v1/brand-profile`, operation reference `/paths/~1api~1v1~1brand-profile/get`

```python
def get_brand_profile_endpoint_api_v1_brand_profile_get(
    *,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetBrandProfileEndpointApiV1BrandProfileGetResponse: ...
```

### `client.brand.put_brand_profile_endpoint_api_v1_brand_profile_put`

`PUT /api/v1/brand-profile`, operation reference `/paths/~1api~1v1~1brand-profile/put`, request body as `body=` only (`application/json`)

```python
def put_brand_profile_endpoint_api_v1_brand_profile_put(
    *,
    body: models.BrandProfileBase,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> PutBrandProfileEndpointApiV1BrandProfilePutResponse: ...
```

### `client.brand.regenerate_brand_profile_endpoint_api_v1_brand_profile_regenerate_post`

`POST /api/v1/brand-profile/regenerate`, operation reference `/paths/~1api~1v1~1brand-profile~1regenerate/post`

```python
def regenerate_brand_profile_endpoint_api_v1_brand_profile_regenerate_post(
    *,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> RegenerateBrandProfileEndpointApiV1BrandProfileRegeneratePostResponse: ...
```

### `client.brand.reset_brand_profile_endpoint_api_v1_brand_profile_reset_post`

`POST /api/v1/brand-profile/reset`, operation reference `/paths/~1api~1v1~1brand-profile~1reset/post`

```python
def reset_brand_profile_endpoint_api_v1_brand_profile_reset_post(
    *,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ResetBrandProfileEndpointApiV1BrandProfileResetPostResponse: ...
```

### `client.cancellation.get_active_executions_api_v1_cancel_active_calls_get`

`GET /api/v1/cancel/active-calls`, operation reference `/paths/~1api~1v1~1cancel~1active-calls/get`

```python
def get_active_executions_api_v1_cancel_active_calls_get(
    *,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetActiveExecutionsApiV1CancelActiveCallsGetResponse: ...
```

### `client.cancellation.cancel_all_executions_api_v1_cancel_all_post`

`POST /api/v1/cancel/all`, operation reference `/paths/~1api~1v1~1cancel~1all/post`

```python
def cancel_all_executions_api_v1_cancel_all_post(
    *,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> CancelAllExecutionsApiV1CancelAllPostResponse: ...
```

### `client.cancellation.cancel_background_task_api_v1_cancel_background_task__task_id__post`

`POST /api/v1/cancel/background-task/{task_id}`, operation reference `/paths/~1api~1v1~1cancel~1background-task~1{task_id}/post`

```python
def cancel_background_task_api_v1_cancel_background_task__task_id__post(
    *,
    task_id: str,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> CancelBackgroundTaskApiV1CancelBackgroundTaskTaskIdPostResponse: ...
```

### `client.cancellation.cancel_durable_client_request_api_v1_cancel_client_request_post`

`POST /api/v1/cancel/client-request`, operation reference `/paths/~1api~1v1~1cancel~1client-request/post`, request body as `body=` only (`application/json`)

```python
def cancel_durable_client_request_api_v1_cancel_client_request_post(
    *,
    body: models.CancelClientRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> CancelDurableClientRequestApiV1CancelClientRequestPostResponse: ...
```

### `client.cancellation.prepare_durable_client_request_api_v1_cancel_client_request_prepare_post`

`POST /api/v1/cancel/client-request/prepare`, operation reference `/paths/~1api~1v1~1cancel~1client-request~1prepare/post`, request body as `body=` only (`application/json`)

```python
def prepare_durable_client_request_api_v1_cancel_client_request_prepare_post(
    *,
    body: models.PrepareClientRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> PrepareDurableClientRequestApiV1CancelClientRequestPreparePostResponse: ...
```

### `client.cancellation.cancel_conversation_message_api_v1_cancel_conversation_message_post`

`POST /api/v1/cancel/conversation-message`, operation reference `/paths/~1api~1v1~1cancel~1conversation-message/post`, request body as `body=` only (`application/json`)

```python
def cancel_conversation_message_api_v1_cancel_conversation_message_post(
    *,
    body: models.CancelConversationMessageRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> CancelConversationMessageApiV1CancelConversationMessagePostResponse: ...
```

### `client.cancellation.cancel_conversation_run_api_v1_cancel_run__run_id__post`

`POST /api/v1/cancel/run/{run_id}`, operation reference `/paths/~1api~1v1~1cancel~1run~1{run_id}/post`

```python
def cancel_conversation_run_api_v1_cancel_run__run_id__post(
    *,
    run_id: str,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> CancelConversationRunApiV1CancelRunRunIdPostResponse: ...
```

### `client.cancellation.cancel_execution_api_v1_cancel__call_id__post`

`POST /api/v1/cancel/{call_id}`, operation reference `/paths/~1api~1v1~1cancel~1{call_id}/post`

```python
def cancel_execution_api_v1_cancel__call_id__post(
    *,
    call_id: str,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> CancelExecutionApiV1CancelCallIdPostResponse: ...
```

### `client.catalog.get_catalog_origin_api_v1_catalog__resource_kind___resource_id__origin_get`

`GET /api/v1/catalog/{resource_kind}/{resource_id}/origin`, operation reference `/paths/~1api~1v1~1catalog~1{resource_kind}~1{resource_id}~1origin/get`

```python
def get_catalog_origin_api_v1_catalog__resource_kind___resource_id__origin_get(
    *,
    resource_kind: models.ApiV1CatalogResourceKindResourceIdOriginGetPathResourceKindParameter,
    resource_id: str,
    owner_agent_id: str | None | UNSET = UNSET,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetCatalogOriginApiV1CatalogResourceKindResourceIdOriginGetResponse: ...
```

### `client.connections.list_connections_api_v1_connections_get`

`GET /api/v1/connections`, operation reference `/paths/~1api~1v1~1connections/get`

```python
def list_connections_api_v1_connections_get(
    *,
    limit: int = 100,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ListConnectionsApiV1ConnectionsGetResponse: ...
```

### `client.connections.list_connections_needing_attention_api_v1_connections_attention_get`

`GET /api/v1/connections/attention`, operation reference `/paths/~1api~1v1~1connections~1attention/get`

```python
def list_connections_needing_attention_api_v1_connections_attention_get(
    *,
    limit: int = 50,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ListConnectionsNeedingAttentionApiV1ConnectionsAttentionGetResponse: ...
```

### `client.connections.get_connection_availability_api_v1_connections_availability_get`

`GET /api/v1/connections/availability`, operation reference `/paths/~1api~1v1~1connections~1availability/get`

```python
def get_connection_availability_api_v1_connections_availability_get(
    *,
    agent_id: str,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetConnectionAvailabilityApiV1ConnectionsAvailabilityGetResponse: ...
```

### `client.connections.start_connection_oauth_flow_api_v1_connections_oauth_flows_post`

`POST /api/v1/connections/oauth-flows`, operation reference `/paths/~1api~1v1~1connections~1oauth-flows/post`, request body as `body=` only (`application/json`)

```python
def start_connection_oauth_flow_api_v1_connections_oauth_flows_post(
    *,
    body: models.ConnectionOauthFlowStart,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> StartConnectionOauthFlowApiV1ConnectionsOauthFlowsPostResponse: ...
```

### `client.connections.complete_connection_oauth_flow_api_v1_connections_oauth_flows__flow_id__complete_post`

`POST /api/v1/connections/oauth-flows/{flow_id}/complete`, operation reference `/paths/~1api~1v1~1connections~1oauth-flows~1{flow_id}~1complete/post`, request body as `body=` only (`application/json`)

```python
def complete_connection_oauth_flow_api_v1_connections_oauth_flows__flow_id__complete_post(
    *,
    flow_id: str,
    body: models.ConnectionOauthFlowCompletion,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> CompleteConnectionOauthFlowApiV1ConnectionsOauthFlowsFlowIdCompletePostResponse: ...
```

### `client.connections_oauth.connection_oauth_callback_api_v1_connections_oauth_callback_get`

`GET /api/v1/connections/oauth/callback`, operation reference `/paths/~1api~1v1~1connections~1oauth~1callback/get`

```python
def connection_oauth_callback_api_v1_connections_oauth_callback_get(
    *,
    state: str,
    code: str | None | UNSET = UNSET,
    error: str | None | UNSET = UNSET,
    response_media_type: Literal['text/html'] | None = None,
    options: RequestOptions | None = None,
) -> ConnectionOauthCallbackApiV1ConnectionsOauthCallbackGetResponse: ...
```

### `client.connections.list_connection_providers_api_v1_connections_providers_get`

`GET /api/v1/connections/providers`, operation reference `/paths/~1api~1v1~1connections~1providers/get`

```python
def list_connection_providers_api_v1_connections_providers_get(
    *,
    limit: int = 100,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ListConnectionProvidersApiV1ConnectionsProvidersGetResponse: ...
```

### `client.connections.delete_connection_api_v1_connections__connection_id__delete`

`DELETE /api/v1/connections/{connection_id}`, operation reference `/paths/~1api~1v1~1connections~1{connection_id}/delete`

```python
def delete_connection_api_v1_connections__connection_id__delete(
    *,
    connection_id: UUID,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> DeleteConnectionApiV1ConnectionsConnectionIdDeleteResponse: ...
```

### `client.conversation_topics.get_topics_api_v1_conversation_topics_get`

`GET /api/v1/conversation-topics`, operation reference `/paths/~1api~1v1~1conversation-topics/get`

```python
def get_topics_api_v1_conversation_topics_get(
    *,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetTopicsApiV1ConversationTopicsGetResponse: ...
```

### `client.conversation_topics.get_analytics_api_v1_conversation_topics_analytics_get`

`GET /api/v1/conversation-topics/analytics`, operation reference `/paths/~1api~1v1~1conversation-topics~1analytics/get`

```python
def get_analytics_api_v1_conversation_topics_analytics_get(
    *,
    start: date,
    end: date,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetAnalyticsApiV1ConversationTopicsAnalyticsGetResponse: ...
```

### `client.conversation_topics.get_assignments_api_v1_conversation_topics_assignments_post`

`POST /api/v1/conversation-topics/assignments`, operation reference `/paths/~1api~1v1~1conversation-topics~1assignments/post`, request body as `body=` only (`application/json`)

```python
def get_assignments_api_v1_conversation_topics_assignments_post(
    *,
    body: models.AssignmentRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetAssignmentsApiV1ConversationTopicsAssignmentsPostResponse: ...
```

### `client.conversation_topics.create_topic_api_v1_conversation_topics_catalog_post`

`POST /api/v1/conversation-topics/catalog`, operation reference `/paths/~1api~1v1~1conversation-topics~1catalog/post`, request body as `body=` only (`application/json`)

```python
def create_topic_api_v1_conversation_topics_catalog_post(
    *,
    body: models.TopicWrite,
    media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> CreateTopicApiV1ConversationTopicsCatalogPostResponse: ...
```

### `client.conversation_topics.update_topic_api_v1_conversation_topics_catalog__topic_id__put`

`PUT /api/v1/conversation-topics/catalog/{topic_id}`, operation reference `/paths/~1api~1v1~1conversation-topics~1catalog~1{topic_id}/put`, request body as `body=` only (`application/json`)

```python
def update_topic_api_v1_conversation_topics_catalog__topic_id__put(
    *,
    topic_id: str,
    body: models.TopicWrite,
    media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> UpdateTopicApiV1ConversationTopicsCatalogTopicIdPutResponse: ...
```

### `client.conversation_topics.update_settings_api_v1_conversation_topics_settings_put`

`PUT /api/v1/conversation-topics/settings`, operation reference `/paths/~1api~1v1~1conversation-topics~1settings/put`, request body as `body=` only (`application/json`)

```python
def update_settings_api_v1_conversation_topics_settings_put(
    *,
    body: models.TopicSettings,
    media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> UpdateSettingsApiV1ConversationTopicsSettingsPutResponse: ...
```

### `client.conversations.list_all_conversations_api_v1_conversations_get`

`GET /api/v1/conversations`, operation reference `/paths/~1api~1v1~1conversations/get`

```python
def list_all_conversations_api_v1_conversations_get(
    *,
    limit: int = 50,
    cursor: str | None | UNSET = UNSET,
    owner_user_id: str | None | UNSET = UNSET,
    owner_user_ids: str | None | UNSET = UNSET,
    agent_id: str | None | UNSET = UNSET,
    created_from: date | None | UNSET = UNSET,
    created_before: date | None | UNSET = UNSET,
    topic_id: str | None | UNSET = UNSET,
    feedback: models.ApiV1ConversationsGetQueryFeedbackParameter1 | None | UNSET = UNSET,
    scope: models.ApiV1ConversationsGetQueryScopeParameter | UNSET = UNSET,
    origin_type: str | None | UNSET = UNSET,
    context_ref_system: str | None | UNSET = UNSET,
    context_ref_type: str | None | UNSET = UNSET,
    context_ref_id: str | None | UNSET = UNSET,
    context_ref_relationship: str | None | UNSET = UNSET,
    exclude_origin_type: str | None | UNSET = UNSET,
    title_query: str | None | UNSET = UNSET,
    attention_status: models.ApiV1ConversationsGetQueryAttentionStatusParameter1 | None | UNSET = UNSET,
    access_level: models.ApiV1ConversationsGetQueryAccessLevelParameter1 | None | UNSET = UNSET,
    unread: bool | None | UNSET = UNSET,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ListAllConversationsApiV1ConversationsGetResponse: ...
```

### `client.conversations.create_conversation_api_v1_conversations_post`

`POST /api/v1/conversations`, operation reference `/paths/~1api~1v1~1conversations/post`, request body as `body=` only (`application/json`)

```python
def create_conversation_api_v1_conversations_post(
    *,
    body: models.ConversationCreateRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> CreateConversationApiV1ConversationsPostResponse: ...
```

### `client.conversations.count_conversation_inbox_api_v1_conversations_counts_get`

`GET /api/v1/conversations/counts`, operation reference `/paths/~1api~1v1~1conversations~1counts/get`

```python
def count_conversation_inbox_api_v1_conversations_counts_get(
    *,
    agent_id: str | None | UNSET = UNSET,
    scope: models.ApiV1ConversationsCountsGetQueryScopeParameter | UNSET = UNSET,
    origin_type: str | None | UNSET = UNSET,
    context_ref_system: str | None | UNSET = UNSET,
    context_ref_type: str | None | UNSET = UNSET,
    context_ref_id: str | None | UNSET = UNSET,
    context_ref_relationship: str | None | UNSET = UNSET,
    exclude_origin_type: str | None | UNSET = UNSET,
    access_level: models.ApiV1ConversationsCountsGetQueryAccessLevelParameter1 | None | UNSET = UNSET,
    unread: bool | None | UNSET = UNSET,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> CountConversationInboxApiV1ConversationsCountsGetResponse: ...
```

### `client.conversations.search_conversations_api_v1_conversations_search_get`

`GET /api/v1/conversations/search`, operation reference `/paths/~1api~1v1~1conversations~1search/get`

```python
def search_conversations_api_v1_conversations_search_get(
    *,
    q: str,
    limit: int = 20,
    exclude_origin_type: str | None | UNSET = UNSET,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> SearchConversationsApiV1ConversationsSearchGetResponse: ...
```

### `client.conversations.list_conversation_titles_api_v1_conversations_titles_get`

`GET /api/v1/conversations/titles`, operation reference `/paths/~1api~1v1~1conversations~1titles/get`

```python
def list_conversation_titles_api_v1_conversations_titles_get(
    *,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ListConversationTitlesApiV1ConversationsTitlesGetResponse: ...
```

### `client.conversations.delete_conversation_api_v1_conversations__conversation_id__delete`

`DELETE /api/v1/conversations/{conversation_id}`, operation reference `/paths/~1api~1v1~1conversations~1{conversation_id}/delete`

```python
def delete_conversation_api_v1_conversations__conversation_id__delete(
    *,
    conversation_id: str,
    options: RequestOptions | None = None,
) -> DeleteConversationApiV1ConversationsConversationIdDeleteResponse: ...
```

### `client.conversations.get_conversation_api_v1_conversations__conversation_id__get`

`GET /api/v1/conversations/{conversation_id}`, operation reference `/paths/~1api~1v1~1conversations~1{conversation_id}/get`

```python
def get_conversation_api_v1_conversations__conversation_id__get(
    *,
    conversation_id: str,
    scope: models.ApiV1ConversationsConversationIdGetQueryScopeParameter | UNSET = UNSET,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetConversationApiV1ConversationsConversationIdGetResponse: ...
```

### `client.conversations.update_conversation_api_v1_conversations__conversation_id__patch`

`PATCH /api/v1/conversations/{conversation_id}`, operation reference `/paths/~1api~1v1~1conversations~1{conversation_id}/patch`, request body as `body=` only (`application/json`)

```python
def update_conversation_api_v1_conversations__conversation_id__patch(
    *,
    conversation_id: str,
    body: models.ConversationUpdateRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> UpdateConversationApiV1ConversationsConversationIdPatchResponse: ...
```

### `client.conversations.list_conversation_artifacts_api_v1_conversations__conversation_id__artifacts_get`

`GET /api/v1/conversations/{conversation_id}/artifacts`, operation reference `/paths/~1api~1v1~1conversations~1{conversation_id}~1artifacts/get`

```python
def list_conversation_artifacts_api_v1_conversations__conversation_id__artifacts_get(
    *,
    conversation_id: str,
    scope: models.ApiV1ConversationsConversationIdArtifactsGetQueryScopeParameter | UNSET = UNSET,
    limit: int = 500,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ListConversationArtifactsApiV1ConversationsConversationIdArtifactsGetResponse: ...
```

### `client.conversations.dismiss_conversation_attention_api_v1_conversations__conversation_id__attention_dismiss_post`

`POST /api/v1/conversations/{conversation_id}/attention/dismiss`, operation reference `/paths/~1api~1v1~1conversations~1{conversation_id}~1attention~1dismiss/post`, request body as `body=` only (`application/json`)

```python
def dismiss_conversation_attention_api_v1_conversations__conversation_id__attention_dismiss_post(
    *,
    conversation_id: str,
    body: models.ConversationAttentionDismissRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> DismissConversationAttentionApiV1ConversationsConversationIdAttentionDismissPostResponse: ...
```

### `client.conversations.get_cached_result_api_v1_conversations__conversation_id__cached_results__cache_id__get`

`GET /api/v1/conversations/{conversation_id}/cached-results/{cache_id}`, operation reference `/paths/~1api~1v1~1conversations~1{conversation_id}~1cached-results~1{cache_id}/get`

```python
def get_cached_result_api_v1_conversations__conversation_id__cached_results__cache_id__get(
    *,
    conversation_id: str,
    cache_id: str,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetCachedResultApiV1ConversationsConversationIdCachedResultsCacheIdGetResponse: ...
```

### `client.conversations.get_cached_result_items_api_v1_conversations__conversation_id__cached_results__cache_id__items_get`

`GET /api/v1/conversations/{conversation_id}/cached-results/{cache_id}/items`, operation reference `/paths/~1api~1v1~1conversations~1{conversation_id}~1cached-results~1{cache_id}~1items/get`

```python
def get_cached_result_items_api_v1_conversations__conversation_id__cached_results__cache_id__items_get(
    *,
    conversation_id: str,
    cache_id: str,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetCachedResultItemsApiV1ConversationsConversationIdCachedResultsCacheIdItemsGetResponse: ...
```

### `client.conversations.get_conversation_call_request_snapshot_api_v1_conversations__conversation_id__calls__call_id__request_snapshot_get`

`GET /api/v1/conversations/{conversation_id}/calls/{call_id}/request-snapshot`, operation reference `/paths/~1api~1v1~1conversations~1{conversation_id}~1calls~1{call_id}~1request-snapshot/get`

```python
def get_conversation_call_request_snapshot_api_v1_conversations__conversation_id__calls__call_id__request_snapshot_get(
    *,
    conversation_id: str,
    call_id: str,
    usage_event_key: str | None | UNSET = UNSET,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetConversationCallRequestSnapshotApiV1ConversationsConversationIdCallsCallIdRequestSnapshotGetResponse: ...
```

### `client.conversations.stream_conversation_changes_api_v1_conversations__conversation_id__changes_stream_get`

`GET /api/v1/conversations/{conversation_id}/changes/stream`, operation reference `/paths/~1api~1v1~1conversations~1{conversation_id}~1changes~1stream/get`

```python
def stream_conversation_changes_api_v1_conversations__conversation_id__changes_stream_get(
    *,
    conversation_id: str,
    response_media_type: Literal['text/event-stream'] | None = None,
    options: RequestOptions | None = None,
) -> StreamConversationChangesApiV1ConversationsConversationIdChangesStreamGetResponse: ...
```

### `client.conversations.select_compare_variant_api_v1_conversations__conversation_id__compare_select_post`

`POST /api/v1/conversations/{conversation_id}/compare/select`, operation reference `/paths/~1api~1v1~1conversations~1{conversation_id}~1compare~1select/post`, request body as `body=` only (`application/json`)

```python
def select_compare_variant_api_v1_conversations__conversation_id__compare_select_post(
    *,
    conversation_id: str,
    body: models.CompareVariantSelectRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> SelectCompareVariantApiV1ConversationsConversationIdCompareSelectPostResponse: ...
```

### `client.conversations.get_conversation_context_usage_detail_api_v1_conversations__conversation_id__context_usage__call_id__get`

`GET /api/v1/conversations/{conversation_id}/context-usage/{call_id}`, operation reference `/paths/~1api~1v1~1conversations~1{conversation_id}~1context-usage~1{call_id}/get`

```python
def get_conversation_context_usage_detail_api_v1_conversations__conversation_id__context_usage__call_id__get(
    *,
    conversation_id: str,
    call_id: str,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetConversationContextUsageDetailApiV1ConversationsConversationIdContextUsageCallIdGetResponse: ...
```

### `client.conversations.get_conversation_dataset_api_v1_conversations__conversation_id__datasets__cache_id__get`

`GET /api/v1/conversations/{conversation_id}/datasets/{cache_id}`, operation reference `/paths/~1api~1v1~1conversations~1{conversation_id}~1datasets~1{cache_id}/get`

```python
def get_conversation_dataset_api_v1_conversations__conversation_id__datasets__cache_id__get(
    *,
    conversation_id: str,
    cache_id: str,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetConversationDatasetApiV1ConversationsConversationIdDatasetsCacheIdGetResponse: ...
```

### `client.conversations.get_conversation_goal_overview_api_v1_conversations__conversation_id__goal_get`

`GET /api/v1/conversations/{conversation_id}/goal`, operation reference `/paths/~1api~1v1~1conversations~1{conversation_id}~1goal/get`

```python
def get_conversation_goal_overview_api_v1_conversations__conversation_id__goal_get(
    *,
    conversation_id: str,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetConversationGoalOverviewApiV1ConversationsConversationIdGoalGetResponse: ...
```

### `client.conversations.update_conversation_goal_api_v1_conversations__conversation_id__goal_patch`

`PATCH /api/v1/conversations/{conversation_id}/goal`, operation reference `/paths/~1api~1v1~1conversations~1{conversation_id}~1goal/patch`, request body as `body=` only (`application/json`)

```python
def update_conversation_goal_api_v1_conversations__conversation_id__goal_patch(
    *,
    conversation_id: str,
    body: models.GoalUpdateRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> UpdateConversationGoalApiV1ConversationsConversationIdGoalPatchResponse: ...
```

### `client.conversations.start_conversation_goal_api_v1_conversations__conversation_id__goal_post`

`POST /api/v1/conversations/{conversation_id}/goal`, operation reference `/paths/~1api~1v1~1conversations~1{conversation_id}~1goal/post`, request body as `body=` only (`application/json`)

```python
def start_conversation_goal_api_v1_conversations__conversation_id__goal_post(
    *,
    conversation_id: str,
    X_AgentFlow_Eval_Environment: str | None | UNSET = UNSET,
    body: models.GoalStartRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> StartConversationGoalApiV1ConversationsConversationIdGoalPostResponse: ...
```

### `client.conversations.archive_conversation_goal_api_v1_conversations__conversation_id__goal_archive_post`

`POST /api/v1/conversations/{conversation_id}/goal/archive`, operation reference `/paths/~1api~1v1~1conversations~1{conversation_id}~1goal~1archive/post`, request body as `body=` only (`application/json`)

```python
def archive_conversation_goal_api_v1_conversations__conversation_id__goal_archive_post(
    *,
    conversation_id: str,
    body: models.ApiV1ConversationsConversationIdGoalArchivePostRequest | UNSET = UNSET,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ArchiveConversationGoalApiV1ConversationsConversationIdGoalArchivePostResponse: ...
```

### `client.conversations.cancel_conversation_goal_api_v1_conversations__conversation_id__goal_cancel_post`

`POST /api/v1/conversations/{conversation_id}/goal/cancel`, operation reference `/paths/~1api~1v1~1conversations~1{conversation_id}~1goal~1cancel/post`, request body as `body=` only (`application/json`)

```python
def cancel_conversation_goal_api_v1_conversations__conversation_id__goal_cancel_post(
    *,
    conversation_id: str,
    body: models.ApiV1ConversationsConversationIdGoalCancelPostRequest | UNSET = UNSET,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> CancelConversationGoalApiV1ConversationsConversationIdGoalCancelPostResponse: ...
```

### `client.conversations.check_conversation_goal_now_api_v1_conversations__conversation_id__goal_check_now_post`

`POST /api/v1/conversations/{conversation_id}/goal/check-now`, operation reference `/paths/~1api~1v1~1conversations~1{conversation_id}~1goal~1check-now/post`

```python
def check_conversation_goal_now_api_v1_conversations__conversation_id__goal_check_now_post(
    *,
    conversation_id: str,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> CheckConversationGoalNowApiV1ConversationsConversationIdGoalCheckNowPostResponse: ...
```

### `client.conversations.get_conversation_goal_events_api_v1_conversations__conversation_id__goal_events_get`

`GET /api/v1/conversations/{conversation_id}/goal/events`, operation reference `/paths/~1api~1v1~1conversations~1{conversation_id}~1goal~1events/get`

```python
def get_conversation_goal_events_api_v1_conversations__conversation_id__goal_events_get(
    *,
    conversation_id: str,
    before_sequence: int | None | UNSET = UNSET,
    limit: int = 50,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetConversationGoalEventsApiV1ConversationsConversationIdGoalEventsGetResponse: ...
```

### `client.conversations.pause_conversation_goal_api_v1_conversations__conversation_id__goal_pause_post`

`POST /api/v1/conversations/{conversation_id}/goal/pause`, operation reference `/paths/~1api~1v1~1conversations~1{conversation_id}~1goal~1pause/post`, request body as `body=` only (`application/json`)

```python
def pause_conversation_goal_api_v1_conversations__conversation_id__goal_pause_post(
    *,
    conversation_id: str,
    body: models.ApiV1ConversationsConversationIdGoalPausePostRequest | UNSET = UNSET,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> PauseConversationGoalApiV1ConversationsConversationIdGoalPausePostResponse: ...
```

### `client.conversations.reopen_conversation_goal_api_v1_conversations__conversation_id__goal_reopen_post`

`POST /api/v1/conversations/{conversation_id}/goal/reopen`, operation reference `/paths/~1api~1v1~1conversations~1{conversation_id}~1goal~1reopen/post`, request body as `body=` only (`application/json`)

```python
def reopen_conversation_goal_api_v1_conversations__conversation_id__goal_reopen_post(
    *,
    conversation_id: str,
    body: models.ApiV1ConversationsConversationIdGoalReopenPostRequest | UNSET = UNSET,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ReopenConversationGoalApiV1ConversationsConversationIdGoalReopenPostResponse: ...
```

### `client.conversations.resume_conversation_goal_api_v1_conversations__conversation_id__goal_resume_post`

`POST /api/v1/conversations/{conversation_id}/goal/resume`, operation reference `/paths/~1api~1v1~1conversations~1{conversation_id}~1goal~1resume/post`, request body as `body=` only (`application/json`)

```python
def resume_conversation_goal_api_v1_conversations__conversation_id__goal_resume_post(
    *,
    conversation_id: str,
    body: models.ApiV1ConversationsConversationIdGoalResumePostRequest | UNSET = UNSET,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ResumeConversationGoalApiV1ConversationsConversationIdGoalResumePostResponse: ...
```

### `client.conversations.list_conversation_grants_api_v1_conversations__conversation_id__grants_get`

`GET /api/v1/conversations/{conversation_id}/grants`, operation reference `/paths/~1api~1v1~1conversations~1{conversation_id}~1grants/get`

```python
def list_conversation_grants_api_v1_conversations__conversation_id__grants_get(
    *,
    conversation_id: str,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ListConversationGrantsApiV1ConversationsConversationIdGrantsGetResponse: ...
```

### `client.conversations.upsert_conversation_grant_api_v1_conversations__conversation_id__grants_put`

`PUT /api/v1/conversations/{conversation_id}/grants`, operation reference `/paths/~1api~1v1~1conversations~1{conversation_id}~1grants/put`, request body as `body=` only (`application/json`)

```python
def upsert_conversation_grant_api_v1_conversations__conversation_id__grants_put(
    *,
    conversation_id: str,
    body: models.ConversationGrantRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> UpsertConversationGrantApiV1ConversationsConversationIdGrantsPutResponse: ...
```

### `client.conversations.revoke_conversation_grant_api_v1_conversations__conversation_id__grants__grant_id__delete`

`DELETE /api/v1/conversations/{conversation_id}/grants/{grant_id}`, operation reference `/paths/~1api~1v1~1conversations~1{conversation_id}~1grants~1{grant_id}/delete`

```python
def revoke_conversation_grant_api_v1_conversations__conversation_id__grants__grant_id__delete(
    *,
    conversation_id: str,
    grant_id: str,
    options: RequestOptions | None = None,
) -> RevokeConversationGrantApiV1ConversationsConversationIdGrantsGrantIdDeleteResponse: ...
```

### `client.conversations.get_conversation_info_view_api_v1_conversations__conversation_id__info_get`

`GET /api/v1/conversations/{conversation_id}/info`, operation reference `/paths/~1api~1v1~1conversations~1{conversation_id}~1info/get`

```python
def get_conversation_info_view_api_v1_conversations__conversation_id__info_get(
    *,
    conversation_id: str,
    scope: models.ApiV1ConversationsConversationIdInfoGetQueryScopeParameter | UNSET = UNSET,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetConversationInfoViewApiV1ConversationsConversationIdInfoGetResponse: ...
```

### `client.conversations.get_conversation_llm_format_api_v1_conversations__conversation_id__llm_format_get`

`GET /api/v1/conversations/{conversation_id}/llm-format`, operation reference `/paths/~1api~1v1~1conversations~1{conversation_id}~1llm-format/get`

```python
def get_conversation_llm_format_api_v1_conversations__conversation_id__llm_format_get(
    *,
    conversation_id: str,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetConversationLlmFormatApiV1ConversationsConversationIdLlmFormatGetResponse: ...
```

### `client.conversations.mark_conversation_read_api_v1_conversations__conversation_id__mark_read_post`

`POST /api/v1/conversations/{conversation_id}/mark-read`, operation reference `/paths/~1api~1v1~1conversations~1{conversation_id}~1mark-read/post`

```python
def mark_conversation_read_api_v1_conversations__conversation_id__mark_read_post(
    *,
    conversation_id: str,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> MarkConversationReadApiV1ConversationsConversationIdMarkReadPostResponse: ...
```

### `client.conversations.list_conversation_markers_api_v1_conversations__conversation_id__markers_get`

`GET /api/v1/conversations/{conversation_id}/markers`, operation reference `/paths/~1api~1v1~1conversations~1{conversation_id}~1markers/get`

```python
def list_conversation_markers_api_v1_conversations__conversation_id__markers_get(
    *,
    conversation_id: str,
    kind: models.ApiV1ConversationsConversationIdMarkersGetQueryKindParameter1 | None | UNSET = UNSET,
    state: models.ApiV1ConversationsConversationIdMarkersGetQueryStateParameter1 | None | UNSET = UNSET,
    limit: int = 100,
    offset: int = 0,
    cursor: str | None | UNSET = UNSET,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ListConversationMarkersApiV1ConversationsConversationIdMarkersGetResponse: ...
```

### `client.conversations.resolve_conversation_marker_api_v1_conversations__conversation_id__markers__marker_id__resolve_post`

`POST /api/v1/conversations/{conversation_id}/markers/{marker_id}/resolve`, operation reference `/paths/~1api~1v1~1conversations~1{conversation_id}~1markers~1{marker_id}~1resolve/post`

```python
def resolve_conversation_marker_api_v1_conversations__conversation_id__markers__marker_id__resolve_post(
    *,
    conversation_id: str,
    marker_id: str,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ResolveConversationMarkerApiV1ConversationsConversationIdMarkersMarkerIdResolvePostResponse: ...
```

### `client.conversations.list_conversation_messages_api_v1_conversations__conversation_id__messages_get`

`GET /api/v1/conversations/{conversation_id}/messages`, operation reference `/paths/~1api~1v1~1conversations~1{conversation_id}~1messages/get`

```python
def list_conversation_messages_api_v1_conversations__conversation_id__messages_get(
    *,
    conversation_id: str,
    limit: int = 50,
    offset: int = 0,
    cursor: str | None | UNSET = UNSET,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ListConversationMessagesApiV1ConversationsConversationIdMessagesGetResponse: ...
```

### `client.conversations.add_conversation_message_api_v1_conversations__conversation_id__messages_post`

`POST /api/v1/conversations/{conversation_id}/messages`, operation reference `/paths/~1api~1v1~1conversations~1{conversation_id}~1messages/post`, request body as `body=` only (`application/json`)

```python
def add_conversation_message_api_v1_conversations__conversation_id__messages_post(
    *,
    conversation_id: str,
    body: models.ConversationMessageCreateRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> AddConversationMessageApiV1ConversationsConversationIdMessagesPostResponse: ...
```

### `client.conversations.delete_conversation_messages_from_part_api_v1_conversations__conversation_id__parts__part_id__delete`

`DELETE /api/v1/conversations/{conversation_id}/parts/{part_id}`, operation reference `/paths/~1api~1v1~1conversations~1{conversation_id}~1parts~1{part_id}/delete`

```python
def delete_conversation_messages_from_part_api_v1_conversations__conversation_id__parts__part_id__delete(
    *,
    conversation_id: str,
    part_id: str,
    options: RequestOptions | None = None,
) -> DeleteConversationMessagesFromPartApiV1ConversationsConversationIdPartsPartIdDeleteResponse: ...
```

### `client.evaluation_datasets.prepare_conversation_dataset_question_api_v1_conversations__conversation_id__parts__part_id__dataset_question_get`

`GET /api/v1/conversations/{conversation_id}/parts/{part_id}/dataset-question`, operation reference `/paths/~1api~1v1~1conversations~1{conversation_id}~1parts~1{part_id}~1dataset-question/get`

```python
def prepare_conversation_dataset_question_api_v1_conversations__conversation_id__parts__part_id__dataset_question_get(
    *,
    conversation_id: str,
    part_id: str,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> PrepareConversationDatasetQuestionApiV1ConversationsConversationIdPartsPartIdDatasetQuestionGetResponse: ...
```

### `client.conversations.update_conversation_part_feedback_api_v1_conversations__conversation_id__parts__part_id__feedback_patch`

`PATCH /api/v1/conversations/{conversation_id}/parts/{part_id}/feedback`, operation reference `/paths/~1api~1v1~1conversations~1{conversation_id}~1parts~1{part_id}~1feedback/patch`, request body as `body=` only (`application/json`)

```python
def update_conversation_part_feedback_api_v1_conversations__conversation_id__parts__part_id__feedback_patch(
    *,
    conversation_id: str,
    part_id: str,
    scope: models.ApiV1ConversationsConversationIdPartsPartIdFeedbackPatchQueryScopeParameter | UNSET = UNSET,
    body: models.ConversationPartFeedbackRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> UpdateConversationPartFeedbackApiV1ConversationsConversationIdPartsPartIdFeedbackPatchResponse: ...
```

### `client.conversations.list_conversation_runs_api_v1_conversations__conversation_id__runs_get`

`GET /api/v1/conversations/{conversation_id}/runs`, operation reference `/paths/~1api~1v1~1conversations~1{conversation_id}~1runs/get`

```python
def list_conversation_runs_api_v1_conversations__conversation_id__runs_get(
    *,
    conversation_id: str,
    status: models.ApiV1ConversationsConversationIdRunsGetQueryStatusParameter1 | None | UNSET = UNSET,
    limit: int = 50,
    offset: int = 0,
    cursor: str | None | UNSET = UNSET,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ListConversationRunsApiV1ConversationsConversationIdRunsGetResponse: ...
```

### `client.conversations.get_conversation_run_api_v1_conversations__conversation_id__runs__run_id__get`

`GET /api/v1/conversations/{conversation_id}/runs/{run_id}`, operation reference `/paths/~1api~1v1~1conversations~1{conversation_id}~1runs~1{run_id}/get`

```python
def get_conversation_run_api_v1_conversations__conversation_id__runs__run_id__get(
    *,
    conversation_id: str,
    run_id: str,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetConversationRunApiV1ConversationsConversationIdRunsRunIdGetResponse: ...
```

### `client.conversations.stream_run_events_api_v1_conversations__conversation_id__runs__run_id__events_get`

`GET /api/v1/conversations/{conversation_id}/runs/{run_id}/events`, operation reference `/paths/~1api~1v1~1conversations~1{conversation_id}~1runs~1{run_id}~1events/get`

```python
def stream_run_events_api_v1_conversations__conversation_id__runs__run_id__events_get(
    *,
    conversation_id: str,
    run_id: str,
    after: str | None | UNSET = UNSET,
    Last_Event_ID: str | None | UNSET = UNSET,
    response_media_type: Literal['text/event-stream'] | None = None,
    options: RequestOptions | None = None,
) -> StreamRunEventsApiV1ConversationsConversationIdRunsRunIdEventsGetResponse: ...
```

### `client.conversations.stream_conversation_updates_api_v1_conversations__conversation_id__stream_get`

`GET /api/v1/conversations/{conversation_id}/stream`, operation reference `/paths/~1api~1v1~1conversations~1{conversation_id}~1stream/get`

```python
def stream_conversation_updates_api_v1_conversations__conversation_id__stream_get(
    *,
    conversation_id: str,
    poll_interval: float = 0.5,
    cursor: str | None | UNSET = UNSET,
    watch_goal: bool = False,
    Last_Event_ID: str | None | UNSET = UNSET,
    response_media_type: Literal['text/event-stream'] | None = None,
    options: RequestOptions | None = None,
) -> StreamConversationUpdatesApiV1ConversationsConversationIdStreamGetResponse: ...
```

### `client.conversations.get_conversation_timeline_api_v1_conversations__conversation_id__timeline_get`

`GET /api/v1/conversations/{conversation_id}/timeline`, operation reference `/paths/~1api~1v1~1conversations~1{conversation_id}~1timeline/get`

```python
def get_conversation_timeline_api_v1_conversations__conversation_id__timeline_get(
    *,
    conversation_id: str,
    scope: models.ApiV1ConversationsConversationIdTimelineGetQueryScopeParameter | UNSET = UNSET,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetConversationTimelineApiV1ConversationsConversationIdTimelineGetResponse: ...
```

### `client.conversations.get_conversation_trace_view_api_v1_conversations__conversation_id__trace_get`

`GET /api/v1/conversations/{conversation_id}/trace`, operation reference `/paths/~1api~1v1~1conversations~1{conversation_id}~1trace/get`

```python
def get_conversation_trace_view_api_v1_conversations__conversation_id__trace_get(
    *,
    conversation_id: str,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetConversationTraceViewApiV1ConversationsConversationIdTraceGetResponse: ...
```

### `client.agent_execution.start_conversation_turn_api_v1_conversations__conversation_id__turns_post`

`POST /api/v1/conversations/{conversation_id}/turns`, operation reference `/paths/~1api~1v1~1conversations~1{conversation_id}~1turns/post`, request body as `body=` only (`application/json`)

```python
def start_conversation_turn_api_v1_conversations__conversation_id__turns_post(
    *,
    conversation_id: str,
    body: models.ConversationTurnRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json', 'text/event-stream'] | None = None,
    options: RequestOptions | None = None,
) -> StartConversationTurnApiV1ConversationsConversationIdTurnsPostResponse: ...
```

`resources/agent_execution/_sync.py` also declares overloads of the method, which narrow its body or its result by the media types a call chooses.

### `client.agent_execution.regenerate_conversation_turn_api_v1_conversations__conversation_id__turns__message_id__regenerate_post`

`POST /api/v1/conversations/{conversation_id}/turns/{message_id}/regenerate`, operation reference `/paths/~1api~1v1~1conversations~1{conversation_id}~1turns~1{message_id}~1regenerate/post`, request body as `body=` only (`application/json`)

```python
def regenerate_conversation_turn_api_v1_conversations__conversation_id__turns__message_id__regenerate_post(
    *,
    conversation_id: str,
    message_id: str,
    body: models.RegenerateTurnRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json', 'text/event-stream'] | None = None,
    options: RequestOptions | None = None,
) -> RegenerateConversationTurnApiV1ConversationsConversationIdTurnsMessageIdRegeneratePostResponse: ...
```

`resources/agent_execution/_sync.py` also declares overloads of the method, which narrow its body or its result by the media types a call chooses.

### `client.agent_execution.retry_failed_conversation_turn_api_v1_conversations__conversation_id__turns__message_id__retry_post`

`POST /api/v1/conversations/{conversation_id}/turns/{message_id}/retry`, operation reference `/paths/~1api~1v1~1conversations~1{conversation_id}~1turns~1{message_id}~1retry/post`, request body as `body=` only (`application/json`)

```python
def retry_failed_conversation_turn_api_v1_conversations__conversation_id__turns__message_id__retry_post(
    *,
    conversation_id: str,
    message_id: str,
    body: models.FailedTurnRetryRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json', 'text/event-stream'] | None = None,
    options: RequestOptions | None = None,
) -> RetryFailedConversationTurnApiV1ConversationsConversationIdTurnsMessageIdRetryPostResponse: ...
```

`resources/agent_execution/_sync.py` also declares overloads of the method, which narrow its body or its result by the media types a call chooses.

### `client.decision_requests.list_decisions_api_v1_decision_requests_get`

`GET /api/v1/decision-requests`, operation reference `/paths/~1api~1v1~1decision-requests/get`

```python
def list_decisions_api_v1_decision_requests_get(
    *,
    status: models.ApiV1DecisionRequestsGetQueryStatusParameter | UNSET = UNSET,
    limit: int = 50,
    cursor: str | None | UNSET = UNSET,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ListDecisionsApiV1DecisionRequestsGetResponse: ...
```

### `client.decision_requests.create_decision_api_v1_decision_requests_post`

`POST /api/v1/decision-requests`, operation reference `/paths/~1api~1v1~1decision-requests/post`, request body as `body=` only (`application/json`)

```python
def create_decision_api_v1_decision_requests_post(
    *,
    body: models.CreateDecision,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> CreateDecisionApiV1DecisionRequestsPostResponse: ...
```

### `client.decision_requests.get_decision_api_v1_decision_requests__decision_id__get`

`GET /api/v1/decision-requests/{decision_id}`, operation reference `/paths/~1api~1v1~1decision-requests~1{decision_id}/get`

```python
def get_decision_api_v1_decision_requests__decision_id__get(
    *,
    decision_id: str,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetDecisionApiV1DecisionRequestsDecisionIdGetResponse: ...
```

### `client.decision_requests.answer_decision_api_v1_decision_requests__decision_id__answer_post`

`POST /api/v1/decision-requests/{decision_id}/answer`, operation reference `/paths/~1api~1v1~1decision-requests~1{decision_id}~1answer/post`, request body as `body=` only (`application/json`)

```python
def answer_decision_api_v1_decision_requests__decision_id__answer_post(
    *,
    decision_id: str,
    body: models.AnswerDecision,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> AnswerDecisionApiV1DecisionRequestsDecisionIdAnswerPostResponse: ...
```

### `client.decision_requests.withdraw_decision_api_v1_decision_requests__decision_id__withdraw_post`

`POST /api/v1/decision-requests/{decision_id}/withdraw`, operation reference `/paths/~1api~1v1~1decision-requests~1{decision_id}~1withdraw/post`

```python
def withdraw_decision_api_v1_decision_requests__decision_id__withdraw_post(
    *,
    decision_id: str,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> WithdrawDecisionApiV1DecisionRequestsDecisionIdWithdrawPostResponse: ...
```

### `client.delegation_events.cancel_event_binding_api_v1_delegation_events_cancel_post`

`POST /api/v1/delegation-events/cancel`, operation reference `/paths/~1api~1v1~1delegation-events~1cancel/post`, request body as `body=` only (`application/json`)

```python
def cancel_event_binding_api_v1_delegation_events_cancel_post(
    *,
    body: models.DelegatedExecutionTarget,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> CancelEventBindingApiV1DelegationEventsCancelPostResponse: ...
```

### `client.delegation_events.deliver_event_api_v1_delegation_events_deliver_post`

`POST /api/v1/delegation-events/deliver`, operation reference `/paths/~1api~1v1~1delegation-events~1deliver/post`, request body as `body=` only (`application/json`)

```python
def deliver_event_api_v1_delegation_events_deliver_post(
    *,
    body: models.DelegationEventDeliveryRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> DeliverEventApiV1DelegationEventsDeliverPostResponse: ...
```

### `client.delegation_events.inspect_event_binding_api_v1_delegation_events_inspect_post`

`POST /api/v1/delegation-events/inspect`, operation reference `/paths/~1api~1v1~1delegation-events~1inspect/post`, request body as `body=` only (`application/json`)

```python
def inspect_event_binding_api_v1_delegation_events_inspect_post(
    *,
    body: models.DelegatedExecutionTarget,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> InspectEventBindingApiV1DelegationEventsInspectPostResponse: ...
```

### `client.documents.get_attachment_citation_text_api_v1_documents_attachment_citation_text_get`

`GET /api/v1/documents/attachment-citation-text`, operation reference `/paths/~1api~1v1~1documents~1attachment-citation-text/get`

```python
def get_attachment_citation_text_api_v1_documents_attachment_citation_text_get(
    *,
    file_id: UUID,
    text_sha256: str,
    start_line: int,
    end_line: int,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetAttachmentCitationTextApiV1DocumentsAttachmentCitationTextGetResponse: ...
```

### `client.documents.get_document_citation_text_api_v1_documents_citation_text_get`

`GET /api/v1/documents/citation-text`, operation reference `/paths/~1api~1v1~1documents~1citation-text/get`

```python
def get_document_citation_text_api_v1_documents_citation_text_get(
    *,
    kb_id: UUID,
    document_id: str,
    text_sha256: str,
    start_line: int,
    end_line: int,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetDocumentCitationTextApiV1DocumentsCitationTextGetResponse: ...
```

### `client.documents.download_knowledge_base_original_api_v1_documents_download_get`

`GET /api/v1/documents/download`, operation reference `/paths/~1api~1v1~1documents~1download/get`

```python
def download_knowledge_base_original_api_v1_documents_download_get(
    *,
    source: Literal['knowledge_base'],
    kb_id: UUID,
    document_id: str,
    options: RequestOptions | None = None,
) -> DownloadKnowledgeBaseOriginalApiV1DocumentsDownloadGetResponse: ...
```

### `client.documents.get_slide_preview_api_v1_documents_slide_preview_get`

`GET /api/v1/documents/slide-preview`, operation reference `/paths/~1api~1v1~1documents~1slide-preview/get`

```python
def get_slide_preview_api_v1_documents_slide_preview_get(
    *,
    source: models.ApiV1DocumentsSlidePreviewGetQuerySourceParameter,
    file_id: str | None | UNSET = UNSET,
    kb_id: UUID | None | UNSET = UNSET,
    document_id: str | None | UNSET = UNSET,
    options: RequestOptions | None = None,
) -> GetSlidePreviewApiV1DocumentsSlidePreviewGetResponse: ...
```

### `client.documents.get_document_viewer_api_v1_documents_viewer_get`

`GET /api/v1/documents/viewer`, operation reference `/paths/~1api~1v1~1documents~1viewer/get`

```python
def get_document_viewer_api_v1_documents_viewer_get(
    *,
    source: models.ApiV1DocumentsViewerGetQuerySourceParameter,
    kb_id: UUID | None | UNSET = UNSET,
    document_id: str | None | UNSET = UNSET,
    file_id: str | None | UNSET = UNSET,
    agent_id: str | None | UNSET = UNSET,
    artifact_id: str | None | UNSET = UNSET,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetDocumentViewerApiV1DocumentsViewerGetResponse: ...
```

### `client.evaluations.list_evaluation_conversations_api_v1_evals_get`

`GET /api/v1/evals`, operation reference `/paths/~1api~1v1~1evals/get`

```python
def list_evaluation_conversations_api_v1_evals_get(
    *,
    limit: int = 50,
    offset: int = 0,
    cursor: str | None | UNSET = UNSET,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ListEvaluationConversationsApiV1EvalsGetResponse: ...
```

### `client.evaluations.list_evaluation_environments_api_v1_evals_environments_get`

`GET /api/v1/evals/environments`, operation reference `/paths/~1api~1v1~1evals~1environments/get`

```python
def list_evaluation_environments_api_v1_evals_environments_get(
    *,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ListEvaluationEnvironmentsApiV1EvalsEnvironmentsGetResponse: ...
```

### `client.evaluations.evaluation_monthly_budget_api_v1_evals_monthly_budget_get`

`GET /api/v1/evals/monthly-budget`, operation reference `/paths/~1api~1v1~1evals~1monthly-budget/get`

```python
def evaluation_monthly_budget_api_v1_evals_monthly_budget_get(
    *,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> EvaluationMonthlyBudgetApiV1EvalsMonthlyBudgetGetResponse: ...
```

### `client.evaluations.list_evaluation_question_sets_api_v1_evals_question_sets_get`

`GET /api/v1/evals/question-sets`, operation reference `/paths/~1api~1v1~1evals~1question-sets/get`

```python
def list_evaluation_question_sets_api_v1_evals_question_sets_get(
    *,
    limit: int = 50,
    offset: int = 0,
    cursor: str | None | UNSET = UNSET,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ListEvaluationQuestionSetsApiV1EvalsQuestionSetsGetResponse: ...
```

### `client.evaluations.create_evaluation_question_set_api_v1_evals_question_sets_post`

`POST /api/v1/evals/question-sets`, operation reference `/paths/~1api~1v1~1evals~1question-sets/post`, request body as `body=` only (`application/json`)

```python
def create_evaluation_question_set_api_v1_evals_question_sets_post(
    *,
    Idempotency_Key: str | None | UNSET = UNSET,
    body: models.EvaluationQuestionSetRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> CreateEvaluationQuestionSetApiV1EvalsQuestionSetsPostResponse: ...
```

### `client.evaluations.page_saved_evaluation_question_sets_api_v1_evals_question_sets_page_get`

`GET /api/v1/evals/question-sets/page`, operation reference `/paths/~1api~1v1~1evals~1question-sets~1page/get`

```python
def page_saved_evaluation_question_sets_api_v1_evals_question_sets_page_get(
    *,
    limit: int = 50,
    cursor: str | None | UNSET = UNSET,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> PageSavedEvaluationQuestionSetsApiV1EvalsQuestionSetsPageGetResponse: ...
```

### `client.evaluations.delete_evaluation_question_set_api_v1_evals_question_sets__question_set_id__delete`

`DELETE /api/v1/evals/question-sets/{question_set_id}`, operation reference `/paths/~1api~1v1~1evals~1question-sets~1{question_set_id}/delete`

```python
def delete_evaluation_question_set_api_v1_evals_question_sets__question_set_id__delete(
    *,
    question_set_id: str,
    options: RequestOptions | None = None,
) -> DeleteEvaluationQuestionSetApiV1EvalsQuestionSetsQuestionSetIdDeleteResponse: ...
```

### `client.evaluations.get_evaluation_question_set_api_v1_evals_question_sets__question_set_id__get`

`GET /api/v1/evals/question-sets/{question_set_id}`, operation reference `/paths/~1api~1v1~1evals~1question-sets~1{question_set_id}/get`

```python
def get_evaluation_question_set_api_v1_evals_question_sets__question_set_id__get(
    *,
    question_set_id: str,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetEvaluationQuestionSetApiV1EvalsQuestionSetsQuestionSetIdGetResponse: ...
```

### `client.evaluations.replace_evaluation_question_set_api_v1_evals_question_sets__question_set_id__put`

`PUT /api/v1/evals/question-sets/{question_set_id}`, operation reference `/paths/~1api~1v1~1evals~1question-sets~1{question_set_id}/put`, request body as `body=` only (`application/json`)

```python
def replace_evaluation_question_set_api_v1_evals_question_sets__question_set_id__put(
    *,
    question_set_id: str,
    body: models.EvaluationQuestionSetReplaceRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ReplaceEvaluationQuestionSetApiV1EvalsQuestionSetsQuestionSetIdPutResponse: ...
```

### `client.evaluations.save_evaluation_question_set_item_api_v1_evals_question_sets__question_set_id__questions__item_id__put`

`PUT /api/v1/evals/question-sets/{question_set_id}/questions/{item_id}`, operation reference `/paths/~1api~1v1~1evals~1question-sets~1{question_set_id}~1questions~1{item_id}/put`, request body as `body=` only (`application/json`)

```python
def save_evaluation_question_set_item_api_v1_evals_question_sets__question_set_id__questions__item_id__put(
    *,
    question_set_id: str,
    item_id: str,
    body: models.EvaluationQuestionSetItemRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> SaveEvaluationQuestionSetItemApiV1EvalsQuestionSetsQuestionSetIdQuestionsItemIdPutResponse: ...
```

### `client.evaluations.lookup_evaluation_request_api_v1_evals_requests__idempotency_key__get`

`GET /api/v1/evals/requests/{idempotency_key}`, operation reference `/paths/~1api~1v1~1evals~1requests~1{idempotency_key}/get`

```python
def lookup_evaluation_request_api_v1_evals_requests__idempotency_key__get(
    *,
    idempotency_key: str,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> LookupEvaluationRequestApiV1EvalsRequestsIdempotencyKeyGetResponse: ...
```

### `client.evaluations.cancel_evaluation_request_api_v1_evals_requests__idempotency_key__cancel_post`

`POST /api/v1/evals/requests/{idempotency_key}/cancel`, operation reference `/paths/~1api~1v1~1evals~1requests~1{idempotency_key}~1cancel/post`

```python
def cancel_evaluation_request_api_v1_evals_requests__idempotency_key__cancel_post(
    *,
    idempotency_key: str,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> CancelEvaluationRequestApiV1EvalsRequestsIdempotencyKeyCancelPostResponse: ...
```

### `client.evaluations.list_evaluation_runs_api_v1_evals_runs_get`

`GET /api/v1/evals/runs`, operation reference `/paths/~1api~1v1~1evals~1runs/get`

```python
def list_evaluation_runs_api_v1_evals_runs_get(
    *,
    limit: int = 50,
    offset: int = 0,
    cursor: str | None | UNSET = UNSET,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ListEvaluationRunsApiV1EvalsRunsGetResponse: ...
```

### `client.evaluations.create_evaluation_run_api_v1_evals_runs_post`

`POST /api/v1/evals/runs`, operation reference `/paths/~1api~1v1~1evals~1runs/post`, request body as `body=` only (`application/json`)

```python
def create_evaluation_run_api_v1_evals_runs_post(
    *,
    Idempotency_Key: str,
    body: models.EvaluationRunCreateRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> CreateEvaluationRunApiV1EvalsRunsPostResponse: ...
```

### `client.evaluations.page_evaluation_runs_api_v1_evals_runs_page_get`

`GET /api/v1/evals/runs/page`, operation reference `/paths/~1api~1v1~1evals~1runs~1page/get`

```python
def page_evaluation_runs_api_v1_evals_runs_page_get(
    *,
    limit: int = 50,
    cursor: str | None | UNSET = UNSET,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> PageEvaluationRunsApiV1EvalsRunsPageGetResponse: ...
```

### `client.evaluations.preflight_evaluation_run_api_v1_evals_runs_preflight_post`

`POST /api/v1/evals/runs/preflight`, operation reference `/paths/~1api~1v1~1evals~1runs~1preflight/post`, request body as `body=` only (`application/json`)

```python
def preflight_evaluation_run_api_v1_evals_runs_preflight_post(
    *,
    body: models.EvaluationRunCreateRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> PreflightEvaluationRunApiV1EvalsRunsPreflightPostResponse: ...
```

### `client.evaluations.get_evaluation_run_api_v1_evals_runs__run_id__get`

`GET /api/v1/evals/runs/{run_id}`, operation reference `/paths/~1api~1v1~1evals~1runs~1{run_id}/get`

```python
def get_evaluation_run_api_v1_evals_runs__run_id__get(
    *,
    run_id: str,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetEvaluationRunApiV1EvalsRunsRunIdGetResponse: ...
```

### `client.agent_lab_evaluations.improve_evaluation_in_lab_api_v1_evals_runs__run_id__attempts__attempt_id__lab_post`

`POST /api/v1/evals/runs/{run_id}/attempts/{attempt_id}/lab`, operation reference `/paths/~1api~1v1~1evals~1runs~1{run_id}~1attempts~1{attempt_id}~1lab/post`

```python
def improve_evaluation_in_lab_api_v1_evals_runs__run_id__attempts__attempt_id__lab_post(
    *,
    run_id: str,
    attempt_id: str,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ImproveEvaluationInLabApiV1EvalsRunsRunIdAttemptsAttemptIdLabPostResponse: ...
```

### `client.evaluations.cancel_evaluation_run_api_v1_evals_runs__run_id__cancel_post`

`POST /api/v1/evals/runs/{run_id}/cancel`, operation reference `/paths/~1api~1v1~1evals~1runs~1{run_id}~1cancel/post`

```python
def cancel_evaluation_run_api_v1_evals_runs__run_id__cancel_post(
    *,
    run_id: str,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> CancelEvaluationRunApiV1EvalsRunsRunIdCancelPostResponse: ...
```

### `client.evaluations.rerun_evaluation_candidate_attempt_api_v1_evals_runs__run_id__candidate_attempts__attempt_id__rerun_post`

`POST /api/v1/evals/runs/{run_id}/candidate-attempts/{attempt_id}/rerun`, operation reference `/paths/~1api~1v1~1evals~1runs~1{run_id}~1candidate-attempts~1{attempt_id}~1rerun/post`, request body as `body=` only (`application/json`)

```python
def rerun_evaluation_candidate_attempt_api_v1_evals_runs__run_id__candidate_attempts__attempt_id__rerun_post(
    *,
    run_id: str,
    attempt_id: str,
    Idempotency_Key: str,
    body: models.EvaluationRerunRequest | UNSET = UNSET,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> RerunEvaluationCandidateAttemptApiV1EvalsRunsRunIdCandidateAttemptsAttemptIdRerunPostResponse: ...
```

### `client.evaluations.adopt_evaluation_configuration_api_v1_evals_runs__run_id__configurations__candidate_position__adopt_post`

`POST /api/v1/evals/runs/{run_id}/configurations/{candidate_position}/adopt`, operation reference `/paths/~1api~1v1~1evals~1runs~1{run_id}~1configurations~1{candidate_position}~1adopt/post`, request body as `body=` only (`application/json`)

```python
def adopt_evaluation_configuration_api_v1_evals_runs__run_id__configurations__candidate_position__adopt_post(
    *,
    run_id: str,
    candidate_position: int,
    body: models.EvaluationConfigurationAdoptionRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> AdoptEvaluationConfigurationApiV1EvalsRunsRunIdConfigurationsCandidatePositionAdoptPostResponse: ...
```

### `client.evaluations.apply_evaluation_configuration_api_v1_evals_runs__run_id__configurations__candidate_position__apply_post`

`POST /api/v1/evals/runs/{run_id}/configurations/{candidate_position}/apply`, operation reference `/paths/~1api~1v1~1evals~1runs~1{run_id}~1configurations~1{candidate_position}~1apply/post`, request body as `body=` only (`application/json`)

```python
def apply_evaluation_configuration_api_v1_evals_runs__run_id__configurations__candidate_position__apply_post(
    *,
    run_id: str,
    candidate_position: int,
    body: models.EvaluationConfigurationApplyRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ApplyEvaluationConfigurationApiV1EvalsRunsRunIdConfigurationsCandidatePositionApplyPostResponse: ...
```

### `client.evaluations.validate_evaluation_configuration_api_v1_evals_runs__run_id__configurations__candidate_position__validate_post`

`POST /api/v1/evals/runs/{run_id}/configurations/{candidate_position}/validate`, operation reference `/paths/~1api~1v1~1evals~1runs~1{run_id}~1configurations~1{candidate_position}~1validate/post`, request body as `body=` only (`application/json`)

```python
def validate_evaluation_configuration_api_v1_evals_runs__run_id__configurations__candidate_position__validate_post(
    *,
    run_id: str,
    candidate_position: int,
    Idempotency_Key: str,
    body: models.EvaluationConfigurationValidationRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ValidateEvaluationConfigurationApiV1EvalsRunsRunIdConfigurationsCandidatePositionValidatePostResponse: ...
```

### `client.evaluations.review_judge_attempt_api_v1_evals_runs__run_id__judge_attempts__attempt_id__review_put`

`PUT /api/v1/evals/runs/{run_id}/judge-attempts/{attempt_id}/review`, operation reference `/paths/~1api~1v1~1evals~1runs~1{run_id}~1judge-attempts~1{attempt_id}~1review/put`, request body as `body=` only (`application/json`)

```python
def review_judge_attempt_api_v1_evals_runs__run_id__judge_attempts__attempt_id__review_put(
    *,
    run_id: str,
    attempt_id: str,
    body: models.JudgeReviewInput,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ReviewJudgeAttemptApiV1EvalsRunsRunIdJudgeAttemptsAttemptIdReviewPutResponse: ...
```

### `client.evaluations.rerun_evaluation_judge_attempt_api_v1_evals_runs__run_id__judge_attempts__judge_attempt_id__rerun_post`

`POST /api/v1/evals/runs/{run_id}/judge-attempts/{judge_attempt_id}/rerun`, operation reference `/paths/~1api~1v1~1evals~1runs~1{run_id}~1judge-attempts~1{judge_attempt_id}~1rerun/post`

```python
def rerun_evaluation_judge_attempt_api_v1_evals_runs__run_id__judge_attempts__judge_attempt_id__rerun_post(
    *,
    run_id: str,
    judge_attempt_id: str,
    Idempotency_Key: str,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> RerunEvaluationJudgeAttemptApiV1EvalsRunsRunIdJudgeAttemptsJudgeAttemptIdRerunPostResponse: ...
```

### `client.evaluations.show_judge_calibration_api_v1_evals_runs__run_id__judge_calibration_get`

`GET /api/v1/evals/runs/{run_id}/judge-calibration`, operation reference `/paths/~1api~1v1~1evals~1runs~1{run_id}~1judge-calibration/get`

```python
def show_judge_calibration_api_v1_evals_runs__run_id__judge_calibration_get(
    *,
    run_id: str,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ShowJudgeCalibrationApiV1EvalsRunsRunIdJudgeCalibrationGetResponse: ...
```

### `client.evaluations.save_judge_holdout_api_v1_evals_runs__run_id__judge_holdout_post`

`POST /api/v1/evals/runs/{run_id}/judge-holdout`, operation reference `/paths/~1api~1v1~1evals~1runs~1{run_id}~1judge-holdout/post`

```python
def save_judge_holdout_api_v1_evals_runs__run_id__judge_holdout_post(
    *,
    run_id: str,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> SaveJudgeHoldoutApiV1EvalsRunsRunIdJudgeHoldoutPostResponse: ...
```

### `client.evaluations.list_judge_reviews_api_v1_evals_runs__run_id__judge_reviews_get`

`GET /api/v1/evals/runs/{run_id}/judge-reviews`, operation reference `/paths/~1api~1v1~1evals~1runs~1{run_id}~1judge-reviews/get`

```python
def list_judge_reviews_api_v1_evals_runs__run_id__judge_reviews_get(
    *,
    run_id: str,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ListJudgeReviewsApiV1EvalsRunsRunIdJudgeReviewsGetResponse: ...
```

### `client.evaluations.rerun_evaluation_question_api_v1_evals_runs__run_id__questions__question_id__rerun_post`

`POST /api/v1/evals/runs/{run_id}/questions/{question_id}/rerun`, operation reference `/paths/~1api~1v1~1evals~1runs~1{run_id}~1questions~1{question_id}~1rerun/post`, request body as `body=` only (`application/json`)

```python
def rerun_evaluation_question_api_v1_evals_runs__run_id__questions__question_id__rerun_post(
    *,
    run_id: str,
    question_id: str,
    Idempotency_Key: str,
    body: models.EvaluationRerunRequest | UNSET = UNSET,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> RerunEvaluationQuestionApiV1EvalsRunsRunIdQuestionsQuestionIdRerunPostResponse: ...
```

### `client.evaluations.rejudge_evaluation_attempts_api_v1_evals_runs__run_id__rejudge_post`

`POST /api/v1/evals/runs/{run_id}/rejudge`, operation reference `/paths/~1api~1v1~1evals~1runs~1{run_id}~1rejudge/post`, request body as `body=` only (`application/json`)

```python
def rejudge_evaluation_attempts_api_v1_evals_runs__run_id__rejudge_post(
    *,
    run_id: str,
    Idempotency_Key: str,
    body: models.EvaluationRejudgeRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> RejudgeEvaluationAttemptsApiV1EvalsRunsRunIdRejudgePostResponse: ...
```

### `client.evaluations.preflight_evaluation_rejudge_api_v1_evals_runs__run_id__rejudge_preflight_post`

`POST /api/v1/evals/runs/{run_id}/rejudge/preflight`, operation reference `/paths/~1api~1v1~1evals~1runs~1{run_id}~1rejudge~1preflight/post`, request body as `body=` only (`application/json`)

```python
def preflight_evaluation_rejudge_api_v1_evals_runs__run_id__rejudge_preflight_post(
    *,
    run_id: str,
    body: models.EvaluationRejudgeRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> PreflightEvaluationRejudgeApiV1EvalsRunsRunIdRejudgePreflightPostResponse: ...
```

### `client.evaluations.get_evaluation_run_report_api_v1_evals_runs__run_id__report_get`

`GET /api/v1/evals/runs/{run_id}/report`, operation reference `/paths/~1api~1v1~1evals~1runs~1{run_id}~1report/get`

```python
def get_evaluation_run_report_api_v1_evals_runs__run_id__report_get(
    *,
    run_id: str,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetEvaluationRunReportApiV1EvalsRunsRunIdReportGetResponse: ...
```

### `client.evaluations.rerun_failed_evaluation_attempts_api_v1_evals_runs__run_id__rerun_failed_post`

`POST /api/v1/evals/runs/{run_id}/rerun-failed`, operation reference `/paths/~1api~1v1~1evals~1runs~1{run_id}~1rerun-failed/post`, request body as `body=` only (`application/json`)

```python
def rerun_failed_evaluation_attempts_api_v1_evals_runs__run_id__rerun_failed_post(
    *,
    run_id: str,
    Idempotency_Key: str,
    body: models.EvaluationRerunFailedRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> RerunFailedEvaluationAttemptsApiV1EvalsRunsRunIdRerunFailedPostResponse: ...
```

### `client.evaluations.preflight_evaluation_rerun_failed_api_v1_evals_runs__run_id__rerun_failed_preflight_post`

`POST /api/v1/evals/runs/{run_id}/rerun-failed/preflight`, operation reference `/paths/~1api~1v1~1evals~1runs~1{run_id}~1rerun-failed~1preflight/post`, request body as `body=` only (`application/json`)

```python
def preflight_evaluation_rerun_failed_api_v1_evals_runs__run_id__rerun_failed_preflight_post(
    *,
    run_id: str,
    body: models.EvaluationRerunFailedRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> PreflightEvaluationRerunFailedApiV1EvalsRunsRunIdRerunFailedPreflightPostResponse: ...
```

### `client.evaluations.create_review_set_api_v1_evals_runs__run_id__review_set_post`

`POST /api/v1/evals/runs/{run_id}/review-set`, operation reference `/paths/~1api~1v1~1evals~1runs~1{run_id}~1review-set/post`, request body as `body=` only (`application/json`)

```python
def create_review_set_api_v1_evals_runs__run_id__review_set_post(
    *,
    run_id: str,
    body: models.ReviewSetRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> CreateReviewSetApiV1EvalsRunsRunIdReviewSetPostResponse: ...
```

### `client.evaluations.chat_with_agent_for_eval_api_v1_evals__agent_id__chat_post`

`POST /api/v1/evals/{agent_id}/chat`, operation reference `/paths/~1api~1v1~1evals~1{agent_id}~1chat/post`, request body as `body=` only (`application/json`)

```python
def chat_with_agent_for_eval_api_v1_evals__agent_id__chat_post(
    *,
    agent_id: str,
    body: models.BaseAgentRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ChatWithAgentForEvalApiV1EvalsAgentIdChatPostResponse: ...
```

### `client.meta.get_product_features_api_v1_features_get`

`GET /api/v1/features`, operation reference `/paths/~1api~1v1~1features/get`

```python
def get_product_features_api_v1_features_get(
    *,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetProductFeaturesApiV1FeaturesGetResponse: ...
```

### `client.files.upload_file_api_v1_files_post`

`POST /api/v1/files`, operation reference `/paths/~1api~1v1~1files/post`, request body as `body=` only (`multipart/form-data`)

```python
def upload_file_api_v1_files_post(
    *,
    body: MultipartBody[str | bool | int | float | JSONValue | None],
    media_type: Literal['multipart/form-data'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> UploadFileApiV1FilesPostResponse: ...
```

### `client.guardrails.list_guardrails_api_v1_guardrails_get`

`GET /api/v1/guardrails`, operation reference `/paths/~1api~1v1~1guardrails/get`

```python
def list_guardrails_api_v1_guardrails_get(
    *,
    include_unavailable: bool = False,
    limit: int = 200,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ListGuardrailsApiV1GuardrailsGetResponse: ...
```

### `client.guardrails.post_guardrail_api_v1_guardrails_post`

`POST /api/v1/guardrails`, operation reference `/paths/~1api~1v1~1guardrails/post`, request body as `body=` only (`application/json`)

```python
def post_guardrail_api_v1_guardrails_post(
    *,
    body: models.GuardrailCreateRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> PostGuardrailApiV1GuardrailsPostResponse: ...
```

### `client.resource_drafts.create_guardrail_from_draft_api_v1_guardrails_from_draft_post`

`POST /api/v1/guardrails/from-draft`, operation reference `/paths/~1api~1v1~1guardrails~1from-draft/post`, request body as `body=` only (`application/json`)

```python
def create_guardrail_from_draft_api_v1_guardrails_from_draft_post(
    *,
    body: models.ResourceFromDraftRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> CreateGuardrailFromDraftApiV1GuardrailsFromDraftPostResponse: ...
```

### `client.guardrails.get_guardrail_models_api_v1_guardrails_models_get`

`GET /api/v1/guardrails/models`, operation reference `/paths/~1api~1v1~1guardrails~1models/get`

```python
def get_guardrail_models_api_v1_guardrails_models_get(
    *,
    limit: int = 500,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetGuardrailModelsApiV1GuardrailsModelsGetResponse: ...
```

### `client.guardrails.remove_guardrail_api_v1_guardrails__guardrail_id__delete`

`DELETE /api/v1/guardrails/{guardrail_id}`, operation reference `/paths/~1api~1v1~1guardrails~1{guardrail_id}/delete`

```python
def remove_guardrail_api_v1_guardrails__guardrail_id__delete(
    *,
    guardrail_id: str,
    options: RequestOptions | None = None,
) -> RemoveGuardrailApiV1GuardrailsGuardrailIdDeleteResponse: ...
```

### `client.guardrails.get_guardrail_api_v1_guardrails__guardrail_id__get`

`GET /api/v1/guardrails/{guardrail_id}`, operation reference `/paths/~1api~1v1~1guardrails~1{guardrail_id}/get`

```python
def get_guardrail_api_v1_guardrails__guardrail_id__get(
    *,
    guardrail_id: str,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetGuardrailApiV1GuardrailsGuardrailIdGetResponse: ...
```

### `client.guardrails.update_guardrail_api_v1_guardrails__guardrail_id__patch`

`PATCH /api/v1/guardrails/{guardrail_id}`, operation reference `/paths/~1api~1v1~1guardrails~1{guardrail_id}/patch`, request body as `body=` only (`application/json`)

```python
def update_guardrail_api_v1_guardrails__guardrail_id__patch(
    *,
    guardrail_id: str,
    body: models.GuardrailUpdateRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> UpdateGuardrailApiV1GuardrailsGuardrailIdPatchResponse: ...
```

### `client.icons.list_icons_api_v1_icons_get`

`GET /api/v1/icons`, operation reference `/paths/~1api~1v1~1icons/get`

```python
def list_icons_api_v1_icons_get(
    *,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ListIconsApiV1IconsGetResponse: ...
```

### `client.icons.upload_icon_api_v1_icons_post`

`POST /api/v1/icons`, operation reference `/paths/~1api~1v1~1icons/post`, request body as `body=` only (`multipart/form-data`)

```python
def upload_icon_api_v1_icons_post(
    *,
    body: MultipartBody[str | JSONValue],
    media_type: Literal['multipart/form-data'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> UploadIconApiV1IconsPostResponse: ...
```

### `client.icons.delete_icon_api_v1_icons__asset_id__delete`

`DELETE /api/v1/icons/{asset_id}`, operation reference `/paths/~1api~1v1~1icons~1{asset_id}/delete`

```python
def delete_icon_api_v1_icons__asset_id__delete(
    *,
    asset_id: UUID,
    options: RequestOptions | None = None,
) -> DeleteIconApiV1IconsAssetIdDeleteResponse: ...
```

### `client.icons.rename_icon_api_v1_icons__asset_id__patch`

`PATCH /api/v1/icons/{asset_id}`, operation reference `/paths/~1api~1v1~1icons~1{asset_id}/patch`, request body as `body=` only (`application/json`)

```python
def rename_icon_api_v1_icons__asset_id__patch(
    *,
    asset_id: UUID,
    body: models.IconRename,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> RenameIconApiV1IconsAssetIdPatchResponse: ...
```

### `client.icons.get_icon_image_api_v1_icons__asset_id__image_get`

`GET /api/v1/icons/{asset_id}/image`, operation reference `/paths/~1api~1v1~1icons~1{asset_id}~1image/get`

```python
def get_icon_image_api_v1_icons__asset_id__image_get(
    *,
    asset_id: UUID,
    response_media_type: Literal['image/png'] | None = None,
    options: RequestOptions | None = None,
) -> GetIconImageApiV1IconsAssetIdImageGetResponse: ...
```

### `client.integration_actions.dismiss_action_api_v1_integration_actions__request_id__dismiss_post`

`POST /api/v1/integration-actions/{request_id}/dismiss`, operation reference `/paths/~1api~1v1~1integration-actions~1{request_id}~1dismiss/post`, request body as `body=` only (`application/json`)

```python
def dismiss_action_api_v1_integration_actions__request_id__dismiss_post(
    *,
    request_id: str,
    body: models.EmptyBody | UNSET = UNSET,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> DismissActionApiV1IntegrationActionsRequestIdDismissPostResponse: ...
```

### `client.integrations.retry_card_action_api_v1_integration_actions__request_id__entries__entry_id__actions_retry_post`

`POST /api/v1/integration-actions/{request_id}/entries/{entry_id}/actions/retry`, operation reference `/paths/~1api~1v1~1integration-actions~1{request_id}~1entries~1{entry_id}~1actions~1retry/post`, request body as `body=` only (`application/json`)

```python
def retry_card_action_api_v1_integration_actions__request_id__entries__entry_id__actions_retry_post(
    *,
    request_id: str,
    entry_id: str,
    body: models.EmptyAction,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> RetryCardActionApiV1IntegrationActionsRequestIdEntriesEntryIdActionsRetryPostResponse: ...
```

### `client.integrations.complete_action_api_v1_integration_actions__request_id__entries__entry_id__complete_post`

`POST /api/v1/integration-actions/{request_id}/entries/{entry_id}/complete`, operation reference `/paths/~1api~1v1~1integration-actions~1{request_id}~1entries~1{entry_id}~1complete/post`, request body as `body=` only (`application/json`)

```python
def complete_action_api_v1_integration_actions__request_id__entries__entry_id__complete_post(
    *,
    request_id: str,
    entry_id: str,
    body: models.EmptyAction,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> CompleteActionApiV1IntegrationActionsRequestIdEntriesEntryIdCompletePostResponse: ...
```

### `client.integrations.stop_action_api_v1_integration_actions__request_id__stop_post`

`POST /api/v1/integration-actions/{request_id}/stop`, operation reference `/paths/~1api~1v1~1integration-actions~1{request_id}~1stop/post`, request body as `body=` only (`application/json`)

```python
def stop_action_api_v1_integration_actions__request_id__stop_post(
    *,
    request_id: str,
    body: models.EmptyAction,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> StopActionApiV1IntegrationActionsRequestIdStopPostResponse: ...
```

### `client.integrations.list_integrations_api_v1_integrations_get`

`GET /api/v1/integrations`, operation reference `/paths/~1api~1v1~1integrations/get`

```python
def list_integrations_api_v1_integrations_get(
    *,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ListIntegrationsApiV1IntegrationsGetResponse: ...
```

### `client.integrations.create_custom_api_integration_api_v1_integrations_post`

`POST /api/v1/integrations`, operation reference `/paths/~1api~1v1~1integrations/post`, request body as `body=` only (`application/json`)

```python
def create_custom_api_integration_api_v1_integrations_post(
    *,
    body: models.CustomApiIntegrationCreateRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> CreateCustomApiIntegrationApiV1IntegrationsPostResponse: ...
```

### `client.integrations.delete_integration_api_v1_integrations__integration_id__delete`

`DELETE /api/v1/integrations/{integration_id}`, operation reference `/paths/~1api~1v1~1integrations~1{integration_id}/delete`

```python
def delete_integration_api_v1_integrations__integration_id__delete(
    *,
    integration_id: str,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> DeleteIntegrationApiV1IntegrationsIntegrationIdDeleteResponse: ...
```

### `client.integrations.get_integration_api_v1_integrations__integration_id__get`

`GET /api/v1/integrations/{integration_id}`, operation reference `/paths/~1api~1v1~1integrations~1{integration_id}/get`

```python
def get_integration_api_v1_integrations__integration_id__get(
    *,
    integration_id: str,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetIntegrationApiV1IntegrationsIntegrationIdGetResponse: ...
```

### `client.integrations.update_custom_api_integration_api_v1_integrations__integration_id__patch`

`PATCH /api/v1/integrations/{integration_id}`, operation reference `/paths/~1api~1v1~1integrations~1{integration_id}/patch`, request body as `body=` only (`application/json`)

```python
def update_custom_api_integration_api_v1_integrations__integration_id__patch(
    *,
    integration_id: str,
    body: models.CustomApiIntegrationUpdateRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> UpdateCustomApiIntegrationApiV1IntegrationsIntegrationIdPatchResponse: ...
```

### `client.integrations.save_integration_api_v1_integrations__integration_id__put`

`PUT /api/v1/integrations/{integration_id}`, operation reference `/paths/~1api~1v1~1integrations~1{integration_id}/put`

```python
def save_integration_api_v1_integrations__integration_id__put(
    *,
    integration_id: str,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> SaveIntegrationApiV1IntegrationsIntegrationIdPutResponse: ...
```

### `client.integrations.install_integration_api_v1_integrations__integration_id__install_post`

`POST /api/v1/integrations/{integration_id}/install`, operation reference `/paths/~1api~1v1~1integrations~1{integration_id}~1install/post`

```python
def install_integration_api_v1_integrations__integration_id__install_post(
    *,
    integration_id: str,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> InstallIntegrationApiV1IntegrationsIntegrationIdInstallPostResponse: ...
```

### `client.integrations.replace_custom_api_operations_api_v1_integrations__integration_id__operations_put`

`PUT /api/v1/integrations/{integration_id}/operations`, operation reference `/paths/~1api~1v1~1integrations~1{integration_id}~1operations/put`, request body as `body=` only (`application/json`)

```python
def replace_custom_api_operations_api_v1_integrations__integration_id__operations_put(
    *,
    integration_id: str,
    body: models.CustomApiOperationsReplaceRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ReplaceCustomApiOperationsApiV1IntegrationsIntegrationIdOperationsPutResponse: ...
```

### `client.integrations.test_integration_api_v1_integrations__integration_id__test_post`

`POST /api/v1/integrations/{integration_id}/test`, operation reference `/paths/~1api~1v1~1integrations~1{integration_id}~1test/post`

```python
def test_integration_api_v1_integrations__integration_id__test_post(
    *,
    integration_id: str,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> TestIntegrationApiV1IntegrationsIntegrationIdTestPostResponse: ...
```

### `client.knowledge_bases.list_knowledge_bases_api_v1_knowledge_bases_get`

`GET /api/v1/knowledge-bases`, operation reference `/paths/~1api~1v1~1knowledge-bases/get`

```python
def list_knowledge_bases_api_v1_knowledge_bases_get(
    *,
    include_unavailable: bool = False,
    management_view: bool = False,
    name: str | None | UNSET = UNSET,
    search: str | None | UNSET = UNSET,
    limit: int = 100,
    offset: int = 0,
    cursor: str | None | UNSET = UNSET,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ListKnowledgeBasesApiV1KnowledgeBasesGetResponse: ...
```

### `client.knowledge_bases.create_kb_from_files_api_v1_knowledge_bases_post`

`POST /api/v1/knowledge-bases`, operation reference `/paths/~1api~1v1~1knowledge-bases/post`, request body as `body=` only (`multipart/form-data`)

```python
def create_kb_from_files_api_v1_knowledge_bases_post(
    *,
    body: MultipartBody[str | int | float | bool | models.Visibility | JSONValue | None],
    media_type: Literal['multipart/form-data'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> CreateKbFromFilesApiV1KnowledgeBasesPostResponse: ...
```

### `client.knowledge_bases.get_knowledge_base_deletion_api_v1_knowledge_bases_deletions__deletion_id__get`

`GET /api/v1/knowledge-bases/deletions/{deletion_id}`, operation reference `/paths/~1api~1v1~1knowledge-bases~1deletions~1{deletion_id}/get`

```python
def get_knowledge_base_deletion_api_v1_knowledge_bases_deletions__deletion_id__get(
    *,
    deletion_id: UUID,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetKnowledgeBaseDeletionApiV1KnowledgeBasesDeletionsDeletionIdGetResponse: ...
```

### `client.resource_drafts.create_knowledge_base_from_draft_api_v1_knowledge_bases_from_draft_post`

`POST /api/v1/knowledge-bases/from-draft`, operation reference `/paths/~1api~1v1~1knowledge-bases~1from-draft/post`, request body as `body=` only (`application/json`)

```python
def create_knowledge_base_from_draft_api_v1_knowledge_bases_from_draft_post(
    *,
    body: models.ResourceFromDraftRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> CreateKnowledgeBaseFromDraftApiV1KnowledgeBasesFromDraftPostResponse: ...
```

### `client.knowledge_bases.create_kb_from_url_api_v1_knowledge_bases_from_url_post`

`POST /api/v1/knowledge-bases/from-url`, operation reference `/paths/~1api~1v1~1knowledge-bases~1from-url/post`, request body as `body=` only (`application/x-www-form-urlencoded`)

```python
def create_kb_from_url_api_v1_knowledge_bases_from_url_post(
    *,
    body: models.BodyCreateKbFromUrlApiV1KnowledgeBasesFromUrlPost,
    media_type: Literal['application/x-www-form-urlencoded'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> CreateKbFromUrlApiV1KnowledgeBasesFromUrlPostResponse: ...
```

### `client.knowledge_bases.get_multiple_kb_metadata_schema_api_v1_knowledge_bases_metadata_schema_post`

`POST /api/v1/knowledge-bases/metadata-schema`, operation reference `/paths/~1api~1v1~1knowledge-bases~1metadata-schema/post`, request body as `body=` only (`application/json`)

```python
def get_multiple_kb_metadata_schema_api_v1_knowledge_bases_metadata_schema_post(
    *,
    body: models.MultiKnowledgeBaseMetadataRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetMultipleKbMetadataSchemaApiV1KnowledgeBasesMetadataSchemaPostResponse: ...
```

### `client.knowledge_bases.preview_knowledge_base_api_v1_knowledge_bases_preview_post`

`POST /api/v1/knowledge-bases/preview`, operation reference `/paths/~1api~1v1~1knowledge-bases~1preview/post`, request body as `body=` only (`multipart/form-data`)

```python
def preview_knowledge_base_api_v1_knowledge_bases_preview_post(
    *,
    body: MultipartBody[int | str | bool | float | JSONValue | None],
    media_type: Literal['multipart/form-data'] | None = None,
    response_media_type: Literal['application/json', 'text/event-stream'] | None = None,
    options: RequestOptions | None = None,
) -> PreviewKnowledgeBaseApiV1KnowledgeBasesPreviewPostResponse: ...
```

`resources/knowledge_bases/_sync.py` also declares overloads of the method, which narrow its body or its result by the media types a call chooses.

### `client.knowledge_bases.search_multiple_knowledge_bases_api_v1_knowledge_bases_search_post`

`POST /api/v1/knowledge-bases/search`, operation reference `/paths/~1api~1v1~1knowledge-bases~1search/post`, request body as `body=` only (`application/json`)

```python
def search_multiple_knowledge_bases_api_v1_knowledge_bases_search_post(
    *,
    body: models.MultiKBSearchRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> SearchMultipleKnowledgeBasesApiV1KnowledgeBasesSearchPostResponse: ...
```

### `client.knowledge_bases.list_knowledge_base_templates_api_v1_knowledge_bases_templates_get`

`GET /api/v1/knowledge-bases/templates`, operation reference `/paths/~1api~1v1~1knowledge-bases~1templates/get`

```python
def list_knowledge_base_templates_api_v1_knowledge_bases_templates_get(
    *,
    limit: int = 100,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ListKnowledgeBaseTemplatesApiV1KnowledgeBasesTemplatesGetResponse: ...
```

### `client.knowledge_bases.preview_website_knowledge_base_api_v1_knowledge_bases_website_preview_post`

`POST /api/v1/knowledge-bases/website-preview`, operation reference `/paths/~1api~1v1~1knowledge-bases~1website-preview/post`, request body as `body=` only (`application/x-www-form-urlencoded`)

```python
def preview_website_knowledge_base_api_v1_knowledge_bases_website_preview_post(
    *,
    body: models.BodyPreviewWebsiteKnowledgeBaseApiV1KnowledgeBasesWebsitePreviewPost,
    media_type: Literal['application/x-www-form-urlencoded'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> PreviewWebsiteKnowledgeBaseApiV1KnowledgeBasesWebsitePreviewPostResponse: ...
```

### `client.knowledge_bases.delete_knowledge_base_api_v1_knowledge_bases__knowledge_base_id__delete`

`DELETE /api/v1/knowledge-bases/{knowledge_base_id}`, operation reference `/paths/~1api~1v1~1knowledge-bases~1{knowledge_base_id}/delete`

```python
def delete_knowledge_base_api_v1_knowledge_bases__knowledge_base_id__delete(
    *,
    knowledge_base_id: UUID,
    options: RequestOptions | None = None,
) -> DeleteKnowledgeBaseApiV1KnowledgeBasesKnowledgeBaseIdDeleteResponse: ...
```

### `client.knowledge_bases.get_knowledge_base_api_v1_knowledge_bases__knowledge_base_id__get`

`GET /api/v1/knowledge-bases/{knowledge_base_id}`, operation reference `/paths/~1api~1v1~1knowledge-bases~1{knowledge_base_id}/get`

```python
def get_knowledge_base_api_v1_knowledge_bases__knowledge_base_id__get(
    *,
    knowledge_base_id: UUID,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetKnowledgeBaseApiV1KnowledgeBasesKnowledgeBaseIdGetResponse: ...
```

### `client.knowledge_bases.update_knowledge_base_api_v1_knowledge_bases__knowledge_base_id__patch`

`PATCH /api/v1/knowledge-bases/{knowledge_base_id}`, operation reference `/paths/~1api~1v1~1knowledge-bases~1{knowledge_base_id}/patch`, request body as `body=` only (`application/json`)

```python
def update_knowledge_base_api_v1_knowledge_bases__knowledge_base_id__patch(
    *,
    knowledge_base_id: UUID,
    body: models.UpdateKnowledgeBaseRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> UpdateKnowledgeBaseApiV1KnowledgeBasesKnowledgeBaseIdPatchResponse: ...
```

### `client.knowledge_bases.get_chunk_details_api_v1_knowledge_bases__knowledge_base_id__chunks__chunk_id__get`

`GET /api/v1/knowledge-bases/{knowledge_base_id}/chunks/{chunk_id}`, operation reference `/paths/~1api~1v1~1knowledge-bases~1{knowledge_base_id}~1chunks~1{chunk_id}/get`

```python
def get_chunk_details_api_v1_knowledge_bases__knowledge_base_id__chunks__chunk_id__get(
    *,
    knowledge_base_id: UUID,
    chunk_id: str,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetChunkDetailsApiV1KnowledgeBasesKnowledgeBaseIdChunksChunkIdGetResponse: ...
```

### `client.knowledge_bases.browse_kb_content_api_v1_knowledge_bases__knowledge_base_id__content_get`

`GET /api/v1/knowledge-bases/{knowledge_base_id}/content`, operation reference `/paths/~1api~1v1~1knowledge-bases~1{knowledge_base_id}~1content/get`

```python
def browse_kb_content_api_v1_knowledge_bases__knowledge_base_id__content_get(
    *,
    knowledge_base_id: UUID,
    page: int = 1,
    page_size: int = 20,
    source_file: str | None | UNSET = UNSET,
    cursor: str | None | UNSET = UNSET,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> BrowseKbContentApiV1KnowledgeBasesKnowledgeBaseIdContentGetResponse: ...
```

### `client.knowledge_bases.list_kb_documents_api_v1_knowledge_bases__knowledge_base_id__documents_get`

`GET /api/v1/knowledge-bases/{knowledge_base_id}/documents`, operation reference `/paths/~1api~1v1~1knowledge-bases~1{knowledge_base_id}~1documents/get`

```python
def list_kb_documents_api_v1_knowledge_bases__knowledge_base_id__documents_get(
    *,
    knowledge_base_id: UUID,
    limit: int = 100,
    cursor: str | None | UNSET = UNSET,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ListKbDocumentsApiV1KnowledgeBasesKnowledgeBaseIdDocumentsGetResponse: ...
```

### `client.knowledge_bases.upload_kb_documents_api_v1_knowledge_bases__knowledge_base_id__documents_post`

`POST /api/v1/knowledge-bases/{knowledge_base_id}/documents`, operation reference `/paths/~1api~1v1~1knowledge-bases~1{knowledge_base_id}~1documents/post`, request body as `body=` only (`multipart/form-data`)

```python
def upload_kb_documents_api_v1_knowledge_bases__knowledge_base_id__documents_post(
    *,
    knowledge_base_id: UUID,
    body: MultipartBody[str | JSONValue | None],
    media_type: Literal['multipart/form-data'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> UploadKbDocumentsApiV1KnowledgeBasesKnowledgeBaseIdDocumentsPostResponse: ...
```

### `client.knowledge_bases.list_kb_files_api_v1_knowledge_bases__knowledge_base_id__files_get`

`GET /api/v1/knowledge-bases/{knowledge_base_id}/files`, operation reference `/paths/~1api~1v1~1knowledge-bases~1{knowledge_base_id}~1files/get`

```python
def list_kb_files_api_v1_knowledge_bases__knowledge_base_id__files_get(
    *,
    knowledge_base_id: UUID,
    limit: int = 100,
    after: str | None | UNSET = UNSET,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ListKbFilesApiV1KnowledgeBasesKnowledgeBaseIdFilesGetResponse: ...
```

### `client.knowledge_bases.get_kb_metadata_schema_api_v1_knowledge_bases__knowledge_base_id__metadata_schema_get`

`GET /api/v1/knowledge-bases/{knowledge_base_id}/metadata-schema`, operation reference `/paths/~1api~1v1~1knowledge-bases~1{knowledge_base_id}~1metadata-schema/get`

```python
def get_kb_metadata_schema_api_v1_knowledge_bases__knowledge_base_id__metadata_schema_get(
    *,
    knowledge_base_id: UUID,
    sample_size: int = 100,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetKbMetadataSchemaApiV1KnowledgeBasesKnowledgeBaseIdMetadataSchemaGetResponse: ...
```

### `client.knowledge_bases.refresh_knowledge_base_api_v1_knowledge_bases__knowledge_base_id__refresh_post`

`POST /api/v1/knowledge-bases/{knowledge_base_id}/refresh`, operation reference `/paths/~1api~1v1~1knowledge-bases~1{knowledge_base_id}~1refresh/post`

```python
def refresh_knowledge_base_api_v1_knowledge_bases__knowledge_base_id__refresh_post(
    *,
    knowledge_base_id: UUID,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> RefreshKnowledgeBaseApiV1KnowledgeBasesKnowledgeBaseIdRefreshPostResponse: ...
```

### `client.knowledge_bases.reindex_knowledge_base_api_v1_knowledge_bases__knowledge_base_id__reindex_post`

`POST /api/v1/knowledge-bases/{knowledge_base_id}/reindex`, operation reference `/paths/~1api~1v1~1knowledge-bases~1{knowledge_base_id}~1reindex/post`

```python
def reindex_knowledge_base_api_v1_knowledge_bases__knowledge_base_id__reindex_post(
    *,
    knowledge_base_id: UUID,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ReindexKnowledgeBaseApiV1KnowledgeBasesKnowledgeBaseIdReindexPostResponse: ...
```

### `client.knowledge_bases.search_knowledge_base_api_v1_knowledge_bases__knowledge_base_id__search_post`

`POST /api/v1/knowledge-bases/{knowledge_base_id}/search`, operation reference `/paths/~1api~1v1~1knowledge-bases~1{knowledge_base_id}~1search/post`, request body as `body=` only (`application/json`)

```python
def search_knowledge_base_api_v1_knowledge_bases__knowledge_base_id__search_post(
    *,
    knowledge_base_id: UUID,
    body: models.KBSearchRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> SearchKnowledgeBaseApiV1KnowledgeBasesKnowledgeBaseIdSearchPostResponse: ...
```

### `client.knowledge_bases.list_knowledge_base_sources_api_v1_knowledge_bases__knowledge_base_id__sources_get`

`GET /api/v1/knowledge-bases/{knowledge_base_id}/sources`, operation reference `/paths/~1api~1v1~1knowledge-bases~1{knowledge_base_id}~1sources/get`

```python
def list_knowledge_base_sources_api_v1_knowledge_bases__knowledge_base_id__sources_get(
    *,
    knowledge_base_id: UUID,
    limit: int = 100,
    after: str | None | UNSET = UNSET,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ListKnowledgeBaseSourcesApiV1KnowledgeBasesKnowledgeBaseIdSourcesGetResponse: ...
```

### `client.knowledge_bases.retry_failed_sources_api_v1_knowledge_bases__knowledge_base_id__sources_retry_post`

`POST /api/v1/knowledge-bases/{knowledge_base_id}/sources/retry`, operation reference `/paths/~1api~1v1~1knowledge-bases~1{knowledge_base_id}~1sources~1retry/post`, request body as `body=` only (`application/json`)

```python
def retry_failed_sources_api_v1_knowledge_bases__knowledge_base_id__sources_retry_post(
    *,
    knowledge_base_id: UUID,
    body: models.SourceRetryRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> RetryFailedSourcesApiV1KnowledgeBasesKnowledgeBaseIdSourcesRetryPostResponse: ...
```

### `client.knowledge_bases.remove_retained_source_api_v1_knowledge_bases__knowledge_base_id__sources__document_id__delete`

`DELETE /api/v1/knowledge-bases/{knowledge_base_id}/sources/{document_id}`, operation reference `/paths/~1api~1v1~1knowledge-bases~1{knowledge_base_id}~1sources~1{document_id}/delete`

```python
def remove_retained_source_api_v1_knowledge_bases__knowledge_base_id__sources__document_id__delete(
    *,
    knowledge_base_id: UUID,
    document_id: str,
    generation: UUID,
    options: RequestOptions | None = None,
) -> RemoveRetainedSourceApiV1KnowledgeBasesKnowledgeBaseIdSourcesDocumentIdDeleteResponse: ...
```

### `client.llm.autocomplete_prompt_api_v1_llm_autocomplete_post`

`POST /api/v1/llm/autocomplete`, operation reference `/paths/~1api~1v1~1llm~1autocomplete/post`, request body as `body=` only (`application/json`)

```python
def autocomplete_prompt_api_v1_llm_autocomplete_post(
    *,
    body: models.AutocompleteRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> AutocompletePromptApiV1LlmAutocompletePostResponse: ...
```

### `client.llm.llm_chat_api_v1_llm_chat_post`

`POST /api/v1/llm/chat`, operation reference `/paths/~1api~1v1~1llm~1chat/post`, request body as `body=` only (`application/json`)

```python
def llm_chat_api_v1_llm_chat_post(
    *,
    body: models.LLMChatRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json', 'text/event-stream'] | None = None,
    options: RequestOptions | None = None,
) -> LlmChatApiV1LlmChatPostResponse: ...
```

`resources/llm/_sync.py` also declares overloads of the method, which narrow its body or its result by the media types a call chooses.

### `client.llm.get_llm_configurations_api_v1_llm_config_get`

`GET /api/v1/llm/config`, operation reference `/paths/~1api~1v1~1llm~1config/get`

```python
def get_llm_configurations_api_v1_llm_config_get(
    *,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetLlmConfigurationsApiV1LlmConfigGetResponse: ...
```

### `client.llm.save_llm_configuration_api_v1_llm_config_post`

`POST /api/v1/llm/config`, operation reference `/paths/~1api~1v1~1llm~1config/post`, request body as `body=` only (`application/json`)

```python
def save_llm_configuration_api_v1_llm_config_post(
    *,
    body: models.SaveLLMConfigRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> SaveLlmConfigurationApiV1LlmConfigPostResponse: ...
```

### `client.llm.set_llm_model_availability_api_v1_llm_config_availability_put`

`PUT /api/v1/llm/config/availability`, operation reference `/paths/~1api~1v1~1llm~1config~1availability/put`, request body as `body=` only (`application/json`)

```python
def set_llm_model_availability_api_v1_llm_config_availability_put(
    *,
    body: models.LLMModelAvailabilityRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> SetLlmModelAvailabilityApiV1LlmConfigAvailabilityPutResponse: ...
```

### `client.llm.set_llm_council_default_api_v1_llm_config_council_default_put`

`PUT /api/v1/llm/config/council-default`, operation reference `/paths/~1api~1v1~1llm~1config~1council-default/put`, request body as `body=` only (`application/json`)

```python
def set_llm_council_default_api_v1_llm_config_council_default_put(
    *,
    body: models.LLMCouncilDefaultRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> SetLlmCouncilDefaultApiV1LlmConfigCouncilDefaultPutResponse: ...
```

### `client.llm.set_decision_default_api_v1_llm_config_decision_default_put`

`PUT /api/v1/llm/config/decision-default`, operation reference `/paths/~1api~1v1~1llm~1config~1decision-default/put`, request body as `body=` only (`application/json`)

```python
def set_decision_default_api_v1_llm_config_decision_default_put(
    *,
    body: models.DecisionDefaultRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> SetDecisionDefaultApiV1LlmConfigDecisionDefaultPutResponse: ...
```

### `client.llm.set_llm_default_model_api_v1_llm_config_default_model_put`

`PUT /api/v1/llm/config/default-model`, operation reference `/paths/~1api~1v1~1llm~1config~1default-model/put`, request body as `body=` only (`application/json`)

```python
def set_llm_default_model_api_v1_llm_config_default_model_put(
    *,
    body: models.LLMDefaultModelRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> SetLlmDefaultModelApiV1LlmConfigDefaultModelPutResponse: ...
```

### `client.llm.set_llm_embedding_model_availability_api_v1_llm_config_embedding_availability_put`

`PUT /api/v1/llm/config/embedding-availability`, operation reference `/paths/~1api~1v1~1llm~1config~1embedding-availability/put`, request body as `body=` only (`application/json`)

```python
def set_llm_embedding_model_availability_api_v1_llm_config_embedding_availability_put(
    *,
    body: models.LLMEmbeddingModelAvailabilityRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> SetLlmEmbeddingModelAvailabilityApiV1LlmConfigEmbeddingAvailabilityPutResponse: ...
```

### `client.llm.set_llm_helper_models_api_v1_llm_config_helper_models_put`

`PUT /api/v1/llm/config/helper-models`, operation reference `/paths/~1api~1v1~1llm~1config~1helper-models/put`, request body as `body=` only (`application/json`)

```python
def set_llm_helper_models_api_v1_llm_config_helper_models_put(
    *,
    body: models.LLMHelperModelsRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> SetLlmHelperModelsApiV1LlmConfigHelperModelsPutResponse: ...
```

### `client.llm.set_llm_image_generation_default_api_v1_llm_config_image_generation_default_put`

`PUT /api/v1/llm/config/image-generation-default`, operation reference `/paths/~1api~1v1~1llm~1config~1image-generation-default/put`, request body as `body=` only (`application/json`)

```python
def set_llm_image_generation_default_api_v1_llm_config_image_generation_default_put(
    *,
    body: models.LLMImageGenerationDefaultRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> SetLlmImageGenerationDefaultApiV1LlmConfigImageGenerationDefaultPutResponse: ...
```

### `client.llm.set_llm_key_mode_api_v1_llm_config_mode_put`

`PUT /api/v1/llm/config/mode`, operation reference `/paths/~1api~1v1~1llm~1config~1mode/put`, request body as `body=` only (`application/json`)

```python
def set_llm_key_mode_api_v1_llm_config_mode_put(
    *,
    body: models.LLMKeyModeRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> SetLlmKeyModeApiV1LlmConfigModePutResponse: ...
```

### `client.llm.get_llm_model_options_api_v1_llm_config_model_options_get`

`GET /api/v1/llm/config/model-options`, operation reference `/paths/~1api~1v1~1llm~1config~1model-options/get`

```python
def get_llm_model_options_api_v1_llm_config_model_options_get(
    *,
    refresh: bool = False,
    category: models.ApiV1LlmConfigModelOptionsGetQueryCategoryParameter1 | None | UNSET = UNSET,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetLlmModelOptionsApiV1LlmConfigModelOptionsGetResponse: ...
```

### `client.llm.discover_llm_model_options_api_v1_llm_config_model_options_discover_post`

`POST /api/v1/llm/config/model-options/discover`, operation reference `/paths/~1api~1v1~1llm~1config~1model-options~1discover/post`, request body as `body=` only (`application/json`)

```python
def discover_llm_model_options_api_v1_llm_config_model_options_discover_post(
    *,
    body: models.SaveLLMConfigRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> DiscoverLlmModelOptionsApiV1LlmConfigModelOptionsDiscoverPostResponse: ...
```

### `client.llm.get_pdf_vision_settings_api_v1_llm_config_pdf_vision_get`

`GET /api/v1/llm/config/pdf-vision`, operation reference `/paths/~1api~1v1~1llm~1config~1pdf-vision/get`

```python
def get_pdf_vision_settings_api_v1_llm_config_pdf_vision_get(
    *,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetPdfVisionSettingsApiV1LlmConfigPdfVisionGetResponse: ...
```

### `client.llm.set_pdf_vision_settings_api_v1_llm_config_pdf_vision_put`

`PUT /api/v1/llm/config/pdf-vision`, operation reference `/paths/~1api~1v1~1llm~1config~1pdf-vision/put`, request body as `body=` only (`application/json`)

```python
def set_pdf_vision_settings_api_v1_llm_config_pdf_vision_put(
    *,
    body: models.PdfVisionSelection,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> SetPdfVisionSettingsApiV1LlmConfigPdfVisionPutResponse: ...
```

### `client.llm.test_api_key_api_v1_llm_config_test_key_post`

`POST /api/v1/llm/config/test-key`, operation reference `/paths/~1api~1v1~1llm~1config~1test-key/post`, request body as `body=` only (`application/json`)

```python
def test_api_key_api_v1_llm_config_test_key_post(
    *,
    body: models.TestAPIKeyRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> TestApiKeyApiV1LlmConfigTestKeyPostResponse: ...
```

### `client.llm.delete_llm_configuration_api_v1_llm_config__config_uuid__delete`

`DELETE /api/v1/llm/config/{config_uuid}`, operation reference `/paths/~1api~1v1~1llm~1config~1{config_uuid}/delete`

```python
def delete_llm_configuration_api_v1_llm_config__config_uuid__delete(
    *,
    config_uuid: str,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> DeleteLlmConfigurationApiV1LlmConfigConfigUuidDeleteResponse: ...
```

### `client.decisions.evaluate_decisions_api_v1_llm_decisions_post`

`POST /api/v1/llm/decisions`, operation reference `/paths/~1api~1v1~1llm~1decisions/post`, request body as `body=` only (`application/json`)

```python
def evaluate_decisions_api_v1_llm_decisions_post(
    *,
    body: models.DecisionSubmission,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> EvaluateDecisionsApiV1LlmDecisionsPostResponse: ...
```

### `client.decisions.get_decision_request_api_v1_llm_decisions_requests__request_id__get`

`GET /api/v1/llm/decisions/requests/{request_id}`, operation reference `/paths/~1api~1v1~1llm~1decisions~1requests~1{request_id}/get`

```python
def get_decision_request_api_v1_llm_decisions_requests__request_id__get(
    *,
    request_id: UUID,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetDecisionRequestApiV1LlmDecisionsRequestsRequestIdGetResponse: ...
```

### `client.decisions.stop_decision_request_api_v1_llm_decisions_requests__request_id__cancel_post`

`POST /api/v1/llm/decisions/requests/{request_id}/cancel`, operation reference `/paths/~1api~1v1~1llm~1decisions~1requests~1{request_id}~1cancel/post`

```python
def stop_decision_request_api_v1_llm_decisions_requests__request_id__cancel_post(
    *,
    request_id: UUID,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> StopDecisionRequestApiV1LlmDecisionsRequestsRequestIdCancelPostResponse: ...
```

### `client.decisions.get_decisions_api_v1_llm_decisions__job_id__get`

`GET /api/v1/llm/decisions/{job_id}`, operation reference `/paths/~1api~1v1~1llm~1decisions~1{job_id}/get`

```python
def get_decisions_api_v1_llm_decisions__job_id__get(
    *,
    job_id: UUID,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetDecisionsApiV1LlmDecisionsJobIdGetResponse: ...
```

### `client.decisions.cancel_decisions_api_v1_llm_decisions__job_id__cancel_post`

`POST /api/v1/llm/decisions/{job_id}/cancel`, operation reference `/paths/~1api~1v1~1llm~1decisions~1{job_id}~1cancel/post`

```python
def cancel_decisions_api_v1_llm_decisions__job_id__cancel_post(
    *,
    job_id: UUID,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> CancelDecisionsApiV1LlmDecisionsJobIdCancelPostResponse: ...
```

### `client.decisions.retry_decision_items_api_v1_llm_decisions__job_id__retry_post`

`POST /api/v1/llm/decisions/{job_id}/retry`, operation reference `/paths/~1api~1v1~1llm~1decisions~1{job_id}~1retry/post`, request body as `body=` only (`application/json`)

```python
def retry_decision_items_api_v1_llm_decisions__job_id__retry_post(
    *,
    job_id: UUID,
    body: models.DecisionRetry,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> RetryDecisionItemsApiV1LlmDecisionsJobIdRetryPostResponse: ...
```

### `client.llm.follow_up_suggestions_api_v1_llm_follow_up_suggestions_post`

`POST /api/v1/llm/follow-up-suggestions`, operation reference `/paths/~1api~1v1~1llm~1follow-up-suggestions/post`, request body as `body=` only (`application/json`)

```python
def follow_up_suggestions_api_v1_llm_follow_up_suggestions_post(
    *,
    body: models.FollowUpSuggestionsRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> FollowUpSuggestionsApiV1LlmFollowUpSuggestionsPostResponse: ...
```

### `client.llm.get_model_access_settings_api_v1_llm_model_access_get`

`GET /api/v1/llm/model-access`, operation reference `/paths/~1api~1v1~1llm~1model-access/get`

```python
def get_model_access_settings_api_v1_llm_model_access_get(
    *,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetModelAccessSettingsApiV1LlmModelAccessGetResponse: ...
```

### `client.llm.llm_recommend_api_v1_llm_recommend_post`

`POST /api/v1/llm/recommend`, operation reference `/paths/~1api~1v1~1llm~1recommend/post`, request body as `body=` only (`application/json`)

```python
def llm_recommend_api_v1_llm_recommend_post(
    *,
    body: models.LLMRecommendRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> LlmRecommendApiV1LlmRecommendPostResponse: ...
```

### `client.mcp_connections.list_mcp_connections_api_v1_mcp_connections_get`

`GET /api/v1/mcp-connections`, operation reference `/paths/~1api~1v1~1mcp-connections/get`

```python
def list_mcp_connections_api_v1_mcp_connections_get(
    *,
    limit: int = 200,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ListMcpConnectionsApiV1McpConnectionsGetResponse: ...
```

### `client.mcp_servers.list_mcp_servers_api_v1_mcp_servers_get`

`GET /api/v1/mcp-servers`, operation reference `/paths/~1api~1v1~1mcp-servers/get`

```python
def list_mcp_servers_api_v1_mcp_servers_get(
    *,
    include_unavailable: bool = False,
    name: str | None | UNSET = UNSET,
    limit: int = 200,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ListMcpServersApiV1McpServersGetResponse: ...
```

### `client.mcp_servers.create_mcp_server_api_v1_mcp_servers_post`

`POST /api/v1/mcp-servers`, operation reference `/paths/~1api~1v1~1mcp-servers/post`, request body as `body=` only (`application/json`)

```python
def create_mcp_server_api_v1_mcp_servers_post(
    *,
    body: models.McpServerCreateRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> CreateMcpServerApiV1McpServersPostResponse: ...
```

### `client.mcp_servers.list_mcp_catalog_api_v1_mcp_servers_catalog_get`

`GET /api/v1/mcp-servers/catalog`, operation reference `/paths/~1api~1v1~1mcp-servers~1catalog/get`

```python
def list_mcp_catalog_api_v1_mcp_servers_catalog_get(
    *,
    limit: int = 200,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ListMcpCatalogApiV1McpServersCatalogGetResponse: ...
```

### `client.mcp_servers.install_mcp_catalog_entry_api_v1_mcp_servers_catalog__catalog_id__install_post`

`POST /api/v1/mcp-servers/catalog/{catalog_id}/install`, operation reference `/paths/~1api~1v1~1mcp-servers~1catalog~1{catalog_id}~1install/post`

```python
def install_mcp_catalog_entry_api_v1_mcp_servers_catalog__catalog_id__install_post(
    *,
    catalog_id: str,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> InstallMcpCatalogEntryApiV1McpServersCatalogCatalogIdInstallPostResponse: ...
```

### `client.mcp_servers.probe_mcp_server_api_v1_mcp_servers_probe_post`

`POST /api/v1/mcp-servers/probe`, operation reference `/paths/~1api~1v1~1mcp-servers~1probe/post`, request body as `body=` only (`application/json`)

```python
def probe_mcp_server_api_v1_mcp_servers_probe_post(
    *,
    body: models.McpProbeRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ProbeMcpServerApiV1McpServersProbePostResponse: ...
```

### `client.mcp_servers.delete_mcp_server_api_v1_mcp_servers__mcp_server_id__delete`

`DELETE /api/v1/mcp-servers/{mcp_server_id}`, operation reference `/paths/~1api~1v1~1mcp-servers~1{mcp_server_id}/delete`

```python
def delete_mcp_server_api_v1_mcp_servers__mcp_server_id__delete(
    *,
    mcp_server_id: UUID,
    options: RequestOptions | None = None,
) -> DeleteMcpServerApiV1McpServersMcpServerIdDeleteResponse: ...
```

### `client.mcp_servers.get_mcp_server_api_v1_mcp_servers__mcp_server_id__get`

`GET /api/v1/mcp-servers/{mcp_server_id}`, operation reference `/paths/~1api~1v1~1mcp-servers~1{mcp_server_id}/get`

```python
def get_mcp_server_api_v1_mcp_servers__mcp_server_id__get(
    *,
    mcp_server_id: UUID,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetMcpServerApiV1McpServersMcpServerIdGetResponse: ...
```

### `client.mcp_servers.update_mcp_server_api_v1_mcp_servers__mcp_server_id__patch`

`PATCH /api/v1/mcp-servers/{mcp_server_id}`, operation reference `/paths/~1api~1v1~1mcp-servers~1{mcp_server_id}/patch`, request body as `body=` only (`application/json`)

```python
def update_mcp_server_api_v1_mcp_servers__mcp_server_id__patch(
    *,
    mcp_server_id: UUID,
    body: models.McpServerUpdateRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> UpdateMcpServerApiV1McpServersMcpServerIdPatchResponse: ...
```

### `client.mcp_servers.list_mcp_credentials_api_v1_mcp_servers__mcp_server_id__credentials_get`

`GET /api/v1/mcp-servers/{mcp_server_id}/credentials`, operation reference `/paths/~1api~1v1~1mcp-servers~1{mcp_server_id}~1credentials/get`

```python
def list_mcp_credentials_api_v1_mcp_servers__mcp_server_id__credentials_get(
    *,
    mcp_server_id: UUID,
    limit: int = 500,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ListMcpCredentialsApiV1McpServersMcpServerIdCredentialsGetResponse: ...
```

### `client.mcp_servers.upsert_mcp_credential_api_v1_mcp_servers__mcp_server_id__credentials_post`

`POST /api/v1/mcp-servers/{mcp_server_id}/credentials`, operation reference `/paths/~1api~1v1~1mcp-servers~1{mcp_server_id}~1credentials/post`, request body as `body=` only (`application/json`)

```python
def upsert_mcp_credential_api_v1_mcp_servers__mcp_server_id__credentials_post(
    *,
    mcp_server_id: UUID,
    body: models.McpCredentialUpsertRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> UpsertMcpCredentialApiV1McpServersMcpServerIdCredentialsPostResponse: ...
```

### `client.mcp_servers.list_self_mcp_credentials_api_v1_mcp_servers__mcp_server_id__credentials_self_get`

`GET /api/v1/mcp-servers/{mcp_server_id}/credentials/self`, operation reference `/paths/~1api~1v1~1mcp-servers~1{mcp_server_id}~1credentials~1self/get`

```python
def list_self_mcp_credentials_api_v1_mcp_servers__mcp_server_id__credentials_self_get(
    *,
    mcp_server_id: UUID,
    limit: int = 10,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ListSelfMcpCredentialsApiV1McpServersMcpServerIdCredentialsSelfGetResponse: ...
```

### `client.mcp_servers.delete_mcp_credential_api_v1_mcp_servers__mcp_server_id__credentials__credential_id__delete`

`DELETE /api/v1/mcp-servers/{mcp_server_id}/credentials/{credential_id}`, operation reference `/paths/~1api~1v1~1mcp-servers~1{mcp_server_id}~1credentials~1{credential_id}/delete`

```python
def delete_mcp_credential_api_v1_mcp_servers__mcp_server_id__credentials__credential_id__delete(
    *,
    mcp_server_id: UUID,
    credential_id: UUID,
    options: RequestOptions | None = None,
) -> DeleteMcpCredentialApiV1McpServersMcpServerIdCredentialsCredentialIdDeleteResponse: ...
```

### `client.mcp_servers.import_mcp_tool_api_v1_mcp_servers__mcp_server_id__import_tools_post`

`POST /api/v1/mcp-servers/{mcp_server_id}/import-tools`, operation reference `/paths/~1api~1v1~1mcp-servers~1{mcp_server_id}~1import-tools/post`, request body as `body=` only (`application/json`)

```python
def import_mcp_tool_api_v1_mcp_servers__mcp_server_id__import_tools_post(
    *,
    mcp_server_id: UUID,
    body: models.McpToolImportRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ImportMcpToolApiV1McpServersMcpServerIdImportToolsPostResponse: ...
```

### `client.mcp_servers.start_mcp_oauth_flow_api_v1_mcp_servers__mcp_server_id__oauth_flows_post`

`POST /api/v1/mcp-servers/{mcp_server_id}/oauth-flows`, operation reference `/paths/~1api~1v1~1mcp-servers~1{mcp_server_id}~1oauth-flows/post`, request body as `body=` only (`application/json`)

```python
def start_mcp_oauth_flow_api_v1_mcp_servers__mcp_server_id__oauth_flows_post(
    *,
    mcp_server_id: UUID,
    body: models.McpOauthFlowStart,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> StartMcpOauthFlowApiV1McpServersMcpServerIdOauthFlowsPostResponse: ...
```

### `client.mcp_servers.get_mcp_oauth_flow_api_v1_mcp_servers__mcp_server_id__oauth_flows__flow_id__get`

`GET /api/v1/mcp-servers/{mcp_server_id}/oauth-flows/{flow_id}`, operation reference `/paths/~1api~1v1~1mcp-servers~1{mcp_server_id}~1oauth-flows~1{flow_id}/get`

```python
def get_mcp_oauth_flow_api_v1_mcp_servers__mcp_server_id__oauth_flows__flow_id__get(
    *,
    mcp_server_id: UUID,
    flow_id: str,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetMcpOauthFlowApiV1McpServersMcpServerIdOauthFlowsFlowIdGetResponse: ...
```

### `client.mcp_servers.complete_mcp_oauth_flow_api_v1_mcp_servers__mcp_server_id__oauth_flows__flow_id__complete_post`

`POST /api/v1/mcp-servers/{mcp_server_id}/oauth-flows/{flow_id}/complete`, operation reference `/paths/~1api~1v1~1mcp-servers~1{mcp_server_id}~1oauth-flows~1{flow_id}~1complete/post`, request body as `body=` only (`application/json`)

```python
def complete_mcp_oauth_flow_api_v1_mcp_servers__mcp_server_id__oauth_flows__flow_id__complete_post(
    *,
    mcp_server_id: UUID,
    flow_id: str,
    body: models.McpOauthFlowCompletion,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> CompleteMcpOauthFlowApiV1McpServersMcpServerIdOauthFlowsFlowIdCompletePostResponse: ...
```

### `client.mcp_servers.test_mcp_server_api_v1_mcp_servers__mcp_server_id__test_post`

`POST /api/v1/mcp-servers/{mcp_server_id}/test`, operation reference `/paths/~1api~1v1~1mcp-servers~1{mcp_server_id}~1test/post`

```python
def test_mcp_server_api_v1_mcp_servers__mcp_server_id__test_post(
    *,
    mcp_server_id: UUID,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> TestMcpServerApiV1McpServersMcpServerIdTestPostResponse: ...
```

### `client.mcp_servers.list_reviews_api_v1_mcp_servers__server_id__catalog_reviews_get`

`GET /api/v1/mcp-servers/{server_id}/catalog-reviews`, operation reference `/paths/~1api~1v1~1mcp-servers~1{server_id}~1catalog-reviews/get`

```python
def list_reviews_api_v1_mcp_servers__server_id__catalog_reviews_get(
    *,
    server_id: UUID,
    limit: int = 500,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ListReviewsApiV1McpServersServerIdCatalogReviewsGetResponse: ...
```

### `client.mcp_servers.approve_review_api_v1_mcp_servers__server_id__catalog_reviews__tool_id__approve_post`

`POST /api/v1/mcp-servers/{server_id}/catalog-reviews/{tool_id}/approve`, operation reference `/paths/~1api~1v1~1mcp-servers~1{server_id}~1catalog-reviews~1{tool_id}~1approve/post`, request body as `body=` only (`application/json`)

```python
def approve_review_api_v1_mcp_servers__server_id__catalog_reviews__tool_id__approve_post(
    *,
    server_id: UUID,
    tool_id: UUID,
    body: models.CatalogApproval,
    media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ApproveReviewApiV1McpServersServerIdCatalogReviewsToolIdApprovePostResponse: ...
```

### `client.integration_actions.update_mcp_directory_settings_api_v1_mcp_servers__server_id__directory_patch`

`PATCH /api/v1/mcp-servers/{server_id}/directory`, operation reference `/paths/~1api~1v1~1mcp-servers~1{server_id}~1directory/patch`, request body as `body=` only (`application/json`)

```python
def update_mcp_directory_settings_api_v1_mcp_servers__server_id__directory_patch(
    *,
    server_id: UUID,
    body: models.McpDirectorySettings,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> UpdateMcpDirectorySettingsApiV1McpServersServerIdDirectoryPatchResponse: ...
```

### `client.mcp_oauth.complete_direct_mcp_oauth_callback_api_v1_mcp_oauth_callback_get`

`GET /api/v1/mcp/oauth/callback`, operation reference `/paths/~1api~1v1~1mcp~1oauth~1callback/get`

```python
def complete_direct_mcp_oauth_callback_api_v1_mcp_oauth_callback_get(
    *,
    state: str,
    code: str | None | UNSET = UNSET,
    error: str | None | UNSET = UNSET,
    iss: str | None | UNSET = UNSET,
    response_media_type: Literal['text/html'] | None = None,
    options: RequestOptions | None = None,
) -> CompleteDirectMcpOauthCallbackApiV1McpOauthCallbackGetResponse: ...
```

### `client.mcp_oauth.mcp_oauth_client_metadata_api_v1_mcp_oauth_client_metadata_get`

`GET /api/v1/mcp/oauth/client-metadata`, operation reference `/paths/~1api~1v1~1mcp~1oauth~1client-metadata/get`

```python
def mcp_oauth_client_metadata_api_v1_mcp_oauth_client_metadata_get(
    *,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> McpOauthClientMetadataApiV1McpOauthClientMetadataGetResponse: ...
```

### `client.memory.list_memories_api_v1_memories_get`

`GET /api/v1/memories`, operation reference `/paths/~1api~1v1~1memories/get`

```python
def list_memories_api_v1_memories_get(
    *,
    scope: models.ApiV1MemoriesGetQueryScopeParameter | UNSET = UNSET,
    agent_id: str | None | UNSET = UNSET,
    kind: models.ApiV1MemoriesGetQueryKindParameter1 | None | UNSET = UNSET,
    limit: int = 50,
    offset: int = 0,
    after: str | None | UNSET = UNSET,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ListMemoriesApiV1MemoriesGetResponse: ...
```

### `client.memory.create_memory_endpoint_api_v1_memories_post`

`POST /api/v1/memories`, operation reference `/paths/~1api~1v1~1memories/post`, request body as `body=` only (`application/json`)

```python
def create_memory_endpoint_api_v1_memories_post(
    *,
    body: models.MemoryCreateRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> CreateMemoryEndpointApiV1MemoriesPostResponse: ...
```

### `client.memory.delete_memory_endpoint_api_v1_memories__memory_id__delete`

`DELETE /api/v1/memories/{memory_id}`, operation reference `/paths/~1api~1v1~1memories~1{memory_id}/delete`

```python
def delete_memory_endpoint_api_v1_memories__memory_id__delete(
    *,
    memory_id: UUID,
    options: RequestOptions | None = None,
) -> DeleteMemoryEndpointApiV1MemoriesMemoryIdDeleteResponse: ...
```

### `client.memory.get_memory_endpoint_api_v1_memories__memory_id__get`

`GET /api/v1/memories/{memory_id}`, operation reference `/paths/~1api~1v1~1memories~1{memory_id}/get`

```python
def get_memory_endpoint_api_v1_memories__memory_id__get(
    *,
    memory_id: UUID,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetMemoryEndpointApiV1MemoriesMemoryIdGetResponse: ...
```

### `client.memory.update_memory_endpoint_api_v1_memories__memory_id__patch`

`PATCH /api/v1/memories/{memory_id}`, operation reference `/paths/~1api~1v1~1memories~1{memory_id}/patch`, request body as `body=` only (`application/json`)

```python
def update_memory_endpoint_api_v1_memories__memory_id__patch(
    *,
    memory_id: UUID,
    body: models.MemoryUpdateRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> UpdateMemoryEndpointApiV1MemoriesMemoryIdPatchResponse: ...
```

### `client.mention_types.list_mention_type_catalog_api_v1_mention_types_get`

`GET /api/v1/mention-types`, operation reference `/paths/~1api~1v1~1mention-types/get`

```python
def list_mention_type_catalog_api_v1_mention_types_get(
    *,
    include_unavailable: bool = False,
    name: str | None | UNSET = UNSET,
    limit: int = 200,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ListMentionTypeCatalogApiV1MentionTypesGetResponse: ...
```

### `client.mention_types.create_mention_type_api_v1_mention_types_post`

`POST /api/v1/mention-types`, operation reference `/paths/~1api~1v1~1mention-types/post`, request body as `body=` only (`application/json`)

```python
def create_mention_type_api_v1_mention_types_post(
    *,
    body: models.MentionTypeCreateRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> CreateMentionTypeApiV1MentionTypesPostResponse: ...
```

### `client.mention_types.list_mention_data_objects_api_v1_mention_types_data_objects_get`

`GET /api/v1/mention-types/data-objects`, operation reference `/paths/~1api~1v1~1mention-types~1data-objects/get`

```python
def list_mention_data_objects_api_v1_mention_types_data_objects_get(
    *,
    limit: int = 1000,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ListMentionDataObjectsApiV1MentionTypesDataObjectsGetResponse: ...
```

### `client.mention_types.preview_mention_data_object_api_v1_mention_types_data_objects_preview_post`

`POST /api/v1/mention-types/data-objects/preview`, operation reference `/paths/~1api~1v1~1mention-types~1data-objects~1preview/post`, request body as `body=` only (`application/json`)

```python
def preview_mention_data_object_api_v1_mention_types_data_objects_preview_post(
    *,
    body: models.MentionDataObjectPreviewRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> PreviewMentionDataObjectApiV1MentionTypesDataObjectsPreviewPostResponse: ...
```

### `client.mention_types.get_mention_type_editor_options_api_v1_mention_types_editor_options_get`

`GET /api/v1/mention-types/editor-options`, operation reference `/paths/~1api~1v1~1mention-types~1editor-options/get`

```python
def get_mention_type_editor_options_api_v1_mention_types_editor_options_get(
    *,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetMentionTypeEditorOptionsApiV1MentionTypesEditorOptionsGetResponse: ...
```

### `client.mention_types.list_mention_type_providers_api_v1_mention_types_providers_get`

`GET /api/v1/mention-types/providers`, operation reference `/paths/~1api~1v1~1mention-types~1providers/get`

```python
def list_mention_type_providers_api_v1_mention_types_providers_get(
    *,
    limit: int = 100,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ListMentionTypeProvidersApiV1MentionTypesProvidersGetResponse: ...
```

### `client.mention_types.delete_mention_type_api_v1_mention_types__mention_type_id__delete`

`DELETE /api/v1/mention-types/{mention_type_id}`, operation reference `/paths/~1api~1v1~1mention-types~1{mention_type_id}/delete`

```python
def delete_mention_type_api_v1_mention_types__mention_type_id__delete(
    *,
    mention_type_id: str,
    options: RequestOptions | None = None,
) -> DeleteMentionTypeApiV1MentionTypesMentionTypeIdDeleteResponse: ...
```

### `client.mention_types.get_mention_type_detail_api_v1_mention_types__mention_type_id__get`

`GET /api/v1/mention-types/{mention_type_id}`, operation reference `/paths/~1api~1v1~1mention-types~1{mention_type_id}/get`

```python
def get_mention_type_detail_api_v1_mention_types__mention_type_id__get(
    *,
    mention_type_id: str,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetMentionTypeDetailApiV1MentionTypesMentionTypeIdGetResponse: ...
```

### `client.mention_types.update_mention_type_api_v1_mention_types__mention_type_id__patch`

`PATCH /api/v1/mention-types/{mention_type_id}`, operation reference `/paths/~1api~1v1~1mention-types~1{mention_type_id}/patch`, request body as `body=` only (`application/json`)

```python
def update_mention_type_api_v1_mention_types__mention_type_id__patch(
    *,
    mention_type_id: str,
    body: models.MentionTypeUpdateRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> UpdateMentionTypeApiV1MentionTypesMentionTypeIdPatchResponse: ...
```

### `client.mention_types.search_mention_type_options_api_v1_mention_types__mention_type_id__search_get`

`GET /api/v1/mention-types/{mention_type_id}/search`, operation reference `/paths/~1api~1v1~1mention-types~1{mention_type_id}~1search/get`

```python
def search_mention_type_options_api_v1_mention_types__mention_type_id__search_get(
    *,
    mention_type_id: str,
    q: str = '',
    limit: int = 10,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> SearchMentionTypeOptionsApiV1MentionTypesMentionTypeIdSearchGetResponse: ...
```

### `client.mention_types.mention_hover_api_v1_mentions_hover_post`

`POST /api/v1/mentions/hover`, operation reference `/paths/~1api~1v1~1mentions~1hover/post`, request body as `body=` only (`application/json`)

```python
def mention_hover_api_v1_mentions_hover_post(
    *,
    body: models.MentionResolveRef,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> MentionHoverApiV1MentionsHoverPostResponse: ...
```

### `client.mention_types.resolve_mentions_api_v1_mentions_resolve_post`

`POST /api/v1/mentions/resolve`, operation reference `/paths/~1api~1v1~1mentions~1resolve/post`, request body as `body=` only (`application/json`)

```python
def resolve_mentions_api_v1_mentions_resolve_post(
    *,
    body: models.MentionResolveRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ResolveMentionsApiV1MentionsResolvePostResponse: ...
```

### `client.meta.list_available_models_api_v1_models_get`

`GET /api/v1/models`, operation reference `/paths/~1api~1v1~1models/get`

```python
def list_available_models_api_v1_models_get(
    *,
    scope: models.ApiV1ModelsGetQueryScopeParameter | UNSET = UNSET,
    limit: int = 500,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ListAvailableModelsApiV1ModelsGetResponse: ...
```

### `client.prompt_blocks.list_prompt_blocks_api_v1_prompt_blocks_get`

`GET /api/v1/prompt-blocks`, operation reference `/paths/~1api~1v1~1prompt-blocks/get`

```python
def list_prompt_blocks_api_v1_prompt_blocks_get(
    *,
    limit: int = 200,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ListPromptBlocksApiV1PromptBlocksGetResponse: ...
```

### `client.prompt_blocks.create_prompt_block_api_v1_prompt_blocks_post`

`POST /api/v1/prompt-blocks`, operation reference `/paths/~1api~1v1~1prompt-blocks/post`, request body as `body=` only (`application/json`)

```python
def create_prompt_block_api_v1_prompt_blocks_post(
    *,
    body: models.PromptBlockCreateRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> CreatePromptBlockApiV1PromptBlocksPostResponse: ...
```

### `client.prompt_blocks.delete_prompt_block_api_v1_prompt_blocks__prompt_block_id__delete`

`DELETE /api/v1/prompt-blocks/{prompt_block_id}`, operation reference `/paths/~1api~1v1~1prompt-blocks~1{prompt_block_id}/delete`

```python
def delete_prompt_block_api_v1_prompt_blocks__prompt_block_id__delete(
    *,
    prompt_block_id: str,
    expected_revision: int,
    owner_agent_id: str | None | UNSET = UNSET,
    options: RequestOptions | None = None,
) -> DeletePromptBlockApiV1PromptBlocksPromptBlockIdDeleteResponse: ...
```

### `client.prompt_blocks.get_prompt_block_api_v1_prompt_blocks__prompt_block_id__get`

`GET /api/v1/prompt-blocks/{prompt_block_id}`, operation reference `/paths/~1api~1v1~1prompt-blocks~1{prompt_block_id}/get`

```python
def get_prompt_block_api_v1_prompt_blocks__prompt_block_id__get(
    *,
    prompt_block_id: str,
    owner_agent_id: str | None | UNSET = UNSET,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetPromptBlockApiV1PromptBlocksPromptBlockIdGetResponse: ...
```

### `client.prompt_blocks.update_prompt_block_api_v1_prompt_blocks__prompt_block_id__patch`

`PATCH /api/v1/prompt-blocks/{prompt_block_id}`, operation reference `/paths/~1api~1v1~1prompt-blocks~1{prompt_block_id}/patch`, request body as `body=` only (`application/json`)

```python
def update_prompt_block_api_v1_prompt_blocks__prompt_block_id__patch(
    *,
    prompt_block_id: str,
    body: models.PromptBlockUpdateRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> UpdatePromptBlockApiV1PromptBlocksPromptBlockIdPatchResponse: ...
```

### `client.prompt_blocks.export_prompt_block_api_v1_prompt_blocks__prompt_block_id__export_get`

`GET /api/v1/prompt-blocks/{prompt_block_id}/export`, operation reference `/paths/~1api~1v1~1prompt-blocks~1{prompt_block_id}~1export/get`

```python
def export_prompt_block_api_v1_prompt_blocks__prompt_block_id__export_get(
    *,
    prompt_block_id: str,
    owner_agent_id: str | None | UNSET = UNSET,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ExportPromptBlockApiV1PromptBlocksPromptBlockIdExportGetResponse: ...
```

### `client.prompt_blocks.get_prompt_block_impact_api_v1_prompt_blocks__prompt_block_id__impact_get`

`GET /api/v1/prompt-blocks/{prompt_block_id}/impact`, operation reference `/paths/~1api~1v1~1prompt-blocks~1{prompt_block_id}~1impact/get`

```python
def get_prompt_block_impact_api_v1_prompt_blocks__prompt_block_id__impact_get(
    *,
    prompt_block_id: str,
    owner_agent_id: str | None | UNSET = UNSET,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetPromptBlockImpactApiV1PromptBlocksPromptBlockIdImpactGetResponse: ...
```

### `client.prompt_blocks.invalidate_prompt_block_api_v1_prompt_blocks__prompt_block_id__invalidate_cache_post`

`POST /api/v1/prompt-blocks/{prompt_block_id}/invalidate-cache`, operation reference `/paths/~1api~1v1~1prompt-blocks~1{prompt_block_id}~1invalidate-cache/post`

```python
def invalidate_prompt_block_api_v1_prompt_blocks__prompt_block_id__invalidate_cache_post(
    *,
    prompt_block_id: str,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> InvalidatePromptBlockApiV1PromptBlocksPromptBlockIdInvalidateCachePostResponse: ...
```

### `client.prompt_blocks.preview_prompt_block_api_v1_prompt_blocks__prompt_block_id__preview_post`

`POST /api/v1/prompt-blocks/{prompt_block_id}/preview`, operation reference `/paths/~1api~1v1~1prompt-blocks~1{prompt_block_id}~1preview/post`, request body as `body=` only (`application/json`)

```python
def preview_prompt_block_api_v1_prompt_blocks__prompt_block_id__preview_post(
    *,
    prompt_block_id: str,
    body: models.PromptBlockPreviewRequest | UNSET = UNSET,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> PreviewPromptBlockApiV1PromptBlocksPromptBlockIdPreviewPostResponse: ...
```

### `client.prompt_blocks.revert_prompt_block_override_api_v1_prompt_blocks__prompt_block_id__revert_post`

`POST /api/v1/prompt-blocks/{prompt_block_id}/revert`, operation reference `/paths/~1api~1v1~1prompt-blocks~1{prompt_block_id}~1revert/post`

```python
def revert_prompt_block_override_api_v1_prompt_blocks__prompt_block_id__revert_post(
    *,
    prompt_block_id: str,
    expected_revision: int,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> RevertPromptBlockOverrideApiV1PromptBlocksPromptBlockIdRevertPostResponse: ...
```

### `client.prompt_blocks.list_prompt_versions_api_v1_prompt_blocks__prompt_block_id__versions_get`

`GET /api/v1/prompt-blocks/{prompt_block_id}/versions`, operation reference `/paths/~1api~1v1~1prompt-blocks~1{prompt_block_id}~1versions/get`

```python
def list_prompt_versions_api_v1_prompt_blocks__prompt_block_id__versions_get(
    *,
    prompt_block_id: str,
    owner_agent_id: str | None | UNSET = UNSET,
    before_revision: int | None | UNSET = UNSET,
    limit: int = 25,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ListPromptVersionsApiV1PromptBlocksPromptBlockIdVersionsGetResponse: ...
```

### `client.prompt_blocks.get_prompt_version_api_v1_prompt_blocks__prompt_block_id__versions__revision__get`

`GET /api/v1/prompt-blocks/{prompt_block_id}/versions/{revision}`, operation reference `/paths/~1api~1v1~1prompt-blocks~1{prompt_block_id}~1versions~1{revision}/get`

```python
def get_prompt_version_api_v1_prompt_blocks__prompt_block_id__versions__revision__get(
    *,
    prompt_block_id: str,
    revision: int,
    owner_agent_id: str | None | UNSET = UNSET,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetPromptVersionApiV1PromptBlocksPromptBlockIdVersionsRevisionGetResponse: ...
```

### `client.prompt_blocks.compare_prompt_version_api_v1_prompt_blocks__prompt_block_id__versions__revision__comparison_get`

`GET /api/v1/prompt-blocks/{prompt_block_id}/versions/{revision}/comparison`, operation reference `/paths/~1api~1v1~1prompt-blocks~1{prompt_block_id}~1versions~1{revision}~1comparison/get`

```python
def compare_prompt_version_api_v1_prompt_blocks__prompt_block_id__versions__revision__comparison_get(
    *,
    prompt_block_id: str,
    revision: int,
    owner_agent_id: str | None | UNSET = UNSET,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ComparePromptVersionApiV1PromptBlocksPromptBlockIdVersionsRevisionComparisonGetResponse: ...
```

### `client.prompt_blocks.restore_prompt_version_api_v1_prompt_blocks__prompt_block_id__versions__revision__restore_post`

`POST /api/v1/prompt-blocks/{prompt_block_id}/versions/{revision}/restore`, operation reference `/paths/~1api~1v1~1prompt-blocks~1{prompt_block_id}~1versions~1{revision}~1restore/post`, request body as `body=` only (`application/json`)

```python
def restore_prompt_version_api_v1_prompt_blocks__prompt_block_id__versions__revision__restore_post(
    *,
    prompt_block_id: str,
    revision: int,
    owner_agent_id: str | None | UNSET = UNSET,
    body: models.RestorePromptVersionRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> RestorePromptVersionApiV1PromptBlocksPromptBlockIdVersionsRevisionRestorePostResponse: ...
```

### `client.questions.respond_to_question_api_v1_questions__question_id__respond_post`

`POST /api/v1/questions/{question_id}/respond`, operation reference `/paths/~1api~1v1~1questions~1{question_id}~1respond/post`, request body as `body=` only (`application/json`)

```python
def respond_to_question_api_v1_questions__question_id__respond_post(
    *,
    question_id: str,
    body: models.QuestionResponseRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> RespondToQuestionApiV1QuestionsQuestionIdRespondPostResponse: ...
```

### `client.runs.cancel_durable_client_request_api_v1_runs_client_request_cancel_post`

`POST /api/v1/runs/client-request/cancel`, operation reference `/paths/~1api~1v1~1runs~1client-request~1cancel/post`, request body as `body=` only (`application/json`)

```python
def cancel_durable_client_request_api_v1_runs_client_request_cancel_post(
    *,
    body: models.CancelClientRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> CancelDurableClientRequestApiV1RunsClientRequestCancelPostResponse: ...
```

### `client.runs.prepare_durable_client_request_api_v1_runs_client_request_prepare_post`

`POST /api/v1/runs/client-request/prepare`, operation reference `/paths/~1api~1v1~1runs~1client-request~1prepare/post`, request body as `body=` only (`application/json`)

```python
def prepare_durable_client_request_api_v1_runs_client_request_prepare_post(
    *,
    body: models.PrepareClientRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> PrepareDurableClientRequestApiV1RunsClientRequestPreparePostResponse: ...
```

### `client.runs.get_run_api_v1_runs__run_id__get`

`GET /api/v1/runs/{run_id}`, operation reference `/paths/~1api~1v1~1runs~1{run_id}/get`

```python
def get_run_api_v1_runs__run_id__get(
    *,
    run_id: str,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetRunApiV1RunsRunIdGetResponse: ...
```

### `client.runs.cancel_conversation_run_api_v1_runs__run_id__cancel_post`

`POST /api/v1/runs/{run_id}/cancel`, operation reference `/paths/~1api~1v1~1runs~1{run_id}~1cancel/post`

```python
def cancel_conversation_run_api_v1_runs__run_id__cancel_post(
    *,
    run_id: str,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> CancelConversationRunApiV1RunsRunIdCancelPostResponse: ...
```

### `client.runs.get_run_events_api_v1_runs__run_id__events_get`

`GET /api/v1/runs/{run_id}/events`, operation reference `/paths/~1api~1v1~1runs~1{run_id}~1events/get`

```python
def get_run_events_api_v1_runs__run_id__events_get(
    *,
    run_id: str,
    after: str | None | UNSET = UNSET,
    Last_Event_ID: str | None | UNSET = UNSET,
    response_media_type: Literal['text/event-stream'] | None = None,
    options: RequestOptions | None = None,
) -> GetRunEventsApiV1RunsRunIdEventsGetResponse: ...
```

### `client.access.list_member_scopes_api_v1_scopes_get`

`GET /api/v1/scopes`, operation reference `/paths/~1api~1v1~1scopes/get`

```python
def list_member_scopes_api_v1_scopes_get(
    *,
    parent_type: str | None | UNSET = UNSET,
    parent_id: str | None | UNSET = UNSET,
    x_agentflow_tenant: str | None | UNSET = UNSET,
    snc_tenant: str | None | UNSET = UNSET,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ListMemberScopesApiV1ScopesGetResponse: ...
```

### `client.scopes.list_session_scope_options_api_v1_scopes_options_get`

`GET /api/v1/scopes/options`, operation reference `/paths/~1api~1v1~1scopes~1options/get`

```python
def list_session_scope_options_api_v1_scopes_options_get(
    *,
    provider_id: str,
    level_id: str | None | UNSET = UNSET,
    parent_level_id: str,
    parent_value: str,
    q: str | None | UNSET = UNSET,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ListSessionScopeOptionsApiV1ScopesOptionsGetResponse: ...
```

### `client.settings.get_settings_api_v1_settings_get`

`GET /api/v1/settings`, operation reference `/paths/~1api~1v1~1settings/get`

```python
def get_settings_api_v1_settings_get(
    *,
    client_timezone: str | None | UNSET = UNSET,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetSettingsApiV1SettingsGetResponse: ...
```

### `client.settings.update_settings_api_v1_settings_patch`

`PATCH /api/v1/settings`, operation reference `/paths/~1api~1v1~1settings/patch`, request body as `body=` only (`application/json`)

```python
def update_settings_api_v1_settings_patch(
    *,
    body: models.SettingsUpdateRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> UpdateSettingsApiV1SettingsPatchResponse: ...
```

### `client.settings.get_default_settings_api_v1_settings_defaults_get`

`GET /api/v1/settings/defaults`, operation reference `/paths/~1api~1v1~1settings~1defaults/get`

```python
def get_default_settings_api_v1_settings_defaults_get(
    *,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetDefaultSettingsApiV1SettingsDefaultsGetResponse: ...
```

### `client.settings.reset_settings_api_v1_settings_reset_post`

`POST /api/v1/settings/reset`, operation reference `/paths/~1api~1v1~1settings~1reset/post`

```python
def reset_settings_api_v1_settings_reset_post(
    *,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ResetSettingsApiV1SettingsResetPostResponse: ...
```

### `client.skills.list_catalog_skills_api_v1_skills_get`

`GET /api/v1/skills`, operation reference `/paths/~1api~1v1~1skills/get`

```python
def list_catalog_skills_api_v1_skills_get(
    *,
    include_files: bool = False,
    include_unavailable: bool = False,
    name: str | None | UNSET = UNSET,
    limit: int = 200,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ListCatalogSkillsApiV1SkillsGetResponse: ...
```

### `client.skills.create_skill_api_v1_skills_post`

`POST /api/v1/skills`, operation reference `/paths/~1api~1v1~1skills/post`, request body as `body=` only (`application/json`)

```python
def create_skill_api_v1_skills_post(
    *,
    body: models.SkillCreateRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> CreateSkillApiV1SkillsPostResponse: ...
```

### `client.skills.get_skill_preview_api_v1_skills_drafts__draft_id__preview_get`

`GET /api/v1/skills/drafts/{draft_id}/preview`, operation reference `/paths/~1api~1v1~1skills~1drafts~1{draft_id}~1preview/get`

```python
def get_skill_preview_api_v1_skills_drafts__draft_id__preview_get(
    *,
    draft_id: str,
    request_id: UUID | None | UNSET = UNSET,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetSkillPreviewApiV1SkillsDraftsDraftIdPreviewGetResponse: ...
```

### `client.skills.start_skill_preview_api_v1_skills_drafts__draft_id__preview_post`

`POST /api/v1/skills/drafts/{draft_id}/preview`, operation reference `/paths/~1api~1v1~1skills~1drafts~1{draft_id}~1preview/post`, request body as `body=` only (`application/json`)

```python
def start_skill_preview_api_v1_skills_drafts__draft_id__preview_post(
    *,
    draft_id: str,
    body: models.SkillDraftPreviewRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> StartSkillPreviewApiV1SkillsDraftsDraftIdPreviewPostResponse: ...
```

### `client.skills.create_skill_from_draft_api_v1_skills_from_draft_post`

`POST /api/v1/skills/from-draft`, operation reference `/paths/~1api~1v1~1skills~1from-draft/post`, request body as `body=` only (`application/json`)

```python
def create_skill_from_draft_api_v1_skills_from_draft_post(
    *,
    body: models.SkillFromDraftRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> CreateSkillFromDraftApiV1SkillsFromDraftPostResponse: ...
```

### `client.skills.preview_skill_api_v1_skills_preview_post`

`POST /api/v1/skills/preview`, operation reference `/paths/~1api~1v1~1skills~1preview/post`, request body as `body=` only (`application/json`)

```python
def preview_skill_api_v1_skills_preview_post(
    *,
    body: models.SkillUploadPreviewRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> PreviewSkillApiV1SkillsPreviewPostResponse: ...
```

### `client.skills.review_skill_api_v1_skills_review_post`

`POST /api/v1/skills/review`, operation reference `/paths/~1api~1v1~1skills~1review/post`, request body as `body=` only (`application/json`)

```python
def review_skill_api_v1_skills_review_post(
    *,
    body: models.SkillDraftContent,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ReviewSkillApiV1SkillsReviewPostResponse: ...
```

### `client.skills.delete_skill_api_v1_skills__skill_id__delete`

`DELETE /api/v1/skills/{skill_id}`, operation reference `/paths/~1api~1v1~1skills~1{skill_id}/delete`

```python
def delete_skill_api_v1_skills__skill_id__delete(
    *,
    skill_id: UUID,
    options: RequestOptions | None = None,
) -> DeleteSkillApiV1SkillsSkillIdDeleteResponse: ...
```

### `client.skills.get_skill_detail_api_v1_skills__skill_id__get`

`GET /api/v1/skills/{skill_id}`, operation reference `/paths/~1api~1v1~1skills~1{skill_id}/get`

```python
def get_skill_detail_api_v1_skills__skill_id__get(
    *,
    skill_id: UUID,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetSkillDetailApiV1SkillsSkillIdGetResponse: ...
```

### `client.skills.update_skill_api_v1_skills__skill_id__patch`

`PATCH /api/v1/skills/{skill_id}`, operation reference `/paths/~1api~1v1~1skills~1{skill_id}/patch`, request body as `body=` only (`application/json`)

```python
def update_skill_api_v1_skills__skill_id__patch(
    *,
    skill_id: UUID,
    body: models.SkillUpdateRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> UpdateSkillApiV1SkillsSkillIdPatchResponse: ...
```

### `client.skills.export_skill_api_v1_skills__skill_id__export_get`

`GET /api/v1/skills/{skill_id}/export`, operation reference `/paths/~1api~1v1~1skills~1{skill_id}~1export/get`

```python
def export_skill_api_v1_skills__skill_id__export_get(
    *,
    skill_id: UUID,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ExportSkillApiV1SkillsSkillIdExportGetResponse: ...
```

### `client.skills.get_skill_file_api_v1_skills__skill_id__files__file_path__get`

`GET /api/v1/skills/{skill_id}/files/{file_path}`, operation reference `/paths/~1api~1v1~1skills~1{skill_id}~1files~1{file_path}/get`

```python
def get_skill_file_api_v1_skills__skill_id__files__file_path__get(
    *,
    skill_id: UUID,
    file_path: str,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetSkillFileApiV1SkillsSkillIdFilesFilePathGetResponse: ...
```

### `client.skills.preview_skill_grants_api_v1_skills__skill_id__tool_grants_preview_post`

`POST /api/v1/skills/{skill_id}/tool-grants/preview`, operation reference `/paths/~1api~1v1~1skills~1{skill_id}~1tool-grants~1preview/post`, request body as `body=` only (`application/json`)

```python
def preview_skill_grants_api_v1_skills__skill_id__tool_grants_preview_post(
    *,
    skill_id: UUID,
    body: models.SkillToolGrantPreviewRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> PreviewSkillGrantsApiV1SkillsSkillIdToolGrantsPreviewPostResponse: ...
```

### `client.skills.list_skill_versions_api_v1_skills__skill_id__versions_get`

`GET /api/v1/skills/{skill_id}/versions`, operation reference `/paths/~1api~1v1~1skills~1{skill_id}~1versions/get`

```python
def list_skill_versions_api_v1_skills__skill_id__versions_get(
    *,
    skill_id: UUID,
    before_revision: int | None | UNSET = UNSET,
    limit: int = 25,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ListSkillVersionsApiV1SkillsSkillIdVersionsGetResponse: ...
```

### `client.skills.get_skill_version_api_v1_skills__skill_id__versions__revision__get`

`GET /api/v1/skills/{skill_id}/versions/{revision}`, operation reference `/paths/~1api~1v1~1skills~1{skill_id}~1versions~1{revision}/get`

```python
def get_skill_version_api_v1_skills__skill_id__versions__revision__get(
    *,
    skill_id: UUID,
    revision: int,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetSkillVersionApiV1SkillsSkillIdVersionsRevisionGetResponse: ...
```

### `client.skills.compare_skill_version_api_v1_skills__skill_id__versions__revision__comparison_get`

`GET /api/v1/skills/{skill_id}/versions/{revision}/comparison`, operation reference `/paths/~1api~1v1~1skills~1{skill_id}~1versions~1{revision}~1comparison/get`

```python
def compare_skill_version_api_v1_skills__skill_id__versions__revision__comparison_get(
    *,
    skill_id: UUID,
    revision: int,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> CompareSkillVersionApiV1SkillsSkillIdVersionsRevisionComparisonGetResponse: ...
```

### `client.skills.restore_skill_version_api_v1_skills__skill_id__versions__revision__restore_post`

`POST /api/v1/skills/{skill_id}/versions/{revision}/restore`, operation reference `/paths/~1api~1v1~1skills~1{skill_id}~1versions~1{revision}~1restore/post`, request body as `body=` only (`application/json`)

```python
def restore_skill_version_api_v1_skills__skill_id__versions__revision__restore_post(
    *,
    skill_id: UUID,
    revision: int,
    body: models.RestoreSkillVersionRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> RestoreSkillVersionApiV1SkillsSkillIdVersionsRevisionRestorePostResponse: ...
```

### `client.slack.receive_slack_event_api_v1_slack_events_post`

`POST /api/v1/slack/events`, operation reference `/paths/~1api~1v1~1slack~1events/post`

```python
def receive_slack_event_api_v1_slack_events_post(
    *,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ReceiveSlackEventApiV1SlackEventsPostResponse: ...
```

### `client.slack.receive_slack_interactivity_api_v1_slack_interactivity_post`

`POST /api/v1/slack/interactivity`, operation reference `/paths/~1api~1v1~1slack~1interactivity/post`

```python
def receive_slack_interactivity_api_v1_slack_interactivity_post(
    *,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ReceiveSlackInteractivityApiV1SlackInteractivityPostResponse: ...
```

### `client.slack.receive_tenant_slack_command_api_v1_slack_tenants__tenant_id__commands_post`

`POST /api/v1/slack/tenants/{tenant_id}/commands`, operation reference `/paths/~1api~1v1~1slack~1tenants~1{tenant_id}~1commands/post`

```python
def receive_tenant_slack_command_api_v1_slack_tenants__tenant_id__commands_post(
    *,
    tenant_id: str,
    bot_id: UUID | UNSET = UNSET,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ReceiveTenantSlackCommandApiV1SlackTenantsTenantIdCommandsPostResponse: ...
```

### `client.slack.receive_tenant_slack_event_api_v1_slack_tenants__tenant_id__events_post`

`POST /api/v1/slack/tenants/{tenant_id}/events`, operation reference `/paths/~1api~1v1~1slack~1tenants~1{tenant_id}~1events/post`

```python
def receive_tenant_slack_event_api_v1_slack_tenants__tenant_id__events_post(
    *,
    tenant_id: str,
    bot_id: UUID | UNSET = UNSET,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ReceiveTenantSlackEventApiV1SlackTenantsTenantIdEventsPostResponse: ...
```

### `client.slack.receive_tenant_slack_interactivity_api_v1_slack_tenants__tenant_id__interactivity_post`

`POST /api/v1/slack/tenants/{tenant_id}/interactivity`, operation reference `/paths/~1api~1v1~1slack~1tenants~1{tenant_id}~1interactivity/post`

```python
def receive_tenant_slack_interactivity_api_v1_slack_tenants__tenant_id__interactivity_post(
    *,
    tenant_id: str,
    bot_id: UUID | UNSET = UNSET,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ReceiveTenantSlackInteractivityApiV1SlackTenantsTenantIdInteractivityPostResponse: ...
```

### `client.slack_user_link.get_current_slack_user_links_api_v1_slack_user_link_get`

`GET /api/v1/slack/user-link`, operation reference `/paths/~1api~1v1~1slack~1user-link/get`

```python
def get_current_slack_user_links_api_v1_slack_user_link_get(
    *,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetCurrentSlackUserLinksApiV1SlackUserLinkGetResponse: ...
```

### `client.slack_user_link.complete_slack_user_link_api_v1_slack_user_link_oauth_complete_post`

`POST /api/v1/slack/user-link/oauth/complete`, operation reference `/paths/~1api~1v1~1slack~1user-link~1oauth~1complete/post`, request body as `body=` only (`application/json`)

```python
def complete_slack_user_link_api_v1_slack_user_link_oauth_complete_post(
    *,
    body: models.SlackUserLinkCompleteRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> CompleteSlackUserLinkApiV1SlackUserLinkOauthCompletePostResponse: ...
```

### `client.slack_user_link.start_slack_user_link_api_v1_slack_user_link_oauth_start_post`

`POST /api/v1/slack/user-link/oauth/start`, operation reference `/paths/~1api~1v1~1slack~1user-link~1oauth~1start/post`, request body as `body=` only (`application/json`)

```python
def start_slack_user_link_api_v1_slack_user_link_oauth_start_post(
    *,
    body: models.SlackUserLinkStartRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> StartSlackUserLinkApiV1SlackUserLinkOauthStartPostResponse: ...
```

### `client.slack_user_link.unlink_current_slack_user_api_v1_slack_user_link__slack_team_id__delete`

`DELETE /api/v1/slack/user-link/{slack_team_id}`, operation reference `/paths/~1api~1v1~1slack~1user-link~1{slack_team_id}/delete`

```python
def unlink_current_slack_user_api_v1_slack_user_link__slack_team_id__delete(
    *,
    slack_team_id: str,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> UnlinkCurrentSlackUserApiV1SlackUserLinkSlackTeamIdDeleteResponse: ...
```

### `client.teams.get_bots_api_v1_teams_bots_get`

`GET /api/v1/teams/bots`, operation reference `/paths/~1api~1v1~1teams~1bots/get`

```python
def get_bots_api_v1_teams_bots_get(
    *,
    agent_id: str,
    limit: int = 100,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetBotsApiV1TeamsBotsGetResponse: ...
```

### `client.teams.put_bot_api_v1_teams_bots_post`

`POST /api/v1/teams/bots`, operation reference `/paths/~1api~1v1~1teams~1bots/post`, request body as `body=` only (`application/json`)

```python
def put_bot_api_v1_teams_bots_post(
    *,
    body: models.TeamsBotSettings,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> PutBotApiV1TeamsBotsPostResponse: ...
```

### `client.teams.connect_account_api_v1_teams_bots__bot_id__connect_account_post`

`POST /api/v1/teams/bots/{bot_id}/connect-account`, operation reference `/paths/~1api~1v1~1teams~1bots~1{bot_id}~1connect-account/post`, request body as `body=` only (`application/json`)

```python
def connect_account_api_v1_teams_bots__bot_id__connect_account_post(
    *,
    bot_id: UUID,
    body: models.TeamsAccountConnection,
    media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ConnectAccountApiV1TeamsBotsBotIdConnectAccountPostResponse: ...
```

### `client.tenant.get_tenant_brand_assets_api_v1_tenant_brand_assets_get`

`GET /api/v1/tenant/brand-assets`, operation reference `/paths/~1api~1v1~1tenant~1brand-assets/get`

```python
def get_tenant_brand_assets_api_v1_tenant_brand_assets_get(
    *,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetTenantBrandAssetsApiV1TenantBrandAssetsGetResponse: ...
```

### `client.tenant.put_tenant_brand_assets_api_v1_tenant_brand_assets_put`

`PUT /api/v1/tenant/brand-assets`, operation reference `/paths/~1api~1v1~1tenant~1brand-assets/put`, request body as `body=` only (`application/json`)

```python
def put_tenant_brand_assets_api_v1_tenant_brand_assets_put(
    *,
    body: models.TenantBrandAssets,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> PutTenantBrandAssetsApiV1TenantBrandAssetsPutResponse: ...
```

### `client.tenant.get_tenant_service_tier_setting_api_v1_tenant_service_tier_get`

`GET /api/v1/tenant/service-tier`, operation reference `/paths/~1api~1v1~1tenant~1service-tier/get`

```python
def get_tenant_service_tier_setting_api_v1_tenant_service_tier_get(
    *,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetTenantServiceTierSettingApiV1TenantServiceTierGetResponse: ...
```

### `client.tenant.put_tenant_service_tier_setting_api_v1_tenant_service_tier_put`

`PUT /api/v1/tenant/service-tier`, operation reference `/paths/~1api~1v1~1tenant~1service-tier/put`, request body as `body=` only (`application/json`)

```python
def put_tenant_service_tier_setting_api_v1_tenant_service_tier_put(
    *,
    body: models.TenantServiceTierUpdate,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> PutTenantServiceTierSettingApiV1TenantServiceTierPutResponse: ...
```

### `client.tenant.get_tenant_web_search_provider_setting_api_v1_tenant_web_search_provider_get`

`GET /api/v1/tenant/web-search-provider`, operation reference `/paths/~1api~1v1~1tenant~1web-search-provider/get`

```python
def get_tenant_web_search_provider_setting_api_v1_tenant_web_search_provider_get(
    *,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetTenantWebSearchProviderSettingApiV1TenantWebSearchProviderGetResponse: ...
```

### `client.tenant.put_tenant_web_search_provider_setting_api_v1_tenant_web_search_provider_put`

`PUT /api/v1/tenant/web-search-provider`, operation reference `/paths/~1api~1v1~1tenant~1web-search-provider/put`, request body as `body=` only (`application/json`)

```python
def put_tenant_web_search_provider_setting_api_v1_tenant_web_search_provider_put(
    *,
    body: models.TenantWebSearchProviderUpdate,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> PutTenantWebSearchProviderSettingApiV1TenantWebSearchProviderPutResponse: ...
```

### `client.access.list_member_tenants_api_v1_tenants_get`

`GET /api/v1/tenants`, operation reference `/paths/~1api~1v1~1tenants/get`

```python
def list_member_tenants_api_v1_tenants_get(
    *,
    cursor: int = 0,
    limit: int = 500,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ListMemberTenantsApiV1TenantsGetResponse: ...
```

### `client.tenant.get_tenant_provisioning_status_api_v1_tenants__tenant__provisioning_status_get`

`GET /api/v1/tenants/{tenant}/provisioning-status`, operation reference `/paths/~1api~1v1~1tenants~1{tenant}~1provisioning-status/get`

```python
def get_tenant_provisioning_status_api_v1_tenants__tenant__provisioning_status_get(
    *,
    tenant: str,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetTenantProvisioningStatusApiV1TenantsTenantProvisioningStatusGetResponse: ...
```

### `client.tools.list_tool_system_values_api_v1_tool_system_values_get`

`GET /api/v1/tool-system-values`, operation reference `/paths/~1api~1v1~1tool-system-values/get`

```python
def list_tool_system_values_api_v1_tool_system_values_get(
    *,
    limit: int = 100,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ListToolSystemValuesApiV1ToolSystemValuesGetResponse: ...
```

### `client.toolkits.list_toolkits_api_v1_toolkits_get`

`GET /api/v1/toolkits`, operation reference `/paths/~1api~1v1~1toolkits/get`

```python
def list_toolkits_api_v1_toolkits_get(
    *,
    limit: int = 100,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ListToolkitsApiV1ToolkitsGetResponse: ...
```

### `client.toolkits.import_toolkit_api_v1_toolkits_import_post`

`POST /api/v1/toolkits/import`, operation reference `/paths/~1api~1v1~1toolkits~1import/post`, request body as `body=` only (`application/json`)

```python
def import_toolkit_api_v1_toolkits_import_post(
    *,
    body: models.ToolkitImportRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ImportToolkitApiV1ToolkitsImportPostResponse: ...
```

### `client.toolkits.validate_toolkit_api_v1_toolkits_validate_post`

`POST /api/v1/toolkits/validate`, operation reference `/paths/~1api~1v1~1toolkits~1validate/post`, request body as `body=` only (`application/json`)

```python
def validate_toolkit_api_v1_toolkits_validate_post(
    *,
    body: models.ToolkitValidateRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ValidateToolkitApiV1ToolkitsValidatePostResponse: ...
```

### `client.toolkits.uninstall_toolkit_api_v1_toolkits__module_name__delete`

`DELETE /api/v1/toolkits/{module_name}`, operation reference `/paths/~1api~1v1~1toolkits~1{module_name}/delete`

```python
def uninstall_toolkit_api_v1_toolkits__module_name__delete(
    *,
    module_name: str,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> UninstallToolkitApiV1ToolkitsModuleNameDeleteResponse: ...
```

### `client.toolkits.export_toolkit_api_v1_toolkits__module_name__export_get`

`GET /api/v1/toolkits/{module_name}/export`, operation reference `/paths/~1api~1v1~1toolkits~1{module_name}~1export/get`

```python
def export_toolkit_api_v1_toolkits__module_name__export_get(
    *,
    module_name: str,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ExportToolkitApiV1ToolkitsModuleNameExportGetResponse: ...
```

### `client.tools.list_catalog_tools_api_v1_tools_get`

`GET /api/v1/tools`, operation reference `/paths/~1api~1v1~1tools/get`

```python
def list_catalog_tools_api_v1_tools_get(
    *,
    include_unavailable: bool = False,
    name: str | None | UNSET = UNSET,
    limit: int = 500,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ListCatalogToolsApiV1ToolsGetResponse: ...
```

### `client.tools.create_tool_api_v1_tools_post`

`POST /api/v1/tools`, operation reference `/paths/~1api~1v1~1tools/post`, request body as `body=` only (`application/json`)

```python
def create_tool_api_v1_tools_post(
    *,
    body: models.ToolCreateRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> CreateToolApiV1ToolsPostResponse: ...
```

### `client.tools.get_tool_draft_preview_api_v1_tools_drafts__draft_id__preview_get`

`GET /api/v1/tools/drafts/{draft_id}/preview`, operation reference `/paths/~1api~1v1~1tools~1drafts~1{draft_id}~1preview/get`

```python
def get_tool_draft_preview_api_v1_tools_drafts__draft_id__preview_get(
    *,
    draft_id: str,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetToolDraftPreviewApiV1ToolsDraftsDraftIdPreviewGetResponse: ...
```

### `client.tools.preview_tool_draft_api_v1_tools_drafts__draft_id__preview_post`

`POST /api/v1/tools/drafts/{draft_id}/preview`, operation reference `/paths/~1api~1v1~1tools~1drafts~1{draft_id}~1preview/post`, request body as `body=` only (`application/json`)

```python
def preview_tool_draft_api_v1_tools_drafts__draft_id__preview_post(
    *,
    draft_id: str,
    body: models.ToolDraftPreviewRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> PreviewToolDraftApiV1ToolsDraftsDraftIdPreviewPostResponse: ...
```

### `client.tools.create_tool_from_draft_api_v1_tools_from_draft_post`

`POST /api/v1/tools/from-draft`, operation reference `/paths/~1api~1v1~1tools~1from-draft/post`, request body as `body=` only (`application/json`)

```python
def create_tool_from_draft_api_v1_tools_from_draft_post(
    *,
    body: models.ToolFromDraftRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> CreateToolFromDraftApiV1ToolsFromDraftPostResponse: ...
```

### `client.tools.validate_tool_draft_api_v1_tools_validate_post`

`POST /api/v1/tools/validate`, operation reference `/paths/~1api~1v1~1tools~1validate/post`, request body as `body=` only (`application/json`)

```python
def validate_tool_draft_api_v1_tools_validate_post(
    *,
    body: models.ApiV1ToolsValidatePostRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ValidateToolDraftApiV1ToolsValidatePostResponse: ...
```

### `client.tools.delete_tool_api_v1_tools__tool_id__delete`

`DELETE /api/v1/tools/{tool_id}`, operation reference `/paths/~1api~1v1~1tools~1{tool_id}/delete`

```python
def delete_tool_api_v1_tools__tool_id__delete(
    *,
    tool_id: UUID,
    options: RequestOptions | None = None,
) -> DeleteToolApiV1ToolsToolIdDeleteResponse: ...
```

### `client.tools.get_tool_detail_api_v1_tools__tool_id__get`

`GET /api/v1/tools/{tool_id}`, operation reference `/paths/~1api~1v1~1tools~1{tool_id}/get`

```python
def get_tool_detail_api_v1_tools__tool_id__get(
    *,
    tool_id: UUID,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetToolDetailApiV1ToolsToolIdGetResponse: ...
```

### `client.tools.update_tool_api_v1_tools__tool_id__patch`

`PATCH /api/v1/tools/{tool_id}`, operation reference `/paths/~1api~1v1~1tools~1{tool_id}/patch`, request body as `body=` only (`application/json`)

```python
def update_tool_api_v1_tools__tool_id__patch(
    *,
    tool_id: UUID,
    body: models.ToolUpdateRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> UpdateToolApiV1ToolsToolIdPatchResponse: ...
```

### `client.tools.export_tool_api_v1_tools__tool_id__export_get`

`GET /api/v1/tools/{tool_id}/export`, operation reference `/paths/~1api~1v1~1tools~1{tool_id}~1export/get`

```python
def export_tool_api_v1_tools__tool_id__export_get(
    *,
    tool_id: UUID,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ExportToolApiV1ToolsToolIdExportGetResponse: ...
```

### `client.tools.get_tool_approval_stats_api_v1_tools__tool_id__stats_get`

`GET /api/v1/tools/{tool_id}/stats`, operation reference `/paths/~1api~1v1~1tools~1{tool_id}~1stats/get`

```python
def get_tool_approval_stats_api_v1_tools__tool_id__stats_get(
    *,
    tool_id: UUID,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetToolApprovalStatsApiV1ToolsToolIdStatsGetResponse: ...
```

### `client.tools_1.list_tool_versions_api_v1_tools__tool_id__versions_get`

`GET /api/v1/tools/{tool_id}/versions`, operation reference `/paths/~1api~1v1~1tools~1{tool_id}~1versions/get`

```python
def list_tool_versions_api_v1_tools__tool_id__versions_get(
    *,
    tool_id: UUID,
    before_revision: int | None | UNSET = UNSET,
    limit: int = 25,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ListToolVersionsApiV1ToolsToolIdVersionsGetResponse: ...
```

### `client.tools_1.get_tool_version_api_v1_tools__tool_id__versions__revision__get`

`GET /api/v1/tools/{tool_id}/versions/{revision}`, operation reference `/paths/~1api~1v1~1tools~1{tool_id}~1versions~1{revision}/get`

```python
def get_tool_version_api_v1_tools__tool_id__versions__revision__get(
    *,
    tool_id: UUID,
    revision: int,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetToolVersionApiV1ToolsToolIdVersionsRevisionGetResponse: ...
```

### `client.tools_1.compare_tool_version_api_v1_tools__tool_id__versions__revision__comparison_get`

`GET /api/v1/tools/{tool_id}/versions/{revision}/comparison`, operation reference `/paths/~1api~1v1~1tools~1{tool_id}~1versions~1{revision}~1comparison/get`

```python
def compare_tool_version_api_v1_tools__tool_id__versions__revision__comparison_get(
    *,
    tool_id: UUID,
    revision: int,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> CompareToolVersionApiV1ToolsToolIdVersionsRevisionComparisonGetResponse: ...
```

### `client.tools_1.restore_tool_version_api_v1_tools__tool_id__versions__revision__restore_post`

`POST /api/v1/tools/{tool_id}/versions/{revision}/restore`, operation reference `/paths/~1api~1v1~1tools~1{tool_id}~1versions~1{revision}~1restore/post`, request body as `body=` only (`application/json`)

```python
def restore_tool_version_api_v1_tools__tool_id__versions__revision__restore_post(
    *,
    tool_id: UUID,
    revision: int,
    body: models.RestoreToolVersionRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> RestoreToolVersionApiV1ToolsToolIdVersionsRevisionRestorePostResponse: ...
```

### `client.wiki.read_wiki_citation_endpoint_api_v1_wiki_citation_get`

`GET /api/v1/wiki/citation`, operation reference `/paths/~1api~1v1~1wiki~1citation/get`

```python
def read_wiki_citation_endpoint_api_v1_wiki_citation_get(
    *,
    source: str,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ReadWikiCitationEndpointApiV1WikiCitationGetResponse: ...
```

### `client.wiki.delete_wiki_page_endpoint_api_v1_wiki_page_delete`

`DELETE /api/v1/wiki/page`, operation reference `/paths/~1api~1v1~1wiki~1page/delete`

```python
def delete_wiki_page_endpoint_api_v1_wiki_page_delete(
    *,
    path: str,
    expected_updated_at: AwareDatetime,
    scope: models.ApiV1WikiPageDeleteQueryScopeParameter | UNSET = UNSET,
    options: RequestOptions | None = None,
) -> DeleteWikiPageEndpointApiV1WikiPageDeleteResponse: ...
```

### `client.wiki.get_wiki_page_endpoint_api_v1_wiki_page_get`

`GET /api/v1/wiki/page`, operation reference `/paths/~1api~1v1~1wiki~1page/get`

```python
def get_wiki_page_endpoint_api_v1_wiki_page_get(
    *,
    path: str,
    scope: models.ApiV1WikiPageGetQueryScopeParameter | UNSET = UNSET,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetWikiPageEndpointApiV1WikiPageGetResponse: ...
```

### `client.wiki.save_wiki_page_endpoint_api_v1_wiki_page_put`

`PUT /api/v1/wiki/page`, operation reference `/paths/~1api~1v1~1wiki~1page/put`, request body as `body=` only (`application/json`)

```python
def save_wiki_page_endpoint_api_v1_wiki_page_put(
    *,
    scope: models.ApiV1WikiPagePutQueryScopeParameter | UNSET = UNSET,
    body: models.WikiPageSaveRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> SaveWikiPageEndpointApiV1WikiPagePutResponse: ...
```

### `client.wiki.move_wiki_page_endpoint_api_v1_wiki_page_move_post`

`POST /api/v1/wiki/page/move`, operation reference `/paths/~1api~1v1~1wiki~1page~1move/post`, request body as `body=` only (`application/json`)

```python
def move_wiki_page_endpoint_api_v1_wiki_page_move_post(
    *,
    scope: models.ApiV1WikiPageMovePostQueryScopeParameter | UNSET = UNSET,
    body: models.WikiPageMoveRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> MoveWikiPageEndpointApiV1WikiPageMovePostResponse: ...
```

### `client.wiki.list_wiki_page_versions_endpoint_api_v1_wiki_page_versions_get`

`GET /api/v1/wiki/page/versions`, operation reference `/paths/~1api~1v1~1wiki~1page~1versions/get`

```python
def list_wiki_page_versions_endpoint_api_v1_wiki_page_versions_get(
    *,
    path: str,
    cursor: str | None | UNSET = UNSET,
    limit: int = 100,
    scope: models.ApiV1WikiPageVersionsGetQueryScopeParameter | UNSET = UNSET,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ListWikiPageVersionsEndpointApiV1WikiPageVersionsGetResponse: ...
```

### `client.wiki.search_wiki_endpoint_api_v1_wiki_search_get`

`GET /api/v1/wiki/search`, operation reference `/paths/~1api~1v1~1wiki~1search/get`

```python
def search_wiki_endpoint_api_v1_wiki_search_get(
    *,
    query: str,
    directory: str | None | UNSET = UNSET,
    cursor: str | None | UNSET = UNSET,
    limit: int = 20,
    mode: models.ApiV1WikiSearchGetQueryModeParameter | UNSET = UNSET,
    scope: models.ApiV1WikiSearchGetQueryScopeParameter | UNSET = UNSET,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> SearchWikiEndpointApiV1WikiSearchGetResponse: ...
```

### `client.wiki.list_wiki_trash_endpoint_api_v1_wiki_trash_get`

`GET /api/v1/wiki/trash`, operation reference `/paths/~1api~1v1~1wiki~1trash/get`

```python
def list_wiki_trash_endpoint_api_v1_wiki_trash_get(
    *,
    cursor: str | None | UNSET = UNSET,
    limit: int = 100,
    scope: models.ApiV1WikiTrashGetQueryScopeParameter | UNSET = UNSET,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ListWikiTrashEndpointApiV1WikiTrashGetResponse: ...
```

### `client.wiki.list_wiki_tree_endpoint_api_v1_wiki_tree_get`

`GET /api/v1/wiki/tree`, operation reference `/paths/~1api~1v1~1wiki~1tree/get`

```python
def list_wiki_tree_endpoint_api_v1_wiki_tree_get(
    *,
    directory: str | None | UNSET = UNSET,
    cursor: str | None | UNSET = UNSET,
    limit: int = 100,
    scope: models.ApiV1WikiTreeGetQueryScopeParameter | UNSET = UNSET,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> ListWikiTreeEndpointApiV1WikiTreeGetResponse: ...
```

### `client.wiki.get_wiki_page_version_endpoint_api_v1_wiki_versions__version_id__get`

`GET /api/v1/wiki/versions/{version_id}`, operation reference `/paths/~1api~1v1~1wiki~1versions~1{version_id}/get`

```python
def get_wiki_page_version_endpoint_api_v1_wiki_versions__version_id__get(
    *,
    version_id: UUID,
    scope: models.ApiV1WikiVersionsVersionIdGetQueryScopeParameter | UNSET = UNSET,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> GetWikiPageVersionEndpointApiV1WikiVersionsVersionIdGetResponse: ...
```

### `client.wiki.restore_wiki_page_version_endpoint_api_v1_wiki_versions__version_id__restore_post`

`POST /api/v1/wiki/versions/{version_id}/restore`, operation reference `/paths/~1api~1v1~1wiki~1versions~1{version_id}~1restore/post`, request body as `body=` only (`application/json`)

```python
def restore_wiki_page_version_endpoint_api_v1_wiki_versions__version_id__restore_post(
    *,
    version_id: UUID,
    scope: models.ApiV1WikiVersionsVersionIdRestorePostQueryScopeParameter | UNSET = UNSET,
    body: models.WikiPageRestoreRequest,
    media_type: Literal['application/json'] | None = None,
    response_media_type: Literal['application/json'] | None = None,
    options: RequestOptions | None = None,
) -> RestoreWikiPageVersionEndpointApiV1WikiVersionsVersionIdRestorePostResponse: ...
```

## Protocol helpers

`client.protocols` holds the protocol helpers below by their dotted names, on `Client` and `AsyncClient` alike.
An SSE helper's `open` sends its operation in a session of its own and returns an event stream once the
response is a declared success; the stream reads only the bytes each event needs, and `close()` or `aclose()` releases
the response.
See the runtime reference for their limits.

```json
[
  {
    "helper": "agent_execution.chat_with_agent_api_v1_agents__agent_id__chat_post",
    "kind": "sse",
    "operation": "agent_execution.chat_with_agent_api_v1_agents__agent_id__chat_post",
    "method": "POST",
    "path": "/api/v1/agents/{agent_id}/chat"
  },
  {
    "helper": "agent_execution.run_sub_agent_api_v1_agents__agent_id__sub_agents__sub_agent_id__run_post",
    "kind": "sse",
    "operation": "agent_execution.run_sub_agent_api_v1_agents__agent_id__sub_agents__sub_agent_id__run_post",
    "method": "POST",
    "path": "/api/v1/agents/{agent_id}/sub-agents/{sub_agent_id}/run"
  },
  {
    "helper": "agent_execution.run_tool_api_v1_agents__agent_id__tools__tool_id__run_post",
    "kind": "sse",
    "operation": "agent_execution.run_tool_api_v1_agents__agent_id__tools__tool_id__run_post",
    "method": "POST",
    "path": "/api/v1/agents/{agent_id}/tools/{tool_id}/run"
  },
  {
    "helper": "conversations.stream_run_events_api_v1_conversations__conversation_id__runs__run_id__events_get",
    "kind": "sse",
    "operation": "conversations.stream_run_events_api_v1_conversations__conversation_id__runs__run_id__events_get",
    "method": "GET",
    "path": "/api/v1/conversations/{conversation_id}/runs/{run_id}/events"
  },
  {
    "helper": "conversations.stream_conversation_updates_api_v1_conversations__conversation_id__stream_get",
    "kind": "sse",
    "operation": "conversations.stream_conversation_updates_api_v1_conversations__conversation_id__stream_get",
    "method": "GET",
    "path": "/api/v1/conversations/{conversation_id}/stream"
  },
  {
    "helper": "agent_execution.start_conversation_turn_api_v1_conversations__conversation_id__turns_post",
    "kind": "sse",
    "operation": "agent_execution.start_conversation_turn_api_v1_conversations__conversation_id__turns_post",
    "method": "POST",
    "path": "/api/v1/conversations/{conversation_id}/turns"
  },
  {
    "helper": "agent_execution.regenerate_conversation_turn_api_v1_conversations__conversation_id__turns__message_id__regenerate_post",
    "kind": "sse",
    "operation": "agent_execution.regenerate_conversation_turn_api_v1_conversations__conversation_id__turns__message_id__regenerate_post",
    "method": "POST",
    "path": "/api/v1/conversations/{conversation_id}/turns/{message_id}/regenerate"
  },
  {
    "helper": "agent_execution.retry_failed_conversation_turn_api_v1_conversations__conversation_id__turns__message_id__retry_post",
    "kind": "sse",
    "operation": "agent_execution.retry_failed_conversation_turn_api_v1_conversations__conversation_id__turns__message_id__retry_post",
    "method": "POST",
    "path": "/api/v1/conversations/{conversation_id}/turns/{message_id}/retry"
  },
  {
    "helper": "knowledge_bases.preview_knowledge_base_api_v1_knowledge_bases_preview_post",
    "kind": "sse",
    "operation": "knowledge_bases.preview_knowledge_base_api_v1_knowledge_bases_preview_post",
    "method": "POST",
    "path": "/api/v1/knowledge-bases/preview"
  },
  {
    "helper": "llm.llm_chat_api_v1_llm_chat_post",
    "kind": "sse",
    "operation": "llm.llm_chat_api_v1_llm_chat_post",
    "method": "POST",
    "path": "/api/v1/llm/chat"
  },
  {
    "helper": "runs.get_run_events_api_v1_runs__run_id__events_get",
    "kind": "sse",
    "operation": "runs.get_run_events_api_v1_runs__run_id__events_get",
    "method": "GET",
    "path": "/api/v1/runs/{run_id}/events"
  },
  {
    "helper": "agent_execution.compress_conversation_history_api_v1_agents__agent_id__conversations__conversation_id__compress_post",
    "kind": "sse",
    "operation": "agent_execution.compress_conversation_history_api_v1_agents__agent_id__conversations__conversation_id__compress_post",
    "method": "POST",
    "path": "/api/v1/agents/{agent_id}/conversations/{conversation_id}/compress"
  },
  {
    "helper": "batches.stream_batch_status_api_v1_batches__batch_id__stream_get",
    "kind": "sse",
    "operation": "batches.stream_batch_status_api_v1_batches__batch_id__stream_get",
    "method": "GET",
    "path": "/api/v1/batches/{batch_id}/stream"
  },
  {
    "helper": "conversations.stream_conversation_changes_api_v1_conversations__conversation_id__changes_stream_get",
    "kind": "sse",
    "operation": "conversations.stream_conversation_changes_api_v1_conversations__conversation_id__changes_stream_get",
    "method": "GET",
    "path": "/api/v1/conversations/{conversation_id}/changes/stream"
  }
]
```

## Dependencies

The package needs these distributions at run time:

- `httpx2>=2.13.0`
- `typing-extensions>=4.16`
- `pydantic>=2.14.0`

Add them to your project with the command each generation prints:

```console
uv add "httpx2>=2.13.0" "typing-extensions>=4.16" "pydantic>=2.14.0"
```

## Regenerating

Run the same generation again whenever the OpenAPI document changes; the `--check` option reports the files it would change without writing them.
Generation overwrites every generated file, restoring any you edited or deleted, and never deletes one: delete the modules of removed resources yourself, which `--check` lists as extra files and each generation warns about.
Each generation prints the `uv add` command that adds the runtime dependencies of the package to your project;
run it again when a new version of datamodel-code-generator changes them.

## Generation details

### Retries

The default is two retries, subject to operation safety, replayable input, delay, and the shared deadline.
The default status set is 408, 429, 500, 502, 503, and 504. Server retry delays are respected by default.
`retry=RetryOptions(respect_retry_after=False)` is an explicit application override that ignores those server hints;
give it deliberately to the client, a view, or a call. This package does not embed that override.

### Profile

| Setting | Value |
| --- | --- |
| `signature_style` | `explicit` |
| `body_arguments` | `body` |
| Model backend | `pydantic_v2.BaseModel` |
| Models | `agentflow.generated.models` |

### Selected operation contracts

These declarations come from the finalized operation selection and generation configuration. A key contract does
not guarantee exactly-once execution. An unsafe method needs a declared header and an active key to be replay-safe.
No vendor retry-header name is inferred. Security requirements preserve ordered OR
alternatives and their AND members; `[]` and `[{}]` remain distinct declared anonymous choices. Missing required
credentials fail before sending. `auth_challenge_less_401` is the explicit generation declaration at
`operations[].runtime.auth_challenge_less_401`; it is false by default and is not a client option.

```json
[
  {
    "operation": "admin.list_admin_audit_events_api_v1_admin_audit_events_get",
    "method": "GET",
    "path": "/api/v1/admin/audit-events",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "admin_budget.get_budget_api_v1_admin_budget_get",
    "method": "GET",
    "path": "/api/v1/admin/budget",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "admin_budget.update_budget_api_v1_admin_budget_put",
    "method": "PUT",
    "path": "/api/v1/admin/budget",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "admin_budget.prepare_budget_api_v1_admin_budget_prepare_post",
    "method": "POST",
    "path": "/api/v1/admin/budget/prepare",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "admin_budget.get_budget_policy_template_api_v1_admin_budget_templates__policy_id__get",
    "method": "GET",
    "path": "/api/v1/admin/budget/templates/{policy_id}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "admin_budget.put_budget_policy_template_api_v1_admin_budget_templates__policy_id__put",
    "method": "PUT",
    "path": "/api/v1/admin/budget/templates/{policy_id}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "admin_budget.get_budget_usage_api_v1_admin_budget_usage_get",
    "method": "GET",
    "path": "/api/v1/admin/budget/usage",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "admin_budget.list_user_budgets_api_v1_admin_budget_users_get",
    "method": "GET",
    "path": "/api/v1/admin/budget/users",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "admin_budget.update_user_budget_api_v1_admin_budget_users_put",
    "method": "PUT",
    "path": "/api/v1/admin/budget/users",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "admin_budget.query_user_budgets_api_v1_admin_budget_users_query_post",
    "method": "POST",
    "path": "/api/v1/admin/budget/users/query",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "admin.list_admin_provider_batch_recoveries_api_v1_admin_provider_batch_recoveries_get",
    "method": "GET",
    "path": "/api/v1/admin/provider-batch-recoveries",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "admin.attach_admin_provider_batch_recovery_api_v1_admin_provider_batch_recoveries__job_id__attach_post",
    "method": "POST",
    "path": "/api/v1/admin/provider-batch-recoveries/{job_id}/attach",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "admin.get_queue_depths_api_v1_admin_queues_get",
    "method": "GET",
    "path": "/api/v1/admin/queues",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "admin.list_admin_runs_api_v1_admin_runs_get",
    "method": "GET",
    "path": "/api/v1/admin/runs",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "admin_scopes.get_effective_config_api_v1_admin_scopes_effective_config_get",
    "method": "GET",
    "path": "/api/v1/admin/scopes/effective-config",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "admin_scopes.post_effective_config_api_v1_admin_scopes_effective_config_post",
    "method": "POST",
    "path": "/api/v1/admin/scopes/effective-config",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "admin_scopes.get_scope_management_api_v1_admin_scopes_management_get",
    "method": "GET",
    "path": "/api/v1/admin/scopes/management",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "admin_scopes.create_scope_api_v1_admin_scopes_management_create_post",
    "method": "POST",
    "path": "/api/v1/admin/scopes/management/create",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "admin_scopes.grant_scope_access_api_v1_admin_scopes_management_grants_grant_post",
    "method": "POST",
    "path": "/api/v1/admin/scopes/management/grants/grant",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "admin_scopes.list_scope_grants_api_v1_admin_scopes_management_grants_list_post",
    "method": "POST",
    "path": "/api/v1/admin/scopes/management/grants/list",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "admin_scopes.revoke_scope_access_api_v1_admin_scopes_management_grants_revoke_post",
    "method": "POST",
    "path": "/api/v1/admin/scopes/management/grants/revoke",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "admin_scopes.rename_scope_api_v1_admin_scopes_management_rename_post",
    "method": "POST",
    "path": "/api/v1/admin/scopes/management/rename",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "admin_scopes.list_scope_options_api_v1_admin_scopes_options_get",
    "method": "GET",
    "path": "/api/v1/admin/scopes/options",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "admin_scopes.delete_scoped_config_override_api_v1_admin_scopes_overrides_delete",
    "method": "DELETE",
    "path": "/api/v1/admin/scopes/overrides",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "admin_scopes.get_scoped_config_override_api_v1_admin_scopes_overrides_get",
    "method": "GET",
    "path": "/api/v1/admin/scopes/overrides",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "admin_scopes.put_scoped_config_override_api_v1_admin_scopes_overrides_put",
    "method": "PUT",
    "path": "/api/v1/admin/scopes/overrides",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "admin_scopes.patch_scoped_budget_override_api_v1_admin_scopes_overrides_budget_patch",
    "method": "PATCH",
    "path": "/api/v1/admin/scopes/overrides/budget",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "admin_scopes.get_scope_path_api_v1_admin_scopes_path_get",
    "method": "GET",
    "path": "/api/v1/admin/scopes/path",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "admin_scopes.list_scope_providers_api_v1_admin_scopes_providers_get",
    "method": "GET",
    "path": "/api/v1/admin/scopes/providers",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "admin_scopes.delete_scoped_resource_binding_api_v1_admin_scopes_resource_bindings_delete",
    "method": "DELETE",
    "path": "/api/v1/admin/scopes/resource-bindings",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "admin_scopes.list_scoped_resource_bindings_api_v1_admin_scopes_resource_bindings_get",
    "method": "GET",
    "path": "/api/v1/admin/scopes/resource-bindings",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "admin_scopes.put_scoped_resource_binding_api_v1_admin_scopes_resource_bindings_put",
    "method": "PUT",
    "path": "/api/v1/admin/scopes/resource-bindings",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "admin_scopes.delete_tenant_mapping_api_v1_admin_scopes_tenant_mappings_delete",
    "method": "DELETE",
    "path": "/api/v1/admin/scopes/tenant-mappings",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "admin_scopes.list_tenant_mappings_api_v1_admin_scopes_tenant_mappings_get",
    "method": "GET",
    "path": "/api/v1/admin/scopes/tenant-mappings",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "admin_scopes.put_tenant_mapping_api_v1_admin_scopes_tenant_mappings_put",
    "method": "PUT",
    "path": "/api/v1/admin/scopes/tenant-mappings",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "admin_scopes.provision_tenant_mapping_api_v1_admin_scopes_tenant_mappings_provision_post",
    "method": "POST",
    "path": "/api/v1/admin/scopes/tenant-mappings/provision",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "admin_scopes.resolve_tenant_mapping_api_v1_admin_scopes_tenant_mappings_resolve_post",
    "method": "POST",
    "path": "/api/v1/admin/scopes/tenant-mappings/resolve",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "admin_slack.list_slack_bots_api_v1_admin_slack_bots_get",
    "method": "GET",
    "path": "/api/v1/admin/slack/bots",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "admin_slack.create_slack_bot_api_v1_admin_slack_bots_post",
    "method": "POST",
    "path": "/api/v1/admin/slack/bots",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "admin_slack.update_slack_bot_api_v1_admin_slack_bots__bot_id__put",
    "method": "PUT",
    "path": "/api/v1/admin/slack/bots/{bot_id}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "admin_slack.get_slack_bot_appearance_api_v1_admin_slack_bots__bot_id__appearance_get",
    "method": "GET",
    "path": "/api/v1/admin/slack/bots/{bot_id}/appearance",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "admin_slack.set_slack_bot_appearance_api_v1_admin_slack_bots__bot_id__appearance_put",
    "method": "PUT",
    "path": "/api/v1/admin/slack/bots/{bot_id}/appearance",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "admin_slack.set_slack_bot_icon_api_v1_admin_slack_bots__bot_id__icon_put",
    "method": "PUT",
    "path": "/api/v1/admin/slack/bots/{bot_id}/icon",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "admin_slack.provision_slack_bot_api_v1_admin_slack_bots__bot_id__provision_post",
    "method": "POST",
    "path": "/api/v1/admin/slack/bots/{bot_id}/provision",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "admin_slack.get_slack_health_api_v1_admin_slack_health_get",
    "method": "GET",
    "path": "/api/v1/admin/slack/health",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "admin_slack.list_slack_installations_api_v1_admin_slack_installations_get",
    "method": "GET",
    "path": "/api/v1/admin/slack/installations",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "admin_slack.revoke_slack_installation_api_v1_admin_slack_installations__slack_team_id__delete",
    "method": "DELETE",
    "path": "/api/v1/admin/slack/installations/{slack_team_id}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "admin_slack.get_slack_installation_api_v1_admin_slack_installations__slack_team_id__get",
    "method": "GET",
    "path": "/api/v1/admin/slack/installations/{slack_team_id}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "admin_slack.set_slack_installation_status_api_v1_admin_slack_installations__slack_team_id__patch",
    "method": "PATCH",
    "path": "/api/v1/admin/slack/installations/{slack_team_id}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "admin_slack.save_slack_installation_api_v1_admin_slack_installations__slack_team_id__put",
    "method": "PUT",
    "path": "/api/v1/admin/slack/installations/{slack_team_id}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "admin_slack.test_slack_installation_api_v1_admin_slack_installations__slack_team_id__test_post",
    "method": "POST",
    "path": "/api/v1/admin/slack/installations/{slack_team_id}/test",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "admin_slack.exchange_slack_oauth_code_api_v1_admin_slack_oauth_exchange_post",
    "method": "POST",
    "path": "/api/v1/admin/slack/oauth/exchange",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "admin_slack.get_slack_oauth_install_url_api_v1_admin_slack_oauth_install_url_get",
    "method": "GET",
    "path": "/api/v1/admin/slack/oauth/install-url",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "admin_slack.get_slack_provisioner_api_v1_admin_slack_provisioning_get",
    "method": "GET",
    "path": "/api/v1/admin/slack/provisioning",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "admin_slack.configure_slack_provisioner_api_v1_admin_slack_provisioning_put",
    "method": "PUT",
    "path": "/api/v1/admin/slack/provisioning",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "admin_slack.get_slack_settings_api_v1_admin_slack_settings_get",
    "method": "GET",
    "path": "/api/v1/admin/slack/settings",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "admin_slack.save_slack_settings_api_v1_admin_slack_settings_put",
    "method": "PUT",
    "path": "/api/v1/admin/slack/settings",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "admin_slack.list_slack_user_links_api_v1_admin_slack_user_links_get",
    "method": "GET",
    "path": "/api/v1/admin/slack/user-links",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "admin_slack.upsert_slack_user_link_api_v1_admin_slack_user_links_post",
    "method": "POST",
    "path": "/api/v1/admin/slack/user-links",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "admin_slack.link_current_slack_user_api_v1_admin_slack_user_links_me_post",
    "method": "POST",
    "path": "/api/v1/admin/slack/user-links/me",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "admin_slack.unlink_slack_user_api_v1_admin_slack_user_links__link_id__delete",
    "method": "DELETE",
    "path": "/api/v1/admin/slack/user-links/{link_id}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "admin_slack.get_workspace_access_api_v1_admin_slack_workspaces__slack_team_id__access_get",
    "method": "GET",
    "path": "/api/v1/admin/slack/workspaces/{slack_team_id}/access",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "admin_slack.set_workspace_access_api_v1_admin_slack_workspaces__slack_team_id__access_put",
    "method": "PUT",
    "path": "/api/v1/admin/slack/workspaces/{slack_team_id}/access",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "admin_usage.get_scoped_cache_report_api_v1_admin_usage_cache_reports_get",
    "method": "GET",
    "path": "/api/v1/admin/usage/cache-reports",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "admin_usage.get_usage_enforcement_reconciliation_api_v1_admin_usage_enforcement_reconciliation_get",
    "method": "GET",
    "path": "/api/v1/admin/usage/enforcement-reconciliation",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "admin_usage.query_usage_enforcement_reconciliation_api_v1_admin_usage_enforcement_reconciliation_query_post",
    "method": "POST",
    "path": "/api/v1/admin/usage/enforcement-reconciliation/query",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "admin_usage.get_usage_events_api_v1_admin_usage_events_get",
    "method": "GET",
    "path": "/api/v1/admin/usage/events",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "admin_usage.export_usage_events_csv_api_v1_admin_usage_events_csv_get",
    "method": "GET",
    "path": "/api/v1/admin/usage/events.csv",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "admin_usage.get_usage_latency_stages_api_v1_admin_usage_latency_stages_get",
    "method": "GET",
    "path": "/api/v1/admin/usage/latency-stages",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "admin_usage.get_usage_metrics_api_v1_admin_usage_metrics_get",
    "method": "GET",
    "path": "/api/v1/admin/usage/metrics",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "admin_usage.get_usage_metrics_comparison_api_v1_admin_usage_metrics_comparison_get",
    "method": "GET",
    "path": "/api/v1/admin/usage/metrics/comparison",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "admin_usage.get_skill_usage_api_v1_admin_usage_metrics_skills_get",
    "method": "GET",
    "path": "/api/v1/admin/usage/metrics/skills",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "admin_usage.get_prompt_composition_api_v1_admin_usage_prompt_composition_get",
    "method": "GET",
    "path": "/api/v1/admin/usage/prompt-composition",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "admin_usage.get_usage_summary_api_v1_admin_usage_summary_get",
    "method": "GET",
    "path": "/api/v1/admin/usage/summary",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "admin_usage.get_usage_user_breakdown_api_v1_admin_usage_user_breakdown_get",
    "method": "GET",
    "path": "/api/v1/admin/usage/user-breakdown",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "agent_lab.list_agent_lab_candidates_api_v1_agent_lab_candidates_get",
    "method": "GET",
    "path": "/api/v1/agent-lab/candidates",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "agent_lab.get_agent_lab_seed_api_v1_agent_lab_seed_get",
    "method": "GET",
    "path": "/api/v1/agent-lab/seed",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "agent_lab.list_agent_lab_sessions_api_v1_agent_lab_sessions_get",
    "method": "GET",
    "path": "/api/v1/agent-lab/sessions",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "agent_lab.create_agent_lab_session_api_v1_agent_lab_sessions_post",
    "method": "POST",
    "path": "/api/v1/agent-lab/sessions",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "agent_lab.page_agent_lab_sessions_api_v1_agent_lab_sessions_page_get",
    "method": "GET",
    "path": "/api/v1/agent-lab/sessions/page",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "agent_lab.delete_agent_lab_session_api_v1_agent_lab_sessions__session_id__delete",
    "method": "DELETE",
    "path": "/api/v1/agent-lab/sessions/{session_id}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "agent_lab.get_agent_lab_session_api_v1_agent_lab_sessions__session_id__get",
    "method": "GET",
    "path": "/api/v1/agent-lab/sessions/{session_id}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "agent_lab.add_agent_lab_candidate_api_v1_agent_lab_sessions__session_id__candidates_post",
    "method": "POST",
    "path": "/api/v1/agent-lab/sessions/{session_id}/candidates",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "agent_lab.remove_agent_lab_candidate_api_v1_agent_lab_sessions__session_id__candidates__candidate_id__delete",
    "method": "DELETE",
    "path": "/api/v1/agent-lab/sessions/{session_id}/candidates/{candidate_id}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "agent_lab.replace_agent_lab_candidate_api_v1_agent_lab_sessions__session_id__candidates__candidate_id__patch",
    "method": "PATCH",
    "path": "/api/v1/agent-lab/sessions/{session_id}/candidates/{candidate_id}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "agent_lab.update_agent_lab_candidate_overrides_api_v1_agent_lab_sessions__session_id__candidates__candidate_id__overrides_patch",
    "method": "PATCH",
    "path": "/api/v1/agent-lab/sessions/{session_id}/candidates/{candidate_id}/overrides",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "agent_lab.list_comparisons_api_v1_agent_lab_sessions__session_id__comparisons_get",
    "method": "GET",
    "path": "/api/v1/agent-lab/sessions/{session_id}/comparisons",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "agent_lab_evaluations.saved_agent_evaluation_api_v1_agent_lab_sessions__session_id__created_agents__agent_id__evaluation_get",
    "method": "GET",
    "path": "/api/v1/agent-lab/sessions/{session_id}/created-agents/{agent_id}/evaluation",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "agent_lab_evaluations.evaluate_saved_agent_api_v1_agent_lab_sessions__session_id__created_agents__agent_id__evaluation_post",
    "method": "POST",
    "path": "/api/v1/agent-lab/sessions/{session_id}/created-agents/{agent_id}/evaluation",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "agent_lab_evaluations.evaluate_lab_configurations_api_v1_agent_lab_sessions__session_id__evaluations_post",
    "method": "POST",
    "path": "/api/v1/agent-lab/sessions/{session_id}/evaluations",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "agent_lab.list_agent_lab_messages_api_v1_agent_lab_sessions__session_id__messages_get",
    "method": "GET",
    "path": "/api/v1/agent-lab/sessions/{session_id}/messages",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "agent_lab.create_agent_lab_message_api_v1_agent_lab_sessions__session_id__messages_post",
    "method": "POST",
    "path": "/api/v1/agent-lab/sessions/{session_id}/messages",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "agent_lab.create_comparison_api_v1_agent_lab_sessions__session_id__messages__message_id__comparisons_post",
    "method": "POST",
    "path": "/api/v1/agent-lab/sessions/{session_id}/messages/{message_id}/comparisons",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "agent_lab_datasets.prepare_lab_dataset_question_api_v1_agent_lab_sessions__session_id__messages__message_id__dataset_question_get",
    "method": "GET",
    "path": "/api/v1/agent-lab/sessions/{session_id}/messages/{message_id}/dataset-question",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "agent_lab.update_agent_lab_message_response_api_v1_agent_lab_sessions__session_id__messages__message_id__responses__candidate_id__patch",
    "method": "PATCH",
    "path": "/api/v1/agent-lab/sessions/{session_id}/messages/{message_id}/responses/{candidate_id}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "agent_lab.promote_agent_lab_response_api_v1_agent_lab_sessions__session_id__messages__message_id__responses__candidate_id__promote_post",
    "method": "POST",
    "path": "/api/v1/agent-lab/sessions/{session_id}/messages/{message_id}/responses/{candidate_id}/promote",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "agent_lab.retry_agent_lab_message_response_api_v1_agent_lab_sessions__session_id__messages__message_id__responses__candidate_id__retry_post",
    "method": "POST",
    "path": "/api/v1/agent-lab/sessions/{session_id}/messages/{message_id}/responses/{candidate_id}/retry",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "agent_lab.start_agent_lab_message_response_api_v1_agent_lab_sessions__session_id__messages__message_id__responses__candidate_id__start_post",
    "method": "POST",
    "path": "/api/v1/agent-lab/sessions/{session_id}/messages/{message_id}/responses/{candidate_id}/start",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "agent_lab.get_recommendation_receipts_api_v1_agent_lab_sessions__session_id__recommendation_receipts_get",
    "method": "GET",
    "path": "/api/v1/agent-lab/sessions/{session_id}/recommendation-receipts",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "agent_lab.get_agent_lab_recommendation_state_api_v1_agent_lab_sessions__session_id__recommendations_get",
    "method": "GET",
    "path": "/api/v1/agent-lab/sessions/{session_id}/recommendations",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "agent_lab.generate_agent_lab_recommendations_api_v1_agent_lab_sessions__session_id__recommendations_post",
    "method": "POST",
    "path": "/api/v1/agent-lab/sessions/{session_id}/recommendations",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "agent_lab.update_agent_lab_recommendation_api_v1_agent_lab_sessions__session_id__recommendations_proposals__proposal_id__patch",
    "method": "PATCH",
    "path": "/api/v1/agent-lab/sessions/{session_id}/recommendations/proposals/{proposal_id}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "agent_lab.approve_agent_lab_recommendation_api_v1_agent_lab_sessions__session_id__recommendations_proposals__proposal_id__approve_post",
    "method": "POST",
    "path": "/api/v1/agent-lab/sessions/{session_id}/recommendations/proposals/{proposal_id}/approve",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "agent_lab.reject_agent_lab_recommendation_api_v1_agent_lab_sessions__session_id__recommendations_proposals__proposal_id__reject_post",
    "method": "POST",
    "path": "/api/v1/agent-lab/sessions/{session_id}/recommendations/proposals/{proposal_id}/reject",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "agent_lab.get_agent_lab_mock_tool_catalog_api_v1_agent_lab_tool_mock_catalog_get",
    "method": "GET",
    "path": "/api/v1/agent-lab/tool-mock-catalog",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "agent_lab.page_agent_lab_mock_tool_catalog_api_v1_agent_lab_tool_mock_catalog_page_get",
    "method": "GET",
    "path": "/api/v1/agent-lab/tool-mock-catalog/page",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "agent_mcp_server.get_my_mcp_connections_api_v1_agent_mcp_connections_get",
    "method": "GET",
    "path": "/api/v1/agent-mcp-connections",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "agent_mcp_server.delete_my_mcp_connection_api_v1_agent_mcp_connections__grant_id__delete",
    "method": "DELETE",
    "path": "/api/v1/agent-mcp-connections/{grant_id}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "agents.list_agents_api_v1_agents_get",
    "method": "GET",
    "path": "/api/v1/agents",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "agents.create_agent_api_v1_agents_post",
    "method": "POST",
    "path": "/api/v1/agents",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "resource_drafts.create_agent_from_draft_api_v1_agents_from_draft_post",
    "method": "POST",
    "path": "/api/v1/agents/from-draft",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "agents_1.import_agent_api_v1_agents_import_post",
    "method": "POST",
    "path": "/api/v1/agents/import",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "agents.get_new_agent_template_api_v1_agents_new_agent_template_get",
    "method": "GET",
    "path": "/api/v1/agents/new-agent-template",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "prompt_blocks.get_new_agent_prompt_block_catalog_api_v1_agents_new_agent_template_prompt_blocks_get",
    "method": "GET",
    "path": "/api/v1/agents/new-agent-template/prompt-blocks",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "prompt_blocks.preview_prospective_agent_prompt_api_v1_agents_preview_post",
    "method": "POST",
    "path": "/api/v1/agents/preview",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "agents.delete_agent_api_v1_agents__agent_id__delete",
    "method": "DELETE",
    "path": "/api/v1/agents/{agent_id}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "agents.get_agent_api_v1_agents__agent_id__get",
    "method": "GET",
    "path": "/api/v1/agents/{agent_id}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "agents.update_agent_api_v1_agents__agent_id__patch",
    "method": "PATCH",
    "path": "/api/v1/agents/{agent_id}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "artifact_types.list_agent_artifact_types_api_v1_agents__agent_id__artifact_types_get",
    "method": "GET",
    "path": "/api/v1/agents/{agent_id}/artifact-types",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "artifact_types.unassign_agent_artifact_types_api_v1_agents__agent_id__artifact_types__artifact_type_id__delete",
    "method": "DELETE",
    "path": "/api/v1/agents/{agent_id}/artifact-types/{artifact_type_id}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "artifact_types.assign_agent_artifact_types_api_v1_agents__agent_id__artifact_types__artifact_type_id__put",
    "method": "PUT",
    "path": "/api/v1/agents/{agent_id}/artifact-types/{artifact_type_id}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "attachments.list_attachments_api_v1_agents__agent_id__attachments_get",
    "method": "GET",
    "path": "/api/v1/agents/{agent_id}/attachments",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "attachments.upload_attachment_api_v1_agents__agent_id__attachments_post",
    "method": "POST",
    "path": "/api/v1/agents/{agent_id}/attachments",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "attachments.delete_attachment_endpoint_api_v1_agents__agent_id__attachments__file_id__delete",
    "method": "DELETE",
    "path": "/api/v1/agents/{agent_id}/attachments/{file_id}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "attachments.get_attachment_details_api_v1_agents__agent_id__attachments__file_id__get",
    "method": "GET",
    "path": "/api/v1/agents/{agent_id}/attachments/{file_id}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "attachments.get_attachment_content_endpoint_api_v1_agents__agent_id__attachments__file_id__content_get",
    "method": "GET",
    "path": "/api/v1/agents/{agent_id}/attachments/{file_id}/content",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "attachments.download_attachment_api_v1_agents__agent_id__attachments__file_id__download_get",
    "method": "GET",
    "path": "/api/v1/agents/{agent_id}/attachments/{file_id}/download",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "agent_execution.chat_with_agent_api_v1_agents__agent_id__chat_post",
    "method": "POST",
    "path": "/api/v1/agents/{agent_id}/chat",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": [
          "agentflow:agent:chat"
        ]
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "agents.get_agent_context_api_v1_agents__agent_id__context_get",
    "method": "GET",
    "path": "/api/v1/agents/{agent_id}/context",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "agent_execution.compress_conversation_history_api_v1_agents__agent_id__conversations__conversation_id__compress_post",
    "method": "POST",
    "path": "/api/v1/agents/{agent_id}/conversations/{conversation_id}/compress",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "agents_1.export_agent_api_v1_agents__agent_id__export_get",
    "method": "GET",
    "path": "/api/v1/agents/{agent_id}/export",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "guardrails.list_agent_guardrails_api_v1_agents__agent_id__guardrails_get",
    "method": "GET",
    "path": "/api/v1/agents/{agent_id}/guardrails",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "guardrails.unassign_agent_guardrails_api_v1_agents__agent_id__guardrails__guardrail_id__delete",
    "method": "DELETE",
    "path": "/api/v1/agents/{agent_id}/guardrails/{guardrail_id}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "guardrails.assign_agent_guardrails_api_v1_agents__agent_id__guardrails__guardrail_id__put",
    "method": "PUT",
    "path": "/api/v1/agents/{agent_id}/guardrails/{guardrail_id}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "integration_actions.integration_action_states_api_v1_agents__agent_id__integration_actions_states_post",
    "method": "POST",
    "path": "/api/v1/agents/{agent_id}/integration-actions/states",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "integration_actions.integration_states_api_v1_agents__agent_id__integrations_states_get",
    "method": "GET",
    "path": "/api/v1/agents/{agent_id}/integrations/states",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "integrations.add_integration_to_agent_api_v1_agents__agent_id__integrations__entry_id__add_post",
    "method": "POST",
    "path": "/api/v1/agents/{agent_id}/integrations/{entry_id}:add",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "integrations.retry_attention_action_api_v1_agents__agent_id__integrations__entry_id__retry_post",
    "method": "POST",
    "path": "/api/v1/agents/{agent_id}/integrations/{entry_id}:retry",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "knowledge_bases.list_agent_knowledge_bases_api_v1_agents__agent_id__knowledge_bases_get",
    "method": "GET",
    "path": "/api/v1/agents/{agent_id}/knowledge-bases",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "knowledge_bases.unassign_agent_knowledge_bases_api_v1_agents__agent_id__knowledge_bases__knowledge_base_id__delete",
    "method": "DELETE",
    "path": "/api/v1/agents/{agent_id}/knowledge-bases/{knowledge_base_id}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "knowledge_bases.assign_agent_knowledge_bases_api_v1_agents__agent_id__knowledge_bases__knowledge_base_id__put",
    "method": "PUT",
    "path": "/api/v1/agents/{agent_id}/knowledge-bases/{knowledge_base_id}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "agent_lab_source_changes.compare_source_change_api_v1_agents__agent_id__lab_source_changes__change_id__get",
    "method": "GET",
    "path": "/api/v1/agents/{agent_id}/lab-source-changes/{change_id}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "agent_lab_source_changes.rollback_source_change_endpoint_api_v1_agents__agent_id__lab_source_changes__change_id__rollback_post",
    "method": "POST",
    "path": "/api/v1/agents/{agent_id}/lab-source-changes/{change_id}/rollback",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "manifests.get_agent_manifest_api_v1_agents__agent_id__manifest_get",
    "method": "GET",
    "path": "/api/v1/agents/{agent_id}/manifest",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": [
          "agentflow:agent:chat"
        ]
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "agent_mcp_server.delete_agent_mcp_server_api_v1_agents__agent_id__mcp_server_delete",
    "method": "DELETE",
    "path": "/api/v1/agents/{agent_id}/mcp-server",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "agent_mcp_server.get_agent_mcp_server_api_v1_agents__agent_id__mcp_server_get",
    "method": "GET",
    "path": "/api/v1/agents/{agent_id}/mcp-server",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "agent_mcp_server.put_agent_mcp_server_api_v1_agents__agent_id__mcp_server_put",
    "method": "PUT",
    "path": "/api/v1/agents/{agent_id}/mcp-server",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "integrations.add_installed_mcp_server_to_agent_api_v1_agents__agent_id__mcp_servers__server_id__add_post",
    "method": "POST",
    "path": "/api/v1/agents/{agent_id}/mcp-servers/{server_id}:add",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "mention_types.list_agent_mention_types_api_v1_agents__agent_id__mention_types_get",
    "method": "GET",
    "path": "/api/v1/agents/{agent_id}/mention-types",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "mention_types.unassign_agent_mention_types_api_v1_agents__agent_id__mention_types__mention_type_id__delete",
    "method": "DELETE",
    "path": "/api/v1/agents/{agent_id}/mention-types/{mention_type_id}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "mention_types.assign_agent_mention_types_api_v1_agents__agent_id__mention_types__mention_type_id__put",
    "method": "PUT",
    "path": "/api/v1/agents/{agent_id}/mention-types/{mention_type_id}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "mention_types.search_agent_mention_type_options_api_v1_agents__agent_id__mention_types__mention_type_id__search_get",
    "method": "GET",
    "path": "/api/v1/agents/{agent_id}/mention-types/{mention_type_id}/search",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "agent_execution.prewarm_agent_cache_api_v1_agents__agent_id__prewarm_post",
    "method": "POST",
    "path": "/api/v1/agents/{agent_id}/prewarm",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": [
          "agentflow:agent:chat"
        ]
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "prompt_blocks.get_agent_prompt_blocks_api_v1_agents__agent_id__prompt_blocks_get",
    "method": "GET",
    "path": "/api/v1/agents/{agent_id}/prompt-blocks",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "prompt_blocks.put_agent_prompt_blocks_api_v1_agents__agent_id__prompt_blocks_put",
    "method": "PUT",
    "path": "/api/v1/agents/{agent_id}/prompt-blocks",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "prompt_blocks.preview_agent_prompt_api_v1_agents__agent_id__prompt_blocks_preview_post",
    "method": "POST",
    "path": "/api/v1/agents/{agent_id}/prompt-blocks/preview",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "skills.list_agent_skills_api_v1_agents__agent_id__skills_get",
    "method": "GET",
    "path": "/api/v1/agents/{agent_id}/skills",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "skills.unassign_agent_skills_api_v1_agents__agent_id__skills__skill_id__delete",
    "method": "DELETE",
    "path": "/api/v1/agents/{agent_id}/skills/{skill_id}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "skills.assign_agent_skills_api_v1_agents__agent_id__skills__skill_id__put",
    "method": "PUT",
    "path": "/api/v1/agents/{agent_id}/skills/{skill_id}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "agents.list_agent_sub_agents_api_v1_agents__agent_id__sub_agents_get",
    "method": "GET",
    "path": "/api/v1/agents/{agent_id}/sub-agents",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "agents.unassign_agent_sub_agents_api_v1_agents__agent_id__sub_agents__sub_agent_id__delete",
    "method": "DELETE",
    "path": "/api/v1/agents/{agent_id}/sub-agents/{sub_agent_id}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "agents.assign_agent_sub_agents_api_v1_agents__agent_id__sub_agents__sub_agent_id__put",
    "method": "PUT",
    "path": "/api/v1/agents/{agent_id}/sub-agents/{sub_agent_id}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "agent_execution.run_sub_agent_api_v1_agents__agent_id__sub_agents__sub_agent_id__run_post",
    "method": "POST",
    "path": "/api/v1/agents/{agent_id}/sub-agents/{sub_agent_id}/run",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": [
          "agentflow:agent:chat"
        ]
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "tools.list_agent_tools_api_v1_agents__agent_id__tools_get",
    "method": "GET",
    "path": "/api/v1/agents/{agent_id}/tools",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "tools.unassign_agent_tools_api_v1_agents__agent_id__tools__tool_id__delete",
    "method": "DELETE",
    "path": "/api/v1/agents/{agent_id}/tools/{tool_id}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "tools.assign_agent_tools_api_v1_agents__agent_id__tools__tool_id__put",
    "method": "PUT",
    "path": "/api/v1/agents/{agent_id}/tools/{tool_id}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "agent_execution.run_tool_api_v1_agents__agent_id__tools__tool_id__run_post",
    "method": "POST",
    "path": "/api/v1/agents/{agent_id}/tools/{tool_id}/run",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": [
          "agentflow:agent:chat"
        ]
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "agents_1.list_agent_versions_api_v1_agents__agent_id__versions_get",
    "method": "GET",
    "path": "/api/v1/agents/{agent_id}/versions",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "agents_1.get_agent_version_api_v1_agents__agent_id__versions__revision__get",
    "method": "GET",
    "path": "/api/v1/agents/{agent_id}/versions/{revision}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "agents_1.compare_agent_version_api_v1_agents__agent_id__versions__revision__comparison_get",
    "method": "GET",
    "path": "/api/v1/agents/{agent_id}/versions/{revision}/comparison",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "agents_1.restore_agent_version_api_v1_agents__agent_id__versions__revision__restore_post",
    "method": "POST",
    "path": "/api/v1/agents/{agent_id}/versions/{revision}/restore",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "approvals.bulk_respond_to_approvals_api_v1_approvals_bulk_respond_post",
    "method": "POST",
    "path": "/api/v1/approvals/bulk-respond",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "approvals.get_approval_dashboard_summary_api_v1_approvals_dashboard_summary_get",
    "method": "GET",
    "path": "/api/v1/approvals/dashboard/summary",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "approvals.get_pending_approvals_api_v1_approvals_pending_get",
    "method": "GET",
    "path": "/api/v1/approvals/pending",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "approvals.get_tool_approval_contracts_api_v1_approvals_tool_contracts_post",
    "method": "POST",
    "path": "/api/v1/approvals/tool-contracts",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": [
          "agentflow:agent:chat"
        ]
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "approvals.get_tool_approval_stats_api_v1_approvals_tools__tool_id__stats_get",
    "method": "GET",
    "path": "/api/v1/approvals/tools/{tool_id}/stats",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "approvals.cancel_approval_api_v1_approvals__approval_id__delete",
    "method": "DELETE",
    "path": "/api/v1/approvals/{approval_id}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "approvals.get_approval_request_api_v1_approvals__approval_id__get",
    "method": "GET",
    "path": "/api/v1/approvals/{approval_id}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "approvals.respond_to_approval_api_v1_approvals__approval_id__respond_post",
    "method": "POST",
    "path": "/api/v1/approvals/{approval_id}/respond",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "artifact_types.list_artifact_types_api_v1_artifact_types_get",
    "method": "GET",
    "path": "/api/v1/artifact-types",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "artifact_types.create_artifact_type_api_v1_artifact_types_post",
    "method": "POST",
    "path": "/api/v1/artifact-types",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "artifact_types.create_artifact_type_from_draft_api_v1_artifact_types_from_draft_post",
    "method": "POST",
    "path": "/api/v1/artifact-types/from-draft",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "artifact_types.delete_artifact_type_api_v1_artifact_types__artifact_type_id__delete",
    "method": "DELETE",
    "path": "/api/v1/artifact-types/{artifact_type_id}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "artifact_types.get_artifact_type_api_v1_artifact_types__artifact_type_id__get",
    "method": "GET",
    "path": "/api/v1/artifact-types/{artifact_type_id}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "artifact_types.update_artifact_type_api_v1_artifact_types__artifact_type_id__patch",
    "method": "PATCH",
    "path": "/api/v1/artifact-types/{artifact_type_id}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "artifact_types.export_artifact_type_api_v1_artifact_types__artifact_type_id__export_get",
    "method": "GET",
    "path": "/api/v1/artifact-types/{artifact_type_id}/export",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "artifact_types_1.list_artifact_versions_api_v1_artifact_types__artifact_type_id__versions_get",
    "method": "GET",
    "path": "/api/v1/artifact-types/{artifact_type_id}/versions",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "artifact_types_1.get_artifact_version_api_v1_artifact_types__artifact_type_id__versions__revision__get",
    "method": "GET",
    "path": "/api/v1/artifact-types/{artifact_type_id}/versions/{revision}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "artifact_types_1.compare_artifact_version_api_v1_artifact_types__artifact_type_id__versions__revision__comparison_get",
    "method": "GET",
    "path": "/api/v1/artifact-types/{artifact_type_id}/versions/{revision}/comparison",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "artifact_types_1.restore_artifact_version_api_v1_artifact_types__artifact_type_id__versions__revision__restore_post",
    "method": "POST",
    "path": "/api/v1/artifact-types/{artifact_type_id}/versions/{revision}/restore",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "artifacts.refresh_artifact_viewer_api_v1_artifact_views_patch",
    "method": "PATCH",
    "path": "/api/v1/artifact-views",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "artifacts.register_artifact_viewer_api_v1_artifact_views_post",
    "method": "POST",
    "path": "/api/v1/artifact-views",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "artifacts.respond_to_view_command_api_v1_artifact_views__command_id__respond_post",
    "method": "POST",
    "path": "/api/v1/artifact-views/{command_id}/respond",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "artifacts.list_artifacts_api_v1_artifacts_get",
    "method": "GET",
    "path": "/api/v1/artifacts",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "artifacts.list_podcast_voices_route_api_v1_artifacts_podcast_episode_voices_get",
    "method": "GET",
    "path": "/api/v1/artifacts/podcast-episode/voices",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "artifacts.preview_podcast_voice_route_api_v1_artifacts_podcast_episode_voices__voice_id__preview_get",
    "method": "GET",
    "path": "/api/v1/artifacts/podcast-episode/voices/{voice_id}/preview",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "artifacts.delete_artifact_api_v1_artifacts__artifact_id__delete",
    "method": "DELETE",
    "path": "/api/v1/artifacts/{artifact_id}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "artifacts.get_artifact_api_v1_artifacts__artifact_id__get",
    "method": "GET",
    "path": "/api/v1/artifacts/{artifact_id}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "artifacts.record_artifact_action_api_v1_artifacts__artifact_id__action_post",
    "method": "POST",
    "path": "/api/v1/artifacts/{artifact_id}/action",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "artifacts.call_agent_from_artifact_api_v1_artifacts__artifact_id__call_agent_post",
    "method": "POST",
    "path": "/api/v1/artifacts/{artifact_id}/call-agent",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "artifacts.update_artifact_content_api_v1_artifacts__artifact_id__content_patch",
    "method": "PATCH",
    "path": "/api/v1/artifacts/{artifact_id}/content",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "artifacts.download_artifact_api_v1_artifacts__artifact_id__download_get",
    "method": "GET",
    "path": "/api/v1/artifacts/{artifact_id}/download",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "artifacts.regenerate_podcast_episode_audio_from_artifact_api_v1_artifacts__artifact_id__podcast_episode_regenerate_post",
    "method": "POST",
    "path": "/api/v1/artifacts/{artifact_id}/podcast-episode/regenerate",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "artifacts.update_artifact_state_api_v1_artifacts__artifact_id__state_patch",
    "method": "PATCH",
    "path": "/api/v1/artifacts/{artifact_id}/state",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "universal_attachments.list_universal_attachments_api_v1_attachments_get",
    "method": "GET",
    "path": "/api/v1/attachments",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "universal_attachments.upload_universal_attachment_api_v1_attachments_post",
    "method": "POST",
    "path": "/api/v1/attachments",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "universal_attachments.get_universal_attachment_policy_api_v1_attachments_policy_get",
    "method": "GET",
    "path": "/api/v1/attachments/policy",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "universal_attachments.delete_universal_attachment_api_v1_attachments__file_id__delete",
    "method": "DELETE",
    "path": "/api/v1/attachments/{file_id}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "universal_attachments.get_universal_attachment_details_api_v1_attachments__file_id__get",
    "method": "GET",
    "path": "/api/v1/attachments/{file_id}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "universal_attachments.get_universal_attachment_content_api_v1_attachments__file_id__content_get",
    "method": "GET",
    "path": "/api/v1/attachments/{file_id}/content",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "universal_attachments.download_universal_attachment_api_v1_attachments__file_id__download_get",
    "method": "GET",
    "path": "/api/v1/attachments/{file_id}/download",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": [
          "agentflow:conversations"
        ]
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "universal_attachments.get_universal_attachment_excerpt_api_v1_attachments__file_id__excerpt_get",
    "method": "GET",
    "path": "/api/v1/attachments/{file_id}/excerpt",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "universal_attachments.get_universal_attachment_file_metadata_api_v1_attachments__file_id__metadata_get",
    "method": "GET",
    "path": "/api/v1/attachments/{file_id}/metadata",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": [
          "agentflow:conversations"
        ]
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "auth.exchange_runtime_auth_api_v1_auth_runtime_exchange_post",
    "method": "POST",
    "path": "/api/v1/auth/runtime/exchange",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": null,
    "auth_challenge_less_401": false
  },
  {
    "operation": "auth.refresh_runtime_auth_api_v1_auth_runtime_refresh_post",
    "method": "POST",
    "path": "/api/v1/auth/runtime/refresh",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "batches.list_batches_api_v1_batches_get",
    "method": "GET",
    "path": "/api/v1/batches",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "batches.create_batch_api_v1_batches_post",
    "method": "POST",
    "path": "/api/v1/batches",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "batches.list_background_sub_agent_tasks_api_v1_batches_sub_agent_tasks_get",
    "method": "GET",
    "path": "/api/v1/batches/sub-agent-tasks",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "batches.upload_batch_file_api_v1_batches_upload_post",
    "method": "POST",
    "path": "/api/v1/batches/upload",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "batches.delete_batch_api_v1_batches__batch_id__delete",
    "method": "DELETE",
    "path": "/api/v1/batches/{batch_id}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "batches.get_batch_status_api_v1_batches__batch_id__get",
    "method": "GET",
    "path": "/api/v1/batches/{batch_id}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "batches.cancel_batch_api_v1_batches__batch_id__cancel_post",
    "method": "POST",
    "path": "/api/v1/batches/{batch_id}/cancel",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "batches.get_batch_output_api_v1_batches__batch_id__output_get",
    "method": "GET",
    "path": "/api/v1/batches/{batch_id}/output",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "batches.retry_failed_batch_items_api_v1_batches__batch_id__retry_failed_post",
    "method": "POST",
    "path": "/api/v1/batches/{batch_id}/retry-failed",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "batches.stream_batch_status_api_v1_batches__batch_id__stream_get",
    "method": "GET",
    "path": "/api/v1/batches/{batch_id}/stream",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "brand.presentation_fonts_api_v1_brand_fonts_get",
    "method": "GET",
    "path": "/api/v1/brand-fonts",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "brand.list_brand_media_api_v1_brand_media_get",
    "method": "GET",
    "path": "/api/v1/brand-media",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "brand.upload_brand_media_api_v1_brand_media__kind__post",
    "method": "POST",
    "path": "/api/v1/brand-media/{kind}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "brand.delete_brand_media_api_v1_brand_media__kind___name__delete",
    "method": "DELETE",
    "path": "/api/v1/brand-media/{kind}/{name}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "brand.get_brand_profile_endpoint_api_v1_brand_profile_get",
    "method": "GET",
    "path": "/api/v1/brand-profile",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "brand.put_brand_profile_endpoint_api_v1_brand_profile_put",
    "method": "PUT",
    "path": "/api/v1/brand-profile",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "brand.regenerate_brand_profile_endpoint_api_v1_brand_profile_regenerate_post",
    "method": "POST",
    "path": "/api/v1/brand-profile/regenerate",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "brand.reset_brand_profile_endpoint_api_v1_brand_profile_reset_post",
    "method": "POST",
    "path": "/api/v1/brand-profile/reset",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "cancellation.get_active_executions_api_v1_cancel_active_calls_get",
    "method": "GET",
    "path": "/api/v1/cancel/active-calls",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": [
          "agentflow:cancellations"
        ]
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "cancellation.cancel_all_executions_api_v1_cancel_all_post",
    "method": "POST",
    "path": "/api/v1/cancel/all",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": [
          "agentflow:cancellations"
        ]
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "cancellation.cancel_background_task_api_v1_cancel_background_task__task_id__post",
    "method": "POST",
    "path": "/api/v1/cancel/background-task/{task_id}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": [
          "agentflow:cancellations"
        ]
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "cancellation.cancel_durable_client_request_api_v1_cancel_client_request_post",
    "method": "POST",
    "path": "/api/v1/cancel/client-request",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": [
          "agentflow:cancellations"
        ]
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "cancellation.prepare_durable_client_request_api_v1_cancel_client_request_prepare_post",
    "method": "POST",
    "path": "/api/v1/cancel/client-request/prepare",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": [
          "agentflow:agent:chat"
        ]
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "cancellation.cancel_conversation_message_api_v1_cancel_conversation_message_post",
    "method": "POST",
    "path": "/api/v1/cancel/conversation-message",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": [
          "agentflow:cancellations"
        ]
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "cancellation.cancel_conversation_run_api_v1_cancel_run__run_id__post",
    "method": "POST",
    "path": "/api/v1/cancel/run/{run_id}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": [
          "agentflow:cancellations"
        ]
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "cancellation.cancel_execution_api_v1_cancel__call_id__post",
    "method": "POST",
    "path": "/api/v1/cancel/{call_id}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": [
          "agentflow:cancellations"
        ]
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "catalog.get_catalog_origin_api_v1_catalog__resource_kind___resource_id__origin_get",
    "method": "GET",
    "path": "/api/v1/catalog/{resource_kind}/{resource_id}/origin",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "connections.list_connections_api_v1_connections_get",
    "method": "GET",
    "path": "/api/v1/connections",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "connections.list_connections_needing_attention_api_v1_connections_attention_get",
    "method": "GET",
    "path": "/api/v1/connections/attention",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "connections.get_connection_availability_api_v1_connections_availability_get",
    "method": "GET",
    "path": "/api/v1/connections/availability",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "connections.start_connection_oauth_flow_api_v1_connections_oauth_flows_post",
    "method": "POST",
    "path": "/api/v1/connections/oauth-flows",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "connections.complete_connection_oauth_flow_api_v1_connections_oauth_flows__flow_id__complete_post",
    "method": "POST",
    "path": "/api/v1/connections/oauth-flows/{flow_id}/complete",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "connections_oauth.connection_oauth_callback_api_v1_connections_oauth_callback_get",
    "method": "GET",
    "path": "/api/v1/connections/oauth/callback",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": null,
    "auth_challenge_less_401": false
  },
  {
    "operation": "connections.list_connection_providers_api_v1_connections_providers_get",
    "method": "GET",
    "path": "/api/v1/connections/providers",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "connections.delete_connection_api_v1_connections__connection_id__delete",
    "method": "DELETE",
    "path": "/api/v1/connections/{connection_id}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "conversation_topics.get_topics_api_v1_conversation_topics_get",
    "method": "GET",
    "path": "/api/v1/conversation-topics",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "conversation_topics.get_analytics_api_v1_conversation_topics_analytics_get",
    "method": "GET",
    "path": "/api/v1/conversation-topics/analytics",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "conversation_topics.get_assignments_api_v1_conversation_topics_assignments_post",
    "method": "POST",
    "path": "/api/v1/conversation-topics/assignments",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "conversation_topics.create_topic_api_v1_conversation_topics_catalog_post",
    "method": "POST",
    "path": "/api/v1/conversation-topics/catalog",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "conversation_topics.update_topic_api_v1_conversation_topics_catalog__topic_id__put",
    "method": "PUT",
    "path": "/api/v1/conversation-topics/catalog/{topic_id}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "conversation_topics.update_settings_api_v1_conversation_topics_settings_put",
    "method": "PUT",
    "path": "/api/v1/conversation-topics/settings",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "conversations.list_all_conversations_api_v1_conversations_get",
    "method": "GET",
    "path": "/api/v1/conversations",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": [
          "agentflow:conversations"
        ]
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "conversations.create_conversation_api_v1_conversations_post",
    "method": "POST",
    "path": "/api/v1/conversations",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": [
          "agentflow:conversations"
        ]
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "conversations.count_conversation_inbox_api_v1_conversations_counts_get",
    "method": "GET",
    "path": "/api/v1/conversations/counts",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": [
          "agentflow:conversations"
        ]
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "conversations.search_conversations_api_v1_conversations_search_get",
    "method": "GET",
    "path": "/api/v1/conversations/search",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": [
          "agentflow:conversations"
        ]
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "conversations.list_conversation_titles_api_v1_conversations_titles_get",
    "method": "GET",
    "path": "/api/v1/conversations/titles",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": [
          "agentflow:conversations"
        ]
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "conversations.delete_conversation_api_v1_conversations__conversation_id__delete",
    "method": "DELETE",
    "path": "/api/v1/conversations/{conversation_id}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": [
          "agentflow:conversations"
        ]
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "conversations.get_conversation_api_v1_conversations__conversation_id__get",
    "method": "GET",
    "path": "/api/v1/conversations/{conversation_id}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": [
          "agentflow:conversations"
        ]
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "conversations.update_conversation_api_v1_conversations__conversation_id__patch",
    "method": "PATCH",
    "path": "/api/v1/conversations/{conversation_id}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": [
          "agentflow:conversations"
        ]
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "conversations.list_conversation_artifacts_api_v1_conversations__conversation_id__artifacts_get",
    "method": "GET",
    "path": "/api/v1/conversations/{conversation_id}/artifacts",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": [
          "agentflow:conversations"
        ]
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "conversations.dismiss_conversation_attention_api_v1_conversations__conversation_id__attention_dismiss_post",
    "method": "POST",
    "path": "/api/v1/conversations/{conversation_id}/attention/dismiss",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": [
          "agentflow:conversations"
        ]
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "conversations.get_cached_result_api_v1_conversations__conversation_id__cached_results__cache_id__get",
    "method": "GET",
    "path": "/api/v1/conversations/{conversation_id}/cached-results/{cache_id}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": [
          "agentflow:conversations"
        ]
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "conversations.get_cached_result_items_api_v1_conversations__conversation_id__cached_results__cache_id__items_get",
    "method": "GET",
    "path": "/api/v1/conversations/{conversation_id}/cached-results/{cache_id}/items",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": [
          "agentflow:conversations"
        ]
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "conversations.get_conversation_call_request_snapshot_api_v1_conversations__conversation_id__calls__call_id__request_snapshot_get",
    "method": "GET",
    "path": "/api/v1/conversations/{conversation_id}/calls/{call_id}/request-snapshot",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "conversations.stream_conversation_changes_api_v1_conversations__conversation_id__changes_stream_get",
    "method": "GET",
    "path": "/api/v1/conversations/{conversation_id}/changes/stream",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": [
          "agentflow:conversations"
        ]
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "conversations.select_compare_variant_api_v1_conversations__conversation_id__compare_select_post",
    "method": "POST",
    "path": "/api/v1/conversations/{conversation_id}/compare/select",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": [
          "agentflow:conversations"
        ]
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "conversations.get_conversation_context_usage_detail_api_v1_conversations__conversation_id__context_usage__call_id__get",
    "method": "GET",
    "path": "/api/v1/conversations/{conversation_id}/context-usage/{call_id}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": [
          "agentflow:conversations"
        ]
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "conversations.get_conversation_dataset_api_v1_conversations__conversation_id__datasets__cache_id__get",
    "method": "GET",
    "path": "/api/v1/conversations/{conversation_id}/datasets/{cache_id}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": [
          "agentflow:conversations"
        ]
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "conversations.get_conversation_goal_overview_api_v1_conversations__conversation_id__goal_get",
    "method": "GET",
    "path": "/api/v1/conversations/{conversation_id}/goal",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": [
          "agentflow:conversations"
        ]
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "conversations.update_conversation_goal_api_v1_conversations__conversation_id__goal_patch",
    "method": "PATCH",
    "path": "/api/v1/conversations/{conversation_id}/goal",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": [
          "agentflow:conversations"
        ]
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "conversations.start_conversation_goal_api_v1_conversations__conversation_id__goal_post",
    "method": "POST",
    "path": "/api/v1/conversations/{conversation_id}/goal",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": [
          "agentflow:conversations"
        ]
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "conversations.archive_conversation_goal_api_v1_conversations__conversation_id__goal_archive_post",
    "method": "POST",
    "path": "/api/v1/conversations/{conversation_id}/goal/archive",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": [
          "agentflow:conversations"
        ]
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "conversations.cancel_conversation_goal_api_v1_conversations__conversation_id__goal_cancel_post",
    "method": "POST",
    "path": "/api/v1/conversations/{conversation_id}/goal/cancel",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": [
          "agentflow:conversations"
        ]
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "conversations.check_conversation_goal_now_api_v1_conversations__conversation_id__goal_check_now_post",
    "method": "POST",
    "path": "/api/v1/conversations/{conversation_id}/goal/check-now",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": [
          "agentflow:conversations"
        ]
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "conversations.get_conversation_goal_events_api_v1_conversations__conversation_id__goal_events_get",
    "method": "GET",
    "path": "/api/v1/conversations/{conversation_id}/goal/events",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": [
          "agentflow:conversations"
        ]
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "conversations.pause_conversation_goal_api_v1_conversations__conversation_id__goal_pause_post",
    "method": "POST",
    "path": "/api/v1/conversations/{conversation_id}/goal/pause",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": [
          "agentflow:conversations"
        ]
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "conversations.reopen_conversation_goal_api_v1_conversations__conversation_id__goal_reopen_post",
    "method": "POST",
    "path": "/api/v1/conversations/{conversation_id}/goal/reopen",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": [
          "agentflow:conversations"
        ]
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "conversations.resume_conversation_goal_api_v1_conversations__conversation_id__goal_resume_post",
    "method": "POST",
    "path": "/api/v1/conversations/{conversation_id}/goal/resume",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": [
          "agentflow:conversations"
        ]
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "conversations.list_conversation_grants_api_v1_conversations__conversation_id__grants_get",
    "method": "GET",
    "path": "/api/v1/conversations/{conversation_id}/grants",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": [
          "agentflow:conversations"
        ]
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "conversations.upsert_conversation_grant_api_v1_conversations__conversation_id__grants_put",
    "method": "PUT",
    "path": "/api/v1/conversations/{conversation_id}/grants",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": [
          "agentflow:conversations"
        ]
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "conversations.revoke_conversation_grant_api_v1_conversations__conversation_id__grants__grant_id__delete",
    "method": "DELETE",
    "path": "/api/v1/conversations/{conversation_id}/grants/{grant_id}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": [
          "agentflow:conversations"
        ]
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "conversations.get_conversation_info_view_api_v1_conversations__conversation_id__info_get",
    "method": "GET",
    "path": "/api/v1/conversations/{conversation_id}/info",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": [
          "agentflow:conversations"
        ]
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "conversations.get_conversation_llm_format_api_v1_conversations__conversation_id__llm_format_get",
    "method": "GET",
    "path": "/api/v1/conversations/{conversation_id}/llm-format",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "conversations.mark_conversation_read_api_v1_conversations__conversation_id__mark_read_post",
    "method": "POST",
    "path": "/api/v1/conversations/{conversation_id}/mark-read",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": [
          "agentflow:conversations"
        ]
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "conversations.list_conversation_markers_api_v1_conversations__conversation_id__markers_get",
    "method": "GET",
    "path": "/api/v1/conversations/{conversation_id}/markers",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": [
          "agentflow:conversations"
        ]
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "conversations.resolve_conversation_marker_api_v1_conversations__conversation_id__markers__marker_id__resolve_post",
    "method": "POST",
    "path": "/api/v1/conversations/{conversation_id}/markers/{marker_id}/resolve",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": [
          "agentflow:conversations"
        ]
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "conversations.list_conversation_messages_api_v1_conversations__conversation_id__messages_get",
    "method": "GET",
    "path": "/api/v1/conversations/{conversation_id}/messages",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": [
          "agentflow:conversations"
        ]
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "conversations.add_conversation_message_api_v1_conversations__conversation_id__messages_post",
    "method": "POST",
    "path": "/api/v1/conversations/{conversation_id}/messages",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": [
          "agentflow:conversations"
        ]
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "conversations.delete_conversation_messages_from_part_api_v1_conversations__conversation_id__parts__part_id__delete",
    "method": "DELETE",
    "path": "/api/v1/conversations/{conversation_id}/parts/{part_id}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": [
          "agentflow:conversations"
        ]
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "evaluation_datasets.prepare_conversation_dataset_question_api_v1_conversations__conversation_id__parts__part_id__dataset_question_get",
    "method": "GET",
    "path": "/api/v1/conversations/{conversation_id}/parts/{part_id}/dataset-question",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "conversations.update_conversation_part_feedback_api_v1_conversations__conversation_id__parts__part_id__feedback_patch",
    "method": "PATCH",
    "path": "/api/v1/conversations/{conversation_id}/parts/{part_id}/feedback",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": [
          "agentflow:conversations"
        ]
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "conversations.list_conversation_runs_api_v1_conversations__conversation_id__runs_get",
    "method": "GET",
    "path": "/api/v1/conversations/{conversation_id}/runs",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": [
          "agentflow:conversations"
        ]
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "conversations.get_conversation_run_api_v1_conversations__conversation_id__runs__run_id__get",
    "method": "GET",
    "path": "/api/v1/conversations/{conversation_id}/runs/{run_id}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": [
          "agentflow:conversations"
        ]
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "conversations.stream_run_events_api_v1_conversations__conversation_id__runs__run_id__events_get",
    "method": "GET",
    "path": "/api/v1/conversations/{conversation_id}/runs/{run_id}/events",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": [
          "agentflow:conversations"
        ]
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "conversations.stream_conversation_updates_api_v1_conversations__conversation_id__stream_get",
    "method": "GET",
    "path": "/api/v1/conversations/{conversation_id}/stream",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": [
          "agentflow:conversations"
        ]
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "conversations.get_conversation_timeline_api_v1_conversations__conversation_id__timeline_get",
    "method": "GET",
    "path": "/api/v1/conversations/{conversation_id}/timeline",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": [
          "agentflow:conversations"
        ]
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "conversations.get_conversation_trace_view_api_v1_conversations__conversation_id__trace_get",
    "method": "GET",
    "path": "/api/v1/conversations/{conversation_id}/trace",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "agent_execution.start_conversation_turn_api_v1_conversations__conversation_id__turns_post",
    "method": "POST",
    "path": "/api/v1/conversations/{conversation_id}/turns",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": [
          "agentflow:agent:chat"
        ]
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "agent_execution.regenerate_conversation_turn_api_v1_conversations__conversation_id__turns__message_id__regenerate_post",
    "method": "POST",
    "path": "/api/v1/conversations/{conversation_id}/turns/{message_id}/regenerate",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": [
          "agentflow:agent:chat"
        ]
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "agent_execution.retry_failed_conversation_turn_api_v1_conversations__conversation_id__turns__message_id__retry_post",
    "method": "POST",
    "path": "/api/v1/conversations/{conversation_id}/turns/{message_id}/retry",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": [
          "agentflow:agent:chat"
        ]
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "decision_requests.list_decisions_api_v1_decision_requests_get",
    "method": "GET",
    "path": "/api/v1/decision-requests",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": [
          "agentflow:agent:chat"
        ]
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "decision_requests.create_decision_api_v1_decision_requests_post",
    "method": "POST",
    "path": "/api/v1/decision-requests",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": [
          "agentflow:agent:chat"
        ]
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "decision_requests.get_decision_api_v1_decision_requests__decision_id__get",
    "method": "GET",
    "path": "/api/v1/decision-requests/{decision_id}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": [
          "agentflow:agent:chat"
        ]
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "decision_requests.answer_decision_api_v1_decision_requests__decision_id__answer_post",
    "method": "POST",
    "path": "/api/v1/decision-requests/{decision_id}/answer",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": [
          "agentflow:agent:chat"
        ]
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "decision_requests.withdraw_decision_api_v1_decision_requests__decision_id__withdraw_post",
    "method": "POST",
    "path": "/api/v1/decision-requests/{decision_id}/withdraw",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": [
          "agentflow:agent:chat"
        ]
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "delegation_events.cancel_event_binding_api_v1_delegation_events_cancel_post",
    "method": "POST",
    "path": "/api/v1/delegation-events/cancel",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": [
          "agentflow:cancellations"
        ]
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "delegation_events.deliver_event_api_v1_delegation_events_deliver_post",
    "method": "POST",
    "path": "/api/v1/delegation-events/deliver",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": [
          "agentflow:agent:chat"
        ]
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "delegation_events.inspect_event_binding_api_v1_delegation_events_inspect_post",
    "method": "POST",
    "path": "/api/v1/delegation-events/inspect",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": [
          "agentflow:agent:chat"
        ]
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "documents.get_attachment_citation_text_api_v1_documents_attachment_citation_text_get",
    "method": "GET",
    "path": "/api/v1/documents/attachment-citation-text",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "documents.get_document_citation_text_api_v1_documents_citation_text_get",
    "method": "GET",
    "path": "/api/v1/documents/citation-text",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "documents.download_knowledge_base_original_api_v1_documents_download_get",
    "method": "GET",
    "path": "/api/v1/documents/download",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "documents.get_slide_preview_api_v1_documents_slide_preview_get",
    "method": "GET",
    "path": "/api/v1/documents/slide-preview",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "documents.get_document_viewer_api_v1_documents_viewer_get",
    "method": "GET",
    "path": "/api/v1/documents/viewer",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "evaluations.list_evaluation_conversations_api_v1_evals_get",
    "method": "GET",
    "path": "/api/v1/evals",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "evaluations.list_evaluation_environments_api_v1_evals_environments_get",
    "method": "GET",
    "path": "/api/v1/evals/environments",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "evaluations.evaluation_monthly_budget_api_v1_evals_monthly_budget_get",
    "method": "GET",
    "path": "/api/v1/evals/monthly-budget",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "evaluations.list_evaluation_question_sets_api_v1_evals_question_sets_get",
    "method": "GET",
    "path": "/api/v1/evals/question-sets",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "evaluations.create_evaluation_question_set_api_v1_evals_question_sets_post",
    "method": "POST",
    "path": "/api/v1/evals/question-sets",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "evaluations.page_saved_evaluation_question_sets_api_v1_evals_question_sets_page_get",
    "method": "GET",
    "path": "/api/v1/evals/question-sets/page",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "evaluations.delete_evaluation_question_set_api_v1_evals_question_sets__question_set_id__delete",
    "method": "DELETE",
    "path": "/api/v1/evals/question-sets/{question_set_id}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "evaluations.get_evaluation_question_set_api_v1_evals_question_sets__question_set_id__get",
    "method": "GET",
    "path": "/api/v1/evals/question-sets/{question_set_id}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "evaluations.replace_evaluation_question_set_api_v1_evals_question_sets__question_set_id__put",
    "method": "PUT",
    "path": "/api/v1/evals/question-sets/{question_set_id}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "evaluations.save_evaluation_question_set_item_api_v1_evals_question_sets__question_set_id__questions__item_id__put",
    "method": "PUT",
    "path": "/api/v1/evals/question-sets/{question_set_id}/questions/{item_id}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "evaluations.lookup_evaluation_request_api_v1_evals_requests__idempotency_key__get",
    "method": "GET",
    "path": "/api/v1/evals/requests/{idempotency_key}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "evaluations.cancel_evaluation_request_api_v1_evals_requests__idempotency_key__cancel_post",
    "method": "POST",
    "path": "/api/v1/evals/requests/{idempotency_key}/cancel",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "evaluations.list_evaluation_runs_api_v1_evals_runs_get",
    "method": "GET",
    "path": "/api/v1/evals/runs",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "evaluations.create_evaluation_run_api_v1_evals_runs_post",
    "method": "POST",
    "path": "/api/v1/evals/runs",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "evaluations.page_evaluation_runs_api_v1_evals_runs_page_get",
    "method": "GET",
    "path": "/api/v1/evals/runs/page",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "evaluations.preflight_evaluation_run_api_v1_evals_runs_preflight_post",
    "method": "POST",
    "path": "/api/v1/evals/runs/preflight",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "evaluations.get_evaluation_run_api_v1_evals_runs__run_id__get",
    "method": "GET",
    "path": "/api/v1/evals/runs/{run_id}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "agent_lab_evaluations.improve_evaluation_in_lab_api_v1_evals_runs__run_id__attempts__attempt_id__lab_post",
    "method": "POST",
    "path": "/api/v1/evals/runs/{run_id}/attempts/{attempt_id}/lab",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "evaluations.cancel_evaluation_run_api_v1_evals_runs__run_id__cancel_post",
    "method": "POST",
    "path": "/api/v1/evals/runs/{run_id}/cancel",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "evaluations.rerun_evaluation_candidate_attempt_api_v1_evals_runs__run_id__candidate_attempts__attempt_id__rerun_post",
    "method": "POST",
    "path": "/api/v1/evals/runs/{run_id}/candidate-attempts/{attempt_id}/rerun",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "evaluations.adopt_evaluation_configuration_api_v1_evals_runs__run_id__configurations__candidate_position__adopt_post",
    "method": "POST",
    "path": "/api/v1/evals/runs/{run_id}/configurations/{candidate_position}/adopt",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "evaluations.apply_evaluation_configuration_api_v1_evals_runs__run_id__configurations__candidate_position__apply_post",
    "method": "POST",
    "path": "/api/v1/evals/runs/{run_id}/configurations/{candidate_position}/apply",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "evaluations.validate_evaluation_configuration_api_v1_evals_runs__run_id__configurations__candidate_position__validate_post",
    "method": "POST",
    "path": "/api/v1/evals/runs/{run_id}/configurations/{candidate_position}/validate",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "evaluations.review_judge_attempt_api_v1_evals_runs__run_id__judge_attempts__attempt_id__review_put",
    "method": "PUT",
    "path": "/api/v1/evals/runs/{run_id}/judge-attempts/{attempt_id}/review",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "evaluations.rerun_evaluation_judge_attempt_api_v1_evals_runs__run_id__judge_attempts__judge_attempt_id__rerun_post",
    "method": "POST",
    "path": "/api/v1/evals/runs/{run_id}/judge-attempts/{judge_attempt_id}/rerun",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "evaluations.show_judge_calibration_api_v1_evals_runs__run_id__judge_calibration_get",
    "method": "GET",
    "path": "/api/v1/evals/runs/{run_id}/judge-calibration",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "evaluations.save_judge_holdout_api_v1_evals_runs__run_id__judge_holdout_post",
    "method": "POST",
    "path": "/api/v1/evals/runs/{run_id}/judge-holdout",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "evaluations.list_judge_reviews_api_v1_evals_runs__run_id__judge_reviews_get",
    "method": "GET",
    "path": "/api/v1/evals/runs/{run_id}/judge-reviews",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "evaluations.rerun_evaluation_question_api_v1_evals_runs__run_id__questions__question_id__rerun_post",
    "method": "POST",
    "path": "/api/v1/evals/runs/{run_id}/questions/{question_id}/rerun",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "evaluations.rejudge_evaluation_attempts_api_v1_evals_runs__run_id__rejudge_post",
    "method": "POST",
    "path": "/api/v1/evals/runs/{run_id}/rejudge",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "evaluations.preflight_evaluation_rejudge_api_v1_evals_runs__run_id__rejudge_preflight_post",
    "method": "POST",
    "path": "/api/v1/evals/runs/{run_id}/rejudge/preflight",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "evaluations.get_evaluation_run_report_api_v1_evals_runs__run_id__report_get",
    "method": "GET",
    "path": "/api/v1/evals/runs/{run_id}/report",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "evaluations.rerun_failed_evaluation_attempts_api_v1_evals_runs__run_id__rerun_failed_post",
    "method": "POST",
    "path": "/api/v1/evals/runs/{run_id}/rerun-failed",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "evaluations.preflight_evaluation_rerun_failed_api_v1_evals_runs__run_id__rerun_failed_preflight_post",
    "method": "POST",
    "path": "/api/v1/evals/runs/{run_id}/rerun-failed/preflight",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "evaluations.create_review_set_api_v1_evals_runs__run_id__review_set_post",
    "method": "POST",
    "path": "/api/v1/evals/runs/{run_id}/review-set",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "evaluations.chat_with_agent_for_eval_api_v1_evals__agent_id__chat_post",
    "method": "POST",
    "path": "/api/v1/evals/{agent_id}/chat",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "meta.get_product_features_api_v1_features_get",
    "method": "GET",
    "path": "/api/v1/features",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "files.upload_file_api_v1_files_post",
    "method": "POST",
    "path": "/api/v1/files",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "guardrails.list_guardrails_api_v1_guardrails_get",
    "method": "GET",
    "path": "/api/v1/guardrails",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "guardrails.post_guardrail_api_v1_guardrails_post",
    "method": "POST",
    "path": "/api/v1/guardrails",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "resource_drafts.create_guardrail_from_draft_api_v1_guardrails_from_draft_post",
    "method": "POST",
    "path": "/api/v1/guardrails/from-draft",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "guardrails.get_guardrail_models_api_v1_guardrails_models_get",
    "method": "GET",
    "path": "/api/v1/guardrails/models",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "guardrails.remove_guardrail_api_v1_guardrails__guardrail_id__delete",
    "method": "DELETE",
    "path": "/api/v1/guardrails/{guardrail_id}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "guardrails.get_guardrail_api_v1_guardrails__guardrail_id__get",
    "method": "GET",
    "path": "/api/v1/guardrails/{guardrail_id}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "guardrails.update_guardrail_api_v1_guardrails__guardrail_id__patch",
    "method": "PATCH",
    "path": "/api/v1/guardrails/{guardrail_id}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "icons.list_icons_api_v1_icons_get",
    "method": "GET",
    "path": "/api/v1/icons",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "icons.upload_icon_api_v1_icons_post",
    "method": "POST",
    "path": "/api/v1/icons",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "icons.delete_icon_api_v1_icons__asset_id__delete",
    "method": "DELETE",
    "path": "/api/v1/icons/{asset_id}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "icons.rename_icon_api_v1_icons__asset_id__patch",
    "method": "PATCH",
    "path": "/api/v1/icons/{asset_id}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "icons.get_icon_image_api_v1_icons__asset_id__image_get",
    "method": "GET",
    "path": "/api/v1/icons/{asset_id}/image",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "integration_actions.dismiss_action_api_v1_integration_actions__request_id__dismiss_post",
    "method": "POST",
    "path": "/api/v1/integration-actions/{request_id}/dismiss",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "integrations.retry_card_action_api_v1_integration_actions__request_id__entries__entry_id__actions_retry_post",
    "method": "POST",
    "path": "/api/v1/integration-actions/{request_id}/entries/{entry_id}/actions/retry",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "integrations.complete_action_api_v1_integration_actions__request_id__entries__entry_id__complete_post",
    "method": "POST",
    "path": "/api/v1/integration-actions/{request_id}/entries/{entry_id}/complete",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "integrations.stop_action_api_v1_integration_actions__request_id__stop_post",
    "method": "POST",
    "path": "/api/v1/integration-actions/{request_id}/stop",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "integrations.list_integrations_api_v1_integrations_get",
    "method": "GET",
    "path": "/api/v1/integrations",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "integrations.create_custom_api_integration_api_v1_integrations_post",
    "method": "POST",
    "path": "/api/v1/integrations",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "integrations.delete_integration_api_v1_integrations__integration_id__delete",
    "method": "DELETE",
    "path": "/api/v1/integrations/{integration_id}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "integrations.get_integration_api_v1_integrations__integration_id__get",
    "method": "GET",
    "path": "/api/v1/integrations/{integration_id}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "integrations.update_custom_api_integration_api_v1_integrations__integration_id__patch",
    "method": "PATCH",
    "path": "/api/v1/integrations/{integration_id}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "integrations.save_integration_api_v1_integrations__integration_id__put",
    "method": "PUT",
    "path": "/api/v1/integrations/{integration_id}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "integrations.install_integration_api_v1_integrations__integration_id__install_post",
    "method": "POST",
    "path": "/api/v1/integrations/{integration_id}/install",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "integrations.replace_custom_api_operations_api_v1_integrations__integration_id__operations_put",
    "method": "PUT",
    "path": "/api/v1/integrations/{integration_id}/operations",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "integrations.test_integration_api_v1_integrations__integration_id__test_post",
    "method": "POST",
    "path": "/api/v1/integrations/{integration_id}/test",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "knowledge_bases.list_knowledge_bases_api_v1_knowledge_bases_get",
    "method": "GET",
    "path": "/api/v1/knowledge-bases",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "knowledge_bases.create_kb_from_files_api_v1_knowledge_bases_post",
    "method": "POST",
    "path": "/api/v1/knowledge-bases",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "knowledge_bases.get_knowledge_base_deletion_api_v1_knowledge_bases_deletions__deletion_id__get",
    "method": "GET",
    "path": "/api/v1/knowledge-bases/deletions/{deletion_id}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "resource_drafts.create_knowledge_base_from_draft_api_v1_knowledge_bases_from_draft_post",
    "method": "POST",
    "path": "/api/v1/knowledge-bases/from-draft",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "knowledge_bases.create_kb_from_url_api_v1_knowledge_bases_from_url_post",
    "method": "POST",
    "path": "/api/v1/knowledge-bases/from-url",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "knowledge_bases.get_multiple_kb_metadata_schema_api_v1_knowledge_bases_metadata_schema_post",
    "method": "POST",
    "path": "/api/v1/knowledge-bases/metadata-schema",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "knowledge_bases.preview_knowledge_base_api_v1_knowledge_bases_preview_post",
    "method": "POST",
    "path": "/api/v1/knowledge-bases/preview",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "knowledge_bases.search_multiple_knowledge_bases_api_v1_knowledge_bases_search_post",
    "method": "POST",
    "path": "/api/v1/knowledge-bases/search",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "knowledge_bases.list_knowledge_base_templates_api_v1_knowledge_bases_templates_get",
    "method": "GET",
    "path": "/api/v1/knowledge-bases/templates",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "knowledge_bases.preview_website_knowledge_base_api_v1_knowledge_bases_website_preview_post",
    "method": "POST",
    "path": "/api/v1/knowledge-bases/website-preview",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "knowledge_bases.delete_knowledge_base_api_v1_knowledge_bases__knowledge_base_id__delete",
    "method": "DELETE",
    "path": "/api/v1/knowledge-bases/{knowledge_base_id}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "knowledge_bases.get_knowledge_base_api_v1_knowledge_bases__knowledge_base_id__get",
    "method": "GET",
    "path": "/api/v1/knowledge-bases/{knowledge_base_id}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "knowledge_bases.update_knowledge_base_api_v1_knowledge_bases__knowledge_base_id__patch",
    "method": "PATCH",
    "path": "/api/v1/knowledge-bases/{knowledge_base_id}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "knowledge_bases.get_chunk_details_api_v1_knowledge_bases__knowledge_base_id__chunks__chunk_id__get",
    "method": "GET",
    "path": "/api/v1/knowledge-bases/{knowledge_base_id}/chunks/{chunk_id}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "knowledge_bases.browse_kb_content_api_v1_knowledge_bases__knowledge_base_id__content_get",
    "method": "GET",
    "path": "/api/v1/knowledge-bases/{knowledge_base_id}/content",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "knowledge_bases.list_kb_documents_api_v1_knowledge_bases__knowledge_base_id__documents_get",
    "method": "GET",
    "path": "/api/v1/knowledge-bases/{knowledge_base_id}/documents",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "knowledge_bases.upload_kb_documents_api_v1_knowledge_bases__knowledge_base_id__documents_post",
    "method": "POST",
    "path": "/api/v1/knowledge-bases/{knowledge_base_id}/documents",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "knowledge_bases.list_kb_files_api_v1_knowledge_bases__knowledge_base_id__files_get",
    "method": "GET",
    "path": "/api/v1/knowledge-bases/{knowledge_base_id}/files",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "knowledge_bases.get_kb_metadata_schema_api_v1_knowledge_bases__knowledge_base_id__metadata_schema_get",
    "method": "GET",
    "path": "/api/v1/knowledge-bases/{knowledge_base_id}/metadata-schema",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "knowledge_bases.refresh_knowledge_base_api_v1_knowledge_bases__knowledge_base_id__refresh_post",
    "method": "POST",
    "path": "/api/v1/knowledge-bases/{knowledge_base_id}/refresh",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "knowledge_bases.reindex_knowledge_base_api_v1_knowledge_bases__knowledge_base_id__reindex_post",
    "method": "POST",
    "path": "/api/v1/knowledge-bases/{knowledge_base_id}/reindex",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "knowledge_bases.search_knowledge_base_api_v1_knowledge_bases__knowledge_base_id__search_post",
    "method": "POST",
    "path": "/api/v1/knowledge-bases/{knowledge_base_id}/search",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "knowledge_bases.list_knowledge_base_sources_api_v1_knowledge_bases__knowledge_base_id__sources_get",
    "method": "GET",
    "path": "/api/v1/knowledge-bases/{knowledge_base_id}/sources",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "knowledge_bases.retry_failed_sources_api_v1_knowledge_bases__knowledge_base_id__sources_retry_post",
    "method": "POST",
    "path": "/api/v1/knowledge-bases/{knowledge_base_id}/sources/retry",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "knowledge_bases.remove_retained_source_api_v1_knowledge_bases__knowledge_base_id__sources__document_id__delete",
    "method": "DELETE",
    "path": "/api/v1/knowledge-bases/{knowledge_base_id}/sources/{document_id}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "llm.autocomplete_prompt_api_v1_llm_autocomplete_post",
    "method": "POST",
    "path": "/api/v1/llm/autocomplete",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "llm.llm_chat_api_v1_llm_chat_post",
    "method": "POST",
    "path": "/api/v1/llm/chat",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": [
          "agentflow:agent:chat"
        ]
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "llm.get_llm_configurations_api_v1_llm_config_get",
    "method": "GET",
    "path": "/api/v1/llm/config",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "llm.save_llm_configuration_api_v1_llm_config_post",
    "method": "POST",
    "path": "/api/v1/llm/config",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "llm.set_llm_model_availability_api_v1_llm_config_availability_put",
    "method": "PUT",
    "path": "/api/v1/llm/config/availability",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "llm.set_llm_council_default_api_v1_llm_config_council_default_put",
    "method": "PUT",
    "path": "/api/v1/llm/config/council-default",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "llm.set_decision_default_api_v1_llm_config_decision_default_put",
    "method": "PUT",
    "path": "/api/v1/llm/config/decision-default",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "llm.set_llm_default_model_api_v1_llm_config_default_model_put",
    "method": "PUT",
    "path": "/api/v1/llm/config/default-model",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "llm.set_llm_embedding_model_availability_api_v1_llm_config_embedding_availability_put",
    "method": "PUT",
    "path": "/api/v1/llm/config/embedding-availability",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "llm.set_llm_helper_models_api_v1_llm_config_helper_models_put",
    "method": "PUT",
    "path": "/api/v1/llm/config/helper-models",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "llm.set_llm_image_generation_default_api_v1_llm_config_image_generation_default_put",
    "method": "PUT",
    "path": "/api/v1/llm/config/image-generation-default",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "llm.set_llm_key_mode_api_v1_llm_config_mode_put",
    "method": "PUT",
    "path": "/api/v1/llm/config/mode",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "llm.get_llm_model_options_api_v1_llm_config_model_options_get",
    "method": "GET",
    "path": "/api/v1/llm/config/model-options",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "llm.discover_llm_model_options_api_v1_llm_config_model_options_discover_post",
    "method": "POST",
    "path": "/api/v1/llm/config/model-options/discover",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "llm.get_pdf_vision_settings_api_v1_llm_config_pdf_vision_get",
    "method": "GET",
    "path": "/api/v1/llm/config/pdf-vision",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "llm.set_pdf_vision_settings_api_v1_llm_config_pdf_vision_put",
    "method": "PUT",
    "path": "/api/v1/llm/config/pdf-vision",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "llm.test_api_key_api_v1_llm_config_test_key_post",
    "method": "POST",
    "path": "/api/v1/llm/config/test-key",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "llm.delete_llm_configuration_api_v1_llm_config__config_uuid__delete",
    "method": "DELETE",
    "path": "/api/v1/llm/config/{config_uuid}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "decisions.evaluate_decisions_api_v1_llm_decisions_post",
    "method": "POST",
    "path": "/api/v1/llm/decisions",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": [
          "agentflow:agent:chat"
        ]
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "decisions.get_decision_request_api_v1_llm_decisions_requests__request_id__get",
    "method": "GET",
    "path": "/api/v1/llm/decisions/requests/{request_id}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": [
          "agentflow:agent:chat"
        ]
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "decisions.stop_decision_request_api_v1_llm_decisions_requests__request_id__cancel_post",
    "method": "POST",
    "path": "/api/v1/llm/decisions/requests/{request_id}/cancel",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": [
          "agentflow:agent:chat"
        ]
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "decisions.get_decisions_api_v1_llm_decisions__job_id__get",
    "method": "GET",
    "path": "/api/v1/llm/decisions/{job_id}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": [
          "agentflow:agent:chat"
        ]
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "decisions.cancel_decisions_api_v1_llm_decisions__job_id__cancel_post",
    "method": "POST",
    "path": "/api/v1/llm/decisions/{job_id}/cancel",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": [
          "agentflow:agent:chat"
        ]
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "decisions.retry_decision_items_api_v1_llm_decisions__job_id__retry_post",
    "method": "POST",
    "path": "/api/v1/llm/decisions/{job_id}/retry",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": [
          "agentflow:agent:chat"
        ]
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "llm.follow_up_suggestions_api_v1_llm_follow_up_suggestions_post",
    "method": "POST",
    "path": "/api/v1/llm/follow-up-suggestions",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "llm.get_model_access_settings_api_v1_llm_model_access_get",
    "method": "GET",
    "path": "/api/v1/llm/model-access",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "llm.llm_recommend_api_v1_llm_recommend_post",
    "method": "POST",
    "path": "/api/v1/llm/recommend",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "mcp_connections.list_mcp_connections_api_v1_mcp_connections_get",
    "method": "GET",
    "path": "/api/v1/mcp-connections",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "mcp_servers.list_mcp_servers_api_v1_mcp_servers_get",
    "method": "GET",
    "path": "/api/v1/mcp-servers",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "mcp_servers.create_mcp_server_api_v1_mcp_servers_post",
    "method": "POST",
    "path": "/api/v1/mcp-servers",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "mcp_servers.list_mcp_catalog_api_v1_mcp_servers_catalog_get",
    "method": "GET",
    "path": "/api/v1/mcp-servers/catalog",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "mcp_servers.install_mcp_catalog_entry_api_v1_mcp_servers_catalog__catalog_id__install_post",
    "method": "POST",
    "path": "/api/v1/mcp-servers/catalog/{catalog_id}/install",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "mcp_servers.probe_mcp_server_api_v1_mcp_servers_probe_post",
    "method": "POST",
    "path": "/api/v1/mcp-servers/probe",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "mcp_servers.delete_mcp_server_api_v1_mcp_servers__mcp_server_id__delete",
    "method": "DELETE",
    "path": "/api/v1/mcp-servers/{mcp_server_id}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "mcp_servers.get_mcp_server_api_v1_mcp_servers__mcp_server_id__get",
    "method": "GET",
    "path": "/api/v1/mcp-servers/{mcp_server_id}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "mcp_servers.update_mcp_server_api_v1_mcp_servers__mcp_server_id__patch",
    "method": "PATCH",
    "path": "/api/v1/mcp-servers/{mcp_server_id}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "mcp_servers.list_mcp_credentials_api_v1_mcp_servers__mcp_server_id__credentials_get",
    "method": "GET",
    "path": "/api/v1/mcp-servers/{mcp_server_id}/credentials",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "mcp_servers.upsert_mcp_credential_api_v1_mcp_servers__mcp_server_id__credentials_post",
    "method": "POST",
    "path": "/api/v1/mcp-servers/{mcp_server_id}/credentials",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "mcp_servers.list_self_mcp_credentials_api_v1_mcp_servers__mcp_server_id__credentials_self_get",
    "method": "GET",
    "path": "/api/v1/mcp-servers/{mcp_server_id}/credentials/self",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "mcp_servers.delete_mcp_credential_api_v1_mcp_servers__mcp_server_id__credentials__credential_id__delete",
    "method": "DELETE",
    "path": "/api/v1/mcp-servers/{mcp_server_id}/credentials/{credential_id}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "mcp_servers.import_mcp_tool_api_v1_mcp_servers__mcp_server_id__import_tools_post",
    "method": "POST",
    "path": "/api/v1/mcp-servers/{mcp_server_id}/import-tools",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "mcp_servers.start_mcp_oauth_flow_api_v1_mcp_servers__mcp_server_id__oauth_flows_post",
    "method": "POST",
    "path": "/api/v1/mcp-servers/{mcp_server_id}/oauth-flows",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "mcp_servers.get_mcp_oauth_flow_api_v1_mcp_servers__mcp_server_id__oauth_flows__flow_id__get",
    "method": "GET",
    "path": "/api/v1/mcp-servers/{mcp_server_id}/oauth-flows/{flow_id}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "mcp_servers.complete_mcp_oauth_flow_api_v1_mcp_servers__mcp_server_id__oauth_flows__flow_id__complete_post",
    "method": "POST",
    "path": "/api/v1/mcp-servers/{mcp_server_id}/oauth-flows/{flow_id}/complete",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "mcp_servers.test_mcp_server_api_v1_mcp_servers__mcp_server_id__test_post",
    "method": "POST",
    "path": "/api/v1/mcp-servers/{mcp_server_id}/test",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "mcp_servers.list_reviews_api_v1_mcp_servers__server_id__catalog_reviews_get",
    "method": "GET",
    "path": "/api/v1/mcp-servers/{server_id}/catalog-reviews",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "mcp_servers.approve_review_api_v1_mcp_servers__server_id__catalog_reviews__tool_id__approve_post",
    "method": "POST",
    "path": "/api/v1/mcp-servers/{server_id}/catalog-reviews/{tool_id}/approve",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "integration_actions.update_mcp_directory_settings_api_v1_mcp_servers__server_id__directory_patch",
    "method": "PATCH",
    "path": "/api/v1/mcp-servers/{server_id}/directory",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "mcp_oauth.complete_direct_mcp_oauth_callback_api_v1_mcp_oauth_callback_get",
    "method": "GET",
    "path": "/api/v1/mcp/oauth/callback",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": null,
    "auth_challenge_less_401": false
  },
  {
    "operation": "mcp_oauth.mcp_oauth_client_metadata_api_v1_mcp_oauth_client_metadata_get",
    "method": "GET",
    "path": "/api/v1/mcp/oauth/client-metadata",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": null,
    "auth_challenge_less_401": false
  },
  {
    "operation": "memory.list_memories_api_v1_memories_get",
    "method": "GET",
    "path": "/api/v1/memories",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "memory.create_memory_endpoint_api_v1_memories_post",
    "method": "POST",
    "path": "/api/v1/memories",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "memory.delete_memory_endpoint_api_v1_memories__memory_id__delete",
    "method": "DELETE",
    "path": "/api/v1/memories/{memory_id}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "memory.get_memory_endpoint_api_v1_memories__memory_id__get",
    "method": "GET",
    "path": "/api/v1/memories/{memory_id}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "memory.update_memory_endpoint_api_v1_memories__memory_id__patch",
    "method": "PATCH",
    "path": "/api/v1/memories/{memory_id}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "mention_types.list_mention_type_catalog_api_v1_mention_types_get",
    "method": "GET",
    "path": "/api/v1/mention-types",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "mention_types.create_mention_type_api_v1_mention_types_post",
    "method": "POST",
    "path": "/api/v1/mention-types",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "mention_types.list_mention_data_objects_api_v1_mention_types_data_objects_get",
    "method": "GET",
    "path": "/api/v1/mention-types/data-objects",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "mention_types.preview_mention_data_object_api_v1_mention_types_data_objects_preview_post",
    "method": "POST",
    "path": "/api/v1/mention-types/data-objects/preview",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "mention_types.get_mention_type_editor_options_api_v1_mention_types_editor_options_get",
    "method": "GET",
    "path": "/api/v1/mention-types/editor-options",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "mention_types.list_mention_type_providers_api_v1_mention_types_providers_get",
    "method": "GET",
    "path": "/api/v1/mention-types/providers",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "mention_types.delete_mention_type_api_v1_mention_types__mention_type_id__delete",
    "method": "DELETE",
    "path": "/api/v1/mention-types/{mention_type_id}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "mention_types.get_mention_type_detail_api_v1_mention_types__mention_type_id__get",
    "method": "GET",
    "path": "/api/v1/mention-types/{mention_type_id}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "mention_types.update_mention_type_api_v1_mention_types__mention_type_id__patch",
    "method": "PATCH",
    "path": "/api/v1/mention-types/{mention_type_id}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "mention_types.search_mention_type_options_api_v1_mention_types__mention_type_id__search_get",
    "method": "GET",
    "path": "/api/v1/mention-types/{mention_type_id}/search",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "mention_types.mention_hover_api_v1_mentions_hover_post",
    "method": "POST",
    "path": "/api/v1/mentions/hover",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "mention_types.resolve_mentions_api_v1_mentions_resolve_post",
    "method": "POST",
    "path": "/api/v1/mentions/resolve",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "meta.list_available_models_api_v1_models_get",
    "method": "GET",
    "path": "/api/v1/models",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "prompt_blocks.list_prompt_blocks_api_v1_prompt_blocks_get",
    "method": "GET",
    "path": "/api/v1/prompt-blocks",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "prompt_blocks.create_prompt_block_api_v1_prompt_blocks_post",
    "method": "POST",
    "path": "/api/v1/prompt-blocks",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "prompt_blocks.delete_prompt_block_api_v1_prompt_blocks__prompt_block_id__delete",
    "method": "DELETE",
    "path": "/api/v1/prompt-blocks/{prompt_block_id}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "prompt_blocks.get_prompt_block_api_v1_prompt_blocks__prompt_block_id__get",
    "method": "GET",
    "path": "/api/v1/prompt-blocks/{prompt_block_id}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "prompt_blocks.update_prompt_block_api_v1_prompt_blocks__prompt_block_id__patch",
    "method": "PATCH",
    "path": "/api/v1/prompt-blocks/{prompt_block_id}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "prompt_blocks.export_prompt_block_api_v1_prompt_blocks__prompt_block_id__export_get",
    "method": "GET",
    "path": "/api/v1/prompt-blocks/{prompt_block_id}/export",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "prompt_blocks.get_prompt_block_impact_api_v1_prompt_blocks__prompt_block_id__impact_get",
    "method": "GET",
    "path": "/api/v1/prompt-blocks/{prompt_block_id}/impact",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "prompt_blocks.invalidate_prompt_block_api_v1_prompt_blocks__prompt_block_id__invalidate_cache_post",
    "method": "POST",
    "path": "/api/v1/prompt-blocks/{prompt_block_id}/invalidate-cache",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "prompt_blocks.preview_prompt_block_api_v1_prompt_blocks__prompt_block_id__preview_post",
    "method": "POST",
    "path": "/api/v1/prompt-blocks/{prompt_block_id}/preview",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "prompt_blocks.revert_prompt_block_override_api_v1_prompt_blocks__prompt_block_id__revert_post",
    "method": "POST",
    "path": "/api/v1/prompt-blocks/{prompt_block_id}/revert",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "prompt_blocks.list_prompt_versions_api_v1_prompt_blocks__prompt_block_id__versions_get",
    "method": "GET",
    "path": "/api/v1/prompt-blocks/{prompt_block_id}/versions",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "prompt_blocks.get_prompt_version_api_v1_prompt_blocks__prompt_block_id__versions__revision__get",
    "method": "GET",
    "path": "/api/v1/prompt-blocks/{prompt_block_id}/versions/{revision}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "prompt_blocks.compare_prompt_version_api_v1_prompt_blocks__prompt_block_id__versions__revision__comparison_get",
    "method": "GET",
    "path": "/api/v1/prompt-blocks/{prompt_block_id}/versions/{revision}/comparison",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "prompt_blocks.restore_prompt_version_api_v1_prompt_blocks__prompt_block_id__versions__revision__restore_post",
    "method": "POST",
    "path": "/api/v1/prompt-blocks/{prompt_block_id}/versions/{revision}/restore",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "questions.respond_to_question_api_v1_questions__question_id__respond_post",
    "method": "POST",
    "path": "/api/v1/questions/{question_id}/respond",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "runs.cancel_durable_client_request_api_v1_runs_client_request_cancel_post",
    "method": "POST",
    "path": "/api/v1/runs/client-request/cancel",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": [
          "agentflow:cancellations"
        ]
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "runs.prepare_durable_client_request_api_v1_runs_client_request_prepare_post",
    "method": "POST",
    "path": "/api/v1/runs/client-request/prepare",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": [
          "agentflow:agent:chat"
        ]
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "runs.get_run_api_v1_runs__run_id__get",
    "method": "GET",
    "path": "/api/v1/runs/{run_id}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": [
          "agentflow:conversations"
        ]
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "runs.cancel_conversation_run_api_v1_runs__run_id__cancel_post",
    "method": "POST",
    "path": "/api/v1/runs/{run_id}/cancel",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": [
          "agentflow:cancellations"
        ]
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "runs.get_run_events_api_v1_runs__run_id__events_get",
    "method": "GET",
    "path": "/api/v1/runs/{run_id}/events",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": [
          "agentflow:conversations"
        ]
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "access.list_member_scopes_api_v1_scopes_get",
    "method": "GET",
    "path": "/api/v1/scopes",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "scopes.list_session_scope_options_api_v1_scopes_options_get",
    "method": "GET",
    "path": "/api/v1/scopes/options",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "settings.get_settings_api_v1_settings_get",
    "method": "GET",
    "path": "/api/v1/settings",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "settings.update_settings_api_v1_settings_patch",
    "method": "PATCH",
    "path": "/api/v1/settings",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "settings.get_default_settings_api_v1_settings_defaults_get",
    "method": "GET",
    "path": "/api/v1/settings/defaults",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": null,
    "auth_challenge_less_401": false
  },
  {
    "operation": "settings.reset_settings_api_v1_settings_reset_post",
    "method": "POST",
    "path": "/api/v1/settings/reset",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "skills.list_catalog_skills_api_v1_skills_get",
    "method": "GET",
    "path": "/api/v1/skills",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "skills.create_skill_api_v1_skills_post",
    "method": "POST",
    "path": "/api/v1/skills",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "skills.get_skill_preview_api_v1_skills_drafts__draft_id__preview_get",
    "method": "GET",
    "path": "/api/v1/skills/drafts/{draft_id}/preview",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "skills.start_skill_preview_api_v1_skills_drafts__draft_id__preview_post",
    "method": "POST",
    "path": "/api/v1/skills/drafts/{draft_id}/preview",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "skills.create_skill_from_draft_api_v1_skills_from_draft_post",
    "method": "POST",
    "path": "/api/v1/skills/from-draft",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "skills.preview_skill_api_v1_skills_preview_post",
    "method": "POST",
    "path": "/api/v1/skills/preview",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "skills.review_skill_api_v1_skills_review_post",
    "method": "POST",
    "path": "/api/v1/skills/review",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "skills.delete_skill_api_v1_skills__skill_id__delete",
    "method": "DELETE",
    "path": "/api/v1/skills/{skill_id}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "skills.get_skill_detail_api_v1_skills__skill_id__get",
    "method": "GET",
    "path": "/api/v1/skills/{skill_id}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "skills.update_skill_api_v1_skills__skill_id__patch",
    "method": "PATCH",
    "path": "/api/v1/skills/{skill_id}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "skills.export_skill_api_v1_skills__skill_id__export_get",
    "method": "GET",
    "path": "/api/v1/skills/{skill_id}/export",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "skills.get_skill_file_api_v1_skills__skill_id__files__file_path__get",
    "method": "GET",
    "path": "/api/v1/skills/{skill_id}/files/{file_path}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "skills.preview_skill_grants_api_v1_skills__skill_id__tool_grants_preview_post",
    "method": "POST",
    "path": "/api/v1/skills/{skill_id}/tool-grants/preview",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "skills.list_skill_versions_api_v1_skills__skill_id__versions_get",
    "method": "GET",
    "path": "/api/v1/skills/{skill_id}/versions",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "skills.get_skill_version_api_v1_skills__skill_id__versions__revision__get",
    "method": "GET",
    "path": "/api/v1/skills/{skill_id}/versions/{revision}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "skills.compare_skill_version_api_v1_skills__skill_id__versions__revision__comparison_get",
    "method": "GET",
    "path": "/api/v1/skills/{skill_id}/versions/{revision}/comparison",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "skills.restore_skill_version_api_v1_skills__skill_id__versions__revision__restore_post",
    "method": "POST",
    "path": "/api/v1/skills/{skill_id}/versions/{revision}/restore",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "slack.receive_slack_event_api_v1_slack_events_post",
    "method": "POST",
    "path": "/api/v1/slack/events",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": null,
    "auth_challenge_less_401": false
  },
  {
    "operation": "slack.receive_slack_interactivity_api_v1_slack_interactivity_post",
    "method": "POST",
    "path": "/api/v1/slack/interactivity",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": null,
    "auth_challenge_less_401": false
  },
  {
    "operation": "slack.receive_tenant_slack_command_api_v1_slack_tenants__tenant_id__commands_post",
    "method": "POST",
    "path": "/api/v1/slack/tenants/{tenant_id}/commands",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": null,
    "auth_challenge_less_401": false
  },
  {
    "operation": "slack.receive_tenant_slack_event_api_v1_slack_tenants__tenant_id__events_post",
    "method": "POST",
    "path": "/api/v1/slack/tenants/{tenant_id}/events",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": null,
    "auth_challenge_less_401": false
  },
  {
    "operation": "slack.receive_tenant_slack_interactivity_api_v1_slack_tenants__tenant_id__interactivity_post",
    "method": "POST",
    "path": "/api/v1/slack/tenants/{tenant_id}/interactivity",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": null,
    "auth_challenge_less_401": false
  },
  {
    "operation": "slack_user_link.get_current_slack_user_links_api_v1_slack_user_link_get",
    "method": "GET",
    "path": "/api/v1/slack/user-link",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "slack_user_link.complete_slack_user_link_api_v1_slack_user_link_oauth_complete_post",
    "method": "POST",
    "path": "/api/v1/slack/user-link/oauth/complete",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "slack_user_link.start_slack_user_link_api_v1_slack_user_link_oauth_start_post",
    "method": "POST",
    "path": "/api/v1/slack/user-link/oauth/start",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "slack_user_link.unlink_current_slack_user_api_v1_slack_user_link__slack_team_id__delete",
    "method": "DELETE",
    "path": "/api/v1/slack/user-link/{slack_team_id}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "teams.get_bots_api_v1_teams_bots_get",
    "method": "GET",
    "path": "/api/v1/teams/bots",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "teams.put_bot_api_v1_teams_bots_post",
    "method": "POST",
    "path": "/api/v1/teams/bots",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "teams.connect_account_api_v1_teams_bots__bot_id__connect_account_post",
    "method": "POST",
    "path": "/api/v1/teams/bots/{bot_id}/connect-account",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "tenant.get_tenant_brand_assets_api_v1_tenant_brand_assets_get",
    "method": "GET",
    "path": "/api/v1/tenant/brand-assets",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "tenant.put_tenant_brand_assets_api_v1_tenant_brand_assets_put",
    "method": "PUT",
    "path": "/api/v1/tenant/brand-assets",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "tenant.get_tenant_service_tier_setting_api_v1_tenant_service_tier_get",
    "method": "GET",
    "path": "/api/v1/tenant/service-tier",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "tenant.put_tenant_service_tier_setting_api_v1_tenant_service_tier_put",
    "method": "PUT",
    "path": "/api/v1/tenant/service-tier",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "tenant.get_tenant_web_search_provider_setting_api_v1_tenant_web_search_provider_get",
    "method": "GET",
    "path": "/api/v1/tenant/web-search-provider",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "tenant.put_tenant_web_search_provider_setting_api_v1_tenant_web_search_provider_put",
    "method": "PUT",
    "path": "/api/v1/tenant/web-search-provider",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "access.list_member_tenants_api_v1_tenants_get",
    "method": "GET",
    "path": "/api/v1/tenants",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "tenant.get_tenant_provisioning_status_api_v1_tenants__tenant__provisioning_status_get",
    "method": "GET",
    "path": "/api/v1/tenants/{tenant}/provisioning-status",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "tools.list_tool_system_values_api_v1_tool_system_values_get",
    "method": "GET",
    "path": "/api/v1/tool-system-values",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "toolkits.list_toolkits_api_v1_toolkits_get",
    "method": "GET",
    "path": "/api/v1/toolkits",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "toolkits.import_toolkit_api_v1_toolkits_import_post",
    "method": "POST",
    "path": "/api/v1/toolkits/import",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "toolkits.validate_toolkit_api_v1_toolkits_validate_post",
    "method": "POST",
    "path": "/api/v1/toolkits/validate",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "toolkits.uninstall_toolkit_api_v1_toolkits__module_name__delete",
    "method": "DELETE",
    "path": "/api/v1/toolkits/{module_name}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "toolkits.export_toolkit_api_v1_toolkits__module_name__export_get",
    "method": "GET",
    "path": "/api/v1/toolkits/{module_name}/export",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "tools.list_catalog_tools_api_v1_tools_get",
    "method": "GET",
    "path": "/api/v1/tools",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "tools.create_tool_api_v1_tools_post",
    "method": "POST",
    "path": "/api/v1/tools",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "tools.get_tool_draft_preview_api_v1_tools_drafts__draft_id__preview_get",
    "method": "GET",
    "path": "/api/v1/tools/drafts/{draft_id}/preview",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "tools.preview_tool_draft_api_v1_tools_drafts__draft_id__preview_post",
    "method": "POST",
    "path": "/api/v1/tools/drafts/{draft_id}/preview",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "tools.create_tool_from_draft_api_v1_tools_from_draft_post",
    "method": "POST",
    "path": "/api/v1/tools/from-draft",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "tools.validate_tool_draft_api_v1_tools_validate_post",
    "method": "POST",
    "path": "/api/v1/tools/validate",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "tools.delete_tool_api_v1_tools__tool_id__delete",
    "method": "DELETE",
    "path": "/api/v1/tools/{tool_id}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "tools.get_tool_detail_api_v1_tools__tool_id__get",
    "method": "GET",
    "path": "/api/v1/tools/{tool_id}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "tools.update_tool_api_v1_tools__tool_id__patch",
    "method": "PATCH",
    "path": "/api/v1/tools/{tool_id}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "tools.export_tool_api_v1_tools__tool_id__export_get",
    "method": "GET",
    "path": "/api/v1/tools/{tool_id}/export",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "tools.get_tool_approval_stats_api_v1_tools__tool_id__stats_get",
    "method": "GET",
    "path": "/api/v1/tools/{tool_id}/stats",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "tools_1.list_tool_versions_api_v1_tools__tool_id__versions_get",
    "method": "GET",
    "path": "/api/v1/tools/{tool_id}/versions",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "tools_1.get_tool_version_api_v1_tools__tool_id__versions__revision__get",
    "method": "GET",
    "path": "/api/v1/tools/{tool_id}/versions/{revision}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "tools_1.compare_tool_version_api_v1_tools__tool_id__versions__revision__comparison_get",
    "method": "GET",
    "path": "/api/v1/tools/{tool_id}/versions/{revision}/comparison",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "tools_1.restore_tool_version_api_v1_tools__tool_id__versions__revision__restore_post",
    "method": "POST",
    "path": "/api/v1/tools/{tool_id}/versions/{revision}/restore",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "wiki.read_wiki_citation_endpoint_api_v1_wiki_citation_get",
    "method": "GET",
    "path": "/api/v1/wiki/citation",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "wiki.delete_wiki_page_endpoint_api_v1_wiki_page_delete",
    "method": "DELETE",
    "path": "/api/v1/wiki/page",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "wiki.get_wiki_page_endpoint_api_v1_wiki_page_get",
    "method": "GET",
    "path": "/api/v1/wiki/page",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "wiki.save_wiki_page_endpoint_api_v1_wiki_page_put",
    "method": "PUT",
    "path": "/api/v1/wiki/page",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "wiki.move_wiki_page_endpoint_api_v1_wiki_page_move_post",
    "method": "POST",
    "path": "/api/v1/wiki/page/move",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "wiki.list_wiki_page_versions_endpoint_api_v1_wiki_page_versions_get",
    "method": "GET",
    "path": "/api/v1/wiki/page/versions",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "wiki.search_wiki_endpoint_api_v1_wiki_search_get",
    "method": "GET",
    "path": "/api/v1/wiki/search",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "wiki.list_wiki_trash_endpoint_api_v1_wiki_trash_get",
    "method": "GET",
    "path": "/api/v1/wiki/trash",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "wiki.list_wiki_tree_endpoint_api_v1_wiki_tree_get",
    "method": "GET",
    "path": "/api/v1/wiki/tree",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "wiki.get_wiki_page_version_endpoint_api_v1_wiki_versions__version_id__get",
    "method": "GET",
    "path": "/api/v1/wiki/versions/{version_id}",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  },
  {
    "operation": "wiki.restore_wiki_page_version_endpoint_api_v1_wiki_versions__version_id__restore_post",
    "method": "POST",
    "path": "/api/v1/wiki/versions/{version_id}/restore",
    "retry_safety": "method_default",
    "idempotency": null,
    "retry_after_ms_header": null,
    "should_retry_header": null,
    "security": [
      {
        "HTTPBearer": []
      }
    ],
    "auth_challenge_less_401": false
  }
]
```

### Capabilities

| Capability | Declared |
| --- | --- |
| Security | `bearer` |
| Helpers | `streams` |

The package copies the runtime modules its capabilities and model backend need:

- `_runtime`: `__init__.py`
- `_runtime/client`: `__init__.py`, `auth.py`, `bodies.py`, `body_sources.py`, `client.py`, `content.py`, `errors.py`, `logical.py`, `media.py`, `multipart.py`, `native.py`, `operations.py`, `options.py`, `parts.py`, `paths.py`, `positions.py`, `raw.py`, `responses.py`, `retry.py`, `security.py`, `timing.py`, `urls.py`
- `_runtime/model_codecs`: `__init__.py`, `errors.py`, `media.py`, `parameters.py`, `pydantic_adapters.py`, `pydantic_models.py`, `shared.py`, `unset.py`
- `_runtime/protocols`: `__init__.py`, `client.py`, `errors.py`, `links.py`, `options.py`, `origins.py`, `pagination.py`, `records.py`, `references.py`, `resume.py`, `routes.py`, `streams.py`, `values.py`, `writes.py`
