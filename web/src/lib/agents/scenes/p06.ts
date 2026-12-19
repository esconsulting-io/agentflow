// P06 · Instructions before an agent exists. Owner: the P06 scene session (docs/workflows/scenes/README.md).
// This scene's contributions to shared operations: see ./registry.ts for what can be declared.
//

// `block_mutations`, and two creation slices (../instructions.ts): "instructions.text" and
// "instructions.blocks". Everything is in that one request; P06 has no step after the agent exists.
//
//   createResolve  Whenever the request will name blocks (there is instruction text, or the selection
//                  was changed), the default blocks are read again right before it. The selection is
//                  checked against what is offered now (a block that is gone refuses Create and is
//                  named), put in slot order, and the instructions block is placed in its slot. Text
//                  over the length limit refuses before that read. If the read fails, Create is
//                  refused with the reason. A refusal sends no create request and keeps the draft.
//   createPayload  Untouched and without text: no prompt fields, so Core applies its defaults.
//                  Otherwise the ordered IDs of configurable blocks (a block that is always included
//                  is never named: Core refuses its ID) and, only for nonblank trimmed text, the
//                  mutation that creates the instructions block.
import { defineAgentScene } from "./registry.ts";
import { creationPromptFields, resolveCreationBlocks } from "../instructions.ts";

export default defineAgentScene({
  id: "P06",
  createResolve: ({ values, repository, signal }) => resolveCreationBlocks(values, repository, signal),
  createPayload: values => creationPromptFields(values),
});
