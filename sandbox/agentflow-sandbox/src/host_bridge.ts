import { setHostRpcSender } from "../sdk/host_rpc.ts";

type HostResponse = {
  type: "host_response";
  host_id: string;
  ok: boolean;
  result?: unknown;
  error?: string;
};

type HostRequestWriter = (payload: Record<string, unknown>) => void;
type HostResponseReader = (hostId: string) => Promise<HostResponse>;

export function createHostRpcSender(
  writeHostRequest: HostRequestWriter,
  readHostResponse: HostResponseReader,
): (method: string, params: Record<string, unknown>) => Promise<unknown> {
  return async (method: string, params: Record<string, unknown>) => {
    const hostId = crypto.randomUUID();
    writeHostRequest({
      type: "host",
      host_id: hostId,
      method,
      params,
    });
    const response = await readHostResponse(hostId);
    if (!response.ok) {
      throw new Error(response.error || "Sandbox host RPC failed");
    }
    return response.result;
  };
}

export function bindHostRpc(
  writeHostRequest: HostRequestWriter,
  readHostResponse: HostResponseReader,
): void {
  setHostRpcSender(createHostRpcSender(writeHostRequest, readHostResponse));
}

export function clearHostRpc(): void {
  setHostRpcSender(null);
}
