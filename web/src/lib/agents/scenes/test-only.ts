// Always empty in the application. The local browser-test server replaces this module with
// tests/browser/probes/probe-scenes.ts so the foundation's seams can be tested before a scene
// claims them. Foundation-owned; never register a real scene here.
import type { AgentSceneDefinition } from "./registry.ts";

export const testOnlyScenes: readonly AgentSceneDefinition[] = [];
