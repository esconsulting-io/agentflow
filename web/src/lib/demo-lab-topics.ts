export const demoLabTopics = [
  { id: "workspace-invitations", name: "Workspace invitations", active: true },
  { id: "account-access", name: "Account access", active: true },
  { id: "billing", name: "Billing and invoices", active: true },
  { id: "exports", name: "Exports", active: true },
];
const topicById: Record<string, string> = {
  "workspace-invite": "workspace-invitations", "api-access": "account-access", "billing-cycle": "billing", "export-results": "exports",
};
export const demoTopicId = (conversationId: string) => Object.hasOwn(topicById, conversationId) ? topicById[conversationId] : undefined;
