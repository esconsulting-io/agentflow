import { oauthStateDigest } from './mcp-oauth.ts';

const transactionKey = 'agentflow.mcp.pending-flow';

export async function listenForMcpCode(popup: Window, serverId: string, flowId: string, expiresAt: number) {
  const digest = await oauthStateDigest(flowId);
  const channel = new BroadcastChannel('agentflow.mcp.' + digest);
  let code: string | undefined;
  let received = false;
  channel.onmessage = ({data}) => {
    if (received || Date.now() >= expiresAt || data?.serverId !== serverId || data.flowId !== flowId || typeof data.code !== 'string' || !data.code) return;
    received = true;
    code = data.code;
  };
  try {
    popup.sessionStorage.setItem(transactionKey, JSON.stringify({serverId, digest, expiresAt}));
  } catch (error) {
    channel.close();
    throw error;
  }
  return {
    take() { const result = code; code = undefined; return result; },
    close() { code = undefined; channel.close(); },
  };
}

export async function deliverMcpCode(storage: Storage, fragment: string) {
  const fields = new URLSearchParams(fragment.slice(1));
  const flowId = fields.get('flow_id'), serverId = fields.get('mcp_server_id'), code = fields.get('code');
  const raw = storage.getItem(transactionKey);
  storage.removeItem(transactionKey);
  if (!raw || !flowId || !serverId || !code) return false;
  const pending = JSON.parse(raw);
  const digest = await oauthStateDigest(flowId);
  if (pending?.serverId !== serverId || pending.digest !== digest || !Number.isFinite(pending.expiresAt) || pending.expiresAt <= Date.now()) return false;
  const channel = new BroadcastChannel('agentflow.mcp.' + digest);
  try { channel.postMessage({ flowId, serverId, code }); }
  finally { channel.close(); }
  return true;
}
