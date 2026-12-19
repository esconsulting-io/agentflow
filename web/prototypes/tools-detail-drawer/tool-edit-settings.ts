import type { CatalogRow } from '../../src/lib/tools-catalog';
import type { AppIconName } from '../../src/lib/icons';
import { normalizedToolTags } from '../../src/lib/tool-settings';

export const toolSourceLabels = { system: 'System', custom: 'Custom', 'custom-api': 'Custom API', toolkit: 'Toolkit', mcp: 'MCP' };

export const toolIcons = [
  { value: 'page.tools', label: 'Tool' },
  { value: 'action.search', label: 'Search' },
  { value: 'page.files', label: 'Document' },
  { value: 'chip.database', label: 'Database' },
  { value: 'page.skills', label: 'Sparkles' },
] as const satisfies ReadonlyArray<{ value: AppIconName; label: string }>;

export interface LockableArgument {
  name: string;
  label: string;
  kind: 'model' | 'enum';
  options: { value: string; label: string }[];
  defaultValue: string | null;
  nullable?: boolean;
}

export interface PreviewTool extends CatalogRow {
  icon?: AppIconName;
  tags?: string[];
  uploadedModule?: string;
  mcpServer?: string;
  requiresApproval?: boolean;
  lockableArguments?: LockableArgument[];
  lockedArguments?: Record<string, string | null>;
}

export const toolIcon = (tool: PreviewTool): AppIconName => tool.icon ?? 'page.tools';

export function toolEditCapabilities(tool: PreviewTool) {
  const source = tool.toolInfo?.source;
  return {
    metadata: source === 'custom' || Boolean(tool.uploadedModule),
    icon: source === 'custom',
    rename: Boolean(tool.uploadedModule),
  };
}

const editableDefinitionHint = {
  system: 'The built-in tool definition supplies its name, icon, and input schema.',
  'custom-api': 'The integration supplies the tool name, icon, and input schema.',
  toolkit: 'The toolkit supplies the tool name, icon, and input schema.',
  mcp: 'The MCP server supplies the tool name and input schema. Set the server’s icon in MCP Servers.',
};

export function toolDefinitionHint(tool: PreviewTool) {
  if (tool.uploadedModule) return 'Renaming updates the uploaded export and changes the name agents and API callers use.';
  if (tool.toolInfo?.source === 'custom') return 'The API name is set when the custom tool is created.';
  return tool.toolInfo ? editableDefinitionHint[tool.toolInfo.source] : '';
}

export interface PreviewToolDraft {
  apiName: string;
  description: string;
  group: string;
  tags: string;
  icon: AppIconName;
  enabled: boolean;
  requiresApproval: boolean;
  lockedArguments: Record<string, string | null>;
}

export function previewToolDraft(tool: PreviewTool): PreviewToolDraft {
  return {
    apiName: tool.toolInfo?.name ?? '',
    description: tool.description,
    group: tool.group ?? '',
    tags: tool.tags?.join(', ') ?? '',
    icon: toolIcon(tool),
    enabled: tool.enabled === 'Enabled',
    requiresApproval: tool.requiresApproval ?? false,
    lockedArguments: { ...tool.lockedArguments },
  };
}

export function argumentLabel(argument: LockableArgument, value: string | null): string {
  if (value === null) {
    return argument.defaultValue === null ? 'Workspace default' : `Workspace default (${argumentLabel(argument, argument.defaultValue)})`;
  }
  return argument.options.find(option => option.value === value)?.label ?? value;
}

export function applyToolDraft(tool: PreviewTool, draft: PreviewToolDraft): PreviewTool {
  const capability = toolEditCapabilities(tool);
  const apiName = capability.rename ? draft.apiName.trim() : tool.toolInfo?.name;
  const renamed = Boolean(tool.toolInfo && apiName && apiName !== tool.toolInfo.name);
  const formattedName = apiName?.replace(/_+/g, ' ').trim() || apiName;
  return {
    ...tool,
    name: renamed && formattedName ? formattedName.charAt(0).toUpperCase() + formattedName.slice(1) : tool.name,
    enabled: draft.enabled ? 'Enabled' : 'Disabled',
    requiresApproval: draft.requiresApproval,
    lockedArguments: { ...draft.lockedArguments },
    ...(capability.metadata ? {
      description: draft.description.trim(),
      group: draft.group.trim(),
      tags: normalizedToolTags(draft.tags),
    } : {}),
    ...(capability.icon ? { icon: draft.icon } : {}),
    ...(tool.toolInfo && apiName ? { toolInfo: { ...tool.toolInfo, name: apiName, revision: tool.toolInfo.revision + 1 } } : {}),
  };
}
