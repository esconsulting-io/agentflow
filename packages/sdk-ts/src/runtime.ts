export function env(name: string): string | undefined {
  const processLike = globalThisProcess();
  return processLike?.env?.[name];
}

export function defaultCredentialsPath(): string {
  const home = env("HOME") ?? env("USERPROFILE");
  return home
    ? `${home.replace(/\/+$/, "")}/.agentflow/credentials.toml`
    : ".agentflow/credentials.toml";
}

export function readTextFile(path: string): string {
  const fs = nodeBuiltin("fs") as {
    readFileSync: (file: string, encoding: "utf8") => string;
  } | null;
  if (!fs) {
    throw new Error("Profile loading from disk is only available in Node.js runtimes.");
  }
  return fs.readFileSync(path, "utf8");
}

export function envSecret(name: string): string | undefined {
  return env(name);
}

export function defaultFetch(): typeof fetch {
  return globalThis.fetch.bind(globalThis);
}

function nodeBuiltin(name: string): unknown {
  const processLike = globalThisProcess();
  const getBuiltin = processLike?.getBuiltinModule;
  if (typeof getBuiltin !== "function") {
    return null;
  }
  return getBuiltin(name);
}

function globalThisProcess():
  | {
      env?: Record<string, string | undefined>;
      getBuiltinModule?: (name: string) => unknown;
    }
  | undefined {
  return (
    globalThis as typeof globalThis & {
      process?: {
        env?: Record<string, string | undefined>;
        getBuiltinModule?: (name: string) => unknown;
      };
    }
  ).process;
}
