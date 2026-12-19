import type { Agent } from "./responses/agents.ts";
import type { ConversationInfo, ConversationMessagePage, Message } from "./responses/conversations.ts";
import type { ConversationCountsResponse as ConversationCounts } from "@es-agentflow/sdk";
import type { SignInClient } from "./sign-in-client.ts";
import type { ScopeAdmin, StandaloneAccess } from "./standalone-access.ts";
import type { WorkspaceSession } from "./core-session.ts";

export type { RuntimeConfig } from "./runtime-config";

export interface AuthenticatedWorkspace {
  signInClient: SignInClient | null;
  agentflow: WorkspaceSession;
  /** Stable authenticated owner for unresolved operations across tenant-client changes. */
  operationSession?: WorkspaceSession;
  tenantMode?: "token" | "standalone" | "single" | "fixed";
  displayName: string;
  /** What the access token grants, as Core reads it, or null when that cannot be told (P16: the source of management permission). */
  scopes: string[] | null;
  email: string | null;
  tenantLabel?: string;
  claimNamespace?: string;
  /** Role returned by the standalone tenant directory for the selected tenant. */
  tenantRole?: "admin" | "member";
  scopeAdmin?: ScopeAdmin;
  tenantAccess?: StandaloneAccess & { adminClient(tenant: string): WorkspaceSession; scopeAdmin(tenant: string): ScopeAdmin };
}

export interface WorkspaceSnapshot {
  agents: Agent[];
  conversations: ConversationInfo[];
  counts: ConversationCounts;
}

export interface TranscriptMessage {
  id: string;
  role: "assistant" | "user" | "system";
  content: string;
  time: string;
}

export type SDKMessage = Message;
export type SDKMessagePage = ConversationMessagePage;

export const EMPTY_COUNTS: ConversationCounts = {
  all: 0,
  read: 0,
  unread: 0,
  needs_approval: 0,
  needs_reply: 0,
  needs_review: 0,
};
