import { asRecord, asRecordArray, type ExtensibleRecord, numberDefault, optionalNumber, optionalString, requireString, stringArray } from "./types.ts";

export type ToolkitIntegrationDependencyMode = "required" | "optional" | "runtime_only";

export interface ToolkitIntegrationDependency extends ExtensibleRecord {
  integration_id: string;
  mode: ToolkitIntegrationDependencyMode;
}

export interface ToolkitToolPreview extends ExtensibleRecord {
  export_name: string;
  name: string;
  description: string;
  group?: string | null;
  args_schema: Record<string, unknown>;
  integration_dependencies: ToolkitIntegrationDependency[];
  network_allowlist: string[];
  tags: string[];
}

export interface ToolkitValidationPreview extends ExtensibleRecord {
  valid: true;
  module_name: string;
  sha256: string;
  tools: ToolkitToolPreview[];
}

export type ImportedToolkitTool = import("@es-agentflow/sdk").ImportedToolkitToolResponse;

export interface ToolkitImportResult extends ExtensibleRecord {
  module_name: string;
  sha256: string;
  s3_key: string;
  tools: ImportedToolkitTool[];
}

export interface ListedToolkitTool extends ExtensibleRecord {
  name: string;
  id: string;
  export_name: string | null;
  revision: number | null;
}

export interface ListedToolkit extends ExtensibleRecord {
  module_name: string;
  sha256: string | null;
  s3_key: string | null;
  tools: ListedToolkitTool[];
}

export interface ToolkitExport extends ExtensibleRecord {
  module_name: string;
  sha256: string | null;
  source: string;
  tools: ToolkitToolPreview[];
}

export interface ToolkitUninstallResult extends ExtensibleRecord {
  module_name: string;
  removed_tools: string[];
}

export function parseToolkitIntegrationDependency(value: unknown): ToolkitIntegrationDependency {
  const raw = asRecord(value, "ToolkitIntegrationDependency");
  const mode = raw["mode"];
  if (mode !== "required" && mode !== "optional" && mode !== "runtime_only") {
    throw new TypeError("Toolkit integration dependency mode is invalid");
  }
  return {
    ...raw,
    integration_id: requireString(raw, "integration_id"),
    mode,
  };
}

export function parseToolkitIntegrationDependencies(value: unknown): ToolkitIntegrationDependency[] {
  if (!Array.isArray(value)) {
    throw new TypeError("Toolkit integration dependencies must be an array");
  }
  return value.map(parseToolkitIntegrationDependency);
}

export function parseToolkitToolPreview(value: unknown): ToolkitToolPreview {
  const raw = asRecord(value, "ToolkitToolPreview");
  return {
    ...raw,
    export_name: requireString(raw, "export_name"),
    name: requireString(raw, "name"),
    description: typeof raw["description"] === "string" ? raw["description"] : "",
    group: typeof raw["group"] === "string" ? raw["group"] : null,
    args_schema: asRecord(raw["args_schema"], "ToolkitToolPreview.args_schema"),
    integration_dependencies: parseToolkitIntegrationDependencies(raw["integration_dependencies"]),
    network_allowlist: stringArray(raw["network_allowlist"]),
    tags: stringArray(raw["tags"]),
  };
}

export function parseToolkitValidationPreview(value: unknown): ToolkitValidationPreview {
  const raw = asRecord(value, "ToolkitValidationPreview");
  if (raw["valid"] !== true) {
    throw new TypeError("valid must be true");
  }
  return {
    ...raw,
    valid: true,
    module_name: requireString(raw, "module_name"),
    sha256: requireString(raw, "sha256"),
    tools: asRecordArray(raw["tools"]).map(parseToolkitToolPreview),
  };
}

export function parseImportedToolkitTool(value: unknown): ImportedToolkitTool {
  const raw = asRecord(value, "ImportedToolkitTool");
  const status = raw["status"];
  if (status !== "created" && status !== "updated") {
    throw new TypeError("status must be created or updated");
  }
  return {
    ...raw,
    name: requireString(raw, "name"),
    tool_id: requireString(raw, "tool_id"),
    status,
    revision: numberDefault(raw["revision"], 0),
    export_name: requireString(raw, "export_name"),
  };
}

export function parseToolkitImportResult(value: unknown): ToolkitImportResult {
  const raw = asRecord(value, "ToolkitImportResult");
  return {
    ...raw,
    module_name: requireString(raw, "module_name"),
    sha256: requireString(raw, "sha256"),
    s3_key: requireString(raw, "s3_key"),
    tools: asRecordArray(raw["tools"]).map(parseImportedToolkitTool),
  };
}

export function parseListedToolkitTool(value: unknown): ListedToolkitTool {
  const raw = asRecord(value, "ListedToolkitTool");
  return {
    ...raw,
    name: requireString(raw, "name"),
    id: requireString(raw, "id"),
    export_name: optionalString(raw["export_name"]),
    revision: optionalNumber(raw["revision"]),
  };
}

export function parseListedToolkit(value: unknown): ListedToolkit {
  const raw = asRecord(value, "ListedToolkit");
  return {
    ...raw,
    module_name: requireString(raw, "module_name"),
    sha256: optionalString(raw["sha256"]),
    s3_key: optionalString(raw["s3_key"]),
    tools: asRecordArray(raw["tools"]).map(parseListedToolkitTool),
  };
}

export function parseToolkitExport(value: unknown): ToolkitExport {
  const raw = asRecord(value, "ToolkitExport");
  return {
    ...raw,
    module_name: requireString(raw, "module_name"),
    sha256: optionalString(raw["sha256"]),
    source: requireString(raw, "source"),
    tools: asRecordArray(raw["tools"]).map(parseToolkitToolPreview),
  };
}

export function parseToolkitUninstallResult(value: unknown): ToolkitUninstallResult {
  const raw = asRecord(value, "ToolkitUninstallResult");
  return {
    ...raw,
    module_name: requireString(raw, "module_name"),
    removed_tools: stringArray(raw["removed_tools"]),
  };
}
