import { hasAuthSettings, isRuntimeConfig, type RuntimeConfig } from "./runtime-config.ts";

export function authIsConfigured(config: RuntimeConfig): boolean {
  return config.mode === "live" && config.agentflow.enabled && hasAuthSettings(config);
}

export async function loadRuntimeConfig(): Promise<RuntimeConfig> {
  try {
    const response = await fetch("/api/runtime-config", {
      cache: "no-store",
      headers: { Accept: "application/json" },
    });
    if (!response.ok) throw new Error(`Configuration response: ${response.status}`);
    const value: unknown = await response.json();
    if (!isRuntimeConfig(value)) throw new Error("Invalid runtime configuration");
    if (value.mode === "local" && !["localhost", "127.0.0.1", "[::1]"].includes(window.location.hostname)) {
      throw new Error("Local mode requires a loopback origin");
    }
    return value;
  } catch (cause) {
    throw new Error("App configuration is unavailable. Reload or contact the app administrator.", { cause });
  }
}
