type HostRpcSender = (method: string, params: Record<string, unknown>) => Promise<unknown>;

const GLOBAL_SENDER_KEY = "__agentflow_sandbox_host_rpc_sender__";

function globalSenderStore(): { sender: HostRpcSender | null } {
  const root = globalThis as typeof globalThis & {
    [GLOBAL_SENDER_KEY]?: { sender: HostRpcSender | null };
  };
  if (!root[GLOBAL_SENDER_KEY]) {
    root[GLOBAL_SENDER_KEY] = { sender: null };
  }
  return root[GLOBAL_SENDER_KEY];
}

export function setHostRpcSender(next: HostRpcSender | null): void {
  globalSenderStore().sender = next;
}

export async function callHost(method: string, params: Record<string, unknown>): Promise<unknown> {
  const sender = globalSenderStore().sender;
  if (!sender) {
    throw new Error("Sandbox host RPC is unavailable");
  }
  return sender(method, params);
}
