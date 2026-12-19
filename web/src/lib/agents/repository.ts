// The one place the agent repository is composed from its domains. Foundation-owned: a scene
// session changes its own domain module and never this file.
import type { CatalogRepository } from "./catalog.ts";
import type { ChipsRepository } from "./chips.ts";
import type { ConfigRepository } from "./config.ts";
import type { CreateRepository } from "./create.ts";
import type { DeleteRepository } from "./delete.ts";
import type { FieldsRepository } from "./fields.ts";
import type { InstructionsRepository } from "./instructions.ts";
import type { PromptBuilderRepository } from "./prompt-builder.ts";
import type { RelationshipsRepository } from "./relationships.ts";
import type { ResourceDetailsRepository } from "./resource-details.ts";
import type { ResourcesRepository } from "./resources.ts";
import type { ResponseFormatRepository } from "./response-format.ts";
import { catalogOperations, sdkCatalog } from "./catalog.ts";
import { chipsOperations, sdkChips } from "./chips.ts";
import { configOperations, sdkConfig } from "./config.ts";
import { createOperations, sdkCreate } from "./create.ts";
import { deleteOperations, sdkDelete } from "./delete.ts";
import { fieldsOperations, sdkFields } from "./fields.ts";
import { instructionsOperations, sdkInstructions } from "./instructions.ts";
import { promptBuilderOperations, sdkPromptBuilder } from "./prompt-builder.ts";
import { relationshipsOperations, sdkRelationships } from "./relationships.ts";
import { resourceDetailsOperations, sdkResourceDetails } from "./resource-details.ts";
import { resourcesOperations, sdkResources } from "./resources.ts";
import { responseFormatOperations, sdkResponseFormat } from "./response-format.ts";
import { AgentOperationUnavailableError } from "./errors.ts";
import { createSdkAgentsContext } from "./sdk-context.ts";
import type { SdkAgentsContext, SdkAgentsOptions } from "./sdk-context.ts";
import { sdkTenantIcons, type TenantIcons } from "../tenant-icons.ts";

export interface AgentsRepository extends CatalogRepository, FieldsRepository, CreateRepository, ConfigRepository, ResponseFormatRepository, ChipsRepository, InstructionsRepository, PromptBuilderRepository, ResourcesRepository, ResourceDetailsRepository, RelationshipsRepository, DeleteRepository {
  tenantIcons?: TenantIcons;
}

function sdkDomains(context: SdkAgentsContext): AgentsRepository {
  return {
    tenantIcons: sdkTenantIcons(context.options.client, context.options.fetch),
    ...sdkCatalog(context), ...sdkFields(context), ...sdkCreate(context), ...sdkConfig(context), ...sdkResponseFormat(context), ...sdkChips(context),
    ...sdkInstructions(context), ...sdkPromptBuilder(context), ...sdkResources(context), ...sdkResourceDetails(context), ...sdkRelationships(context), ...sdkDelete(context),
  };
}
/** Real SDK calls only. No fixture, empty-on-error, or mutation-success fallback. */
export function createSdkAgentsRepository(options: SdkAgentsOptions): AgentsRepository {
  return sdkDomains(createSdkAgentsContext(options));
}

/** The name of every repository operation, from the list each domain module declares beside its interface. */
export function agentOperationNames(): readonly string[] {
  return [catalogOperations, fieldsOperations, createOperations, configOperations, responseFormatOperations, chipsOperations, instructionsOperations, promptBuilderOperations, resourcesOperations, resourceDetailsOperations, relationshipsOperations, deleteOperations].flat();
}
/**
 * Completes a repository that implements only part of the contract (preview mode). Each known
 * operation it lacks rejects with AgentOperationUnavailableError, so a domain can gain operations
 * without every adapter changing in the same commit. Unknown names stay undefined.
 */
export function withUnavailableOperations<T extends Partial<AgentsRepository>>(implemented: T, reason: string): T & AgentsRepository {
  const missing = agentOperationNames().filter(name => !(name in implemented));
  return { ...Object.fromEntries(missing.map(name => [name, () => Promise.reject(new AgentOperationUnavailableError(name, reason))])), ...implemented } as T & AgentsRepository;
}
