export const kbRecoveryProductScope = {
  provider: "standalone",
  scope_type: "product",
  scope_id: "22222222-2222-4222-8222-222222222222",
};
export function kbRecoveryProductPath() {
  return {
    provider_id: "standalone",
    resolved: true,
    scope: kbRecoveryProductScope,
    path: [kbRecoveryProductScope],
    segments: [],
  };
}
export function creationJob(id = kbRecoveryProductScope.scope_id) {
  return {
    id: "11111111-1111-4111-8111-111111111111",
    created_by_user_id: "sdk-user",
    status: "completed",
    created_at: "2026-11-19T15:00:00.123456Z",
    progress: { processed: 1, total: 1, percent: 100 },
    metadata: {
      operation: "kb_reindex",
      config: { kb_id: "90000000-0000-4000-8000-000000000101", creation: true },
      runtime_scope_snapshot: {
        runtime_provider: "standalone",
        runtime_scope_path: [{ provider: "standalone", scopeType: "product", scopeId: id }],
      },
    },
  };
}
