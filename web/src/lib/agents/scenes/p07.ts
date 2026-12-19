// P07 · Create, scope setup and recovery. Owner: the P07 scene session (docs/workflows/scenes/README.md).
// This scene's contributions to shared operations: see ./registry.ts for what can be declared.
//
// P07 owns what follows the Create action: the scope writes after the agent exists and the recovery
// when one of them fails (src/lib/agents/create.ts). It contributes no field of the create request.
import { defineAgentScene } from "./registry.ts";
import { creationScopeSetup } from "../create.ts";

export default defineAgentScene({
  id: "P07",
  // With scope setup in place, creation is also permitted at a resolved product or child scope
  // (P01 grants it at tenant scope). A later scene may still deny it (P16 viewers).
  permissions: ({ scope }) => scope && scope.resolved ? { create: true } : {},
  // Step IDs: p07.suppress-product (below a product only), then p07.enable-scope. None at tenant scope.
  createSetup: (_createdId, input) => creationScopeSetup(input),
});
