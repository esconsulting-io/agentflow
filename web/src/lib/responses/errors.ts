export interface AgentFlowErrorOptions {
  status_code?: number | null;
  response?: Response | null;
  cause?: unknown;
  body?: unknown;
  code?: string | null;
  request_id?: string | null;
  retry_after_seconds?: number | null;
  retryable?: boolean | null;
}

interface StructuredErrorFields {
  code: string | null;
  request_id: string | null;
  retry_after_seconds: number | null;
  retryable: boolean | null;
}

export class AgentFlowError extends Error {
  readonly status_code: number | null;
  readonly response: Response | null;
  readonly code: string | null;
  readonly request_id: string | null;
  readonly retry_after_seconds: number | null;
  readonly retryable: boolean | null;

  readonly body: unknown;

  constructor(message: string, options: AgentFlowErrorOptions = {}) {
    super(message, { cause: options.cause });
    const fields = structuredErrorFields(options.body);
    this.name = new.target.name;
    this.status_code = options.status_code ?? null;
    this.response = options.response ?? null;
    this.body = options.body ?? null;
    this.code = options.code ?? fields.code;
    this.request_id = options.request_id ?? fields.request_id;
    this.retry_after_seconds = options.retry_after_seconds ?? fields.retry_after_seconds;
    this.retryable = options.retryable ?? fields.retryable;
  }
}

export class AuthenticationError extends AgentFlowError {}

export class PermissionDeniedError extends AgentFlowError {}

function structuredErrorFields(body: unknown): StructuredErrorFields {
  if (!isRecord(body)) {
    return emptyStructuredErrorFields();
  }
  const detail = isRecord(body["detail"]) ? body["detail"] : null;
  return {
    code: optionalString(
      detail?.["error_code"] ??
        detail?.["code"] ??
        body["error_code"] ??
        body["code"] ??
        body["error"],
    ),
    request_id: optionalString(detail?.["request_id"] ?? body["request_id"]),
    retry_after_seconds: optionalNumber(
      detail?.["retry_after_seconds"] ?? body["retry_after_seconds"],
    ),
    retryable: optionalBoolean(detail?.["retryable"] ?? body["retryable"]),
  };
}

function emptyStructuredErrorFields(): StructuredErrorFields {
  return {
    code: null,
    request_id: null,
    retry_after_seconds: null,
    retryable: null,
  };
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function optionalString(value: unknown): string | null {
  return typeof value === "string" && value.length > 0 ? value : null;
}

function optionalNumber(value: unknown): number | null {
  if (typeof value === "number" && Number.isFinite(value)) {
    return value;
  }
  if (typeof value === "string" && value.trim() !== "") {
    const parsed = Number(value);
    return Number.isFinite(parsed) ? parsed : null;
  }
  return null;
}

function optionalBoolean(value: unknown): boolean | null {
  return typeof value === "boolean" ? value : null;
}

export interface McpReauthRequiredDetails {

  server_id: string;
  credential_scope: "tenant" | "user";
  message: string;
}

export function isMcpReauthRequired(error: unknown): McpReauthRequiredDetails | null {
  if (!(error instanceof AgentFlowError) || error.status_code !== 409) {
    return null;
  }
  const body = error.body;
  if (!isRecord(body) || body["code"] !== "mcp_reauth_required") {
    return null;
  }
  const details = body["details"];
  const message = body["message"];
  if (!isRecord(details) || typeof message !== "string") {
    return null;
  }
  const serverId = details["mcp_server_id"];
  const scope = details["credential_scope"];
  if (typeof serverId !== "string" || serverId.length === 0) {
    return null;
  }
  if (scope !== "tenant" && scope !== "user") {
    return null;
  }
  return { server_id: serverId, credential_scope: scope, message };
}
