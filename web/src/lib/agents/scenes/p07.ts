// This scene's contributions to shared operations: see ./registry.ts for what can be declared.
//
// P07 owns what follows the Create action: the scope writes after the agent exists and the recovery
// when one of them fails (src/lib/agents/create.ts). It contributes no field of the create request.
import { defineAgentScene } from "./registry.ts";
import { creationScopeSetup } from "../create.ts";

export default defineAgentScene({
  id: "P07",
  permissions: ({ scope }) => scope && scope.resolved ? { create: true } : {},
  createSetup: (_createdId, input) => creationScopeSetup(input),
});
