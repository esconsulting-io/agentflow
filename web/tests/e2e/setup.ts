import { approvedCallback, approvedSignIn } from "./prerequisites.ts";

export default function setup() {
  if (process.env.AGENTFLOW_E2E_BEHAVIOR === "e2e/auth.callback.success") approvedCallback(process.env);
  else approvedSignIn(process.env);
}
