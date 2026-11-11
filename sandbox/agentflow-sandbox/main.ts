import { installFetchShim } from "./src/fetch_shim.ts";
import { bindHostRpc, clearHostRpc } from "./src/host_bridge.ts";
import { callExport } from "./src/invoke.ts";
import { type PythonRunParams, PythonRuntime } from "./src/python_runtime.ts";
import { loadUserModule } from "./src/runner.ts";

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
  exportName?: string;
  daemon: boolean;
  pyodideDir: string;
  memoryLimitBytes: number;
};

function parseArgs(argv: string[]): RunnerArgs {
  let bundleDir = "";
  let exportName: string | undefined;
  let daemon = false;
  let pyodideDir = "";
  let memoryLimitBytes = 0;
  for (let index = 0; index < argv.length; index += 1) {
    const token = argv[index];
    if (token === "--daemon") {
      daemon = true;
      continue;
    }
    if (token === "--bundle-dir") {
      bundleDir = argv[index + 1] ?? "";
      index += 1;
      continue;
    }
    if (token === "--export") {
      exportName = argv[index + 1];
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
    if (!daemon || bundleDir || exportName) {
      throw new Error("--python-pyodide-dir runs only as a daemon without --bundle-dir or --export");
    }
    if (!Number.isSafeInteger(memoryLimitBytes) || memoryLimitBytes <= 0) {
      throw new Error("--python-memory-limit-bytes must be a positive integer");
    }
    return { bundleDir, exportName, daemon, pyodideDir, memoryLimitBytes };
  }
  if (!bundleDir) {
    throw new Error("--bundle-dir is required");
  }
  return { bundleDir, exportName, daemon, pyodideDir, memoryLimitBytes };
}

async function readAllStdin(): Promise<string> {
  const reader = Deno.stdin.readable.getReader();
  const chunks: Uint8Array[] = [];
  while (true) {
    const { value, done } = await reader.read();
    if (done) {
      break;
    }
    if (value) {
      chunks.push(value);
    }
  }
  const total = chunks.reduce((sum, chunk) => sum + chunk.length, 0);
  const merged = new Uint8Array(total);
  let offset = 0;
  for (const chunk of chunks) {
    merged.set(chunk, offset);
    offset += chunk.length;
  }
  return new TextDecoder().decode(merged);
}

function writeStdout(payload: Record<string, unknown>): void {
  console.log(JSON.stringify(payload));
}

function writeResponse(response: RpcResponse): void {
  writeStdout(response);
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
    (payload) => writeStdout(payload),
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

async function handleRequest(bundleDir: string, request: RpcRequest, defaultExport?: string): Promise<RpcResponse> {
  if (request.method === "shutdown") {
    Deno.exit(0);
  }
  if (request.method !== "invoke") {
    return { id: request.id, ok: false, error: `Unknown method ${request.method}` };
  }
  const params = request.params ?? {};
  const exportName = String(params.export_name ?? defaultExport ?? "");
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

async function runOnce(bundleDir: string, exportName?: string): Promise<void> {
  const input = (await readAllStdin()).trim();
  const payload = JSON.parse(input || "{}") as {
    args?: Record<string, unknown>;
    param_names?: string[];
  };
  const response = await handleRequest(
    bundleDir,
    {
      method: "invoke",
      params: {
        export_name: exportName,
        args: payload.args ?? {},
        param_names: payload.param_names ?? [],
        network_allowlist: [],
      },
    },
    exportName,
  );
  writeResponse(response);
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
  const { bundleDir, exportName, daemon, pyodideDir, memoryLimitBytes } = parseArgs(Deno.args);
  if (pyodideDir) {
    const runtime = await PythonRuntime.load(pyodideDir, memoryLimitBytes);
    writeStdout({ type: "ready" });
    await runDaemon((request) => handlePythonRequest(runtime, request));
  } else if (daemon) {
    await runDaemon((request) => handleRequest(bundleDir, request));
  } else {
    await runOnce(bundleDir, exportName);
  }
}
