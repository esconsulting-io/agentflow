import type { InjectionKey, Ref, ShallowRef } from "vue";

export interface EvaluationCompanionOptions {
  title?: string;
  focusKey?: string;
  closeLabel: string;
  returnLabel?: string;
  companionLabel?: string;
  companionMin?: number;
  primaryFraction?: number;
  stablePrimary?: boolean;
  expanded?: boolean;
  companionScroll?: "panel" | "content";
  headerContent?: boolean;
  returnFocus: () => HTMLElement | null;
}

export const answerLayouts = [
  "question-browser",
  "standard",
  "compare-answers",
  "review-conversations",
] as const;

export type AnswerLayout = typeof answerLayouts[number];

export interface EvaluationCompanion {
  options: EvaluationCompanionOptions;
  detail?: EvaluationCompanionOptions;
  close: () => void;
  closeDetail: () => void;
}

export interface EvaluationWorkspaceConversation {
  title: string;
  focusKey: number;
  close: () => void;
}

export interface EvaluationAnswerHeaderTargets {
  titleActions: HTMLElement | null;
  actions: HTMLElement | null;
}

export const evaluationWorkspaceCompanionKey: InjectionKey<{
  companion: ShallowRef<EvaluationCompanion | null>;
  target: Readonly<Ref<HTMLElement | null>>;
  headerTarget: Readonly<Ref<HTMLElement | null>>;
  detailTarget: ShallowRef<HTMLElement | null>;
  detailHeader: Readonly<Ref<EvaluationAnswerHeaderTargets | undefined>>;
  conversation: ShallowRef<EvaluationWorkspaceConversation | null>;
  conversationTarget: ShallowRef<HTMLElement | null>;
  conversationActions: Readonly<Ref<HTMLElement | null | undefined>>;
  answerHeader: Readonly<Ref<EvaluationAnswerHeaderTargets | undefined>>;
}> = Symbol("evaluationWorkspaceCompanion");
