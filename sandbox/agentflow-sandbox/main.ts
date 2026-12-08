import { installFetchShim } from "./src/fetch_shim.ts";
import { bindHostRpc, clearHostRpc } from "./src/host_bridge.ts";
import { callExport } from "./src/invoke.ts";
import { type PythonRunParams, PythonRuntime } from "./src/python_runtime.ts";
import { loadUserModule } from "./src/runner.ts";

// RPC frames travel on fd 3, a pipe only the host reads. The runner opens it before any user code loads and then
// revokes every write permission, so user code cannot open it: console and stdout output can never forge a frame.
// The host drains stdout and stderr into a bounded diagnostic tail (framework/tools/sandbox/channel.py).
const FRAME_CHANNEL_PATH = "/dev/fd/3";
const frameChannel = Deno.openSync(FRAME_CHANNEL_PATH, { write: true });
Deno.permissions.revokeSync({ name: "write" });
const frameEncoder = new TextEncoder();
const serializeFrame = JSON.stringify;

type RpcRequest = {
  id?: string;
  method: string;
  params?: Record<string, unknown>;
};

type RpcResponse = {
  id?: string;
  ok: boolean;
  result?: unknown;
  error?: string;
};

type HostResponse = {
  type: "host_response";
  host_id: string;
  ok: boolean;
  result?: unknown;
  error?: string;
};

type IncomingMessage = RpcRequest | HostResponse;

const hostResponseWaiters = new Map<string, (response: HostResponse) => void>();

type RunnerArgs = {
  bundleDir: string;
  pyodideDir: string;
  memoryLimitBytes: number;
};

function parseArgs(argv: string[]): RunnerArgs {
  let bundleDir = "";
  let pyodideDir = "";
  let memoryLimitBytes = 0;
  for (let index = 0; index < argv.length; index += 1) {
    const token = argv[index];
    if (token === "--bundle-dir") {
      bundleDir = argv[index + 1] ?? "";
      index += 1;
      continue;
    }
    if (token === "--python-pyodide-dir") {
      pyodideDir = argv[index + 1] ?? "";
      index += 1;
      continue;
    }
    if (token === "--python-memory-limit-bytes") {
      memoryLimitBytes = Number(argv[index + 1]);
      index += 1;
    }
  }
  if (pyodideDir) {
    if (bundleDir) {
      throw new Error("--python-pyodide-dir runs without --bundle-dir");
    }
    if (!Number.isSafeInteger(memoryLimitBytes) || memoryLimitBytes <= 0) {
      throw new Error("--python-memory-limit-bytes must be a positive integer");
    }
    return { bundleDir, pyodideDir, memoryLimitBytes };
  }
  if (!bundleDir) {
    throw new Error("--bundle-dir is required");
  }
  return { bundleDir, pyodideDir, memoryLimitBytes };
}

function writeFrame(payload: Record<string, unknown>): void {
  const bytes = frameEncoder.encode(serializeFrame(payload) + "\n");
  let offset = 0;
  while (offset < bytes.length) {
    offset += frameChannel.writeSync(bytes.subarray(offset));
  }
}

function writeResponse(response: RpcResponse): void {
  writeFrame(response);
}

function routeHostResponse(message: HostResponse): boolean {
  const waiter = hostResponseWaiters.get(message.host_id);
  if (!waiter) {
    return false;
  }
  hostResponseWaiters.delete(message.host_id);
  waiter(message);
  return true;
}

function waitForHostResponse(hostId: string): Promise<HostResponse> {
  return new Promise((resolve, reject) => {
    const timeout = setTimeout(() => {
      hostResponseWaiters.delete(hostId);
      reject(new Error("Sandbox host RPC timed out"));
    }, 30_000);
    hostResponseWaiters.set(hostId, (response) => {
      clearTimeout(timeout);
      resolve(response);
    });
  });
}

async function invokeExport(
  bundleDir: string,
  exportName: string,
  args: Record<string, unknown>,
  paramNames: string[],
  networkAllowlist: string[],
): Promise<unknown> {
  installFetchShim(networkAllowlist);
  bindHostRpc(
    (payload) => writeFrame(payload),
    (hostId) => waitForHostResponse(hostId),
  );
  try {
    const moduleUrl = `${bundleDir.replace(/\\/g, "/")}/module.ts`;
    const userModule = await loadUserModule(moduleUrl);
    const target = userModule[exportName];
    if (typeof target !== "function") {
      throw new Error(`Export ${exportName} is not a function`);
    }
    return await callExport(target as (...values: unknown[]) => unknown, args, paramNames);
  } finally {
    clearHostRpc();
  }
}

