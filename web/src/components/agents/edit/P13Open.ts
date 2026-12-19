import type { ResourceSection } from "../../../lib/agents";
import { resourceTitle } from "../../../lib/agents/resource-details";
import type { AgentSceneContext } from "../scene-context";

export const resourceDetailsOwner = "P13";
export const resourceDetailsDrawerId = "agent-resource-details-drawer";
export interface ResourceDetailsSubject { section: ResourceSection; id: string; name: string }
export interface OpenResourceDetails extends ResourceDetailsSubject { returnFocus?: HTMLElement | null }

export function openAssignedResourceDetails(scene: Pick<AgentSceneContext, "companion">, resource: OpenResourceDetails) {
  const subject: ResourceDetailsSubject = { section: resource.section, id: resource.id, name: resource.name };
  scene.companion.open({ owner: resourceDetailsOwner, label: `${resourceTitle(resource.section, resource.id, resource.name)} details`, dismissLabel: "Close resource details", subject, returnFocus: resource.returnFocus ?? null });
}
const sections: readonly string[] = ["skills", "artifacts", "tools", "knowledge-bases", "guardrails"];
export function openedResourceDetails(scene: Pick<AgentSceneContext, "companion">): ResourceDetailsSubject | null {
  const current = scene.companion.current.value, subject = current?.subject as Partial<ResourceDetailsSubject> | null | undefined;
  if (current?.owner !== resourceDetailsOwner || !subject || typeof subject.id !== "string" || !subject.id || typeof subject.section !== "string" || !sections.includes(subject.section)) return null;
  return { section: subject.section, id: subject.id, name: typeof subject.name === "string" ? subject.name : "" };
}
