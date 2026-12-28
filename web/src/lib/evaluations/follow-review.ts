import type { ChatRepository } from "../live-chat.ts";

// A quiet stream can outlive the review. Re-read the saved chat without resending the request.
export async function* followReview(repository: Pick<ChatRepository, "load" | "followSaved">, id: string, signal: AbortSignal) {
  if (!repository.followSaved) return;
  while (!signal.aborted) {
    const idle = new AbortController();
    const arm = () => setTimeout(() => idle.abort(), 30_000);
    let timer = arm();
    try {
      for await (const snapshot of repository.followSaved(id, AbortSignal.any([signal, idle.signal]))) {
        clearTimeout(timer);
        timer = arm();
        yield snapshot;
        if (!snapshot.conversation.active) return;
      }
      if (!idle.signal.aborted) return;
    } catch (error) {
      if (!idle.signal.aborted) throw error;
    } finally {
      clearTimeout(timer);
    }
    signal.throwIfAborted();
    const saved = await repository.load(id, signal);
    yield saved;
    if (!saved.conversation.active) return;
  }
}