type RequestHandler = (request: RpcRequest) => Promise<RpcResponse>;

async function handlePythonRequest(runtime: PythonRuntime, request: RpcRequest): Promise<RpcResponse> {
  if (request.method === "shutdown") {
    Deno.exit(0);
  }
  if (request.method !== "run_python") {
    return { id: request.id, ok: false, error: `Unknown method ${request.method}` };
  }
  try {
    const result = await runtime.execute((request.params ?? {}) as PythonRunParams);
    return { id: request.id, ok: true, result };
  } catch (error) {
    return { id: request.id, ok: false, error: error instanceof Error ? error.message : String(error) };
  }
}

async function handleRequest(bundleDir: string, request: RpcRequest): Promise<RpcResponse> {
  if (request.method === "shutdown") {
    Deno.exit(0);
  }
  if (request.method !== "invoke") {
    return { id: request.id, ok: false, error: `Unknown method ${request.method}` };
  }
  const params = request.params ?? {};
  const exportName = String(params.export_name ?? "");
  if (!exportName) {
    return { id: request.id, ok: false, error: "export_name is required" };
  }
  const args = (params.args ?? {}) as Record<string, unknown>;
  const paramNames = Array.isArray(params.param_names)
    ? params.param_names.map((name) => String(name))
    : [];
  const networkAllowlist = Array.isArray(params.network_allowlist)
    ? params.network_allowlist.map((host) => String(host))
    : [];
  try {
    const result = await invokeExport(bundleDir, exportName, args, paramNames, networkAllowlist);
    return { id: request.id, ok: true, result };
  } catch (error) {
    return { id: request.id, ok: false, error: error instanceof Error ? error.message : String(error) };
  }
}

function isHostResponse(message: IncomingMessage): message is HostResponse {
  return (
    "type" in message &&
    message.type === "host_response" &&
    typeof message.host_id === "string"
  );
}

async function runDaemon(handle: RequestHandler): Promise<void> {
  const decoder = new TextDecoder();
  const reader = Deno.stdin.readable.getReader();
  let buffer = "";
  const pendingRequests: RpcRequest[] = [];
  let wakeProcessor: (() => void) | null = null;

  const wakeIfNeeded = (): void => {
    if (wakeProcessor) {
      const wake = wakeProcessor;
      wakeProcessor = null;
      wake();
    }
  };

  const waitForRequest = async (): Promise<RpcRequest> => {
    while (pendingRequests.length === 0) {
      await new Promise<void>((resolve) => {
        wakeProcessor = resolve;
      });
    }
    const request = pendingRequests.shift();
    if (!request) {
      throw new Error("Sandbox daemon request queue was empty");
    }
    return request;
  };

  const readLoop = (async () => {
    while (true) {
      const { value, done } = await reader.read();
      if (done) {
        return;
      }
      const chunk = decoder.decode(value, { stream: true });
      let newlineIndex = chunk.indexOf("\n");
      if (newlineIndex >= 0) {
        newlineIndex += buffer.length;
      }
      buffer += chunk;
      while (newlineIndex >= 0) {
        const line = buffer.slice(0, newlineIndex).trim();
        buffer = buffer.slice(newlineIndex + 1);
        if (line) {
          const message = JSON.parse(line) as IncomingMessage;
          if (isHostResponse(message)) {
            routeHostResponse(message);
          } else {
            pendingRequests.push(message);
            wakeIfNeeded();
          }
        }
        newlineIndex = buffer.indexOf("\n");
      }
    }
  })();

  const processLoop = (async () => {
    while (true) {
      const request = await waitForRequest();
      const response = await handle(request);
      writeResponse(response);
    }
  })();

  await Promise.all([readLoop, processLoop]);
}

if (import.meta.main) {
  const { bundleDir, pyodideDir, memoryLimitBytes } = parseArgs(Deno.args);
  if (pyodideDir) {
    const runtime = await PythonRuntime.load(pyodideDir, memoryLimitBytes);
    writeFrame({ type: "ready" });
    await runDaemon((request) => handlePythonRequest(runtime, request));
  } else {
    await runDaemon((request) => handleRequest(bundleDir, request));
  }
}
